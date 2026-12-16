import json
import os
from hashlib import sha256
from time import time
from uuid import UUID, uuid4

import httpx
import pytest

from nori_ai_broker import execution as workflow_execution
from nori_ai_broker.db import open_pool
from nori_ai_broker.execution import prepare_classification
from nori_ai_broker.json_codec import canonical_json, encode_base64url
from nori_ai_broker.model_contract import fingerprint
from nori_ai_broker.model_gateway import EgressClient, http_client
from nori_ai_broker.registration import RegistrationRevision
from nori_ai_broker.runtime import activate_runtime
from nori_ai_broker.worker import claim_job
from nori_ai_broker.workflow import build_graph

from classification_support import verdict
from conftest import CONFIG_ROOT, HEADER_TOOLS, TC_TOOLS, workflow as registered_workflow
from test_host_protocol1 import current_headers, run_host
from test_job_capacity import execution
from test_model_routing import run_job
from test_worker_recovery import expire_lease

pytestmark = pytest.mark.postgres


def hosted(registration_files, signer, host, name):
    path, config = registration_files
    token = path.parent / f"{signer.system}-protected-host-token"
    token.write_text(host.token, encoding="utf-8")
    tools = TC_TOOLS if name == "tc" else HEADER_TOOLS
    digest = host.publish_contract(signer.system, tools)
    config["systems"][signer.system].update({
        "workflowFile": str(CONFIG_ROOT / f"{name}.yaml"),
        "host": {"queryUrl": host.url + "/internal/ai/v1/query",
                 "accessDecisionUrl": host.url + "/internal/ai/v1/access-decisions",
                 "contractUrl": host.url + "/internal/ai/v1/contract",
                 "serviceTokenFile": str(token), "credentialRef": "protected-host",
                 "maxConcurrent": 8, "contractDigest": digest},
    })
    path.write_text(json.dumps(config), encoding="utf-8")
    return RegistrationRevision.from_file(path)


def runtime(receiver, registration):
    config = receiver.config(registration)
    for profile in config["profiles"].values():
        if profile["role"] == "classification":
            profile["input_tokens"], profile["context_tokens"] = 20_000, 24_000
    return config


async def activate_workflow(receiver, registration, *, config=None):
    config = config or runtime(receiver, registration)
    async with (open_pool(os.environ["NORI_BROKER_TEST_MIGRATOR_DSN"]) as pool,
                httpx.AsyncClient(trust_env=False) as http):
        return await activate_runtime(pool, http, config, receiver.evidence(config), registration)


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

@pytest.mark.parametrize("history_window", [12, 1])
def test_pending_clarification_is_retained_without_sending_history_text(
    launch, registration_files, signers, database, receiver, egress, monkeypatch, model_invocations, history_window,
):
    monkeypatch.setattr(workflow_execution, "HISTORY_TURNS", history_window)
    signer = signers[0]
    rights = ["EQP_READ"]
    unresolved, general, reply = "설비 연결 상태", "안녕하세요", "ETC_001이요"

    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}}),
        ], [], EMPTY_META)})
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)
            store = api.app.state.jobs

            def respond(payload):
                question = json.loads(payload["messages"][1]["content"])["question"]
                if question in (unresolved, reply):
                    return verdict(payload, connection=("connectionState",))
                return verdict(payload, GENERAL_HELP=())

            receiver.structured = respond
            first = submit(api, signer, {"query": unresolved}, rights)
            conv = first["conversationId"]
            api.run(run_job(store, egress), timeout=30)
            requirement = stage(database, first["jobId"], "workflow.gather")["result"]["requirements"][0]
            submit(api, signer, {"query": general}, rights, conversation=conv)
            api.run(run_job(store, egress), timeout=30)

            key, body = str(uuid4()), {"query": reply}
            accepted = submit(api, signer, body, rights, key=key, conversation=conv)
            row = api.run(claim_job(store, uuid4()))
            assert api.run(classify_only(store, egress, row))["continue_execution"]
            received = receiver.accepted[-1]
            payload = received["data"]
            wire = json.loads(payload["messages"][1]["content"])
            assert "history" not in wire and general not in payload["messages"][1]["content"]
            prepared = stage(database, accepted["jobId"], "workflow.prepare")["result"]
            assert prepared["references"][requirement["id"]]["order"] == 2
            assert prepared["analysisDigest"] == fingerprint(wire)
            sent = stage(database, accepted["jobId"], "classification")["input"]
            assert sent["schema"] == payload["response_format"]["json_schema"]["schema"]
            call = database.admin.execute("""
                SELECT c.call_id, c.digest, c.payload, c.receipt, a.input_digest
                FROM broker.model_call c JOIN broker.workflow_model_approval a USING (call_id, attempt)
                WHERE c.job_id = %s AND a.approved
            """, (accepted["jobId"],)).fetchone()
            assert model_invocations[-1] == (call["call_id"], "classification", payload["model"], "chat")
            assert received["key"][1] == call["receipt"]["body"]["call_id"] == str(call["call_id"])
            assert call["digest"] == call["input_digest"] == call["receipt"]["body"]["digest"]
            assert call["digest"] == fingerprint(call["payload"]) and received["raw"] == canonical_json(call["payload"]["body"])
            assert prepared["modelScopes"] == []
            assert len(receiver.accepted) == 3 and receiver.denied == [] and not host.calls
            expire_lease(database.admin, accepted["jobId"])
            api.run(run_job(store, egress), timeout=30)
            assert stage(database, accepted["jobId"], "workflow.gather")["result"]["hasFacts"]
            plan = stage(database, accepted["jobId"], "workflow.plan")["result"]
            assert plan["requirements"][0]["resumeNeedId"] == requirement["id"]
            assert submit(api, signer, body, rights, key=key, conversation=conv) == accepted
            assert api.run(claim_job(store, uuid4())) is None
            assert len(model_invocations) == len(receiver.accepted) == 4 and len(host.calls) == 1

            after = submit(api, signer, {"query": "감사합니다"}, rights, conversation=conv)
            api.run(run_job(store, egress), timeout=30)
            saved = stage(database, after["jobId"], "workflow.prepare")["result"]
            assert requirement["id"] not in saved["references"]

            isolated = submit(api, signer, {"query": general}, rights)
            assert isolated["conversationId"] != conv
            api.run(run_job(store, egress), timeout=30)
            assert stage(database, isolated["jobId"], "workflow.prepare")["result"]["references"] == {}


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
                if masked == "이전 답변을 목록으로":
                    assert "history" not in prompt
                    return verdict(payload)
                return verdict(payload, connection=("connectionState",))

            receiver.structured = respond
            row = api.run(claim_job(store, uuid4()))
            assert api.run(classify_only(store, egress, row))["continue_execution"]
            assert stage(database, row["id"], "classification")["state"] == "CONFIRMED"
            assert not host.calls
            expire_lease(database.admin, first["jobId"])
            assert api.run(run_job(store, egress), timeout=30)["id"] == UUID(first["jobId"])
            status = api.client.get("/v1/analyses/" + first["jobId"], headers=current_headers(signer, "reader", permissions)).json()
            assert status["jobStatus"] == "SUCCEEDED"
            assert "연결됨" in status["result"]["payload"]["answer"]["text"]
            assert len(receiver.accepted) == 2 and len(host.calls) == 1
            assert host.calls[0]["arguments"] == {"eqp": "ETC_001"}
            assert stage(database, row["id"], "workflow.gather")["result"]["hasFacts"]
            assert submit(api, signer, body, permissions, key=key) == first

            followup = submit(api, signer, {"query": "이전 답변을 목록으로"}, permissions, conversation=first["conversationId"])
            assert api.run(run_job(store, egress), timeout=30)["id"] == UUID(followup["jobId"])
            assert stage(database, followup["jobId"], "workflow.gather")["result"]["restyled"] == "LIST"
            assert len(receiver.accepted) == 3 and len(host.calls) == 1


@pytest.mark.parametrize("mode, code", [
    ("schema", "CONTRACT_INVALID"), ("partial_json", "CONTRACT_INVALID"), ("length", "LLM_UNAVAILABLE"),
])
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

            receiver.response_mode = "valid"
            receiver.structured = lambda payload: verdict(payload, GENERAL_HELP=())
            followup = submit(api, signer, {"query": "안녕하세요"}, ["EQP_READ"], conversation=row["conversationId"])
            api.run(run_job(api.app.state.jobs, egress))
            assert len(receiver.accepted) == 2
            assert "history" not in json.loads(receiver.accepted[-1]["data"]["messages"][1]["content"])
            assert stage(database, followup["jobId"], "workflow.gather")["result"]["requirements"][0]["intent"] == "GENERAL_HELP"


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
            workflow = registered_workflow("tc")
            assert api.run(prepare_classification(store, job, workflow))
            assert stage(database, job["id"], "workflow.prepare")["result"]["references"]["r1"]["value"] == "ETC_001"
            host.denied_fields.add((None, None))
            api.run(classify_only(store, egress, job))
            saved = database.admin.execute("SELECT approved, input_digest FROM broker.workflow_model_approval").fetchone()
            assert saved["approved"] is False and len(saved["input_digest"]) == 64
            assert receiver.accepted == [] and host.calls == []


@pytest.mark.parametrize("revoke_before_commit", [False, True])
def test_history_with_one_revoked_requirement_keeps_only_authorized_reference(
    launch, registration_files, signers, database, receiver, egress, revoke_before_commit,
):
    signer = signers[0]
    rights = ["EQP_READ"]
    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}}),
        ], [], EMPTY_META)})
        send_decisions = []
        reply = host.reply

        def capture(path, body):
            if path.endswith("/access-decisions"):
                if body["purpose"] == "MODEL_SEND":
                    send_decisions.append(body)
                if revoke_before_commit and body["purpose"] == "RESULT_COMMIT":
                    host.denied_fields.add(("CLN_001", "runtimeState.connectionState"))
            return reply(path, body)

        host.reply = capture
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)
            first = "ETC_001 연결 상태; CLN_001 연결 상태"
            next_question = "그 설비 연결 상태"

            receiver.structured = lambda payload: verdict(payload, connection=("connectionState",))
            accepted = submit(api, signer, {"query": first}, rights)
            api.run(run_job(api.app.state.jobs, egress), timeout=30)
            saved = database.admin.execute("SELECT status, result_dependencies FROM broker.job WHERE id = %s",
                                           (accepted["jobId"],)).fetchone()
            assert saved["status"] == ("PARTIAL" if revoke_before_commit else "SUCCEEDED")
            assert {scope["resourceId"] for scope in saved["result_dependencies"]["hostScopes"]} == (
                {"ETC_001"} if revoke_before_commit else {"ETC_001", "CLN_001"})
            host.denied_fields.add(("CLN_001", "runtimeState.connectionState"))
            followup = submit(api, signer, {"query": next_question}, rights, conversation=accepted["conversationId"])
            api.run(run_job(api.app.state.jobs, egress), timeout=30)
            payload = next(call["data"] for call in reversed(receiver.accepted)
                           if call["data"]["response_format"]["json_schema"]["name"] == "classification")
            prompt = payload["messages"][1]["content"]
            assert "CLN_001" not in prompt and "history" not in json.loads(prompt)
            references = stage(database, followup["jobId"], "workflow.prepare")["result"]["references"]
            assert set(references) == ({"a1", "h1"} if revoke_before_commit else {"h1"})
            assert references["h1"]["value"] == "ETC_001" and references["h1"]["order"] == 1
            digest = fingerprint({"path": "/chat/completions", "body": payload})
            asserted = [decision for decision in send_decisions if decision["inputDigest"] == digest]
            assert len(asserted) == 1
            assert {scope["resourceId"] for scope in asserted[0]["scopes"]} == {"ETC_001"}
            assert host.calls[-1]["arguments"] == {"eqp": "ETC_001"}
            assert stage(database, followup["jobId"], "workflow.gather")["result"]["hasFacts"]
