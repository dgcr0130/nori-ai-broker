import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

from psycopg.types.json import Jsonb

from .authorization import (
    ExecutionIdentity, Purpose, Scope, active_source_scopes, aggregate, approve_use, decide_scopes,
    permission_error, select_source_scopes, source_candidates,
)
from .host import QueryResult
from .jobs import CommitResult, Outcome, PARTIAL_PERMISSION_TEXT, access_failure
from .knowledge.index import references_current
from .knowledge.workflow import document_result, gather_documents, supplemental_result
from .model_contract import ModelInputError, ModelProfile, fingerprint
from .references import ContractError, _canonical_time, _valid_window, resolve_references
from .registration import WorkflowRegistration
from .runtime import effective_runtime, lock_gate, one, runtime
from .scheduler import PRECEDENT_QUERY_STAGE, PRECEDENT_SELECTION_STAGE, _add_stage, current_time, owned_job
from .understanding.candidates import analyze
from .understanding.context import approved_context
from .understanding.convert import to_plan
from .understanding.decide import decide
from .understanding.model_io import VerdictError, accepts_precedents, build_request, incident_request, parse_verdict, with_precedents
from .understanding.precedents import mask_question
from .understanding.types import SPECIAL_INTENTS, Analysis, DecisionType, JsonValue, ModelRequest
from .wire import _time

PREPARATION = "workflow.prepare"
CLASSIFICATION = "classification"
PLAN = "workflow.plan"
GATHER = "workflow.gather"
CALL_PREFIX = "workflow.read/"
USABLE = {"SUCCESS", "EMPTY", "PARTIAL"}
HISTORY_TURNS = 12
# 프로필별 승인 측정(M2) 전 값이며, 측정 후 프로필 설정으로 옮깁니다.
ADMITTED_DECISIONS = frozenset(DecisionType)
CLARIFICATION_QUESTION = "확인할 대상, 기간 또는 원하는 항목을 구체적으로 알려 주세요."
OVERFLOW_QUESTION = "질문을 최대 네 가지의 확인 항목으로 나누어 주세요."
OUT_OF_SCOPE_TEXT = "등록된 업무 범위 밖의 요청은 처리할 수 없습니다."


async def _stage(db, job, stage):
    return await one(db, "SELECT state, input, result FROM broker.job_stage WHERE job_id = %s AND stage = %s",
                     (job["id"], stage))


async def workflow_state(store, state):
    async with store.pool.connection() as db, db.transaction():
        current = await effective_runtime(db, await lock_gate(db))
        job = await owned_job(db, state["job_id"], state["worker_id"], state["ownership"], await current_time(db))
        if job is None:
            return None, None, None
        phase = await _stage(db, job, PREPARATION)
        if phase is None:
            return job, None, None
        if (current is None or job["owner_system"] not in current.systems or store.access is None
                or not store.access.execution_allowed(job["owner_system"], job["revision"])):
            return job, phase, None
        return job, phase, store.access.workflow(job["owner_system"])


async def _save(db, job, stage, result, *, input_data=None, failed=False):
    await db.execute("""
        INSERT INTO broker.job_stage (job_id, stage, role, input, result, state)
        VALUES (%s, %s, 'local', %s, %s, %s)
        ON CONFLICT (job_id, stage) DO UPDATE SET result = EXCLUDED.result, state = EXCLUDED.state
        WHERE broker.job_stage.state IN ('PENDING', 'RUNNING')
        """, (job["id"], stage, Jsonb(input_data or {}), Jsonb(result), "FAILED" if failed else "CONFIRMED"))


async def _current(db, store, job):
    current = await effective_runtime(db, await lock_gate(db))
    live = await owned_job(db, job["id"], job["worker_id"], job["ownership"], await current_time(db))
    if (current is None or job["owner_system"] not in current.systems
            or store.access is not None and not store.access.execution_allowed(job["owner_system"], job["revision"])):
        return None
    return live


def registered_sources(store, job, rule):
    host = store.access.host(job["owner_system"])
    return [{"permissions": list(rule.source_permissions), "grants": {
        code: Scope.for_resource(tool, resource, host.tools[tool]).stored()
        for code, (tool, resource) in rule.source_grants.items()
    }}] if rule.source_permissions else []


async def current_source_scopes(store, job, sources, purpose):
    identity = ExecutionIdentity.from_job(job)
    return await active_source_scopes({"sources": sources}, identity.permissions, lambda scopes: decide_scopes(
        store.access, identity=identity, purpose=purpose, scopes=scopes, expires=identity.deadline,
    ))


async def _documents_current(store, job, refs):
    if not refs:
        return True
    async with store.pool.connection() as db:
        return await references_current(db, job["owner_system"], refs, set(job["permission_codes"]))


def _stored_scopes(items):
    return [Scope.load(scope) for scope in items]


async def _history(store, job):
    async with store.pool.connection() as db:
        return await (await db.execute("""
            WITH prior AS (
                SELECT id, request_message_id, revision, status, result, result_dependencies,
                       row_number() OVER (ORDER BY admission_order DESC) AS position
                  FROM broker.job
                 WHERE conversation_id = %s AND owner_system = %s AND owner_subject = %s
                   AND admission_order < %s AND terminal_at IS NOT NULL
            )
            SELECT j.id, j.revision, j.status, j.result, j.result_dependencies, j.position, snapshot.body AS snapshot,
                   CASE WHEN j.position <= %s THEN q.content END AS question,
                   a.content AS answer, p.result AS plan, f.result AS gathered
              FROM prior j JOIN broker.message q ON j.request_message_id = q.id
              LEFT JOIN broker.message a ON a.response_job_id = j.id
              LEFT JOIN broker.answer_snapshot snapshot ON snapshot.job_id = j.id
              JOIN broker.job_stage p ON p.job_id = j.id AND p.stage = %s AND p.state = 'CONFIRMED'
              JOIN broker.job_stage f ON f.job_id = j.id AND f.stage = %s AND f.state = 'CONFIRMED'
             WHERE j.position <= %s OR (j.revision = %s AND (
                   jsonb_typeof(j.result->'clarification') = 'object'
                   OR (j.status IN ('SUCCEEDED', 'PARTIAL')
                       AND p.result @? '$.requirements[*].resumeNeedId ? (@ != null)')))
             ORDER BY j.position
            """, (job["conversation_id"], job["owner_system"], job["owner_subject"], job["admission_order"],
                  HISTORY_TURNS, PLAN, GATHER, HISTORY_TURNS, job["revision"]))).fetchall()


async def _prompt_history(store, job, registration, history, verdicts):
    turns = []
    resolved = set()
    for row in history:
        result = row["result"] or {}
        snapshot = row["snapshot"] or {}
        gathered, plan = snapshot.get("workflow") or row["gathered"], row["plan"]
        if not result or not gathered or not plan:
            continue
        position = row["position"]
        recent = position <= HISTORY_TURNS
        entry = {"question": None, "answer": None, "references": [], "scopes": []}
        if result.get("clarification") and row["answer"]:
            entry["answer"] = OVERFLOW_QUESTION if gathered.get("overflow") else CLARIFICATION_QUESTION
        requirements = gathered["requirements"]
        planned = {part["id"]: part for part in plan["requirements"]}
        dependencies = row["result_dependencies"]
        if row["revision"] != job["revision"] and dependencies:
            continue
        grants = source_candidates(dependencies, set(job["permission_codes"]))
        alternatives, verdict = select_source_scopes(grants, verdicts)
        if verdict != "ALLOW":
            continue
        documents = dependencies.get("documents", [])
        if documents and not await _documents_current(store, job, documents):
            continue
        whole_scopes = _stored_scopes(dependencies.get("hostScopes", [])) + alternatives
        committed = set(whole_scopes)
        succeeded = row["status"] == "SUCCEEDED" and result.get("status") in {"SUCCESS", "EMPTY"}
        has_results = succeeded or row["status"] == "PARTIAL" and result.get("status") == "PARTIAL"
        if (recent and succeeded and result["status"] == "SUCCESS" and not dependencies
                and not plan["error"] and not gathered["error"] and not gathered["hasFacts"]
                and row["answer"] is not None and requirements
                and all(record["intent"] == "GENERAL_HELP" and not record["error"] and not record["scopes"]
                        and not record["clarification"] for record in requirements)
                and planned and all(part["intent"] == "GENERAL_HELP" and not part["error"] for part in planned.values())):
            turns.append(entry | {"question": row["question"], "answer": row["answer"]})
            continue
        if row["revision"] != job["revision"]:
            continue
        whole_allowed = (recent and has_results and set(dependencies) <= {"hostScopes", "documents", "sources"} and bool(whole_scopes)
                         and aggregate(verdicts[scope] for scope in whole_scopes) == "ALLOW")
        complete = bool(requirements) and not gathered["error"]
        gathered_committed = True
        for record in requirements:
            part = planned.get(record["id"], {})
            resume = part.get("resumeNeedId")
            tool = registration.intents.get(record["intent"])
            scopes = _stored_scopes(record["scopes"])
            stored = (set(scopes) <= committed and (bool(scopes) or not record["facts"])
                      and all(ref in documents for ref in record.get("documents", [])))
            gathered_committed = gathered_committed and stored
            if not stored or tool is not None and not scopes or record["error"] or record["clarification"]:
                complete = False
            if tool is None or record["revision"] != job["revision"] or not stored:
                continue
            if resume and scopes and has_results and not record["error"] and not record["clarification"]:
                resolved.add(resume)
            if position == 1 and scopes and record["facts"] and (whole_allowed or aggregate(verdicts[scope] for scope in scopes) == "ALLOW"):
                inputs = [item for item in record.get("inputs", []) if item.get("status") in USABLE]
                if len(inputs) == 1:
                    item = inputs[0]
                    for tag in ("target", "period"):
                        value = item.get(tag)
                        if value is not None:
                            entry["references"].append({
                                "tag": tag, "kind": "HISTORY", "value": value,
                                "type": tool.target_type if tag == "target" else None,
                                "id": f"h{len(entry['references']) + 1}",
                                "scopes": [scope.stored() for scope in scopes], "sourceJob": str(row["id"]), "order": position,
                                **({"documents": record["documents"]} if record.get("documents") else {}),
                            })
            missing = record["clarification"]
            if (entry["answer"] and part and {"target", "period", "outputs"}.intersection(missing)
                    and record["id"] not in resolved
                    and all(item["status"] != "DENIED" for item in record["inputs"])):
                target, period = record.get("confirmedTarget"), record.get("confirmedPeriod")
                # 대상이 비어 있으면 실행 전 기간 의존식이 수집 결과에 남을 수 있습니다.
                if not isinstance(period, list):
                    period = None
                scopes.extend(scope for values in part["inputs"] if
                              (target is not None and values["target"] == target
                               or period is not None and values["period"] == period)
                              for scope in _stored_scopes(values.get("refScopes", [])))
                if aggregate(verdicts[scope] for scope in scopes) != "ALLOW":
                    continue
                entry["references"].append({
                    "tag": "resume", "kind": "HISTORY", "id": record["id"], "intent": record["intent"],
                    "outputs": record["requested"], "missing": missing,
                    "target": target, "period": period,
                    "scopes": [scope.stored() for scope in scopes], "sourceJob": str(row["id"]), "order": position,
                    **({"documents": record["documents"]} if record.get("documents") else {}),
                })
        if whole_allowed:
            # 수집 이후 잘린 근거는 최종 결과의 보호 범위로 확인된 경우에만 재사용할 수 있습니다.
            if snapshot.get("evidence") and (gathered_committed or not snapshot.get("workflow")):
                entry["references"].append({
                    "tag": "answer", "kind": "HISTORY", "id": f"a{position}",
                    "scopes": [scope.stored() for scope in whole_scopes], "sourceJob": str(row["id"]), "order": position,
                    "verified": gathered | {"snapshot": snapshot},
                    **({"documents": documents} if documents else {}),
                })
            if succeeded and complete and row["answer"] is not None:
                entry["question"] = row["question"]
                entry["answer"] = row["answer"]
                entry["scopes"] = whole_scopes
                entry["documents"] = documents
        if entry["references"] or recent and entry["answer"] is not None:
            turns.append(entry)
    return turns


def _classification_input(request: ModelRequest) -> dict[str, JsonValue]:
    return {"text": request.text, "classification": True, "schema": request.schema}


def _classification_request(
    analysis: Analysis, registration: WorkflowRegistration, profiles: tuple[ModelProfile, ...],
    *, owner_system: str | None = None, stored_schema: JsonValue = None,
) -> ModelRequest:
    baseline = build_request(analysis, registration, lambda request: _classification_fits(request, profiles))
    # 이미 준비된 요청은 당시 확정한 flat 스키마와 입력 예산으로 재구성합니다.
    if owner_system is None or stored_schema == baseline.schema:
        return baseline
    incident = incident_request(analysis, registration, baseline, owner_system)
    return incident if incident is not None and _classification_fits(incident, profiles) else baseline


def _classification_fits(request, profiles):
    for profile in profiles:
        try:
            profile.prepare(_classification_input(request))
        except ModelInputError:
            continue
        return True
    return False


def _precedent_query_input(analysis, registration, request, pinned, job):
    corpus = registration.precedents
    owner = job["owner_system"]
    system = pinned.systems[owner]
    if (corpus is None or corpus.owner_system != owner.casefold()
            or not accepts_precedents(analysis, registration, request)
            or job["calls_used"] + 2 > system.call_budget):
        return None
    data = {"items": [mask_question(analysis.text.question)]}
    for name in system.routes.get("query_embedding", ()):
        profile = pinned.profiles[name]
        if profile.embedding is None or profile.embedding.identity != corpus.space:
            continue
        try:
            profile.prepare(data)
        except ModelInputError:
            continue
        return data
    return None


def _selected_precedent_request(analysis, registration, request, profiles, result):
    corpus = registration.precedents
    selected = corpus.select(result) if corpus and accepts_precedents(analysis, registration, request) else ()
    updated = with_precedents(analysis, registration, request, selected, lambda candidate: _classification_fits(candidate, profiles))
    return updated, [row.index for row in selected]


async def prepare_classification(store, job, registration):
    async with store.pool.connection() as db:
        message = await one(db, "SELECT content FROM broker.message WHERE id = %s", (job["request_message_id"],))
        pinned = await runtime(db, job["runtime_revision"])
    question = message["content"]
    host = store.access.host(job["owner_system"])
    rules = [rule for rule in registration.intents.values() if rule.tool in host.tools]

    def candidate_scopes(kind: str, value: str) -> list[Scope]:
        applicable = {rule.tool for rule in rules if rule.target_type == kind}
        # 현재 요청의 참조는 등록 대상과 도구별 승인으로 후보를 만들고 계획에서 다시 결속합니다.
        return [Scope.for_resource(tool, value, host.tools[tool]) for tool in sorted(applicable)]

    candidates, window, zone, reference_time = resolve_references(
        job["request_fields"], registration, job["created_at"], candidate_scopes,
    )
    identity = ExecutionIdentity.from_job(job)
    history_rows = await _history(store, job)
    scopes = [scope for required in candidates.values() for scope in required or ()]
    for row in history_rows:
        dependencies = row["result_dependencies"]
        if row["revision"] != job["revision"]:
            continue
        sources = source_candidates(dependencies, identity.permissions)
        if sources is None:
            continue
        scopes.extend(scope for group in sources for scope in group)
        scopes.extend(_stored_scopes(dependencies.get("hostScopes", [])))
        document = (row["snapshot"] or {}).get("workflow") or row["gathered"]
        scopes.extend(_stored_scopes(scope for part in document["requirements"] for scope in part["scopes"]))
        scopes.extend(_stored_scopes(scope for part in row["plan"]["requirements"]
                                    for values in part.get("inputs", []) for scope in values.get("refScopes", [])))
    checked = await decide_scopes(store.access, identity=identity, purpose=Purpose.HISTORY_USE,
                                  scopes=scopes, expires=identity.deadline)
    references, blocked, blocked_unknown = {}, {}, {}
    for (kind, value), required in candidates.items():
        approved = [scope for scope in dict.fromkeys(required or ()) if checked[scope] == "ALLOW"]
        if not approved:
            target = blocked_unknown if required and aggregate(checked[scope] for scope in required) == "UNKNOWN" else blocked
            target.setdefault(kind, []).append(fingerprint(value))
            continue
        key = f"r{len(references) + 1}"
        references[key] = {"id": key, "kind": "REQUEST", "tag": "target", "type": kind, "value": value,
                           "scopes": [scope.stored() for scope in approved]}
    if window is not None:
        references["t1"] = {"id": "t1", "kind": "REQUEST", "tag": "period", "value": list(window), "scopes": []}
    history = await _prompt_history(store, job, registration, history_rows, checked)
    references.update((ref["id"], ref) for turn in history for ref in turn["references"])
    context = approved_context(references, zone, reference_time)
    analysis = analyze(question, registration, context, ADMITTED_DECISIONS)
    profiles = tuple(pinned.profiles[name] for name in pinned.systems[job["owner_system"]].routes[CLASSIFICATION])
    request = _classification_request(analysis, registration, profiles, owner_system=job["owner_system"])
    data = _classification_input(request)
    # 판단 선택지가 참조 값을 담을 수 있어 승인된 참조 전체의 보호 범위를 결속합니다.
    model_scopes = list(dict.fromkeys(scope for ref in references.values() for scope in _stored_scopes(ref["scopes"])))
    history_documents = [document for ref in references.values() for document in ref.get("documents", [])]
    async with store.pool.connection() as db, db.transaction():
        live = await _current(db, store, job)
        if live is None:
            return False
        stage = await _stage(db, job, PREPARATION)
        if stage["state"] != "PENDING":
            return stage["state"] == "CONFIRMED"
        query = _precedent_query_input(analysis, registration, request, pinned, live)
        if query is None:
            await _add_stage(db, job, CLASSIFICATION, CLASSIFICATION, data)
        else:
            corpus = registration.precedents
            await _add_stage(db, job, PRECEDENT_QUERY_STAGE, "query_embedding", query)
            await _add_stage(db, job, PRECEDENT_SELECTION_STAGE, "local",
                             {"assetSha256": corpus.sha256, "space": corpus.space})
        await _save(db, job, PREPARATION, {"question": question, "references": references, "blocked": blocked,
                                          "blockedUnknown": blocked_unknown, "referenceOrder": list(references),
                                          "analysisDigest": fingerprint(request.text),
                                          "modelScopes": [scope.stored() for scope in model_scopes],
                                          **({"precedentSelection": True} if query is not None else {}),
                                          **({"modelDocuments": history_documents} if history_documents else {})})
    return True


def _prepared_analysis(job, registration, preparation):
    refs = preparation["references"]
    order = preparation.get("referenceOrder")
    if (not isinstance(order, list) or any(not isinstance(item, str) for item in order)
            or len(order) != len(refs) or set(order) != refs.keys()):
        raise ContractError("분류에 송신한 참조 순서를 확인할 수 없습니다")
    refs = {key: refs[key] for key in order}
    _, _, zone, reference_time = resolve_references(
        job["request_fields"], registration, job["created_at"], lambda _type, _value: (),
    )
    context = approved_context(refs, zone, reference_time)
    return analyze(preparation["question"], registration, context, ADMITTED_DECISIONS), refs


def _reconstruct_precedents(analysis, registration, request, profiles, preparation, query, selection, owner):
    corpus = registration.precedents
    if (corpus is None or corpus.owner_system != owner.casefold()
            or selection["input"] != {"assetSha256": corpus.sha256, "space": corpus.space}
            or query is None or query["state"] not in {"CONFIRMED", "FAILED"}
            or query["input"] != {"items": [mask_question(analysis.text.question)]}
            or not accepts_precedents(analysis, registration, request)
            or fingerprint(request.text) != preparation.get("analysisDigest")):
        raise ContractError("등록 선례 질의와 분류 준비 입력을 확인할 수 없습니다")
    result = query["result"] if query["state"] == "CONFIRMED" else None
    updated, selected = _selected_precedent_request(analysis, registration, request, profiles, result)
    return updated, {"indices": selected, "analysisDigest": fingerprint(updated.text)}


async def complete_precedent_classification(store, job, registration, preparation):
    async with store.pool.connection() as db:
        query = await _stage(db, job, PRECEDENT_QUERY_STAGE)
        selection = await _stage(db, job, PRECEDENT_SELECTION_STAGE)
        pinned = await runtime(db, job["runtime_revision"])
    if selection is None or query is None or query["state"] not in {"CONFIRMED", "FAILED"}:
        return False
    analysis, _ = _prepared_analysis(job, registration, preparation)
    profiles = tuple(pinned.profiles[name] for name in pinned.systems[job["owner_system"]].routes[CLASSIFICATION])
    base = _classification_request(analysis, registration, profiles, owner_system=job["owner_system"])
    updated, evidence = await asyncio.to_thread(_reconstruct_precedents, analysis, registration, base, profiles,
                                               preparation, query, selection, job["owner_system"])
    async with store.pool.connection() as db, db.transaction():
        if await _current(db, store, job) is None:
            return False
        current = await _stage(db, job, PRECEDENT_SELECTION_STAGE)
        if current["state"] == "CONFIRMED":
            return current["result"] == evidence and await _stage(db, job, CLASSIFICATION) is not None
        if current != selection or await _stage(db, job, PRECEDENT_QUERY_STAGE) != query:
            raise ContractError("선례 확정 중 저장 단계가 바뀌었습니다")
        await _add_stage(db, job, CLASSIFICATION, CLASSIFICATION, _classification_input(updated))
        await _save(db, job, PRECEDENT_SELECTION_STAGE, evidence)
    return True


async def authorize_classification(store, job, phase, approval, timeout):
    prepared = phase["result"]
    documents = prepared.get("modelDocuments", [])
    if "modelScopes" in prepared:
        scopes = _stored_scopes(prepared["modelScopes"])
    else:
        # 이전 준비 단계에서는 전송한 보호 문맥의 범위를 모두 참조에 저장했습니다.
        scopes = list(dict.fromkeys(scope for ref in prepared["references"].values()
                                    for scope in _stored_scopes(ref["scopes"])))
    return await authorize_model_input(store, job, approval, timeout, scopes, documents)


async def authorize_model_input(store, job, approval, timeout, scopes, documents, sources=()):
    alternatives, source_verdict = await current_source_scopes(store, job, list(sources), Purpose.QUERY_RESULT)
    if source_verdict != "ALLOW":
        return source_verdict
    scopes = list(dict.fromkeys(scopes + alternatives))
    identity = ExecutionIdentity.from_job(job)
    try:
        expires = identity.deadline_bound(datetime.now(UTC) + timedelta(seconds=timeout + 2))
    except (ValueError, OverflowError, OSError):
        if scopes:
            return "UNKNOWN"
        expires = min(identity.deadline, datetime.now(UTC) + timedelta(seconds=5))
    async with store.pool.connection() as db, db.transaction():
        if (await _current(db, store, job) is None
                or not await references_current(db, identity.system_id, documents, identity.permissions)):
            return "DENY"
        inserted = await db.execute("""
            INSERT INTO broker.workflow_model_approval
                (call_id, attempt, ownership, input_digest, scopes_digest, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, (approval.call_id, approval.attempt, approval.ownership, approval.digest,
                  fingerprint([scope.stored() for scope in scopes]), expires))
        if inserted.rowcount != 1:
            return "DENY"
        if documents:
            row = await one(db, "SELECT generation FROM broker.rag_state WHERE system_id = %s", (identity.system_id,))
            await db.execute("INSERT INTO broker.rag_model_approval VALUES (%s,%s,%s,%s)",
                             (approval.call_id, approval.attempt, approval.generation,
                              Jsonb({"documents": documents, "policyGeneration": row["generation"]})))
    boundary = uuid5(approval.call_id, str(approval.attempt))
    verdict = await approve_use(store.access, identity, Purpose.MODEL_SEND, boundary, scopes,
                                expires=expires, input_digest=approval.digest) if scopes else None
    if verdict is not None and verdict.verdict != "ALLOW":
        return verdict.verdict
    async with store.pool.connection() as db, db.transaction():
        if (await _current(db, store, job) is None
                or not await references_current(db, identity.system_id, documents, identity.permissions)):
            return "DENY"
        saved = await db.execute("""
            UPDATE broker.workflow_model_approval SET approved = true, decision_id = %s, policy_revision = %s
            WHERE call_id = %s AND attempt = %s AND ownership = %s AND input_digest = %s
              AND NOT approved AND expires_at > clock_timestamp()
            """, (verdict.decision_id if verdict else None, verdict.policy_revision if verdict else None,
                  approval.call_id, approval.attempt, approval.ownership, approval.digest))
        return "ALLOW" if saved.rowcount == 1 else "UNKNOWN"


async def plan_requirements(store, job, registration, preparation, raw):
    analysis, refs = _prepared_analysis(job, registration, preparation)
    async with store.pool.connection() as db:
        pinned = await runtime(db, job["runtime_revision"])
        stage = await _stage(db, job, CLASSIFICATION)
        selection = await _stage(db, job, PRECEDENT_SELECTION_STAGE) if preparation.get("precedentSelection") is True else None
        query = await _stage(db, job, PRECEDENT_QUERY_STAGE) if selection is not None else None
    profiles = tuple(pinned.profiles[name] for name in pinned.systems[job["owner_system"]].routes[CLASSIFICATION])
    if stage is None or not isinstance(stage["input"], dict):
        raise ContractError("분류에 송신한 입력과 재구성한 입력이 다릅니다")
    try:
        request = _classification_request(analysis, registration, profiles, owner_system=job["owner_system"],
                                          stored_schema=stage["input"].get("schema"))
    except ValueError as error:
        if str(error) != "INPUT_BUDGET_EXCEEDED":
            raise
        raise ContractError("분류에 송신한 입력을 같은 예산에서 재현할 수 없습니다") from error
    expected_digest = preparation.get("analysisDigest")
    if preparation.get("precedentSelection") is True and selection is None:
        raise ContractError("저장된 분류 선례 단계가 없습니다")
    if selection is not None:
        request, evidence = await asyncio.to_thread(_reconstruct_precedents, analysis, registration, request, profiles,
                                                    preparation, query, selection, job["owner_system"])
        if selection["state"] != "CONFIRMED" or selection["result"] != evidence:
            raise ContractError("저장된 분류 선례와 재구성 결과가 다릅니다")
        expected_digest = evidence["analysisDigest"]
    if (_classification_input(request) != stage["input"] or fingerprint(request.text) != expected_digest):
        raise ContractError("분류에 송신한 입력과 재구성한 입력이 다릅니다")
    try:
        verdict = parse_verdict(raw, analysis, registration, request=request)
    except VerdictError as error:
        raise ContractError("분류 판정 계약을 충족하지 않습니다") from error
    graph = decide(analysis, verdict, registration)
    result = to_plan(graph, analysis.text, registration, refs, preparation["blocked"],
                     preparation.get("blockedUnknown", {}), job["id"], job["request_fields"].get("options") or {})
    # 분류 뒤에 철회된 자료는 계획에 남기되 어떠한 실행 입력에도 사용하지 않습니다.
    identity = ExecutionIdentity.from_job(job)
    checked = await decide_scopes(
        store.access, identity=identity, purpose=Purpose.HISTORY_USE, expires=identity.deadline,
        scopes=_stored_scopes(scope for ref in refs.values() for scope in ref["scopes"]),
    )
    revoked = {}
    for key, ref in refs.items():
        verdict = (_verdict(ref["scopes"], checked)
                   if await _documents_current(store, job, ref.get("documents", [])) else "DENY")
        if verdict != "ALLOW":
            revoked[key] = verdict
    if result.get("answer") and result["answer"]["id"] in revoked:
        result["error"] = ("PERMISSION_UNAVAILABLE" if revoked[result["answer"]["id"]] == "UNKNOWN" else "PLAN_INVALID")
        result["answer"] = None
    for item in result["requirements"]:
        if item["index"] is None:
            continue
        need = graph.needs[item["index"]]
        # 특수 의도는 to_plan에서 업무 입력을 만들지 않으므로 보호 참조를 실행 입력으로 결속하지 않습니다.
        if need.intent in SPECIAL_INTENTS:
            continue
        slots = need.operation.operands if need.operation else (need,)
        for values, operand in zip(item["inputs"], slots, strict=True):
            keys = {key for key in (operand.target.ref, operand.period.start.ref, operand.period.end.ref,
                                    need.resume.ref) if key is not None}
            if keys & revoked.keys():
                values["error"] = permission_error(aggregate(revoked[key] for key in keys if key in revoked))
                values["target"] = values["period"] = None
            values["refScopes"] = list({Scope.load(scope): scope for key in sorted(keys) if key in refs
                                       for scope in refs[key]["scopes"]}.values())
            values["refDocuments"] = [document for key in sorted(keys) if key in refs
                                      for document in refs[key].get("documents", [])]
    return result


def _value(row, path):
    value = row["values"]
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _data_facts(result, rule, requested, target, period):
    complete = (result["status"] in {"SUCCESS", "EMPTY"} and not result["warnings"] and not result["missingFields"]
                and not any((result["retention"] or {}).values()))
    scopes = result["scopes"]
    facts = {}
    for output_id in requested:
        output = rule.outputs[output_id]
        values = []
        if output.evidence == "count" and complete:
            values.append({"value": len(result["items"]), "row": None, "scopes": scopes,
                           "rowIds": [item["ref"] for item in result["items"]], "field": output_id,
                           "observedAt": result.get("observedAt")})
        if output.path is not None:
            for item in result["items"]:
                value = _value(item, output.path)
                if value is None:
                    continue
                if output.kind == "instant" and period and not _time(period[0], UTC) <= _time(value, UTC) < _time(period[1], UTC):
                    complete = False
                    continue
                protected = [scope for scope in scopes if scope["rowId"] is None or scope["rowId"] == item["ref"]
                             and scope["fieldId"] in {None, output.path}]
                if any(scope["rowId"] == item["ref"] and scope["fieldId"] == output.path for scope in protected):
                    values.append({"value": value, "row": item["ref"], "scopes": protected,
                                   "field": output.path, "sourceValue": _value(item, output.path),
                                   "observedAt": result.get("observedAt")})
        if values:
            facts[output_id] = {"values": values, "unit": output.unit, "kind": output.kind,
                                "complete": complete and (output.evidence == "count" or len(values) == len(result["items"])),
                                "source": rule.source, "target": target, "period": period, "label": output.description,
                                "displayValues": dict(output.display_values),
                                "completeScopes": scopes if complete else []}
    return facts


def _event_records(result, rule, target, period):
    if not rule.relation_fields or result["status"] not in USABLE:
        return []
    records = []
    for item in result["items"]:
        fields = {name: _value(item, path) for name, path in rule.relation_fields.items()}
        if (not all(isinstance(fields[name], str) and fields[name] for name in ("incident", "target", "observation", "time"))
                or target is not None and fields["target"] != target
                or period and not _time(period[0], UTC) <= _time(fields["time"], UTC) < _time(period[1], UTC)):
            continue
        protected = [scope for scope in result["scopes"] if scope["rowId"] == item["ref"]
                     and scope["fieldId"] in set(rule.relation_fields.values())]
        if not {rule.relation_fields[name] for name, value in fields.items() if value} <= {item["fieldId"] for item in protected}:
            continue
        records.append({"record": fields, "paths": dict(rule.relation_fields), "scopes": protected,
                        "tool": rule.source, "row": item["ref"]})
    return records


def _selected(bind, completed, question, rule):
    producer = completed.get(bind["producerNeed"])
    if not producer:
        return None
    facts = [item["facts"][bind["output"]] for item in producer["inputs"] if bind["output"] in item.get("facts", {})]
    if len(facts) != 1:
        return None
    fact = facts[0]
    values, selector = fact["values"], bind["selector"]
    if selector == "ONLY":
        if len(values) != 1 or not fact["complete"]:
            return None
        chosen = values[0]
    else:
        if not fact["complete"] or not fact["period"]:
            return None
        ordered = sorted(values, key=lambda row: _time(row["value"], UTC), reverse=selector == "LATEST")
        if len(ordered) > 1 and _time(ordered[0]["value"], UTC) == _time(ordered[1]["value"], UTC):
            return None
        chosen = ordered[0]
    value = chosen["value"]
    minutes = bind.get("offsetMinutes")
    if type(minutes) is not int or abs(minutes) > rule.max_offset:
        return None
    if minutes:
        seconds, nanos = _time(value, UTC)
        value = _canonical_time((seconds + minutes * 60, nanos))
    return value, chosen["scopes"] + fact["completeScopes"], {
        "producer": producer["id"], "output": bind["output"], "selector": selector,
        "row": chosen["row"], "source": fact["source"], "unit": fact["unit"], "kind": fact["kind"],
        "offset": minutes, "value": value, "revision": producer["revision"],
        **({"documents": chosen["documents"]} if chosen.get("documents") else {}),
    }


def _call_inputs(item, values, rule, completed, question):
    scopes = list(values["refScopes"])
    bindings = {}
    target, period = values["target"], values["period"]
    for index, condition in enumerate(item.get("conditions", [])):
        matched = _selected(condition, completed, question, rule)
        if matched is None or type(matched[0]) is not type(condition["equals"]) or matched[0] != condition["equals"]:
            return None
        _, protected, binding = matched
        scopes.extend(protected)
        bindings[f"condition/{index}"] = binding
    if isinstance(target, dict):
        selection = _selected(target["ref"], completed, question, rule)
        if selection is None:
            return None
        target, protected, bindings["target"] = selection
        scopes.extend(protected)
    if isinstance(period, dict):
        edges = []
        for label in ("from", "to"):
            edge = period[label]
            if isinstance(edge, dict):
                selected = _selected(edge["binding"], completed, question, rule)
                if selected is None:
                    return None
                edge, protected, bindings[label] = selected
                scopes.extend(protected)
            edges.append(edge)
        period = edges
    if not _valid_window(period, rule.max_minutes):
        return None
    arguments = {rule.resource_argument: target} if rule.resource_argument else {}
    if period:
        arguments.update(zip(("from", "to"), period))
    targets = [{"type": rule.target_type, "ref": target}] if target is not None else []
    documents = list(values.get("refDocuments", [])) + [ref for bound in bindings.values()
                                                          for ref in bound.get("documents", [])]
    return {"tool": rule.tool, "arguments": arguments, "targets": targets, "target": target, "period": period,
            "bindings": bindings, "scopes": list({Scope.load(scope): scope for scope in scopes}.values()),
            **({"documents": documents} if documents else {})}


async def _execute_call(store, job, registration, requirement, position, request):
    name = f"{CALL_PREFIX}{requirement['index']}/{position}"
    if request.get("supplement"):
        name += "/supplement"
    boundary = uuid5(job["id"], name)
    async with store.pool.connection() as db, db.transaction():
        if await _current(db, store, job) is None:
            return QueryResult("SOURCE_UNAVAILABLE").stored()
        prior = await _stage(db, job, name)
        if prior and prior["state"] == "CONFIRMED":
            return prior["result"]
        if not prior:
            rows = await (await db.execute("""
                SELECT input->>'tool' AS tool, count(*) AS count FROM broker.job_stage
                 WHERE job_id = %s AND starts_with(stage, %s) GROUP BY 1
                """, (job["id"], CALL_PREFIX))).fetchall()
            counts = {row["tool"]: row["count"] for row in rows}
            if (sum(counts.values()) >= registration.max_tools
                    or counts.get(request["tool"], 0) >= registration.max_per_tool):
                return QueryResult("CALL_LIMIT").stored()
            if request.get("supplement"):
                used = await one(db, """
                    SELECT count(*) AS count FROM broker.job_stage WHERE job_id = %s AND input->>'supplement' = 'true'
                    """, (job["id"],))
                if used["count"] >= registration.max_supplements:
                    return QueryResult("CALL_LIMIT").stored()
            await _add_stage(db, job, name, "local", request)
        elif prior["input"] != request:
            return QueryResult("WORKER_INTERRUPTED").stored()
        sent = await one(db, "SELECT state, result FROM broker.host_query WHERE boundary_id = %s", (boundary,))
        if sent and sent["state"] == "SENDING":
            await db.execute("""
                UPDATE broker.host_query SET state = 'REMOTE_UNKNOWN', ended_at = clock_timestamp()
                WHERE boundary_id = %s AND state = 'SENDING'
                """, (boundary,))
        if sent:
            result = sent["result"] if sent["state"] == "COMPLETED" else QueryResult("WORKER_INTERRUPTED").stored()
            await _save(db, job, name, result)
            return result
    identity = ExecutionIdentity.from_job(job)
    result = await store.hosts.query(identity, request["tool"], request["arguments"], request["targets"], boundary,
                                     dependency_scopes=tuple(_stored_scopes(request["scopes"])),
                                     document_dependencies=request.get("documents", ()))
    async with store.pool.connection() as db, db.transaction():
        if await _current(db, store, job) is not None:
            await _save(db, job, name, result.stored())
    return result.stored()


def _compare(requirement, operands):
    operation = requirement["operation"]
    if operation is None or not operands:
        return None
    values = [{"role": operand.get("role"), "fact": next(iter(operand.get("facts", {}).values()), None)}
              for operand in operands]
    if any(item["fact"] is None or not item["fact"]["complete"] or len(item["fact"]["values"]) != 1 for item in values):
        return None
    if len({(item["fact"]["unit"], item["fact"]["source"], item["fact"]["kind"]) for item in values}) != 1:
        return None
    operands = [item["fact"]["values"][0]["value"] for item in values]
    if operation == "SUM" and all(type(value) is int for value in operands):
        return sum(operands)
    if operation == "DIFFERENCE" and all(type(value) is int for value in operands):
        return next(item["fact"]["values"][0]["value"] for item in values if item["role"] == "COMPARAND") - next(
            item["fact"]["values"][0]["value"] for item in values if item["role"] == "BASELINE")
    return operands if operation == "COMPARE" else None


async def _execute_need(store, job, registration, item, completed, question):
    rule = registration.intents.get(item["intent"])
    need = {"id": item["id"], "intent": item["intent"], "revision": job["revision"], "inputs": [], "facts": {},
            "requested": item["outputs"] + item["missingOutputs"], "scopes": [], "error": item.get("error"),
            "clarification": [], "operation": item["operation"] if item["index"] is not None else None}
    if need["error"] not in {None, "UNSUPPORTED", "OUT_OF_SCOPE"} or item["missingOutputs"]:
        need["clarification"] = (["outputs"] if item["missingOutputs"] else ["requirement"])
    if rule is None or need["error"]:
        return need
    if rule.source_permissions:
        need["sources"] = registered_sources(store, job, rule)
        _, verdict = await current_source_scopes(store, job, need["sources"], Purpose.QUERY_RESULT)
        if verdict != "ALLOW":
            return need | {"error": permission_error(verdict)}
    if rule.document:
        return document_result(job, rule, item, {"error": "RAG_UNAVAILABLE"})
    if rule.action == "INVESTIGATE":
        need["investigation"] = True

    async def operand(position, values):
        error = values["error"]
        if error:
            return {"status": error, "target": values["target"], "period": values["period"], "facts": {}, "scopes": []}
        request = _call_inputs(item, values, rule, completed, question)
        if request is None:
            return {"status": "DEPENDENCY_UNVERIFIED", "target": None, "period": None, "facts": {}, "scopes": []}
        result = await _execute_call(store, job, registration, item, position, request)
        primary = result["status"]
        source = rule
        if primary in {"SOURCE_UNAVAILABLE", "TIMEOUT"} and item.get("supplementalTool"):
            alternate = request | {"tool": item["supplementalTool"], "supplement": True}
            alternative = await _execute_call(store, job, registration, item, position, alternate)
            if alternative["status"] in USABLE:
                result = alternative
                source = replace(rule, source=alternate["tool"])
        requested = [values["output"]] if values["output"] else item["outputs"]
        facts = _data_facts(result, source, requested, request["target"], request["period"]) if result["status"] in USABLE else {}
        selector = item.get("displaySelector")
        if selector:
            for name, fact in facts.items():
                if fact["kind"] == "instant" and selector in source.outputs[name].selectors:
                    fact["displaySelector"] = selector
        if request.get("documents"):
            for fact in facts.values():
                for value in fact["values"]:
                    value["documents"] = request["documents"]
                    value["scopes"] = list({Scope.load(scope): scope for scope in value["scopes"] + request["scopes"]}.values())
        events = _event_records(result, source, request["target"], request["period"])
        return {"status": result["status"], "target": request["target"], "period": request["period"],
                "bindings": request["bindings"], "facts": facts, "role": values["role"],
                "inputScopes": request["scopes"],
                **({"eventRecords": events} if events else {}),
                **({"documents": request["documents"]} if request.get("documents") else {}),
                "scopes": list({Scope.load(scope): scope for scope in request["scopes"] + result["scopes"]}.values()),
                "warnings": result["warnings"], "retention": result["retention"], "missingFields": result["missingFields"],
                "initialStatus": primary}

    # 같은 도구 상한의 왼쪽 피연산자 우선순위를 보존합니다.
    for position, values in enumerate(item["inputs"]):
        result = await operand(position, values)
        need["inputs"].append(result)
        need["scopes"].extend(result["scopes"])
        if result.get("documents"):
            need.setdefault("documents", []).extend(result["documents"])
        need["facts"].update(result["facts"])
        failure = result["status"]
        if failure in {"RESOURCE_NOT_FOUND", "TIME_WINDOW_REQUIRED"}:
            field = "target" if failure == "RESOURCE_NOT_FOUND" else "period"
            need["clarification"].append(field)
            if field == "target" and result["period"] is not None:
                need["confirmedPeriod"] = result["period"]
        if failure not in {"SUCCESS", "EMPTY"}:
            if failure == "PERMISSION_UNAVAILABLE" or "PERMISSION_UNAVAILABLE" in result.get("warnings", []):
                need["error"] = "PERMISSION_UNAVAILABLE"
            else:
                need["error"] = need["error"] or failure
    need["comparison"] = _compare(item, need["inputs"])
    if item["operation"] and need["comparison"] is None and need["error"] is None:
        need["error"] = "DEPENDENCY_UNVERIFIED"
    if not item["operation"] and item["outputs"] and not set(item["outputs"]) <= need["facts"].keys():
        if any(result["status"] != "EMPTY" for result in need["inputs"]):
            # 읽은 자료에 요청 산출물이 없으면(값 없음·필드 차단) 확인 불가인 일부 결과이며 선행값·보존 범위 실패가 아닙니다.
            need["error"] = need["error"] or "PARTIAL"
    return need


async def gather_requirements(store, job, registration, planned, question, drive=None):
    if planned["error"]:
        return {"error": planned["error"], "overflow": planned.get("overflow", False), "requirements": [], "hasFacts": False,
                "permissionUnavailable": planned["error"] == "PERMISSION_UNAVAILABLE"}
    if planned["answer"]:
        prior = planned["answer"]["verified"]
        return {"error": None, "requirements": prior["requirements"], "hasFacts": prior["hasFacts"],
                "restyled": planned["presentation"], "restyledScopes": planned["answer"]["scopes"],
                "restyledSnapshot": prior.get("snapshot")}
    document_tools = {source.tool for source in store.access.document_sources(job["owner_system"])}
    if any((registration.intents.get(item["intent"]) and registration.intents[item["intent"]].document)
           or item.get("optionalDocument") in document_tools for item in planned["requirements"]):
        return await gather_documents(store, job, registration, planned, question, drive, document_tools)
    completed = {}
    pending = {index: item for index, item in enumerate(planned["requirements"])}
    if registration.comparison == "serial":
        while pending:
            index = next((index for index, item in pending.items() if set(item["dependsOn"]) <= completed.keys()), None)
            if index is None:
                raise ContractError("선행 요구 계획에 순환이 있습니다")
            completed[index] = await _execute_need(store, job, registration, pending.pop(index), completed, question)
    else:
        async with asyncio.TaskGroup() as group:
            running = {}
            while pending or running:
                ready = [(index, item) for index, item in pending.items() if set(item["dependsOn"]) <= completed.keys()]
                for index, item in ready:
                    running[group.create_task(_execute_need(store, job, registration, item, completed, question))] = index
                    del pending[index]
                if not running:
                    raise ContractError("선행 요구 계획에 순환이 있습니다")
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    completed[running.pop(task)] = task.result()
    needs = [completed[index] for index in sorted(completed)]
    return {"error": None, "requirements": needs, "hasFacts": any(need["facts"] for need in needs)}


def public_requirement_status(error):
    return {"PERMISSION_UNAVAILABLE": "SOURCE_UNAVAILABLE", "OUT_OF_SCOPE": "UNSUPPORTED"}.get(error, error or "SUCCESS")


def outside_scope_notice(needs, text=None):
    if any(need["error"] == "OUT_OF_SCOPE" for need in needs):
        return "\n".join(part for part in (text, OUT_OF_SCOPE_TEXT) if part)
    return text


def public_outcome(gathered):
    from .answers import instant_for_display

    if gathered.get("permissionUnavailable"):
        return access_failure("UNKNOWN")
    needs = gathered["requirements"]
    supplements = [need["supplement"] for need in needs if "supplement" in need]
    outside = any(need["error"] == "OUT_OF_SCOPE" for need in needs)
    errors = [need["error"] for need in needs + supplements if need["error"] not in {None, "OUT_OF_SCOPE"}]
    clarification = [field for need in needs for field in need["clarification"]]
    deps = list({Scope.load(scope): scope for scope in
                 gathered.get("restyledScopes", []) + [scope for need in needs + supplements for scope in need["scopes"]]}.values())
    source = {"hostScopes": deps} if deps else {}
    sources = [entry for need in needs + supplements if need["scopes"] for entry in need.get("sources", [])]
    if sources:
        source["sources"] = sources
    documents = list({(ref["bucket"], ref["objectKey"], ref["revision"], ref["aclRevision"]): ref
                      for need in needs + supplements for ref in need.get("documents", [])}.values())
    if documents:
        source["documents"] = documents
    parents = list({(row["bucket"], row["objectKey"], row["revision"], row["section"], row["lineFrom"]): row
                    for need in [need for need in needs if need["facts"]] + supplements
                    for row in need.get("parents", [])}.values())[:6]
    citations = [{"number": index, "evidenceId": f"e{index}", "sourceType": "DOCUMENT",
                  "location": {key: row[key] for key in ("bucket", "objectKey", "revision", "section", "lineFrom", "lineTo")},
                  "title": f"{row['title']} > {row['section']}"} for index, row in enumerate(parents, start=1)]
    evidence = [{"evidenceId": cite["evidenceId"], "sourceType": "DOCUMENT", "location": cite["location"],
                 "title": cite["title"], "text": row["body"]} for cite, row in zip(citations, parents, strict=True)]
    def payload(kind, text):
        result = {"answer": {"kind": kind, "text": text, "citations": citations, "sentences": []}}
        if evidence:
            result["evidence"] = evidence
        if outside or supplements or any(need.get("investigation") or need.get("documents") or
                              need["error"] in {"RAG_INSUFFICIENT", "RAG_UNAVAILABLE", "PERMISSION_UNAVAILABLE"} for need in needs):
            result["requirements"] = []
            for need in needs:
                report = {"id": need["id"], "intent": need["intent"], "status": public_requirement_status(need["error"])}
                if need.get("investigation"):
                    report["observations"] = {name: [instant_for_display(value["value"]) if fact["kind"] == "instant" else value["value"]
                                                      for value in fact["values"]]
                                              for name, fact in need["facts"].items()}
                    if need.get("supplement"):
                        report["documentStatus"] = public_requirement_status(need["supplement"]["error"])
                result["requirements"].append(report)
        return result
    if (not gathered["hasFacts"] and "PERMISSION_UNAVAILABLE" in errors
            and set(errors) <= {"DENIED", "PERMISSION_UNAVAILABLE", "SOURCE_UNAVAILABLE", "RAG_UNAVAILABLE"}):
        outcome = access_failure("UNKNOWN")
        if outside:
            text = outside_scope_notice(needs, outcome.assistant_text)
            return replace(outcome, assistant_text=text, payload=payload("NO_EVIDENCE", text))
        details = payload("NO_EVIDENCE", outcome.assistant_text).get("requirements")
        return replace(outcome, payload=outcome.payload | {"requirements": details}) if details else outcome
    if gathered["error"] or clarification or (not needs and not gathered.get("restyled")):
        code = gathered["error"] or next((error for error in errors if error in {"RESOURCE_NOT_FOUND", "TIME_WINDOW_REQUIRED"}), "PLAN_INVALID")
        if gathered["hasFacts"] and "PERMISSION_UNAVAILABLE" in errors:
            text = PARTIAL_PERMISSION_TEXT
        else:
            text = OVERFLOW_QUESTION if gathered.get("overflow") else CLARIFICATION_QUESTION
        followup = {"reason": code, "fields": list(dict.fromkeys(clarification)) or ["requirement"]}
        text = outside_scope_notice(needs, text)
        answer = payload("PARTIAL" if gathered["hasFacts"] else "NO_EVIDENCE", text)
        if gathered["hasFacts"]:
            return Outcome("PARTIAL", "PARTIAL", payload=answer, clarification=followup,
                           assistant_text=text, source_dependencies=source)
        return Outcome("FAILED", "FAILED", code, answer, followup, text)
    if errors and not gathered["hasFacts"]:
        if set(errors) == {"UNSUPPORTED"}:
            text = outside_scope_notice(needs, "설정 변경이나 작업 실행은 지원하지 않습니다.")
            return Outcome("SUCCEEDED", "UNSUPPORTED", payload=payload("NO_EVIDENCE", text), assistant_text=text)
        if "WORKER_INTERRUPTED" in errors:
            if outside:
                text = outside_scope_notice(needs, "자료 조회를 완료하지 못했습니다.")
                return Outcome("FAILED", "FAILED", "WORKER_INTERRUPTED", payload=payload("NO_EVIDENCE", text), assistant_text=text)
            return Outcome("FAILED", "FAILED", "WORKER_INTERRUPTED")
        if set(errors) == {"RAG_INSUFFICIENT"}:
            text = outside_scope_notice(needs, "질문에 답할 등록 문서 근거가 부족합니다.")
            return Outcome("SUCCEEDED", "EMPTY", payload=payload("NO_EVIDENCE", text), assistant_text=text)
        if set(errors) <= {"PARTIAL", "DEPENDENCY_UNVERIFIED", "OUT_OF_RETENTION"} and ("PARTIAL" in errors or any(
                operand["status"] in {"PARTIAL", "OUT_OF_RETENTION"} for need in needs for operand in need["inputs"])):
            retention = any("RETENTION_UNVERIFIED" in operand.get("warnings", []) for need in needs for operand in need["inputs"])
            text = ("보존 범위가 확인되지 않아 요청하신 자료를 확정할 수 없습니다." if retention
                    else "현재 확인된 관측만으로 요청하신 내용을 알 수 없습니다.")
            text = outside_scope_notice(needs, text)
            return Outcome("PARTIAL", "PARTIAL", payload=payload("NO_EVIDENCE", text), assistant_text=text,
                           source_dependencies=source)
        if "RAG_UNAVAILABLE" in errors:
            text = outside_scope_notice(needs, "문서 검색을 완료할 수 없습니다.")
            return Outcome("FAILED", "SOURCE_UNAVAILABLE", payload=payload("NO_EVIDENCE", text), assistant_text=text)
        if outside:
            outcome = access_failure("DENY") if set(errors) == {"DENIED"} else None
            text = outside_scope_notice(needs, outcome.assistant_text if outcome else "자료를 확인하는 중 문제가 발생했습니다.")
            return Outcome("FAILED", outcome.result_status if outcome else "SOURCE_UNAVAILABLE",
                           payload=payload("NO_EVIDENCE", text), assistant_text=text)
        return Outcome("FAILED", "DENIED" if set(errors) == {"DENIED"} else "SOURCE_UNAVAILABLE")
    if errors:
        text = ("보존 범위가 확인되지 않아 일부 시각 또는 후속 조회를 확정할 수 없습니다."
                if "DEPENDENCY_UNVERIFIED" in errors or any("RETENTION_UNVERIFIED" in operand.get("warnings", ())
                                                             for need in needs for operand in need["inputs"])
                else "일부 자료를 확인할 수 없습니다.")
        if "PERMISSION_UNAVAILABLE" in errors:
            text = PARTIAL_PERMISSION_TEXT
        elif "RAG_UNAVAILABLE" in errors:
            text = "문서 검색을 완료할 수 없어 확인된 자료만 표시합니다."
        elif supplements:
            text = "확인된 장애 관측을 표시합니다. 등록 문서로 확인하지 못한 범위가 있습니다."
        text = outside_scope_notice(needs, text)
        return Outcome("PARTIAL", "PARTIAL", payload=payload("PARTIAL", text), assistant_text=text, source_dependencies=source)
    help_text = "등록된 정보의 조회, 용어 설명과 사용법을 질문할 수 있습니다."
    if outside:
        if all(need["error"] == "OUT_OF_SCOPE" for need in needs):
            return Outcome("SUCCEEDED", "UNSUPPORTED", payload=payload("NO_EVIDENCE", OUT_OF_SCOPE_TEXT),
                           assistant_text=OUT_OF_SCOPE_TEXT)
        text = None if gathered["hasFacts"] else "확인된 자료가 없습니다."
        if all(need["intent"] in {"GENERAL_HELP", "OUT_OF_SCOPE"} for need in needs):
            text = help_text
        text = outside_scope_notice(needs, text)
        return Outcome("PARTIAL", "PARTIAL", payload=payload("PARTIAL", text), assistant_text=text, source_dependencies=source)
    if needs and all(need["intent"] == "GENERAL_HELP" for need in needs):
        return Outcome("SUCCEEDED", "SUCCESS", payload=payload("NO_EVIDENCE", help_text), assistant_text=help_text)
    if not gathered["hasFacts"]:
        text = "확인된 자료가 없습니다."
        return Outcome("SUCCEEDED", "EMPTY", payload={
            "answer": {"kind": "NO_EVIDENCE", "text": text, "citations": [], "sentences": []},
        }, assistant_text=text, source_dependencies=source)
    investigation = any(need.get("investigation") for need in needs)
    text = ("확인된 장애 관측을 표시합니다. 장애 원인은 확인되지 않았습니다."
            if investigation else "요청한 자료 조회를 완료했습니다.")
    return Outcome("SUCCEEDED", "SUCCESS", payload=payload("ANSWER", text) if parents or investigation else {},
                   assistant_text=text, source_dependencies=source)


def _verdict(scopes, verdicts):
    return aggregate(verdicts[Scope.load(scope)] for scope in scopes)


async def _current_results(store, job, gathered):
    identity = ExecutionIdentity.from_job(job)
    records = gathered["requirements"]
    candidates = [source_candidates(record, identity.permissions) for record in records]
    stored = list(gathered.get("restyledScopes", []))
    for record in records:
        stored.extend(record["scopes"])
        for operand in record["inputs"]:
            stored.extend(operand["scopes"])
            stored.extend(operand.get("inputScopes", []))
            for fact in operand.get("facts", {}).values():
                for value in fact["values"]:
                    stored.extend(value["scopes"])
            for event in operand.get("eventRecords", []):
                stored.extend(event["scopes"])
        if record.get("supplement"):
            stored.extend(record["supplement"]["scopes"])
    scopes = [*_stored_scopes(stored),
              *(scope for source in candidates if source is not None for group in source for scope in group)]
    verdicts = await decide_scopes(store.access, identity=identity, purpose=Purpose.RESULT_COMMIT,
                                   scopes=scopes, expires=identity.deadline) if scopes else {}
    if gathered.get("restyled"):
        verdict = _verdict(gathered["restyledScopes"], verdicts)
        if verdict == "UNKNOWN":
            return gathered | {"requirements": [], "hasFacts": False, "error": None, "permissionUnavailable": True,
                               "restyled": None, "restyledScopes": []}
        if verdict == "DENY":
            return {"requirements": [], "hasFacts": False, "error": "PLAN_INVALID"}
    needs = []
    for record, source in zip(records, candidates, strict=True):
        current = dict(record)
        _, verdict = select_source_scopes(source, verdicts)
        documents = record.get("documents", [])
        if verdict == "ALLOW" and documents:
            verdict = (_verdict(record["scopes"], verdicts)
                       if await _documents_current(store, job, documents) else "DENY")
        if verdict != "ALLOW":
            error = permission_error(verdict)
            needs.append(current | {"error": error, "facts": {}, "scopes": [], "inputs": [],
                                    "documents": [], "parents": [], "sources": [],
                                    **({"supplement": supplemental_result({"error": error})}
                                       if record.get("supplement") else {})})
            continue
        inputs, rejected = [], []
        for operand in record["inputs"]:
            protected_args = operand.get("inputScopes", [])
            verdict = _verdict(protected_args, verdicts)
            if verdict != "ALLOW":
                error = permission_error(verdict)
                rejected.append(error)
                inputs.append(operand | {"status": error, "facts": {}, "scopes": [], "eventRecords": []})
                continue
            facts, events, dropped = {}, [], []
            for name, fact in operand.get("facts", {}).items():
                values = []
                for value in fact["values"]:
                    verdict = _verdict(value["scopes"], verdicts)
                    if verdict == "ALLOW":
                        values.append(value)
                    else:
                        dropped.append(verdict)
                if values:
                    facts[name] = fact | {"values": values, "complete": fact["complete"] and len(values) == len(fact["values"])}
            allowed = [scope for fact in facts.values() for value in fact["values"] for scope in value["scopes"]]
            for event in operand.get("eventRecords", []):
                verdict = _verdict(event["scopes"], verdicts)
                if verdict == "ALLOW":
                    events.append(event)
                    allowed.extend(event["scopes"])
                else:
                    dropped.append(verdict)
            if not operand["facts"] and not operand.get("eventRecords") and operand["scopes"]:
                verdict = _verdict(operand["scopes"], verdicts)
                if verdict == "ALLOW":
                    allowed = operand["scopes"]
                else:
                    dropped.append(verdict)
            status = operand["status"]
            if dropped:
                error = "PERMISSION_UNAVAILABLE" if "UNKNOWN" in dropped else "DENIED"
                rejected.append(error)
                status = "PARTIAL" if facts or events else error
            inputs.append(operand | {"status": status, "facts": facts, "scopes": protected_args + allowed,
                                     **({"eventRecords": events} if "eventRecords" in operand else {})})
        current["inputs"] = inputs
        if inputs:
            current["facts"] = {name: fact for item in inputs for name, fact in item["facts"].items()}
            current["scopes"] = [scope for item in inputs for scope in item["scopes"]]
        if current.get("operation"):
            current["comparison"] = _compare(current, inputs)
        supplement = record.get("supplement")
        if supplement and supplement["parents"]:
            verdict = (_verdict(supplement["scopes"], verdicts)
                       if current["facts"] and await _documents_current(store, job, supplement["documents"]) else "DENY")
            if verdict != "ALLOW":
                current["supplement"] = supplemental_result({"error": permission_error(verdict)})
        if "PERMISSION_UNAVAILABLE" in rejected:
            current["error"] = "PERMISSION_UNAVAILABLE"
        elif rejected or any(item["status"] in {"DENIED", "PARTIAL"} for item in inputs):
            current["error"] = current["error"] or "DENIED"
        needs.append(current)
    return gathered | {"requirements": needs, "hasFacts": any(need["facts"] for need in needs)}


async def finish_workflow(store, job, gathered, prepared, result):
    from .answers import build_result, chosen_sentences, restyled_result, verify_answer, writing_evidence

    # 응답의 순번은 보낸 사실(`prepared`) 기준이므로 현재 근거로 다시 검증할 때도 먼저 보낸 사실로 펼칩니다.
    structured = result.get("structured") if result else None
    raw = chosen_sentences(structured, prepared) if structured is not None else None
    verified, rejected = verify_answer(raw, prepared) if structured is not None else ([], [])
    if result and result.get("error"):
        diagnostic = (result.get("model") or {}).get("diagnostic")
        rejected.append(diagnostic or {"reason": result["error"]})
    writing_error = (result.get("error") or "LLM_UNAVAILABLE") if result and not verified else False
    outcome = (restyled_result(job, gathered) if gathered.get("restyled") else build_result(
        gathered, prepared, verified, writing_error=writing_error))
    if rejected:
        outcome = replace(outcome, diagnostics=tuple(rejected))
    outcome = replace(outcome, workflow_context={key: value for key, value in gathered.items() if key != "restyledSnapshot"})
    committed = await store.commit_outcome(job["id"], job["attempt"], outcome,
                                           worker_id=job["worker_id"], ownership=job["ownership"])
    if committed in (CommitResult.COMMITTED, CommitResult.STALE):
        return committed is CommitResult.COMMITTED
    current = await _current_results(store, job, gathered)
    # 승인 당시의 인용 번호는 재사용하되 현재 원천과 정확히 같은 인용으로만 확인합니다.
    live = writing_evidence(job, current)
    surviving = [item for item in prepared if any(
        all(candidate[key] == item[key] for key in ("sourceType", "location", "source", "requirement", "scopes", "documents"))
        for candidate in live)]
    verified, _ = verify_answer(raw, surviving) if raw is not None else ([], [])
    outcome = (restyled_result(job, current) if current.get("restyled") else build_result(
        current, surviving, verified, writing_error=writing_error if not verified and surviving else False))
    outcome = replace(outcome, workflow_context={key: value for key, value in current.items() if key != "restyledSnapshot"})
    committed = await store.commit_outcome(job["id"], job["attempt"], outcome,
                                           worker_id=job["worker_id"], ownership=job["ownership"])
    if committed in (CommitResult.COMMITTED, CommitResult.STALE):
        return committed is CommitResult.COMMITTED
    fallback = access_failure("UNKNOWN" if committed is CommitResult.UNKNOWN else "DENY")
    result = await store.commit_outcome(job["id"], job["attempt"], fallback,
                                        worker_id=job["worker_id"], ownership=job["ownership"])
    return result is CommitResult.COMMITTED
