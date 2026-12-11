import hmac
from datetime import datetime
from uuid import UUID, uuid4
import re

from psycopg.types.json import Jsonb

from .authorization import ExecutionIdentity, Purpose, Scope, decide_groups, source_permissions_allowed
from .jobs import timestamp
from .json_codec import canonical_json, decode_base64url, encode_base64url, read_json
from .knowledge.index import _input, input_hash, references_current
from .knowledge.source import find_source
from .runtime import lock_gate, one
from .wire import ApiProblem, mask_text

STATES = {"OPEN", "RESOLVED", "REJECTED"}
CAUSES = {"DOCUMENT", "RETRIEVAL", "ANSWER", "REJECT"}
LOCATION_KEYS = {"bucket", "objectKey", "revision", "section", "lineFrom", "lineTo"}
MESSAGES = {
    "INVALID_INPUT": "요청 입력을 확인해 주세요.", "NOT_FOUND": "검토할 답변을 찾을 수 없습니다.",
    "REVIEW_FORBIDDEN": "검토 권한을 확인해 주세요.", "REVIEW_CONFLICT": "다른 검토가 저장되었습니다. 새로고침해 주세요.",
    "ANSWER_NOT_READY": "의견을 남길 수 있는 답변이 아직 준비되지 않았습니다.",
    "REVIEW_UNAVAILABLE": "현재 근거 색인을 확인하는 중 문제가 발생했습니다.",
}


def problem(request_id, status=400, code="INVALID_INPUT"):
    return ApiProblem(status, {"code": code, "message": MESSAGES[code], "requestId": str(request_id)})


def _receipt(row):
    return {"feedbackId": str(row["id"]), "version": row["version"], "state": row["state"]}


def _feedback(row):
    return _receipt(row) | {"rating": row["rating"], "comment": row["comment"],
                            "createdAt": timestamp(row["created_at"]), "updatedAt": timestamp(row["updated_at"])}


def _text(value, minimum, maximum):
    if not isinstance(value, str) or not minimum <= len(value) <= maximum or "\0" in value or minimum and not value.strip():
        raise ValueError
    return mask_text(value)


def _action(body, factual):
    if not isinstance(body, dict) or body.keys() != {"version", "cause", "action"}:
        raise ValueError
    version, cause, action = body["version"], body["cause"], body["action"]
    if type(version) is not int or not 1 <= version < 2**31 or cause not in CAUSES or not isinstance(action, dict):
        raise ValueError
    if not factual or cause == "REJECT":
        if action.keys() != {"note"} and (factual or action.keys() != {"note", "locations"} or action["locations"] != []):
            raise ValueError
        return version, cause, action | {"note": _text(action["note"], 1, 2000)}
    required = ({"note", "locations"} if cause == "DOCUMENT" else {"correctAnswer", "expectedFacts", "locations"})
    if cause == "RETRIEVAL":
        required.add("terms")
    if set(action) != required:
        raise ValueError
    locations = action["locations"]
    if not isinstance(locations, list) or not (0 if cause == "DOCUMENT" else 1) <= len(locations) <= 6:
        raise ValueError
    for location in locations:
        if (not isinstance(location, dict) or set(location) != LOCATION_KEYS
                or any(not isinstance(location[key], str) or not location[key] or len(location[key]) > 1024
                       for key in ("bucket", "objectKey", "revision", "section"))
                or type(location["lineFrom"]) is not int or type(location["lineTo"]) is not int
                or not 1 <= location["lineFrom"] <= location["lineTo"] < 2**31):
            raise ValueError
    if len({canonical_json(location) for location in locations}) != len(locations):
        raise ValueError
    if cause == "DOCUMENT":
        return version, cause, action | {"note": _text(action["note"], 1, 2000)}
    facts = action["expectedFacts"]
    if not isinstance(facts, list) or not 1 <= len(facts) <= 20:
        raise ValueError
    action = action | {"expectedFacts": [_text(fact, 1, 256) for fact in facts]}
    correct = action["correctAnswer"]
    if not isinstance(correct, dict) or correct.keys() != {"sentences"} or not isinstance(correct["sentences"], list) or not 1 <= len(correct["sentences"]) <= 20:
        raise ValueError
    cleaned = []
    for sentence in correct["sentences"]:
        if not isinstance(sentence, dict) or sentence.keys() != {"text", "citations"}:
            raise ValueError
        text, citations = _text(sentence["text"], 1, 1000), sentence["citations"]
        if ("\r" in text or "\n" in text or not isinstance(citations, list) or not 1 <= len(citations) <= 6
                or any(type(number) is not int or not 1 <= number <= len(locations) for number in citations)
                or len(set(citations)) != len(citations)):
            raise ValueError
        cleaned.append({"text": text, "citations": citations})
    action["correctAnswer"] = {"sentences": cleaned}
    if cause == "RETRIEVAL":
        terms = action["terms"]
        if not isinstance(terms, dict) or not 1 <= len(terms) <= 20:
            raise ValueError
        action["terms"] = {_text(key, 1, 64): _text(value, 1, 256) for key, value in terms.items()}
        if len(action["terms"]) != len(terms):
            raise ValueError
    return version, cause, action


async def submit_feedback(jobs, actor, job_id, body, request_id):
    try:
        if not isinstance(body, dict) or body.keys() != {"rating", "comment"} or body["rating"] not in ("UP", "DOWN"):
            raise ValueError
        comment = _text(body["comment"], 0, 2000)
    except (TypeError, ValueError):
        raise problem(request_id) from None
    try:
        row = await jobs.owned_result(actor, job_id)
    except ApiProblem:
        raise problem(request_id, 404, "NOT_FOUND") from None
    if not await jobs.result_allowed(actor, row, Purpose.REVIEW_READ):
        raise problem(request_id, 404, "NOT_FOUND")
    async with jobs.pool.connection() as db, db.transaction():
        await lock_gate(db)
        conversation = await one(db, "SELECT id FROM broker.conversation WHERE id = %s FOR UPDATE", (row["conversation_id"],))
        active = await one(db, "SELECT result_dependencies FROM broker.job WHERE id = %s FOR UPDATE", (job_id,))
        if conversation is None or active is None or active["result_dependencies"] != row["result_dependencies"] or not await references_current(
                db, actor.system_id, row["result_dependencies"].get("documents", []), actor.permissions):
            raise problem(request_id, 404, "NOT_FOUND")
        snapshot = await one(db, "SELECT 1 FROM broker.answer_snapshot WHERE job_id = %s", (job_id,))
        if snapshot is None:
            raise problem(request_id, 409, "ANSWER_NOT_READY")
        feedback = await one(db, "SELECT * FROM broker.answer_feedback WHERE job_id = %s FOR UPDATE", (job_id,))
        rating = body["rating"]
        if feedback is None:
            feedback = await one(db, """INSERT INTO broker.answer_feedback (id, job_id, rating, comment, state, version)
                VALUES (%s, %s, %s, %s, %s, 1) RETURNING *""",
                (uuid4(), job_id, rating, comment, "RESOLVED" if rating == "UP" and not comment.strip() else "OPEN"))
        elif (rating, comment) != (feedback["rating"], feedback["comment"]):
            feedback = await one(db, """UPDATE broker.answer_feedback SET rating = %s, comment = %s, state = 'OPEN',
                updated_at = clock_timestamp(), version = version + 1 WHERE id = %s RETURNING *""",
                (rating, comment, feedback["id"]))
            await db.execute("UPDATE broker.answer_review_artifact SET active = false WHERE feedback_id = %s AND active",
                             (feedback["id"],))
    return _receipt(feedback)


def _authorize(jobs, actor, request_id):
    permission = jobs.access.review_permission(actor.system_id)
    if permission is None:
        raise problem(request_id, 503, "REVIEW_UNAVAILABLE")
    if permission not in actor.permissions:
        raise problem(request_id, 403, "REVIEW_FORBIDDEN")


async def _review_row(db, system, feedback_id):
    return await one(db, """SELECT f.*, s.registration_revision, s.attempt, s.body
        FROM broker.answer_feedback f JOIN broker.answer_snapshot s USING (job_id)
        WHERE f.id = %s AND s.owner_system = %s""", (feedback_id, system))


async def _allowed(jobs, actor, row):
    if row is None or not source_permissions_allowed(row["body"]["dependencies"], actor.permissions, require_all=True):
        return False
    return await jobs.result_allowed(actor, {"id": row["job_id"], "revision": row["registration_revision"],
        "attempt": row["attempt"], "owner_system": actor.system_id, "owner_subject": actor.subject,
        "result_dependencies": row["body"]["dependencies"]}, Purpose.REVIEW_READ, require_all_sources=True)


def _signature(key, actor, state, payload):
    return hmac.digest(key, f"review\n{actor.system_id}\n{state}\n".encode() + payload, "sha256")


async def list_reviews(jobs, actor, state, after, limit, key, request_id):
    _authorize(jobs, actor, request_id)
    try:
        if state not in STATES or not 1 <= limit <= 100:
            raise ValueError
        position, feedback_id = None, None
        if after:
            cursor, signature = map(decode_base64url, after.split("."))
            if not hmac.compare_digest(signature, _signature(key, actor, state, cursor)):
                raise ValueError
            instant, identifier = read_json(cursor)
            position, feedback_id = datetime.fromisoformat(instant), UUID(identifier)
    except (ValueError, TypeError):
        raise problem(request_id) from None
    items = []
    while True:
        async with jobs.pool.connection() as db:
            rows = await (await db.execute("""SELECT f.*, s.registration_revision, s.attempt, s.body
                FROM broker.answer_feedback f JOIN broker.answer_snapshot s USING (job_id)
                WHERE s.owner_system = %s AND f.state = %s
                  AND (%s::timestamptz IS NULL OR (f.created_at, f.id) > (%s, %s))
                ORDER BY f.created_at, f.id LIMIT 100""",
                (actor.system_id, state, position, position, feedback_id))).fetchall()
        for row in rows:
            if await _allowed(jobs, actor, row):
                items.append(_feedback(row))
                if len(items) > limit:
                    last = items[limit - 1]
                    token = canonical_json([last["createdAt"], last["feedbackId"]])
                    return {"items": items[:limit], "nextAfter": f"{encode_base64url(token)}.{encode_base64url(_signature(key, actor, state, token))}"}
        if len(rows) < 100:
            return {"items": items, "nextAfter": None}
        position, feedback_id = rows[-1]["created_at"], rows[-1]["id"]


async def review_detail(jobs, actor, feedback_id, request_id):
    _authorize(jobs, actor, request_id)
    async with jobs.pool.connection() as db:
        row = await _review_row(db, actor.system_id, feedback_id)
    if not await _allowed(jobs, actor, row):
        raise problem(request_id, 404, "NOT_FOUND")
    async with jobs.pool.connection() as db, db.transaction():
        await lock_gate(db)
        if not await references_current(db, actor.system_id, row["body"]["dependencies"].get("documents", []), actor.permissions):
            raise problem(request_id, 404, "NOT_FOUND")
        reviews = await (await db.execute("""SELECT r.version, r.reviewer, r.cause, r.action, r.created_at,
                a.question_case, a.documents, a.host_scopes, a.active
            FROM broker.answer_review r LEFT JOIN broker.answer_review_artifact a USING (feedback_id, version)
            WHERE r.feedback_id = %s ORDER BY r.version""", (feedback_id,))).fetchall()
    question_case = None
    for review in reviews:
        if review["documents"] is not None:
            dependencies = _extend_dependencies(row["body"]["dependencies"], review["documents"], review["host_scopes"])
            if not await _allowed(jobs, actor, row | {"body": row["body"] | {"dependencies": dependencies}}):
                review["action"] = {}
            elif review["active"]:
                question_case = review["question_case"]
    return {"feedback": _feedback(row), "answerId": str(row["job_id"]), "question": row["body"]["question"],
            "answer": row["body"]["answer"], "evidence": row["body"]["evidence"], "questionCase": question_case,
            "reviews": [{"version": item["version"], "reviewerRef": item["reviewer"], "cause": item["cause"],
                         "action": item["action"], "createdAt": timestamp(item["created_at"])} for item in reviews]}


async def _locations(jobs, actor, row, locations, cause, request_id):
    async with jobs.pool.connection() as db, db.transaction():
        await lock_gate(db)
        system = await one(db, "SELECT policy, active_index FROM broker.rag_state WHERE system_id = %s", (actor.system_id,))
        selected = []
        if system is None or system["active_index"] is None:
            raise problem(request_id)
        for position, location in enumerate(locations, 1):
            doc = await one(db, """SELECT o.acl_revision, d.title, d.parents FROM broker.rag_object o
                JOIN broker.rag_document d ON (d.system_id,d.bucket,d.object_key,d.revision,d.source_version) =
                    (o.system_id,o.bucket,o.object_key,o.official_revision,o.official_source_version)
                WHERE (o.system_id,o.bucket,o.object_key,o.official_revision) = (%s,%s,%s,%s)""",
                (actor.system_id, location["bucket"], location["objectKey"], location["revision"]))
            if doc is None:
                raise problem(request_id)
            source = find_source(system["policy"], location["bucket"], location["objectKey"])
            host = jobs.access.host(actor.system_id)
            if not source or host is None or source["tool"] not in host.tools:
                raise problem(request_id)
            scopes = Scope.for_resource(source["tool"], source["resource"], host.tools[source["tool"]]).stored()
            refs = {key: location[key] for key in ("bucket", "objectKey", "revision")} | {"aclRevision": doc["acl_revision"]}
            if not await references_current(db, actor.system_id, [refs], actor.permissions):
                raise problem(request_id)
            for parent in doc["parents"]:
                if parent["section"] == location["section"]:
                    candidates = parent["children"] + ([parent] if cause == "DOCUMENT" else [])
                    matching = next((child for child in candidates if (child["line_from"], child["line_to"])
                                     == (location["lineFrom"], location["lineTo"])), None)
                    if matching:
                        if cause != "DOCUMENT":
                            digest = input_hash(_input(doc["title"], parent["section"], matching["body"]))
                            indexed = await one(db, """SELECT 1 FROM broker.rag_index i JOIN broker.rag_vector v
                                ON v.system_id = i.system_id AND v.space = i.space
                                WHERE i.id = %s AND v.input_hash = %s""", (system["active_index"], digest))
                            if indexed is None:
                                raise problem(request_id, 503, "REVIEW_UNAVAILABLE")
                        selected.append((refs, scopes, matching["body"], source["permissions"]))
            if len(selected) != position:
                raise problem(request_id)
    extra = _extend_dependencies(row["body"]["dependencies"], [item[0] for item in selected], [item[1] for item in selected])
    if not await _allowed(jobs, actor, row | {"body": row["body"] | {"dependencies": extra}}):
        raise problem(request_id, 404, "NOT_FOUND")
    return selected


def _extend_dependencies(dependencies, documents, scopes):
    return dependencies | {"hostScopes": list({Scope.load(scope): scope for scope in
        dependencies.get("hostScopes", []) + scopes}.values()), "documents": dependencies.get("documents", []) + documents}


def _verify_correction(action, selected):
    originals = []
    for item in selected:
        body = " ".join(item[2].split())
        units = {body, *item[2].splitlines()}
        originals.append(units)
    for sentence in action["correctAnswer"]["sentences"]:
        if len(sentence["citations"]) != 1 or sentence["text"] not in originals[sentence["citations"][0] - 1]:
            return False
    expected = set.union(*originals)
    if not set(action["expectedFacts"]) <= expected:
        return False
    return all(any(line == f"{key}={value}" for line in expected) for key, value in action.get("terms", {}).items())


async def search_hints(store, job, query, tools):
    from .knowledge.search import normalize

    identity = ExecutionIdentity.from_job(job)
    async with store.pool.connection() as db:
        entries = await (await db.execute("""SELECT a.documents, a.host_scopes, a.question_case, a.terms, a.verified_answer
            FROM broker.answer_review_artifact a JOIN broker.answer_feedback f ON a.feedback_id = f.id
            JOIN broker.answer_snapshot s USING (job_id)
            WHERE a.active AND s.owner_system = %s AND (a.terms IS NOT NULL OR a.verified_answer IS NOT NULL)
            ORDER BY f.updated_at DESC, f.id LIMIT 50""", (identity.system_id,))).fetchall()
    candidates = []
    for entry in entries:
        dependencies = _extend_dependencies({}, entry["documents"], entry["host_scopes"])
        local = [Scope.load(scope) for scope in dependencies["hostScopes"]]
        if not local or any(scope.tool_id not in tools for scope in local):
            continue
        case = entry["question_case"]
        exact = entry["verified_answer"] and normalize(case["question"]) == normalize(query)
        matched = {key: value for key, value in (entry["terms"] or {}).items()
                   if re.search(rf"(?<!\w){re.escape(normalize(key))}(?!\w)", normalize(query))}
        if not exact and not matched:
            continue
        async with store.pool.connection() as db:
            if not await references_current(db, identity.system_id, entry["documents"], identity.permissions):
                continue
        candidates.append((entry, local, case, exact, matched))
    verdicts = await decide_groups(store.access, identity=identity, purpose=Purpose.QUERY_RESULT,
                                  groups=[candidate[1] for candidate in candidates], expires=identity.deadline)
    words, locations, refs, scopes = {}, [], [], []
    for (entry, _, case, exact, matched), verdict in zip(candidates, verdicts, strict=True):
        if verdict != "ALLOW":
            continue
        if exact:
            locations.extend(case["evidenceLocations"])
        for name, value in matched.items():
            words.setdefault(name, value)
        refs.extend(entry["documents"])
        scopes.extend(entry["host_scopes"])
        if len(words) + len(locations) >= 6:
            break
    return {"words": list(words.values())[:6], "locations": locations[:6], "documents": refs, "scopes": scopes}


async def resolve_review(jobs, actor, feedback_id, body, request_id):
    _authorize(jobs, actor, request_id)
    async with jobs.pool.connection() as db:
        row = await _review_row(db, actor.system_id, feedback_id)
    if not await _allowed(jobs, actor, row):
        raise problem(request_id, 404, "NOT_FOUND")
    factual = any(item["sourceType"] == "DOCUMENT" for item in row["body"]["evidence"])
    try:
        version, cause, action = _action(body, factual)
    except (TypeError, ValueError):
        raise problem(request_id) from None
    if row["state"] != "OPEN" or version != row["version"]:
        raise problem(request_id, 409, "REVIEW_CONFLICT")
    locations = action.get("locations", [])
    selected = await _locations(jobs, actor, row, locations, cause, request_id) if locations else []
    if selected and (len(row["body"]["question"]) > 2000 or cause != "DOCUMENT" and not _verify_correction(action, selected)):
        raise problem(request_id)
    refs = [item[0] for item in selected]
    async with jobs.pool.connection() as db, db.transaction():
        await lock_gate(db)
        locked = await one(db, "SELECT version, state FROM broker.answer_feedback WHERE id = %s FOR UPDATE", (feedback_id,))
        if locked != {"version": version, "state": "OPEN"}:
            raise problem(request_id, 409, "REVIEW_CONFLICT")
        if not await references_current(db, actor.system_id, row["body"]["dependencies"].get("documents", []) + refs, actor.permissions):
            raise problem(request_id, 404, "NOT_FOUND")
        await db.execute("INSERT INTO broker.answer_review (feedback_id, version, reviewer, cause, action) VALUES (%s,%s,%s,%s,%s)",
                         (feedback_id, version, actor.subject, cause, Jsonb(action)))
        if selected:
            question_case = {"id": str(uuid4()), "systemId": actor.system_id, "question": row["body"]["question"],
                "answerable": cause != "DOCUMENT", "expectedFacts": action.get("expectedFacts", []),
                "evidenceLocations": locations if cause != "DOCUMENT" else [], "context": row["body"].get("context", {}),
                "permissions": sorted({code for item in selected for code in item[3]}), "origin": "FEEDBACK",
                "feedbackId": str(feedback_id), "reviewVersion": version,
                "documentTargets": locations if cause == "DOCUMENT" else [], "predecessorId": None}
            await db.execute("""INSERT INTO broker.answer_review_artifact VALUES (%s, %s, true, %s, %s, %s, %s, %s)""",
                (feedback_id, version, Jsonb(refs), Jsonb([item[1] for item in selected]), Jsonb(question_case), Jsonb(action.get("correctAnswer")),
                 Jsonb(action.get("terms"))))
        saved = await one(db, """UPDATE broker.answer_feedback SET state = %s, version = version + 1,
            updated_at = clock_timestamp() WHERE id = %s RETURNING *""",
            ("REJECTED" if cause == "REJECT" else "RESOLVED", feedback_id))
        await db.execute("""INSERT INTO broker.audit_event (event_type, request_id, owner_system, owner_subject, job_id)
            VALUES ('REVIEW_RESOLVED', %s, %s, %s, %s)""", (request_id, actor.system_id, actor.subject, row["job_id"]))
    return _receipt(saved)
