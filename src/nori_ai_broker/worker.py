import argparse
import asyncio
import logging
import os
import signal
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

from .authorization import AccessDecisionClient
from .contracts import ContractRegistry, configure_contract_logging
from .db import DATABASE_ERRORS, database_ready, ensure_system_revisions, open_pool
from .jobs import JobStore, Outcome, append_event, unavailable_outcome
from .knowledge.index import ingest_batch
from .model_gateway import Approval, EgressClient, dispatch, http_client, requeue_call, reserve_call, retire_call
from .runtime import effective_runtime, lock_gate, one, runtime
from .registration import RegistrationRevision
from .scheduler import CHECK_STAGE, LEASE, current_time, latest_calls, optional_stage, owned_job, promote_waiting, reserve_stages, yield_job
from .worker_health import health_directory, probe_healthy
from langsmith import tracing_context

LOGGER = logging.getLogger(__name__)
POLL_SECONDS = 1
MAX_RUNNING = 8


async def claim_job(store: JobStore, worker_id: UUID) -> dict | None:
    async with store.pool.connection() as db, db.transaction():
        config = await effective_runtime(db, await lock_gate(db))
        now = await current_time(db)
        await promote_waiting(db, store, config, now)
        jobs = await (await db.execute("""
            SELECT j.* FROM broker.job j JOIN broker.reservation r ON j.id = r.job_id
            WHERE r.slot = 'RUNNING' AND r.released_at IS NULL AND j.runtime_revision IS NOT NULL
              AND j.status IN ('QUEUED','RUNNING') AND j.expires_at > %s
              AND (j.started_at IS NOT NULL OR j.starts_by > %s)
              AND (j.worker_id IS NULL OR j.lease_until <= %s)
            ORDER BY j.admission_order
            """, (now, now, now),
        )).fetchall()
        for job in jobs:
            if await store._finish_cutover_job(db, job, now) or store._contract_pending(job):
                continue
            if store.access is not None and not store.access.execution_allowed(job["owner_system"], job["revision"]):
                await store._finish(db, job, now, unavailable_outcome())
                continue
            if config is None or job["owner_system"] not in config.systems:
                await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
                continue
            calls = await latest_calls(db, job["id"])
            if any(call["state"] in {"CONSUMED", "UNCERTAIN"} and not optional_stage(call["stage"]) for call in calls):
                await store._finish(db, job, now, Outcome("FAILED", "FAILED", "WORKER_INTERRUPTED"))
                continue
            for call in calls:
                if optional_stage(call["stage"]) and call["state"] == "CONSUMED":
                    await retire_call(db, call, now)
                if call["state"] == "NOT_SENT" or (
                    call["state"] == "RESERVED" and call["ownership"] is not None
                ):
                    await requeue_call(db, call, now)
            ready, error = await reserve_stages(db, job, config, now)
            if not ready:
                # 확인 단계는 실행 자리를 지킨 채 기다리므로 여기서 자리를 내놓지 않습니다.
                pending = await one(db, """SELECT 1 FROM broker.job_stage WHERE job_id = %s
                                           AND NOT starts_with(stage, 'rag.round/') AND stage <> %s
                                             AND state IN ('PENDING','RUNNING') LIMIT 1""", (job["id"], CHECK_STAGE))
                if error:
                    await store._finish(db, job, now, Outcome("FAILED", "FAILED", error))
                    continue
                if pending:
                    await yield_job(db, store, job, config, now)
                    continue
            claimed = await one(db, """
                UPDATE broker.job SET status = 'RUNNING', worker_id = %s, attempt = attempt + 1,
                    ownership = ownership + 1, lease_until = %s, started_at = coalesce(started_at, %s)
                WHERE id = %s RETURNING *
                """, (worker_id, min(job["expires_at"], now + LEASE), now, job["id"]),
            )
            if job["started_at"] is None:
                await append_event(db, job["id"], "job.started", {"jobStatus": "RUNNING"})
            return claimed
        return None


async def _keep_lease(store, job):
    while True:
        await asyncio.sleep(LEASE.total_seconds() / 3)
        async with store.pool.connection() as db, db.transaction():
            current = await effective_runtime(db, await lock_gate(db))
            now = await current_time(db)
            row = await owned_job(db, job["id"], job["worker_id"], job["ownership"], now)
            if row is None:
                return
            if current is None or job["owner_system"] not in current.systems:
                await store._finish(db, row, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
                return
            await db.execute("UPDATE broker.job SET lease_until = %s WHERE id = %s",
                             (min(row["expires_at"], now + LEASE), row["id"]))


async def resume_job(store: JobStore, graph, job: dict) -> None:
    async with asyncio.TaskGroup() as tasks:
        heartbeat = tasks.create_task(_keep_lease(store, job))
        try:
            state = {"job_id": job["id"], "worker_id": job["worker_id"], "ownership": job["ownership"]}
            while True:
                with tracing_context(enabled=False):
                    completed = await graph.ainvoke({**state, "continue_execution": False}, config={
                        "configurable": {"thread_id": str(job["id"])},
                    })
                if not completed.get("continue_execution"):
                    break
        finally:
            heartbeat.cancel()
            async with store.pool.connection() as db, db.transaction():
                await lock_gate(db)
                now = await current_time(db)
                row = await owned_job(db, job["id"], job["worker_id"], job["ownership"], now)
                if row is not None:
                    await db.execute("UPDATE broker.job SET worker_id = NULL, lease_until = NULL WHERE id = %s",
                                     (job["id"],))


async def claim_system_call(store: JobStore) -> tuple[Approval, float] | None:
    async with store.pool.connection() as db, db.transaction():
        config = await effective_runtime(db, await lock_gate(db))
        now = await current_time(db)
        rows = await (await db.execute("""
            SELECT c.* FROM broker.model_call c
            LEFT JOIN broker.scheduler_turn t ON t.scope = 'system-model' AND t.actor = c.owner_system
            WHERE c.owner_subject IS NULL
              AND (c.state IN ('PENDING','RESERVED','CONSUMED') OR (c.state = 'NOT_SENT' AND c.error IS NULL AND NOT EXISTS (
                  SELECT 1 FROM broker.model_call newer WHERE newer.call_id = c.call_id AND newer.attempt > c.attempt
              )))
            ORDER BY (c.role = 'preparation'), coalesce(t.last_turn, 0), c.ordinal
            """,
        )).fetchall()
        for row in rows:
            stale = await one(db, """
                SELECT 1 FROM broker.rag_ingest b JOIN broker.rag_index i ON i.id = b.index_id
                JOIN broker.rag_state s USING (system_id) WHERE b.call_id = %s
                  AND (i.status <> 'PENDING' OR i.base_generation <> s.generation)
                """, (row["call_id"],)) if row["role"] == "ingest_embedding" else None
            if stale:
                await retire_call(db, row, now)
                if row["state"] in {"PENDING", "RESERVED", "NOT_SENT"}:
                    await db.execute("UPDATE broker.model_call SET error = %s WHERE call_id = %s AND attempt = %s",
                                     ("RAG_INGEST_REVOKED", row["call_id"], row["attempt"]))
                continue
            if row["deadline"] <= now:
                await retire_call(db, row, now)
                continue
            if row["state"] == "CONSUMED":
                if row["dispatch_until"] is None or row["dispatch_until"] <= now:
                    await retire_call(db, row, now)
                continue
            if config is None or row["owner_system"] not in config.systems:
                await retire_call(db, row, now)
                continue
            if row["state"] == "RESERVED" and row["dispatch_until"] and row["dispatch_until"] > now:
                continue
            if row["state"] == "NOT_SENT" or row["state"] == "RESERVED" and row["ownership"] is not None:
                row = await requeue_call(db, row, now)
            if row["state"] == "PENDING":
                result = await reserve_call(db, row, config, now)
                if result == "WAITING":
                    continue
                if result != "RESERVED":
                    await retire_call(db, row, now)
                    await db.execute("UPDATE broker.model_call SET error = %s WHERE call_id = %s AND attempt = %s",
                                     (result, row["call_id"], row["attempt"]))
                    continue
            held = await one(db, """SELECT * FROM broker.model_call WHERE call_id = %s AND attempt = %s""",
                             (row["call_id"], row["attempt"]))
            pinned = config if held["revision"] == config.revision else await runtime(db, held["revision"])
            profile = pinned.profiles[held["profile"]]
            timeout = min((held["deadline"] - now).total_seconds(), profile.timeout_seconds + 2)
            bound = await one(db, """
                UPDATE broker.model_call SET ownership = attempt, dispatch_until = %s
                WHERE call_id = %s AND attempt = %s AND state = 'RESERVED' RETURNING *
                """, (now + timedelta(seconds=timeout), held["call_id"], held["attempt"]),
            )
            await db.execute("""
                INSERT INTO broker.scheduler_turn (scope, actor, last_turn)
                VALUES ('system-model', %s, nextval('broker.scheduler_order'))
                ON CONFLICT (scope, actor) DO UPDATE SET last_turn = EXCLUDED.last_turn
                """, (held["owner_system"],),
            )
            return Approval.from_row(bound), timeout
        return None


async def _run_system_call(store, client, selected):
    approval, timeout = selected
    await dispatch(client, approval, timeout)
    async with store.pool.connection() as db, db.transaction():
        await lock_gate(db)
        row = await one(db, """SELECT * FROM broker.model_call WHERE call_id = %s AND attempt = %s""",
                        (approval.call_id, approval.attempt))
        await retire_call(db, row, await current_time(db))


def _egress_settings():
    endpoint, credential = os.getenv("NORI_BROKER_EGRESS_URL"), os.getenv("NORI_BROKER_EGRESS_TOKEN_FILE")
    if endpoint is None and credential is None:
        return None
    try:
        if not endpoint or not credential:
            raise ValueError
        token = Path(credential).read_text("utf-8").strip()
        if not token or any(char.isspace() for char in token):
            raise ValueError
        return endpoint, token
    except (OSError, ValueError):
        raise ValueError("워커의 전용 송신 서비스 설정을 확인해 주세요") from None


async def run(health: Path) -> None:
    health.mkdir(parents=True, exist_ok=True)
    (health / "ready").unlink(missing_ok=True)
    worker_id = uuid4()
    stop = asyncio.Event()
    if os.name != "nt":
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    settings = _egress_settings()
    registration_file = os.getenv("NORI_BROKER_REGISTRATION_FILE")
    registration = RegistrationRevision.from_file(Path(registration_file)) if registration_file else None
    async with open_pool() as pool, http_client() as remote, http_client() as hosts:
        jobs = JobStore(pool)
        client = EgressClient(*settings, remote) if settings else None
        if client:
            from .workflow import build_graph

            graph = build_graph(jobs, client)
        else:
            graph = None
        running = set()

        async def execute(coroutine):
            try:
                await coroutine
            except Exception:
                LOGGER.warning("워커 실행을 완료하지 못했습니다. 영속 Job 단계에서 상태를 다시 확인합니다")

        def start(coroutine):
            task = asyncio.create_task(execute(coroutine))
            running.add(task)
            task.add_done_callback(running.discard)

        registered = registration is None
        refresh_task = None
        try:
            while not stop.is_set():
                (health / "live").touch()
                try:
                    if await database_ready(pool):
                        if refresh_task is not None and refresh_task.done():
                            refresh_task.result()
                        if not registered:
                            trusted = registration.restricted(await ensure_system_revisions(pool, registration))
                            contracts = ContractRegistry(trusted)
                            jobs.attach_access(AccessDecisionClient(hosts, trusted, contracts, pool=pool))
                            refresh_task = asyncio.create_task(contracts.refresh_periodically(hosts))
                            registered = True
                        await jobs.expire_jobs()
                        if graph:
                            await ingest_batch(jobs)
                            # 두 종류 모두 임대를 가져오기 전에 같은 실행 상한을 확인합니다.
                            for _ in range(max(0, MAX_RUNNING - len(running))):
                                if len(running) >= MAX_RUNNING:
                                    break
                                selected = await claim_system_call(jobs)
                                if selected:
                                    start(_run_system_call(jobs, client, selected))
                                if len(running) >= MAX_RUNNING:
                                    break
                                job = await claim_job(jobs, worker_id)
                                if job:
                                    start(resume_job(jobs, graph, job))
                                if not selected and not job:
                                    break
                        (health / "ready").touch()
                    else:
                        (health / "ready").unlink(missing_ok=True)
                except DATABASE_ERRORS:
                    (health / "ready").unlink(missing_ok=True)
                    LOGGER.warning("워커의 Job 상태 확인에 실패했습니다")
                try:
                    await asyncio.wait_for(stop.wait(), POLL_SECONDS)
                except TimeoutError:
                    continue
        finally:
            if refresh_task is not None:
                refresh_task.cancel()
            for task in running:
                task.cancel()
            if running:
                await asyncio.gather(*tuple(running), return_exceptions=True)
            try:
                if refresh_task is not None:
                    with suppress(asyncio.CancelledError):
                        await refresh_task
            finally:
                (health / "ready").unlink(missing_ok=True)
                (health / "live").unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="브로커 Job 워커")
    parser.add_argument("--probe", choices=("live", "ready"), help="워커 상태 확인")
    args = parser.parse_args()
    health = health_directory()
    if args.probe:
        raise SystemExit(0 if probe_healthy(health, args.probe) else 1)
    configure_contract_logging()
    asyncio.run(run(health), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
