import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4, uuid5

from psycopg.types.json import Jsonb

from ..authorization import (
    ExecutionIdentity, Purpose, Scope, aggregate, approve_use, decide_scopes, permission_error, select_source_scopes,
    source_candidates,
)
from ..investigation import problem_terms
from ..model_contract import fingerprint
from ..runtime import lock_gate, one
from ..scheduler import latest_calls, queue_stage
from ..wire import mask_text
from .documents import document_titles
from .index import index_for_job, load_candidates, load_titles, reference, references_current
from .search import MAX_REQUIREMENTS, SUPPLEMENT_LIMIT, normalize

ROUND_PREFIX = "rag.round/"
QUERY_PREFIX = "rag.query/"


def _stored_scopes(values):
    return [Scope.load(scope) for scope in values]


async def _evaluate_sources(store, job, tools, scopes, references, sources=()):
    identity = ExecutionIdentity.from_job(job)
    host = store.access.host(identity.system_id)
    if host is None or not await store.hosts._live(identity, host):
        return [], {}, "UNAVAILABLE", []
    async with store.pool.connection() as db:
        state = await one(db, "SELECT policy FROM broker.rag_state WHERE system_id = %s", (identity.system_id,))
        policy = [source.stored() for source in store.access.document_sources(identity.system_id)]
        if state != {"policy": policy}:
            return [], {}, "UNAVAILABLE", []
        if not await references_current(db, identity.system_id, references, identity.permissions):
            return [], {}, "DENY", []
    requested = _stored_scopes(scopes)
    candidates = [
        (area, Scope.for_resource(area["tool"], area["resource"], host.tools[area["tool"]]))
        for area in policy if area["tool"] in tools
    ]
    grants = source_candidates({"sources": list(sources)}, identity.permissions)
    if grants is None:
        return [], {}, "DENY", []
    verdicts = await decide_scopes(
        store.access, identity=identity, purpose=Purpose.QUERY_RESULT, expires=identity.deadline,
        scopes=[*requested, *(scope for _, scope in candidates), *(scope for group in grants for scope in group)],
    )
    alternatives, grant_verdict = select_source_scopes(grants, verdicts)
    accepted = [(area, scope) for area, scope in candidates if verdicts[scope] == "ALLOW"]
    verdict = aggregate([grant_verdict, *(verdicts[scope] for scope in requested)])
    if verdict == "ALLOW" and not accepted:
        verdict = "UNKNOWN" if any(verdicts[scope] == "UNKNOWN" for _, scope in candidates) else "DENY"
    if verdict != "ALLOW":
        return [], {}, verdict, []
    return ([area for area, _ in accepted],
            {(area["bucket"], area["prefix"]): scope.stored() for area, scope in accepted}, verdict, alternatives)


async def _permitted_sources(store, job, tools, scopes, references):
    areas, grants, verdict, _ = await _evaluate_sources(store, job, tools, scopes, references)
    return areas, grants, verdict


def _source_error(verdict):
    return "RAG_UNAVAILABLE" if verdict == "UNAVAILABLE" else permission_error(verdict)


def _query_stage(number, position):
    return f"{QUERY_PREFIX}{number}/{position}"


async def advance_round(store, job, number, requests):
    from ..execution import _current, _save, _stage

    name = f"{ROUND_PREFIX}{number}"
    if not 1 <= number <= 2 or not 1 <= len(requests) <= MAX_REQUIREMENTS:
        raise ValueError("문서 검색 라운드 한도를 확인해 주세요")
    async with store.pool.connection() as db, db.transaction():
        if await _current(db, store, job) is None:
            return {"needs": {}, "stop": True}
        prior = await _stage(db, job, name)
        if prior and prior["state"] == "CONFIRMED":
            return prior["result"]
        if not prior:
            index = await index_for_job(db, job)
            fixed = {"index": str(index["id"]) if index else None, "requests": requests}
            await db.execute("""
                INSERT INTO broker.job_stage (job_id,stage,role,input,state) VALUES (%s,%s,'local',%s,'RUNNING')
                """, (job["id"], name, Jsonb(fixed)))
        else:
            fixed = prior["input"]
            if fixed["requests"] != requests:
                return {"needs": {}, "stop": True}

    async with store.pool.connection() as db:
        existing = {row["stage"] for row in await (await db.execute("""
            SELECT stage FROM broker.job_stage WHERE job_id = %s AND starts_with(stage, %s)
            """, (job["id"], f"{QUERY_PREFIX}{number}/"))).fetchall()}
    initial = {}
    for offset, request in enumerate(requests):
        stage = _query_stage(number, offset)
        if not fixed["index"]:
            initial[request["id"]] = {"error": "RAG_UNAVAILABLE"}
            continue
        if stage in existing:
            continue
        areas, _, verdict = await _permitted_sources(store, job, request["tools"], request["scopes"], request["dependencies"])
        if not areas:
            initial[request["id"]] = {"error": _source_error(verdict)}
            continue
        accepted = await queue_stage(store, job["id"], job["worker_id"], job["ownership"], stage, "query_embedding",
                                     {"items": [request["query"]]})
        if not accepted:
            initial[request["id"]] = {"error": "RAG_UNAVAILABLE"}

    async with store.pool.connection() as db:
        calls = {entry["stage"]: entry for entry in await latest_calls(db, job["id"]) if entry["stage"].startswith(QUERY_PREFIX)}
        stages = {offset: await _stage(db, job, _query_stage(number, offset)) for offset in range(len(requests))}
        if any(stage and stage["state"] in {"PENDING", "RUNNING"} for stage in stages.values()):
            return None
    results = dict(initial)
    ready = []
    for offset, request in enumerate(requests):
        identifier = request["id"]
        if identifier in initial:
            continue
        stage = stages[offset]
        call = calls.get(_query_stage(number, offset))
        if not stage or stage["state"] != "CONFIRMED" or not call or not stage["result"]:
            results[identifier] = {"error": (stage["result"] or {}).get("error", "RAG_UNAVAILABLE") if stage else "RAG_UNAVAILABLE"}
            continue
        areas, grants, verdict = await _permitted_sources(store, job, request["tools"], request["scopes"], request["dependencies"])
        if not areas:
            results[identifier] = {"error": _source_error(verdict)}
            continue
        from ..review import search_hints

        hints = await search_hints(store, job, request["query"], request["tools"])
        ready.append((request | {"reviewHints": hints}, stage["result"], areas, grants))

    identity = ExecutionIdentity.from_job(job)
    candidates, titles = [], {}
    async with store.pool.connection() as db, db.transaction():
        await db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        index = await one(db, "SELECT * FROM broker.rag_index WHERE id::text = %s AND system_id = %s",
                          (fixed["index"], job["owner_system"])) if fixed["index"] else None
        if fixed["index"] and index is not None and str(index["id"]) == fixed["index"]:
            for request, response, areas, grants in ready:
                try:
                    if response["space"] != index["space"] or len(response["vectors"]) != 1:
                        raise ValueError
                    permitted = await load_candidates(db, index, identity.permissions, areas)
                    candidates.append((request, response["vectors"][0], permitted, grants))
                except (ValueError, TypeError, KeyError):
                    results[request["id"]] = {"error": "RAG_UNAVAILABLE"}
            if candidates:
                titles = await load_titles(db, identity.system_id, identity.permissions)
        else:
            for request, _, _, _ in ready:
                results[request["id"]] = {"error": "RAG_UNAVAILABLE"}

    from .search import search_round

    # 형태소 분석과 코사인 계산은 다른 시스템의 접수와 철회를 기다리게 하지 않습니다.
    ranked = await asyncio.to_thread(search_round, candidates) if candidates else []
    async with store.pool.connection() as db, db.transaction():
        live = await _current(db, store, job)
        if live is None:
            return {"needs": {}, "stop": True}
        if candidates:
            for (request, _, _, grants), match in zip(candidates, ranked, strict=True):
                if match["failed"]:
                    results[request["id"]] = {"error": "RAG_UNAVAILABLE"}
                    continue
                hints = request["reviewHints"]
                if not await references_current(db, identity.system_id,
                        [reference(row) for row in match["parents"]] + hints["documents"], identity.permissions):
                    results[request["id"]] = {"error": "DENIED"}
                    continue
                parents = []
                for row in match["parents"]:
                    source = next(scope for (bucket, prefix), scope in grants.items()
                                  if row["bucket"] == bucket and row["objectKey"].startswith(prefix))
                    parents.append(reference(row) | {
                        "title": row["title"], "section": row["section"], "lineFrom": row["parentFrom"],
                        "lineTo": row["parentTo"], "body": row["parentBody"], "scope": source,
                        "children": row["parentChildren"], "documentTitles": document_titles(row["parentBody"], titles.get(row["bucket"], {})),
                        "reviewDocuments": hints["documents"], "reviewScopes": hints["scopes"],
                    })
                results[request["id"]] = {"error": None if match["sufficient"] else "RAG_INSUFFICIENT", "parents": parents}
        metrics = {
            "requirements": [entry["id"] for entry in requests], "searched": len(candidates),
            "engineCalls": len(candidates), "embeddingInputs": sum(len(call["input"]["items"])
                                                                   for call in calls.values()
                                                                   if call["stage"].startswith(f"{QUERY_PREFIX}{number}/")
                                                                   and call["receipt"]),
            "embeddingCalls": sum(1 for call in calls.values() if call["stage"].startswith(f"{QUERY_PREFIX}{number}/")
                                  and call["receipt"]),
            "embeddingTokens": sum((call["rag_usage"] or {}).get("prompt_tokens", 0)
                                   for call in calls.values() if call["stage"].startswith(f"{QUERY_PREFIX}{number}/")),
            "embeddingSeconds": sum((call["released_at"] - call["consumed_at"]).total_seconds()
                                    for call in calls.values() if call["stage"].startswith(f"{QUERY_PREFIX}{number}/")
                                    and call["receipt"] and call["released_at"] and call["consumed_at"]),
        }
        result = {"needs": results, "metrics": metrics}
        await _save(db, live, name, result)
        return result


async def authorize_query(store, job, stage, approval, generation, timeout):
    from ..execution import _current, _stage

    try:
        number, position = (int(part) for part in stage.removeprefix(QUERY_PREFIX).split("/"))
    except ValueError:
        return "UNKNOWN"
    async with store.pool.connection() as db:
        planned = await _stage(db, job, f"{ROUND_PREFIX}{number}")
        request = planned["input"]["requests"][position] if planned else None
    if request is None:
        return "UNKNOWN"
    areas, grants, verdict, alternatives = await _evaluate_sources(
        store, job, request["tools"], request["scopes"], request["dependencies"], request.get("sourceGrants", []),
    )
    if not areas:
        return "UNKNOWN" if verdict == "UNAVAILABLE" else verdict
    scopes = list(dict.fromkeys([*_stored_scopes(grants.values()), *_stored_scopes(request["scopes"]), *alternatives]))
    identity = ExecutionIdentity.from_job(job)
    try:
        expires = identity.deadline_bound(datetime.now(UTC) + timedelta(seconds=timeout + 2))
    except (ValueError, OSError, OverflowError):
        return "UNKNOWN"
    async with store.pool.connection() as db, db.transaction():
        if await _current(db, store, job) is None or not await references_current(
                db, identity.system_id, request["dependencies"], identity.permissions):
            return "UNKNOWN"
        locked = await one(db, "SELECT generation FROM broker.rag_state WHERE system_id = %s", (identity.system_id,))
        saved = await db.execute("""
            INSERT INTO broker.workflow_model_approval (call_id,attempt,ownership,input_digest,scopes_digest,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
            """, (approval.call_id, approval.attempt, approval.ownership, approval.digest,
                  fingerprint([scope.stored() for scope in scopes]), expires))
        if saved.rowcount != 1:
            return "UNKNOWN"
        await db.execute("INSERT INTO broker.rag_model_approval VALUES (%s,%s,%s,%s)",
                         (approval.call_id, approval.attempt, generation, Jsonb({
                             "documents": request["dependencies"], "policyGeneration": locked["generation"],
                         })))
    grant = await approve_use(store.access, identity, Purpose.MODEL_SEND, uuid5(approval.call_id, str(approval.attempt)),
                              scopes, expires=expires, input_digest=approval.digest)
    if grant.verdict != "ALLOW":
        return grant.verdict
    async with store.pool.connection() as db, db.transaction():
        if (await _current(db, store, job) is None
                or not await references_current(db, identity.system_id, request["dependencies"], identity.permissions)):
            return "UNKNOWN"
        current = await one(db, "SELECT generation FROM broker.rag_state WHERE system_id = %s", (identity.system_id,))
        if current != locked:
            return "UNKNOWN"
        saved = await db.execute("""
            UPDATE broker.workflow_model_approval SET approved = true, decision_id = %s, policy_revision = %s
            WHERE call_id = %s AND attempt = %s AND ownership = %s AND input_digest = %s
              AND NOT approved AND expires_at > clock_timestamp()
            """, (grant.decision_id, grant.policy_revision, approval.call_id, approval.attempt,
                  approval.ownership, approval.digest))
        return "ALLOW" if saved.rowcount == 1 else "UNKNOWN"


def document_request(item, rule, completed, question, supplementary=False):
    from ..execution import _call_inputs

    if not item["inputs"]:
        return None
    user_input = item["inputs"][0]
    if user_input["error"]:
        return None
    bound = _call_inputs(item, user_input, rule, completed, question)
    if bound is None:
        return None
    left, right = item["span"]["start"], item["span"]["end"]
    excerpt = question[left:right]
    if supplementary and not item["dependsOn"]:
        # 보완 질의는 같은 발화 구간에서 문장부호와 요청 표현을 제거합니다.
        excerpt = " ".join(word for word in excerpt.split() if word.rstrip(".?!") not in {"알려", "주세요", "설명해"}) or excerpt
    target = [bound["target"]] if isinstance(bound["target"], str) else []
    identifiers = target + (bound["period"] or [])
    for identifier in identifiers:
        if identifier not in excerpt:
            excerpt += " " + identifier
    query = normalize(mask_text(excerpt))
    subjects = [name for name in item.get("subjects", ()) if normalize(name) in query]
    return {"id": item["id"], "query": query, "targets": identifiers,
            "tools": [rule.document or item["optionalDocument"]], "scopes": bound["scopes"],
            "dependencies": bound.get("documents", []), **({"subjects": subjects} if subjects else {})}

def observed_terms(rule, record):
    """조사에서 확인한 것으로 문서를 찾을 말과, 그 가운데 문제를 이르는 값입니다. 답에서 인용할 줄도 이 말로 고릅니다."""
    # 장애 시각이나 새 업무 인수는 문서에서 고르지 않습니다. 확인된 업무 관측의 값만 검색에 사용합니다.
    problems = problem_terms(rule, record["inputs"])
    found = list(problems)
    found += [value for operand in record["inputs"] if "step" not in operand for name, fact in operand["facts"].items()
              if fact["kind"] == "string" and name in record["requested"] for value in fact["values"]]
    values = [value for value in found
              if isinstance(value["value"], str) and 0 < len(value["value"].encode("utf-8")) <= 160
              and mask_text(value["value"]) == value["value"]]
    distinct = {}
    for row in values:
        if term := normalize(row["value"]):
            distinct.setdefault(term, row)
    selected = list(distinct.values())[:4]
    return selected, [row for row in selected if any(row is value for value in problems)]


def observation_request(item, rule, record):
    if rule.action != "INVESTIGATE" or not item.get("optionalDocument") or record["clarification"]:
        return None
    selected, problems = observed_terms(rule, record)
    if not selected:
        return None
    terms, named = [row["value"] for row in selected], [row["value"] for row in problems]
    scopes = list({Scope.load(scope): scope for row in selected for scope in row["scopes"]}.values())
    return {"id": item["id"], "query": normalize(mask_text(rule.description + " " + " ".join(terms))),
            "targets": terms, "tools": [item["optionalDocument"]], "scopes": scopes,
            "dependencies": record.get("documents", []), "evidenceLimit": SUPPLEMENT_LIMIT, **({"problems": named} if named else {})}


def supplemental_result(result, observation_scopes=()):
    error = "RAG_DENIED" if result["error"] == "DENIED" else result["error"]
    parents = result.get("parents", []) if not error else []
    return {"error": error, "parents": parents,
            "documents": [ref for row in parents for ref in [reference(row), *row.get("reviewDocuments", [])]],
            "scopes": list({Scope.load(scope): scope for scope in [*observation_scopes,
                            *(scope for row in parents for scope in [row["scope"], *row.get("reviewScopes", [])])]
                            }.values()) if parents else []}


def _document_values(rule, item, parents):
    scopes = list({Scope.load(scope): scope for row in parents for scope in [row["scope"], *row.get("reviewScopes", [])]}.values())
    found = {}
    for name in item["outputs"]:
        output = rule.outputs[name]
        if output.evidence != "document":
            continue
        values = []
        for parent in parents:
            children = parent.get("children", [])
            for child in children:
                cells = [cell.partition("=") for line in child["body"].splitlines() for cell in line.split(" | ")]
                matches = ([value for name, separator, value in cells if name == output.path and separator and value.strip()]
                           if output.path else [child["body"]] if output.kind == "string"
                           and output.cardinality == "multiple" else [])
                for raw in matches:
                    value = _normalize_document_value(raw, output.kind)
                    if value is None:
                        continue
                    values.append({"value": value, "row": None, "scopes": [parent["scope"]] + parent.get("reviewScopes", []),
                                   "documents": [reference(parent)] + parent.get("reviewDocuments", []), "field": output.path,
                                   "record": {"title": parent["title"], "section": parent["section"],
                                              "lineFrom": child["line_from"], "lineTo": child["line_to"],
                                              "body": child["body"]}})
        if output.cardinality == "single" and len({value["value"] for value in values}) != 1:
            continue
        if output.cardinality == "single" and values:
            first = values[0]
            values = [first | {"documents": list({tuple(sorted(ref.items())): ref
                                                  for value in values for ref in value["documents"]}.values()),
                               "scopes": list({Scope.load(scope): scope for value in values
                                               for scope in value["scopes"]}.values())}]
        if values:
            found[name] = {"values": values, "unit": output.unit, "kind": output.kind,
                           "complete": True, "source": rule.source, "target": None, "period": None, "label": output.description,
                           "completeScopes": scopes}
    return found, scopes


def _normalize_document_value(value, kind):
    from ..execution import _time

    if kind == "integer":
        return int(value) if value.isascii() and value.isdecimal() else None
    if kind == "boolean":
        return value == "true" if value in {"true", "false"} else None
    if kind == "instant":
        try:
            _time(value, UTC)
        except (ValueError, TypeError):
            return None
    return value if kind in {"string", "instant"} else None


def document_result(job, rule, item, result):
    error = item.get("error") or result.get("error")
    source_permissions = rule.source_permissions if rule else ()
    if source_permissions and not set(source_permissions).intersection(job["permission_codes"]):
        error = "DENIED"
    clarification = (["outputs"] if item["missingOutputs"] else
                     ["target"] if error == "RESOURCE_NOT_FOUND" else
                     ["period"] if error == "TIME_WINDOW_REQUIRED" else
                     ["requirement"] if item.get("error") else [])
    parents = result.get("parents", []) if not error else []
    facts, scopes = _document_values(rule, item, parents)
    if not error and not set(item["outputs"]) <= facts.keys():
        error = "RAG_INSUFFICIENT"
    if not facts:
        scopes, parents = [], []
    operand = {"status": error or "SUCCESS", "facts": facts, "scopes": scopes, "target": None, "period": None}
    return {"id": item["id"], "intent": item["intent"], "revision": job["revision"], "inputs": [operand],
            "facts": facts, "requested": item["outputs"] + item["missingOutputs"], "scopes": scopes, "error": error,
            "clarification": clarification, "operation": None,
            **({"dependsOn": [item["requirements"][place]["id"] for place in item["dependsOn"]]} if item.get("dependsOn") else {}),
            "documents": [ref for row in parents for ref in [reference(row), *row.get("reviewDocuments", [])]], "parents": parents}


async def gather_documents(store, job, registration, planned, question, drive, registered_document_tools):
    from ..execution import _execute_need, registered_sources

    completed = {}
    pending = {idx: item | {"requirements": planned["requirements"], "subjects": planned.get("subjects", [])}
               for idx, item in enumerate(planned["requirements"])}
    insufficient = {}
    optional = {}
    attempted_optional = set()
    number = 0

    def complete_ordinary(index, item, record):
        completed[index] = record
        del pending[index]
        if item.get("optionalDocument") in registered_document_tools:
            request = observation_request(item, registration.intents[item["intent"]], record)
            if request:
                optional[index] = (item, request)

    while pending or insufficient or optional:
        ready = {idx: item for idx, item in pending.items() if set(item["dependsOn"]) <= completed.keys()}
        document_items = dict(insufficient) | {idx: item for idx, (item, _) in optional.items()}
        ordinary = {}
        for idx, item in ready.items():
            rule = registration.intents.get(item["intent"])
            if rule and rule.document and not item.get("error"):
                document_items[idx] = item
            else:
                ordinary[idx] = item
        if not ready and not document_items:
            # 순환은 분류 검증에서 거부하고 실행 중 소진은 미확정으로 남깁니다.
            for idx, item in pending.items():
                rule = registration.intents.get(item["intent"])
                completed[idx] = (document_result(job, rule, item, {"error": "DEPENDENCY_UNVERIFIED"})
                                  if rule and rule.document else
                                  await _execute_need(store, job, registration, item, completed, question))
            break
        if ordinary and (number > 0 or not document_items):
            # 이미 결정된 조회를 마쳐 보완 라운드의 새로 실행 가능한 요구를 모읍니다.
            async def execute(index, item):
                result = await _execute_need(store, job, registration, item, completed, question)
                complete_ordinary(index, item, result)

            if registration.comparison == "serial":
                for idx, item in ordinary.items():
                    await execute(idx, item)
            else:
                async with asyncio.TaskGroup() as group:
                    for idx, item in ordinary.items():
                        group.create_task(execute(idx, item))
            continue
        requested = []
        selected = {}
        if number < min(2, planned["searchRounds"]):
            identity = ExecutionIdentity.from_job(job)
            grants_by_item = {
                idx: registered_sources(store, job, registration.intents[item["intent"]])
                for idx, item in document_items.items()
            }
            grant_groups = {idx: source_candidates({"sources": grants}, identity.permissions)
                            for idx, grants in grants_by_item.items()}
            checked = await decide_scopes(
                store.access, identity=identity, purpose=Purpose.QUERY_RESULT, expires=identity.deadline,
                scopes=(scope for groups in grant_groups.values() if groups is not None for group in groups for scope in group),
            )
            for idx, item in sorted(document_items.items()):
                rule = registration.intents[item["intent"]]
                grants = grants_by_item[idx]
                _, verdict = select_source_scopes(grant_groups[idx], checked)
                if verdict != "ALLOW":
                    error = permission_error(verdict)
                    if idx in optional:
                        completed[idx]["supplement"] = supplemental_result({"error": error})
                        del optional[idx]
                    else:
                        completed[idx] = document_result(job, rule, item, {"error": error})
                        pending.pop(idx, None)
                        insufficient.pop(idx, None)
                    continue
                if idx in optional:
                    request = optional[idx][1]
                    if idx in attempted_optional:
                        request = request | {"query": normalize(" ".join(request["targets"]))}
                else:
                    request = document_request(item, rule, completed, question, supplementary=idx in insufficient)
                if request is None:
                    inputs = item["inputs"]
                    reason = inputs[0]["error"] if inputs else None
                    completed[idx] = document_result(job, rule, item, {"error": reason or "DEPENDENCY_UNVERIFIED"})
                    pending.pop(idx, None)
                    insufficient.pop(idx, None)
                elif len(requested) < MAX_REQUIREMENTS and request["query"]:
                    requested.append(request | {"sourceGrants": grants} if grants else request)
                    selected[idx] = item
        if not requested:
            for idx, item in document_items.items():
                if idx in optional:
                    completed[idx]["supplement"] = supplemental_result({"error": "RAG_INSUFFICIENT"})
                    del optional[idx]
                elif idx not in completed or idx in insufficient:
                    completed[idx] = document_result(job, registration.intents[item["intent"]], item,
                                                     {"error": "RAG_INSUFFICIENT"})
                pending.pop(idx, None)
                insufficient.pop(idx, None)
            continue
        number += 1

        async def run():
            state = await advance_round(store, job, number, requested)
            if state is None and drive is not None:
                await drive(bool(ordinary))
                state = await advance_round(store, job, number, requested)
            return state

        async with asyncio.TaskGroup() as group:
            rag = group.create_task(run())
            work = {idx: group.create_task(_execute_need(store, job, registration, item, completed, question))
                    for idx, item in ordinary.items()}
        for idx, task in work.items():
            complete_ordinary(idx, ordinary[idx], task.result())
        state = rag.result()
        if state is None and ordinary and drive is not None:
            await drive()
            state = await advance_round(store, job, number, requested)
        if state is None:
            return None
        if state.get("stop"):
            return {"error": "DEPENDENCY_UNVERIFIED", "requirements": [], "hasFacts": False}
        for idx, item in selected.items():
            result = state["needs"][item["id"]]
            rule = registration.intents[item["intent"]]
            if idx in optional:
                completed[idx]["supplement"] = supplemental_result(result, optional[idx][1]["scopes"])
                attempted_optional.add(idx)
                if result["error"] != "RAG_INSUFFICIENT" or number >= min(2, planned["searchRounds"]):
                    del optional[idx]
                continue
            completed[idx] = document_result(job, rule, item, result) | {"sources": registered_sources(store, job, rule)}
            pending.pop(idx, None)
            insufficient.pop(idx, None)
            if result["error"] == "RAG_INSUFFICIENT" and number < min(2, planned["searchRounds"]):
                insufficient[idx] = item
    needs = [completed[index] for index in sorted(completed)]
    return {"error": None, "requirements": needs, "hasFacts": any(need["facts"] for need in needs)}
