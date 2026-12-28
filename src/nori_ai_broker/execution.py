import asyncio
import re
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

from psycopg.types.json import Jsonb

from .answer_check import asked_names, pointed_labels, question_words, row_by_row, shown_labels, told_when_empty
from .answers import NAME_LABEL, _exact_time, calculated_values, is_duration, last_row_is_read, matched_rows, named_values, plain_label
from .authorization import (
    ExecutionIdentity, Purpose, Scope, active_source_scopes, aggregate, approve_use, decide_scopes,
    permission_error, select_source_scopes, source_candidates,
)
from .host import QueryResult
from .investigation import WRITING_TIME, follow, kept_rows, need_facts, observed, step_records, trimmed, visible_steps
from .jobs import CommitResult, Outcome, PARTIAL_PERMISSION_TEXT, access_failure
from .knowledge.index import references_current
from .knowledge.workflow import document_result, gather_documents, supplemental_result
from .model_contract import ModelInputError, ModelProfile, fingerprint
from .references import MOMENT, ContractError, _canonical_time, _valid_window, resolve_references
from .registration import MODEL_VERSION, WorkflowRegistration
from .runtime import effective_runtime, lock_gate, one, runtime
from .scheduler import PRECEDENT_QUERY_STAGE, PRECEDENT_SELECTION_STAGE, _add_stage, current_time, owned_job
from .understanding.asked import (
    asked_edges, asked_filters, asked_speed, counted_apart, crossed_filters, names_edge_row, row_nouns, time_words, value_columns, value_names,
)
from .understanding.context import approved_context
from .understanding.convert import to_plan
from .understanding.graph import build_graph
from .understanding.mentions import analyze_text, subject_names
from .understanding.needs import settle
from .understanding.precedents import Precedent, mask_question
from .understanding.sought import FILE_LENGTH, says_lines, sendable
from .understanding.reading import ReadingError, ReadingRequest, build_reading, choices, parse_reading
from .understanding.types import SPECIAL_INTENTS, ApprovedContext, JsonValue, TextAnalysis
from .understanding.whose import asked_whose
from .wire import _time

PREPARATION = "workflow.prepare"
CLASSIFICATION = "classification"
PLAN = "workflow.plan"
GATHER = "workflow.gather"
CALL_PREFIX = "workflow.read/"
LAST_LINES = 1_000  # 파일의 끝을 다시 읽을 때 한 번에 받는 줄 수. 답에 보여 줄 수 있는 글(answers.SHOWN_CODE)보다 많습니다
USABLE = {"SUCCESS", "EMPTY", "PARTIAL"}
HISTORY_TURNS = 12
CLARIFICATION_QUESTION = "확인할 대상, 기간 또는 원하는 항목을 구체적으로 알려 주세요."
OVERFLOW_QUESTION = "질문을 최대 네 가지의 확인 항목으로 나누어 주세요."
OUT_OF_SCOPE_TEXT = "등록된 업무 범위 밖의 요청은 처리할 수 없습니다."
NOT_COMPARED_TEXT = "그래서 요청하신 비교는 하지 못했습니다."
UNSUPPORTED_TEXT = "설정 변경이나 작업 실행은 지원하지 않습니다."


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
                inputs = [item for item in record.get("inputs", []) if item.get("status") in USABLE and "step" not in item]
                if len(inputs) == 1:
                    item = inputs[0]
                    for tag in ("target", "period"):
                        value = item.get(tag)
                        # 기본 대상은 사용자가 말한 대상이 아니므로 다음 질문의 "그 설비"가 가리키지 않습니다.
                        if value is not None and not (tag == "target" and item.get("targetSource") == "DEFAULT"):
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
                    and all(item["status"] != "DENIED" for item in record["inputs"] if "step" not in item)):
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


def _classification_input(request: ReadingRequest) -> dict[str, JsonValue]:
    return {"instructions": request.instructions, "text": request.text, "classification": True, "schema": request.schema}


def _classification_request(
    text: TextAnalysis, context: ApprovedContext, registration: WorkflowRegistration,
    profiles: tuple[ModelProfile, ...], examples: tuple[Precedent, ...],
) -> tuple[ReadingRequest, tuple[Precedent, ...]]:
    """등록된 입력 한도에 맞을 때까지 먼 선례부터 덜어 냅니다."""
    for size in range(len(examples), -1, -1):
        request = build_reading(text, context, registration, examples[:size])
        if _classification_fits(request, profiles):
            return request, examples[:size]
    raise ValueError("INPUT_BUDGET_EXCEEDED")


def _classification_fits(request: ReadingRequest, profiles: tuple[ModelProfile, ...]) -> bool:
    for profile in profiles:
        try:
            profile.prepare(_classification_input(request))
        except ModelInputError:
            continue
        return True
    return False


def _precedent_query_input(question, registration, pinned, job):
    corpus = registration.precedents
    owner = job["owner_system"]
    system = pinned.systems[owner]
    if (corpus is None or corpus.owner_system != owner.casefold()
            or job["calls_used"] + 2 > system.call_budget):
        return None
    data = {"items": [mask_question(question)]}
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
    text = analyze_text(question, registration, context.zone, context.reference_time)
    profiles = tuple(pinned.profiles[name] for name in pinned.systems[job["owner_system"]].routes[CLASSIFICATION])
    request, _ = _classification_request(text, context, registration, profiles, ())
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
        query = _precedent_query_input(question, registration, pinned, live)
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


def _prepared_analysis(job, registration, preparation) -> tuple[TextAnalysis, ApprovedContext, dict]:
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
    return analyze_text(preparation["question"], registration, zone, reference_time), context, refs


def _request_with_precedents(text, context, registration, profiles, preparation, query, selection, owner):
    corpus = registration.precedents
    base, _ = _classification_request(text, context, registration, profiles, ())
    if (corpus is None or corpus.owner_system != owner.casefold()
            or selection["input"] != {"assetSha256": corpus.sha256, "space": corpus.space}
            or query is None or query["state"] not in {"CONFIRMED", "FAILED"}
            or query["input"] != {"items": [mask_question(text.question)]}
            or fingerprint(base.text) != preparation.get("analysisDigest")):
        raise ContractError("등록 선례 질의와 분류 준비 입력을 확인할 수 없습니다")
    nearest = corpus.nearest(query["result"]) if query["state"] == "CONFIRMED" else ()
    request, examples = _classification_request(text, context, registration, profiles, nearest)
    return request, {"indices": [row.index for row in examples], "analysisDigest": fingerprint(request.text)}


async def complete_precedent_classification(store, job, registration, preparation):
    async with store.pool.connection() as db:
        query = await _stage(db, job, PRECEDENT_QUERY_STAGE)
        selection = await _stage(db, job, PRECEDENT_SELECTION_STAGE)
        pinned = await runtime(db, job["runtime_revision"])
    if selection is None or query is None or query["state"] not in {"CONFIRMED", "FAILED"}:
        return False
    text, context, _ = _prepared_analysis(job, registration, preparation)
    profiles = tuple(pinned.profiles[name] for name in pinned.systems[job["owner_system"]].routes[CLASSIFICATION])
    updated, evidence = await asyncio.to_thread(_request_with_precedents, text, context, registration, profiles,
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
    text, context, refs = _prepared_analysis(job, registration, preparation)
    async with store.pool.connection() as db:
        pinned = await runtime(db, job["runtime_revision"])
        stage = await _stage(db, job, CLASSIFICATION)
        selection = await _stage(db, job, PRECEDENT_SELECTION_STAGE) if preparation.get("precedentSelection") is True else None
        query = await _stage(db, job, PRECEDENT_QUERY_STAGE) if selection is not None else None
    profiles = tuple(pinned.profiles[name] for name in pinned.systems[job["owner_system"]].routes[CLASSIFICATION])
    if stage is None or not isinstance(stage["input"], dict):
        raise ContractError("분류에 송신한 입력과 재구성한 입력이 다릅니다")
    try:
        request, _ = _classification_request(text, context, registration, profiles, ())
    except ValueError as error:
        if str(error) != "INPUT_BUDGET_EXCEEDED":
            raise
        raise ContractError("분류에 송신한 입력을 같은 예산에서 재현할 수 없습니다") from error
    expected_digest = preparation.get("analysisDigest")
    if preparation.get("precedentSelection") is True and selection is None:
        raise ContractError("저장된 분류 선례 단계가 없습니다")
    if selection is not None:
        request, evidence = await asyncio.to_thread(_request_with_precedents, text, context, registration, profiles,
                                                    preparation, query, selection, job["owner_system"])
        if selection["state"] != "CONFIRMED" or selection["result"] != evidence:
            raise ContractError("저장된 분류 선례와 재구성 결과가 다릅니다")
        expected_digest = evidence["analysisDigest"]
    if (_classification_input(request) != stage["input"] or fingerprint(request.text) != expected_digest):
        raise ContractError("분류에 송신한 입력과 재구성한 입력이 다릅니다")
    try:
        rows = parse_reading(raw, request)
    except ReadingError as error:
        raise ContractError("분류 응답 계약을 충족하지 않습니다") from error
    graph = build_graph(text, context, settle(text, context, rows, registration), choices(text, context), registration)
    result = to_plan(graph, registration, refs, preparation["blocked"],
                     preparation.get("blockedUnknown", {}), job["id"], job["request_fields"].get("options") or {})
    if subjects := subject_names(text, registration):
        result["subjects"] = list(subjects)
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


def _filled(item):
    """값이 하나라도 있는 행인지입니다. 종류가 섞인 결과에서 모두 비어 있는 행은 어느 종류인지 알 수 없습니다."""
    values = [item["values"]]
    while values:
        value = values.pop()
        if isinstance(value, dict):
            values.extend(value.values())
        elif value is not None:
            return True
    return False


def _complete_result(result):
    return (result["status"] in {"SUCCESS", "EMPTY"} and not result["warnings"] and not result["missingFields"]
            and not any((result["retention"] or {}).values()))


SUMMARY_REF = "summary"  # 호스트가 구간 전체를 셌을 때만 주는 요약 항목의 ref


def _summary(result, rule, period):
    """요약 항목의 건수·처음·마지막입니다. 호스트가 뺀 필드는 없는 것으로 봅니다."""
    item = next((item for item in result["items"] if item["ref"] == SUMMARY_REF), None) if rule.summary else None
    if item is None:
        return {}
    found = {}
    for name, path in rule.summary.items():
        value = _value(item, path)
        protected = [scope for scope in result["scopes"] if scope["rowId"] == SUMMARY_REF and scope["fieldId"] == path]
        if value is not None and protected:
            found[name] = {"value": value, "row": SUMMARY_REF, "scopes": protected, "field": path, "sourceValue": value,
                           "observedAt": result.get("observedAt")}
    # 조회한 구간 밖의 시각이 있으면 그 구간을 센 요약이 아닙니다.
    if period and any(not _time(period[0], UTC) <= _time(found[name]["value"], UTC) < _time(period[1], UTC)
                      for name in ("first", "last") if name in found):
        return {}
    return found


def _ends(summary, output, values):
    """처음·마지막 시각입니다. 같은 시각의 행을 읽었으면 그 행도 근거로 남깁니다."""
    ends = {}
    for name, selector in (("first", "EARLIEST"), ("last", "LATEST")):
        if name not in summary or selector not in output.selectors:
            continue
        end = summary[name]
        rows = [value for value in values if _time(value["value"], UTC) == _time(end["value"], UTC)]
        scopes = {Scope.load(scope): scope for value in (end, *rows) for scope in value["scopes"]}
        ends[selector] = end | {"scopes": list(scopes.values()), **({"matchedRows": [value["row"] for value in rows]} if rows else {})}
    return ends


def _not_in_period(item, moments, period):
    """행의 시각이 모두 조회 기간 밖인지입니다.

    시각이 여럿인 행은 시작과 끝이 있는 일이라, 기간과 겹치면 기간 밖의 시각도 그 행의 값입니다. 아직 없는 시각이 있으면 끝나지 않은 일입니다.
    """
    held = [_time(value, UTC) for path in moments if (value := _value(item, path)) is not None]
    start, end = (_time(edge, UTC) for edge in period)
    return bool(held) and (min(held) >= end or len(held) == len(moments) and max(held) < start)


def _cut_groups(rows, target):
    """전체를 조회할 때 `targets.total`처럼 원천이 센 수보다 적게 받은 하위 행의 묶음(`target`)입니다. 대상 하나를 조회하면 그 대상의 행만 옵니다."""
    if target != "ALL":
        return set()
    totals, read = Counter(), Counter()
    for item in rows:
        for name, value in item["values"].items():
            if isinstance(value, dict):
                read[name] += 1
                if name.endswith("s") and type(total := value.get("total")) is int:
                    totals[name[:-1]] += total
    return {name for name, total in totals.items() if total > read[name]}


def _data_facts(result, rule, requested, target, period):
    complete = _complete_result(result)
    scopes = result["scopes"]
    summary = _summary(result, rule, period)
    # 요약 항목은 자료 행이 아닙니다. 필드가 일부 빠져 쓰지 못해도 행으로 세지 않습니다.
    rows = [item for item in result["items"] if not rule.summary or item["ref"] != SUMMARY_REF]
    moments = {output.path for output in rule.outputs.values() if output.kind == "instant" and output.path is not None}
    cut_groups = _cut_groups(rows, target)
    facts = {}
    for output_id in requested:
        output = rule.outputs[output_id]
        values = []
        other_rows = empty_rows = 0
        blank = []
        counted = output.evidence == "count" and "count" in summary
        if counted:
            values.append(summary["count"])
        elif output.evidence == "count" and complete:
            values.append({"value": len(rows), "row": None, "scopes": scopes,
                           "rowIds": [item["ref"] for item in rows], "field": output_id,
                           "observedAt": result.get("observedAt")})
        if output.path is not None:
            for item in rows:
                value = _value(item, output.path)
                if value is None:
                    # 종류가 섞인 결과에서 이 산출물이 없는 행은 못 읽은 행이 아니라 다른 종류의 행입니다.
                    other_rows += rule.mixed_rows
                    empty_rows += not rule.mixed_rows
                    if not rule.mixed_rows:
                        blank.append(item["ref"])
                    continue
                if output.kind == "instant" and period and _not_in_period(item, moments if len(moments) > 1 else {output.path}, period):
                    complete = False
                    continue
                protected = [scope for scope in scopes if scope["rowId"] is None or scope["rowId"] == item["ref"]
                             and scope["fieldId"] in {None, output.path}]
                if any(scope["rowId"] == item["ref"] and scope["fieldId"] == output.path for scope in protected):
                    values.append({"value": value, "row": item["ref"], "scopes": protected,
                                   "field": output.path, "sourceValue": _value(item, output.path),
                                   "observedAt": result.get("observedAt")})
        cut = output.path is not None and output.path.split(".")[0] in cut_groups
        whole = counted or complete and not cut and (output.evidence == "count" or len(values) + other_rows == len(rows))
        # 값이 빈 행까지 모두 읽었는지입니다. 선행값으로 쓸 때의 complete와 달리 답이 "일부"인지 정하는 데만 씁니다.
        read = whole or complete and not cut and len(values) + other_rows + empty_rows == len(rows)
        ends = _ends(summary, output, values)
        if ends and not values:
            # 행의 시각을 하나도 못 읽었으면 확인한 시각은 처음과 마지막뿐입니다.
            values, whole, read = list(ends.values()), False, False
        if values:
            facts[output_id] = {"values": values, "unit": output.unit, "kind": output.kind,
                                "complete": whole, "read": read,
                                "source": rule.source, "target": target, "period": period, "label": output.description,
                                "displayValues": dict(output.display_values),
                                "completeScopes": scopes if complete and not counted and not cut else [],
                                **({"cut": True} if cut else {}),
                                **({"blankRows": blank} if blank and read else {}),
                                **({"unblank": True} if read and output.path is not None and not blank and all(map(_filled, rows)) else {}),
                                **({"summary": True} if counted else {}),
                                **({"ends": ends} if ends else {}),
                                **({"matched": {"value": summary["count"]["value"], "scopes": summary["count"]["scopes"]}}
                                   if ends and "count" in summary else {})}
    return facts


def _settle_last(fact, result, below):
    """최신순 목록이 잘렸어도 못 읽은 구간이 모두 읽은 행보다 앞이면, 읽은 가장 늦은 시각이 마지막입니다."""
    values = fact["values"]
    if fact["complete"] or "ends" in fact or len(values) != len(result["items"]) - len(below) or not last_row_is_read(result | {"facts": {"last": fact}}, values, []):
        return
    last = max(values, key=lambda value: _time(value["value"], UTC))
    fact["ends"] = {"LATEST": last | {"matchedRows": [value["row"] for value in values if _time(value["value"], UTC) == _time(last["value"], UTC)]}}


def _show_ends(fact, selectors, filters):
    """질문이 처음·마지막만 물었으면 행 대신 요약의 시각을 보여 줍니다. 행 목록이 잘려도 이 시각은 확정입니다."""
    if len(selectors) == 1:
        fact["displaySelector"] = selectors[0]
    elif selectors:
        fact["displaySelectors"] = list(selectors)
    ends = fact.get("ends", {})
    # 요약은 모든 행의 시각이라, 조건에 맞는 행만 물었으면 쓰지 못합니다.
    if not filters and (known := [selector for selector in selectors if selector in ends]):
        fact.update(values=[ends[selector] | {"selector": selector} for selector in known],
                    complete=True, completeScopes=[], summary=True, **({"unsettled": left} if (left := [selector for selector in selectors if selector not in ends]) else {}))


COMPANION_ROWS = 30  # 묻지 않은 칸은 행이 이보다 많으면 질문이 가리킬 때만 남깁니다


def _data_rows(facts):
    """값이 있는 자료 행입니다. 건수와 요약 항목은 행이 아닙니다."""
    return {value["row"] for fact in facts for value in fact["values"] if "rowIds" not in value and value["row"] not in {None, SUMMARY_REF}}


def _vocabulary(registration):
    """등록에 쓰인 영문 낱말입니다. 질문에 나와도 자료의 이름이 아니라 업무 용어입니다."""
    texts = [*registration.identifier_patterns]
    for rule in registration.intents.values():
        texts += [rule.description, *rule.matches, *(pattern for group in rule.evidence for pattern in group)]
        for output in rule.outputs.values():
            texts += [output.description, *output.matches, *output.display_values, *output.display_values.values()]
    return frozenset(word.casefold() for text in texts for word in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", re.sub(r"\\[A-Za-z]", " ", text)))


def _spoken(item, question):
    """질문에서 이 요구를 말한 부분입니다. 떨어진 구절까지 한 요구이면 그 사이에 낀 다른 요구의 말은 뺍니다."""
    span = item.get("span") or {"start": 0, "end": len(question)}
    text = question[span["start"]:span["end"]]
    for other in item.get("requirements", ()):
        inner = other.get("span")
        if inner and span["start"] < inner["start"] and inner["end"] <= span["end"]:
            start, end = inner["start"] - span["start"], inner["end"] - span["start"]
            text = text[:start] + " " * (end - start) + text[end:]
    return text


def _numbered(label, fact):
    """"포트 번호"의 값 2를 "2번 포트"나 "포트 2"로 부른 표기입니다."""
    noun = NAME_LABEL.sub("", label)
    if fact is None or noun == label or fact["kind"] not in {"string", "integer"}:
        return {}
    values = {value["value"] for value in fact["values"] if re.fullmatch(r"\d{1,3}", str(value["value"]))}
    return {value: (f"{value}번 {noun}", f"{noun} {value}번", f"{noun} {value}") for value in values}


def _rows_below(rule, facts, items):
    """배포의 대상 설비(`target`)처럼 다른 행(`targets`)에 딸린 하위 행과 그 윗 행입니다. 답에서 윗 행의 건수로 세지 않습니다.

    윗 행은 같은 번호나 이름을 가진 행입니다. 하나로 정해지지 않으면 None입니다.
    """
    groups = {name: output.path.split(".")[0] for name, output in rule.outputs.items() if output.path and "." in output.path}
    below = {value["row"] for name, group in groups.items() if f"{group}s" in groups.values() and name in facts for value in facts[name]["values"]}
    values = {item["ref"]: item["values"] for item in items}
    found = {}
    for row in sorted(below):
        own = {name: value for name, value in values[row].items() if isinstance(value, (str, int))}
        above = [ref for ref, held in values.items() if ref not in below and own and all(held.get(name) == value for name, value in own.items())]
        found[row] = above[0] if len(above) == 1 else None
    return found


def _same_label(output, values, text):
    """질문이 부른 표시값에 드는 원래 값 전부입니다. 원래 값을 그대로 적었으면 그 값만 묻는 것입니다.

    "정상(결과 표시 없음)"의 괄호는 덧붙인 설명이라 "정상"에 듭니다.
    """
    shown = output.display_values
    called = {shown[value] for value in values
              if isinstance(value, str) and value in shown and not re.search(rf"(?<![A-Za-z0-9_]){re.escape(value)}(?![A-Za-z0-9_])", text, re.IGNORECASE)}
    return list(dict.fromkeys([*values, *(value for value, label in shown.items() if label in called or plain_label(label) in called)]))


def _named_beside(rule, order, reads, text):
    """함께 읽지 않은 칸의 값을 질문이 그대로 적었으면 그 칸과 값입니다. "GW_READ_TIMEOUT 서버 오류"는 이벤트 코드를 함께 보여 주지 않는 조회에서도 조건입니다."""
    others = [name for name, output in rule.outputs.items()
              if name not in order and output.path is not None and output.kind == "string" and not output.display_values]
    found = {}
    for read in reads if others else ():
        if "request" in read:
            for name, fact in _data_facts(read["result"], read["rule"], others, read["request"]["target"], read["request"]["period"]).items():
                found.setdefault(name, {}).update({value: (value,) for value in named_values(fact)
                                                   if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(value)}(?![A-Za-z0-9_-])", text)})
    return {name: values for name, values in found.items() if values}


def _asked(rule, registration, item, question, reads, completed):
    """질문의 이 요구 부분이 가리킨 칸, 값의 조건, 이름입니다. 조건은 여러 조회에 똑같이 적용합니다."""
    targets = [*item.get("planTargets", ()), *(read["target"] for read in reads),
               *(entry["target"] for need in completed.values() for entry in need["inputs"] if "step" not in entry)]
    targets = {target for target in targets if isinstance(target, str)}
    names = targets.union(*(names.get(target, ()) for names in registration.aliases.values() for target in targets))
    # 찾은 낱말은 이미 조회의 조건입니다. 읽은 값에서 다시 찾지 않습니다.
    names = names.union(item["search"]["words"], item["search"]["without"]) if "search" in item else names
    text = question_words(_spoken(item, question), names)
    asked = {}
    called = {name: rule.outputs[name] for name in dict.fromkeys([*(name for read in reads for name in read["requested"]), *rule.companions])}
    if rule.companions:
        requested = dict.fromkeys(name for read in reads for name in read["requested"] if rule.outputs[name].path is not None)
        order = list(dict.fromkeys([*requested, *rule.companions]))
        words = {name: {} for name in order}
        for name in order:
            for read in reads:
                fact = {**read["companions"], **read["facts"]}.get(name)
                for value in named_values(fact):
                    words[name].setdefault(value, (value,))
                words[name] |= _numbered(rule.outputs[name].description, fact)
        said = text
        words |= _named_beside(rule, order, reads, text)
        # 함께 읽지 않은 칸의 값도 조건으로 말할 수 있습니다. 그 칸은 조건을 본 뒤 같은 응답에서 읽습니다.
        columns = value_columns(rule, dict.fromkeys([*order, *value_names(rule), *words]), words)
        filters, which, text = asked_filters(text, columns, row_nouns(rule), time_words(rule))
        filters = [entry | {"values": _same_label(rule.outputs[entry["output"]], entry["values"], said)} for entry in filters]
        pointed = [entry["output"] for entry in filters] + which + pointed_labels(text, {name: rule.outputs[name].description for name in order})
        edges = asked_edges(text, rule)
        apart, crossed = counted_apart(text, rule, requested, filters), crossed_filters(text, rule, filters)
        asked = {**({"filters": filters} if filters else {}), **({"pointed": list(dict.fromkeys(pointed))} if pointed else {}),
                 **({"edges": edges} if edges else {}), **({"edgeRow": True} if edges and names_edge_row(said) else {}), **({"apart": apart} if apart else {}), **({"crossed": crossed} if crossed else {}),
                 # 종류가 섞인 결과에서 "설비 몇 대고 다 연결돼 있어?"처럼 값이 무엇인지 함께 물은 칸입니다.
                 **({"also": also} if rule.mixed_rows and (also := [name for name in which if name not in requested]) else {}),
                 **({"rowByRow": True} if row_by_row(text) else {}), **({"speed": speed} if (speed := asked_speed(said)) else {})}
    held = {entry["output"] for entry in asked.get("filters", ())}
    exact, dropped = shown_labels(text, {name: output.description for name, output in called.items()},
                                  {name: output.matches for name, output in called.items()})
    if "pointed" in asked:
        asked["pointed"] = [name for name in asked["pointed"] if name not in dropped]
    asked |= {**({"exact": True} if exact and rule.companions and not (held and set(asked.get("pointed", ())) <= held) else {}), **({"dropped": dropped} if dropped and not item["operation"] else {})}
    vocabulary = _vocabulary(registration)
    # "NullPointerException"처럼 낱말을 이어 쓴 이름은 숫자나 밑줄이 없어도 자료의 이름입니다.
    joined = [name for name in re.findall(r"(?<![A-Za-z0-9_.$])[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+(?![A-Za-z0-9_])", text) if name.casefold() not in vocabulary]
    found = list(dict.fromkeys([*asked_names(text, vocabulary), *joined]))
    if "planTargets" not in item:
        # 질문의 다른 요구가 어떤 대상을 조회하는지 모르므로, 대상 이름일 수 있는 말은 자료의 이름으로 보지 않습니다.
        found = [name for name in found if not any(re.fullmatch(pattern, name) for pattern in registration.identifier_patterns.values())]
    if found and rule.companions and all(rule.outputs[name].kind in {"integer", "instant"} for read in reads for name in read["requested"]):
        # 건수나 시각을 물으며 부른 이름이 읽은 값에 없으면, 그 이름의 행만 묻는 조건입니다. 모든 행의 건수나 시각으로 답하지 않습니다.
        named = next((name for name in order if not rule.outputs[name].display_values and any(re.search("[A-Za-z]", value) for value in words[name])), None)
        if named and named not in [entry["output"] for entry in asked.get("filters", [])]:
            asked["filters"] = [*asked.get("filters", []), {"output": named, "values": found, "excluded": False}]
            found = []
    return asked | ({"names": found} if found else {})


def _sought(registration, item, question):
    """원인을 물은 이벤트 코드나 예외의 이름입니다. 조사한 자료에 없으면 없다고 답합니다."""
    targets = {values["target"] for values in item["inputs"]}
    found = re.findall(r"(?<![A-Za-z0-9_-])(?:[A-Z][A-Z0-9]*(?:_[A-Z0-9]+){2,}|(?:[A-Z][a-z0-9]+)+(?:Exception|Error))(?![A-Za-z0-9_-])", _spoken(item, question))
    return [name for name in dict.fromkeys(found) if name not in targets and not any(name in names for names in registration.aliases.values())]


def _sorting(read, asked):
    """오래 걸린 것이나 빨리 끝난 것을 물었을 때 행의 순서를 정할 칸입니다."""
    return {name for name, fact in read["companions"].items() if is_duration(fact)} if asked.get("speed") else set()


def _kept_companions(read, asked, below):
    """함께 읽은 칸 가운데 저장할 것입니다. 행이 많으면 질문이 가리킨 칸과, 조건에 맞는 행의 나머지 칸만 남깁니다.

    로그나 추적처럼 시각이 있는 기록은 한 줄만으로 언제 어떤 일인지 알 수 있게, 행이 많아도 모두 남깁니다.
    "이름만"이라고 했으면 가리킨 칸만, "이름은 빼고"라고 했으면 그 칸을 빼고 남깁니다. 조건을 보거나 순서를 정하는 칸은 언제나 남깁니다.
    """
    if asked.get("crossed"):
        return read["companions"]  # 조건마다 맞는 묶음이 달라, 두 조건에 모두 맞는 행으로 줄이면 이름을 겹쳐 볼 수 없습니다
    unseen = _unseen(read, asked)
    needed = {entry["output"] for entry in asked.get("filters", ())} | _sorting(read, asked)
    companions = {name: fact for name, fact in read["companions"].items() if name not in unseen or name in needed}
    if len(_data_rows([*read["facts"].values(), *companions.values()])) <= COMPANION_ROWS or asked.get("rowByRow"):
        return companions
    filters = asked.get("filters")
    if not filters:
        if any(fact["kind"] == "instant" for fact in (*read["facts"].values(), *read["companions"].values())):
            return companions
        return {name: fact for name, fact in companions.items() if name in asked.get("pointed", ()) or name in needed}
    rows, _ = matched_rows(read, filters)
    rows, conditions = set(rows), {entry["output"] for entry in filters}
    # 배포에 딸린 대상 설비와, 대상 설비가 딸린 배포는 함께 보여 줍니다.
    rows |= {row for row, above in below.items() if above in rows} | {below[row] for row in rows if below.get(row)}
    return {name: fact if name in conditions else fact | {"values": values, "complete": False, "read": False}
            for name, fact in companions.items()
            if (values := [value for value in fact["values"] if value["row"] in rows]) or name in conditions}


def _unseen(read, asked):
    """질문이 보여 달라고 하지 않은 칸입니다."""
    named = {entry["output"] for entry in asked.get("filters", ())}
    pointed = set(asked.get("pointed", ())) - named
    return {name for name in read["companions"] if name in asked.get("dropped", ()) or asked.get("exact") and name not in pointed}


def _pick_rows(facts, companions, selectors):
    """처음·마지막 행을 물었으면 시각이 아닌 산출물은 그 시각의 행만 남깁니다.

    골라낸 행의 시각을 산출물 ID와 함께 돌려주며, 그 행을 읽지 못했으면 아무것도 바꾸지 않고 None입니다.
    """
    name, source = next(((name, fact) for name, fact in (*facts.items(), *companions.items()) if fact["kind"] == "instant"
                         and (fact["complete"] or all(selector in fact.get("ends", {}) for selector in selectors))), (None, None))
    named = [fact for fact in facts.values() if fact["kind"] != "instant" and "rowIds" not in fact["values"][0] and not fact.get("summary")]
    if source is None or not named:
        return None
    rows = set()
    for selector in selectors:
        if selector in source.get("ends", {}):
            found = source["ends"][selector].get("matchedRows", [])
        else:
            edge = (max if selector == "LATEST" else min)(_time(value["value"], UTC) for value in source["values"])
            found = [value["row"] for value in source["values"] if _time(value["value"], UTC) == edge]
        if not found or any(not set(found) <= {value["row"] for value in fact["values"]} for fact in named):
            return None
        rows.update(found)
    for fact in named:
        fact.update(values=[value for value in fact["values"] if value["row"] in rows], picked=list(selectors))
        fact.pop("blankRows", None)
    times = source | {"values": [value for value in source["values"] if value["row"] in rows], "complete": False, "read": False}
    return name, {key: value for key, value in times.items() if key not in {"ends", "matched", "blankRows"}}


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


def _narrowed(operand, fact, filters):
    """앞 요구가 조건에 맞는 행만 물었으면 그 행에서 고릅니다. 조건을 본 값의 보호 범위도 함께 남깁니다."""
    rows, certain = matched_rows(operand, filters)
    values = [value for value in fact["values"] if value["row"] in rows]
    columns = {**operand.get("companions", {}), **operand["facts"]}
    seen = [scope for entry in filters if entry["output"] in columns for value in columns[entry["output"]]["values"] for scope in value["scopes"]]
    return {key: value for key, value in fact.items() if key not in {"ends", "summary"}} | {
        "values": values, "complete": certain and len(values) == len(rows), "completeScopes": [*fact["completeScopes"], *seen],
        "lastRead": len(values) == len(rows) and last_row_is_read(operand, values, filters)}


def _selected(bind, completed, question, rule):
    producer = completed.get(bind["producerNeed"])
    if not producer:
        return None
    sources = [item for item in producer["inputs"] if "step" not in item and bind["output"] in item.get("facts", {})]
    if len(sources) != 1:
        return None
    fact = sources[0]["facts"][bind["output"]]
    if filters := producer.get("filters"):
        fact = _narrowed(sources[0], fact, filters)
    values, selector = fact["values"], bind["selector"]
    ends, protected = fact.get("ends", {}), fact["completeScopes"]
    if selector == "ONLY":
        if len(values) != 1 or not fact["complete"]:
            return None
        # 처음이나 마지막만 남긴 사실은 두 시각이 같을 때만 하나뿐인 값입니다.
        if fact.get("summary") and ends and (len(ends) != 2 or len({_time(end["value"], UTC) for end in ends.values()}) != 1):
            return None
        chosen = values[0]
    elif selector in ends:
        chosen, protected = ends[selector], []
    else:
        settled = fact["complete"] or selector == "LATEST" and fact.get("lastRead", False)
        if not settled or not values:
            return None
        ordered = sorted(values, key=lambda row: _time(row["value"], UTC), reverse=selector == "LATEST")
        if len(ordered) > 1 and _time(ordered[0]["value"], UTC) == _time(ordered[1]["value"], UTC):
            return None
        chosen = ordered[0]
    value = chosen["value"]
    minutes = bind.get("offsetMinutes")
    if type(minutes) is not int or abs(minutes) > rule.max_offset:
        return None
    if minutes or bind.get("through"):
        seconds, nanos = _time(value, UTC)
        nanos += MOMENT if bind.get("through") else 0
        value = _canonical_time((seconds + minutes * 60 + nanos // 10**9, nanos % 10**9))
    return value, chosen["scopes"] + protected, {
        "producer": producer["id"], "output": bind["output"], "selector": selector,
        "row": chosen["row"], "source": fact["source"], "unit": fact["unit"], "kind": fact["kind"],
        "offset": minutes, "value": value, "revision": producer["revision"],
        **({"documents": chosen["documents"]} if chosen.get("documents") else {}),
    }


def _default_sources(values):
    """기본 대상·기본 기간을 썼거나 말한 기간을 적용하지 못했으면 계획부터 원장과 사실까지 그 표시를 남깁니다."""
    return {name: values[name] for name in ("targetSource", "periodSource", "periodSpoken", "periodIgnored") if name in values}


def _whose(rule, item, question):
    """본인 것만 읽는 조회에 누구의 것을 물었는지입니다. 요구가 하나면 질문 전체를, 여럿이면 이 요구의 구간을 봅니다."""
    if rule.own_only is None:
        return None
    return asked_whose(_spoken(item, question) if len(item.get("requirements", ())) > 1 else question, rule.own_only)


def _holds(condition, value, completed):
    """앞 조회의 값이 조건의 값인지입니다. 원래 값이 달라도 표시값이 같으면 같은 상태입니다."""
    wanted = condition["equals"]
    if type(value) is not type(wanted):
        return False
    shown = completed[condition["producerNeed"]]["facts"].get(condition["output"], {}).get("displayValues", {})
    return value == wanted or value in shown and shown[value] == shown.get(wanted)


def _unmet(item, completed, question, rule, registration):
    """앞 조회의 값을 확정했지만 조건과 달라 조회하지 않는 경우의 그 값들입니다."""
    unmet, scopes = [], []
    for condition in item.get("conditions", []):
        matched = _selected(condition, completed, question, rule)
        if matched is None:
            return None
        if _holds(condition, matched[0], completed):
            continue
        output = registration.intents[completed[condition["producerNeed"]]["intent"]].outputs[condition["output"]]
        unmet.append({"label": output.description, "value": matched[0], "shown": output.display_values.get(matched[0])})
        scopes.extend(matched[1])
    return (unmet, list({Scope.load(scope): scope for scope in scopes}.values())) if unmet else None


def _period_edges(period, completed, question, rule):
    """앞 조회의 값으로 정하는 기간의 (시작과 끝, 보호 범위, 결속)입니다. 값을 확정하지 못하면 None입니다."""
    edges, scopes, bindings = [], [], {}
    for label in ("from", "to"):
        edge = period[label]
        if isinstance(edge, dict):
            selected = _selected(edge["binding"], completed, question, rule)
            if selected is None:
                return None
            edge, protected, bindings[label] = selected
            scopes.extend(protected)
        edges.append(edge)
    return edges, scopes, bindings


def _unusable_period(values, completed, question, rule):
    """앞 조회의 값을 확정했지만 그 값으로는 조회할 구간이 되지 않는 이유입니다. 끝이 시작보다 늦지 않거나 등록된 길이를 넘습니다."""
    found = _period_edges(values["period"], completed, question, rule) if isinstance(values["period"], dict) else None
    if found is None:
        return None
    (start, end), scopes, _ = found
    first, last = _time(start, UTC), _time(end, UTC)
    if first < last:
        return None if _valid_window([start, end], rule.max_minutes) else ([], [])
    compared = f"끝 시각({_exact_time(end)})보다 늦은" if first > last else "끝 시각과 같은"
    shown = f"{compared} {_exact_time(start)}"
    return [{"label": "조회 시작 시각", "value": shown, "shown": None}], list({Scope.load(scope): scope for scope in scopes}.values())


def _looked(item, rule):
    """이 요구를 조회할 규칙입니다. 질문이 찾을 낱말이나 파일을 말했으면 그 도구와 그 도구의 요약을 씁니다."""
    if "file" in item:
        return replace(rule, tool=rule.file_read.tool, source=rule.file_read.tool, resource_argument=rule.file_read.argument)
    search = item.get("search")
    if search and rule.text_search and sendable(search["words"]) and not (search["either"] and item["operation"]):
        return replace(rule, tool=rule.text_search.tool, source=rule.text_search.tool, summary=rule.text_search.summary)
    return rule


def _lookups(item, rule):
    """요구가 할 조회의 입력입니다. "A나 B"처럼 하나라도 든 것을 물으면 낱말마다 따로 조회합니다."""
    search = item.get("search")
    if not search:
        return item["inputs"]
    if _looked(item, rule) is rule:
        # 낱말을 받는 도구가 없거나 도구가 받지 않는 낱말입니다. 받은 행 안에서 고릅니다.
        return [values | {"search": search | {"local": True}} for values in item["inputs"]]
    groups = [[word] for word in search["words"]] if search["either"] else [search["words"]]
    return [values | {"text": "\n".join(words), "search": search | {"words": words, "either": False}} for values in item["inputs"] for words in groups]


def _with_words(result, search, rule, target):
    """받은 행에서 낱말이 든 행만 남긴 결과와 받은 행의 수입니다. 요약 항목은 거르기 전의 수라 뺍니다."""
    rows = [item for item in result["items"] if not rule.summary or item["ref"] != SUMMARY_REF]
    # 수준처럼 원천이 정한 값과 조회 대상의 이름은 기록에 적힌 글이 아닙니다.
    fixed = {output.path for output in rule.outputs.values() if output.display_values}

    def written(values, before=""):
        for name, value in values.items():
            if isinstance(value, dict):
                yield from written(value, f"{before}{name}.")
            elif isinstance(value, str) and before + name not in fixed and value != target:
                yield value.casefold()

    def chosen(item):
        texts = list(written(item["values"]))
        held = [any(word.casefold() in text for text in texts) for word in search["words"]]
        return ((any(held) if search["either"] else all(held))
                and not any(word.casefold() in text for word in search["without"] for text in texts))

    items = [item for item in rows if chosen(item)]
    status = "EMPTY" if not items and _complete_result(result) else result["status"]
    return result | {"items": items, "status": status}, len(rows)


def _found_words(search, result, rule, period, read):
    """답에 적을 찾은 낱말과, 호스트가 구간 전체를 센 수입니다."""
    summary = _summary(result, rule, period) if not search["without"] and not search.get("local") else {}
    return {**search, **({"total": summary} if "count" in summary else {}), **({"read": read} if read is not None else {})}


def _file_parts(result, rule, target):
    """파일에서 읽은 줄 묶음입니다. 역할마다 하나의 칸으로 읽습니다."""
    roles = replace(rule, outputs=rule.file_read.outputs, summary={})
    return {f"file.{role}": fact for role, fact in _data_facts(result, roles, list(rule.file_read.outputs), target, None).items()}


def _named_model(result, rule, target, facts):
    """설비가 아니라 모델 이름으로 읽은 결과이면 그 모델의 버전입니다. 버전이 여럿이라 어느 버전의 값인지 답에 적습니다. 버전을 물은 답에는 이미 있습니다."""
    name, version = next(((name, output) for name, output in rule.outputs.items() if output.path == "modelVersion"), (None, None))
    if version is None or name in facts:
        return {}
    read = _data_facts(result, replace(rule, outputs={"name": replace(version, path="modelName"), "version": version}, summary={}), ["name", "version"], target, None)
    named = {value["row"]: value["scopes"] for value in read.get("name", {"values": []})["values"] if value["value"] == target}
    found = [value | {"scopes": [*value["scopes"], *named[value["row"]]]} for value in read.get("version", {"values": []})["values"] if value["row"] in named]
    return {MODEL_VERSION: read["version"] | {"values": found}} if found else {}


def _last_lines(result, rule, count):
    """파일의 끝에서 `count`줄만 남긴 결과와, 뒷부분을 받지 못했으면 다시 읽을 파일과 줄입니다."""
    paths, missing = {role: output.path for role, output in rule.file_read.outputs.items()}, set(result["missingFields"])
    rows = [{role: _value(item, path) for role, path in paths.items()} for item in result["items"]]
    total = rows[0]["total"] if rows and "ambiguousFile" not in missing else None
    if total is None:
        return result, None
    first = max(total - count + 1, 1)
    held = {line for row in rows if None not in (row["text"], row["start"], row["end"]) for line in range(row["start"], row["end"] + 1)}
    kept = result | {"items": [item for item, row in zip(result["items"], rows, strict=True) if row["end"] is None or row["end"] >= first]}
    if held.issuperset(range(first, total + 1)) and missing <= {"itemLimit", "lineLimit"}:
        # 받지 못한 줄은 모두 묻지 않은 앞쪽에 있습니다.
        return kept | ({"status": "SUCCESS", "missingFields": []} if missing else {}), None
    owner, path = rows[0]["repository"], rows[0]["path"]
    if "itemLimit" in missing and total not in held and None not in (owner, path):
        again = f"{owner}:{path}#L{max(first, total - LAST_LINES + 1)}-L{total}"
        return kept, again if len(again) <= FILE_LENGTH else None
    return kept, None


def _call_inputs(item, values, rule, completed, question):
    scopes = list(values["refScopes"])
    bindings = {}
    target, period = values["target"], values["period"]
    for index, condition in enumerate(item.get("conditions", [])):
        matched = _selected(condition, completed, question, rule)
        if matched is None or not _holds(condition, matched[0], completed):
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
        found = _period_edges(period, completed, question, rule)
        if found is None:
            return None
        period, protected, edges = found
        scopes.extend(protected)
        bindings.update(edges)
    if not _valid_window(period, rule.max_minutes):
        return None
    arguments = {rule.resource_argument: target} if rule.resource_argument else {}
    if "text" in values:
        arguments["text"] = values["text"]
    if period:
        arguments.update(zip(("from", "to"), period))
    targets = [{"type": rule.target_type, "ref": target}] if target is not None else []
    documents = list(values.get("refDocuments", [])) + [ref for bound in bindings.values()
                                                          for ref in bound.get("documents", [])]
    return {"tool": rule.tool, "arguments": arguments, "targets": targets, "target": target, "period": period,
            "bindings": bindings, "scopes": list({Scope.load(scope): scope for scope in scopes}.values()), **_default_sources(values),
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


async def _reserve_call(store, job, registration, requirement, position, request, waiting):
    """이어서 할 조회의 자리를 원장에 잡습니다. 잡지 못하면 그 이유이며, 이미 시작한 조회는 한도와 시간을 다시 보지 않습니다.

    `waiting`은 아직 실행하지 않은 다른 요구의 (단계 이름, 도구)입니다. 그만큼의 횟수를 남겨 둡니다.
    """
    name = f"{CALL_PREFIX}{requirement['index']}/{position}"
    async with store.pool.connection() as db, db.transaction():
        live = await _current(db, store, job)
        if live is None:
            return "SOURCE_UNAVAILABLE"
        prior = await _stage(db, job, name)
        if prior and (prior["state"] == "CONFIRMED" or await one(
                db, "SELECT 1 FROM broker.host_query WHERE boundary_id = %s", (uuid5(job["id"], name),))):
            return None
        if live["expires_at"] - await current_time(db) < WRITING_TIME:
            if prior:
                await _save(db, job, name, QueryResult("TIME_LIMIT").stored())
                return None
            return "TIME_LIMIT"
        if prior:
            return None
        rows = await (await db.execute("""
            SELECT stage, input->>'tool' AS tool FROM broker.job_stage WHERE job_id = %s AND starts_with(stage, %s)
            """, (job["id"], CALL_PREFIX))).fetchall()
        started = {row["stage"] for row in rows}
        tools = [row["tool"] for row in rows] + [tool for stage, tool in waiting if stage not in started]
        if len(tools) >= registration.max_tools or tools.count(request["tool"]) >= registration.max_per_tool:
            return "CALL_LIMIT"
        await _add_stage(db, job, name, "local", request)
    return None


def _waiting_calls(registration, item, completed):
    """아직 끝나지 않은 다른 요구가 할 조회입니다."""
    return [(f"{CALL_PREFIX}{other['index']}/{position}", _looked(other, registration.intents[other["intent"]]).tool)
            for place, other in enumerate(item.get("requirements", ()))
            if place not in completed and other["index"] not in {None, item["index"]} and not other.get("error")
            and other["intent"] in registration.intents and registration.intents[other["intent"]].tool
            for position, values in enumerate(_lookups(other, registration.intents[other["intent"]])) if not values["error"]]


def _compare(requirement, operands):
    operation = requirement["operation"]
    if operation is None or not operands:
        return None
    values = calculated_values(operands, operation, requirement.get("filters", []))
    if values is None:
        return None
    if all(type(value) is int for value in values):
        if operation == "SUM":
            return sum(values)
        if operation == "DIFFERENCE":
            return next(value for value, operand in zip(values, operands, strict=True) if operand["role"] == "COMPARAND") - next(
                value for value, operand in zip(values, operands, strict=True) if operand["role"] == "BASELINE")
    elif operation == "SUM":
        return None
    return values


def _is_producer(item):
    """다른 요구가 이 요구의 값을 쓰는지입니다."""
    others = item.get("requirements", ())
    place = next((place for place, other in enumerate(others) if other["id"] == item["id"]), None)
    return place is not None and any(place in other["dependsOn"] for other in others)


async def _execute_need(store, job, registration, item, completed, question):
    rule = registration.intents.get(item["intent"])
    if rule and rule.action == "READ" and item["outputs"] and not item["operation"]:
        told = told_when_empty(_spoken(item, question), {name: output.matches for name, output in rule.outputs.items() if output.path is not None})
        item = item | {"outputs": list(dict.fromkeys([*item["outputs"], *told]))}
    need = {"id": item["id"], "intent": item["intent"], "revision": job["revision"], "inputs": [], "facts": {},
            "requested": item["outputs"] + item["missingOutputs"], "scopes": [], "error": item.get("error"),
            "clarification": [], "operation": item["operation"] if item["index"] is not None else None}
    if need["error"] not in {None, "UNSUPPORTED", "OUT_OF_SCOPE"} or item["missingOutputs"]:
        need["clarification"] = (["outputs"] if item["missingOutputs"] else ["requirement"])
    if rule is None or need["error"]:
        return need | ({"notice": item["notice"]} if "notice" in item else {})
    whose = _whose(rule, item, question)
    if whose and whose.others:
        need["notice"] = f"{rule.own_only.notice} {NOT_COMPARED_TEXT}" if whose.compared else rule.own_only.notice
        if not whose.own:
            return need | {"error": "OUT_OF_SCOPE"}
    if rule.source_permissions:
        need["sources"] = registered_sources(store, job, rule)
        _, verdict = await current_source_scopes(store, job, need["sources"], Purpose.QUERY_RESULT)
        if verdict != "ALLOW":
            return need | {"error": permission_error(verdict)}
    if rule.document:
        return document_result(job, rule, item, {"error": "RAG_UNAVAILABLE"})
    if rule.action == "INVESTIGATE":
        need["investigation"] = True
        if sought := _sought(registration, item, question):
            need["sought"] = sought
    looked = _looked(item, rule)
    if rule.file_read and "file" not in item and says_lines(_spoken(item, question)):
        need["linesUnread"] = True
    if "unread" in item:
        need["unread"] = item["unread"]
    absent = set()  # 종류가 섞인 결과를 모두 읽어 한 행도 없음을 확인한 산출물

    async def read(position, values):
        """한 번 조회한 결과입니다. 조회하지 못했으면 그 상태가 곧 피연산자입니다."""
        requested = [values["output"]] if values["output"] else item["outputs"]
        nothing = {"facts": {}, "companions": {}, "requested": requested}
        if error := values["error"]:
            return nothing | {"target": values["target"], "operand": {
                "status": error, "target": values["target"], "period": values["period"], "facts": {}, "scopes": [], **_default_sources(values)}}
        request = _call_inputs(item, values, looked, completed, question)
        if request is None:
            unmet, scopes = (_unmet(item, completed, question, rule, registration) or _unusable_period(values, completed, question, rule)
                             or (None, []))
            # 확정한 시각으로 정한 기간이 너무 길면 기간을 직접 적었을 때처럼 다시 묻습니다.
            return nothing | {"target": None, "operand": {
                "status": "CONDITION_UNMET" if unmet else "DEPENDENCY_UNVERIFIED" if unmet is None else "TIME_WINDOW_REQUIRED", "target": None, "period": None, "facts": {}, "scopes": scopes,
                **({"unmet": unmet, "inputScopes": scopes} if unmet else {})}}
        result = await _execute_call(store, job, registration, item, position, request)
        primary = result["status"]
        source = looked
        if primary in {"SOURCE_UNAVAILABLE", "TIMEOUT"} and item.get("supplementalTool"):
            alternate = request | {"tool": item["supplementalTool"], "supplement": True}
            alternative = await _execute_call(store, job, registration, item, position, alternate)
            if alternative["status"] in USABLE:
                result = alternative
                source = replace(rule, source=alternate["tool"])
        if result["status"] in USABLE and "last" in item.get("file", {}):
            result, again = _last_lines(result, source, item["file"]["last"])
            if again:
                request = request | {"arguments": {rule.file_read.argument: again}, "targets": [entry | {"ref": again} for entry in request["targets"]], "target": again,
                                     "scopes": list({Scope.load(scope): scope for scope in request["scopes"] + result["scopes"]}.values())}
                refused = await _reserve_call(store, job, registration, item, f"{position}/last", request, _waiting_calls(registration, item, completed))
                result = QueryResult(refused).stored() if refused else await _execute_call(store, job, registration, item, f"{position}/last", request)
                primary = result["status"]
                if result["status"] in USABLE:
                    result, _ = _last_lines(result, source, item["file"]["last"])
        facts, companions, sought = {}, {}, values.get("search")
        if result["status"] in USABLE and sought:
            received, read_rows = result, None
            if sought.get("local") or sought["without"]:
                result, read_rows = _with_words(result, sought, source, request["target"])
            sought = _found_words(sought, received, source, request["period"], read_rows)
        if result["status"] in USABLE:
            facts = _data_facts(result, source, requested, request["target"], request["period"])
            companions = _data_facts(result, source, [name for name in rule.companions if name not in requested], request["target"], request["period"])
        return result | {"facts": facts, "companions": companions, "requested": requested, "target": request["target"], "role": values["role"],
                         "request": request, "result": result, "rule": source, "initialStatus": primary, **({"search": sought} if sought else {})}

    def operand(read, asked):
        if "operand" in read:
            return read["operand"]
        request, result, source, requested = (read[name] for name in ("request", "result", "rule", "requested"))
        below = _rows_below(source, {**read["companions"], **read["facts"]}, result["items"]) if source.mixed_rows else {}
        facts, companions, filters = read["facts"], _kept_companions(read, asked, below), asked.get("filters", [])
        # 모두 읽었는데 어느 행에도 값이 없는 산출물입니다. 답에서 없음으로 확정합니다.
        empty = [name for name in requested if (path := source.outputs[name].path) is not None
                 and all(_value(row, path) is None for row in result["items"])] if _complete_result(result) else []
        if source.mixed_rows and "step" not in read:
            absent.update(empty)
        shown = [] if "step" in read else [item["displaySelector"]] if item.get("displaySelector") else item.get("displaySelectors", [])
        edges = [selector for selector in shown if selector != "ONLY"]
        if "LATEST" in edges and not filters:
            for name, fact in (*facts.items(), *read["companions"].items()):
                if fact["kind"] == "instant" and "LATEST" in source.outputs[name].selectors:
                    _settle_last(fact, result, below)
        picked = None
        if edges and not filters and not item["operation"]:
            # 처음과 마지막 가운데 하나만 확정되면 그 행만 고르고 나머지는 답에서 확정하지 못했다고 적습니다.
            picked = next(filter(None, (_pick_rows(facts, read["companions"], chosen) for chosen in (edges, *([[edge] for edge in edges] if len(edges) > 1 else [])))), None)
        if picked and picked[0] not in facts:
            companions = companions | dict([picked])
        for name, fact in facts.items():
            fact.update(_default_sources(request))
            if fact["kind"] == "instant":
                _show_ends(fact, [selector for selector in shown if selector in source.outputs[name].selectors], filters)
        # 아래에서 처음·마지막 시각을 다시 찾으므로 읽은 칸은 그대로 두고 저장할 칸에서만 뺍니다.
        companions = {name: {key: value for key, value in fact.items() if key not in {"ends", "matched", "blankRows"}} for name, fact in companions.items()}
        found = {selector for fact in facts.values() for selector in fact.get("picked", ())}
        unsettled = [edge for edge in need.get("edges", ()) if not filters and edge not in found and _data_rows(facts.values())
                     and not any(fact["kind"] == "instant" for fact in facts.values())]
        for name, source_fact in read["companions"].items() if unsettled else ():
            # 그 행은 읽지 못했어도 요약의 처음·마지막 시각은 확정된 값입니다. 행마다의 시각은 함께 읽은 칸에 그대로 둡니다.
            if source_fact["kind"] == "instant" and (known := [edge for edge in unsettled if edge in source_fact.get("ends", {})]):
                facts[name] = {key: value for key, value in source_fact.items() if key not in {"blankRows", "unblank"}}
                _show_ends(facts[name], known, filters)
        # 요약으로 모두 확정했거나 물은 행을 골라 읽었으면 행 목록이 잘린 것은 이 요구가 못 읽은 것이 아닙니다.
        settled = (result["status"] == "PARTIAL" and bool(requested) and not filters and not unsettled and not any(fact.get("unsettled") for fact in facts.values())
                   and all(facts.get(name, {}).get("summary") or facts.get(name, {}).get("picked") for name in requested))
        if request.get("documents"):
            for fact in (*facts.values(), *companions.values()):
                for value in [*fact["values"], *fact.get("ends", {}).values()]:
                    value["documents"] = request["documents"]
                    value["scopes"] = list({Scope.load(scope): scope for scope in value["scopes"] + request["scopes"]}.values())
        events = _event_records(result, source, request["target"], request["period"])
        if "file" in item and result["status"] in USABLE:
            companions = _file_parts(result, source, request["target"])
        if registration.model_change and need["intent"] in registration.model_change.reads and result["status"] in USABLE:
            companions = companions | _named_model(result, source, request["target"], facts)
        return {"status": result["status"], "target": request["target"], "period": request["period"], **_default_sources(request),
                **({"settled": True} if settled else {}), **({"absentOutputs": empty} if empty else {}),
                "bindings": request["bindings"], "facts": facts, "role": read["role"],
                **({"companions": companions} if companions else {}),
                **({"search": read["search"]} if "search" in read else {}), **({"file": item["file"]} if "file" in item else {}),
                "inputScopes": request["scopes"],
                **({"eventRecords": events} if events else {}),
                **({"belowRows": below} if below else {}), **({"unsettled": unsettled} if unsettled else {}),
                **({"documents": request["documents"]} if request.get("documents") else {}),
                "scopes": list({Scope.load(scope): scope for scope in request["scopes"] + result["scopes"]}.values()),
                "warnings": result["warnings"], "retention": result["retention"], "missingFields": result["missingFields"],
                "initialStatus": read["initialStatus"], **{name: read[name] for name in ("step", "origin", "arguments", "observed") if name in read}}

    def viewed(request, result, source, step=None, own=frozenset()):
        """조사한 자료에서 등록한 산출물을 모두 읽은 (사실, 센 결과, 저장할 차례로 놓은 행)입니다."""
        facts = _data_facts(result, source, list(source.outputs), request["target"], request["period"]) if result["status"] in USABLE else {}
        return facts, *observed(source, result, facts, request["period"], step, own)

    def inspected(request, result, source, initial, facts, seen, rows, chosen=()):
        """조사한 자료 하나입니다. 답에 보여 줄 행과 문제를 기록한 행부터 남깁니다."""
        names = list(source.outputs)
        facts, seen = trimmed(facts, seen, rows, chosen)
        return result | {"facts": facts, "companions": {}, "requested": names, "target": request["target"], "role": None, "request": request,
                         "result": result, "rule": source, "initialStatus": initial, "observed": seen}

    async def followed(main):
        """주 조회에서 이어서 조회한 결과를 요구에 더합니다. 단계의 실패는 단계에만 남깁니다."""
        reads, skipped = await follow(
            rule, main, lambda position, request: _reserve_call(store, job, registration, item, position, request, _waiting_calls(registration, item, completed)),
            lambda position, request: _execute_call(store, job, registration, item, position, request), registration.comparison != "serial")
        held = viewed(main["request"], main["result"], main["rule"])
        views = [(None, main["rule"], held)]
        for found in reads:
            step = found["step"]
            own = frozenset(value["value"] for value in held[0].get(step.others, {}).get("values", ())) if step.others else frozenset()
            views.append((step, step.rule, viewed(found["request"], found["result"], step.rule, step, own)))
        # 어느 행을 보여 줄지는 모든 자료의 문제를 시각순으로 이어 본 뒤에 정해집니다.
        first, *chosen = kept_rows([(step, source, facts, seen) for step, source, (facts, seen, _) in views])
        if rule.problem:
            need["inputs"][0] = operand(inspected(main["request"], main["result"], main["rule"], main["initialStatus"], *held, first), asked)
        for found, (_, _, view), rows in zip(reads, views[1:], chosen, strict=True):
            seen = inspected(found["request"], found["result"], found["step"].rule, found["result"]["status"], *view, rows)
            need["inputs"].append(operand(seen | {"step": found["step"].id, "origin": found["origin"], "arguments": found["request"]["arguments"]}, {}))
        steps = need["inputs"][len(item["inputs"]):]
        need["scopes"].extend(scope for step in steps for scope in step["scopes"])
        need["facts"] = need_facts(need["inputs"])
        need["steps"] = step_records(rule, need["inputs"], skipped)
        if main["result"]["status"] not in USABLE and any(step["status"] in USABLE for step in steps):
            need["error"] = "PARTIAL"

    # 같은 도구 상한의 왼쪽 피연산자 우선순위를 보존합니다.
    reads = [await read(position, values) for position, values in enumerate(_lookups(item, rule))]
    asked = _asked(rule, registration, item, question, reads, completed) if rule.action == "READ" and "file" not in item else {}
    for source in reads:
        # 조건으로 말한 칸을 함께 읽지 않았으면 같은 응답에서 읽습니다.
        if "request" in source and (unread := [entry["output"] for entry in asked.get("filters", ()) if entry["output"] not in {**source["facts"], **source["companions"]}]):
            source["companions"] |= _data_facts(source["result"], source["rule"], unread, source["request"]["target"], source["request"]["period"])
    if whose and "names" in asked:
        asked["names"] = [name for name in asked["names"] if name not in whose.names]
    row_asked, also = asked.pop("edgeRow", False), asked.pop("also", [])
    if edges := asked.pop("edges", None):
        # 앞 조회의 값으로 쓰는 요구나 계산은 행을 골라내지 않습니다.
        if not item["operation"] and not _is_producer(item):
            chosen = [item["displaySelector"]] if item.get("displaySelector") else item.get("displaySelectors", [])
            chosen = [*chosen, *edges]
            item = item | {"displaySelector": None, "displaySelectors": [*(edge for edge in ("EARLIEST", "LATEST") if edge in chosen), *(["ONLY"] if "ONLY" in chosen else [])]}
            need |= {"edges": edges, **({"edgeRow": True} if row_asked else {})}
            named = next((name for name, output in rule.outputs.items() if output.evidence == "row" and output.path is not None), None)
            if row_asked and named and item["outputs"] and all(rule.outputs[name].kind == "instant" for name in item["outputs"]):
                also = [*also, named]  # 계획이 시각만 골랐어도 그 행이 무엇인지 물었으면 이름을 함께 답합니다
    if also and not item["operation"]:
        item = item | {"outputs": [*item["outputs"], *also]}
        need["requested"] = item["outputs"] + item["missingOutputs"]
        for source in reads:
            if "request" in source:
                source["requested"] = [*source["requested"], *also]
                source["facts"] |= _data_facts(source["result"], source["rule"], also, source["request"]["target"], source["request"]["period"])
                source["companions"] = {name: fact for name, fact in source["companions"].items() if name not in also}
    need.update(asked)
    if left := [name for name in item["outputs"] if name not in asked.get("dropped", ())]:
        # 빼 달라고 한 칸은 계획이 골랐어도 묻지 않은 것입니다. 남는 칸이 없으면 계획을 따릅니다.
        item = item | {"outputs": left}
        need["requested"] = left + item["missingOutputs"]
        reads = [source | {"requested": [name for name in source["requested"] if name in left] or source["requested"]} for source in reads]
        for source in reads:
            if "facts" in source and not item["operation"]:
                source["facts"] = {name: fact for name, fact in source["facts"].items() if name in source["requested"]}
    if hidden := sorted({name for source in reads for name in _unseen(source, asked) & ({entry["output"] for entry in asked.get("filters", ())} | _sorting(source, asked))}):
        need["hidden"] = hidden
    if rule.follow_ups and rule.problem:
        reads = [inspected(source["request"], source["result"], source["rule"], source["initialStatus"], *viewed(source["request"], source["result"], source["rule"]))
                 if "request" in source else source for source in reads]
    for source in reads:
        result = operand(source, asked)
        need["inputs"].append(result)
        need["scopes"].extend(result["scopes"])
        if result.get("documents"):
            need.setdefault("documents", []).extend(result["documents"])
        need["facts"].update(result["facts"])
        failure = result["status"]
        if failure in {"RESOURCE_NOT_FOUND", "TIME_WINDOW_REQUIRED"}:
            field = "target" if failure == "RESOURCE_NOT_FOUND" else "period"
            need["clarification"].append(field)
            if field == "target" and result["period"] is not None and ("periodSource" not in result or "periodSpoken" in result):
                need["confirmedPeriod"] = result["period"]
        if failure not in {"SUCCESS", "EMPTY", "CONDITION_UNMET"}:
            if failure == "PERMISSION_UNAVAILABLE" or "PERMISSION_UNAVAILABLE" in result.get("warnings", []):
                need["error"] = "PERMISSION_UNAVAILABLE"
            elif not result.get("settled"):
                need["error"] = need["error"] or failure
    answered = list(need["inputs"])
    if rule.follow_ups and "request" in reads[0]:
        await followed(reads[0])
    need["comparison"] = _compare(item | asked, answered)
    unmet = any(result["status"] == "CONDITION_UNMET" for result in answered)
    if item["operation"] and need["comparison"] is None and need["error"] is None and not unmet:
        need["error"] = "DEPENDENCY_UNVERIFIED"
    if not item["operation"] and item["outputs"] and not set(item["outputs"]) <= need["facts"].keys() | absent:
        if any(result["status"] not in {"EMPTY", "CONDITION_UNMET"} for result in answered):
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
    targets = [values["target"] for item in planned["requirements"] for values in item.get("inputs", ()) if isinstance(values["target"], str)]
    pending = {index: item | {"planTargets": targets, "requirements": planned["requirements"]} for index, item in enumerate(planned["requirements"])}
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


def _clarification_text(needs, question):
    """되묻는 말에, 함께 요청한 실행이나 범위 밖의 일은 할 수 없다는 안내를 붙입니다."""
    refused = UNSUPPORTED_TEXT if any(need["error"] == "UNSUPPORTED" for need in needs) else None
    return outside_scope_notice(needs, "\n".join(part for part in (question, refused) if part))


def _outside(need):
    """범위 밖의 것을 함께 물은 요구의 안내입니다."""
    return need.get("notice") or (OUT_OF_SCOPE_TEXT if need["error"] == "OUT_OF_SCOPE" else None)


def outside_scope_notice(needs, text=None):
    return "\n".join(dict.fromkeys(filter(None, (text, *map(_outside, needs))))) or None


def source_dependencies(gathered):
    """답이 기대는 원천 권한과 문서입니다. 저장한 답을 다시 볼 때 이 값으로 확인합니다."""
    needs = gathered["requirements"]
    needs = needs + [need["supplement"] for need in needs if "supplement" in need]
    scopes = list({Scope.load(scope): scope for scope in
                   gathered.get("restyledScopes", []) + [scope for need in needs for scope in need["scopes"]]}.values())
    source = {"hostScopes": scopes} if scopes else {}
    if sources := [entry for need in needs if need["scopes"] for entry in need.get("sources", [])]:
        source["sources"] = sources
    if documents := list({(ref["bucket"], ref["objectKey"], ref["revision"], ref["aclRevision"]): ref
                          for need in needs for ref in need.get("documents", [])}.values()):
        source["documents"] = documents
    return source


def public_outcome(gathered):
    from .answers import instant_for_display

    if gathered.get("permissionUnavailable"):
        return access_failure("UNKNOWN")
    needs = gathered["requirements"]
    supplements = [need["supplement"] for need in needs if "supplement" in need]
    outside = any(map(_outside, needs))
    errors = [need["error"] for need in needs + supplements if need["error"] not in {None, "OUT_OF_SCOPE"}]
    clarification = [field for need in needs for field in need["clarification"]]
    source = source_dependencies(gathered)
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
                    # 이어서 조회한 로그·추적·코드는 답이 가려서 보여 주므로 원문을 따로 싣지 않습니다.
                    main = need_facts([operand for operand in need["inputs"] if "step" not in operand])
                    report["observations"] = {name: [instant_for_display(value["value"]) if fact["kind"] == "instant" else value["value"]
                                                      for value in fact["values"]]
                                              for name, fact in main.items()}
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
        text = _clarification_text(needs, text)
        answer = payload("PARTIAL" if gathered["hasFacts"] else "NO_EVIDENCE", text)
        if gathered["hasFacts"]:
            return Outcome("PARTIAL", "PARTIAL", payload=answer, clarification=followup,
                           assistant_text=text, source_dependencies=source)
        return Outcome("FAILED", "FAILED", code, answer, followup, text)
    if errors and not gathered["hasFacts"]:
        if set(errors) == {"UNSUPPORTED"}:
            text = outside_scope_notice(needs, UNSUPPORTED_TEXT)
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
            text = outside_scope_notice(needs)
            return Outcome("SUCCEEDED", "UNSUPPORTED", payload=payload("NO_EVIDENCE", text), assistant_text=text)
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
            stored.extend((operand.get("observed") or {}).get("scopes", []))
            for fact in (*operand.get("facts", {}).values(), *operand.get("companions", {}).values()):
                for value in fact["values"]:
                    stored.extend(value["scopes"])
                stored.extend(fact.get("matched", {}).get("scopes", []))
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
            # 이어서 한 조회의 거절은 그 단계에만 남깁니다.
            denied = [] if "step" in operand else rejected
            protected_args = operand.get("inputScopes", [])
            verdict = _verdict(protected_args, verdicts)
            if verdict != "ALLOW":
                error = permission_error(verdict)
                denied.append(error)
                # 볼 수 없게 된 값으로 정한 대상·기간과 그 값을 담은 결속도 남기지 않습니다.
                inputs.append(operand | {"status": error, "facts": {}, "scopes": [], "eventRecords": [], "target": None, "period": None,
                                         "bindings": {}, "inputScopes": [], "companions": {}, "unmet": None,
                                         **({"belowRows": {}} if "belowRows" in operand else {}),
                                         **({"observed": None} if "observed" in operand else {}), **({"origin": None, "arguments": {}} if "step" in operand else {})})
                current.pop("confirmedPeriod", None)
                continue
            searched = operand.get("search")
            if searched and any(_verdict(value["scopes"], verdicts) != "ALLOW" for value in searched.get("total", {}).values()):
                operand = operand | {"search": {key: value for key, value in searched.items() if key != "total"}}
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
                    # 선행값으로 쓰려고 남긴 요약의 시각은 조회가 끝난 뒤 쓰이지 않으므로 다시 확인한 결과에 남기지 않습니다.
                    kept = len(values) == len(fact["values"])
                    facts[name] = {key: value for key, value in fact.items() if key not in {"ends", "matched"}} | {
                        "values": values, "complete": fact["complete"] and kept, "read": fact.get("read", False) and kept,
                        **({"matched": fact["matched"]} if "matched" in fact
                           and _verdict(fact["matched"]["scopes"], verdicts) == "ALLOW" else {})}
            # 묻지 않은 칸은 볼 수 없게 됐어도 알릴 것이 없으므로 빼기만 합니다. 조건으로 쓴 칸이면 답이 확정하지 못했다고 적습니다.
            companions, withheld = {}, bool(dropped)
            for name, fact in operand.get("companions", {}).items():
                withheld |= any(_verdict(value["scopes"], verdicts) != "ALLOW" for value in fact["values"])
                if values := [value for value in fact["values"] if _verdict(value["scopes"], verdicts) == "ALLOW"]:
                    kept = len(values) == len(fact["values"])
                    companions[name] = fact | {"values": values, "complete": fact["complete"] and kept, "read": fact["read"] and kept}
            allowed = [scope for fact in (*facts.values(), *companions.values()) for value in [*fact["values"], *([fact["matched"]] if "matched" in fact else [])]
                       for scope in value["scopes"]]
            for event in operand.get("eventRecords", []):
                verdict = _verdict(event["scopes"], verdicts)
                if verdict == "ALLOW":
                    events.append(event)
                    allowed.extend(event["scopes"])
                else:
                    dropped.append(verdict)
            seen = operand.get("observed")
            if seen and seen["scopes"]:
                verdict = _verdict(seen["scopes"], verdicts)
                if verdict == "ALLOW":
                    allowed.extend(seen["scopes"])
                else:
                    seen = None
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
                denied.append(error)
                status = "PARTIAL" if facts or events else error
                withheld |= status == "DENIED"
            inputs.append(operand | {"status": status, "facts": facts, "scopes": protected_args + allowed,
                                     **({"companions": companions} if "companions" in operand else {}),
                                     **({"withheld": True} if withheld else {}), **({"observed": seen} if "observed" in operand else {}),
                                     **({"eventRecords": events} if "eventRecords" in operand else {})})
        current["inputs"] = inputs
        if inputs:
            current["facts"] = need_facts(inputs)
            current["scopes"] = [scope for item in inputs for scope in item["scopes"]]
        if "steps" in record:
            current["steps"] = visible_steps(record["steps"], inputs)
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
        elif rejected or any(item["status"] in {"DENIED", "PARTIAL"} and not item.get("settled") for item in inputs if "step" not in item):
            current["error"] = current["error"] or "DENIED"
        needs.append(current)
    return gathered | {"requirements": needs, "hasFacts": any(need["facts"] for need in needs)}


async def finish_workflow(store, job, gathered, draft, result, registration, change=None, review=None):
    """답을 확정합니다. `change`와 `review`는 함께 요청한 모델 변경과 코드 검토의 결과이며, 조회한 것이 없으면 그 결과만으로 답합니다."""
    from . import code_review
    from .answers import accepted_sentences, all_visible, answer_draft, build_result, restyled_result
    from .model_change import combined, withheld

    raw = result.get("structured") if result else None
    error = result.get("error") if result else None
    supported, checked = (result.get("supported", frozenset()), result.get("checked", ())) if result else (frozenset(), ())

    async def answer(current, live, change, review=None):
        if review is not None:
            alone = change is None and not current["requirements"]
            outcome, rejected = (None, []) if alone else await answer(current, live, change)
            context = {key: value for key, value in current.items() if key != "restyledSnapshot"} if alone else outcome.workflow_context
            return replace(code_review.combined(outcome, review, job["id"]), workflow_context=context | {
                "requirements": context["requirements"] + review["requirements"]}), rejected
        if change is not None:
            context = {key: value for key, value in current.items() if key != "restyledSnapshot"} | {
                "requirements": current["requirements"] + change["requirements"]}
            if not current["requirements"]:
                return replace(combined(None, change), workflow_context=context), []
            outcome, rejected = await answer(current, live, None)
            return replace(combined(outcome, change), workflow_context=context), rejected
        # 문장의 번호는 보낸 사실(`draft`) 기준이므로 지금 볼 수 있는 사실(`live`)로 옮겨 대조합니다.
        # 형태소 사전을 처음 읽는 동안 다른 작업의 임대 갱신이 밀리지 않도록 별도 스레드에서 대조합니다.
        accepted, rejected = await asyncio.to_thread(accepted_sentences, raw, draft, live, supported if all_visible(checked, live) else frozenset()
                                                     ) if raw is not None else ([], [])
        outcome = (restyled_result(job, current) if current.get("restyled")
                   else build_result(current, live, accepted, writing_error=error))
        return replace(outcome, workflow_context={key: value for key, value in current.items() if key != "restyledSnapshot"}), rejected

    outcome, rejected = await answer(gathered, draft, change, review)
    if error:
        rejected.append((result.get("model") or {}).get("diagnostic") or {"reason": error})
    if rejected:
        outcome = replace(outcome, diagnostics=tuple(rejected))
    committed = await store.commit_outcome(job["id"], job["attempt"], outcome,
                                           worker_id=job["worker_id"], ownership=job["ownership"])
    if committed in (CommitResult.COMMITTED, CommitResult.STALE):
        return committed is CommitResult.COMMITTED
    # 저장하기 직전에 권한이 바뀌었으면 지금 볼 수 있는 결과로 사실과 문장을 다시 만듭니다.
    current = await _current_results(store, job, gathered)
    live = answer_draft(job, current, registration, draft.question) if draft else None

    async def allowed(scopes):
        identity = ExecutionIdentity.from_job(job)
        checked = await decide_scopes(store.access, identity=identity, purpose=Purpose.RESULT_COMMIT,
                                      scopes=_stored_scopes(scopes), expires=identity.deadline)
        return _verdict(scopes, checked) == "ALLOW"

    if change is not None and change["scopes"] and not await allowed(change["scopes"]):
        change = withheld(change)
    if review is not None and review["scopes"] and not await allowed(review["scopes"]):
        review = code_review.withheld(review)
    outcome, _ = await answer(current, live, change, review)
    committed = await store.commit_outcome(job["id"], job["attempt"], outcome,
                                           worker_id=job["worker_id"], ownership=job["ownership"])
    if committed in (CommitResult.COMMITTED, CommitResult.STALE):
        return committed is CommitResult.COMMITTED
    fallback = access_failure("UNKNOWN" if committed is CommitResult.UNKNOWN else "DENY")
    result = await store.commit_outcome(job["id"], job["attempt"], fallback,
                                        worker_id=job["worker_id"], ownership=job["ownership"])
    return result is CommitResult.COMMITTED
