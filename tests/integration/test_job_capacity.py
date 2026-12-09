import asyncio
from uuid import UUID, uuid4

import pytest

from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.scheduler import enqueue_system_call, queue_stage, record_local_stage
from nori_ai_broker.worker import claim_job, claim_system_call, resume_job
from nori_ai_broker.workflow import build_graph, next_step

pytestmark = pytest.mark.postgres


def submit(broker, signer, subject="actor", text="설비 상태"):
    result = broker.client.post("/v1/query", headers=signer.headers(subject=subject, job=True), json={"query": text})
    assert result.status_code == 202, result.text
    return {key: UUID(value) for key, value in result.json().items() if key.endswith("Id")}


def execution(job):
    return {"job_id": job["id"], "worker_id": job["worker_id"], "ownership": job["ownership"]}


def slot(db, job_id):
    return db.execute("SELECT slot FROM broker.reservation WHERE job_id = %s", (job_id,)).fetchone()["slot"]


def test_production_admission_requires_shared_valid_revision(launch, database, receive_config, signers):
    config, activate = receive_config
    with launch(phase_one_admission=False) as api:
        response = api.client.post("/v1/query", headers=signers[0].headers(job=True), json={"query": "상태"})
        assert response.status_code == 503
        assert response.json() == {"error": "INFERENCE_UNAVAILABLE"}
        assert not api.run(activate(config, {}))
        assert api.run(activate(config))
        submit(api, signers[0])
        assert database.admin.execute(
            "SELECT accepted FROM broker.runtime_change ORDER BY id",
        ).fetchall() == [{"accepted": False}, {"accepted": True}]


def test_pre_model_api_is_ready_without_admitting_even_with_an_active_revision(
    launch, database, receive_config, signers, monkeypatch,
):
    monkeypatch.setenv("NORI_BROKER_PRE_MODEL", "true")
    config, activate = receive_config
    with launch(phase_one_admission=False) as api:
        assert api.client.get("/health/ready").status_code == 200
        assert api.run(activate(config))
        for path in ("/v1/query", "/v1/analyses", f"/v1/conversations/{uuid4()}/messages"):
            response = api.client.post(path, headers=signers[0].headers(job=True), json={"query": "상태"})
            assert response.status_code == 503
            assert response.json() == {"error": "INFERENCE_UNAVAILABLE"}
        assert database.admin.execute("SELECT count(*) AS total FROM broker.job").fetchone()["total"] == 0


@pytest.fixture
def receive_config(receiver, registration, activate):
    return receiver.config(registration), activate


def test_four_a_jobs_reserve_one_and_b_starts_while_a_is_running(
    launch, database, receiver, registration, activate, signers, egress, eventually,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        config = receiver.config(registration, n=4, q=3)
        assert api.run(activate(config))
        jobs = [submit(api, signers[0], f"user-{i}")["jobId"] for i in range(4)]
        assert [slot(database.admin, job) for job in jobs] == ["RUNNING", "WAITING", "WAITING", "WAITING"]
        b = submit(api, signers[1])["jobId"]
        assert slot(database.admin, b) == "RUNNING"
        receiver.execute_gate.clear()

        async def work():
            async with http_client() as client:
                graph = build_graph(store, EgressClient(egress.url, egress.credential, client))
                a = await claim_job(store, uuid4())
                b_job = await claim_job(store, uuid4())
                assert (a["id"], b_job["id"]) == (jobs[0], b)
                await asyncio.gather(resume_job(store, graph, a), resume_job(store, graph, b_job))

        future = asyncio.run_coroutine_threadsafe(work(), api.loop)
        try:
            eventually(lambda: len(receiver.accepted) == 2)
            assert {entry["endpoint"] for entry in receiver.accepted} == {"a", "b"}
            assert receiver.active == {"gpu-a": 1, "gpu-b": 1}
            assert database.admin.execute(
                "SELECT count(*) AS count FROM broker.job_event WHERE type = 'job.started'",
            ).fetchone()["count"] == 2
        finally:
            receiver.execute_gate.set()
            future.result(timeout=8)
        assert [slot(database.admin, job) for job in jobs[1:]] == ["WAITING", "WAITING", "WAITING"]


def test_conversation_head_cancellation_and_started_event(launch, database, receiver, registration, activate, signers):
    signer = signers[0]
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, n=2, q=2, group_limit=2)))
        first = submit(api, signer)
        path = f"/v1/conversations/{first['conversationId']}/messages"
        reply = api.client.post(path, headers=signer.headers(job=True), json={"query": "연속 질문"})
        assert reply.status_code == 202
        followup = UUID(reply.json()["jobId"])
        assert slot(database.admin, followup) == "WAITING"
        independent = submit(api, signer)["jobId"]
        assert slot(database.admin, independent) == "RUNNING"
        assert api.run(claim_job(store, uuid4()))["id"] == first["jobId"]
        assert api.run(claim_job(store, uuid4()))["id"] == independent
        assert api.run(claim_job(store, uuid4())) is None
        assert api.client.post(f"/v1/analyses/{first['jobId']}/cancel", headers=signer.headers()).status_code == 204
        next_job = api.run(claim_job(store, uuid4()))
        assert next_job["id"] == followup
        assert slot(database.admin, followup) == "RUNNING"
        assert database.admin.execute(
            "SELECT type FROM broker.job_event WHERE job_id = %s ORDER BY seq", (followup,),
        ).fetchall() == [{"type": "job.queued"}, {"type": "job.started"}]


@pytest.mark.parametrize("waiting", [0, 1])
def test_mixed_branch_holds_one_job_slot_then_exchanges_or_fails(
    waiting, launch, database, receiver, registration, activate, signers, egress,
):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        config = receiver.config(registration, n=1, q=waiting)
        config["systems"]["system-a"]["call_budget"] = 2
        assert api.run(activate(config))
        a = submit(api, signers[0])["jobId"]
        b = submit(api, signers[1])["jobId"] if waiting else None
        owner = api.run(claim_job(store, uuid4()))
        identity = (a, owner["worker_id"], owner["ownership"])

        async def classify():
            async with http_client() as http:
                graph = build_graph(store, EgressClient(egress.url, egress.credential, http))
                result = await graph.ainvoke(execution(owner))
                return result["continue_execution"]

        assert api.run(classify())
        assert api.run(enqueue_system_call(store, "system-a", "preparation", {"text": "준비"}))
        assert api.run(claim_system_call(store))
        assert api.run(queue_stage(store, *identity, "source-read", "local", {"query": "상태"}))
        assert api.run(queue_stage(store, *identity, "write", "writing", {"text": "질문", "evidence": "근거"}))
        assert not api.run(queue_stage(store, *identity, "more", "writing", {"text": "예산 초과"}))
        assert api.run(next_step(store, execution(owner)))["approval"] is None
        assert slot(database.admin, a) == "RUNNING"
        assert api.run(record_local_stage(store, *identity, "source-read", {"state": "recorded"}))
        assert api.run(next_step(store, execution(owner)))["approval"] is None
        row = database.admin.execute("SELECT status, result, calls_used FROM broker.job WHERE id = %s", (a,)).fetchone()
        assert row["calls_used"] == 2
        if waiting:
            assert row["status"] == "RUNNING"
            assert slot(database.admin, a) == "WAITING"
            assert slot(database.admin, b) == "RUNNING"
        else:
            assert row["status"] == "FAILED"
            assert row["result"]["errorCode"] == "LLM_UNAVAILABLE"
        assert database.admin.execute(
            "SELECT count(*) AS count FROM broker.job_event WHERE job_id = %s AND type = 'job.started'", (a,),
        ).fetchone()["count"] == 1


def test_queue_and_whole_lifetime_expiration(launch, database, receiver, registration, activate, signers):
    with launch(phase_one_admission=False) as api:
        store = api.app.state.jobs
        assert api.run(activate(receiver.config(registration, n=1, q=2)))
        first = submit(api, signers[0])["jobId"]
        second = submit(api, signers[0])["jobId"]
        assert api.run(claim_job(store, uuid4()))["id"] == first
        database.admin.execute("""
            UPDATE broker.job SET created_at = clock_timestamp() - interval '61 seconds',
                starts_by = clock_timestamp() - interval '1 second'
            WHERE id = %s
            """, (second,),
        )
        database.admin.execute("""
            UPDATE broker.job SET created_at = clock_timestamp() - interval '181 seconds',
                starts_by = clock_timestamp() - interval '121 seconds',
                expires_at = clock_timestamp() - interval '1 second'
            WHERE id = %s
            """, (first,),
        )
        api.run(store.expire_jobs())
        rows = database.admin.execute(
            "SELECT status, result FROM broker.job ORDER BY created_at",
        ).fetchall()
        assert [(row["status"], row["result"]["errorCode"]) for row in rows] == [
            ("TIMED_OUT", None), ("FAILED", "QUEUE_TIMEOUT"),
        ]


def test_runnable_system_and_subject_rotate_across_workers(
    launch, receiver, registration, activate, signers, database, egress,
):
    from test_model_routing import run_job

    with launch(phase_one_admission=False) as first, launch(phase_one_admission=False) as second:
        config = receiver.config(registration, n=1, q=5, shared=True)
        assert first.run(activate(config))
        initial = submit(first, signers[0], "first")["jobId"]
        same = submit(first, signers[0], "first")["jobId"]
        other = submit(first, signers[0], "second")["jobId"]
        independent = submit(second, signers[1], "third")["jobId"]
        order = []
        for api in (first, second, first, second):
            order.append(api.run(run_job(api.app.state.jobs, egress))["id"])
        assert order == [initial, independent, other, same]
        assert len(receiver.accepted) == 4
        assert database.admin.execute(
            "SELECT count(*) AS count FROM broker.job_event WHERE type = 'job.started'",
        ).fetchone()["count"] == 4
