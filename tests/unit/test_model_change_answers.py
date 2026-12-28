"""답 형식이 하나인지, 빠뜨린 것을 알리는지, 다르게 부른 이름과 단위를 읽는지입니다. 이름과 값은 모두 지어낸 것입니다."""

import json
from dataclasses import replace

import pytest

from model_change_case import RULES, Made, Store, Tc, ask, cond, item, link, new_model, output, put
from nori_ai_broker.model_change import SAVED_BY_USER, _cancels, _model_names
from nori_ai_broker.model_change_context import ModelContext, Row, unread_names
from nori_ai_broker.model_change_words import places, ranged, spoken, unit_in
from test_model_change_kinds import DCOP, EVENT, FLOW, MDF, P, REGISTER, REPORT, SOCKET, cells
from test_model_change_trust import EVENTS, M, ROWS, TANK, one, sent, stopped, turn

MES = "mes-message"
MANY = [Made(P, f"LANE_{number:02}_MAX", {"value": str(100 + number), "description": f"{number}번 레인 상한"}) for number in range(1, 13)] + ROWS


# ---------------------------------------------------------------- 답 형식

def test_every_change_request_has_the_same_answer_form(monkeypatch):
    """모델 서버는 다른 형식을 볼 때마다 메모리가 늘고 줄지 않으므로, 요청이 무엇이든 글자까지 같아야 합니다."""
    forms, kinds = set(), set()
    for comm, question, reply in (
            ("SOCKET", "ASH_12 모델 LOAD_WAIT 파라미터를 45로 바꿔 줘", output(item("SET", P, "LOAD_WAIT", value="45"))),
            ("SOCKET", "ASH_12 모델 TRAY_IN Flow 필드에 toolNo를 앞뒤 공백 떼고 넣고 HB_CHECK 메시지는 지워 줘", output(item("SET", FLOW, "TRAY_IN", put("ADD", "toolNo", via=["trim"])), item("REMOVE", SOCKET, "HB_CHECK"))),
            ("SECS", "ASH_12 모델 Report 20에 변수 1101 넣어 줘", output(item("SET", REPORT, "20", link("ADD", "1101", "item")))),
            ("PLC", "ASH_12 모델 runFlag 레지스터 비트 번호를 1로 바꿔 줘", output(item("SET", REGISTER, "runFlag", bitIndex="1")))):
        store = Store(Tc(comm), reply, kind="model")
        assert ask(monkeypatch, question, store)["status"] == "CREATED"
        forms |= {json.dumps(call.body["response_format"], ensure_ascii=False) for call in store.sent}
        kinds |= {json.dumps(call.body["response_format"], ensure_ascii=False) for call in store.kinds}
    assert len(forms) == len(kinds) == 1
    started = set()
    for question, reply in (("SOCKET 방식 새 모델 WET_9 만들어 줘", new_model("WET_9", comm="SOCKET")), ("ASH_12 모델을 복사해서 WET_9 모델 만들고 LOAD_WAIT 파라미터는 55로 해 줘", new_model("WET_9", base="ASH_12", more=True))):
        store = Store(Tc(), [reply, output(item("SET", P, "LOAD_WAIT", value="55"))], kind="new")
        assert ask(monkeypatch, question, store)["status"] == "CREATED"
        started.add(json.dumps(store.sent[0].body["response_format"], ensure_ascii=False))
        forms |= {json.dumps(call.body["response_format"], ensure_ascii=False) for call in store.sent[1:]}
    assert len(started) == 1 == len(forms)


def test_what_does_not_belong_to_the_model_is_not_used(monkeypatch):
    """형식에 늘 있는 다듬는 방법은 말했을 때만 쓰고, 이 통신 방식에 없는 칸은 넣지 않았다고 알립니다."""
    change = one(monkeypatch, M + "GATE_SHUT Flow 필드에 slotNo 추가해 줘", item("SET", FLOW, "GATE_SHUT", put("ADD", "slotNo", via=["trim"])))
    assert cells(change)["actionDataIndex"]["fields"]["slotNo"] == "slotNo"
    result, _ = turn(monkeypatch, M + "SOAK_SEC 파라미터를 30으로 바꾸고 Report 60에 3201 넣어 줘", item("SET", P, "SOAK_SEC", value="30"), item("SET", REPORT, "60", link("ADD", "3201", "item")))
    assert result["status"] == "CREATED" and "Report는 SOCKET 모델에 없는 종류라 넣지 않았습니다." in result["text"]


# ---------------------------------------------------------------- 빠뜨린 것 알리기

def test_a_change_the_model_left_out_is_always_told(monkeypatch):
    said = M + "SOAK_SEC 파라미터는 30으로, SOAK_LIMIT은 7로, DRY_MODE는 MANUAL로 바꿔 주세요"
    _, text = sent(monkeypatch, said, item("SET", P, "SOAK_SEC", value="30"))
    assert "SOAK_LIMIT, DRY_MODE는 이 변경안에 넣지 않았습니다." in text and text.count("넣지 않았습니다") == 1
    _, text = sent(monkeypatch, said, *(item("SET", P, name, value=value) for name, value in (("SOAK_SEC", "30"), ("SOAK_LIMIT", "7"), ("DRY_MODE", "MANUAL"))))
    assert "넣지 않았습니다" not in text
    _, text = sent(monkeypatch, M + "SOAK_SEC 파라미터는 30으로 바꾸고 SOAK_LIMIT은 그대로 두세요", item("SET", P, "SOAK_SEC", value="30"))
    assert "SOAK_LIMIT는 이 변경안에 넣지 않았습니다." in text  # 그대로 두라고 했는지는 가리지 않습니다
    _, text = sent(monkeypatch, M + "이벤트 8001 꺼 주시고 8009는 켜 주세요", item("SET", EVENT, "8001", enabled="false"), rows=EVENTS, comm="SECS")
    assert "8009는 이 변경안에 넣지 않았습니다." in text


def test_a_change_left_out_of_a_new_model_is_told_too(monkeypatch):
    store = Store(Tc(), [new_model("WET_9", base="ASH_12", more=True), output(item("SET", P, "LOAD_WAIT", value="55"))], kind="new")
    result = ask(monkeypatch, "ASH_12 모델을 본떠서 WET_9 모델 만들고 LOAD_WAIT 파라미터는 55로, HB_CHECK 메시지는 빼 줘", store)
    assert result["status"] == "CREATED" and "HB_CHECK는 이 변경안에 넣지 않았습니다." in result["text"] and result["text"].endswith(SAVED_BY_USER)


# ---------------------------------------------------------------- 고쳐 말하기 전의 것

def test_a_name_called_again_after_the_correction_is_the_name(monkeypatch):
    one(monkeypatch, M + "LANE_04_MAX 파라미터를 215로… 아, 215는 LANE_05_MAX 값이었네요. 04는 212로 부탁해요", item("SET", P, "LANE_04_MAX", value="212"), rows=MANY)


# ---------------------------------------------------------------- 그대로 두라고 한 것

@pytest.mark.parametrize(("question", "reply"), [
    ("이벤트 8001은 당분간 꺼 두면 좋겠어요", item("SET", EVENT, "8001", enabled="false")), ("이벤트 8001은 지우지는 말고 꺼만 놔 주세요", item("SET", EVENT, "8001", enabled="false")),
    ("이벤트 8009 다시 살려 주세요", item("SET", EVENT, "8009", enabled="true")),
])
def test_helping_words_are_not_words_to_leave_it(monkeypatch, question, reply):
    one(monkeypatch, M + question, reply, rows=EVENTS, comm="SECS")


# ---------------------------------------------------------------- 다른 이름, 짝과 본뜨는 쪽

# ---------------------------------------------------------------- 지금 모델에 있는 값

def test_a_value_of_the_same_column_or_path_is_taken(monkeypatch):
    """질문에 적지 않은 값도 지금 모델의 같은 칸이나 같은 경로에 있으면 지어낸 것이 아닙니다."""
    rows = [row for row in EVENTS if row.name != "8009"] + [Made(EVENT, "8009", {"reportId": "60,61", "enabled": "true", "description": None})]
    change = one(monkeypatch, M + "이벤트 8001을 8009랑 똑같은 구성으로 맞춰 주세요", item("SET", EVENT, "8001", reportId="60,61"), rows=rows, comm="SECS")
    assert cells(change) == {"reportId": "60,61"}
    question = M + "BELT_RUN Flow 업무 WORK에 GATE_OPEN에 걸린 lane 조건하고 똑같게 하나 넣어 주세요"
    change = one(monkeypatch, question, item("SET", FLOW, "BELT_RUN", cond("ADD", "lane", "L1"), owner="WORK"))
    assert {"from": "data", "path": "lane", "comparison": "equals", "expected": "L1"} in cells(change)["workflowFilter"]["and"]
    assert "값을 글자 그대로" in stopped(monkeypatch, question, item("SET", FLOW, "BELT_RUN", cond("ADD", "lane", "L77"), owner="WORK"))["text"]


# ---------------------------------------------------------------- 처음 보는 말로 부른 것

def test_a_range_is_all_the_names_between():
    held = [f"LANE_{number:02}_MAX" for number in range(1, 9)]
    for said in ("LANE_02_MAX부터 LANE_05_MAX까지", "LANE_02_MAX ~ LANE_05_MAX", "LANE_02~05_MAX"):
        assert ranged(said, held)[1] == [held[1:5]]
    assert ranged("6001~6003 이벤트", ["6001", "6003"])[1] == [["6001", "6003"]] and ranged("10에서 20으로", held) == ("10에서 20으로", [])


def test_a_range_is_changed_together_and_what_is_left_out_is_told(monkeypatch):
    question, names = M + "LANE_02_MAX부터 LANE_04_MAX까지 파라미터 지워 주세요", ["LANE_02_MAX", "LANE_03_MAX", "LANE_04_MAX"]
    changes, _ = sent(monkeypatch, question, *(item("REMOVE", P, name) for name in names), rows=MANY)
    assert [change["name"] for change in changes] == names
    assert "LANE_03_MAX는 이 변경안에 넣지 않았습니다." in sent(monkeypatch, question, item("REMOVE", P, names[0]), item("REMOVE", P, names[2]), rows=MANY)[1]
    sent(monkeypatch, question + ". 아, LANE_03_MAX 하나는 남겨야 해요", item("REMOVE", P, names[0]), item("REMOVE", P, names[2]), rows=MANY)


def test_a_number_calls_the_only_row_with_it(monkeypatch):
    assert cells(one(monkeypatch, M + "4번 레인 상한 파라미터를 95로 내려 주세요", item("SET", P, "LANE_04_MAX", value="95"), rows=MANY)) == {"value": "95"}


def test_names_called_in_another_way_are_read_once_more():
    rows = tuple(Row(node=P, name=name, owner=None, type=None, values={"value": "1"}) for name in ("LANE_01_MAX", "LANE_02_MAX", "SOAK_SEC"))
    context = ModelContext(name="M", parent=None, comm="SOCKET", state="NONE", owner=None, nodes=(P,), rows=rows, counts={P: 40}, complete=False)
    assert unread_names(context, "35번 구간과 2번 구간") == ["LANE_35_MAX"] and unread_names(context, "35로 바꿔 주세요") == []
    assert unread_names(context, "lane 07 max를 9로") == ["lane_07_max"] and unread_names(context, "lane 02 max를 9로") == []
    assert unread_names(context, "LANE_02_MAX부터 LANE_04_MAX까지") == ["LANE_03_MAX", "LANE_04_MAX"]
    assert unread_names(replace(context, complete=True), "35번 구간") == []  # 다 읽었으면 없는 이름입니다


@pytest.mark.parametrize(("question", "names"), [
    ("BIG_9 LANE_04_MAX 95로 맞춰 주세요", ["BIG_9"]), ("BIG_9 35번 레인 상한 95로 맞춰 주세요", ["BIG_9"]), ("GATE_OPEN 메시지는 폐기됐습니다. BIG_9에서도 빼 주세요", ["BIG_9", "GATE_OPEN"]),
    ("파라미터 SOAK_SEC 99로 바꿔 주세요", []),
])
def test_a_name_that_may_be_the_model(question, names):
    assert _model_names(question, RULES)[:len(names) or None] == names


def test_the_model_is_looked_up_when_it_was_not_called_a_model(monkeypatch):
    result, tc = turn(monkeypatch, "GATE_OPEN 메시지는 폐기됐습니다. OV_31에서도 빼 주세요", item("REMOVE", SOCKET, "GATE_OPEN"))
    assert result["status"] == "CREATED" and tc.proposed[0][0]["name"] == "GATE_OPEN"
    result, tc = turn(monkeypatch, M.lower() + "SOAK_SEC 파라미터 30으로 바꿔 주세요", item("SET", P, "SOAK_SEC", value="30"))
    assert result["status"] == "CREATED"  # 소문자로 적은 모델 이름입니다


@pytest.mark.parametrize(("said", "whole"), [
    ("취소할게요", True), ("아까 그건 취소하고요", True), ("SOAK_SEC은 9로 하고 파라미터 추가는 취소할게요", False), ("SOAK_SEC만요. DRY_MODE는 됐습니다", False),
])
def test_only_a_whole_cancel_ends_the_request(said, whole):
    prior = {"questions": [M + "BELT_DONE 메시지랑 SOAK_SEC 파라미터 넣어 주세요"], "model": "OV_31"}
    assert _cancels(said, prior, RULES) is whole


def test_units_said_apart_from_the_number(monkeypatch):
    assert unit_in("ms로 쓰는 값이에요", told=True) == "ms" and unit_in("읽는 쪽에서는 초로 씁니다", told=True) == "s" and unit_in("10초로 해 주세요", told=True) is None
    change = one(monkeypatch, M + "SETTLE_GAP 파라미터를 추가해 주세요. ms로 쓰는 값이고 1.5초면 됩니다", item("ADD", P, "SETTLE_GAP", value="1.5"))
    assert cells(change) == {"value": "1500"}
    change = one(monkeypatch, M + "BELT_STOP은 놔두고 GATE_OPEN Flow의 speed 조건을 2분 초과로 바꿔 주세요. speed는 초로 올라오는 값입니다", item("SET", FLOW, "GATE_OPEN", cond("SET", "speed", "2")))
    assert {"from": "data", "path": "speed", "comparison": "greater_than", "expected": 120} in cells(change)["workflowFilter"]["and"]


@pytest.mark.parametrize(("question", "reply"), [
    ("GATE_OPEN Flow에 DCOP이 두 개 붙어 있는데 GATE_RPM은 두고 최대로 모으는 건 연결을 끊어 주세요", item("SET", FLOW, "GATE_OPEN", link("REMOVE", "GATE_TEMP"))),
    ("GATE_OPEN Flow에 조건이 여러 개 있는데 하나는 빼 주세요. 두 번째 거요", item("SET", FLOW, "GATE_OPEN", cond("REMOVE", "holdNo"))),
])
def test_a_part_called_by_what_it_is(monkeypatch, question, reply):
    rows = [Made(DCOP, "GATE_TEMP", {"variableId": "t", "collectionRule": "MAX", "calculationRule": None, "orderRule": "1"}) if row.name == "GATE_TEMP" else row for row in ROWS]
    one(monkeypatch, M + question, reply, rows=rows)


def test_rows_called_by_how_the_name_ends_or_what_is_missing(monkeypatch):
    rows = [Made(SOCKET, "TRAY_REP"), Made(SOCKET, "BELT_REP"), Made(SOCKET, "TRAY_IN", {"description": "투입"}), Made(SOCKET, "GATE_OPEN", {"description": "문 열림"})]
    wanted = [item("SET", SOCKET, name, description="응답") for name in ("TRAY_REP", "BELT_REP")]
    for question in ("소켓 메시지 중에 이름이 _REP로 끝나는 것 전부 설명을 '응답'으로 바꿔 주세요", "소켓 메시지 중에 설명 빠진 거 전부 '응답'이라고 채워 주세요"):
        changes, _ = sent(monkeypatch, M + question, *wanted, rows=rows)
        assert [change["name"] for change in changes] == ["TRAY_REP", "BELT_REP"]


# ---------------------------------------------------------------- 조건과 필드

def test_a_condition_that_is_enough_by_itself_is_joined_with_or(monkeypatch):
    question = M + "BELT_STOP은 두고 GATE_SHUT Flow는 지금 조건에 안 맞아도 grade가 HOT이면 타게 해 주세요"
    change = one(monkeypatch, question, item("SET", FLOW, "GATE_SHUT", cond("ADD", "grade", "HOT", by="OR")))
    assert "or" in cells(change)["workflowFilter"]


def test_a_condition_ordered_not_to_run_is_not_turned_over(monkeypatch):
    question = M + "GATE_SHUT Flow에 userId가 TEST면 안 타게 하는 조건을 걸어 주세요"
    change = one(monkeypatch, question, item("SET", FLOW, "GATE_SHUT", cond("ADD", "userId", "TEST", test="not_equals")))
    assert {"from": "data", "path": "userId", "comparison": "not_equals", "expected": "TEST"} in cells(change)["workflowFilter"]["and"]
    assert "돌게 할지" in stopped(monkeypatch, question, item("SET", FLOW, "GATE_SHUT", cond("ADD", "userId", "TEST", test="equals")))["text"]


def test_a_field_is_renamed_in_its_place(monkeypatch):
    question = M + "MDF GATE_MES 필드 이름 하나를 바꿔 주세요. grade를 gradeNo로요. 변수는 그대로 쓰고요"
    change = one(monkeypatch, question, item("SET", MDF, "GATE_MES", put("REMOVE", "grade", required=None), put("ADD", "gradeNo", required=None)))
    assert cells(change)["fields"] == [{"name": "gateId", "var": "gateId", "required": True}, {"name": "gradeNo", "var": "gradeCode", "required": False}, {"name": "shift", "var": "shiftNo", "required": False}]


def test_a_name_after_a_number_and_a_comma_is_found():
    assert spoken("LANE_12", "LANE_10,LANE_12 플로우") == "LANE_12" and places("5", "1,5") == []


# ---------------------------------------------------------------- 막지 않으면 틀린 변경안이 나가는 자리

@pytest.mark.parametrize(("comm", "question", "items", "asked"), [
    ("SOCKET", "MDF REPLY_EQP 본문을 아래로 바꿔 줘\nCMD=ACK\nJOBID={JOBID}\nLOAD_WAIT=45 로도 바꿔 줘", [item("SET", MDF, "REPLY_EQP", template="CMD=ACK\nJOBID={JOBID}"), item("SET", P, "LOAD_WAIT", value="45")], "어디까지인지"),
    ("SOCKET", "LOAD_WAIT 파라미터를 45로 바꾸고 이전 LOAD_WAIT은 지워 줘", [item("SET", P, "LOAD_WAIT", value="45"), item("REMOVE", P, "LOAD_WAIT")], "추가할지, 수정할지, 삭제할지"),
    ("SOCKET", "TRAY_OUT Flow에 lane이 L1이고 phase가 RUN이거나 manual이 Y인 조건 추가해 줘", [item("SET", FLOW, "TRAY_OUT", cond("ADD", "lane", "L1"), cond("ADD", "phase", "RUN"), cond("ADD", "manual", "Y", by="OR"))], "어떻게 묶을지"),
    ("SECS", "Report 10에서 변수 빼 줘", [item("SET", REPORT, "10", link("REMOVE", "*", "item"))], "뺄 변수 ID"),
])
def test_a_reply_that_would_change_something_else_is_asked(monkeypatch, comm, question, items, asked):
    store = Store(Tc(comm), output(*items), kind="model")
    result = ask(monkeypatch, "ASH_12 모델 " + question, store)
    assert result["status"] == "ASK" and asked in result["text"] and not store.tc.proposed
