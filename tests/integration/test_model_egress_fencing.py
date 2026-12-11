import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from time import sleep
from uuid import uuid4

import httpx
import pytest

from nori_ai_broker import model_egress
from nori_ai_broker.model_contract import canonical, proof_time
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


def fence(egress, receiver, group="gpu-a", *, expected=None):
    async def apply():
        pool = egress.app.state.pool
        observed = await model_egress._fence_state(pool, group) if expected is None else expected
        assert observed is not None
        async with http_client(receiver.client_context) as control:
            return await model_egress.fence_pool(pool, control, egress.secrets, group, observed)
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


def reconcile(egress, receiver, group="gpu-a"):
    async def apply():
        async with http_client(receiver.client_context) as control:
            return await model_egress.reconcile_received(egress.app.state.pool, control, egress.secrets, group)
    return egress.run(apply())


def reconcile_command(receiver, alert_after=360, group="gpu-a", *, fence_unknown_after=240,
                      sender_keys="a.1,a.2,b.1,b.2"):
    env = {
        **os.environ, "NORI_BROKER_DATABASE_URL": os.environ["NORI_BROKER_TEST_EGRESS_DSN"],
        "NORI_BROKER_MODEL_SECRET_DIR": str(receiver.path),
        "NORI_BROKER_MODEL_CA_FILE": str(receiver.path / "receiver.crt"),
    }
    env.pop("NORI_BROKER_DATABASE_URL_FILE", None)
    env.pop("NORI_BROKER_DATABASE_PROFILE", None)
    command = [
        sys.executable, "-m", "nori_ai_broker.model_egress", "--reconcile", group, "--alert-after", str(alert_after),
        "--fence-unknown-after", str(fence_unknown_after), "--sender-keys", sender_keys,
    ]
    return subprocess.run(command, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)


def lost_call(api, receiver, egress, signer, eventually):
    receiver.drop_response = True
    store = api.app.state.jobs
    job = submit(api, signer)["jobId"]
    approval = api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]
    assert egress_request(egress, approval).status_code == 204
    receiver.drop_response = False
    eventually(lambda: ("gpu-a", str(approval.call_id), 1) in receiver.completed)
    return job, approval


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
            assert fence(egress, receiver) == "COMPLETED"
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
            assert fence(egress, receiver) == "INCOMPLETE"
            assert call_record(database.admin, approval)["released_at"] is None
            receiver.control_mode = "valid"
            assert fence(egress, receiver) == "INCOMPLETE"
            assert call_record(database.admin, approval)["released_at"] is None
            assert api.run(claim_job(store, uuid4())) is None

            receiver.execute_gate.set()
            assert pending.result(timeout=8).status_code == 204
            eventually(lambda: ("gpu-a", str(approval.call_id), 1) in receiver.completed)
            receiver.control_mode = "termination_wrong_call"
            assert fence(egress, receiver) == "INCOMPLETE"
            receiver.control_mode = "termination_wrong_generation"
            assert fence(egress, receiver) == "INCOMPLETE"
            assert call_record(database.admin, approval)["released_at"] is None
            assert len(receiver.accepted) == 1
            receiver.control_mode = "valid"
            assert fence(egress, receiver) == "COMPLETED"
            record = call_record(database.admin, approval)
            released = record["released_at"]
            proof = record["receipt"]
            assert proof["body"]["state"] == "ended"
            assert proof["body"]["received_at"] == receiver.accepted[0]["received_at"]
            assert proof["body"]["sender"] == "gpu-a:1"
            assert egress.run(model_egress.record_termination(
                egress.app.state.pool, "gpu-a", approval, proof,
            )) == "ALREADY_RELEASED"
            assert fence(egress, receiver) == "NOTHING_TO_DO"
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


def test_termination_alone_releases_only_with_valid_call_binding(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    receiver.drop_response = True
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        first = submit(api, signers[0])["jobId"]
        job = api.run(claim_job(store, uuid4()))
        approval = api.run(next_step(store, execution(job)))["approval"]
        assert egress_request(egress, approval).status_code == 204
        ended = receiver.completed["gpu-a", str(approval.call_id), 1]
        pool = egress.app.state.pool
        wrong = receiver.signed({**ended, "call_id": str(uuid4())})
        assert egress.run(model_egress.record_termination(pool, "gpu-a", approval, wrong)) == "PROOF_INVALID"
        assert call_record(database.admin, approval)["released_at"] is None
        proof = receiver.signed(ended)
        assert egress.run(model_egress.record_termination(pool, "gpu-a", approval, proof)) == "RELEASED"
        record = call_record(database.admin, approval)
        assert record["state"] == "COMPLETED" and record["released_at"] is not None and record["receipt"] == proof
        assert database.admin.execute(
            "SELECT generation, fencing FROM broker.model_group WHERE id = 'gpu-a'",
        ).fetchone() == {"generation": 1, "fencing": False}
        assert egress_request(egress, approval).status_code == 409
        assert len(receiver.accepted) == 1

        assert api.client.post(f"/v1/analyses/{first}/cancel", headers=signers[0].headers()).status_code == 204
        receiver.drop_response = False
        receiver.running.clear()
        receiver.execute_gate.clear()
        submit(api, signers[0])
        held = api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]
        pending = threads.submit(egress_request, egress, held)
        try:
            eventually(receiver.running.is_set)
            receiver.control_mode = "fence_incomplete"
            assert fence(egress, receiver) == "INCOMPLETE"
            assert call_record(database.admin, held)["released_at"] is None
            assert database.admin.execute(
                "SELECT count(*) AS count FROM broker.model_fence WHERE group_id = 'gpu-a' AND generation = %s",
                (held.generation,),
            ).fetchone()["count"] == 0
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=8)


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
            assert row["state"] == "COMPLETED" and row["response"] is None and row["released_at"] is not None
            assert row["receipt"]["body"]["state"] == "ended" and row["error"] == "LLM_UNAVAILABLE"
            assert database.admin.execute(
                "SELECT generation, fencing FROM broker.model_group WHERE id = 'gpu-a'",
            ).fetchone() == {"generation": 1, "fencing": False}
            assert len(receiver.accepted) == 1
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=8)


def group_state(db, group="gpu-a"):
    return db.execute("SELECT generation, fencing FROM broker.model_group WHERE id = %s", (group,)).fetchone()


def test_received_terminal_releases_without_generation_fence(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    signer = signers[0]
    receiver.execute_gate.clear()
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        submit(api, signer)
        approval = api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]
        pending = threads.submit(egress_request, egress, approval)
        try:
            eventually(receiver.running.is_set)
            assert pending.result(timeout=9).status_code == 204
            assert call_record(database.admin, approval)["state"] == "UNCERTAIN"
        finally:
            receiver.execute_gate.set()
            pending.result(timeout=9)
        eventually(lambda: ("gpu-a", str(approval.call_id), 1) in receiver.completed)
        summary = reconcile(egress, receiver)
        assert summary["released"] == 1 and summary["held"] == []
        record = call_record(database.admin, approval)
        assert record["state"] == "COMPLETED" and record["released_at"] is not None
        assert record["receipt"]["body"]["state"] == "ended" and record["response"] is None
        assert group_state(database.admin) == {"generation": 1, "fencing": False}
        next_job = submit(api, signer)["jobId"]
        assert api.run(run_job(store, egress))["id"] == next_job
        assert len(receiver.accepted) == 2 and receiver.accepted[1]["key"][1] != str(approval.call_id)
        assert egress_request(egress, approval).status_code == 409
        assert reconcile(egress, receiver)["released"] == 0
        assert call_record(database.admin, approval)["released_at"] == record["released_at"]


def test_reconcile_holds_unreceived_and_pending_calls(
    launch, receiver, registration, activate, signers, egress, database, eventually, monkeypatch,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        _, received = lost_call(api, receiver, egress, signers[0], eventually)
        receiver.control_mode = "pending"
        summary = reconcile(egress, receiver)
        assert summary["released"] == 0
        assert [(held["callId"], held["receiver"]) for held in summary["held"]] == [(str(received.call_id), "pending")]
        assert call_record(database.admin, received)["released_at"] is None

        receiver.control_mode = "valid"
        signer = signers[1]
        unreceived = submit(api, signer)["jobId"]
        approval = api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]

        async def lost_before_send(pool, remote, call):
            return None

        monkeypatch.setattr(model_egress, "_send_model", lost_before_send)
        assert egress_request(egress, approval).status_code == 204
        monkeypatch.undo()
        assert api.client.post(f"/v1/analyses/{unreceived}/cancel", headers=signer.headers()).status_code == 204
        row = call_record(database.admin, approval)
        assert row["state"] == "UNCERTAIN" and row["group_id"] == "gpu-b"
        summary = reconcile(egress, receiver, "gpu-b")
        assert summary["released"] == 0
        assert [(held["callId"], held["receiver"]) for held in summary["held"]] == [(str(approval.call_id), "unknown")]
        not_started = receiver.signed({
            **model_egress._binding(row), "kind": "terminal", "sealed": True, "state": "not_started",
            "observed_at": datetime.now(UTC).isoformat(),
        })
        assert egress.run(model_egress.record_termination(
            egress.app.state.pool, "gpu-b", approval, not_started,
        )) == "FENCE_UNRECORDED"
        assert call_record(database.admin, approval)["released_at"] is None
        assert call_record(database.admin, received)["released_at"] is None
        assert group_state(database.admin, "gpu-b") == {"generation": 1, "fencing": False}
        assert not any(entry["key"][1] == str(approval.call_id) for entry in receiver.accepted)


def test_upstream_failure_terminal_releases_immediately(
    launch, receiver, registration, activate, signers, egress, database,
):
    receiver.response_mode = "failed_terminal"
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        job = submit(api, signers[0])["jobId"]
        assert api.run(run_job(store, egress))["id"] == job
        rows = database.admin.execute("SELECT * FROM broker.model_call WHERE job_id = %s", (job,)).fetchall()
        assert len(rows) == 1
        assert rows[0]["state"] == "COMPLETED" and rows[0]["released_at"] is not None and rows[0]["response"] is None
        assert rows[0]["receipt"]["body"]["outcome"] == "truncated"
        view = api.client.get(f"/v1/analyses/{job}", headers=signers[0].headers()).json()
        assert view["jobStatus"] == "FAILED" and view["result"]["errorCode"] == "LLM_UNAVAILABLE"
        assert group_state(database.admin) == {"generation": 1, "fencing": False}


def test_reconcile_cli_prints_summary_without_secrets(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    from psycopg.conninfo import conninfo_to_dict

    with launch(phase_one_admission=False) as api:
        assert api.run(activate(receiver.config(registration)))
        _, approval = lost_call(api, receiver, egress, signers[0], eventually)
        result = reconcile_command(receiver)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert len(lines) == 1
        summary = json.loads(lines[0])
        assert list(summary) == [
            "group", "generation", "fencing", "released", "held", "pendingCallsBySystem", "fence", "alerts",
        ]
        assert summary == {
            "group": "gpu-a", "generation": 1, "fencing": False, "released": 1, "held": [],
            "pendingCallsBySystem": {}, "fence": "NOT_NEEDED", "alerts": [],
        }
        assert call_record(database.admin, approval)["released_at"] is not None
        output = result.stdout + result.stderr
        password = conninfo_to_dict(os.environ["NORI_BROKER_TEST_EGRESS_DSN"]).get("password")
        secrets = [*receiver.tokens.values(), egress.credential, os.environ["NORI_BROKER_TEST_EGRESS_DSN"]]
        assert not any(secret in output for secret in secrets + ([password] if password else []))


def test_reconcile_flags_rejected_error_and_stale_holds(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    with launch(phase_one_admission=False) as api:
        assert api.run(activate(receiver.config(registration)))
        _, approval = lost_call(api, receiver, egress, signers[0], eventually)
        identity = (str(approval.call_id), 1, 1, "system-a")

        def run(mode, alert_after=360):
            receiver.control_mode = mode
            result = reconcile_command(receiver, alert_after)
            assert result.returncode == 1, result.stderr
            summary = json.loads(result.stdout)
            assert summary["fence"] == "WAITING_PENDING" and summary["released"] == 0
            assert [(held["callId"], held["attempt"], held["generation"], held["system"]) for held in summary["held"]] == [identity]
            assert call_record(database.admin, approval)["released_at"] is None
            return summary["held"][0], summary["alerts"]

        held, alerts = run("termination_wrong_call")
        assert (held["receiver"], held["reason"], alerts) == ("rejected", "PROOF_INVALID", ["RECEIVER_REJECTED"])
        held, alerts = run("server_error")
        assert (held["receiver"], held["reason"], alerts) == ("error", "500", ["RECEIVER_ERROR"])
        database.admin.execute(
            "UPDATE broker.model_call SET consumed_at = consumed_at - interval '400 seconds' "
            "WHERE call_id = %s AND attempt = %s", (approval.call_id, approval.attempt),
        )
        held, alerts = run("pending")
        assert held["receiver"] == "pending" and held["ageSeconds"] > 360 and alerts == ["STALE_HOLD"]


def reconcile_cli_in_process(
    monkeypatch, capsys, receiver, *, alert_after=360, fence_unknown_after=2147483647, sender_keys="a.1",
):
    monkeypatch.setenv("NORI_BROKER_DATABASE_URL", os.environ["NORI_BROKER_TEST_EGRESS_DSN"])
    monkeypatch.setenv("NORI_BROKER_MODEL_SECRET_DIR", str(receiver.path))
    monkeypatch.setenv("NORI_BROKER_MODEL_CA_FILE", str(receiver.path / "receiver.crt"))
    monkeypatch.delenv("NORI_BROKER_DATABASE_URL_FILE", raising=False)
    monkeypatch.delenv("NORI_BROKER_DATABASE_PROFILE", raising=False)
    monkeypatch.setattr(sys, "argv", [
        "model_egress", "--reconcile", "gpu-a", "--alert-after", str(alert_after),
        "--fence-unknown-after", str(fence_unknown_after), "--sender-keys", sender_keys,
    ])
    try:
        model_egress.main()
    except SystemExit as exit_status:
        status = exit_status.code
    else:
        status = 0
    output = capsys.readouterr()
    assert len(output.out.splitlines()) == 1, "대사 CLI의 보류·반환 요약 한 줄이 필요합니다"
    return status, json.loads(output.out)


@pytest.mark.parametrize("outage", ["401", "RemoteProtocolError"])
def test_reconcile_next_cycle_releases_same_hold_after_control_recovers(
    outage, launch, receiver, registration, activate, signers, egress, database, eventually, monkeypatch, capsys,
):
    with launch(phase_one_admission=False) as api:
        assert api.run(activate(receiver.config(registration)))
        _, approval = lost_call(api, receiver, egress, signers[0], eventually)
        assert call_record(database.admin, approval)["state"] == "UNCERTAIN"
        real_control = model_egress._control
        observed = []
        unavailable = True
        tick = database.admin.execute("SELECT clock_timestamp() AS now").fetchone()["now"]

        async def current_time(_db):
            return tick

        async def control(remote, secrets, authority, method, path, body):
            if unavailable:
                def interrupted(request):
                    if outage == "401":
                        return httpx.Response(401)
                    raise httpx.RemoteProtocolError("제어 연결이 응답 전에 끊어졌습니다", request=request)

                async with httpx.AsyncClient(transport=httpx.MockTransport(interrupted)) as failed:
                    try:
                        return await real_control(failed, secrets, authority, method, path, body)
                    finally:
                        observed.append((body["call_id"], outage))
            proof = await real_control(remote, secrets, authority, method, path, body)
            observed.append((body["call_id"], "200"))
            return proof

        monkeypatch.setattr(model_egress, "_control", control)
        monkeypatch.setattr(model_egress, "current_time", current_time)
        status, summary = reconcile_cli_in_process(monkeypatch, capsys, receiver)
        call_id = str(approval.call_id)
        assert status == 1 and summary["alerts"] == ["RECEIVER_ERROR"] and summary["released"] == 0
        assert [(row["callId"], row["attempt"], row["receiver"], row["reason"]) for row in summary["held"]] == [
            (call_id, approval.attempt, "error", outage),
        ]
        assert call_record(database.admin, approval)["released_at"] is None

        unavailable = False
        tick += timedelta(seconds=60)
        status, summary = reconcile_cli_in_process(monkeypatch, capsys, receiver)
        assert (status, summary["released"]) == (0, 1), "제어 복구 다음 대사가 같은 호출을 한 번 반환해야 합니다"
        assert summary["held"] == [] and summary["alerts"] == []
        assert observed == [(call_id, outage), (call_id, "200")]
        first = call_record(database.admin, approval)["released_at"]
        assert first == tick
        assert group_state(database.admin) == {"generation": 1, "fencing": False}
        tick += timedelta(seconds=60)
        status, summary = reconcile_cli_in_process(monkeypatch, capsys, receiver)
        assert (status, summary["released"]) == (0, 0)
        assert call_record(database.admin, approval)["released_at"] == first


def test_m1_reconcile_cli_alerts_for_stale_hold_without_auto_fence(
    launch, receiver, registration, activate, signers, egress, database, eventually, monkeypatch, capsys,
):
    with launch(phase_one_admission=False) as api:
        assert api.run(activate(receiver.config(registration)))
        _, approval = lost_call(api, receiver, egress, signers[0], eventually)
        receiver.control_mode = "pending"
        consumed = call_record(database.admin, approval)["consumed_at"]

        async def clock(_db):
            return now

        monkeypatch.setattr(model_egress, "current_time", clock)
        for age, seconds, expected in [(359.999, 359, (0, [])), (360, 360, (0, [])), (361, 361, (1, ["STALE_HOLD"]))]:
            now = consumed + timedelta(seconds=age)
            status, summary = reconcile_cli_in_process(monkeypatch, capsys, receiver)
            assert summary["released"] == 0 and len(summary["held"]) == 1
            held, = summary["held"]
            assert (held["callId"], held["attempt"], held["receiver"]) == (
                str(approval.call_id), approval.attempt, "pending",
            )
            assert held["ageSeconds"] == seconds
            assert (status, summary["alerts"]) == expected
            assert call_record(database.admin, approval)["released_at"] is None
            assert group_state(database.admin) == {"generation": 1, "fencing": False}


def hold_unreceived(api, receiver, egress, signer, database, monkeypatch):
    job = submit(api, signer)["jobId"]
    store = api.app.state.jobs
    approval = api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]

    async def lost_before_send(pool, remote, call):
        return None

    with monkeypatch.context() as patch:
        patch.setattr(model_egress, "_send_model", lost_before_send)
        assert egress_request(egress, approval).status_code == 204
    assert api.client.post(f"/v1/analyses/{job}/cancel", headers=signer.headers()).status_code == 204
    database.admin.execute(
        "UPDATE broker.model_call SET consumed_at = consumed_at - interval '2 seconds' "
        "WHERE call_id = %s AND attempt = %s", (approval.call_id, approval.attempt),
    )
    row = call_record(database.admin, approval)
    assert row["state"] == "UNCERTAIN" and row["released_at"] is None
    assert not any(entry["key"][1] == str(approval.call_id) for entry in receiver.accepted)
    return approval


def test_unknown_hold_rotates_generation_automatically(
    launch, receiver, registration_files, signers, egress, database, monkeypatch, capsys,
):
    from conftest import classification, need
    from test_host_protocol1 import current_headers, run_host
    from test_workflow import activate_workflow, hosted, submit as submit_workflow

    signer, workflow_signer = signers
    with run_host() as host:
        registration = hosted(registration_files, workflow_signer, host, "tc")
        config = receiver.config(registration, shared=True)
        config["profiles"]["b-classification"].update(input_tokens=20_000, context_tokens=24_000)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)
            store = api.app.state.jobs
            first = submit(api, signer)["jobId"]
            assert api.run(run_job(store, egress))["id"] == first
            approval = hold_unreceived(api, receiver, egress, signer, database, monkeypatch)
            consumed = call_record(database.admin, approval)["consumed_at"]
            now = consumed + timedelta(seconds=240, microseconds=-1)

            async def clock(_db):
                return now

            with monkeypatch.context() as patch:
                patch.setattr(model_egress, "current_time", clock)
                status, early = reconcile_cli_in_process(
                    patch, capsys, receiver, fence_unknown_after=240, sender_keys="a.1,a.2,b.1,b.2",
                )
                assert (status, early["fence"], early["released"]) == (0, "TOO_EARLY", 0)
                assert [(row["callId"], row["ageSeconds"], row["receiver"]) for row in early["held"]] == [
                    (str(approval.call_id), 239, "unknown"),
                ]
                assert group_state(database.admin) == {"generation": 1, "fencing": False}
                assert call_record(database.admin, approval)["released_at"] is None
                now = consumed + timedelta(seconds=240)
                status, summary = reconcile_cli_in_process(
                    patch, capsys, receiver, fence_unknown_after=240, sender_keys="a.1,a.2,b.1,b.2",
                )
                assert (status, summary["fence"], summary["generation"], summary["fencing"]) == (0, "COMPLETED", 2, False)
                assert summary["held"] == [] and summary["released"] == 1
            record = call_record(database.admin, approval)
            assert record["released_at"] is not None and record["receipt"]["body"]["state"] == "not_started"
            assert reconcile(egress, receiver)["released"] == 0
            assert call_record(database.admin, approval)["released_at"] == record["released_at"]

            question = "안녕하세요"
            receiver.structured = lambda _: classification(need(question, "GENERAL_HELP", [], action="HELP"))
            next_job = submit_workflow(api, workflow_signer, {"query": question}, [])["jobId"]
            api.run(run_job(store, egress), timeout=30)
            view = api.client.get(
                f"/v1/analyses/{next_job}", headers=current_headers(workflow_signer, "reader", []),
            ).json()
            assert view["jobStatus"] == "SUCCEEDED"
            assert receiver.accepted[-1]["endpoint"] == "b" and receiver.accepted[-1]["generation"] == 2


def test_pending_hold_never_triggers_fence(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    signer = signers[0]
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        first = submit(api, signer)["jobId"]
        assert api.run(run_job(store, egress))["id"] == first
        _, approval = lost_call(api, receiver, egress, signer, eventually)
        database.admin.execute(
            "UPDATE broker.model_call SET consumed_at = consumed_at - interval '2 seconds' "
            "WHERE call_id = %s AND attempt = %s", (approval.call_id, approval.attempt),
        )
        receiver.control_mode = "pending"
        result = reconcile_command(receiver, fence_unknown_after=1)
        assert result.returncode == 0, result.stderr
        summary = json.loads(result.stdout)
        assert summary["fence"] == "WAITING_PENDING" and summary["held"][0]["receiver"] == "pending"
        assert group_state(database.admin) == {"generation": 1, "fencing": False}
        assert call_record(database.admin, approval)["released_at"] is None


@pytest.mark.parametrize("successful_call", [True, False], ids=["missing-key", "no-success"])
def test_auto_fence_stops_without_next_generation_or_success(
    successful_call, launch, receiver, registration, activate, signers, egress, database, monkeypatch,
):
    signer = signers[0]
    with launch(phase_one_admission=False) as api:
        assert api.run(activate(receiver.config(registration, shared=True)))
        if successful_call:
            first = submit(api, signer)["jobId"]
            assert api.run(run_job(api.app.state.jobs, egress))["id"] == first
        approval = hold_unreceived(api, receiver, egress, signer, database, monkeypatch)
        sender_keys = "a.1,a.2,b.1" if successful_call else "a.1,a.2,b.1,b.2"
        result = reconcile_command(receiver, fence_unknown_after=1, sender_keys=sender_keys)
        assert result.returncode == 1, result.stderr
        summary = json.loads(result.stdout)
        assert summary["fence"] == ("NEXT_GENERATION_MISSING" if successful_call else "NO_SUCCESS_IN_GENERATION")
        assert summary["alerts"] == ["FENCE_STOPPED"]
        assert group_state(database.admin) == {"generation": 1, "fencing": False}
        assert call_record(database.admin, approval)["released_at"] is None


@pytest.mark.parametrize("interruption", ["receiver-error", "unrecorded", "stale-observation"])
def test_interrupted_fence_is_resumed_by_next_reconcile(
    interruption, launch, receiver, registration, activate, signers, egress, database, eventually, monkeypatch, capsys,
):
    signer = signers[0]
    with launch(phase_one_admission=False) as api, ThreadPoolExecutor(max_workers=1) as threads:
        assert api.run(activate(receiver.config(registration)))
        if interruption == "receiver-error":
            _, approval = lost_call(api, receiver, egress, signer, eventually)
        else:
            approval = hold_unreceived(api, receiver, egress, signer, database, monkeypatch)
        receiver.control_mode = "server_error"
        assert fence(egress, receiver) == "INCOMPLETE"
        old_state = group_state(database.admin)
        assert old_state == {"generation": 1, "fencing": True}
        assert call_record(database.admin, approval)["released_at"] is None
        observed = database.admin.execute("SELECT clock_timestamp() AS now").fetchone()["now"]

        async def clock(_db):
            return observed

        if interruption == "receiver-error":
            with monkeypatch.context() as patch:
                patch.setattr(model_egress, "current_time", clock)
                status, summary = reconcile_cli_in_process(patch, capsys, receiver, sender_keys="a.1,a.2")
            assert (status, summary["released"], summary["fencing"]) == (1, 0, True)
            assert "FENCING_ACTIVE" in summary["alerts"]
            assert summary["held"][0]["callId"] == str(approval.call_id)
            assert call_record(database.admin, approval)["released_at"] is None

        receiver.control_mode = "valid"
        if interruption == "unrecorded":
            deleted = database.admin.execute("DELETE FROM broker.model_fence WHERE group_id = 'gpu-a'")
            assert deleted.rowcount == 1
            assert reconcile(egress, receiver)["held"][0]["receiver"] == "fence_unrecorded"
        if interruption == "stale-observation":
            assert fence(egress, receiver) == "COMPLETED"
            submit(api, signer)
            store = api.app.state.jobs
            new = api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]
            assert new.generation == 2
            receiver.running.clear()
            receiver.execute_gate.clear()
            pending = threads.submit(egress_request, egress, new)
            try:
                eventually(receiver.running.is_set)
                assert call_record(database.admin, new)["state"] == "CONSUMED"
                assert fence(egress, receiver, expected=(old_state["generation"], old_state["fencing"])) == "NOTHING_TO_DO"
                assert call_record(database.admin, new)["state"] == "CONSUMED"
            finally:
                receiver.execute_gate.set()
                assert pending.result(timeout=8).status_code == 204
            assert call_record(database.admin, new)["state"] == "COMPLETED"
        else:
            observed += timedelta(seconds=60)
            with monkeypatch.context() as patch:
                patch.setattr(model_egress, "current_time", clock)
                status, summary = reconcile_cli_in_process(patch, capsys, receiver, sender_keys="a.1,a.2")
            assert (status, summary["fence"], summary["alerts"], summary["held"]) == (0, "COMPLETED", [], [])
        released = call_record(database.admin, approval)["released_at"]
        assert released is not None
        assert reconcile(egress, receiver)["released"] == 0
        assert call_record(database.admin, approval)["released_at"] == released
        assert group_state(database.admin) == {"generation": 2, "fencing": False}


def test_interrupted_fence_alerts_when_next_generation_is_missing(
    launch, receiver, registration, activate, signers, egress, database, eventually,
):
    with launch(phase_one_admission=False) as api:
        assert api.run(activate(receiver.config(registration)))
        _, approval = lost_call(api, receiver, egress, signers[0], eventually)
        receiver.control_mode = "server_error"
        assert fence(egress, receiver) == "INCOMPLETE"
        assert group_state(database.admin) == {"generation": 1, "fencing": True}
        receiver.control_mode = "valid"
        result = reconcile_command(receiver, fence_unknown_after=1, sender_keys="a.1")
        assert result.returncode == 1, result.stderr
        summary = json.loads(result.stdout)
        assert summary["fencing"] is True and "FENCING_ACTIVE" in summary["alerts"]
        assert summary["fence"] == "NEXT_GENERATION_MISSING"
        assert call_record(database.admin, approval)["released_at"] is not None


def test_receiver_clock_skew_releases_by_direction(
    launch, receiver, registration, activate, signers, egress, database,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        receiver.clock_offset_seconds = -10
        submit(api, signers[0])
        behind = api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]
        assert egress_request(egress, behind).status_code == 204
        row = call_record(database.admin, behind)
        assert row["state"] == "COMPLETED" and row["released_at"] is not None
        assert proof_time(row["receipt"]["body"]["received_at"]) < row["consumed_at"] - model_egress.CLOCK_SKEW

        receiver.clock_offset_seconds = 10
        submit(api, signers[0])
        ahead = api.run(next_step(store, execution(api.run(claim_job(store, uuid4())))))["approval"]
        assert egress_request(egress, ahead).status_code == 204
        assert call_record(database.admin, ahead)["state"] == "UNCERTAIN"
        summary = reconcile(egress, receiver)
        assert [(held["receiver"], held["reason"]) for held in summary["held"]] == [("rejected", "PROOF_INVALID")]
        observed = proof_time(receiver.completed["gpu-a", str(ahead.call_id), 1]["observed_at"])
        sleep(max(0.0, (observed - model_egress.CLOCK_SKEW - datetime.now(UTC)).total_seconds()) + 0.5)
        assert reconcile(egress, receiver)["released"] == 1
        assert call_record(database.admin, ahead)["released_at"] is not None
        assert group_state(database.admin) == {"generation": 1, "fencing": False}
