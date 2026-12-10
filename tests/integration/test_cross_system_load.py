from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from nori_ai_broker.model_gateway import reserve_call
from nori_ai_broker.runtime import effective_runtime, lock_gate, one
from nori_ai_broker.scheduler import current_time, enqueue_system_call
from nori_ai_broker.worker import claim_job, claim_system_call
from nori_ai_broker.workflow import next_step

from test_job_capacity import execution, slot, submit
from test_model_egress_fencing import call_record, egress_request, reconcile
from test_model_routing import block_group, run_job
from test_worker_recovery import expire_lease

pytestmark = pytest.mark.postgres


def first_approval(api):
    store = api.app.state.jobs
    return api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]


def b_sent(receiver, b_job, database):
    calls = {row["call_id"] for row in database.admin.execute(
        "SELECT call_id FROM broker.model_call WHERE job_id = %s", (b_job,),
    ).fetchall()}
    return [entry for entry in receiver.accepted if entry["key"][1] in {str(call) for call in calls}]


def test_reserved_running_slot_starts_b_while_a_borrows(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    a, b = signers
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        config = receiver.config(registration, n=4, group_limit=4, shared=True)
        config["systems"]["system-b"]["reserved_running"] = 1
        assert api.run(activate(config))
        first = submit(api, a)["jobId"]
        approval = first_approval(api)
        receiver.execute_gate.clear()
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            a_jobs = [first] + [submit(api, a)["jobId"] for _ in range(3)]
            b_job = submit(api, b)["jobId"]
            assert [slot(database.admin, job) for job in a_jobs] == ["RUNNING"] * 3 + ["WAITING"]
            assert slot(database.admin, b_job) == "RUNNING"
        finally:
            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204


def test_reserved_waiting_slot_admits_b_while_a_fills_queue(
    launch, receiver, registration, activate, signers, database,
):
    a, b = signers
    with launch(phase_one_admission=False) as api:
        config = receiver.config(registration, n=1, q=3, shared=True)
        config["systems"]["system-b"]["reserved_waiting"] = 1
        assert api.run(activate(config))
        submit(api, a)
        a_jobs = [submit(api, a)["jobId"] for _ in range(2)]
        assert [slot(database.admin, job) for job in a_jobs] == ["WAITING", "WAITING"]

        overflow, other = (
            api.client.post("/v1/query", headers=signer.headers(job=True), json={"query": "설비 상태"})
            for signer in (a, b)
        )
        assert (overflow.status_code, other.status_code) == (503, 202)
        assert overflow.json() == {"error": "QUEUE_FULL"}


async def reserve_job_call(store, job):
    async with store.pool.connection() as db, db.transaction():
        config = await effective_runtime(db, await lock_gate(db))
        call = await one(db, "SELECT * FROM broker.model_call WHERE job_id = %s", (job,))
        assert call["state"] == "PENDING"
        return await reserve_call(db, call, config, await current_time(db))


def test_model_slot_goes_to_other_system_with_older_turn(
    launch, receiver, registration, activate, signers, egress, database,
):
    a, b = signers
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, shared=True)))
        a1 = submit(api, a)["jobId"]
        approval = first_approval(api)
        a2 = submit(api, a)["jobId"]
        b1 = submit(api, b)["jobId"]
        assert egress_request(egress, approval).status_code == 204
        assert call_record(database.admin, approval)["released_at"] is not None
        assert api.client.post(f"/v1/analyses/{a1}/cancel", headers=a.headers()).status_code == 204

        assert api.run(reserve_job_call(store, a2)) == "WAITING"
        assert api.run(reserve_job_call(store, b1)) == "RESERVED"
        assert api.run(run_job(store, egress))["id"] == b1
        assert api.run(reserve_job_call(store, a2)) == "RESERVED"


def test_rotation_ignores_system_that_cannot_use_freed_slot(
    launch, receiver, registration, activate, signers, egress, database,
):
    a, b = signers
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        config = receiver.config(registration, shared=True, group_limit=2)
        config["endpoints"]["b"]["limit"] = 1
        assert api.run(activate(config))
        prep = api.run(enqueue_system_call(store, "system-b", "preparation", {"text": "준비"}))
        assert api.run(claim_system_call(store))[0].call_id == prep
        submit(api, a)
        approval = first_approval(api)
        a2 = submit(api, a)["jobId"]
        b1 = submit(api, b)["jobId"]
        assert egress_request(egress, approval).status_code == 204
        assert call_record(database.admin, approval)["released_at"] is not None
        assert api.run(reserve_job_call(store, b1)) == "WAITING"
        assert api.run(reserve_job_call(store, a2)) == "RESERVED"


@pytest.mark.parametrize("cause", ["fence", "upstream"])
def test_model_unavailable_failure_carries_t5_text(
    cause, launch, receiver, registration, activate, signers, egress, database,
):
    text = "답변 모델을 일시적으로 사용할 수 없어 답변하지 못했습니다. 잠시 후 다시 질문해 주세요."
    signer = signers[0]
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        if cause == "fence":
            block_group(database.admin, 61)
        else:
            receiver.response_mode = "failed_terminal"
        admitted = submit(api, signer)
        job = admitted["jobId"]
        api.run(run_job(store, egress))
        result = api.client.get(f"/v1/analyses/{job}", headers=signer.headers()).json()
        assert result["jobStatus"] == "FAILED"
        assert result["result"]["errorCode"] == "LLM_UNAVAILABLE"
        assert result["result"]["payload"]["answer"] == {
            "kind": "NO_EVIDENCE", "text": text, "citations": [], "sentences": [],
        }
        conversation = api.client.get(
            f"/v1/conversations/{admitted['conversationId']}", headers=signer.headers(),
        ).json()
        assert conversation["messages"][1]["role"] == "assistant"
        assert conversation["messages"][1]["content"]["result"]["payload"]["answer"]["text"] == text
        assert database.admin.execute(
            "SELECT content FROM broker.message WHERE response_job_id = %s", (job,),
        ).fetchone()["content"] == text


def test_a_lost_call_blocks_b_only_until_reconcile(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    a, b = signers
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, shared=True)))
        submit(api, a)
        receiver.drop_response = True
        lost = first_approval(api)
        assert egress_request(egress, lost).status_code == 204
        receiver.drop_response = False
        eventually(lambda: ("gpu-a", str(lost.call_id), 1) in receiver.completed)
        assert call_record(database.admin, lost)["state"] == "UNCERTAIN"

        b_job = submit(api, b)["jobId"]
        assert api.run(run_job(store, egress)) is None
        assert not b_sent(receiver, b_job, database)
        assert reconcile(egress, receiver)["released"] == 1
        first_release = call_record(database.admin, lost)["released_at"]
        assert first_release is not None
        assert reconcile(egress, receiver)["released"] == 0
        assert call_record(database.admin, lost)["released_at"] == first_release
        assert api.run(run_job(store, egress))["id"] == b_job
        sent = b_sent(receiver, b_job, database)
        assert len(sent) == 1 and sent[0]["endpoint"] == "b"
        assert database.admin.execute(
            "SELECT state FROM broker.job_stage WHERE job_id = %s AND stage = 'classification'", (b_job,),
        ).fetchone() == {"state": "CONFIRMED"}
        assert receiver.high_water == {"gpu-a": 1}


def test_a_cancel_mid_call_does_not_block_b(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    a, b = signers
    receiver.execute_gate.clear()
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, shared=True)))
        a_job = submit(api, a)["jobId"]
        approval = first_approval(api)
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            b_job = submit(api, b)["jobId"]
            assert api.client.post(f"/v1/analyses/{a_job}/cancel", headers=a.headers()).status_code == 204
            assert api.run(run_job(store, egress)) is None
            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=8)
        record = call_record(database.admin, approval)
        assert record["released_at"] is not None and record["response"] is None
        assert api.run(run_job(store, egress))["id"] == b_job
        assert b_sent(receiver, b_job, database)
        assert database.admin.execute(
            "SELECT generation, fencing FROM broker.model_group WHERE id = 'gpu-a'",
        ).fetchone() == {"generation": 1, "fencing": False}


def test_worker_loss_mid_call_released_by_egress_proof(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    a, b = signers
    receiver.execute_gate.clear()
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, shared=True)))
        a_job = submit(api, a)["jobId"]
        approval = first_approval(api)
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            expire_lease(database.admin, a_job)
            assert api.run(claim_job(store, uuid4())) is None
            view = api.client.get(f"/v1/analyses/{a_job}", headers=a.headers()).json()
            assert view["result"]["errorCode"] == "WORKER_INTERRUPTED"
            assert call_record(database.admin, approval)["state"] == "UNCERTAIN"
            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=8)
        record = call_record(database.admin, approval)
        assert record["state"] == "COMPLETED" and record["released_at"] is not None and record["response"] is None
        b_job = submit(api, b)["jobId"]
        assert api.run(run_job(store, egress))["id"] == b_job
        assert b_sent(receiver, b_job, database)
