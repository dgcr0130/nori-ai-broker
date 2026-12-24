from uuid import UUID

import pytest

from nori_ai_broker.answers import shown_time

from classification_support import needs
from test_host_protocol1 import current_headers, run_host
from test_model_routing import run_job
from test_workflow import EMPTY_META, activate_workflow, hosted, result_item, stage, submit, typed_host

pytestmark = pytest.mark.postgres
START = "2026-12-01T09:00:00Z"
INITIAL_END = "2026-12-01T09:40:00Z"
LATEST = "2026-12-01T09:30:00Z"


@pytest.mark.parametrize("name", ["header", "tc"])
def test_retention_positive_or_blocks_dependent_transmission_and_keeps_independent_read(
    launch, registration_files, signers, database, receiver, egress, name,
):
    is_header = name == "header"
    signer = signers[0]
    equipment = "LINE_1" if is_header else "ETC_001"
    comm = "demo.comm.events" if is_header else "tc.commLogs.search"
    time_field = "observedAt" if is_header else "occurredAt"
    message_field = "summary" if is_header else "messageName"
    independent = "tc.eqp.getConnectionState"
    initial_period = START + "부터 " + INITIAL_END + "까지"
    # TC-0764와 같이 선행 조회와 그 시각을 쓰는 요청을 각각 명시합니다.
    question = (f"{equipment}의 {initial_period} 마지막 통신 시각을 알려 주세요. "
                f"그때부터 {INITIAL_END}까지 {equipment} 통신 로그를 보여 주세요")
    if not is_header:
        question += f"; {equipment} 연결 상태 알려줘"
    with run_host() as host:
        def communication(args):
            items = [result_item("comm:2", {time_field: LATEST, message_field: "PING"})]
            if is_header and args["from"] == LATEST:
                return "SUCCESS", items, [], EMPTY_META
            if is_header:
                return "SUCCESS", [result_item("comm:1", {time_field: "2026-12-01T09:15:00Z", message_field: "PONG"}), *items], [], EMPTY_META
            return "PARTIAL", items, ["RETENTION_UNVERIFIED"], {
                "missingRanges": [], "unverifiedRanges": [{"from": args["from"], "to": args["to"]}],
            }

        typed_host(host, {comm: communication, independent: lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}})
        ], [], EMPTY_META)})
        registration = hosted(registration_files, signer, host, name)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)

            requested = [(f"{equipment}의 {START}", "communications", (equipment,), ("T1",)),
                         ("그때부터", "communications", (equipment,), ("앞결과",))]
            if not is_header:
                requested.append((f"{equipment} 연결 상태", "connection", (equipment,)))
            receiver.structured = lambda payload: needs(payload, *requested)
            permissions = ["DEMO_READ", "DEMO_INCIDENT_READ"] if is_header else ["COMM_LOG_READ", "EQP_READ"]
            accepted = submit(api, signer, {"query": question}, permissions)
            assert api.run(run_job(api.app.state.jobs, egress), timeout=30)["id"] == UUID(accepted["jobId"])
            plan = stage(database, accepted["jobId"], "workflow.plan")
            assert plan["state"] == "CONFIRMED", plan["result"]
            gathered = stage(database, accepted["jobId"], "workflow.gather")["result"]
            assert [call["data"]["response_format"]["json_schema"]["name"] for call in receiver.accepted] == ["classification"]
            if is_header:
                assert len(host.calls) == 2 and host.calls[0]["arguments"] == {"resource": equipment, "from": START, "to": INITIAL_END}
                assert host.calls[1]["arguments"] == {"resource": equipment, "from": LATEST, "to": INITIAL_END}
                assert gathered["requirements"][1]["inputs"][0]["bindings"]["from"]["row"] == "comm:2"
                # 값만 물었으므로 서버가 답합니다. 앞의 요구에는 마지막 시각 하나만 나옵니다.
                answer = api.client.get(f"/v1/analyses/{accepted['jobId']}",
                                        headers=current_headers(signer, "reader", permissions)).json()["result"]["payload"]["answer"]
                assert any("마지막" in sentence["text"] and shown_time(LATEST) in sentence["text"] for sentence in answer["sentences"])
                assert not any("18:15:00" in sentence["text"] for sentence in answer["sentences"])
            else:
                assert sorted(call["toolId"] for call in host.calls) == sorted([comm, independent])
                assert gathered["requirements"][1]["inputs"][0]["status"] == "DEPENDENCY_UNVERIFIED"
                assert gathered["requirements"][2]["facts"]["connectionState"]["values"][0]["value"] == "ONLINE"
