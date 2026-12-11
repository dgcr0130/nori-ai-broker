import asyncio
import os
import subprocess
import sys
from time import monotonic
from uuid import uuid4

import pytest

from nori_ai_broker.jobs import CommitResult, Outcome
from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.scheduler import enqueue_system_call
from nori_ai_broker.worker import claim_job, resume_job
from nori_ai_broker.workflow import build_graph, confirm_dispatch, next_step

from test_job_capacity import execution, submit
from test_model_routing import run_job

pytestmark = pytest.mark.postgres


def expire_lease(db, job):
    db.execute("UPDATE broker.job SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s", (job,))


@pytest.mark.parametrize(
    "initial, ready, fails",
    [(7, "both", False), (7, "both", True), (7, "system", False), (7, "job", False), (8, "both", False)],
    ids=["7-plus-2-complete", "7-plus-2-exception", "7-plus-1-system", "7-plus-1-job", "8-plus-0"],
)
def test_worker_never_claims_ninth_task(
    initial, ready, fails, launch, receiver, registration, activate, signers, egress, database, tmp_path, monkeypatch,
):
    from nori_ai_broker import worker

    with launch(phase_one_admission=False) as api:
        a, b = signers
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, n=12, group_limit=12)))
        held_jobs = [submit(api, a, f"held-{i}")["jobId"] for i in range(initial)]
        monkeypatch.setenv("NORI_BROKER_DATABASE_URL", database.app)
        monkeypatch.delenv("NORI_BROKER_DATABASE_URL_FILE", raising=False)
        monkeypatch.delenv("NORI_BROKER_REGISTRATION_FILE", raising=False)
        monkeypatch.setattr(worker, "_egress_settings", lambda: (egress.url, egress.credential))
        monkeypatch.setattr(api.loop, "add_signal_handler", lambda *_: None)
        monkeypatch.setattr(worker, "POLL_SECONDS", 0.02)

        async def exercise():
            running = set()
            started = set()
            high_water = 0
            release = {job: asyncio.Event() for job in held_jobs}
            tick = asyncio.Queue()
            expire = worker.JobStore.expire_jobs
            original_claim_system = worker.claim_system_call
            original_claim_job = worker.claim_job
            paused = asyncio.Event()
            paused.set()

            async def pulse(self):
                await expire(self)
                tick.put_nowait(None)
                await paused.wait()

            async def hold(key):
                nonlocal high_water
                started.add(key)
                running.add(key)
                high_water = max(high_water, len(running))
                try:
                    await release[key].wait()
                    if fails and key == held_jobs[0]:
                        raise RuntimeError("시험 실행 예외")
                finally:
                    running.remove(key)

            async def hold_job(_store, _graph, job):
                await hold(job["id"])

            async def hold_system(_store, _client, selected):
                await hold(selected[0].call_id)

            probing = []

            async def claim_system(*args):
                probing.append("system")
                return await original_claim_system(*args)

            async def claim_job(*args):
                probing.append("job")
                return await original_claim_job(*args)

            async def wait_for_state(predicate):
                async with asyncio.timeout(5):
                    while not predicate():
                        await asyncio.sleep(0.01)

            async def next_tick():
                while not tick.empty():
                    tick.get_nowait()
                await asyncio.wait_for(tick.get(), 5)

            monkeypatch.setattr(worker.JobStore, "expire_jobs", pulse)
            monkeypatch.setattr(worker, "resume_job", hold_job)
            monkeypatch.setattr(worker, "_run_system_call", hold_system)
            monkeypatch.setattr(worker, "claim_system_call", claim_system)
            monkeypatch.setattr(worker, "claim_job", claim_job)
            task = asyncio.create_task(worker.run(tmp_path / "health"))
            try:
                await wait_for_state(lambda: set(held_jobs) <= started)
                paused.clear()
                await next_tick()
                next_job = (
                    await asyncio.to_thread(lambda: submit(api, a, "next")["jobId"])
                    if ready != "system" else None
                )
                system_call = (
                    await enqueue_system_call(store, b.system, "preparation", {"text": "준비"})
                    if ready != "job" else None
                )
                new_tasks = {key for key in (next_job, system_call) if key is not None}
                release.update({key: asyncio.Event() for key in new_tasks})
                probing.clear()
                paused.set()
                await next_tick()
                assert high_water == 8
                if initial == 8:
                    assert probing == []
                    assert not started & new_tasks
                    assert database.admin.execute(
                        "SELECT state FROM broker.model_call WHERE call_id = %s", (system_call,),
                    ).fetchone() == {"state": "PENDING"}
                elif ready == "both":
                    assert started & new_tasks == {system_call}
                    assert database.admin.execute(
                        "SELECT state, ownership FROM broker.model_call WHERE call_id = %s", (system_call,),
                    ).fetchone() == {"state": "RESERVED", "ownership": 1}
                else:
                    assert started & new_tasks == new_tasks
                if next_job is not None and ready == "both":
                    assert database.admin.execute(
                        "SELECT attempt, worker_id FROM broker.job WHERE id = %s", (next_job,),
                    ).fetchone() == {"attempt": 0, "worker_id": None}

                release[held_jobs[0]].set()
                if initial == 8:
                    await wait_for_state(lambda: system_call in started)
                    assert next_job not in started
                    release[held_jobs[1]].set()
                await wait_for_state(lambda: new_tasks <= started)
                assert high_water == 8
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        api.run(exercise(), timeout=25)


def test_worker_refresh_does_not_block_open_system_jobs(
    launch, registration_files, receiver, signers, egress, tmp_path, monkeypatch, database,
):
    from nori_ai_broker import contracts, worker
    from test_host_protocol1 import PERMISSIONS, activate, register, run_host
    from test_workflow import submit as submit_query

    a, b = signers
    with run_host() as first, run_host() as second:
        registration = register(registration_files, {
            a.system: (first, "value:string", 8), b.system: (second, "value:string", 8),
        })
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate(registration, receiver))
            def queue(signer):
                return submit_query(api, signer, {"query": "상태 조회"}, PERMISSIONS)["jobId"]

            pending = queue(a)
            token = tmp_path / "worker-egress"
            token.write_text(egress.credential, encoding="utf-8")
            monkeypatch.setenv("NORI_BROKER_DATABASE_URL", database.app)
            monkeypatch.delenv("NORI_BROKER_DATABASE_URL_FILE", raising=False)
            monkeypatch.setenv("NORI_BROKER_EGRESS_URL", egress.url)
            monkeypatch.setenv("NORI_BROKER_EGRESS_TOKEN_FILE", str(token))
            monkeypatch.setenv("NORI_BROKER_REGISTRATION_FILE", str(registration_files[0]))
            monkeypatch.setattr(api.loop, "add_signal_handler", lambda *_: None)
            assert contracts.CONTRACT_REFRESH_SECONDS == 30
            period = 0.6
            monkeypatch.setattr(contracts, "CONTRACT_REFRESH_SECONDS", period)
            if hasattr(worker, "CONTRACT_REFRESH_SECONDS"):
                monkeypatch.setattr(worker, "CONTRACT_REFRESH_SECONDS", period)
            monkeypatch.setattr(worker, "POLL_SECONDS", 0.02)
            fetch = contracts.fetch_contract

            async def exercise():
                first_get = asyncio.Event()
                retry_get = asyncio.Event()
                job_started = asyncio.Event()
                cancelled = asyncio.Event()
                release = asyncio.Event()
                starts = {a.system: [], b.system: []}
                resumed = []

                async def gated_fetch(http, system):
                    times = starts[system.system_id]
                    times.append(monotonic())
                    if system.system_id == b.system:
                        return await fetch(http, system)
                    if len(times) == 1:
                        first_get.set()
                        await release.wait()
                        raise ValueError("CONTRACT_UNAVAILABLE")
                    retry_get.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()

                async def observe_start(_store, _graph, job):
                    resumed.append((str(job["id"]), job["owner_system"]))
                    if job["owner_system"] == b.system:
                        job_started.set()

                monkeypatch.setattr(contracts, "fetch_contract", gated_fetch)
                monkeypatch.setattr(worker, "resume_job", observe_start)
                task = asyncio.create_task(worker.run(tmp_path / "health"))
                try:
                    await asyncio.wait_for(first_get.wait(), 4)
                    await asyncio.sleep(period / 2)
                    before = database.admin.execute(
                        "SELECT status, attempt FROM broker.job WHERE id = %s", (pending,),
                    ).fetchone()
                    assert before == {"status": "QUEUED", "attempt": 0}
                    release.set()
                    await asyncio.wait_for(retry_get.wait(), 4)
                    accepted = await asyncio.to_thread(queue, b)
                    try:
                        await asyncio.wait_for(job_started.wait(), 1.5)
                    except TimeoutError:
                        pytest.fail("A 계약을 재조회하는 동안 B Job이 시작되지 않았습니다")
                    assert resumed == [(accepted, b.system)]
                    await asyncio.sleep(period + 0.05)
                    assert len(starts[a.system]) == 2 and len(starts[b.system]) == 1
                    assert starts[a.system][1] - starts[a.system][0] == pytest.approx(period, abs=0.2)
                finally:
                    release.set()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert cancelled.is_set()

            api.run(exercise(), timeout=20)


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
