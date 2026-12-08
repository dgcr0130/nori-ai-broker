import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import pytest

from nori_ai_broker import model_egress
from nori_ai_broker.model_contract import canonical
from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.worker import claim_job
from nori_ai_broker.workflow import next_step

from test_job_capacity import execution, submit
from test_model_routing import run_job
from test_worker_recovery import expire_lease

pytestmark = pytest.mark.postgres


def call_record(db, approval):
    return db.execute("SELECT * FROM broker.model_call WHERE call_id = %s AND attempt = %s",
                      (approval.call_id, approval.attempt)).fetchone()


def fence(egress, receiver, group="gpu-a"):
    async def apply():
        async with http_client(receiver.client_context) as control:
            return await model_egress.fence_pool(egress.app.state.pool, control, egress.secrets, group)
    return egress.run(apply())


def old_model_send(receiver, row):
    headers = {
        "Authorization": f"Bearer {receiver.tokens['a.1']}", "Content-Type": "application/json",
        "X-Nori-Group": row["group_id"], "X-Nori-Generation": str(row["generation"]),
        "X-Nori-Call": str(row["call_id"]), "X-Nori-Attempt": str(row["attempt"]),
        "X-Nori-Ownership": str(row["ownership"]), "X-Nori-Digest": row["digest"],
        "X-Nori-Deadline": row["deadline"].isoformat(),
    }
    with httpx.Client(verify=receiver.client_context, trust_env=False, timeout=8) as http:
        return http.post(f"{receiver.url}/a/v1" + row["payload"]["path"],
                         content=canonical(row["payload"]["body"]), headers=headers)


def egress_request(egress, approval):
    return egress.client.post("/internal/model/v1/dispatch", json=approval.wire(),
                              headers={"Authorization": f"Bearer {egress.credential}"})


def test_independent_fence_blocks_old_worker_and_egress_on_existing_new_and_queued_connections(
    launch, receiver, registration, activate, signers, egress, database, eventually, monkeypatch,
):
    signer = signers[0]
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=3) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, group_limit=2)))
        warm = submit(api, signer)["jobId"]
        assert api.run(run_job(store, egress))["id"] == warm
        connection = receiver.accepted[0]["connection"]
        target = submit(api, signer)["jobId"]
        old_egress_job = api.run(claim_job(store, uuid4()))
        approval = api.run(next_step(store, execution(old_egress_job)))["approval"]
        worker_job = submit(api, signer)["jobId"]
        old_worker_job = api.run(claim_job(store, uuid4()))
        worker_approval = api.run(next_step(store, execution(old_worker_job)))["approval"]
        original = model_egress._send_model
        paused = asyncio.Event()
        resume = asyncio.Event()

        async def stop_after_consumption(pool, remote, call):
            if call["call_id"] == approval.call_id:
                paused.set()
                await resume.wait()
            await original(pool, remote, call)

        monkeypatch.setattr(model_egress, "_send_model", stop_after_consumption)
        pending = threads.submit(egress_request, egress, approval)
        queued = None
        try:
            eventually(paused.is_set)
            row = call_record(database.admin, approval)
            assert row["state"] == "CONSUMED" and row["generation"] == 1
            receiver.queue_gate.clear()
            queued = threads.submit(old_model_send, receiver, row)
            eventually(receiver.queued.is_set)

            expire_lease(database.admin, target)
            assert api.run(claim_job(store, uuid4())) is None
            assert api.client.post(f"/v1/analyses/{worker_job}/cancel", headers=signer.headers()).status_code == 204
            assert call_record(database.admin, approval)["released_at"] is None
            assert fence(egress, receiver)
            evidence = call_record(database.admin, approval)
            assert evidence["receipt"]["body"]["state"] == "not_started"
            assert evidence["state"] == "NOT_SENT" and evidence["released_at"] is not None
            assert receiver.blocked[("gpu-a", 1)]["queued_sends_blocked"]
            assert egress_request(egress, worker_approval).status_code == 409

            receiver.queue_gate.set()
            assert queued.result(timeout=6).status_code == 409
            egress.loop.call_soon_threadsafe(resume.set)
            assert pending.result(timeout=6).status_code == 204
            assert old_model_send(receiver, row).status_code == 409
            denied = [event for event in receiver.denied if event["key"][1] == str(approval.call_id)]
            assert len(denied) == 3
            assert any(event["connection"] == connection for event in denied)
            assert len({event["connection"] for event in denied}) == 3
            assert all(event["generation"] == 1 for event in denied)
            assert [event["generation"] for event in receiver.accepted] == [1]
            next_job = submit(api, signer)["jobId"]
            assert api.run(run_job(store, egress))["id"] == next_job
            assert [event["generation"] for event in receiver.accepted] == [1, 2]
        finally:
            receiver.queue_gate.set()
            egress.loop.call_soon_threadsafe(resume.set)
            if queued is not None:
                queued.result(timeout=8)
            pending.result(timeout=8)


def test_lost_response_preserves_capacity_until_both_independent_proofs(
    launch, receiver, registration, activate, signers, egress, database, eventually, model_invocations,
):
    signer = signers[0]
    receiver.drop_response = True
    receiver.execute_gate.clear()
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=2) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, n=2, q=2)))
        lost = submit(api, signer)["jobId"]
        claimed = api.run(claim_job(store, uuid4()))
        approval = api.run(next_step(store, execution(claimed)))["approval"]
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            assert len(model_invocations) == len(receiver.accepted) == 1
            assert model_invocations[0][0] == approval.call_id
            waiting = submit(api, signer)["jobId"]
            expire_lease(database.admin, lost)
            assert api.run(claim_job(store, uuid4())) is None
            assert call_record(database.admin, approval)["state"] == "UNCERTAIN"

            receiver.control_mode = "fence_wrong_group"
            assert not fence(egress, receiver)
            assert call_record(database.admin, approval)["released_at"] is None
            receiver.control_mode = "valid"
            assert not fence(egress, receiver)
            assert call_record(database.admin, approval)["released_at"] is None
            assert api.run(claim_job(store, uuid4())) is None

            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204
            eventually(lambda: ("gpu-a", str(approval.call_id), 1) in receiver.completed)
            receiver.control_mode = "termination_wrong_call"
            assert not fence(egress, receiver)
            receiver.control_mode = "termination_wrong_generation"
            assert not fence(egress, receiver)
            assert call_record(database.admin, approval)["released_at"] is None
            assert len(receiver.accepted) == 1
            receiver.control_mode = "valid"
            assert fence(egress, receiver)
            record = call_record(database.admin, approval)
            released = record["released_at"]
            proof = record["receipt"]
            assert proof["body"]["state"] == "ended"
            assert proof["body"]["received_at"] == receiver.accepted[0]["received_at"]
            assert proof["body"]["sender"] == "gpu-a:1"
            assert not egress.run(model_egress.record_termination(
                egress.app.state.pool, "gpu-a", approval, proof,
            ))
            assert not fence(egress, receiver)
            assert call_record(database.admin, approval)["released_at"] == released
            receiver.drop_response = False
            assert api.run(run_job(store, egress))["id"] == waiting
            assert len(model_invocations) == len(receiver.accepted) == 2
            assert sum(call_id == approval.call_id for call_id, *_ in model_invocations) == 1
            assert sum(event["key"][1] == str(approval.call_id) for event in receiver.accepted) == 1
            outcome = api.client.get(f"/v1/analyses/{lost}", headers=signer.headers()).json()
            assert outcome["result"]["errorCode"] == "WORKER_INTERRUPTED"
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=8)


def test_termination_alone_works_only_with_valid_fence_and_call_binding(
    launch, receiver, registration, activate, signers, egress, database,
):
    receiver.drop_response = True
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        submit(api, signers[0])
        job = api.run(claim_job(store, uuid4()))
        approval = api.run(next_step(store, execution(job)))["approval"]
        assert egress_request(egress, approval).status_code == 204
        proof = receiver.signed(receiver.completed["gpu-a", str(approval.call_id), 1])
        assert not egress.run(model_egress.record_termination(egress.app.state.pool, "gpu-a", approval, proof))
        assert call_record(database.admin, approval)["released_at"] is None
        receiver.control_mode = "fence_incomplete"
        assert not fence(egress, receiver)
        assert call_record(database.admin, approval)["released_at"] is None
        receiver.control_mode = "valid"
        assert fence(egress, receiver)
        assert call_record(database.admin, approval)["released_at"] is not None
        assert egress_request(egress, approval).status_code == 409
        assert len(receiver.accepted) == 1


def test_valid_late_model_response_does_not_publish_after_job_cancellation(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    signer = signers[0]
    receiver.execute_gate.clear()
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        job = submit(api, signer)["jobId"]
        lease = api.run(claim_job(store, uuid4()))
        approval = api.run(next_step(store, execution(lease)))["approval"]
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            assert api.client.post(f"/v1/analyses/{job}/cancel", headers=signer.headers()).status_code == 204
            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204
            current = api.client.get(f"/v1/analyses/{job}", headers=signer.headers()).json()
            assert current["jobStatus"] == "CANCELLED" and current["result"] is None
            row = call_record(database.admin, approval)
            assert row["state"] == "UNCERTAIN" and row["response"] is None and row["released_at"] is None
            assert fence(egress, receiver)
            reconciled = call_record(database.admin, approval)
            assert reconciled["released_at"] is not None and reconciled["response"] is None
            assert len(receiver.accepted) == 1
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=8)
