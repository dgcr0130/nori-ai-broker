import asyncio
import hashlib
import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import pytest

from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.model_contract import fingerprint
from nori_ai_broker.scheduler import enqueue_system_call, queue_stage, record_local_stage
from nori_ai_broker.worker import claim_job, claim_system_call, resume_job
from nori_ai_broker.workflow import build_graph, next_step

from classification_support import verdict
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


# 되돌림 대상 WP-B(4077a93)의 운영 판본 파서 원문입니다. CI 시험 이미지에는 git이 없으므로
# 고정 사본을 쓰고, git blob ID로 4077a93과 같은 바이트인지 확인합니다.
ROLLBACK_PARSER = Path(__file__).resolve().parents[1] / "fixtures" / "rollback-4077a93"
ROLLBACK_BLOBS = {
    "model_contract.py": "2741992424fcd4eaab5744455985fce0d8368fa0",
    "json_codec.py": "ab2eabcdb7b2fdc48fa1de1372b7a24b2b159d45",
}


def wp_b_validation(configs, tmp_path):
    root = Path(os.getenv("NORI_BROKER_ROLLBACK_TMP", str(tmp_path)))
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as isolated:
        package = Path(isolated) / "nori_ai_broker"
        package.mkdir()
        (package / "__init__.py").touch()
        for name, blob in ROLLBACK_BLOBS.items():
            content = (ROLLBACK_PARSER / name).read_bytes()
            assert hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest() == blob, (
                f"{name} 고정 사본이 4077a93 원문과 다릅니다"
            )
            (package / name).write_bytes(content)
        checked = subprocess.run(
            [sys.executable, "-I", "-c", """
import json
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from pydantic import ValidationError
from nori_ai_broker import model_contract
assert Path(model_contract.__file__).resolve().parent == Path(sys.argv[1], "nori_ai_broker").resolve()

results = {}
for name, config in json.load(sys.stdin).items():
    try:
        model_contract.RuntimeConfig.model_validate(config)
    except ValidationError as failure:
        results[name] = [error["type"] for error in failure.errors()]
    else:
        results[name] = []
print(json.dumps(results))
""", isolated],
            input=json.dumps(configs), text=True, encoding="utf-8",
            env={name: os.environ[name] for name in ("SystemRoot", "WINDIR") if name in os.environ},
            capture_output=True, cwd=isolated, timeout=20,
        )
        assert checked.returncode == 0, "격리한 WP-B 운영 판본 파서를 실행하지 못했습니다"
        return json.loads(checked.stdout)


def incompatible_live_references(db):
    return db.execute("""
        WITH incompatible AS (
            SELECT revision FROM broker.runtime_revision
            WHERE EXISTS (
                SELECT 1 FROM jsonb_each(config->'systems')
                WHERE value ?| ARRAY['reserved_running', 'reserved_waiting']
            )
        )
        SELECT
            (SELECT count(*) FROM broker.admission_gate g
             JOIN incompatible r ON r.revision = g.runtime_revision) AS gate,
            (SELECT count(*) FROM broker.job j JOIN incompatible r ON r.revision = j.runtime_revision
             WHERE j.status IN ('QUEUED', 'RUNNING')) AS jobs,
            (SELECT count(*) FROM broker.model_call c JOIN incompatible r USING (revision)
             LEFT JOIN broker.job j ON j.id = c.job_id
             WHERE (c.reserved_at IS NOT NULL AND c.released_at IS NULL)
                OR (c.state IN ('PENDING', 'NOT_SENT') AND c.deadline > clock_timestamp()
                    AND (j.status IN ('QUEUED', 'RUNNING')
                         OR (c.job_id IS NULL AND (c.state = 'PENDING' OR c.error IS NULL)))
                    AND NOT EXISTS (SELECT 1 FROM broker.model_call n
                                    WHERE n.call_id = c.call_id AND n.attempt > c.attempt))) AS calls,
            (SELECT count(*) FROM broker.rag_index i JOIN incompatible r ON r.revision = i.runtime_revision
             WHERE i.status = 'PENDING') AS indexes,
            (SELECT count(*) FROM broker.rag_runtime_switch s JOIN incompatible r USING (revision)
             JOIN broker.admission_gate g ON g.runtime_revision = s.prior_revision) AS switches
    """).fetchone()


def test_rollback_runtime_leaves_no_unsupported_live_references(
    launch, receiver, registration_files, signers, egress, database, tmp_path,
):
    from nori_ai_broker.db import open_pool
    from nori_ai_broker.knowledge.index import stage_reindex
    from rag_support import KEY, approved_runtime, markdown, process_ingest, registration_for, stage_file
    from test_host_protocol1 import run_host
    from test_model_egress_fencing import call_record, egress_request, reconcile
    from test_model_routing import run_job
    from test_workflow import activate_workflow, submit as submit_query

    a, b = signers
    db = database.admin
    with run_host() as host:
        registration = registration_for(registration_files, a, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            store = api.app.state.jobs
            default = approved_runtime(receiver, registration)
            for profile in default["profiles"].values():
                # 이전 판은 지시문 토큰 수를 모르므로, 그 값이 없는 설정으로 되돌릴 수 있어야 합니다.
                if profile.pop("instruction_tokens", None):
                    # 그 값이 없으면 지시문을 바이트 수로 세므로 입력 한도에 그만큼 잡습니다.
                    profile.update(input_tokens=40_000, context_tokens=44_000)
            explicit = deepcopy(default)
            explicit["revision"] += "-zero"
            explicit["systems"][a.system].update(reserved_running=0, reserved_waiting=0)
            nonzero = deepcopy(default)
            nonzero["revision"] += "-reserved"
            nonzero["systems"][a.system].update(reserved_running=1, reserved_waiting=1)
            switch = deepcopy(nonzero)
            switch["revision"] += "-switch"
            for role in ("query_embedding", "ingest_embedding"):
                switch["profiles"][f"a-{role}"]["embedding"].update(weights="e" * 64, pooling="mean")

            assert api.run(activate_workflow(receiver, registration, config=default))
            published = api.run(stage_file(tmp_path, a.system, KEY, markdown()))
            api.run(process_ingest(api, egress))
            assert db.execute("SELECT status FROM broker.rag_index WHERE id = %s", (published,)).fetchone() == {
                "status": "ACTIVE",
            }
            for config in (explicit, nonzero, switch):
                assert api.run(activate_workflow(receiver, registration, config=config))

            async def stage_candidate():
                async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
                    return await stage_reindex(pool, a.system, switch["revision"])

            index = api.run(stage_candidate())
            revisions = (default, explicit, nonzero, switch)
            historical = db.execute(
                "SELECT revision, config, fingerprint, evidence FROM broker.runtime_revision ORDER BY revision",
            ).fetchall()
            assert {row["revision"]: row["fingerprint"] for row in historical} == {
                raw["revision"]: fingerprint(raw) for raw in revisions
            }
            assert {row["revision"]: row["evidence"] for row in historical} == {
                raw["revision"]: receiver.evidence(raw) for raw in revisions
            }
            configs = {row["revision"]: row["config"] for row in historical}
            errors = wp_b_validation(configs, tmp_path)
            assert errors == {
                default["revision"]: [], explicit["revision"]: [],
                nonzero["revision"]: ["extra_forbidden", "extra_forbidden"],
                switch["revision"]: ["extra_forbidden", "extra_forbidden"],
            }

            job = submit(api, b)["jobId"]
            claimed = api.run(claim_job(store, uuid4()))
            assert claimed["id"] == job and claimed["runtime_revision"] == nonzero["revision"]
            approval = api.run(next_step(store, execution(claimed)))["approval"]
            receiver.drop_response = True
            try:
                assert egress_request(egress, approval).status_code == 204
            finally:
                receiver.drop_response = False
            held = call_record(db, approval)
            assert held["state"] == "UNCERTAIN"
            queued = api.run(enqueue_system_call(store, b.system, "preparation", {"text": "롤백 전 준비 호출"}))
            assert incompatible_live_references(db) == {"gate": 1, "jobs": 1, "calls": 2, "indexes": 1, "switches": 1}

            # 접수 재개 전에는 활성 포인터와 그 판본을 고정한 소비자를 따로 점검합니다.
            assert api.run(activate_workflow(receiver, registration, config=default))
            remaining = incompatible_live_references(db)
            assert remaining == {"gate": 0, "jobs": 1, "calls": 2, "indexes": 1, "switches": 0}
            pinned = db.execute("""
                SELECT DISTINCT r.revision, r.config FROM broker.runtime_revision r
                JOIN broker.job j ON j.runtime_revision = r.revision WHERE j.id = %s
            """, (job,)).fetchone()
            assert wp_b_validation({pinned["revision"]: pinned["config"]}, tmp_path) == {
                nonzero["revision"]: ["extra_forbidden", "extra_forbidden"],
            }

            assert api.client.post(f"/v1/analyses/{job}/cancel", headers=b.headers()).status_code == 204
            assert call_record(db, approval)["released_at"] is None
            assert reconcile(egress, receiver, group=held["group_id"])["released"] == 1
            api.run(process_ingest(api, egress))
            assert db.execute("SELECT status FROM broker.rag_index WHERE id = %s", (index,)).fetchone() == {
                "status": "FAILED",
            }
            assert db.execute("SELECT active_index FROM broker.rag_state WHERE system_id = %s", (a.system,)).fetchone() == {
                "active_index": published,
            }
            assert db.execute("SELECT state FROM broker.model_call WHERE call_id = %s", (queued,)).fetchone() == {
                "state": "COMPLETED",
            }
            assert incompatible_live_references(db) == dict.fromkeys(remaining, 0)
            assert db.execute(
                "SELECT revision, config, fingerprint, evidence FROM broker.runtime_revision ORDER BY revision",
            ).fetchall() == historical
            assert db.execute("SELECT status FROM broker.job WHERE id = %s", (job,)).fetchone() == {
                "status": "CANCELLED",
            }
            active = db.execute("""
                SELECT r.revision, r.config FROM broker.runtime_revision r
                JOIN broker.admission_gate g ON r.revision = g.runtime_revision
            """).fetchone()
            assert wp_b_validation({active["revision"]: active["config"]}, tmp_path) == {default["revision"]: []}
            question = "안녕하세요"
            receiver.structured = lambda payload: verdict(payload, GENERAL_HELP=())
            accepted = submit_query(api, a, {"query": question}, [])["jobId"]
            assert str(api.run(run_job(store, egress))["id"]) == accepted
            assert db.execute("SELECT status FROM broker.job WHERE id = %s", (accepted,)).fetchone() == {
                "status": "SUCCEEDED",
            }
            assert db.execute(
                "SELECT revision, state FROM broker.model_call WHERE job_id = %s", (accepted,),
            ).fetchone() == {"revision": default["revision"], "state": "COMPLETED"}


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
