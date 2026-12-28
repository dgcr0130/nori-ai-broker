import asyncio
from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from psycopg.types.json import Jsonb

from . import code_review
from .answers import FINISH_SECONDS, compose_answer
from .execution import (
    CLASSIFICATION, GATHER, PLAN, PREPARATION, _current, _save, _stage, authorize_classification,
    _stored_scopes, authorize_model_input, finish_workflow, gather_requirements, plan_requirements, prepare_classification,
    workflow_state, complete_precedent_classification,
)
from .authorization import permission_error
from .jobs import JobStore, Outcome, access_failure, unavailable_outcome
from .knowledge.workflow import QUERY_PREFIX, authorize_query
from .model_change import RESULT_STAGE, asks_kind, follows, planned_changes, previous_changes, propose as propose_change, read_kind, without_changes
from .model_gateway import Approval, EgressClient, dispatch, reconcile_call, requeue_call, retire_call
from .references import ContractError
from .runtime import call_allowed, effective_runtime, lock_gate, runtime
from .scheduler import (
    ANSWER_WAITS, CHANGE_CALL_SECONDS, CHANGE_STAGE, CHANGE_WAIT_SECONDS, CHECK_STAGE, CHECK_WAIT_SECONDS, KIND_STAGE, KIND_WAIT_SECONDS, NEW_MODEL_STAGE, PRECEDENT_QUERY_STAGE, PRECEDENT_SELECTION_STAGE, REVIEW_KIND_STAGE, REVIEW_STAGES, WRITING_WAIT_SECONDS, current_time, latest_calls,
    optional_query_stage, owned_job, reserve_stages, yield_job,
)

CHECK_POLL_SECONDS = 1


class Execution(TypedDict, total=False):
    job_id: UUID
    worker_id: UUID
    ownership: int
    approval: Approval | None
    timeout: float
    continue_execution: bool
    next_node: str


async def next_step(store, state: Execution, *, rag=False, writing=False, allow_yield=True) -> dict:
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
              AND state IN ('PENDING','RUNNING') AND NOT starts_with(stage, 'rag.round/') ORDER BY stage
            """, (job["id"],),
        )).fetchall()
        if not incomplete:
            if rag or writing:
                return {"approval": None}
            # 이후 단계가 연결되기 전에는 모델 결과를 공개 답변으로 확정할 수 없습니다.
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "PLAN_INVALID"))
            return {"approval": None}
        if not ready:
            if error:
                await store._finish(db, job, now, Outcome("FAILED", "FAILED", error))
            elif allow_yield:
                waiting = await yield_job(db, store, job, config, now, finalize=not (rag or writing))
                if not waiting and writing:
                    unsent = {entry["stage"] for entry in incomplete} & ANSWER_WAITS.keys()
                    for call in await latest_calls(db, job["id"]):
                        if call["stage"] in unsent and call["state"] == "PENDING":
                            await retire_call(db, call, now)
                    for stage in unsent:
                        await _save(db, job, stage, {"error": "LLM_UNAVAILABLE"}, failed=True)
                if not waiting and rag:
                    for call in await latest_calls(db, job["id"]):
                        if call["stage"].startswith(QUERY_PREFIX) and call["state"] == "PENDING":
                            await retire_call(db, call, now)
                            await _fail_rag(db, job, call["stage"], "RAG_UNAVAILABLE")
                    return {"approval": None, "continue_execution": True}
            else:
                return {"approval": None, "waiting": True}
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
                if call["stage"] in ANSWER_WAITS:
                    await _save(db, job, call["stage"], {"error": "LLM_UNAVAILABLE"}, failed=True)
                    return {"approval": None}
                if optional_query_stage(call["stage"]):
                    await _fail_rag(db, job, call["stage"], "LLM_UNAVAILABLE" if call["stage"] == PRECEDENT_QUERY_STAGE else "RAG_UNAVAILABLE")
                    return {"approval": None, "continue_execution": True}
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
                remaining = (job["expires_at"] - now).total_seconds()
                if call["stage"] in ANSWER_WAITS:
                    # 끝날 만한 시간이 없는 작성이나 확인은 모델의 자리만 차지하므로 보내지 않고, 서버 문장과 목록으로 답을 확정합니다.
                    changing = call["stage"] in {CHANGE_STAGE, NEW_MODEL_STAGE}
                    choosing, reviewing = call["stage"] in {KIND_STAGE, REVIEW_KIND_STAGE}, call["stage"] in REVIEW_STAGES
                    late = remaining < (KIND_WAIT_SECONDS if choosing else CHANGE_WAIT_SECONDS if changing else CHECK_WAIT_SECONDS if call["stage"] == CHECK_STAGE
                                        else ANSWER_WAITS[call["stage"]] if reviewing else WRITING_WAIT_SECONDS)
                    # 변경이나 검토인지 고르는 단계와 검토하는 단계는 뒤의 조회와 답 쓰기가 쓸 시간을 남기고 끝냅니다.
                    remaining -= WRITING_WAIT_SECONDS if choosing or reviewing else FINISH_SECONDS + (CHANGE_CALL_SECONDS if changing else 0)
                    if late:
                        await retire_call(db, call, now)
                        await _save(db, job, call["stage"], {"error": "LLM_UNAVAILABLE"}, failed=True)
                        return {"approval": None}
                timeout = min(
                    remaining,
                    pinned.profiles[call["profile"]].timeout_seconds + 2,
                )
                return {
                    "approval": Approval.from_row({**call, "ownership": job["ownership"]}),
                    "timeout": timeout,
                    "stage": call["stage"], "generation": call["generation"],
                }
        return {"approval": None}


async def _fail_rag(db, job, stage, code):
    await db.execute("""
        UPDATE broker.job_stage SET state = 'FAILED', result = %s WHERE job_id = %s AND stage = %s
          AND state IN ('PENDING','RUNNING')
        """, (Jsonb({"error": code}), job["id"], stage))


async def _confirm_stage(db, store, job, call, now, config) -> bool:
    if call["error"] is not None or call["response"] is None or not await call_allowed(db, config, call):
        if optional_query_stage(call["stage"]):
            await _fail_rag(db, job, call["stage"], "LLM_UNAVAILABLE" if call["stage"] == PRECEDENT_QUERY_STAGE else "RAG_UNAVAILABLE")
            return True
        if call["stage"] in ANSWER_WAITS:
            await _save(db, job, call["stage"], {"error": "LLM_UNAVAILABLE", "model": call["response"]}, failed=True)
            return False
        error = "CONTRACT_INVALID" if call["error"] == "CONTRACT_INVALID" and call["input"].get("classification") else "LLM_UNAVAILABLE"
        if call["input"].get("classification"):
            await db.execute("""
                UPDATE broker.job_stage SET state = 'FAILED', result = %s WHERE job_id = %s AND stage = %s
                  AND state IN ('PENDING','RUNNING')
                """, (Jsonb({"error": error, "model": call["response"]}), job["id"], call["stage"]))
        await store._finish(db, job, now, Outcome("FAILED", "FAILED", error))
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
        if row["stage"] in ANSWER_WAITS:
            if row["state"] == "NOT_SENT":
                await requeue_call(db, row, now)
                return True
            await retire_call(db, row, now)
            await _save(db, job, row["stage"], {"error": "LLM_UNAVAILABLE"}, failed=True)
            return False
        if optional_query_stage(row["stage"]):
            await retire_call(db, row, now)
            await _fail_rag(db, job, row["stage"], "LLM_UNAVAILABLE" if row["stage"] == PRECEDENT_QUERY_STAGE else "RAG_UNAVAILABLE")
            return True
        if row["state"] in {"CONSUMED", "UNCERTAIN"}:
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "WORKER_INTERRUPTED"))
        elif row["state"] == "RESERVED":
            # 아직 소비되지 않은 승인만 트랜잭션에서 먼저 폐기할 수 있습니다.
            await store._finish(db, job, now, Outcome("FAILED", "FAILED", "LLM_UNAVAILABLE"))
        return False


def build_graph(store: JobStore, egress: EgressClient):
    graph = StateGraph(Execution)

    async def fail(job, stage, code, outcome=None):
        async with store.pool.connection() as db, db.transaction():
            await lock_gate(db)
            now = await current_time(db)
            live = await owned_job(db, job["id"], job["worker_id"], job["ownership"], now)
            if live:
                await _save(db, job, stage, {"error": code}, failed=True)
                text = "질문 정보를 확인하는 중 문제가 발생했습니다."
                payload = {"answer": {"kind": "NO_EVIDENCE", "text": text, "citations": [], "sentences": []}}
                await store._finish(db, live, now, outcome if outcome is not None else
                                    Outcome("FAILED", "FAILED", code, payload=payload, assistant_text=text))
        return {"approval": None, "continue_execution": False, "next_node": END}

    async def classify(state):
        job, phase, registration = await workflow_state(store, state)
        if job is None:
            return {"approval": None, "next_node": END}
        if phase is not None:
            if registration is None:
                return await fail(job, PREPARATION, "SOURCE_UNAVAILABLE", unavailable_outcome())
            if phase["state"] == "PENDING":
                try:
                    if not await prepare_classification(store, job, registration):
                        return {"approval": None, "next_node": END}
                except ContractError:
                    return await fail(job, PREPARATION, "CONTRACT_INVALID")
                except ValueError as error:
                    if str(error) != "INPUT_BUDGET_EXCEEDED":
                        raise
                    return await fail(job, PREPARATION, "INPUT_BUDGET_EXCEEDED")
            async with store.pool.connection() as db:
                phase = await _stage(db, job, PREPARATION)
                classification = await _stage(db, job, CLASSIFICATION)
                selection = await _stage(db, job, PRECEDENT_SELECTION_STAGE) if phase["result"].get("precedentSelection") is True else None
                query = await _stage(db, job, PRECEDENT_QUERY_STAGE) if selection is not None else None
            if phase["result"].get("precedentSelection") is True and (selection is None or query is None):
                return await fail(job, PREPARATION, "CONTRACT_INVALID")
            if classification is None and selection and query and query["state"] in {"CONFIRMED", "FAILED"}:
                try:
                    if not await complete_precedent_classification(store, job, registration, phase["result"]):
                        return {"approval": None, "next_node": END}
                except (ContractError, ValueError):
                    return await fail(job, PREPARATION, "CONTRACT_INVALID")
                async with store.pool.connection() as db:
                    classification = await _stage(db, job, CLASSIFICATION)
            if classification and classification["state"] == "CONFIRMED":
                return {"approval": None, "next_node": "plan"}
        reserved = await next_step(store, state)
        approval = reserved.get("approval")
        if approval and phase is not None:
            verdict = await authorize_classification(store, job, phase, approval, reserved["timeout"])
            if verdict != "ALLOW":
                return await fail(job, CLASSIFICATION, permission_error(verdict), access_failure(verdict))
        return {"next_node": "send" if approval else END, **reserved}

    async def send(state):
        await dispatch(egress, state["approval"], state["timeout"])
        return {}

    async def persist(state):
        confirmed = await confirm_dispatch(store, state)
        return {"approval": None, "continue_execution": confirmed}

    async def plan(state):
        job, phase, registration = await workflow_state(store, state)
        if not job or not phase:
            return {"next_node": END}
        if registration is None:
            return await fail(job, PLAN, "SOURCE_UNAVAILABLE", unavailable_outcome())
        async with store.pool.connection() as db:
            existing = await _stage(db, job, PLAN)
            model = await _stage(db, job, CLASSIFICATION)
        if existing is None:
            try:
                planned = await plan_requirements(store, job, registration, phase["result"], model["result"]["structured"])
            except ContractError:
                return await fail(job, PLAN, "CONTRACT_INVALID")
            question = phase["result"]["question"]
            if registration.code_review is not None:
                before = await code_review.previous_code(store, job, registration)
                kind = (await code_review.read_kind(store, job, question, state, drive_answer)
                        if code_review.asks_kind(planned, question, registration, before) else None)
                planned = code_review.planned_review(planned, question, registration, job["id"], before, kind)
            if registration.model_change is not None:
                prior, recent = await previous_changes(store, job)
                rules = registration.model_change
                if "codeReview" in planned:
                    # 검토로 정해졌으면 모델 변경인지 묻지 않습니다. 함께 부탁한 변경은 낱말만으로 정합니다.
                    planned = code_review.beside_changes(planned, lambda others: planned_changes(others, question, rules, job["id"], None, recent))
                else:
                    before = prior if follows(question, prior, rules) else None
                    kind = await read_kind(store, job, question, state, drive_answer, before) if asks_kind(planned, question, rules, prior) else None
                    planned = planned_changes(planned, question, rules, job["id"], prior, recent, kind)
            async with store.pool.connection() as db, db.transaction():
                if await _current(db, store, job) is None:
                    return {"next_node": END}
                await _save(db, job, PLAN, planned)
        return {"next_node": "gather"}

    async def drive_search(state, job, keep_owner=False):
        while True:
            step = await next_step(store, state, rag=True, allow_yield=not keep_owner)
            approval = step.get("approval")
            if not approval:
                if step.get("continue_execution"):
                    continue
                return
            verdict = await authorize_query(store, job, step["stage"], approval, step["generation"], step["timeout"])
            if verdict == "ALLOW":
                await dispatch(egress, approval, step["timeout"])
                await confirm_dispatch(store, state | {"approval": approval})
            else:
                async with store.pool.connection() as db, db.transaction():
                    if await _current(db, store, job) is None:
                        return
                    call = await reconcile_call(db, approval.call_id, approval.attempt)
                    if call and call["ownership"] == approval.ownership:
                        await retire_call(db, call, await current_time(db))
                        await _fail_rag(db, job, step["stage"], permission_error(verdict))

    async def gather(state):
        job, phase, registration = await workflow_state(store, state)
        if not job or not phase:
            return {"next_node": END}
        if registration is None:
            return await fail(job, GATHER, "SOURCE_UNAVAILABLE", unavailable_outcome())
        async with store.pool.connection() as db:
            planned = await _stage(db, job, PLAN)
            existing = await _stage(db, job, GATHER)
        if existing is None:
            try:
                result = await gather_requirements(store, job, registration, planned["result"],
                                                   phase["result"]["question"], lambda keep_owner=False: drive_search(state, job, keep_owner))
                if result is None:
                    return {"next_node": END}
            except ContractError:
                return await fail(job, GATHER, "CONTRACT_INVALID")
            async with store.pool.connection() as db, db.transaction():
                if await _current(db, store, job) is None:
                    return {"next_node": END}
                await _save(db, job, GATHER, result)
        return {"next_node": "propose"}

    async def propose(state):
        job, phase, registration = await workflow_state(store, state)
        if not job or not phase:
            return {"next_node": END}
        if registration is None:
            return await fail(job, GATHER, "SOURCE_UNAVAILABLE", unavailable_outcome())
        async with store.pool.connection() as db:
            planned = (await _stage(db, job, PLAN))["result"]
        if "modelChange" in planned and await propose_change(store, job, registration, planned, state, drive_answer) is None:
            return {"next_node": END}
        if "codeReview" in planned and await code_review.review(store, job, registration, planned, state, drive_answer) is None:
            return {"next_node": END}
        return {"next_node": "finish"}

    async def finish(state):
        job, phase, registration = await workflow_state(store, state)
        if job and registration is not None:
            async with store.pool.connection() as db:
                saved = await _stage(db, job, GATHER)
                planned, changed = await _stage(db, job, PLAN), await _stage(db, job, RESULT_STAGE)
                reviewed = await _stage(db, job, code_review.RESULT_STAGE)
            gathered, change = without_changes(saved["result"], planned["result"], changed["result"] if changed else None)
            gathered, reviewed = code_review.without_review(gathered, planned["result"], reviewed["result"] if reviewed else None)
            if (change is not None or reviewed is not None) and not gathered["requirements"]:
                await finish_workflow(store, job, gathered, None, None, registration, change, reviewed)
                return {"next_node": END, "continue_execution": False}
            current, draft, result = await compose_answer(store, job, gathered, registration,
                                                          phase["result"]["question"], state, drive_answer)
            if current is not None:
                await finish_workflow(store, job, current, draft, result, registration, change, reviewed)
        elif job:
            return await fail(job, GATHER, "SOURCE_UNAVAILABLE", unavailable_outcome())
        return {"next_node": END, "continue_execution": False}

    async def drive_answer(state, job, name, scopes, documents, sources, data):
        async with store.pool.connection() as db:
            stage = await _stage(db, job, name)
        if stage["state"] in {"CONFIRMED", "FAILED"}:
            return
        while True:
            # 확인할 때는 답이 이미 있으므로 실행 자리를 내놓지 않습니다. 내놓은 자리를 제때 되찾지 못하면 그 답까지 잃습니다.
            step = await next_step(store, state, writing=True, allow_yield=name != CHECK_STAGE)
            approval = step.get("approval")
            if approval is None:
                if step.get("waiting"):
                    await asyncio.sleep(CHECK_POLL_SECONDS)
                    continue
                if step.get("continue_execution"):
                    continue
                return
            input_matches = stage["input"] == data
            verdict = await authorize_model_input(
                store, job, approval, step["timeout"], _stored_scopes(scopes), documents, sources,
            ) if input_matches else None
            if verdict == "ALLOW":
                await dispatch(egress, approval, step["timeout"])
                if await confirm_dispatch(store, state | {"approval": approval}):
                    continue
            else:
                async with store.pool.connection() as db, db.transaction():
                    if await _current(db, store, job) is not None:
                        call = await reconcile_call(db, approval.call_id, approval.attempt)
                        if call is not None and call["ownership"] == approval.ownership:
                            await retire_call(db, call, await current_time(db))
                            error = permission_error(verdict) if input_matches else "LLM_UNAVAILABLE"
                            await _save(db, job, name, {"error": error}, failed=True)
            return

    graph.add_node("classify", classify)
    graph.add_node("send", send)
    graph.add_node("persist", persist)
    graph.add_node("plan", plan)
    graph.add_node("gather", gather)
    graph.add_node("propose", propose)
    graph.add_node("finish", finish)
    graph.add_edge(START, "classify")
    graph.add_conditional_edges("classify", lambda state: state["next_node"], ["send", "plan", END])
    graph.add_edge("send", "persist")
    graph.add_edge("persist", END)
    graph.add_conditional_edges("plan", lambda state: state["next_node"], ["gather", END])
    graph.add_conditional_edges("gather", lambda state: state["next_node"], ["propose", END])
    graph.add_conditional_edges("propose", lambda state: state["next_node"], ["finish", END])
    graph.add_edge("finish", END)
    # Job 단계 원장으로 복원하며 그래프 추적을 외부로 보내지 않습니다.
    return graph.compile()
