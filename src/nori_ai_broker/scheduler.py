from collections import Counter
from datetime import timedelta
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from .model_contract import ROLES
from .model_gateway import enqueue_call, mark_turn, requeue_call, reserve_call, retire_call
from .runtime import effective_runtime, lock_gate, one, runtime
from .wire import ApiProblem

LEASE = timedelta(seconds=12)
# 문서 답 쓰기를 보내는 데 필요한 남은 시간이며, 모자라면 차례를 더 기다리지도 보내지도 않고 서버 답으로 끝냅니다. 답을 확정하는 데 남겨 두는
# 8초(answers.FINISH_SECONDS)에 58초를 더했습니다. 한 건씩 보낸 작성 12건(2026-12-25, 27B, 중앙 57.0초, 최대 60.5초) 가운데 8건이 58초 안에
# 끝났고 50초 안에 끝난 것은 3건입니다. 두세 건을 함께 보낸 302건(중앙 97.2초)에서는 35건만 58초 안에 끝났습니다.
WRITING_WAIT_SECONDS = 66
# 버린 문장을 다시 확인하기 시작하는 데 필요한 남은 시간입니다. 답을 확정하는 데 남겨 두는 8초에 22초를 더했습니다. 답의 모든 문장이 가리킨
# 조각을 함께 보낸 확인 99건(2026-12-25, 중앙 11.2초, 최대 36.0초) 가운데 93건이 22초 안에 끝났고, 늦으면 확인 없이 답합니다.
CHECK_WAIT_SECONDS = 30
CHECK_STAGE = "answer.check"
# 모델 변경 요청을 읽기 시작하는 데 필요한 남은 시간입니다. 답을 확정하는 8초와 변경안을 만드는 도구의 제한 10초에, 모델이 읽고 쓰는 32초를
# 더했습니다. 연습 요청으로 받은 답 143건(2026-12-25, 27B, 출력 중앙 55토큰, 다른 작업과 겹쳐 잰 중앙 32.3초) 가운데 71건이 32초 안에 끝났습니다.
CHANGE_WAIT_SECONDS = 50
CHANGE_CALL_SECONDS = 10
CHANGE_STAGE = "model-change.write"
NEW_MODEL_STAGE = "model-change.new"  # 새 모델의 이름과 본뜰 모델만 읽는 짧은 단계입니다. 이어서 변경까지 읽을 수 있습니다
KIND_STAGE = "model-change.kind"  # 부탁한 일이 모델을 바꾸는 것인지만 고르는 짧은 단계입니다. 답을 받지 못하면 낱말만으로 정합니다
# 고른 뒤에 남겨 두는 시간은 뒤의 단계 가운데 가장 긴 문서 답 쓰기의 것이고, 고르는 데는 10초를 줍니다. 290건을 잰 답 하나가 약 4초입니다(2026-12-26, 27B).
KIND_WAIT_SECONDS = WRITING_WAIT_SECONDS + 10
REVIEW_KIND_STAGE = "code-review.kind"  # 코드 검토를 부탁한 것인지만 고르는 짧은 단계입니다. 답을 받지 못하면 검토로 보지 않습니다
REVIEW_VIEW_STAGES = tuple(f"code-review.{view}" for view in ("fail", "order", "value", "race", "limit", "missing"))
REVIEW_CHECK_STAGES = tuple(f"code-review.check/{number}" for number in range(1, 9))
REVIEW_STAGES = frozenset({*REVIEW_VIEW_STAGES, *REVIEW_CHECK_STAGES})
# 관점 하나와 확인 하나를 보내는 데 필요한 시간입니다. 46문제로 잰 관점 278건과 확인 151건(2026-12, 27B, 다른 요청과 겹쳐 잰 것)의 90%가 이 안에 끝났습니다.
# 뒤에는 함께 물은 문서 답을 쓸 시간을 남깁니다.
REVIEW_VIEW_SECONDS = 76
REVIEW_CHECK_SECONDS = 36
# 답을 쓰는 모델 단계와, 차례를 기다리다 포기하는 남은 시간입니다. 이 단계가 실패해도 서버 답으로 작업을 끝냅니다.
ANSWER_WAITS = {"answer.write": WRITING_WAIT_SECONDS, CHECK_STAGE: CHECK_WAIT_SECONDS, CHANGE_STAGE: CHANGE_WAIT_SECONDS, NEW_MODEL_STAGE: CHANGE_WAIT_SECONDS,
                KIND_STAGE: KIND_WAIT_SECONDS, REVIEW_KIND_STAGE: KIND_WAIT_SECONDS,
                **dict.fromkeys(REVIEW_VIEW_STAGES, WRITING_WAIT_SECONDS + REVIEW_VIEW_SECONDS),
                **dict.fromkeys(REVIEW_CHECK_STAGES, WRITING_WAIT_SECONDS + REVIEW_CHECK_SECONDS)}
PRECEDENT_QUERY_STAGE = "classification.precedent-query"
PRECEDENT_SELECTION_STAGE = "workflow.precedent-selection"


def optional_query_stage(stage: str) -> bool:
    return stage == PRECEDENT_QUERY_STAGE or stage.startswith("rag.query/")


def optional_stage(stage: str) -> bool:
    """보낸 호출의 결과를 받지 못해도 작업을 이어 갈 수 있는 단계인지입니다."""
    return stage in ANSWER_WAITS or optional_query_stage(stage)


FAIR_JOBS = """
    SELECT j.*
    FROM broker.job j
    JOIN broker.reservation r ON j.id = r.job_id
    LEFT JOIN broker.scheduler_turn s ON s.scope = 'jobs' AND s.actor = j.owner_system
    LEFT JOIN broker.scheduler_turn u ON u.scope = 'jobs/' || j.owner_system AND u.actor = j.owner_subject
    WHERE r.released_at IS NULL AND r.slot = 'WAITING' AND j.runtime_revision IS NOT NULL
      AND j.status IN ('QUEUED','RUNNING') AND j.expires_at > %s
      AND (j.started_at IS NOT NULL OR j.starts_by > %s)
      AND NOT EXISTS (
        SELECT 1 FROM broker.job earlier
        WHERE earlier.conversation_id = j.conversation_id AND earlier.status IN ('QUEUED','RUNNING')
          AND earlier.admission_order < j.admission_order
      )
    ORDER BY coalesce(s.last_turn, 0), coalesce(u.last_turn, 0), j.admission_order
"""


async def current_time(db):
    return (await one(db, "SELECT clock_timestamp() AS now"))["now"]


async def job_counts(db, exclude: UUID | None = None):
    rows = await (await db.execute(
        """SELECT slot, owner_system, count(*) AS held FROM broker.reservation
           WHERE released_at IS NULL AND job_id IS DISTINCT FROM %s GROUP BY slot, owner_system""", (exclude,),
    )).fetchall()
    counts = {"RUNNING": Counter(), "WAITING": Counter()}
    for row in rows:
        counts[row["slot"]][row["owner_system"]] = row["held"]
    return counts


def has_slot(counts, config, system, slot) -> bool:
    limits = config.systems.get(system)
    if limits is None:
        return False
    limit_field = "waiting" if slot == "WAITING" else "running"
    reserved_field = f"reserved_{limit_field}"
    used = counts[slot]
    free = getattr(config, limit_field) - sum(used.values())
    if free <= 0 or used[system] >= getattr(limits, limit_field):
        return False
    if used[system] < getattr(limits, reserved_field):
        return True
    kept = sum(
        max(0, getattr(other_limits, reserved_field) - used[other])
        for other, other_limits in config.systems.items() if other != system
    )
    return free > kept


async def conversation_head(db, job) -> bool:
    earlier = await one(db, """
        SELECT 1 FROM broker.job WHERE conversation_id = %s AND status IN ('QUEUED','RUNNING')
          AND admission_order < %s LIMIT 1
        """, (job["conversation_id"], job["admission_order"]),
    )
    return earlier is None


async def reserve_job_slots(db, job, question, config, now, workflow=False) -> int:
    system = job["owner_system"]
    routes = config.systems[system].routes.get("classification", [])
    if not any(config.profiles[name].endpoint in config.endpoints for name in routes):
        raise ApiProblem(503, {"error": "INFERENCE_UNAVAILABLE"}, 60)
    if workflow:
        await _add_stage(db, job, "workflow.prepare", "local", {})
    else:
        stage = "classification"
        await _add_stage(db, job, stage, stage, {"text": question})
    counts = await job_counts(db)
    slot = "WAITING"
    if has_slot(counts, config, system, "RUNNING") and await conversation_head(db, job):
        ready, _ = await reserve_stages(db, job, config, now)
        if ready:
            slot = "RUNNING"
            await mark_job_turn(db, job)
    if slot == "WAITING" and not has_slot(counts, config, system, slot):
        raise ApiProblem(503, {"error": "QUEUE_FULL"}, 60)
    await db.execute(
        "INSERT INTO broker.reservation (job_id, owner_system, reserved_at, slot) VALUES (%s, %s, %s, %s)",
        (job["id"], system, now, slot),
    )
    return sum(counts["WAITING"].values()) + 1 if slot == "WAITING" else 1


async def _add_stage(db, job, stage, role, data):
    await db.execute(
        "INSERT INTO broker.job_stage (job_id, stage, role, input) VALUES (%s, %s, %s, %s)",
        (job["id"], stage, role, Jsonb(data)),
    )
    if role != "local":
        await db.execute("UPDATE broker.job SET calls_used = calls_used + 1 WHERE id = %s", (job["id"],))
        await enqueue_call(
            db, call_id=uuid4(), job_id=job["id"], stage=stage, system=job["owner_system"],
            subject=job["owner_subject"], revision=job["runtime_revision"], role=role,
            data=data, deadline=job["expires_at"],
        )


async def mark_job_turn(db, job):
    await mark_turn(db, "jobs", job["owner_system"])
    await mark_turn(db, f"jobs/{job['owner_system']}", job["owner_subject"])


async def latest_calls(db, job_id):
    return await (await db.execute(
        """SELECT DISTINCT ON (stage) * FROM broker.model_call WHERE job_id = %s
           ORDER BY stage, attempt DESC""", (job_id,),
    )).fetchall()


async def reserve_stages(db, job, config, now):
    local = await one(db, """SELECT 1 FROM broker.job_stage local_stage WHERE job_id = %s AND role = 'local'
                              AND NOT starts_with(stage, 'rag.round/') AND state IN ('PENDING','RUNNING')
                              AND (stage <> %s OR EXISTS (SELECT 1 FROM broker.job_stage query_stage
                                  WHERE query_stage.job_id = local_stage.job_id AND query_stage.stage = %s
                                    AND query_stage.state IN ('CONFIRMED','FAILED'))) LIMIT 1""",
                      (job["id"], PRECEDENT_SELECTION_STAGE, PRECEDENT_QUERY_STAGE))
    ready = local is not None
    problem = None
    for call in await latest_calls(db, job["id"]):
        stage = await one(db, "SELECT state FROM broker.job_stage WHERE job_id = %s AND stage = %s",
                          (job["id"], call["stage"]))
        if stage["state"] in {"CONFIRMED", "FAILED"}:
            continue
        state = call["state"]
        if state == "RESERVED" and call["endpoint"] not in config.endpoints:
            call = await requeue_call(db, call, now)
            state = call["state"]
        if state == "PENDING":
            state = await reserve_call(db, call, config, now)
        if (state == "WAITING" and call["stage"] in ANSWER_WAITS
                and (job["expires_at"] - now).total_seconds() <= ANSWER_WAITS[call["stage"]]):
            state = "EXPIRING"
        if state in {"RESERVED", "CONSUMED", "COMPLETED", "UNCERTAIN", "NOT_SENT"}:
            ready = True
        elif state != "WAITING":
            if call["stage"] in ANSWER_WAITS:
                await retire_call(db, call, now)
                await db.execute("""
                    UPDATE broker.job_stage SET state = 'FAILED', result = %s WHERE job_id = %s AND stage = %s
                    """, (Jsonb({"error": "LLM_UNAVAILABLE"}), job["id"], call["stage"]))
                ready = True
                continue
            if optional_query_stage(call["stage"]):
                await retire_call(db, call, now)
                await db.execute("""
                    UPDATE broker.job_stage SET state = 'FAILED', result = %s WHERE job_id = %s AND stage = %s
                    """, (Jsonb({"error": "LLM_UNAVAILABLE" if call["stage"] == PRECEDENT_QUERY_STAGE else "RAG_UNAVAILABLE"}), job["id"], call["stage"]))
                ready = True
            else:
                problem = state
        else:
            continue
    return ready, problem


async def promote_job(db, job, config, now, counts=None) -> tuple[bool, str | None]:
    counts = await job_counts(db) if counts is None else counts
    if not has_slot(counts, config, job["owner_system"], "RUNNING"):
        return False, None
    ready, error = await reserve_stages(db, job, config, now)
    if not ready:
        return False, error
    await db.execute("UPDATE broker.reservation SET slot = 'RUNNING' WHERE job_id = %s", (job["id"],))
    await mark_job_turn(db, job)
    return True, None


async def promote_waiting(db, store, config, now) -> None:
    from .jobs import Outcome

    while True:
        jobs = await (await db.execute(FAIR_JOBS, (now, now))).fetchall()
        progress = False
        for job in jobs:
            if await store._finish_cutover_job(db, job, now):
                progress = True
                continue
            if store._contract_pending(job):
                continue
            if config is None or job["owner_system"] not in config.systems:
                await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
                progress = True
                continue
            promoted, error = await promote_job(db, job, config, now)
            if promoted:
                progress = True
                # 승격할 때마다 시스템과 사용자 차례를 다시 집계합니다.
                break
            if error:
                await store._finish(db, job, now, Outcome("FAILED", "FAILED", error))
                progress = True
        if not progress:
            return


async def yield_job(db, store, job, config, now, *, finalize=True) -> bool:
    from .jobs import Outcome

    counts = await job_counts(db, exclude=job["id"])
    system = job["owner_system"]
    if config is None or system not in config.systems:
        if finalize:
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
        return False
    if not has_slot(counts, config, system, "WAITING"):
        exchanged = False
        for candidate in await (await db.execute(FAIR_JOBS, (now, now))).fetchall():
            candidate_system = candidate["owner_system"]
            if await store._finish_cutover_job(db, candidate, now):
                counts["WAITING"][candidate_system] -= 1
                if has_slot(counts, config, system, "WAITING"):
                    exchanged = True
                    break
                continue
            if store._contract_pending(candidate):
                continue
            counts["WAITING"][candidate_system] -= 1
            if has_slot(counts, config, system, "WAITING"):
                promoted, _ = await promote_job(db, candidate, config, now, counts)
                if promoted:
                    exchanged = True
                    break
            counts["WAITING"][candidate_system] += 1
        if not exchanged:
            if finalize:
                await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
            return False
    await db.execute("UPDATE broker.reservation SET slot = 'WAITING' WHERE job_id = %s", (job["id"],))
    await db.execute("UPDATE broker.job SET worker_id = NULL, lease_until = NULL WHERE id = %s", (job["id"],))
    return True


async def owned_job(db, job_id, worker, ownership, now):
    return await one(
        db, """
        SELECT * FROM broker.job WHERE id = %s AND worker_id = %s AND ownership = %s
          AND status = 'RUNNING' AND lease_until > %s AND expires_at > %s FOR UPDATE
        """, (job_id, worker, ownership, now, now),
    )


async def queue_stage(store, job_id, worker, ownership, stage, role, data) -> bool:
    if role != "local" and role not in ROLES:
        raise ValueError("등록된 실행 단계 역할이 필요합니다")
    async with store.pool.connection() as db, db.transaction():
        current = await effective_runtime(db, await lock_gate(db))
        now = await current_time(db)
        job = await owned_job(db, job_id, worker, ownership, now)
        if job is None or current is None or job["owner_system"] not in current.systems:
            return False
        prior = await one(db, "SELECT role, input FROM broker.job_stage WHERE job_id = %s AND stage = %s",
                          (job["id"], stage))
        if prior is not None:
            return prior == {"role": role, "input": data}
        if role != "local":
            pinned = await runtime(db, job["runtime_revision"])
            system = pinned.systems[job["owner_system"]]
            if job["calls_used"] >= system.call_budget or role not in system.routes:
                return False
        await _add_stage(db, job, stage, role, data)
        return True


async def record_local_stage(store, job_id, worker, ownership, stage, result) -> bool:
    async with store.pool.connection() as db, db.transaction():
        await lock_gate(db)
        now = await current_time(db)
        if await owned_job(db, job_id, worker, ownership, now) is None:
            return False
        saved = await db.execute("""
            UPDATE broker.job_stage SET state = 'CONFIRMED', result = %s
            WHERE job_id = %s AND stage = %s AND role = 'local' AND state IN ('PENDING','RUNNING')
            """, (Jsonb(result), job_id, stage),
        )
        return saved.rowcount == 1


async def release_job_calls(db, job_id, now):
    for row in await latest_calls(db, job_id):
        await retire_call(db, row, now)


async def enqueue_system_call(store, system, role, data, lifetime=180, *, db=None, revision=None):
    if role not in {"ingest_embedding", "preparation"} or not 0 < lifetime <= 180:
        raise ValueError("등록된 시스템 모델 역할과 기한이 필요합니다")
    if db is None:
        async with store.pool.connection() as connection, connection.transaction():
            await lock_gate(connection)
            return await enqueue_system_call(store, system, role, data, lifetime, db=connection, revision=revision)
    config = await effective_runtime(db, await lock_gate(db))
    if config is None or system not in config.systems:
        return None
    limits = config.systems[system]
    pinned = config if revision is None or config.revision == revision else await runtime(db, revision)
    if system not in pinned.systems or role not in pinned.systems[system].routes:
        return None
    now = await current_time(db)
    row = await one(db, """SELECT count(*) AS used FROM broker.model_call
                           WHERE owner_system = %s AND owner_subject IS NULL AND deadline > %s
                             AND state IN ('PENDING','RESERVED','CONSUMED')""", (system, now))
    if row["used"] >= limits.call_budget:
        return None
    call_id = uuid4()
    await enqueue_call(
        db, call_id=call_id, job_id=None, stage=role, system=system, subject=None,
        revision=pinned.revision, role=role, data=data, deadline=now + timedelta(seconds=lifetime),
    )
    return call_id
