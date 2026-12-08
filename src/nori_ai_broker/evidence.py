from .authorization import Purpose
from .jobs import job_response, timestamp
from .knowledge.index import references_current
from .runtime import lock_gate, one
from .wire import ApiProblem


async def read_source(jobs, actor, job_id, evidence_id):
    row = await jobs.owned_result(actor, job_id)
    if not await jobs.result_allowed(actor, row, Purpose.EVIDENCE_READ):
        return job_response(row, job_id)
    async with jobs.pool.connection() as db, db.transaction():
        if not await _local_access(db, actor, row):
            return job_response(row, job_id)
        current = await one(db, """
            SELECT s.body FROM broker.answer_snapshot s JOIN broker.job j ON j.id = s.job_id
            WHERE j.id = %s AND j.owner_system = %s AND j.owner_subject = %s
            """, (job_id, actor.system_id, actor.subject))
    if current:
        matches = [entry for entry in current["body"]["evidence"] if entry["evidenceId"] == evidence_id]
        if len(matches) == 1:
            return {"maskedText": matches[0]["maskedText"]}
    else:
        legacy = ((row["result"] or {}).get("payload") or {}).get("evidence", [])
        matches = [entry for entry in legacy if entry.get("evidenceId") == evidence_id
                   and entry.get("sourceType") == "DOCUMENT" and isinstance(entry.get("text"), str)]
        if len(matches) == 1:
            entry = matches[0]
            location = entry.get("location", {})
            if any(all(location.get(key) == reference[key] for key in ("bucket", "objectKey", "revision"))
                   for reference in row["result_dependencies"].get("documents", [])):
                return {"maskedText": entry["text"]}
    raise ApiProblem(404)


async def export_evidence(jobs, actor, job_id, block_id):
    row = await jobs.owned_result(actor, job_id)
    if not await jobs.result_allowed(actor, row, Purpose.EXPORT_READ):
        return job_response(row, job_id)
    async with jobs.pool.connection() as db, db.transaction():
        if not await _local_access(db, actor, row):
            return job_response(row, job_id)
    matches = [block for block in ((row["result"] or {}).get("payload") or {}).get("blocks", [])
               if block.get("id") == block_id]
    if len(matches) != 1:
        raise ApiProblem(404)
    return matches[0]


async def read_audit(jobs, actor, job_id):
    row = await jobs.owned_result(actor, job_id)
    if not await jobs.result_allowed(actor, row, Purpose.AUDIT_READ):
        return job_response(row, job_id)
    async with jobs.pool.connection() as db, db.transaction():
        if not await _local_access(db, actor, row):
            return job_response(row, job_id)
        events = await (await db.execute("SELECT * FROM broker.read_job_audit(%s, %s, %s)",
                                        (job_id, actor.system_id, actor.subject))).fetchall()
    return [{"eventType": event["event_type"], "recordedAt": timestamp(event["created_at"]),
             "status": event["status"] if event["event_type"] == "JOB_TERMINAL" else "QUEUED",
             "errorCode": event["error"] if event["event_type"] == "JOB_TERMINAL" else None}
            for event in events]


async def _local_access(db, actor, row):
    await lock_gate(db)
    current = await one(db, """SELECT result_dependencies FROM broker.job
        WHERE id = %s AND owner_system = %s AND owner_subject = %s""", (row["id"], actor.system_id, actor.subject))
    if current is None:
        raise ApiProblem(404)
    return current["result_dependencies"] == row["result_dependencies"] and await references_current(
        db, actor.system_id, current["result_dependencies"].get("documents", []), actor.permissions,
    )
