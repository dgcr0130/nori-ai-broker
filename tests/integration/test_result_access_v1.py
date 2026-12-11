import json
from uuid import uuid4

import pytest

from nori_ai_broker.registration import RegistrationRevision, ToolContract

from conftest import CONFIG_ROOT, TC_TOOLS, classification, explicit, need
from test_host_protocol1 import current_headers, run_host
from test_model_routing import run_job
from test_workflow import EMPTY_META, activate_workflow, hosted, result_item, submit, typed_host

pytestmark = pytest.mark.postgres


def test_current_request_requires_one_grant_per_source_and_every_row_field(
    launch, registration_files, signers, receiver, egress, database,
):
    signer, other = signers
    first, second = "ETC_001 연결 상태", "ETC_002 운영 상태"
    question = f"{first}, {second}"
    rights = ["EQP_READ", "A1", "B2"]
    receiver.structured = lambda _: classification(
        need(question, "connection", ["connectionState"], text=first, target=explicit(question, "ETC_001")),
        need(question, "operational", ["operationalState"], text=second, target=explicit(question, "ETC_002")),
    )
    with run_host() as host:
        typed_host(host, {
            "tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
                result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}}),
            ], [], EMPTY_META),
            "tc.eqp.getOperationalSnapshot": lambda args: ("SUCCESS", [
                result_item(args["eqp"], {"runtimeState": {"eqpState": "RUN"}}),
            ], [], EMPTY_META),
        })
        original = host.reply
        denied_grants = set()

        def decide(path, body):
            status, parsed = original(path, body)
            if path.endswith("/access-decisions"):
                parsed["verdicts"] = ["DENY" if scope["toolId"] in denied_grants else verdict
                                      for scope, verdict in zip(body["scopes"], parsed["verdicts"], strict=True)]
            return status, parsed

        host.reply = decide
        hosted(registration_files, signer, host, "tc")
        path, config = registration_files
        rules = json.loads((CONFIG_ROOT / "tc.yaml").read_text(encoding="utf-8"))
        system = config["systems"][signer.system]
        tools = dict(TC_TOOLS)
        for intent, codes in (("connection", ["A1", "A2"]), ("operational", ["B1", "B2"])):
            grants = {}
            for code in codes:
                tool = f"access.{code}"
                tools[tool] = ToolContract("permission.v1", "permission.v1", frozenset({code}))
                grants[code] = {"tool": tool, "resource": intent}
            rules["intents"][intent].update(sourcePermissions=codes, sourceGrants=grants)
        rule_path = path.parent / "source-grants.yaml"
        rule_path.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
        system["workflowFile"] = str(rule_path)
        system["host"]["contractDigest"] = host.publish_contract(signer.system, tools)
        path.write_text(json.dumps(config), encoding="utf-8")
        registration = RegistrationRevision.from_file(path)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)
            accepted = submit(api, signer, {"query": question}, rights)
            job = accepted["jobId"]
            api.run(run_job(api.app.state.jobs, egress), timeout=30)
            current = current_headers(signer, "reader", rights)
            path = f"/v1/analyses/{job}"
            conversation = f"/v1/conversations/{accepted['conversationId']}"
            result = api.client.get(path, headers=current).json()
            answer = result["result"]["payload"]["answer"]
            assert result["jobStatus"] == "SUCCEEDED" and len(answer["citations"]) == 2
            first_source, second_source = [f"{path}/evidence/{item['evidenceId']}/source" for item in answer["citations"]]
            assert api.client.get(first_source, headers=current).json()["maskedText"].endswith("ONLINE")
            assert api.client.get(second_source, headers=current).json()["maskedText"].endswith("RUN")
            assert api.client.get(conversation, headers=current).json()["messages"][-1]["content"] == result
            assert api.client.get(f"{path}/blocks/b0/export", headers=current).status_code == 200
            assert [event["eventType"] for event in api.client.get(f"/v1/audit/jobs/{job}", headers=current).json()] == ["JOB_ACCEPTED", "JOB_TERMINAL"]
            assert api.client.get(first_source.replace(job, str(uuid4())), headers=current).content == b""
            assert api.client.get(path, headers=current_headers(other, "reader", rights)).status_code == 404
            stored = database.admin.execute("SELECT result_dependencies FROM broker.job WHERE id = %s", (job,)).fetchone()
            assert [source["permissions"] for source in stored["result_dependencies"]["sources"]] == [["A1", "A2"], ["B1", "B2"]]
            feedback = api.client.put(f"/v1/answers/{job}/feedback", headers=current,
                                      json={"rating": "DOWN", "comment": "자료 근거 확인"}).json()
            all_review = current_headers(signer, "reviewer", ["AI_REVIEW", "EQP_READ", "A1", "A2", "B1", "B2"])
            review = f"/v1/reviews/{feedback['feedbackId']}"
            assert api.client.get(review, headers=all_review).status_code == 200
            assert api.client.get(review, headers=current_headers(signer, "reviewer", rights + ["AI_REVIEW"])).status_code == 404
            denied_grants.add("access.A2")
            assert api.client.get(path, headers=current).json() == result
            assert api.client.get(review, headers=all_review).status_code == 404
            denied_grants.clear()

            denial = api.client.get(path, headers=current_headers(signer, "reader", ["EQP_READ", "A1"])).json()
            assert denial == {key: result[key] for key in ("jobId", "jobStatus", "createdAt", "terminalAt")} | {"resultAccess": "DENIED"}
            host.denied_fields.add(("ETC_002", "runtimeState.eqpState"))
            assert api.client.get(second_source, headers=current).json() == denial
            assert api.client.get(conversation, headers=current).json()["messages"][-1]["content"] == denial
            host.denied_fields.clear()
            host.unknown_fields.add((None, None))
            assert api.client.get(first_source, headers=current).json() == denial
            host.unknown_fields.clear()
            assert api.client.delete(conversation, headers=current).status_code == 204
            for removed in (path, first_source, f"{path}/blocks/b0/export", f"/v1/audit/jobs/{job}"):
                response = api.client.get(removed, headers=current)
                assert response.status_code == 404 and response.content == b""
