from dataclasses import replace
import json

import pytest

from nori_ai_broker.registration import RegistrationRevision

from conftest import CONFIG_ROOT, TC_TOOLS, classification, explicit, need
from test_host_protocol1 import current_headers, run_host
from test_model_routing import run_job
from test_workflow import EMPTY_META, activate_workflow, hosted, result_item, runtime, submit, typed_host

pytestmark = pytest.mark.postgres


def test_writing_once_and_no_writing_without_verified_input(launch, registration_files, signers, receiver, egress, database):
    signer = signers[0]
    rights = ["EQP_READ"]
    choice = 0

    def respond(data):
        prompt = json.loads(data["messages"][1]["content"])
        question = prompt["question"]
        if question == "두 답 중 첫 번째를 목록으로":
            history = prompt["history"]
            assert [turn["question"] for turn in history] == ["ETC_001 연결 상태", "ETC_001 등록 포트"]
            assert "연결 끊김" in history[0]["answer"] and "59104" in history[1]["answer"]
            refs = [ref for turn in history for ref in turn["references"] if ref["tag"] == "answer"]
            assert len(refs) == 2 and all(set(ref) == {"kind", "tag", "id"} for ref in refs)
            assert "192.0.2.41" not in json.dumps(prompt)
            return classification(presentation={"kind": "LIST", "answerRef": refs[choice]["id"] if choice is not None else None})
        if question == "ETC_001 등록 포트":
            return classification(need(question, "registration", ["port"], target=explicit(question, "ETC_001")))
        target = next((item for item in ("ETC_001", "ETC_002", "ETC_003") if item in question), None)
        return classification(need(question, "connection", ["connectionState"],
            target=explicit(question, target) if target else None, missing=[] if target else ["target"]))

    receiver.structured = respond
    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "OFFLINE"},
                                      "observationStatus": "관측됨", "eqpId": args["eqp"]}),
        ], [], EMPTY_META) if args["eqp"] == "ETC_001" else ("EMPTY", [], [], EMPTY_META),
            "tc.eqp.readRegistration": lambda args: ("SUCCESS", [
                result_item(args["eqp"], {"eqpPort": 59104, "eqpIp": "192.0.2.41"}),
            ], [], EMPTY_META),
        })
        handler = host.reply

        def reply(path, body):
            status, result = handler(path, body)
            if path.endswith("/query") and body["arguments"].get("eqp") == "ETC_003":
                result.update(status="PARTIAL", missingFields=["connectionState"], data={"items": [result_item("ETC_003", {
                    "eqpId": "ETC_003", "observationStatus": "확인 불가", "runtimeState": {"connectionState": None},
                })]})
            return status, result

        host.reply = reply
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)

            def finish(query, convo=None):
                accepted = submit(api, signer, {"query": query}, rights, conversation=convo)
                api.run(run_job(api.app.state.jobs, egress), timeout=30)
                current = current_headers(signer, "reader", rights)
                result = api.client.get(f"/v1/analyses/{accepted['jobId']}", headers=current).json()
                roles = database.admin.execute("""SELECT stage, role, receipt FROM broker.model_call
                    WHERE job_id = %s ORDER BY stage""", (accepted["jobId"],)).fetchall()
                return accepted, result["result"], roles

            original, result, calls = finish("ETC_001 연결 상태")
            assert [call["role"] for call in calls] == ["writing", "classification"]
            assert all(call["receipt"] for call in calls)
            answer = result["payload"]["answer"]
            assert result["status"] == "SUCCESS" and "연결 끊김" in answer["text"] and len(answer["sentences"]) == 1
            _, second, _ = finish("ETC_001 등록 포트", original["conversationId"])
            assert second["status"] == "SUCCESS" and "59104" in second["payload"]["answer"]["text"]
            for choice in (1, None):
                _, invalid, calls = finish("두 답 중 첫 번째를 목록으로", original["conversationId"])
                assert invalid["errorCode"] == "CONTRACT_INVALID"
                assert [call["role"] for call in calls] == ["classification"] and len(host.calls) == 2
            choice = 0
            changed, listed, calls = finish("두 답 중 첫 번째를 목록으로", original["conversationId"])
            assert [call["role"] for call in calls] == ["classification"] and len(host.calls) == 2
            relisted = listed["payload"]["answer"]
            assert relisted["text"] == "- " + answer["text"]
            assert relisted["sentences"] == answer["sentences"]
            assert relisted["citations"][0]["location"] == answer["citations"][0]["location"]
            assert relisted["citations"][0]["evidenceId"] != answer["citations"][0]["evidenceId"]
            assert api.client.get(f"/v1/analyses/{changed['jobId']}/evidence/{answer['citations'][0]['evidenceId']}/source",
                headers=current_headers(signer, "reader", rights)).status_code == 404

            for query, expected in (("ETC_002 연결 상태", "EMPTY"), ("ETC_003 연결 상태", "PARTIAL"), ("설비 연결 상태", "FAILED")):
                _, output, calls = finish(query)
                assert [call["role"] for call in calls] == ["classification"]
                assert output["status"] == expected and output["payload"]["answer"]["citations"] == []


def test_resume_ordinals_use_transmitted_order_after_jsonb_round_trip(launch, registration_files, signers, receiver, egress, database):
    signer = signers[0]
    rights = ["EQP_READ"]
    first, second = "설비 연결 상태", "장비 연결 상태"
    followup = "첫 번째 요구의 ETC_001 연결 상태"
    expected_ids = []
    choice = 0

    def respond(data):
        sent = json.loads(data["messages"][1]["content"])
        question = sent["question"]
        if question in (first, second):
            return classification(need(question, "connection", ["connectionState"], missing=["target"]))
        refs = [ref["id"] for turn in sent["history"] for ref in turn["references"] if ref["tag"] == "resume"]
        assert refs == expected_ids
        return classification(need(question, "connection", ["connectionState"], target=explicit(question, "ETC_001"),
                                   resume=refs[choice] if choice is not None else None))

    receiver.structured = respond
    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "OFFLINE"}}),
        ], [], EMPTY_META)})
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)

            def finish(question, conversation=None):
                accepted = submit(api, signer, {"query": question}, rights, conversation=conversation)
                api.run(run_job(api.app.state.jobs, egress), timeout=30)
                job = accepted["jobId"]
                raw = api.client.get(f"/v1/analyses/{job}", headers=current_headers(signer, "reader", rights)).json()["result"]
                return accepted, raw

            first_job, _ = finish(first)
            conversation = first_job["conversationId"]
            second_job, _ = finish(second, conversation)
            for job in (first_job, second_job):
                row = database.admin.execute("SELECT result FROM broker.job_stage WHERE job_id=%s AND stage='workflow.gather'",
                                             (job["jobId"],)).fetchone()
                expected_ids.append(row["result"]["requirements"][0]["id"])
            for choice in (1, None):
                _, rejected = finish(followup, conversation)
                assert rejected["errorCode"] == "CONTRACT_INVALID" and not host.calls
            choice = 0
            accepted, lawful = finish(followup, conversation)
            assert lawful["status"] == "SUCCESS" and len(host.calls) == 1
            params = (accepted["jobId"],)
            current = database.admin.execute("SELECT result FROM broker.job_stage WHERE job_id=%s AND stage='workflow.plan'",
                                             params).fetchone()
            assert current["result"]["requirements"][0]["resumeNeedId"] == expected_ids[0]


def test_investigation_joins_only_two_current_independent_records_for_causality(
    launch, registration_files, signers, receiver, egress,
):
    signer = signers[0]
    period = "2026-12-01T09:00:00Z부터 2026-12-01T09:40:00Z까지"
    question = f"ETC_001 {period} 통신 장애 원인을 알려 주세요"
    rights = ["COMM_LOG_READ", "EQP_READ"]
    receiver.structured = lambda _: classification(need(question, "investigate", ["observations"], action="INVESTIGATE",
                                                          target=explicit(question, "ETC_001"), period=period))
    rows = [result_item("comm:1", {"messageName": "S1F1", "incidentId": "I_A", "eqpId": "ETC_001",
                                           "observationId": "OBS_1", "occurredAt": "2026-12-01T09:01:00Z"}),
            result_item("comm:2", {"messageName": "S1F2", "incidentId": "I_A", "eqpId": "ETC_001",
                    "observationId": "OBS_2", "occurredAt": "2026-12-01T09:05:00Z", "causeObservationId": "OBS_1"})]
    with run_host() as host:
        typed_host(host, {"tc.commLogs.search": lambda _: ("SUCCESS", rows, [], EMPTY_META)})
        hosted(registration_files, signer, host, "tc")
        path, raw = registration_files
        system = raw["systems"][signer.system]
        name = "tc.commLogs.search"
        tool = TC_TOOLS[name]
        tools = TC_TOOLS | {name: replace(tool, output_schema=tool.output_schema +
                                         ",incidentId:string,eqpId:string,observationId:string,causeObservationId:string")}
        system["host"]["contractDigest"] = host.publish_contract(signer.system, tools)
        rules = json.loads((CONFIG_ROOT / "tc.yaml").read_text(encoding="utf-8"))
        rules["intents"]["investigate"]["relationFields"] = {"incident": "incidentId", "target": "eqpId",
            "observation": "observationId", "time": "occurredAt", "causeObservation": "causeObservationId"}
        workflow = path.parent / "registered-observations.yaml"
        workflow.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
        system["workflowFile"] = str(workflow)
        path.write_text(json.dumps(raw), encoding="utf-8")
        registration = RegistrationRevision.from_file(path)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)

            def ask():
                job = submit(api, signer, {"query": question}, rights)
                api.run(run_job(api.app.state.jobs, egress), timeout=30)
                return api.client.get(f"/v1/analyses/{job['jobId']}", headers=current_headers(signer, "reader", rights)).json()["result"]

            positive = ask()
            answer = positive["payload"]["answer"]
            assert positive["status"] == "SUCCESS"
            proven = next(sentence for sentence in answer["sentences"] if "관측의 원인입니다" in sentence["text"])
            assert "09:01:00Z" in proven["text"] and "09:05:00Z" in proven["text"]
            assert len(proven["citations"]) == 2
            assert {answer["citations"][number - 1]["location"]["rowId"] for number in proven["citations"]} == {"comm:1", "comm:2"}

            rows[1]["values"]["incidentId"] = "I_B"
            mixed = ask()
            assert mixed["status"] == "PARTIAL"
            assert all("관측의 원인입니다" not in sentence["text"] for sentence in mixed["payload"]["answer"]["sentences"])
            assert len(mixed["payload"]["answer"]["citations"]) == 2


@pytest.mark.parametrize("failure", ["length", "budget", "denied"])
def test_writing_failure_is_separate_from_normal_no_data(launch, registration_files, signers, receiver, egress, database, failure):
    signer = signers[0]
    question = "ETC_001 연결 상태"
    rights = ["EQP_READ"]
    receiver.structured = lambda _: classification(need(question, "connection", ["connectionState"],
                                                          target=explicit(question, "ETC_001")))
    with run_host() as host:
        def facts(arguments):
            if failure == "length":
                receiver.response_mode = "length"
            return "SUCCESS", [result_item(arguments["eqp"], {"runtimeState": {"connectionState": "ONLINE"}})], [], EMPTY_META

        typed_host(host, {"tc.eqp.getConnectionState": facts})
        original = host.reply

        def reply(path, body):
            status, result = original(path, body)
            if failure == "denied" and path.endswith("/access-decisions") and body["purpose"] == "MODEL_SEND":
                result["verdicts"] = ["DENY"] * len(body["scopes"])
            return status, result

        host.reply = reply
        registration = hosted(registration_files, signer, host, "tc")
        config = runtime(receiver, registration)
        if failure == "budget":
            for profile in config["profiles"].values():
                if profile["role"] == "writing":
                    profile["evidence_tokens"] = 20
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=config), timeout=30)
            accepted = submit(api, signer, {"query": question}, rights)
            api.run(run_job(api.app.state.jobs, egress), timeout=30)
            job = accepted["jobId"]
            result = api.client.get(f"/v1/analyses/{job}", headers=current_headers(signer, "reader", rights)).json()["result"]
            status = {"budget": ("FAILED", "INPUT_BUDGET_EXCEEDED"), "length": ("PARTIAL", "LLM_UNAVAILABLE"),
                      "denied": ("PARTIAL", None)}[failure]
            assert (result["status"], result["errorCode"]) == status
            assert result["payload"]["answer"]["kind"] == "NO_EVIDENCE"
            assert not result["payload"]["answer"]["sentences"] and not result["payload"]["answer"]["citations"]
            event = database.admin.execute("SELECT detail FROM broker.answer_diagnostic WHERE job_id = %s", (job,)).fetchone()["detail"]
            assert event[0]["reason"] == {"length": "OUTPUT_TRUNCATED", "budget": "INPUT_BUDGET_EXCEEDED", "denied": "DENIED"}[failure]
            assert len(receiver.accepted) == (2 if failure == "length" else 1)
