from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from psycopg.types.json import Jsonb

from .jobs import JobStore, Outcome
from .model_gateway import Approval, EgressClient, dispatch, reconcile_call, requeue_call
from .runtime import call_allowed, effective_runtime, lock_gate, runtime
from .scheduler import current_time, latest_calls, owned_job, reserve_stages, yield_job


class Execution(TypedDict, total=False):
    job_id: UUID
    worker_id: UUID
    ownership: int
    approval: Approval | None
    timeout: float
    continue_execution: bool


async def next_step(store, state: Execution) -> dict:
    async with store.pool.connection() as db, db.transaction():
        config = await effective_runtime(db, await lock_gate(db))
        now = await current_time(db)
        job = await owned_job(db, state["job_id"], state["worker_id"], state["ownership"], now)
        if job is None:
            return {"approval": None}
        if config is None or job["owner_system"] not in config.systems:
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
            return {"approval": None}

        ready, error = await reserve_stages(db, job, config, now)
        incomplete = await (await db.execute("""
            SELECT stage, role FROM broker.job_stage WHERE job_id = %s
              AND state IN ('PENDING','RUNNING') ORDER BY stage
            """, (job["id"],),
        )).fetchall()
        if not incomplete:
            # 이후 단계가 연결되기 전에는 모델 결과를 공개 답변으로 확정할 수 없습니다.
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "PLAN_INVALID"))
            return {"approval": None}
        if not ready:
            if error:
                await store._finish(db, job, now, Outcome("FAILED", "FAILED", error))
            else:
                await yield_job(db, store, job, config, now)
            return {"approval": None}

        stages = {entry["stage"] for entry in incomplete}
        calls = [row for row in await latest_calls(db, job["id"]) if row["stage"] in stages]
        for call in calls:
            if call["state"] == "COMPLETED":
                confirmed = await _confirm_stage(db, store, job, call, now, config)
                return {"approval": None, "continue_execution": confirmed}
            if call["state"] == "NOT_SENT":
                await requeue_call(db, call, now)
                return {"approval": None, "continue_execution": True}
            if call["state"] == "UNCERTAIN":
                await store._finish(db, job, now, Outcome("FAILED", "FAILED", "WORKER_INTERRUPTED"))
                return {"approval": None}
            if call["state"] == "RESERVED":
                await db.execute("""
                    UPDATE broker.model_call SET ownership = %s
                    WHERE call_id = %s AND attempt = %s AND state = 'RESERVED'
                    """, (job["ownership"], call["call_id"], call["attempt"]),
                )
                await db.execute("""
                    UPDATE broker.job_stage SET state = 'RUNNING' WHERE job_id = %s AND stage = %s
                      AND state = 'PENDING'
                    """, (job["id"], call["stage"]),
                )
                pinned = await runtime(db, job["runtime_revision"])
                timeout = min(
                    (job["expires_at"] - now).total_seconds(),
                    pinned.profiles[call["profile"]].timeout_seconds + 2,
                )
                return {
                    "approval": Approval.from_row({**call, "ownership": job["ownership"]}),
                    "timeout": timeout,
                }
        return {"approval": None}


async def _confirm_stage(db, store, job, call, now, config) -> bool:
    if call["error"] is not None or call["response"] is None or not await call_allowed(db, config, call):
        await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
        return False
    saved = await db.execute("""
        UPDATE broker.job_stage SET state = 'CONFIRMED', result = %s
        WHERE job_id = %s AND stage = %s AND state IN ('PENDING','RUNNING')
        """, (Jsonb(call["response"]), job["id"], call["stage"]),
    )
    return saved.rowcount == 1


async def confirm_dispatch(store, state: Execution) -> bool:
    approval = state["approval"]
    async with store.pool.connection() as db, db.transaction():
        config = await effective_runtime(db, await lock_gate(db))
        now = await current_time(db)
        job = await owned_job(db, state["job_id"], state["worker_id"], state["ownership"], now)
        if job is None:
            return False
        if config is None or job["owner_system"] not in config.systems:
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
            return False
        row = await reconcile_call(db, approval.call_id, approval.attempt)
        if row is None or row["job_id"] != job["id"] or row["ownership"] != job["ownership"]:
            return False
        if row["state"] == "COMPLETED":
            return await _confirm_stage(db, store, job, row, now, config)
        if row["state"] in {"CONSUMED", "UNCERTAIN"}:
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "WORKER_INTERRUPTED"))
        elif row["state"] == "RESERVED":
            # 아직 소비되지 않은 승인만 트랜잭션에서 먼저 폐기할 수 있습니다.
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
        return False


def build_graph(store: JobStore, egress: EgressClient):
    graph = StateGraph(Execution)

    async def prepare(state):
        return await next_step(store, state)

    async def send(state):
        await dispatch(egress, state["approval"], state["timeout"])
        return {}

    async def persist(state):
        confirmed = await confirm_dispatch(store, state)
        return {"approval": None, "continue_execution": confirmed}

    graph.add_node("prepare", prepare)
    graph.add_node("send", send)
    graph.add_node("persist", persist)
    graph.add_edge(START, "prepare")
    graph.add_conditional_edges("prepare", lambda state: "send" if state.get("approval") else END)
    graph.add_edge("send", "persist")
    graph.add_edge("persist", END)
    # Job 단계 원장으로 복원하며 그래프 추적을 외부로 보내지 않습니다.
    return graph.compile()
