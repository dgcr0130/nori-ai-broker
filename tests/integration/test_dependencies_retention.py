import json
from uuid import UUID

import pytest

from conftest import classification, explicit, need, span
from test_host_protocol1 import run_host
from test_model_routing import run_job
from test_workflow import EMPTY_META, activate_workflow, hosted, result_item, stage, submit, typed_host

pytestmark = pytest.mark.postgres
START = "2026-12-01T09:00:00Z"
INITIAL_END = "2026-12-01T09:40:00Z"
LATEST = "2026-12-01T09:30:00Z"


def offset_inputs(question, offset=True):
    start = {"kind": "DEPENDENCY", "binding": {"producerNeed": 0, "output": "occurredAt",
                                             "selector": "LATEST", "offsetSpan": None}}
    if offset:
        end = {"kind": start["kind"], "binding": start["binding"] | {"offsetSpan": span(question, "10분")}}
    else:
        end = {"kind": "EXPLICIT", "span": span(question, "2026-12-01T10:00:00Z")}
    return {"kind": "DEPENDENCY", "from": start, "to": end}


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
    question = f"{equipment} {initial_period} 마지막 통신 시각부터 10분간 다시 조회해 줘"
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

            def respond(payload):
                masked = json.loads(payload["messages"][1]["content"])["question"]
                target = explicit(masked, equipment)
                base = need(masked, "communications", ["occurredAt"], text=equipment + " " + initial_period + " 마지막 통신 시각",
                            target=target, period=initial_period)
                following = need(masked, "communications", ["communications"], text="10분간 다시 조회해 줘",
                                 target=target, ref=offset_inputs(masked), dependencies=[0])
                if is_header:
                    return classification(base, following)
                return classification(base, following, need(masked, "connection", ["connectionState"],
                                                              text="연결 상태 알려줘", target=target))

            receiver.structured = respond
            permissions = ["DEMO_READ", "DEMO_INCIDENT_READ"] if is_header else ["COMM_LOG_READ", "EQP_READ"]
            accepted = submit(api, signer, {"query": question}, permissions)
            assert api.run(run_job(api.app.state.jobs, egress), timeout=30)["id"] == UUID(accepted["jobId"])
            plan = stage(database, accepted["jobId"], "workflow.plan")
            assert plan["state"] == "CONFIRMED", plan["result"]
            gathered = stage(database, accepted["jobId"], "workflow.gather")["result"]
            assert [call["data"]["response_format"]["json_schema"]["name"] for call in receiver.accepted] == ["classification", "writing"]
            if is_header:
                assert len(host.calls) == 2 and host.calls[0]["arguments"] == {"resource": equipment, "from": START, "to": INITIAL_END}
                assert host.calls[1]["arguments"] == {"resource": equipment, "from": LATEST, "to": INITIAL_END}
                assert gathered["requirements"][1]["inputs"][0]["bindings"]["from"]["row"] == "comm:2"
                writing = json.loads(receiver.accepted[-1]["data"]["messages"][1]["content"])["facts"]
                times = [fact for fact in writing if fact["requirement"] == gathered["requirements"][0]["id"]]
                assert len(times) == 1 and times[0]["claim"]["value"] == LATEST
                assert "마지막" in times[0]["text"]
            else:
                assert sorted(call["toolId"] for call in host.calls) == sorted([comm, independent])
                assert gathered["requirements"][1]["inputs"][0]["status"] == "DEPENDENCY_UNVERIFIED"
                assert gathered["requirements"][2]["facts"]["connectionState"]["values"][0]["value"] == "ONLINE"
