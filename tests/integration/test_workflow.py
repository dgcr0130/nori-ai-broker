import json
import os
from hashlib import sha256
from time import time
from uuid import UUID, uuid4

import pytest

from nori_ai_broker.execution import prepare_classification
from nori_ai_broker.db import open_pool
from nori_ai_broker.json_codec import encode_base64url
from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.registration import RegistrationRevision
from nori_ai_broker.runtime import activate_runtime
from nori_ai_broker.worker import claim_job
from nori_ai_broker.workflow import build_graph

from conftest import CONFIG_ROOT, HEADER_TOOLS, TC_TOOLS, classification, explicit, need, target_ref
from test_host_protocol1 import current_headers, run_host
from test_job_capacity import execution
from test_model_routing import run_job
from test_worker_recovery import expire_lease

pytestmark = pytest.mark.postgres


def hosted(registration_files, signer, host, name):
    path, config = registration_files
    token = path.parent / "protected-host-token"
    token.write_text(host.token, encoding="utf-8")
    tools = TC_TOOLS if name == "tc" else HEADER_TOOLS
    config["systems"][signer.system].update({
        "workflowFile": str(CONFIG_ROOT / f"{name}.yaml"),
        "host": {"queryUrl": host.url + "/internal/ai/v1/query",
                 "accessDecisionUrl": host.url + "/internal/ai/v1/access-decisions",
                 "serviceTokenFile": str(token), "credentialRef": "protected-host",
                 "maxConcurrent": 8, "tools": {
                     name: {"inputSchema": contract.input_schema, "outputSchema": contract.output_schema,
                            "requiredPermissions": sorted(contract.required_permissions), "enabled": contract.enabled}
                     for name, contract in tools.items()},
                 },
    })
    path.write_text(json.dumps(config), encoding="utf-8")
    return RegistrationRevision.from_file(path)


def runtime(receiver, registration):
    config = receiver.config(registration)
    for profile in config["profiles"].values():
        if profile["role"] == "classification":
            profile["input_tokens"], profile["context_tokens"] = 20_000, 24_000
    return config


async def activate_workflow(receiver, registration):
    config = runtime(receiver, registration)
    async with open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool:
        return await activate_runtime(pool, config, receiver.evidence(config), registration)


def submit(api, signer, body, permissions, *, key=None, conversation=None):
    claims = signer.claims("reader", delegation=True)
    claims["dlg"] = encode_base64url(b"\x01" + int(time()).to_bytes(8) + bytes(80))
    claims["perm"] = permissions
    claims["pdg"] = sha256("\n".join(sorted(permissions)).encode()).hexdigest()
    route = f"/v1/conversations/{conversation}/messages" if conversation else "/v1/query"
    response = api.client.post(route, headers=signer.headers(claims=claims, key=key), json=body)
    assert response.status_code == 202, response.json()
    return response.json()


def stage(database, job_id, name):
    return database.admin.execute("SELECT state, input, result FROM broker.job_stage WHERE job_id = %s AND stage = %s",
                                  (job_id, name)).fetchone()


async def classify_only(store, egress, row):
    async with http_client() as remote:
        graph = build_graph(store, EgressClient(egress.url, egress.credential, remote))
        return await graph.ainvoke(execution(row) | {"continue_execution": False})


def typed_host(host, responses):
    original = host.reply

    def reply(path, body):
        if path.endswith("/access-decisions"):
            return original(path, body)
        host.calls.append(body)
        tool = body["toolId"]
        status, items, warnings, meta = responses[tool](body["arguments"])
        from datetime import UTC, datetime
        from nori_ai_broker.authorization import utc_text
        return 200, {key: body[key] for key in ("version", "jobId", "systemId", "toolId")} | {
            "status": status, "data": {"items": items}, "errorCode": None, "observedAt": utc_text(datetime.now(UTC)),
            "missingFields": [], "warnings": warnings, "retentionMeta": meta,
        }

    host.reply = reply


def result_item(ref, values):
    return {"ref": ref, "values": values, "text": "원문 대신 허용된 구조만 사용합니다"}


EMPTY_META = {"missingRanges": [], "unverifiedRanges": []}


def test_masked_classification_once_across_replay_and_reclaim_then_format_only(
    launch, registration_files, signers, database, receiver, egress,
):
    signer = signers[0]
    permissions = ["EQP_READ"]
    question = "🐱 password=비밀 ETC_001 연결 상태"
    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}}),
        ], [], EMPTY_META)})
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)
            store = api.app.state.jobs
            body, key = {"query": question}, str(uuid4())
            first = submit(api, signer, body, permissions, key=key)
            assert submit(api, signer, body, permissions, key=key) == first

            def respond(payload):
                prompt = json.loads(payload["messages"][1]["content"])
                masked = prompt["question"]
                assert "비밀" not in masked
                if masked == "목록으로":
                    answer = next(ref["id"] for turn in prompt["history"] for ref in turn["references"] if ref["tag"] == "answer")
                    return classification(presentation={"kind": "LIST", "answerRef": answer})
                return classification(need(masked, "connection", ["connectionState"], target=explicit(masked, "ETC_001")))

            receiver.structured = respond
            row = api.run(claim_job(store, uuid4()))
            assert api.run(classify_only(store, egress, row))["continue_execution"]
            assert stage(database, row["id"], "classification")["state"] == "CONFIRMED"
            assert not host.calls
            expire_lease(database.admin, first["jobId"])
            assert api.run(run_job(store, egress), timeout=30)["id"] == UUID(first["jobId"])
            status = api.client.get("/v1/analyses/" + first["jobId"], headers=current_headers(signer, "reader", permissions)).json()
            assert status["jobStatus"] == "SUCCEEDED" and status["result"]["payload"] == {}
            assert len(receiver.accepted) == len(host.calls) == 1
            assert host.calls[0]["arguments"] == {"eqp": "ETC_001"}
            assert stage(database, row["id"], "workflow.gather")["result"]["hasFacts"]
            assert submit(api, signer, body, permissions, key=key) == first

            followup = submit(api, signer, {"query": "목록으로"}, permissions, conversation=first["conversationId"])
            assert api.run(run_job(store, egress), timeout=30)["id"] == UUID(followup["jobId"])
            assert stage(database, followup["jobId"], "workflow.gather")["result"]["restyled"] == "LIST"
            assert len(receiver.accepted) == 2 and len(host.calls) == 1


@pytest.mark.parametrize("mode, code", [("schema", "CONTRACT_INVALID"), ("length", "LLM_UNAVAILABLE")])
def test_model_contract_failure_and_incomplete_response_do_not_send_tools(
    launch, registration_files, signers, database, receiver, egress, mode, code,
):
    signer = signers[0]
    with run_host() as host:
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)
            receiver.response_mode = mode
            row = submit(api, signer, {"query": "ETC_001 연결 상태"}, ["EQP_READ"])
            api.run(run_job(api.app.state.jobs, egress))
            assert stage(database, row["jobId"], "classification")["result"]["error"] == code
            assert not host.calls and len(receiver.accepted) == 1


def test_revoked_request_reference_prepared_before_dispatch_cannot_enter_model(
    launch, registration_files, signers, database, receiver, egress,
):
    signer = signers[0]
    permissions = ["EQP_READ"]
    with run_host() as host:
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)
            store = api.app.state.jobs
            submit(api, signer, {"query": "그 설비 연결 상태", "resourceRefs": [{"type": "EQP", "ref": "ETC_001"}]}, permissions)
            job = api.run(claim_job(store, uuid4()))
            workflow = registration.systems[signer.system].workflow
            assert api.run(prepare_classification(store, job, workflow))
            assert stage(database, job["id"], "workflow.prepare")["result"]["references"]["r1"]["value"] == "ETC_001"
            host.denied_fields.add((None, None))
            api.run(classify_only(store, egress, job))
            saved = database.admin.execute("SELECT approved, input_digest FROM broker.workflow_model_approval").fetchone()
            assert saved["approved"] is False and len(saved["input_digest"]) == 64
            assert receiver.accepted == [] and host.calls == []


def test_history_with_one_revoked_requirement_keeps_only_authorized_reference(
    launch, registration_files, signers, database, receiver, egress,
):
    signer = signers[0]
    rights = ["EQP_READ"]
    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}}),
        ], [], EMPTY_META)})
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)
            first = "ETC_001 연결 상태; CLN_001 연결 상태"
            next_question = "그 설비 연결 상태"

            def respond(payload):
                prompt = json.loads(payload["messages"][1]["content"])
                if prompt["question"] == first:
                    return classification(*(need(first, "connection", ["connectionState"], text=f"{equipment} 연결 상태",
                                                 target=explicit(first, equipment)) for equipment in ("ETC_001", "CLN_001")))
                assert prompt["question"] == next_question
                return classification(need(next_question, "connection", ["connectionState"], target=target_ref("h1", "HISTORY")))

            receiver.structured = respond
            accepted = submit(api, signer, {"query": first}, rights)
            api.run(run_job(api.app.state.jobs, egress), timeout=30)
            host.denied_fields.add(("CLN_001", "runtimeState.connectionState"))
            followup = submit(api, signer, {"query": next_question}, rights, conversation=accepted["conversationId"])
            api.run(run_job(api.app.state.jobs, egress), timeout=30)
            prompt = receiver.accepted[-1]["data"]["messages"][1]["content"]
            assert "CLN_001" not in prompt and "ETC_001" in prompt
            assert host.calls[-1]["arguments"] == {"eqp": "ETC_001"}
            assert stage(database, followup["jobId"], "workflow.gather")["result"]["hasFacts"]
