from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from nori_ai_broker import authorization
from nori_ai_broker.authorization import ExecutionIdentity, Purpose
from nori_ai_broker.execution import _current_results, finish_workflow, public_outcome
from nori_ai_broker.json_codec import canonical_json

from uuid import uuid4

from nori_ai_broker.authorization import Scope
from nori_ai_broker.jobs import CommitResult, Outcome

from test_host_protocol1 import (
    TOOL, activate, current_headers, register, run_host, run_query, submit,
)


def test_current_actor_and_stored_result_are_rechecked_after_delegation_expiry(
    launch, registration_files, receiver, signers, database,
):
    signer, other = signers
    with run_host() as host:
        registration = register(registration_files, {signer.system: (host, "a:string,b:string", 8)})
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate(registration, receiver))
            job = submit(api, signer, "reader")
            result = run_query(api, job).result(6)
            scopes = [scope.stored() for scope in result.dependencies]
            assert len(scopes) == 2
            store = api.app.state.jobs
            args = {"worker_id": job["worker_id"], "ownership": job["ownership"]}
            outcome = Outcome("SUCCEEDED", "SUCCESS", payload={"items": list(result.items)},
                              source_dependencies={"hostScopes": scopes})
            host.denied_fields.add(("row:1", "a"))
            assert api.run(store.commit_outcome(job["id"], job["attempt"], outcome, **args)) is CommitResult.DENIED
            host.denied_fields.clear()
            assert api.run(store.commit_outcome(job["id"], job["attempt"], outcome, **args)) is CommitResult.COMMITTED
            database.admin.execute("UPDATE broker.job SET delegation = %s WHERE id = %s", ("now-expired-marker", job["id"]))
            path = f"/v1/analyses/{job['id']}"
            assert api.client.get(path, headers=current_headers(other, "reader")).status_code == 404
            assert api.client.get(path, headers=current_headers(signer, "other")).status_code == 404
            valid = api.client.get(path, headers=current_headers(signer, "reader")).json()
            assert valid["result"]["payload"]["items"][0]["values"] == {"a": "first", "b": "second"}

            host.denied_fields.add(("row:1", "b"))
            denied = api.client.get(path, headers=current_headers(signer, "reader")).json()
            assert denied.keys() == {"jobId", "jobStatus", "createdAt", "terminalAt", "resultAccess"}
            assert denied["resultAccess"] == "DENIED"
            host.denied_fields.clear()
            assert api.client.get(path, headers=current_headers(signer, "reader", ["EQP_READ"])).json() == denied
            host.error = {"policyRevision": True}
            assert api.client.get(path, headers=current_headers(signer, "reader")).json() == denied
            host.error = {"boundaryId": str(uuid4())}
            assert api.client.get(path, headers=current_headers(signer, "reader")).json() == denied
            host.error = {}
            assert "result" in api.client.get(path, headers=current_headers(signer, "reader")).json()


PERMISSION_MESSAGE = "권한 확인을 일시적으로 할 수 없어 답변하지 못했습니다. 잠시 후 다시 질문해 주세요."


@pytest.fixture
def protected_job(launch, registration_files, receiver, signers):
    signer = signers[0]
    with run_host() as host:
        registration = register(registration_files, {signer.system: (host, "a:string,b:string", 8)})
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate(registration, receiver))
            job = submit(api, signer, "reader")
            access = api.app.state.jobs.access
            tool = access.host(signer.system).tools[TOOL]
            yield api, host, job, tool


def _gather(error=None, scopes=()):
    record = {"id": "00000000-0000-5000-8000-000000000001", "intent": "read", "error": error, "clarification": [], "scopes": [],
              "inputs": [], "facts": {}, "investigation": True}
    if scopes:
        facts = {"a": {"kind": "string", "values": [{"value": "값", "scopes": [scope.stored()]} for scope in scopes],
                       "complete": True}}
        record.update(facts=facts, inputs=[{"status": "SUCCESS", "facts": facts, "scopes": []}])
    return {"error": None, "requirements": [record], "hasFacts": bool(scopes)}


def test_v2_request_has_no_registration_revision(protected_job):
    api, host, job, _ = protected_job
    assert run_query(api, job).result(8).status == "SUCCESS"
    body = host.decisions[0]
    assert body["version"] == "2"
    assert body.keys() == {"version", "systemId", "subject", "jobId", "purpose", "boundaryId", "attempt",
                           "expiresAt", "scopes", "inputDigest", "permissionDigest", "delegationId", "actorAssertion"}


def test_unknown_verdict_is_permission_unavailable_not_denied(protected_job, database):
    api, host, job, _ = protected_job
    host.unknown_fields = {("row:1", "a"), ("row:1", "b")}
    result = run_query(api, job).result(8)
    outcome = public_outcome(_gather(result.status))
    assert outcome.result_status == "SOURCE_UNAVAILABLE"
    assert outcome.assistant_text == PERMISSION_MESSAGE
    assert outcome.payload["requirements"][0]["status"] == "SOURCE_UNAVAILABLE"
    completed = database.admin.execute(
        "SELECT payload FROM broker.job_event WHERE job_id=%s AND type='tool.completed'", (job["id"],),
    ).fetchone()
    assert completed["payload"]["status"] == "SOURCE_UNAVAILABLE"
    host.unknown_fields.clear()
    host.denied_fields = {("row:1", "a"), ("row:1", "b")}
    result = run_query(api, job).result(8)
    assert public_outcome(_gather(result.status)).result_status == "DENIED"


def test_contract_stale_scope_is_unknown(protected_job):
    api, _, job, tool = protected_job
    scope = replace(Scope.for_resource(TOOL, "EQP", tool, "row:1", "a"), contract_digest="0" * 64)
    result = api.run(_current_results(api.app.state.jobs, job, _gather(scopes=[scope])))
    outcome = public_outcome(result)
    assert outcome.result_status == "SOURCE_UNAVAILABLE"
    assert outcome.assistant_text == PERMISSION_MESSAGE


def test_result_commit_uses_batched_requests(protected_job):
    api, host, job, tool = protected_job
    scopes = [Scope.for_resource(TOOL, "EQP", tool, f"row:{i}", "a") for i in range(50)]
    current = api.run(_current_results(api.app.state.jobs, job, _gather(scopes=scopes)), timeout=20)
    assert len(current["requirements"][0]["facts"]["a"]["values"]) == 50
    requests = [body for body in host.decisions if body["purpose"] == "RESULT_COMMIT"]
    assert 1 <= len(requests) <= 2


def test_batch_splits_by_serialized_size(protected_job):
    api, host, job, tool = protected_job
    store = api.app.state.jobs
    identity = ExecutionIdentity.from_job(job)
    scopes = [Scope.for_resource(TOOL, "🛰" * 256, tool, "🛰" * 253 + f"{i:03}", "a") for i in range(256)]
    verdicts = api.run(authorization.decide_groups(
        store.access, identity=identity, purpose=Purpose.RESULT_COMMIT, groups=[scopes], expires=identity.deadline,
    ))
    assert verdicts == ["ALLOW"]
    assert len(host.decisions) >= 2
    assert all(len(canonical_json(body)) <= 512 * 1024 for body in host.decisions)
    assert sum(len(body["scopes"]) for body in host.decisions) == 256


def test_commit_fallback_distinguishes_unknown(protected_job):
    api, _, job, _ = protected_job
    commit = AsyncMock(side_effect=[CommitResult.UNKNOWN, CommitResult.UNKNOWN, CommitResult.COMMITTED])
    store = SimpleNamespace(commit_outcome=commit)
    assert api.run(finish_workflow(store, job, _gather(), [], None))
    outcome = commit.await_args.args[2]
    assert outcome.result_status == "SOURCE_UNAVAILABLE"
    assert outcome.assistant_text == PERMISSION_MESSAGE


def test_document_unknown_is_permission_unavailable(
    launch, registration_files, signers, receiver, egress, tmp_path,
):
    import json

    from conftest import classification, need
    from rag_support import DOC_READ, KEY, approved_runtime, markdown, process_ingest, process_job, registration_for, stage_file
    from test_workflow import activate_workflow, submit as submit_workflow

    signer = signers[0]
    query = "설비 사용법과 작동 방법을 알려 주세요"
    receiver.structured = lambda data: classification(
        need(json.loads(data["messages"][1]["content"])["question"], "howTo", ["guidance"], action="HOW_TO"))
    with run_host() as host:
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=approved_runtime(receiver, registration)), timeout=30)
            api.run(stage_file(tmp_path, signer.system, KEY, markdown()), timeout=25)
            api.run(process_ingest(api, egress), timeout=30)
            host.unknown_fields.add((None, None))
            accepted = submit_workflow(api, signer, {"query": query}, DOC_READ)
            api.run(process_job(api, egress), timeout=30)
            response = api.client.get("/v1/analyses/" + accepted["jobId"], headers=current_headers(signer, "reader", DOC_READ))
            assert response.status_code == 200
            result = response.json()["result"]
            assert result["status"] == "SOURCE_UNAVAILABLE", result
            assert result["payload"]["answer"]["text"] == PERMISSION_MESSAGE
