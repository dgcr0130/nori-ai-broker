"""종류마다 변경안이 만들어지는 길과, broker가 정하는 규칙입니다. 이름과 값은 모두 지어낸 것입니다."""

import json

import pytest

from model_change_case import MODELS, RULES, Made, Store, Tc, ask, compact, cond, flow, item, link, mdf, output, put, when

P, SOCKET, MES, SECS, FLOW, MDF, DCOP = "model-parameter", "socket-message", "mes-message", "secs-message", "workflow", "mdf", "dcop-itemes"
TYPE, REPORT, EVENT, GROUP, REGISTER = "variableides", "reportides", "eventides", "plc-group", "plc-register"


def row(comm, node, name, owner=None):
    return next(made for made in MODELS[comm] if (made.node, made.name) == (node, name) and owner in {None, made.owner})


def cells(change):
    """JSON 글자 칸을 읽은 값으로 바꾼 칸입니다."""
    return {column: json.loads(value) if value and column in {"workflowFilter", "actionDataIndex", "dcopItems", "fields"} else value for column, value in change["cells"].items()}


def run(monkeypatch, question, *items, comm="SOCKET", tc=None, prior=None):
    store = Store(tc or Tc(comm), output(*items))
    return ask(monkeypatch, question, store, prior=prior), store


def made(monkeypatch, question, *items, comm="SOCKET", tc=None):
    """만들어진 변경들과 답 글입니다."""
    result, store = run(monkeypatch, question, *items, comm=comm, tc=tc)
    assert result["status"] == "CREATED", result["text"]
    return store.tc.proposed[0], result["text"]


def asked(monkeypatch, question, *items, comm="SOCKET", tc=None):
    """변경안을 만들지 않은 답 글입니다."""
    result, store = run(monkeypatch, question, *items, comm=comm, tc=tc)
    assert result["status"] in {"ASK", "REJECTED"} and result["proposal"] is None and not store.tc.proposed, result["text"]
    assert "저장한 것은 없습니다" in result["text"]
    return result["status"], result["text"]


# ---------------------------------------------------------------- Flow의 조건

LOT_END = when("result", "equals", "OK")
MODEL = Tc(rows=[Made(SOCKET, name) for name in ("ONE", "ALL", "ANY", "FREE")] + [
    flow("ONE", "A", when={"and": [LOT_END]}), flow("ALL", "A", when={"and": [LOT_END, when("qty", "greater_than", 0)]}),
    flow("ANY", "A", when={"or": [{"and": [when("slot", "equals", "S1"), when("kind", "equals", "A")]}, when("manual", "equals", "Y")]}), flow("FREE", "A"),
])


def model():
    return Tc(rows=MODEL.rows)


@pytest.mark.parametrize(("question", "name", "part", "expected"), [
    ("ASH_12 모델 ONE Flow는 slot이 S2일 때만 돌게 해 줘", "ONE", cond("ADD", "slot", "S2"), {"and": [LOT_END, when("slot", "equals", "S2")]}),
    ("ASH_12 모델 ANY Flow는 qty가 5 이상일 때만 돌게 해 줘", "ANY", cond("ADD", "qty", "5", test="greater_than_or_equal"),
     {"and": [MODEL.rows[6].cells, when("qty", "greater_than_or_equal", 5)]}),
    ("ASH_12 모델 ONE Flow를 지금 조건 또는 manual이 Y여도 돌게 바꿔 줘", "ONE", cond("ADD", "manual", "Y", by="OR"), {"or": [{"and": [LOT_END]}, when("manual", "equals", "Y")]}),
    ("ASH_12 모델 FREE Flow에 slot이 S2인 조건 추가", "FREE", cond("ADD", "slot", "S2"), {"and": [when("slot", "equals", "S2")]}),
    ("ASH_12 모델 ANY Flow 조건에서 slot S1을 S9로 바꿔 줘", "ANY", cond("SET", "slot", "S9", old="S1"),
     {"or": [{"and": [when("slot", "equals", "S9"), when("kind", "equals", "A")]}, when("manual", "equals", "Y")]}),
    ("ASH_12 모델 ANY Flow 조건에서 kind 빼 줘", "ANY", cond("REMOVE", "kind"), {"or": [{"and": [when("slot", "equals", "S1")]}, when("manual", "equals", "Y")]}),
    ("ASH_12 모델 ONE Flow에서 result 조건 삭제해 줘", "ONE", cond("REMOVE", "result"), None),
    ("ASH_12 모델 ALL Flow 조건 전부 지워 줘", "ALL", cond("REMOVE", "*"), None),
    ("ASH_12 모델 ONE Flow result 조건에 WARN도 추가해 줘", "ONE", cond("ADD_VALUE", "result", "WARN"), {"and": [when("result", "in", ["OK", "WARN"])]}),
    ("ASH_12 모델 ONE Flow를 result가 OK이거나 WARN이면 돌게 바꿔 줘", "ONE", cond("SET", "result", "OK", "WARN", test="in", old="OK"), {"and": [when("result", "in", ["OK", "WARN"])]}),
    ("ASH_12 모델 ONE Flow는 lotId 앞 2글자가 TT인 것만 처리하게 해 줘", "ONE", cond("ADD", "lotId", "TT", test="contains", via=["substringleft(2)"]),
     {"and": [LOT_END, when("lotId", "equals", "TT", transforms=["substringleft(2)"])]}),
    ("ASH_12 모델 ONE Flow에 metadata.toolId가 T1인 조건 추가", "ONE", cond("ADD", "metadata.toolId", "T1"), {"and": [LOT_END, when("toolId", "equals", "T1", "metadata")]}),
    ("ASH_12 모델 ONE Flow에 data.toolId가 T1인 조건 추가", "ONE", cond("ADD", "data.toolId", "T1"), {"and": [LOT_END, when("toolId", "equals", "T1")]}),
])
def test_a_condition_keeps_the_others(monkeypatch, question, name, part, expected):
    """규칙 7·8: 나머지 조건은 그대로 두고 "그리고"와 "또는"을 가려 묶습니다."""
    if expected and isinstance(expected.get("and", [None])[0], dict) and "workflowFilter" in expected["and"][0]:
        expected = {"and": [json.loads(expected["and"][0]["workflowFilter"]), *expected["and"][1:]]}
    (change,), _ = made(monkeypatch, question, item("SET", FLOW, name, part), tc=model())
    assert (change["op"], change["node"], change["name"], change["workflowName"]) == ("SET", FLOW, name, "WORK") and cells(change) == {"workflowFilter": expected}


def test_two_new_conditions_can_be_joined_by_or(monkeypatch):
    question = "ASH_12 모델 FREE Flow에 조건 넣어 줘. qty가 3 이상이거나 code가 E9인 경우"
    (change,), text = made(monkeypatch, question, item("SET", FLOW, "FREE", cond("ADD", "qty", "3", test="greater_than_or_equal"), cond("ADD", "code", "E9", by="OR")), tc=model())
    assert cells(change) == {"workflowFilter": {"or": [when("qty", "greater_than_or_equal", 3), when("code", "equals", "E9")]}} and "또는" in text


@pytest.mark.parametrize(("question", "name", "part", "said"), [
    ("ASH_12 모델 ONE Flow에 slot 조건 추가해 줘", "ONE", cond("ADD", "slot", "S1"), "slot 조건의 값을"),  # 지어낸 값
    ("ASH_12 모델 ONE Flow에 S1 조건 추가해 줘", "ONE", cond("ADD", "slotNo", "S1"), "경로를 글자 그대로"),  # 지어낸 경로
    ("ASH_12 모델 ONE Flow에 qty 5 조건 추가해 줘", "ONE", cond("ADD", "qty", "5", test="greater_than"), "어떻게 비교할지"),  # 말하지 않은 비교
    ("ASH_12 모델 ONE Flow에 slot이 S1이 아닐 때만 돌게 해 줘", "ONE", cond("ADD", "slot", "S1", test="equals"), "어떻게 비교할지"),  # 거꾸로 읽은 비교
    ("ASH_12 모델 ONE Flow에 qty 3 이상, size 5 이하 조건 추가", "ONE", cond("ADD", "qty", "3", test="less_than_or_equal"), "어떻게 비교할지"),  # 다른 값의 비교
    ("ASH_12 모델 ONE Flow에서 slot 조건 빼 줘", "ONE", cond("REMOVE", "slot"), "slot 조건이 없습니다"),
    ("ASH_12 모델 ONE Flow에 result가 NG인 조건 추가해 줘", "ONE", cond("ADD", "result", "NG"), "조건이 이미 있습니다"),  # 함께 참일 수 없는 조건
    ("ASH_12 모델 ONE Flow에 result가 OK인 조건 추가해 줘", "ONE", cond("ADD", "result", "OK"), "조건이 이미 있습니다"),
    ("ASH_12 모델 ALL Flow에서 조건 하나 빼 줘", "ALL", cond("REMOVE", "*"), "어느 조건을 뺄지"),
    ("ASH_12 모델 ONE Flow에 slot이 S1이거나 S2일 때만 돌게 해 줘", "ONE", cond("ADD", "slot", "S1"), "하나만 만족"),  # "이거나"가 빠진 답
    ("ASH_12 모델 ONE Flow는 lotId 앞 2글자가 TT인 것만 처리하게 해 줘", "ONE", cond("ADD", "lotId", "TT", via=["upper"]), "어떻게 다듬어"),  # 말하지 않은 변환
])
def test_an_unclear_condition_is_asked(monkeypatch, question, name, part, said):
    assert said in asked(monkeypatch, question, item("SET", FLOW, name, part), tc=model())[1]


def test_a_condition_that_can_be_two_is_asked(monkeypatch):
    twice = Tc(rows=[Made(SOCKET, "TWO"), flow("TWO", "A", when={"or": [{"and": [when("slot", "equals", "S1"), when("k", "equals", "A")]}, {"and": [when("slot", "equals", "S2"), when("k", "equals", "B")]}]})])
    assert "slot 조건이 2개" in asked(monkeypatch, "ASH_12 모델 TWO Flow의 slot 조건을 S7로 바꿔 줘", item("SET", FLOW, "TWO", cond("SET", "slot", "S7")), tc=twice)[1]
    twice = Tc(rows=twice.rows)
    (change,), _ = made(monkeypatch, "ASH_12 모델 TWO Flow의 slot S2 조건을 S7로 바꿔 줘", item("SET", FLOW, "TWO", cond("SET", "slot", "S7", old="S2")), tc=twice)
    assert cells(change)["workflowFilter"]["or"][1]["and"][0]["expected"] == "S7" and cells(change)["workflowFilter"]["or"][0]["and"][0]["expected"] == "S1"


@pytest.mark.parametrize(("expected", "value", "sent"), [("0", "7", "7"), (0, "7", 7), (True, "false", False)])
def test_a_compared_value_has_the_type_the_model_uses(monkeypatch, expected, value, sent):
    """실행기는 자료형까지 견주므로 같은 경로의 지금 값과 같은 자료형으로 보냅니다."""
    tc = Tc(rows=[Made(SOCKET, "A_1"), Made(SOCKET, "B_1"), flow("A_1", "A", when={"and": [when("code", "equals", expected)]}), flow("B_1", "A")])
    (change,), _ = made(monkeypatch, f"ASH_12 모델 B_1 Flow에 code가 {value}인 조건 추가", item("SET", FLOW, "B_1", cond("ADD", "code", value)), tc=tc)
    assert cells(change)["workflowFilter"] == {"and": [when("code", "equals", sent)]}


def test_a_path_used_in_one_place_only_keeps_that_place(monkeypatch):
    (change,), _ = made(monkeypatch, "ASH_12 모델 TRAY_OUT Flow에 eventName이 CHANGED인 조건 추가", item("SET", FLOW, "TRAY_OUT", cond("ADD", "eventName", "CHANGED")))
    assert cells(change)["workflowFilter"]["and"][1] == when("eventName", "equals", "CHANGED", "metadata")


# ---------------------------------------------------------------- Flow의 필드와 연결

@pytest.mark.parametrize(("question", "part", "changed"), [
    ("ASH_12 모델 JOB_START Flow에 slotNo 필드 추가", put("ADD", "slotNo"), {"slotNo": "slotNo"}),
    ("ASH_12 모델 JOB_START Flow에 lot 필드를 data.lotId로 추가", put("ADD", "lot", "data.lotId"), {"lot": "lotId"}),
    ("ASH_12 모델 JOB_START Flow에 lineId 필드를 metadata.lineId로 추가", put("ADD", "lineId", "metadata.lineId"), {"lineId": {"from": "metadata", "path": "lineId"}}),
    ("ASH_12 모델 JOB_START Flow의 recipe 필드는 ppid에서 읽게 바꿔 줘", put("SET", "recipe", "ppid"), {"recipe": {"from": "data", "path": "ppid", "transforms": ["trim"]}}),
    ("ASH_12 모델 JOB_START Flow의 jobId 필드는 workId에서 읽게 바꿔 줘", put("SET", "jobId", "workId"), {"jobId": "workId"}),
    ("ASH_12 모델 JOB_START Flow에서 tool 필드 빼 줘", put("REMOVE", "tool"), {"tool": None}),
])
def test_a_field_is_edited_alone(monkeypatch, question, part, changed):
    """규칙 9: 새 필드는 경로 글자이고, 지금 있는 필드의 모양과 나머지 필드는 그대로입니다."""
    now = json.loads(row("SOCKET", FLOW, "JOB_START").cells["actionDataIndex"])
    expected = now | {"fields": {name: value for name, value in (now["fields"] | changed).items() if value is not None}}
    (change,), text = made(monkeypatch, question, item("SET", FLOW, "JOB_START", part))
    assert cells(change) == {"actionDataIndex": expected} and "{" not in text


@pytest.mark.parametrize(("question", "part", "said"), [
    ("ASH_12 모델 JOB_START Flow에 필드 하나 추가해 줘", put("ADD", "slotNo"), "필드의 이름을"),
    ("ASH_12 모델 JOB_START Flow에 slotNo 필드 추가해 줘", put("ADD", "slotNo", "slotNumber"), "경로를 글자 그대로"),
    ("ASH_12 모델 JOB_START Flow에 jobId 필드 추가해 줘", put("ADD", "jobId"), "필드가 이미 있습니다"),
    ("ASH_12 모델 JOB_START Flow의 slotNo 필드를 portNo로 바꿔 줘", put("SET", "slotNo", "portNo"), "slotNo 필드가 없습니다"),
    ("ASH_12 모델 JOB_START Flow에서 slotNo 필드 빼 줘", put("REMOVE", "slotNo"), "slotNo 필드가 없습니다"),
    ("ASH_12 모델 JOB_START Flow의 jobId 필드 바꿔 줘", put("SET", "jobId"), "값의 경로를"),
])
def test_an_unclear_field_is_asked(monkeypatch, question, part, said):
    assert said in asked(monkeypatch, question, item("SET", FLOW, "JOB_START", part))[1]


def test_dcop_links_are_added_and_removed(monkeypatch):
    (change,), text = made(monkeypatch, "ASH_12 모델 JOB_START Flow에 GAS_RATE DCOP 연결해 줘", item("SET", FLOW, "JOB_START", link("ADD", "GAS_RATE")))
    assert cells(change) == {"dcopItems": ["GAS_RATE", "OVEN_TEMP"]} and "DCOP GAS_RATE 연결" in text
    (change,), _ = made(monkeypatch, "ASH_12 모델 JOB_START Flow에서 OVEN_TEMP DCOP 연결 끊어 줘", item("SET", FLOW, "JOB_START", link("REMOVE", "OVEN_TEMP")))
    assert cells(change) == {"dcopItems": None}
    assert "이미 연결" in asked(monkeypatch, "ASH_12 모델 JOB_START Flow에 OVEN_TEMP DCOP 연결해 줘", item("SET", FLOW, "JOB_START", link("ADD", "OVEN_TEMP")))[1]
    # 모델에 없는 항목은 TC가 거절한 이유를 전합니다
    status, text = asked(monkeypatch, "ASH_12 모델 JOB_START Flow에 AIR_RATE DCOP 연결해 줘", item("SET", FLOW, "JOB_START", link("ADD", "AIR_RATE")))
    assert status == "REJECTED" and "'AIR_RATE'이 없습니다" in text


def test_the_mdf_message_of_a_flow_is_changed(monkeypatch):
    (change,), text = made(monkeypatch, "ASH_12 모델 JOB_START Flow의 MDF 메시지를 REPLY_EQP로 바꿔 줘", item("SET", FLOW, "JOB_START", mdfTemplateName="REPLY_EQP"))
    now = json.loads(row("SOCKET", FLOW, "JOB_START").cells["actionDataIndex"])
    assert cells(change) == {"actionDataIndex": now | {"mdfTemplateName": "REPLY_EQP"}} and "START_MES → REPLY_EQP" in text


# ---------------------------------------------------------------- Flow의 행과 업무

def test_a_new_flow_needs_an_action_and_an_owner(monkeypatch):
    """규칙 2·5: 말하지 않은 action과 업무는 되묻습니다. 업무가 하나뿐이면 그 업무입니다."""
    question = "ASH_12 모델에 HB_CHECK 메시지를 처리하는 Flow 추가해 줘"
    assert "업무 이름을" in asked(monkeypatch, question, item("ADD", FLOW, "HB_CHECK"))[1]
    assert "action을 알려 주세요" in asked(monkeypatch, question, item("ADD", FLOW, "HB_CHECK"), tc=model())[1]
    (change,), _ = made(monkeypatch, f"{question} 업무는 WORK, action은 SAVE_HB", item("ADD", FLOW, "HB_CHECK", owner="WORK", actionName="SAVE_HB"))
    assert (change["op"], change["workflowName"], change["cells"], change["like"]) == ("ADD", "WORK", {"actionName": "SAVE_HB"}, None)
    single = Tc(rows=[Made(SOCKET, "A_1"), Made(SOCKET, "B_1"), flow("A_1", "A", owner="ONLY")])
    (change,), _ = made(monkeypatch, "ASH_12 모델에 B_1 Flow를 action SAVE로 추가해 줘", item("ADD", FLOW, "B_1", actionName="SAVE"), tc=single)
    assert change["workflowName"] == "ONLY"
    assert "action을" in asked(monkeypatch, "ASH_12 모델에 B_1 Flow 추가해 줘", item("ADD", FLOW, "B_1"), tc=Tc(rows=single.rows))[1]


def test_a_flow_in_two_works_is_asked(monkeypatch):
    question = "ASH_12 모델 STATE_REP Flow의 action을 KEEP으로 바꿔 줘"
    assert "WORK·ALERT에 모두 있습니다" in asked(monkeypatch, question, item("SET", FLOW, "STATE_REP", owner="WORK", actionName="KEEP"))[1]  # 27B가 고른 업무는 근거가 아닙니다
    (change,), _ = made(monkeypatch, f"{question} ALERT 업무야", item("SET", FLOW, "STATE_REP", owner="ALERT", actionName="KEEP"))
    assert change["workflowName"] == "ALERT"
    (change,), _ = made(monkeypatch, "ASH_12 모델에서 WATCH_STATE를 부르는 STATE_REP Flow를 지워 줘", item("REMOVE", FLOW, "STATE_REP"))
    assert (change["op"], change["workflowName"], change["cells"]) == ("REMOVE", "ALERT", {})


def test_a_message_made_like_another_brings_its_flows(monkeypatch):
    """규칙 6: 메시지 한 행과 Y를 처리하는 Flow마다 한 행이고, 말하지 않은 칸은 적지 않습니다."""
    changes, text = made(monkeypatch, "ASH_12 모델에 STATE_REP처럼 MODE_REP 메시지 추가해 줘", item("ADD", SOCKET, "MODE_REP", same_as="STATE_REP"))
    assert [(change["node"], change["workflowName"], change["like"], change["cells"]) for change in changes] == [
        (SOCKET, None, {"workflowName": None, "type": None, "name": "STATE_REP"}, {}), (FLOW, "WORK", {"workflowName": "WORK", "type": None, "name": "STATE_REP"}, {}),
        (FLOW, "ALERT", {"workflowName": "ALERT", "type": None, "name": "STATE_REP"}, {})]
    assert "STATE_REP의 내용을 본뜸" in text and not any(change["node"] == MDF for change in changes)
    changes, _ = made(monkeypatch, "ASH_12 모델에 STATE_REP처럼 MODE_REP 메시지만 추가해 줘", item("ADD", SOCKET, "MODE_REP", same_as="STATE_REP"))
    assert [change["node"] for change in changes] == [SOCKET]
    changes, _ = made(monkeypatch, "ASH_12 모델에 START_MES MDF랑 똑같이 END_MES MDF 추가해 줘", item("ADD", MDF, "END_MES", same_as="START_MES"))
    assert [(change["node"], change["like"]["name"], change["cells"]) for change in changes] == [(MDF, "START_MES", {})]


def test_a_row_to_copy_must_be_said_and_exist(monkeypatch):
    changes, _ = made(monkeypatch, "ASH_12 모델에 MODE_REP 소켓 메시지 추가해 줘", item("ADD", SOCKET, "MODE_REP", same_as="STATE_REP"))
    assert [change["like"] for change in changes] == [None]
    assert "NO_ROW가 이 모델에 없습니다" in asked(monkeypatch, "ASH_12 모델에 NO_ROW처럼 MODE_REP 소켓 메시지 추가해 줘", item("ADD", SOCKET, "MODE_REP", same_as="NO_ROW"))[1]


# ---------------------------------------------------------------- 메시지와 있는지 없는지

@pytest.mark.parametrize(("comm", "question", "reply", "node"), [
    ("SOCKET", "ASH_12 모델에서 HB_CHECK 메시지 지워 줘", item("REMOVE", MES, "HB_CHECK"), SOCKET), ("SOCKET", "ASH_12 모델 LOT_END 메시지 설명을 끝으로 바꿔 줘", item("SET", SOCKET, "LOT_END", description="끝"), MES),
    ("SECS", "ASH_12 모델에 S2F41 메시지 추가", item("ADD", MES, "S2F41"), SECS), ("SOCKET", "ASH_12 모델에 소켓 쪽 메시지로 NEW_1 추가", item("ADD", SOCKET, "NEW_1"), SOCKET),
])
def test_the_table_of_a_message_follows_the_model_and_the_name(monkeypatch, comm, question, reply, node):
    """규칙 3"""
    assert made(monkeypatch, question, reply, comm=comm)[0][0]["node"] == node


def test_a_missing_name_and_a_held_name_are_told(monkeypatch):
    """규칙 4: 없는 이름은 만들라는 말과 값이 있을 때만 더하고, 있는 이름은 이미 있다고 알립니다."""
    status, text = asked(monkeypatch, "ASH_12 모델 LOAD_WAITS 파라미터를 9로 바꿔 줘", item("SET", P, "LOAD_WAITS", value="9"))
    assert status == "ASK" and "LOAD_WAITS는 이 모델에 없습니다" in text and "LOAD_WAIT" in text.replace("LOAD_WAITS", "")
    assert made(monkeypatch, "ASH_12 모델에 MIX_SEC 파라미터를 9로 추가해 줘", item("SET", P, "MIX_SEC", value="9"))[0][0]["op"] == "ADD"
    for reply in (item("ADD", P, "RETRY_MAX", value="9"), item("SET", P, "RETRY_MAX", value="9")):  # 27B가 수정으로 바꿔 적어도 같습니다
        status, text = asked(monkeypatch, "ASH_12 모델에 RETRY_MAX 파라미터를 9로 추가해 줘", reply)
        assert status == "REJECTED" and "RETRY_MAX는 이미 있습니다" in text
    changes, _ = made(monkeypatch, "ASH_12 모델 LOAD_WAIT는 9, 그리고 MIX_SEC 파라미터는 새로 넣고 값은 7", item("SET", P, "LOAD_WAIT", value="9"), item("ADD", P, "MIX_SEC", value="7"))
    assert [change["op"] for change in changes] == ["SET", "ADD"]


@pytest.mark.parametrize(("question", "reply", "sent"), [
    ("ASH_12 모델 REPLY_WAIT 파라미터를 7초로 바꿔 줘", item("SET", P, "REPLY_WAIT", value="7"), "7000"),
    ("ASH_12 모델 REPLY_WAIT 파라미터를 12,500으로 바꿔 줘", item("SET", P, "REPLY_WAIT", value="12,500"), "12500"),
])
def test_a_number_is_written_in_the_unit_of_the_row(monkeypatch, question, reply, sent):
    assert made(monkeypatch, question, reply)[0][0]["cells"] == {"value": sent}


def test_an_amount_to_add_is_asked(monkeypatch):
    for value, said in (("10", "얼마로 할지 새 값을 알려 주세요. 지금 값은 30입니다."), ("40", "넣을 글자를 그대로 알려 주세요.")):
        assert said in asked(monkeypatch, "ASH_12 모델 LOAD_WAIT 파라미터를 10만큼 늘려 줘", item("SET", P, "LOAD_WAIT", value=value))[1]


def test_a_value_copied_from_another_row_is_not_a_copied_row(monkeypatch):
    """본뜰 행은 새 행에만 있습니다."""
    (change,), _ = made(monkeypatch, "ASH_12 모델 LOAD_WAIT 파라미터를 RETRY_MAX랑 똑같은 값으로 해 줘", item("SET", P, "LOAD_WAIT", same_as="RETRY_MAX", value="3"))
    assert (change["op"], change["like"], change["cells"]) == ("SET", None, {"value": "3"})


# ---------------------------------------------------------------- 변수, Report, Event

def test_a_list_keeps_its_separator(monkeypatch):
    """규칙 10"""
    for question, reply, sent in (
            ("ASH_12 모델 Report 10에 변수 2101 추가", item("SET", REPORT, "10", link("ADD", "2101", "item")), "1101, 1102, 2101"),
            ("ASH_12 모델 Report 10에서 변수 1101 빼 줘", item("SET", REPORT, "10", link("REMOVE", "1101", "item")), "1102"),
            ("ASH_12 모델 이벤트 7001에 Report 20도 연결해 줘", item("SET", EVENT, "7001", reportId="20"), "10,20"),  # 더하라는 말을 목록 전체로 적은 답
            ("ASH_12 모델 이벤트 7002의 Report 목록을 20으로 바꿔 줘", item("SET", EVENT, "7002", reportId="20"), "20")):
        (change,), _ = made(monkeypatch, question, reply, comm="SECS")
        assert list(change["cells"].values()) == [sent]
    assert "이미 있습니다" in asked(monkeypatch, "ASH_12 모델 Report 10에 변수 1101 추가", item("SET", REPORT, "10", link("ADD", "1101", "item")), comm="SECS")[1]
    assert "없습니다" in asked(monkeypatch, "ASH_12 모델 Report 20에서 변수 1101 빼 줘", item("SET", REPORT, "20", link("REMOVE", "1101", "item")), comm="SECS")[1]


def test_a_variable_with_two_types_is_asked(monkeypatch):
    question = "ASH_12 모델 변수 1102 설명을 '새 설명'으로 바꿔 줘"
    assert "SVID, ECID 가운데" in asked(monkeypatch, question, item("SET", TYPE, "1102", type="SVID", description="새 설명"), comm="SECS")[1]
    (change,), _ = made(monkeypatch, question.replace("변수", "ECID"), item("SET", TYPE, "1102", type="ECID", description="새 설명"), comm="SECS")
    assert change["type"] == "ECID"
    (change,), _ = made(monkeypatch, "ASH_12 모델에서 변수 1101 삭제해 줘", item("REMOVE", TYPE, "1101"), comm="SECS")
    assert (change["op"], change["type"]) == ("REMOVE", "SVID")
    assert "가운데 무엇인지" in asked(monkeypatch, "ASH_12 모델에 변수 1300 추가해 줘", item("ADD", TYPE, "1300", type="SVID"), comm="SECS")[1]


@pytest.mark.parametrize(("question", "sent"), [("이벤트 7002 켜 줘", "true"), ("이벤트 7001 꺼 줘", "false"), ("이벤트 7001은 안 쓰게 해 줘", "false")])
def test_on_and_off_are_true_and_false(monkeypatch, question, sent):
    """규칙 11"""
    name = question.split()[1][:4]
    (change,), text = made(monkeypatch, f"ASH_12 모델 {question}", item("SET", EVENT, name, enabled=sent), comm="SECS")
    assert change["cells"] == {"enabled": sent} and ("→ 켬" if sent == "true" else "→ 끔") in text
    assert "무엇으로 할지" in asked(monkeypatch, "ASH_12 모델 이벤트 7001 바꿔 줘", item("SET", EVENT, "7001", enabled="false"), comm="SECS")[1]


# ---------------------------------------------------------------- DCOP, MDF, PLC

def test_a_listed_value_needs_a_word_of_the_user(monkeypatch):
    (change,), _ = made(monkeypatch, "ASH_12 모델 GAS_RATE DCOP을 평균으로 모으게 바꿔 줘", item("SET", DCOP, "GAS_RATE", collectionRule="AVERAGE"))
    assert change["cells"] == {"collectionRule": "AVERAGE"}
    assert "FIRST, LAST" in asked(monkeypatch, "ASH_12 모델 GAS_RATE DCOP 수집 규칙 바꿔 줘", item("SET", DCOP, "GAS_RATE", collectionRule="AVERAGE"))[1]


@pytest.mark.parametrize(("question", "part", "expected"), [
    ("ASH_12 모델 START_MES MDF에 slotNo 필드 추가", put("ADD", "slotNo", required=None), [("jobId", "jobId", True), ("recipe", "recipe", False), ("slotNo", "slotNo", True)]),
    ("ASH_12 모델 START_MES MDF에 slotNo 필드를 선택으로 추가", put("ADD", "slotNo", required=False), [("jobId", "jobId", True), ("recipe", "recipe", False), ("slotNo", "slotNo", False)]),
    ("ASH_12 모델 START_MES MDF의 recipe 필드를 필수로 바꿔 줘", put("SET", "recipe", required=True), [("jobId", "jobId", True), ("recipe", "recipe", True)]),
    ("ASH_12 모델 START_MES MDF의 recipe 필드 값을 ppid로 바꿔 줘", put("SET", "recipe", "ppid", None), [("jobId", "jobId", True), ("recipe", "ppid", False)]),
    ("ASH_12 모델 START_MES MDF에서 recipe 필드 빼 줘", put("REMOVE", "recipe", required=None), [("jobId", "jobId", True)]),
])
def test_an_mdf_field_is_edited_alone(monkeypatch, question, part, expected):
    (change,), text = made(monkeypatch, question, item("SET", MDF, "START_MES", part))
    assert [tuple(field.values()) for field in cells(change)["fields"]] == expected and "{" not in text


def _text(edit, name, old=None):
    return {"edit": edit, "kind": "text", "name": name, "old": old}


def test_a_body_of_several_lines_is_kept_as_written(monkeypatch):
    """본문은 질문에 적힌 줄 그대로이고, 일부 줄만 적은 답은 이어지는 줄까지 넣습니다."""
    question = "ASH_12 모델에 설비로 보내는 MDF STOP_EQP 추가해 줘. 본문은\nCMD=STOP\nJOBID={JOBID}\n이고 필드는 JOBID"
    for written in ("CMD=STOP\nJOBID={JOBID}", "CMD=STOP", "CMD=STOP JOBID={JOBID}"):
        (change,), text = made(monkeypatch, question, item("ADD", MDF, "STOP_EQP", put("ADD", "JOBID", required=None), template=written))
        assert cells(change) == {"target": "EQP", "template": "CMD=STOP\nJOBID={JOBID}", "fields": [{"name": "JOBID", "var": "jobId", "required": True}]} and "본문" in text
    assert "본문" in asked(monkeypatch, "ASH_12 모델에 설비로 보내는 MDF STOP_EQP 추가해 줘", item("ADD", MDF, "STOP_EQP", target="EQP", template="CMD=STOP"))[1]
    assert "보내는 곳을" in asked(monkeypatch, "ASH_12 모델에 MDF STOP_1 추가해 줘", item("ADD", MDF, "STOP_1", target="MES"))[1]


@pytest.mark.parametrize(("question", "part", "body"), [
    ("ASH_12 모델 REPLY_EQP MDF 본문 맨 끝에 SLOT={SLOT} 추가", _text("ADD", "SLOT={SLOT}"), "CMD=REPLY\nJOBID={JOBID}\nACK={ACK}\nSLOT={SLOT}"),
    ("ASH_12 모델 REPLY_EQP MDF 본문의 CMD=REPLY를 CMD=ANSWER로 바꿔 줘", _text("SET", "CMD=ANSWER", "CMD=REPLY"), "CMD=ANSWER\nJOBID={JOBID}\nACK={ACK}"),
    ("ASH_12 모델 REPLY_EQP MDF 본문에서 ACK={ACK} 줄 빼 줘", _text("REMOVE", "ACK={ACK}"), "CMD=REPLY\nJOBID={JOBID}"),
])
def test_a_part_of_a_body_is_edited_alone(monkeypatch, question, part, body):
    assert cells(made(monkeypatch, question, item("SET", MDF, "REPLY_EQP", part))[0][0]) == {"template": body}


def test_a_register_goes_to_its_group(monkeypatch):
    (change,), _ = made(monkeypatch, "ASH_12 모델 bathTemp 레지스터 배율을 0.01로 바꿔 줘", item("SET", REGISTER, "bathTemp", scale="0.01"), comm="PLC")
    assert (change["workflowName"], change["cells"]) == ("BATH_STATUS", {"scale": "0.01"})
    (change,), _ = made(monkeypatch, "ASH_12 모델에 bathLevel 레지스터 추가. 오프셋 5, FLOAT32", item("ADD", REGISTER, "bathLevel", wordOffset="5", dataType="FLOAT32"), comm="PLC")
    assert change["workflowName"] == "BATH_STATUS"  # 그룹이 하나뿐입니다
    assert "워드 오프셋" in asked(monkeypatch, "ASH_12 모델에 bathLevel 레지스터 추가. 주소 105, FLOAT32", item("ADD", REGISTER, "bathLevel", wordOffset="105", dataType="FLOAT32"), comm="PLC")[1]
    two = Tc("PLC", rows=[*MODELS["PLC"], Made(GROUP, "PUMP", row("PLC", GROUP, "BATH_STATUS").cells)])
    assert "그룹 이름을" in asked(monkeypatch, "ASH_12 모델에 bathLevel 레지스터 추가. 오프셋 5, FLOAT32", item("ADD", REGISTER, "bathLevel", wordOffset="5", dataType="FLOAT32"), tc=two)[1]


def test_a_new_group_asks_every_needed_column(monkeypatch):
    status, text = asked(monkeypatch, "ASH_12 모델에 PLC 그룹 VALVE 추가해 줘", item("ADD", GROUP, "VALVE"), comm="PLC")
    assert status == "ASK" and all(word in text for word in ("영역", "시작 주소", "읽는 개수", "폴링 주기"))


# ---------------------------------------------------------------- 답 글

def test_the_answer_reads_without_json(monkeypatch):
    changes, text = made(monkeypatch, "ASH_12 모델 TRAY_IN Flow에 lotType이 P일 때만 돌게 하고 lot 필드를 lotId로 추가해 줘",
                         item("SET", FLOW, "TRAY_IN", cond("ADD", "lotType", "P"), put("ADD", "lot", "lotId")))
    assert "data.slotNo = S1 그리고 data.trayType = A" in text and "그리고 data.lotType = P" in text and "필드 lot ← data.lotId 추가" in text
    assert "{" not in text and "equals" not in text and len(changes) == 1


def test_a_long_value_is_cut_in_the_answer(monkeypatch):
    long = compact([{"name": f"f{index}", "var": f"value{index}", "required": True} for index in range(60)])
    tc = Tc(rows=[*MODELS["SOCKET"], Made(MDF, "LONG_MES", {"target": "MES", "output": "KAFKA", "template": None, "fields": long})])
    _, text = made(monkeypatch, "ASH_12 모델 LONG_MES MDF 삭제해 줘", item("REMOVE", MDF, "LONG_MES"), tc=tc)
    assert "전체는 아래 카드에서 확인" in text and len(text) < 1_000


def test_the_model_builder_of_the_tests_is_valid():
    assert mdf("X", "MES", [("a", "a", True)]).cells["output"] == "KAFKA" and all(isinstance(value, (str, type(None))) for rows in MODELS.values() for made_row in rows for value in made_row.cells.values())


# ---------------------------------------------------------------- 27B가 잘못 옮긴 답

@pytest.mark.parametrize(("comm", "question", "reply"), [
    # 모델이나 행, 종류를 부른 말은 값이 아닙니다.
    ("SOCKET", "ASH_12 모델 LOAD_WAIT 파라미터를 45로 바꿔 줘", item("SET", P, "LOAD_WAIT", value="ASH_12")),
    ("SOCKET", "ASH_12 모델 LOAD_WAIT 파라미터를 45로 바꿔 줘", item("SET", P, "LOAD_WAIT", value="LOAD_WAIT")),
    ("SOCKET", "ASH_12 모델 파라미터 LOAD_WAIT=45로 바꿔 줘", item("SET", P, "LOAD_WAIT", value="LOAD_WAIT=45")),
    ("SOCKET", "ASH_12 모델 파라미터에 MIX_SEC=45 추가해 줘", item("ADD", P, "MIX_SEC=45", value="45")),
    ("SOCKET", "ASH_12 모델 RETRY_MAX 파라미터를 CHAMBER_NO와 같은 값으로 바꿔 줘", item("SET", P, "RETRY_MAX", value="CHAMBER_NO")),
    ("SOCKET", "ASH_12 모델 REPLY_WAIT 파라미터를 7,000으로 바꿔 줘", item("SET", P, "REPLY_WAIT", value="7")),
    ("SOCKET", "3호기 ASH_12 모델에 MIX_SEC 파라미터 추가, 값 90", item("ADD", P, "MIX_SEC", value="3")),
    ("PLC", "ASH_12 모델 runFlag 레지스터 비트 번호를 1로 바꿔 줘", item("SET", REGISTER, "runFlag", bitIndex="ASH_12")),
    ("SECS", "ASH_12 모델 이벤트 7001에 Report 20 추가해 줘", item("SET", EVENT, "7001", link("ADD", "ASH_12", "item"))),
    ("SECS", "ASH_12 모델 이벤트 7001에 Report 20 추가해 줘", item("SET", EVENT, "7001", link("ADD", "7001", "item"))),
    ("SECS", "ASH_12 모델 이벤트 7003에 Report 20 추가해 줘", item("ADD", EVENT, "20", reportId="20")),
    ("SOCKET", "ASH_12 모델 TRAY_IN Flow에 lot 필드를 lotId로 추가해 줘", item("SET", FLOW, "TRAY_IN", put("ADD", "lot", "ASH_12"))),
    # 행 안의 것을 빼라는 말로 행을 지우지 않습니다.
    ("SOCKET", "ASH_12 모델 JOB_START Flow에서 jobType 조건 없애 줘", item("REMOVE", FLOW, "JOB_START")),
    ("SOCKET", "ASH_12 모델 TRAY_OUT Flow 조건에서 S2는 빼 줘", item("REMOVE", FLOW, "TRAY_OUT")),
    ("SECS", "ASH_12 모델 Report 10에서 1102 빼 줘", item("REMOVE", REPORT, "10")),
    # 바꾸라는 말로 조건이나 필드를 빼거나 덧붙이지 않습니다.
    ("SOCKET", "ASH_12 모델 JOB_START Flow의 sheetCount 조건을 5 이상으로 바꿔 줘", item("SET", FLOW, "JOB_START", cond("REMOVE", "sheetCount"))),
    ("SOCKET", "ASH_12 모델 JOB_START Flow의 sheetCount 조건을 5 이상으로 바꿔 줘", item("SET", FLOW, "JOB_START", cond("ADD", "sheetCount", "5", test="greater_than_or_equal"))),
    ("SOCKET", "ASH_12 모델 JOB_START Flow의 sheetCount 조건을 5 이상으로 바꿔 줘", item("SET", FLOW, "JOB_START", cond("SET", "sheetCount", "5"))),
    ("SOCKET", "ASH_12 모델 JOB_START Flow의 sheetCount 조건을 5 이상으로 바꿔 줘", item("SET", FLOW, "JOB_START", cond("SET", "sheetCount", "sheetCount"))),
    ("SOCKET", "ASH_12 모델 JOB_START Flow의 recipe 필드는 recipeId에서 읽도록 바꿔 줘", item("SET", FLOW, "JOB_START", put("REMOVE", "recipe"))),
    ("SOCKET", "ASH_12 모델 TRAY_IN Flow 조건에서 slotNo S1을 S9로 바꿔 줘", item("SET", FLOW, "TRAY_IN", cond("ADD_VALUE", "slotNo", "S9"))),
    ("SOCKET", "ASH_12 모델 TRAY_OUT Flow 조건 slotNo 목록에 S4도 넣어 줘", item("SET", FLOW, "TRAY_OUT", cond("ADD", "slotNo", "S4"))),
    # 말한 것을 빠뜨리지 않습니다.
    ("SOCKET", "ASH_12 모델에 LOT_MIX 소켓 메시지 추가하고 처리하는 Flow도 만들어 줘", item("ADD", SOCKET, "LOT_MIX")),
    ("SECS", "ASH_12 모델 Report 20에 변수 1101 넣고 이벤트 7001에 연결해 줘", item("SET", REPORT, "20", link("ADD", "1101", "item"))),
    ("SOCKET", "ASH_12 모델에 LOT_MIX 소켓 메시지 추가하고 설명은 혼합 보고로 해 줘", item("ADD", SOCKET, "LOT_MIX")),
    ("SOCKET", "ASH_12 모델에 DCOP 항목 ARM_TEMP 추가. 변수는 armTemp이고 최댓값으로 모아 줘", item("ADD", DCOP, "ARM_TEMP", variableId="armTemp")),
])
def test_a_reply_that_does_not_fit_the_request_is_asked(monkeypatch, comm, question, reply):
    """규칙 1: 질문에 있는 글자라도 다른 자리의 것이거나 말과 다르면 변경안을 만들지 않습니다."""
    asked(monkeypatch, question, reply, comm=comm)


def test_values_of_two_rows_are_not_swapped(monkeypatch):
    question = "ASH_12 모델 파라미터 LOAD_WAIT는 60, RETRY_MAX는 5로 바꿔 줘"
    asked(monkeypatch, question, item("SET", P, "LOAD_WAIT", value="5"), item("SET", P, "RETRY_MAX", value="60"))
    changes, _ = made(monkeypatch, question, item("SET", P, "LOAD_WAIT", value="60"), item("SET", P, "RETRY_MAX", value="5"))
    assert [change["cells"] for change in changes] == [{"value": "60"}, {"value": "5"}]
    changes, _ = made(monkeypatch, "ASH_12 모델 파라미터 LOAD_WAIT, RETRY_MAX 둘 다 60으로 바꿔 줘", item("SET", P, "LOAD_WAIT", value="60"), item("SET", P, "RETRY_MAX", value="60"))
    assert [change["cells"] for change in changes] == [{"value": "60"}, {"value": "60"}]


@pytest.mark.parametrize(("comm", "question", "reply", "expected"), [
    # 값만 말했으면 지금 비교 방법을 그대로 둡니다.
    ("SOCKET", "ASH_12 모델 JOB_START Flow의 sheetCount 조건 값을 10으로 바꿔 줘", item("SET", FLOW, "JOB_START", cond("SET", "sheetCount", "10", test="equals")),
     {"workflowFilter": {"and": [when("jobType", "equals", "MASS"), when("sheetCount", "greater_than", 10)]}}),
    # 목록에 더하라는 말은 지금 값을 남깁니다.
    ("SOCKET", "ASH_12 모델 TRAY_OUT Flow 조건 slotNo 목록에 S4도 넣어 줘", item("SET", FLOW, "TRAY_OUT", cond("SET", "slotNo", "S4")),
     {"workflowFilter": {"and": [when("slotNo", "in", ["S1", "S2", "S3", "S4"])]}}),
    # 같은 글자를 값으로도 말했으면 그 값입니다.
    ("SOCKET", "ASH_12 모델 CHAMBER_NO 파라미터를 ASH_12로 바꿔 줘", item("SET", P, "CHAMBER_NO", value="ASH_12"), {"value": "ASH_12"}),
    # 이름의 `=`는 메시지에서만 씁니다.
    ("SOCKET", "ASH_12 모델에 CMD=HALT 라는 소켓 메시지 추가해 줘", item("ADD", SOCKET, "CMD=HALT"), {}),
    # 행을 지우라는 말은 그대로 지웁니다.
    ("SOCKET", "ASH_12 모델에서 TRAY_IN 메시지의 Flow 삭제해 줘", item("REMOVE", FLOW, "TRAY_IN"), {}),
])
def test_a_reply_that_fits_the_request_is_kept(monkeypatch, comm, question, reply, expected):
    (change,), _ = made(monkeypatch, question, reply, comm=comm)
    assert cells(change) == expected


# ---------------------------------------------------------------- 따옴표로 묶어 부른 이름

QUOTED = Tc(rows=[Made(SOCKET, name) for name in ("CMD=OPEN", "CMD=STOP", "PUMP ON/2")] + [
    flow("CMD=OPEN", "A", when={"and": [when("qty", "greater_than", 0)]}), Made(P, "VALVE.A/B", {"value": "1", "description": None})])


def quoted():
    return Tc(rows=QUOTED.rows)


@pytest.mark.parametrize(("question", "reply", "expected"), [
    ("ASH_12 모델에서 'CMD=STOP' 지워 줘", item("REMOVE", SOCKET, "CMD=STOP"), ("REMOVE", SOCKET, "CMD=STOP", {})),
    ("ASH_12 모델 \"PUMP ON/2\" 메시지 설명을 '펌프 켜짐'으로 바꿔 줘", item("SET", SOCKET, "PUMP ON/2", description="펌프 켜짐"), ("SET", SOCKET, "PUMP ON/2", {"description": "펌프 켜짐"})),
    ("ASH_12 모델 'VALVE.A/B' 파라미터를 7로 바꿔 줘", item("SET", P, "VALVE.A/B", value="7"), ("SET", P, "VALVE.A/B", {"value": "7"})),
    ("ASH_12 모델에 'EVT=DOOR/1' 소켓 메시지 추가해 줘", item("ADD", SOCKET, "EVT=DOOR/1"), ("ADD", SOCKET, "EVT=DOOR/1", {})),
    ("ASH_12 모델에 'GAS=N2' 파라미터를 값 3으로 추가해 줘", item("ADD", P, "GAS=N2", value="3"), ("ADD", P, "GAS=N2", {"value": "3"})),
])
def test_a_quoted_name_with_signs_is_changed(monkeypatch, question, reply, expected):
    tc = quoted()
    (change,), _ = made(monkeypatch, question, reply, tc=tc)
    assert (change["op"], change["node"], change["name"], change["cells"]) == expected
    assert expected[2] in tc.calls[0][1]["focus"].split(",")  # 큰 모델에서도 이 행을 먼저 받습니다


def test_a_quoted_name_is_not_left_out_or_mistaken(monkeypatch):
    question = "ASH_12 모델에서 'CMD=STOP' 지우고 'PUMP ON/2'도 지워 줘"
    assert "PUMP ON/2" in asked(monkeypatch, question, item("REMOVE", SOCKET, "CMD=STOP"), tc=quoted())[1]
    # 따옴표로 묶은 Flow의 조건을 빼라는 말로 Flow를 지우지 않습니다
    assert "통째로" in asked(monkeypatch, "ASH_12 모델 'CMD=OPEN' Flow에서 qty 조건 빼 줘", item("REMOVE", FLOW, "CMD=OPEN"), tc=quoted())[1]


@pytest.mark.parametrize(("text", "names"), [
    ("WET_7 모델에서 'CMD=OPEN' 지우고 \"A B\" 추가", ("WET_7", "CMD=OPEN", "A B")), ("설명을 'load/unload'로 바꿔 줘", ()), ("설명은 'LOT ready'", ()),
    ("값은 '도어 A/B 열림'", ()), ("'S1, S2' 목록", ()), ("WET_7의 'HB_ACK'", ("WET_7", "HB_ACK")),
])
def test_only_a_quoted_name_is_a_name(text, names):
    from nori_ai_broker.model_change_words import names_in

    assert names_in(text, RULES) == names
