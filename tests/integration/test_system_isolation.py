from copy import deepcopy
from dataclasses import replace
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
