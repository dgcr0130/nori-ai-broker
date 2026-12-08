import json
from uuid import uuid4

import pytest

from conftest import classification, explicit, need
from rag_support import DOC_READ, approved_runtime, registration_for
from test_host_protocol1 import current_headers, run_host
from test_model_routing import run_job
from test_workflow import EMPTY_META, activate_workflow, result_item, submit, typed_host

pytestmark = pytest.mark.postgres


def test_required_tool_and_general_help_keep_wire_options(launch, registration_files, signers, receiver, egress):
    signer = signers[0]
    rights = ["EQP_READ", *DOC_READ]

    def respond(payload):
        question = json.loads(payload["messages"][1]["content"])["question"]
        if question == "안녕하세요":
            return classification(need(question, "GENERAL_HELP", [], action="HELP"))
        if question == "설비 작동 사용법":
            return classification(need(question, "howTo", ["guidance"], action="HOW_TO"))
        return classification(need(question, "connection", ["connectionState"], target=explicit(question, "ETC_001")))

    receiver.structured = respond
    with run_host() as host:
        typed_host(host, {"tc.eqp.getConnectionState": lambda args: ("SUCCESS", [
            result_item(args["eqp"], {"runtimeState": {"connectionState": "ONLINE"}}),
        ], [], EMPTY_META)})
        registration = registration_for(registration_files, signer, host)
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration, config=approved_runtime(receiver, registration)), timeout=30)
            for query, options, expected, code, roles in (
                ("ETC_001 연결 상태", {"allowTools": False}, "FAILED", "PLAN_INVALID", ["classification"]),
                ("설비 작동 사용법", {"allowKnowledge": False}, "FAILED", "PLAN_INVALID", ["classification"]),
                ("안녕하세요", {"allowTools": False, "allowKnowledge": False}, "SUCCESS", None, ["classification"]),
                ("ETC_001 연결 상태", {"allowKnowledge": False}, "SUCCESS", None, ["classification", "writing"]),
            ):
                accepted = submit(api, signer, {"query": query, "options": options}, rights)
                start = len(receiver.accepted)
                api.run(run_job(api.app.state.jobs, egress), timeout=30)
                result = api.client.get(f"/v1/analyses/{accepted['jobId']}", headers=current_headers(signer, "reader", rights)).json()
                assert (result["result"]["status"], result["result"]["errorCode"]) == (expected, code)
                assert [row["data"]["response_format"]["json_schema"]["name"] for row in receiver.accepted[start:]] == roles
            assert len(host.calls) == 1


@pytest.mark.parametrize("direction", ["absent-null", "null-value", "value-absent"])
def test_wire_distinguishes_absent_null_and_boolean_replay(launch, signers, direction):
    signer = signers[0]
    options = {"absent": {}, "null": {"allowTools": None}, "value": {"allowTools": False}}
    first, second = direction.split("-")
    with launch() as api:
        key = str(uuid4())
        request = {"query": "같은 질문", "options": options[first]}
        accepted = submit(api, signer, request, [], key=key)
        assert accepted == submit(api, signer, request, [], key=key)
        headers = signer.headers(claims=signer.claims("reader", delegation=True), key=key)
        changed = api.client.post("/v1/query", headers=headers, json=request | {"options": options[second]})
        assert changed.status_code == 409 and changed.json()["error"] == "IDEMPOTENCY_KEY_CONFLICT"
