import asyncio
import os
import subprocess
import sys
from uuid import uuid4

import pytest

from nori_ai_broker.jobs import CommitResult, Outcome
from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.worker import claim_job, resume_job
from nori_ai_broker.workflow import build_graph, confirm_dispatch, next_step

from test_job_capacity import execution, submit
from test_model_routing import run_job

pytestmark = pytest.mark.postgres


def expire_lease(db, job):
    db.execute("UPDATE broker.job SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s", (job,))


def test_late_worker_approval_cannot_send_or_overwrite(
    launch, receiver, registration, activate, database, signers, egress, eventually,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        target = submit(api, signers[0])["jobId"]
        old = api.run(claim_job(store, uuid4()))
        selected = api.run(next_step(store, execution(old)))
        assert selected["approval"].attempt == 1

        hold = asyncio.Event()

        async def old_worker():
            await hold.wait()
            async with http_client() as client:
                return await client.post(
                    f"{egress.url}/internal/model/v1/dispatch", json=selected["approval"].wire(),
                    headers={"Authorization": f"Bearer {egress.credential}"},
                )

        previous = asyncio.run_coroutine_threadsafe(old_worker(), api.loop)
        try:
            expire_lease(database.admin, target)
            current = api.run(claim_job(store, uuid4()))
            assert current["attempt"] == 2 and current["ownership"] != old["ownership"]
            api.loop.call_soon_threadsafe(hold.set)
            assert previous.result(timeout=4).status_code == 409
            assert len(receiver.accepted) == 0

            async def advance():
                async with http_client() as client:
                    graph = build_graph(store, EgressClient(egress.url, egress.credential, client))
                    await resume_job(store, graph, current)

            api.run(advance())
            assert len(receiver.accepted) == 1 and receiver.accepted[0]["key"][2] == 2
            assert not api.run(confirm_dispatch(store, {**execution(old), **selected}))
            assert api.run(store.commit_outcome(
                target, old["attempt"], Outcome("FAILED", "FAILED", "WORKER_INTERRUPTED"),
                worker_id=old["worker_id"], ownership=old["ownership"],
            )) is CommitResult.STALE
            rows = database.admin.execute("SELECT attempt, state FROM broker.model_call ORDER BY attempt").fetchall()
            assert rows == [{"attempt": 1, "state": "NOT_SENT"}, {"attempt": 2, "state": "COMPLETED"}]
        finally:
            api.loop.call_soon_threadsafe(hold.set)
            previous.result(timeout=5)


def test_db_confirmed_stage_is_restored_without_graph_position_or_new_send(
    launch, receiver, registration, activate, database, signers, egress,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        target = submit(api, signers[0])["jobId"]
        claim = api.run(claim_job(store, uuid4()))

        async def persist_then_stop():
            async with http_client() as client:
                graph = build_graph(store, EgressClient(egress.url, egress.credential, client))
                return await graph.ainvoke(execution(claim))

        assert api.run(persist_then_stop())["continue_execution"]
        expire_lease(database.admin, target)
        assert api.run(run_job(store, egress))["id"] == target
        stored = database.admin.execute(
            "SELECT state, result FROM broker.job_stage WHERE job_id = %s", (target,),
        ).fetchone()
        assert stored == {"state": "CONFIRMED", "result": {"structured": {"decision": "confirmed"}}}
        assert len(receiver.accepted) == 1
        assert database.admin.execute(
            "SELECT count(*) AS count FROM broker.job_event WHERE job_id = %s AND type = 'job.started'", (target,),
        ).fetchone()["count"] == 1
        next_id = submit(api, signers[0])["jobId"]
        assert api.run(run_job(store, egress))["id"] == next_id
        assert len(receiver.accepted) == 2
        assert receiver.accepted[0]["key"] != receiver.accepted[1]["key"]


def test_forged_and_duplicate_dispatch_never_reach_receiver(
    launch, receiver, registration, activate, signers, egress, model_invocations,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration)))
        submit(api, signers[0])
        claim = api.run(claim_job(store, uuid4()))
        wire = api.run(next_step(store, execution(claim)))["approval"].wire()
        for patch in (
            {"digest": "0" * 64}, {"attempt": 2}, {"generation": 2},
            {"ownership": wire["ownership"] + 1}, {"call_id": str(uuid4())},
        ):
            response = egress.client.post(
                "/internal/model/v1/dispatch", json={**wire, **patch},
                headers={"Authorization": f"Bearer {egress.credential}"},
            )
            assert response.status_code == 409
        assert egress.client.post("/internal/model/v1/dispatch", json=wire).status_code == 403
        assert not model_invocations and not receiver.accepted
        for expected in (204, 409):
            response = egress.client.post(
                "/internal/model/v1/dispatch", json=wire,
                headers={"Authorization": f"Bearer {egress.credential}"},
            )
            assert response.status_code == expected
        assert len(model_invocations) == len(receiver.accepted) == 1
        assert str(model_invocations[0][0]) == receiver.accepted[0]["key"][1] == wire["call_id"]


def test_worker_command_runs_graph_via_private_egress(
    launch, receiver, registration, activate, signers, egress, database, tmp_path, eventually,
):
    credential_file = tmp_path / "worker-credential"
    credential_file.write_text(egress.credential, "utf-8")
    env = {
        **os.environ, "NORI_BROKER_DATABASE_URL": database.app, "NORI_BROKER_EGRESS_URL": egress.url,
        "NORI_BROKER_EGRESS_TOKEN_FILE": str(credential_file),
        "NORI_BROKER_WORKER_HEALTH_DIR": str(tmp_path / "health"),
    }
    env.pop("NORI_BROKER_DATABASE_URL_FILE", None)
    env.pop("NORI_BROKER_MODEL_SECRET_DIR", None)
    env.pop("NORI_BROKER_TEST_EGRESS_DSN", None)
    with launch(phase_one_admission=False) as api:
        assert api.run(activate(receiver.config(registration)))
        target = submit(api, signers[0])["jobId"]
        worker = subprocess.Popen(
            [sys.executable, "-m", "nori_ai_broker.worker"], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        def worker_ready():
            exit_code = worker.poll()
            if exit_code is not None:
                pytest.fail(f"워커가 Ready 전에 종료했습니다. 종료 코드 {exit_code}")
            return (tmp_path / "health" / "ready").exists()

        try:
            eventually(worker_ready, seconds=30)
            eventually(lambda: len(receiver.accepted) == 1, seconds=15)
            eventually(lambda: database.admin.execute(
                "SELECT status FROM broker.job WHERE id = %s", (target,),
            ).fetchone()["status"] == "FAILED", seconds=15)
            assert database.admin.execute(
                "SELECT state FROM broker.job_stage WHERE job_id = %s", (target,),
            ).fetchone()["state"] == "CONFIRMED"
        finally:
            worker.terminate()
            worker.wait(timeout=8)
