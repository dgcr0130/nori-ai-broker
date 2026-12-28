"""모델 변경 요청이 실제 작업자와 DB를 거쳐 변경안과 답이 되기까지를 돌립니다. 이름과 값은 모두 지어낸 것입니다."""

import json
from uuid import UUID

import pytest

from nori_ai_broker import workflow
from nori_ai_broker.model_change import JOINED, SAVED_BY_USER
from nori_ai_broker.scheduler import KIND_STAGE

from classification_support import classification_question, needs
from model_change_case import CONTEXT, PROPOSAL, PROPOSE, PROPOSE_NEW, Tc, filled, item, new_model, output
from rag_support import process_job
from test_host_protocol1 import current_headers, run_host
from test_workflow import EMPTY_META, activate_workflow, hosted, result_item, stage, submit, typed_host

pytestmark = pytest.mark.postgres

RIGHTS = ["EQP_READ", "MODEL_READ", "MODEL_WRITE"]
QUESTION = "ASH_12 모델의 LOAD_WAIT 파라미터를 45로 바꿔 줘"
CARD = {"version": 1, "kind": "TC_MODEL_CHANGE", "proposalId": PROPOSAL, "expiresAt": "2026-12-26T09:00:00Z"}


def set_wait(value):
    return output(item("SET", "model-parameter", "LOAD_WAIT", value=value))


@pytest.fixture
def changing(launch, registration_files, signers, receiver, egress, database):
    """(api, tc, host, 묻기, 결과 읽기)입니다. `tc.kind`는 27B가 고른 부탁의 종류이고 `tc.reply`는 변경이나 새 모델 요청을 읽은 답입니다."""
    signer, tc = signers[0], Tc()
    tc.kind, tc.reply = "model", lambda document: set_wait("45")

    def structured(payload):
        columns = payload["response_format"]["json_schema"]["schema"]["properties"].keys()
        if "what" in columns:
            return {"what": tc.kind}
        if {"changes", "with_changes"} & columns:
            return tc.reply(json.loads(payload["messages"][1]["content"]))
        question = classification_question(payload)
        return needs(payload, (question, "UNSUPPORTED" if "줘" in question else "CLARIFY", ()))

    def called(tool):
        def reply(arguments):
            tc.calls.append((tool, arguments))
            status, items = tc.respond(tool, arguments)
            return status, [result_item(item["ref"], filled(item["values"])) for item in items], [], EMPTY_META
        return reply

    receiver.structured = structured
    with run_host() as host:
        typed_host(host, {tool: called(tool) for tool in (CONTEXT, PROPOSE, PROPOSE_NEW)})
        answered = host.reply

        def decide(path, body):
            """TC는 없는 모델의 조회를 보내기 전의 권한 판정에서 거절합니다."""
            status, result = answered(path, body)
            if path.endswith("/access-decisions") and body["purpose"] == "QUERY_SEND" and body["scopes"][0]["toolId"] == CONTEXT and (
                    tc.find(body["scopes"][0]["resourceId"]) is None):
                result["verdicts"] = ["DENY"] * len(body["scopes"])
            return status, result

        host.reply = decide
        registration = hosted(registration_files, signer, host, "tc")
        with launch(revision=registration, phase_one_admission=False) as api:
            assert api.run(activate_workflow(receiver, registration), timeout=30)

            def ask(question, conversation=None, rights=RIGHTS):
                return submit(api, signer, {"query": question}, rights, conversation=conversation)

            def read(job, rights=RIGHTS):
                return api.client.get(f"/v1/analyses/{job}", headers=current_headers(signer, "reader", rights)).json()

            yield api, tc, host, ask, read


def written(receiver, columns=frozenset({"changes", "with_changes"})):
    return [sent for sent in receiver.accepted if columns & sent["data"].get("response_format", {}).get("json_schema", {}).get(
        "schema", {}).get("properties", {}).keys()]


def test_a_request_becomes_a_proposal(changing, receiver, egress, database):
    api, tc, _, ask, read = changing
    job = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress), timeout=40)
    view = read(job)
    payload = view["result"]["payload"]
    assert view["jobStatus"] == "SUCCEEDED" and payload["proposal"] == CARD and payload["answer"]["text"].endswith(SAVED_BY_USER)
    assert [tool for tool, _ in tc.calls] == [CONTEXT, PROPOSE] and len(written(receiver)) == 1 == len(written(receiver, {"what"}))
    assert stage(database, job, KIND_STAGE)["result"]["structured"] == {"what": "model"}
    assert stage(database, job, "model-change.result")["result"]["status"] == "CREATED"


def test_a_short_answer_and_this_model_continue_the_conversation(changing, receiver, egress):
    api, tc, _, ask, read = changing
    tc.reply = lambda document: set_wait(document["conversation"][-1]["user"]) if len(document["conversation"]) > 1 else output(item("SET", "model-parameter", "LOAD_WAIT"))
    first = ask("ASH_12 모델의 LOAD_WAIT 파라미터 바꿔 줘")
    api.run(process_job(api, egress), timeout=40)
    assert "LOAD_WAIT의 새 값을" in read(first["jobId"])["result"]["payload"]["answer"]["text"]
    second = ask("60", first["conversationId"])
    api.run(process_job(api, egress), timeout=40)
    assert len(written(receiver, {"what"})) == 1  # 되물은 말에 답한 것은 다시 묻지 않습니다
    assert read(second["jobId"])["result"]["payload"]["proposal"] == CARD and tc.proposed[0][0]["cells"] == {"value": "60"}
    tc.reply = lambda document: set_wait("70")
    third = ask("이 모델의 LOAD_WAIT 파라미터를 70으로 바꿔 줘", first["conversationId"])
    api.run(process_job(api, egress), timeout=40)
    assert read(third["jobId"])["result"]["payload"]["proposal"] == CARD and tc.calls[-1][1]["model"] == "ASH_12"


def test_what_is_said_after_a_card_is_joined_into_one_card(changing, receiver, egress, database):
    """카드 뒤에 이어서 한 말은 앞의 변경까지 합친 카드 하나가 됩니다."""
    api, tc, _, ask, read = changing
    first = ask(QUESTION)
    api.run(process_job(api, egress), timeout=40)
    assert read(first["jobId"])["result"]["payload"]["proposal"] == CARD
    tc.kind = "follow"
    tc.reply = lambda document: output(item("SET", "model-parameter", "LOAD_WAIT", value="45"), item("SET", "model-parameter", "RETRY_MAX", value="5"))
    second = ask("RETRY_MAX도 5로 해 주세요", first["conversationId"])
    api.run(process_job(api, egress), timeout=40)
    view = read(second["jobId"])
    assert view["jobStatus"] == "SUCCEEDED" and view["result"]["payload"]["proposal"] == CARD and JOINED in view["result"]["payload"]["answer"]["text"]
    assert [change["name"] for change in tc.proposed[1]] == ["LOAD_WAIT", "RETRY_MAX"] and [tool for tool, _ in tc.calls] == [CONTEXT, PROPOSE] * 2
    assert len(written(receiver, {"what"})) == 2 == len(written(receiver))  # 종류와 변경을 말마다 한 번씩 묻습니다
    asked = json.loads(written(receiver)[1]["data"]["messages"][1]["content"])["conversation"]
    assert [next(iter(turn)) for turn in asked] == ["user", "proposed", "user"] and asked[0]["user"] == QUESTION
    assert stage(database, second["jobId"], KIND_STAGE)["result"]["structured"] == {"what": "follow"}


def test_a_worker_that_stopped_does_not_ask_the_model_twice(changing, receiver, egress, monkeypatch):
    api, tc, _, ask, read = changing
    confirm, stopped = workflow.confirm_dispatch, []

    async def stop_once(store, state):
        if written(receiver) and not stopped:
            stopped.append(state)
            raise ConnectionError("작업자가 멈췄습니다")
        return await confirm(store, state)

    monkeypatch.setattr(workflow, "confirm_dispatch", stop_once)
    job = ask(QUESTION)["jobId"]
    with pytest.raises((ConnectionError, ExceptionGroup)):
        api.run(process_job(api, egress), timeout=40)
    api.run(process_job(api, egress), timeout=40)
    assert stopped and len(written(receiver)) == 1 and len(tc.proposed) == 1 and read(job)["result"]["payload"]["proposal"] == CARD


def test_what_only_the_model_knows_is_a_change_becomes_a_proposal(changing, receiver, egress, database):
    """분류가 되물을 말로 읽어도, 27B가 모델 변경이라고 고르면 계획을 저장하기 전에 변경으로 고칩니다."""
    api, tc, _, ask, read = changing
    job = ask("ASH_12 모델의 LOAD_WAIT 파라미터는 45가 맞습니다. 그렇게 되어야 해요")["jobId"]
    api.run(process_job(api, egress), timeout=40)
    assert read(job)["result"]["payload"]["proposal"] == CARD and tc.proposed[0][0]["cells"] == {"value": "45"}
    assert [need["intent"] for need in stage(database, job, "workflow.plan")["result"]["requirements"]] == ["UNSUPPORTED"]


def test_what_the_model_calls_other_is_left_as_it_was(changing, receiver, egress, database):
    api, tc, _, ask, read = changing
    tc.kind = "other"
    job = ask("ASH_12 모델의 LOAD_WAIT 파라미터는 45가 맞습니다. 그렇게 되어야 해요")["jobId"]
    api.run(process_job(api, egress), timeout=40)
    assert "proposal" not in read(job)["result"]["payload"] and not tc.calls and "modelChange" not in stage(database, job, "workflow.plan")["result"]


@pytest.mark.parametrize("trouble", ["broken", "late"])
def test_without_the_kind_the_words_decide(changing, receiver, egress, database, monkeypatch, trouble):
    """27B가 종류를 답하지 못했거나 물을 시간이 없으면, 작업을 실패로 끝내지 않고 낱말만으로 진행합니다."""
    api, tc, _, ask, read = changing
    if trouble == "broken":
        tc.kind = "모름"
    else:
        monkeypatch.setattr(workflow, "KIND_WAIT_SECONDS", 10_000)
    job = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress), timeout=40)
    view = read(job)
    assert view["jobStatus"] == "SUCCEEDED" and view["result"]["payload"]["proposal"] == CARD and stage(database, job, KIND_STAGE)["state"] == "FAILED"
    assert len(written(receiver, {"what"})) == (1 if trouble == "broken" else 0)


def test_a_worker_that_stopped_after_the_kind_does_not_ask_it_twice(changing, receiver, egress, monkeypatch):
    api, tc, _, ask, read = changing
    confirm, stopped = workflow.confirm_dispatch, []

    async def stop_once(store, state):
        if written(receiver, {"what"}) and not stopped:
            stopped.append(state)
            raise ConnectionError("작업자가 멈췄습니다")
        return await confirm(store, state)

    monkeypatch.setattr(workflow, "confirm_dispatch", stop_once)
    job = ask(QUESTION)["jobId"]
    with pytest.raises((ConnectionError, ExceptionGroup)):
        api.run(process_job(api, egress), timeout=40)
    api.run(process_job(api, egress), timeout=40)
    assert stopped and len(written(receiver, {"what"})) == 1 == len(written(receiver)) and len(tc.proposed) == 1 and read(job)["result"]["payload"]["proposal"] == CARD


def _new_model(document):
    return new_model("WET_9", comm="SOCKET", more=True) if document.get("new") else output(item("ADD", "model-parameter", "MIX_SEC", value="7"))


def test_a_new_model_is_read_in_two_steps_and_proposed_once(changing, receiver, egress, database, monkeypatch):
    """둘째 물음을 보낸 뒤 작업자가 멈춰도 두 물음을 다시 보내지 않습니다."""
    api, tc, _, ask, read = changing
    tc.reply, confirm, stopped = _new_model, workflow.confirm_dispatch, []

    async def stop_once(store, state):
        if len(written(receiver)) == 2 and not stopped:
            stopped.append(state)
            raise ConnectionError("작업자가 멈췄습니다")
        return await confirm(store, state)

    monkeypatch.setattr(workflow, "confirm_dispatch", stop_once)
    job = ask("SOCKET 방식 새 모델 WET_9 만들고 MIX_SEC 파라미터를 7로 넣어 줘")["jobId"]
    with pytest.raises((ConnectionError, ExceptionGroup)):
        api.run(process_job(api, egress), timeout=40)  # 첫 물음 뒤에 차례를 기다리며 자리를 내놓을 수 있습니다
    api.run(process_job(api, egress), timeout=40)
    view = read(job)
    assert stopped and len(written(receiver)) == 2 and view["result"]["payload"]["proposal"] == CARD and not tc.proposed
    assert [made["model"] for made in tc.created] == ["WET_9"] and tc.created[0]["spec"]["changes"][0]["name"] == "MIX_SEC"
    assert "WET_9_T01_kim" in view["result"]["payload"]["answer"]["text"] and stage(database, job, "model-change.new")["state"] == "CONFIRMED"


def test_a_late_request_is_not_sent(changing, receiver, egress, monkeypatch):
    api, tc, _, ask, read = changing
    monkeypatch.setattr(workflow, "CHANGE_WAIT_SECONDS", 10_000)
    job = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress), timeout=40)
    view = read(job)
    assert view["jobStatus"] == "FAILED" and view["result"]["errorCode"] == "LLM_UNAVAILABLE" and not written(receiver) and not tc.proposed
    assert "변경안을 만들지 못했습니다" in view["result"]["payload"]["answer"]["text"] and "proposal" not in view["result"]["payload"]


def test_a_reader_without_the_write_permission_gets_no_proposal(changing, receiver, egress):
    api, tc, _, ask, read = changing
    rights = ["EQP_READ", "MODEL_READ"]
    job = ask(QUESTION, rights=rights)["jobId"]
    api.run(process_job(api, egress), timeout=40)
    assert "권한이 없어" in read(job, rights)["result"]["payload"]["answer"]["text"] and not tc.calls and not written(receiver)


def test_a_permission_lost_before_the_answer_hides_the_card(changing, egress, database):
    api, tc, host, ask, read = changing
    original = host.reply

    def reply(path, body):
        status, result = original(path, body)
        if path.endswith("/access-decisions") and body["purpose"] == "RESULT_COMMIT":
            result["verdicts"] = ["DENY"] * len(body["scopes"])
        return status, result

    host.reply = reply
    job = ask(QUESTION)["jobId"]
    api.run(process_job(api, egress), timeout=40)
    saved = database.admin.execute("SELECT result FROM broker.job WHERE id = %s", (UUID(job),)).fetchone()["result"]
    assert len(tc.proposed) == 1 and "proposal" not in saved["payload"] and "보여 드릴 수 없습니다" in saved["payload"]["answer"]["text"]
