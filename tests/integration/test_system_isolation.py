import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
import json
import logging
from uuid import uuid4

import pytest

from conftest import HEADER_TOOLS, TC_TOOLS, Signer, classification, need, reset_test_database
from nori_ai_broker.authorization import Scope
from nori_ai_broker.jobs import CommitResult, Outcome
from nori_ai_broker.registration import RegistrationRevision
from nori_ai_broker.worker import claim_job
from test_host_protocol1 import current_headers, job_headers, run_host
from test_model_routing import run_job
from test_workflow import activate_workflow, hosted, runtime, submit

pytestmark = pytest.mark.postgres

QUESTION = "안녕하세요"
HELP = "등록된 정보의 조회, 용어 설명과 사용법을 질문할 수 있습니다."
T4 = "업무 시스템 연결을 확인할 수 없어 답변을 완료하지 못했습니다. 잠시 후 다시 질문해 주세요."
RIGHTS = ["DEMO_READ"]


def result(api, signer, job_id):
    response = api.client.get(f"/v1/analyses/{job_id}", headers=current_headers(signer, "reader", RIGHTS))
    return response.status_code, response.json()


def queue(api, signer):
    return submit(api, signer, {"query": QUESTION}, RIGHTS)["jobId"]


def seed_answer(api, signer):
    job_id = queue(api, signer)
    store = api.app.state.jobs
    job = api.run(claim_job(store, uuid4()))
    assert str(job["id"]) == job_id
    tool = "demo.comm.events"
    scope = Scope.for_resource(tool, "EQP", HEADER_TOOLS[tool])
    outcome = Outcome("SUCCEEDED", "SUCCESS", payload={"answer": {"text": "기존 답변"}},
                      source_dependencies={"hostScopes": [scope.stored()]})
    assert api.run(store.commit_outcome(job["id"], job["attempt"], outcome, worker_id=job["worker_id"],
                                        ownership=job["ownership"])) is CommitResult.COMMITTED
    assert "result" in result(api, signer, job_id)[1]
    return job_id


@pytest.fixture
def isolation(launch, registration_files, signers, receiver, database, egress, tmp_path, two_system_registration):
    a, b = signers
    receiver.structured = lambda _: classification(need(QUESTION, "GENERAL_HELP", [], action="HELP"))
    path, raw = registration_files
    original_raw = deepcopy(raw)

    def run(change=None):
        reset_test_database(database.admin)
        raw.clear()
        raw.update(deepcopy(original_raw))
        with run_host() as first, run_host() as second:
            hosted(registration_files, a, first, "header")
            initial = hosted(registration_files, b, second, "header")
            config = runtime(receiver, initial)
            with launch(revision=initial, phase_one_admission=False) as api:
                assert api.run(activate_workflow(receiver, initial, config=config))
                saved_a, saved_b = seed_answer(api, a), seed_answer(api, b)
                pending_a = queue(api, a)
                pending_b = queue(api, b) if change == "workflow" else None

            updated = initial
            if change == "workflow":
                workflow = tmp_path / "changed-header.yaml"
                workflow.write_bytes(Path(raw["systems"][b.system]["workflowFile"]).read_bytes() + b"\n")
                updated = two_system_registration(tmp_path, b_change=lambda entry: entry.update(workflowFile=str(workflow)))
                config = runtime(receiver, updated)
            elif change == "contract":
                second.publish_contract(b.system, HEADER_TOOLS, "OTHER_REVIEW")
            elif change == "fingerprint":
                updated = two_system_registration(tmp_path, b_change=lambda _entry: None)
                database.admin.execute(
                    "INSERT INTO broker.system_revision (system_id, revision, fingerprint) VALUES (%s, %s, %s)",
                    (b.system, updated.systems[b.system].revision, "0" * 64),
                )
            elif change == "entry":
                updated = two_system_registration(tmp_path, b_change=lambda entry: entry.pop("actorJwksFile"))
            elif change == "revoke":
                database.admin.execute("INSERT INTO broker.runtime_revocation (kind, value) VALUES ('system', %s)", (b.system,))

            with launch(revision=updated, phase_one_admission=False) as api:
                if change == "workflow":
                    assert api.run(activate_workflow(receiver, updated, config=config))
                a_read = result(api, a, saved_a)[1]
                b_read = result(api, b, saved_b)
                probe_b = api.client.post("/v1/query", headers=job_headers(b, "probe"), json={"query": QUESTION})
                for _ in range(4):
                    if api.run(run_job(api.app.state.jobs, egress)) is None:
                        break
                a_finished = result(api, a, pending_a)[1]
                assert api.client.post("/v1/query", headers=job_headers(a, "probe"),
                                       json={"query": QUESTION}).status_code == 202
                b_finished = result(api, b, pending_b)[1] if pending_b else None
                return (a_read.get("result"), a_finished.get("result")), (b_read, probe_b.status_code, b_finished)

    return run


def test_b_workflow_change_matches_control_for_a(isolation):
    control, _ = isolation()
    observed, (b_read, _, b_finished) = isolation("workflow")
    assert control[1]["payload"]["answer"]["text"] == HELP
    assert observed == control, (observed[0] is not None, observed[1])
    assert b_finished["result"]["status"] == "SOURCE_UNAVAILABLE"
    assert b_finished["result"]["payload"]["answer"]["text"] == T4
    assert "result" in b_read[1]


def _assert_only_b_closes(isolation, change, expected):
    control, _ = isolation()
    observed, (b_read, b_status, _) = isolation(change)
    assert observed == control
    assert b_status == expected
    if expected == 503:
        assert "result" in b_read[1]
    else:
        assert b_read[0] == 401


def test_b_contract_mismatch_closes_only_b(isolation):
    _assert_only_b_closes(isolation, "contract", 503)


def test_b_fingerprint_mismatch_untrusts_only_b(isolation):
    _assert_only_b_closes(isolation, "fingerprint", 401)


def test_b_entry_error_closes_only_b(isolation):
    _assert_only_b_closes(isolation, "entry", 401)


def test_b_revocation_keeps_a(isolation):
    control, _ = isolation()
    observed, (b_read, b_status, _) = isolation("revoke")
    assert observed == control
    assert b_status == 503 and b_read[1]["resultAccess"] == "DENIED"


def test_activation_ignores_runtime_registration_label(launch, registration, receiver):
    config = runtime(receiver, registration)
    config["registration_revision"] = "anything"
    with launch() as api:
        assert api.run(activate_workflow(receiver, registration, config=config))


def test_cutover_stale_jobs_finish_once_before_expiry_or_promotion(
    launch, registration, receiver, signers, database, monkeypatch,
):
    from nori_ai_broker import jobs, worker

    a, b = signers
    db = database.admin
    with launch(phase_one_admission=False) as api:
        config = receiver.config(registration, n=8, q=8, group_limit=4)
        assert api.run(activate_workflow(receiver, registration, config=config))
        sent, *stale = [queue(api, a) for _ in range(5)]
        stale.append(sent)
        current = [queue(api, b) for _ in range(2)]
        label = "legacy-cutover"
        db.execute("INSERT INTO broker.system_revision (system_id, revision, fingerprint) VALUES (%s,%s,%s)",
                   (a.system, label, "0" * 64))
        db.execute("UPDATE broker.job SET revision = %s WHERE id = ANY(%s::uuid[])", (label, stale))
        now = db.execute("SELECT clock_timestamp() + interval '90 seconds' AS now").fetchone()["now"]
        for job_id, offset in zip([*stale[:3], current[0]], [1, 0, -1, 0], strict=True):
            db.execute("UPDATE broker.job SET starts_by = %s, expires_at = %s WHERE id = %s",
                       (now + timedelta(seconds=offset), now + timedelta(seconds=30), job_id))
        db.execute("UPDATE broker.job SET starts_by = %s, expires_at = %s WHERE id = ANY(%s::uuid[])",
                   (now + timedelta(seconds=15), now + timedelta(seconds=30), [stale[3], current[1]]))
        db.execute("UPDATE broker.reservation SET slot = 'WAITING' WHERE job_id = ANY(%s::uuid[])", (stale[:3],))
        db.execute("""
            UPDATE broker.job SET status = 'RUNNING', worker_id = %s, attempt = 1, ownership = 1,
                started_at = created_at, lease_until = %s, starts_by = %s, expires_at = %s WHERE id = %s
            """, (uuid4(), now, now - timedelta(seconds=1), now, stale[4]))
        call = db.execute("SELECT call_id, state FROM broker.model_call WHERE job_id = %s", (stale[4],)).fetchone()
        assert call["state"] == "RESERVED"
        db.execute("UPDATE broker.model_call SET state = 'CONSUMED' WHERE call_id = %s", (call["call_id"],))
        db.execute("""
            INSERT INTO broker.host_query (boundary_id,job_id,attempt,ownership,tool_id,input_digest,deadline,approval_id,state)
            VALUES (%s,%s,1,1,'example.read',%s,%s,%s,'SENDING')
            """, (uuid4(), stale[4], "0" * 64, now, uuid4()))
        store = api.app.state.jobs

        async def fixed_time(_db):
            return now

        monkeypatch.setattr(jobs, "current_time", fixed_time)
        monkeypatch.setattr(worker, "current_time", fixed_time)

        async def tick():
            return await asyncio.gather(store.expire_jobs(limit=1), claim_job(store, uuid4()))

        _, claimed = api.run(tick())
        api.run(store.expire_jobs())
        assert str(claimed["id"]) == current[1]
        for job_id in stale:
            terminal = db.execute("SELECT status, result FROM broker.job WHERE id = %s", (job_id,)).fetchone()
            assert terminal["result"].get("payload", {}).get("answer", {}).get("text") == T4, terminal
            assert terminal["status"] == "FAILED"
            assert db.execute("SELECT count(*) AS n FROM broker.job_event WHERE job_id = %s AND type = 'job.failed'",
                              (job_id,)).fetchone()["n"] == 1
            assert db.execute("SELECT count(*) AS n FROM broker.audit_event WHERE job_id = %s AND event_type = 'JOB_TERMINAL'",
                              (job_id,)).fetchone()["n"] == 1
            assert db.execute("SELECT released_at FROM broker.reservation WHERE job_id = %s",
                              (job_id,)).fetchone()["released_at"] is not None
        assert db.execute("SELECT result->>'errorCode' AS error FROM broker.job WHERE id = %s",
                          (current[0],)).fetchone()["error"] == "QUEUE_TIMEOUT"
        assert db.execute("SELECT state, released_at FROM broker.model_call WHERE call_id = %s",
                          (call["call_id"],)).fetchone() == {"state": "UNCERTAIN", "released_at": None}
        assert db.execute("SELECT state FROM broker.model_call WHERE job_id = %s",
                          (stale[3],)).fetchone()["state"] == "NOT_SENT"
        assert db.execute("SELECT state FROM broker.host_query WHERE job_id = %s",
                          (stale[4],)).fetchone()["state"] == "REMOTE_UNKNOWN"


@pytest.fixture
def tc_registration(registration_files, signers):
    path, raw = registration_files
    tc = Signer("TC")
    raw["systems"]["TC"] = deepcopy(raw["systems"].pop(signers[1].system))

    def register(host, permissions=("AI_ADMIN_DOC_READ", "AI_DOC_READ")):
        raw["systems"]["TC"].pop("documentSources", None)
        hosted(registration_files, tc, host, "tc")
        entry = raw["systems"]["TC"]
        tools = TC_TOOLS | {"document.admin": replace(TC_TOOLS["document.user"], input_schema="document.admin.v1",
                                                     required_permissions=frozenset(permissions))}
        entry["host"]["contractDigest"] = host.publish_contract("TC", tools)
        if permissions != ("AI_ADMIN_DOC_READ", "AI_DOC_READ"):
            entry["revision"] += "-policy"
        entry["documentSources"] = [
            {"bucket": "nori-tc", "prefix": "00.rag/admin/", "tool": "document.admin", "resource": "admin"}
        ]
        path.write_text(json.dumps(raw), encoding="utf-8")
        return RegistrationRevision.from_file(path)
    return register


def test_activation_keeps_rag_state_of_unreachable_system(launch, receiver, database, tc_registration, caplog):
    caplog.set_level(logging.INFO, logger="nori_ai_broker.contracts")
    with run_host() as host:
        registration = tc_registration(host)
        config = runtime(receiver, registration)
        config["systems"]["TC"] = config["systems"].pop("system-b")
        with launch(revision=registration) as api:
            assert api.run(activate_workflow(receiver, registration, config=config))
    query = "SELECT * FROM broker.rag_state WHERE system_id='TC'"
    original = database.admin.execute(query).fetchone()
    assert original is not None
    with launch(revision=registration) as api:
        caplog.clear()
        config["revision"] += "-other"
        config["systems"]["system-a"]["call_budget"] += 1
        assert api.run(activate_workflow(receiver, registration, config=config))
    assert database.admin.execute(query).fetchone() == original
    assert "CONTRACT_UNAVAILABLE" in caplog.text


def test_contract_document_permission_change_reopens_tc(launch, receiver, database, tc_registration):
    with run_host() as host:
        original = tc_registration(host)
        config = runtime(receiver, original)
        config["systems"]["TC"] = config["systems"].pop("system-b")
        with launch(revision=original) as api:
            assert api.run(activate_workflow(receiver, original, config=config))
            updated = tc_registration(host, ("AI_DOC_READ",))
            assert api.run(activate_workflow(receiver, updated, config=config))
        with launch(revision=updated) as api:
            assert api.app.state.jobs.access.host("TC") is not None
        assert database.admin.execute("SELECT policy FROM broker.rag_state WHERE system_id='TC'").fetchone()[
            "policy"][0]["permissions"] == ["AI_DOC_READ"]


def test_activation_checks_unseeded_hosts_without_locking_other_admission(
    launch, receiver, database, registration_files, signers, tc_registration, monkeypatch, caplog,
):
    from nori_ai_broker import contracts

    a, b = signers
    caplog.set_level(logging.INFO, logger="nori_ai_broker.contracts")
    path, raw = registration_files
    saved_b = deepcopy(raw["systems"]["TC"])
    db = database.admin
    with run_host() as seeded, run_host() as healthy, run_host() as closed, run_host() as empty:
        tc_registration(seeded)
        tc = Signer("TC")
        (path.parent / "tc-test.hash").write_text(sha256(tc.service.encode()).hexdigest(), "utf-8")
        (path.parent / "tc-test.jwks").write_text(json.dumps(tc.jwks()), "utf-8")
        raw["systems"]["TC"].update(serviceTokenSha256File="tc-test.hash", actorJwksFile="tc-test.jwks")
        raw["systems"]["TC"]["host"]["credentialRef"] = "seeded-tc"
        raw["systems"][b.system] = saved_b | {"revision": saved_b["revision"] + "-read"}
        for name, host in (("unseeded-closed", closed), ("unseeded-open", empty)):
            signer = Signer(name)
            (path.parent / f"{name}.hash").write_text(sha256(signer.service.encode()).hexdigest(), "utf-8")
            (path.parent / f"{name}.jwks").write_text(json.dumps(signer.jwks()), "utf-8")
            raw["systems"][name] = saved_b | {
                "issuer": signer.issuer, "serviceTokenSha256File": f"{name}.hash",
                "actorJwksFile": f"{name}.jwks", "revision": name,
            }
            hosted(registration_files, signer, host, "tc")
            raw["systems"][name]["host"]["credentialRef"] = name
        original = hosted(registration_files, b, healthy, "tc")
        original_config = runtime(receiver, original)
        original_config["systems"]["TC"] = original_config["systems"][a.system]
        with launch(revision=original, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, original, config=original_config))
            initial_tc = db.execute("SELECT * FROM broker.rag_state WHERE system_id = 'TC'").fetchone()
            assert initial_tc is not None
            before = db.execute("SELECT * FROM broker.admission_gate").fetchone()
            raw["systems"][b.system]["revision"] += "-sources"
            raw["systems"][b.system]["documentSources"] = [
                {"bucket": "nori-tc", "prefix": "00.rag/user/", "tool": "document.user", "resource": "user"},
            ]
            path.write_text(json.dumps(raw), "utf-8")
            candidate = RegistrationRevision.from_file(path)
            newer = deepcopy(original_config)
            newer["revision"] += "-new"
            actual_fetch = contracts.fetch_contract
            fetched = []
            caplog.clear()

            async def exercise():
                entered, release = asyncio.Event(), asyncio.Event()
                admission = None

                async def gated_fetch(http, system):
                    fetched.append(system.system_id)
                    if system.system_id == "TC":
                        entered.set()
                        await release.wait()
                        raise ValueError("CONTRACT_UNAVAILABLE")
                    if system.system_id == "unseeded-closed":
                        raise ValueError("CONTRACT_UNAVAILABLE")
                    return await actual_fetch(http, system)

                monkeypatch.setattr(contracts, "fetch_contract", gated_fetch)
                activation = asyncio.create_task(activate_workflow(receiver, candidate, config=newer))
                try:
                    await asyncio.wait_for(entered.wait(), 4)
                    admission = asyncio.create_task(asyncio.to_thread(queue, api, b))
                    try:
                        await asyncio.wait_for(asyncio.shield(admission), 2)
                    except TimeoutError:
                        pytest.fail("A 계약 검증 중에 B가 접수 잠금을 획득하지 못했습니다")
                    assert db.execute("SELECT * FROM broker.admission_gate").fetchone() == before
                    assert db.execute("SELECT 1 FROM broker.rag_state WHERE system_id = %s", (b.system,)).fetchone() is None
                finally:
                    release.set()
                    assert await activation
                    if admission is not None:
                        await admission

            api.run(exercise(), timeout=15)
            assert sorted(fetched) == ["TC", b.system, "unseeded-closed", "unseeded-open"]
            assert "system=unseeded-closed state=CLOSED reason=CONTRACT_UNAVAILABLE" in caplog.text
            assert "system=unseeded-open state=OPEN reason=VERIFIED" in caplog.text
            assert f"system={a.system} state=OPEN reason=VERIFIED" in caplog.text
            assert db.execute("SELECT * FROM broker.rag_state WHERE system_id = 'TC'").fetchone() == initial_tc
            policy_sql = "SELECT policy, generation, registration_revision FROM broker.rag_state WHERE system_id = %s"
            first_policy = db.execute(policy_sql, (b.system,)).fetchone()
            assert first_policy["policy"][0]["prefix"] == "00.rag/user/"
            assert db.execute("SELECT runtime_revision FROM broker.admission_gate").fetchone()["runtime_revision"] == newer["revision"]

            def version(suffix):
                raw["systems"][b.system]["revision"] = candidate.systems[b.system].revision + suffix
                raw["systems"][b.system]["documentSources"][0]["prefix"] = f"00.rag/user/{suffix[1:]}/"
                path.write_text(json.dumps(raw), "utf-8")
                return RegistrationRevision.from_file(path), newer | {"revision": newer["revision"] + suffix}

            late, late_config = version("-late")
            fast, fast_config = version("-fast")

            async def concurrent_activation():
                verified, release = asyncio.Event(), asyncio.Event()

                async def fetch_after_verification(http, system):
                    contract = await actual_fetch(http, system)
                    if system.revision == late.systems[b.system].revision:
                        verified.set()
                        await release.wait()
                    if system.system_id == "TC":
                        raise ValueError("CONTRACT_UNAVAILABLE")
                    return contract

                monkeypatch.setattr(contracts, "fetch_contract", fetch_after_verification)
                activation = asyncio.create_task(activate_workflow(receiver, late, config=late_config))
                try:
                    await asyncio.wait_for(verified.wait(), 4)
                    db.execute("INSERT INTO broker.system_revision (system_id,revision,fingerprint) VALUES (%s,%s,%s)",
                               (b.system, late.systems[b.system].revision, "0" * 64))
                    assert await asyncio.wait_for(activate_workflow(receiver, fast, config=fast_config), 5)
                    assert db.execute("SELECT runtime_revision FROM broker.admission_gate").fetchone()[
                        "runtime_revision"] == fast_config["revision"]
                finally:
                    release.set()
                    assert await activation

            api.run(concurrent_activation(), timeout=16)
            policy = db.execute(policy_sql, (b.system,)).fetchone()
            assert policy["policy"][0]["prefix"] == "00.rag/user/fast/"
            assert policy["registration_revision"] == fast.systems[b.system].revision
            assert policy["generation"] == first_policy["generation"] + 1
            assert db.execute("SELECT * FROM broker.rag_state WHERE system_id = 'TC'").fetchone() == initial_tc
            assert db.execute("SELECT runtime_revision FROM broker.admission_gate").fetchone()[
                "runtime_revision"] == late_config["revision"]
            assert f"system={b.system} reason=FINGERPRINT_MISMATCH" in caplog.text
