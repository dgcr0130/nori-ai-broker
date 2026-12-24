from dataclasses import replace
import json

import pytest

from nori_ai_broker.registration import RegistrationRevision

from classification_support import classification_question, verdict
from conftest import CONFIG_ROOT, TC_TOOLS
from test_host_protocol1 import current_headers, run_host
from test_model_routing import run_job
from test_workflow import EMPTY_META, activate_workflow, hosted, result_item, submit, typed_host

pytestmark = pytest.mark.postgres


LOG_QUESTION = "ETC_001 2026-12-01T09:00:00Z부터 2026-12-01T09:40:00Z까지 서버 로그"
LOG_TEXT = "connection to host lost after 3000ms"


def test_values_and_logs_are_answered_without_the_writing_model(launch, registration_files, signers, receiver, egress, database):
    signer = signers[0]
    rights = ["EQP_READ", "AI_LOG_READ"]
    def respond(data):
        prompt = data["messages"][1]["content"]
        question = classification_question(data)
        if question == "두 답 중 첫 번째를 목록으로":
            assert "history" not in prompt
            assert "192.0.2.41" not in prompt
            return verdict(data)
        if question == "ETC_001 등록 포트":
            return verdict(data, registration=("port",))
        if question == LOG_QUESTION:
            return verdict(data, equipmentLogs=("eqpLogMessage",))
        return verdict(data, connection=("connectionState",))

    receiver.structured = respond
    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "OFFLINE"},
                                      "observationStatus": "관측됨", "eqpId": args["eqp"]}),
        ], [], EMPTY_META) if args["eqp"] == "ETC_001" else ("EMPTY", [], [], EMPTY_META),
            "tc.eqp.readRegistration": lambda args: ("SUCCESS", [
                result_item(args["eqp"], {"eqpPort": 59104, "eqpIp": "192.0.2.41"}),
            ], [], EMPTY_META),
            "tc.logs.equipment": lambda args: ("SUCCESS", [result_item("log:1", {"message": LOG_TEXT})], [], EMPTY_META),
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
            assert [call["role"] for call in calls] == ["classification"]
            answer = result["payload"]["answer"]
            assert result["status"] == "SUCCESS" and "연결 끊김" in answer["text"] and len(answer["sentences"]) == 1
            _, second, _ = finish("ETC_001 등록 포트", original["conversationId"])
            assert second["status"] == "SUCCESS" and "59104" in second["payload"]["answer"]["text"]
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

            _, logged, calls = finish(LOG_QUESTION)
            assert [call["role"] for call in calls] == ["classification"] and calls[0]["receipt"]
            assert logged["status"] == "SUCCESS" and LOG_TEXT in logged["payload"]["answer"]["text"]


def test_resume_ordinals_use_saved_turn_positions_after_jsonb_round_trip(launch, registration_files, signers, receiver, egress, database):
    signer = signers[0]
    rights = ["EQP_READ"]
    first, second = "설비 연결 상태", "장비 연결 상태"
    # TC-0696처럼 순번과 이어받기 의사를 함께 표현합니다.
    followup = "ETC_001의 연결 상태를 첫 번째만 이어서 확인해 주세요"
    expected_ids = []
    def respond(data):
        assert "history" not in data["messages"][1]["content"]
        return verdict(data, connection=("connectionState",))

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
    rights = ["COMM_LOG_READ", "EQP_READ", "DLQ_READ", "AI_LOG_READ", "DEPLOY_READ"]
    receiver.structured = lambda payload: verdict(payload, investigate=("observations",))
    rows = [result_item("comm:1", {"messageName": "S1F1", "incidentId": "I_A", "eqpId": "ETC_001",
                                           "observationId": "OBS_1", "occurredAt": "2026-12-01T09:01:00Z"}),
            result_item("comm:2", {"messageName": "S1F2", "incidentId": "I_A", "eqpId": "ETC_001",
                    "observationId": "OBS_2", "occurredAt": "2026-12-01T09:05:00Z", "causeObservationId": "OBS_1"})]
    with run_host() as host:
        # 조사가 이어서 읽는 자료는 모두 읽었고 기록이 없습니다.
        empty = dict.fromkeys(("tc.dlq.list", "tc.logs.equipment", "tc.deploys.history"), lambda _: ("EMPTY", [], [], EMPTY_META))
        typed_host(host, {"tc.commLogs.search": lambda _: ("SUCCESS", rows, [], EMPTY_META), **empty})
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
            assert "2026-12-01 18:01:00" in proven["text"] and "2026-12-01 18:05:00" in proven["text"]
            assert len(proven["citations"]) == 2
            assert {answer["citations"][number - 1]["location"]["rowId"] for number in proven["citations"]} == {"comm:1", "comm:2"}

            rows[1]["values"]["incidentId"] = "I_B"
            mixed = ask()
            assert mixed["status"] == "PARTIAL"
            assert all("관측의 원인입니다" not in sentence["text"] for sentence in mixed["payload"]["answer"]["sentences"])
            # 관계가 없는 관측은 조회 하나의 근거로 함께 보여 줍니다.
            assert len(mixed["payload"]["answer"]["citations"]) == 1
            assert "S1F1" in mixed["payload"]["answer"]["text"] and "S1F2" in mixed["payload"]["answer"]["text"]
