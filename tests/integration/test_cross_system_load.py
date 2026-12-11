from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from nori_ai_broker.worker import claim_job
from nori_ai_broker.workflow import next_step

from test_job_capacity import execution, submit
from test_model_egress_fencing import call_record, egress_request, reconcile
from test_model_routing import run_job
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
        assert api.run(run_job(store, egress))["id"] == b_job
        sent = b_sent(receiver, b_job, database)
        assert sent and sent[0]["endpoint"] == "b"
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
