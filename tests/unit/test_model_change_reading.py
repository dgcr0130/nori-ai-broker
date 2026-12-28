"""변경 요청인지 가르는 단계와, 27B의 답을 그대로 믿으면 안 되는 자리입니다. 자리마다 되는 예와 안 되는 예를 함께 둡니다. 이름과 값은 모두 지어낸 것입니다."""

import json
import re

import pytest

from model_change_case import JOB, RULES, Made, Store, Tc, ask, cond, flow, item, mdf, new_model, output, put, refused, when
from nori_ai_broker.model_change import asks_kind, planned_changes
from nori_ai_broker.model_change_request import KINDS, kind_input, proposal_document, proposal_prompt
from nori_ai_broker.model_change_words import counted, in_unit, with_called
from test_model_change_kinds import FLOW, GROUP, MDF, P, REGISTER, REPORT, SOCKET, asked, cells

ROWS = [
    *(Made(SOCKET, name) for name in ("WAFER_IN", "WAFER_OUT", "PUMP_REP", "DOOR_REP", "DOOR_REP_2")),
    flow("WAFER_IN", "READ_WAFER", when={"and": [when("grade", "equals", "A")]}, fields={"waferId": "waferId", "chamber": {"from": "metadata", "path": "chamberId"}}),
    flow("WAFER_OUT", "FREE_WAFER", when={"and": [when("lane", "in", ["L1", "L2", "L3"])]}),
    flow("PUMP_REP", "SAVE_PUMP", when={"and": [when("phase", "equals", "IDLE"), when("line", "equals", "IDLE"), when("rpm", "greater_than_or_equal", 100)]}),
    flow("DOOR_REP", "SAVE_DOOR", when={"and": [when("side", "equals", "LEFT")]}),
    Made(P, "PURGE_SEC", {"value": "20", "description": "퍼지 시간(초)"}), Made(P, "PURGE_LIMIT", {"value": "4", "description": None}), Made(P, "VENT_WAIT", {"value": "3000", "description": "벤트 대기(ms)"}),
    Made(P, "RUN_MODE", {"value": "AUTO", "description": None}), Made(P, "HOLD_TEXT", {"value": "2분", "description": None}), Made(P, "A->B", {"value": "7", "description": None}),
    mdf("WAFER_MES", "MES", [("waferId", "waferId", True)]), mdf("DOOR_MES", "MES", [("side", "side", True)]),
    Made("dcop-itemes", "PUMP_RPM", {"variableId": "rpm", "collectionRule": "LAST", "calculationRule": None, "orderRule": "1"})]
MODEL = "ASH_12 모델 "


def turn(monkeypatch, question, *items, prior=None, kind="model", comm=None, planned=None):
    """(결과, 가짜 TC, 저장소)입니다."""
    store = Store(Tc(comm) if comm else Tc(rows=ROWS), output(*items), kind=kind)
    return ask(monkeypatch, question, store, prior=prior, planned=planned), store.tc, store


def made(monkeypatch, question, *items, **more):
    result, tc, _ = turn(monkeypatch, question, *items, **more)
    assert result["status"] == "CREATED", result["text"]
    change, = tc.proposed[0]
    return change


def unclear(monkeypatch, question, *items, **more):
    result, tc, _ = turn(monkeypatch, question, *items, **more)
    assert result["status"] == "ASK" and not tc.proposed, result["text"]
    return result["text"]


def leaves(change):
    return cells(change)["workflowFilter"]


# ---------------------------------------------------------------- 1. 변경 요청인지 가르기

def test_the_question_alone_is_sent_to_choose_the_kind():
    data = kind_input("OV_31 모델에 항목이 하나 더 있어야 해요")
    document = proposal_document(data["text"])
    assert document == {"conversation": [{"user": "OV_31 모델에 항목이 하나 더 있어야 해요"}]} and data["text"] == json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    assert data["schema"] == {"type": "object", "properties": {"what": {"type": "string", "enum": list(KINDS)}}, "required": ["what"], "additionalProperties": False}
    assert all(f"- {kind}:" in proposal_prompt(document) for kind in KINDS)


@pytest.mark.parametrize(("question", "intent"), [
    ("OV_31 모델 WAFER_IN Flow의 조건 범위를 넓혀 주세요", "UNSUPPORTED"), ("OV_31을 베이스 삼아 신규로 하나 파려고 합니다", "UNSUPPORTED"),
    ("OV_31 모델 WAFER_IN 메시지에 설명 달아 주세요", "explain"), ("OV_31 모델에 파라미터 하나 더 두려고요", "howTo"), ("OV_31 WAFER_IN Flow 조건 60 -> 90", "flows"),
    ("OV_31 모델 PURGE_SEC 파라미터가 짧아요", "CLARIFY"), ("OV_31 모델에 등록된 WAFER_IN 메시지", "modelDefinition"),
])
def test_what_may_be_a_change_is_asked(question, intent):
    assert asks_kind(refused(question) if intent == "UNSUPPORTED" else refused(question, others=[(question, intent)]), question, RULES, None)


@pytest.mark.parametrize(("question", "intent"), [
    ("OV_31 모델에 등록된 WAFER_IN 메시지 보여 줘", "modelDefinition"), ("OV_31 모델 Flow를 표로 정리", "flows"), ("OV_31 포트", "registration"),  # 보여 달라는 말이거나 모델 안의 것이 아닙니다
    ("세션 타임아웃을 10분으로 바꿔 주세요", "UNSUPPORTED"),  # 모델이라는 말도 이름도 없습니다
    ("OV_31 설비 재시작해 줘", "UNSUPPORTED"), ("OV_31 모델 배포해 줘", "UNSUPPORTED"),  # 다른 실행이나 화면에서만 하는 일입니다
    ("OV_31 설비 파라미터 PURGE_SEC 12로 고쳐 줘", "UNSUPPORTED"),  # 설비 파라미터라고 분명히 말했습니다
])
def test_what_is_clearly_not_a_change_is_not_asked(question, intent):
    assert not asks_kind(refused(question) if intent == "UNSUPPORTED" else refused(question, others=[(question, intent)]), question, RULES, None)


def test_a_continued_change_is_not_asked(monkeypatch):
    first, _, store = turn(monkeypatch, MODEL + "PURGE_SEC 파라미터 바꿔 줘", item("SET", P, "PURGE_SEC", value=None))
    assert first["status"] == "ASK" and len(store.kinds) == 1
    assert not asks_kind(refused("12요"), "12요", RULES, first)
    result, tc, store = turn(monkeypatch, "12요", item("SET", P, "PURGE_SEC", value="12"), prior=first)
    assert result["status"] == "CREATED" and not store.kinds
    assert not asks_kind(refused("그렇게 적용해 줘"), "그렇게 적용해 줘", RULES, result)


def plan(question, kind, *parts, others=()):
    return planned_changes(refused(question, *parts, others=others), question, RULES, JOB["id"], kind=kind)


@pytest.mark.parametrize(("question", "intent"), [
    ("OV_31 모델 WAFER_IN 메시지에 설명 달아 주세요", "explain"), ("OV_31 모델에 파라미터 하나 더 두려고요", "howTo"), ("OV_31 WAFER_IN Flow 조건 60 -> 90", "flows"),
    ("OV_31 모델 PURGE_SEC 파라미터가 짧아요", "CLARIFY"), ("OV_31 모델 파라미터 PURGE_SEC 9로 바꿔 주세요", "parameters"),
])
def test_a_change_read_as_something_else_becomes_a_change_of_the_whole_question(question, intent):
    changed = plan(question, "model", others=[(question, intent)])
    assert [need["intent"] for need in changed["requirements"]] == ["UNSUPPORTED"] and changed["error"] is None
    assert changed["modelChange"]["model"] == "OV_31" and changed["modelChange"]["request"] is None and not changed["modelChange"]["new"]
    for kind in ("other", None):  # 27B가 아니라고 했거나 답을 받지 못했으면 조회를 변경으로 넓혀 읽지 않습니다
        kept = refused(question, others=[(question, intent)])
        if kind == "other" or intent in {"explain", "howTo", "CLARIFY", "parameters"}:
            assert planned_changes(kept, question, RULES, JOB["id"], kind=kind) == kept


def test_a_plan_that_failed_becomes_a_change():
    question = "OV_31 모델에 조건이 하나 더 있어야 해요"
    changed = planned_changes({"requirements": [], "presentation": None, "answer": None, "error": "PLAN_INVALID", "overflow": True}, question, RULES, JOB["id"], kind="model")
    assert changed["error"] is None and "overflow" not in changed and len(changed["requirements"]) == 1 and changed["modelChange"]["model"] == "OV_31"


@pytest.mark.parametrize("question", ["모델 파라미터 이름과 값, 설비는 OV_31", "OV_31 모델에 등록된 WAFER_IN 메시지", "OV_31 모델 Flow별 액션"])
def test_a_clear_lookup_is_kept_even_when_the_model_says_change(question):
    planned = refused(question, others=[(question, "modelDefinition")])
    assert planned_changes(planned, question, RULES, JOB["id"], kind="model") == planned


@pytest.mark.parametrize(("question", "kind", "new"), [
    ("OV_31 모델 아래에 브랜치 하나 만들어 주세요", "new", True), ("OV_31을 베이스 삼아 신규로 하나 파려고 합니다", "new", True), ("새 모델 OV_99를 빈 모델로 만들어 줘", "model", True),
    ("OV_31 모델 PURGE_SEC 파라미터 12로 바꿔 줘", "model", False),
])
def test_new_models_follow_either_reading(question, kind, new):
    changed = plan(question, kind)["modelChange"]
    assert changed["new"] is new and (changed["model"] is None) is new


def test_a_parameter_of_equipment_is_still_asked_back():
    question = "OV_31의 PURGE_SEC 파라미터를 35로 바꿔 저장해 주세요"
    assert plan(question, "model")["modelChange"]["asked"] == "PARAMETER" == plan(question, "other")["modelChange"]["asked"]


def test_the_situation_read_as_a_lookup_joins_the_change():
    question = "DOOR_OPEN이라는 메시지도 쓰기로 했는데 OV_31 모델에는 아직 안 올라가 있네요. 추가 필요합니다"
    situation, wanted = "DOOR_OPEN이라는 메시지도 쓰기로 했는데 OV_31 모델에는 아직 안 올라가 있네요", "추가 필요합니다"
    changed = plan(question, "model", wanted, others=[(situation, "modelDefinition")])
    assert {need["intent"] for need in changed["requirements"]} == {"UNSUPPORTED"} and changed["modelChange"]["model"] == "OV_31" and "DOOR_OPEN" in changed["modelChange"]["request"]
    changed = plan(question, "model", wanted)  # 분류가 앞 문장을 아예 빠뜨렸습니다
    assert changed["modelChange"]["request"] is None and changed["modelChange"]["model"] == "OV_31"


def test_a_lookup_beside_the_change_is_answered_on_its_own():
    question = "OV_31 모델 포트 알려 주고 WAFER_IN Flow 조건은 하나 더 있어야 해요"
    lookup, wanted = "OV_31 모델 포트 알려 주고", "WAFER_IN Flow 조건은 하나 더 있어야 해요"
    changed = plan(question, "model", wanted, others=[(lookup, "registration")])
    assert [need["intent"] for need in changed["requirements"]] == ["UNSUPPORTED", "registration"] and changed["requirements"][1]["inputs"]
    assert changed["modelChange"]["request"] == wanted and changed["modelChange"]["model"] == "OV_31" and len(changed["modelChange"]["needs"]) == 1


def test_other_work_beside_the_change_is_kept_apart():
    question = "OV_31 설비 재시작해 주고, OV_31 모델 WAFER_IN Flow 조건 범위를 넓혀 주세요"
    restart, wanted = question.split(", ")
    changed = plan(question, "model", restart, wanted)
    assert changed["modelChange"]["needs"] == [changed["requirements"][1]["id"]] and changed["modelChange"]["request"] == wanted


def test_without_an_answer_the_words_decide(monkeypatch):
    question = MODEL + "PURGE_SEC 파라미터 12로 바꿔 줘"
    result, _, store = turn(monkeypatch, question, item("SET", P, "PURGE_SEC", value="12"), kind=None)
    assert len(store.kinds) == 1 and result["status"] == "CREATED"
    assert plan(question, None)["modelChange"]["model"] == "ASH_12"
    assert "modelChange" not in plan(question, "other")  # 27B가 아니라고 했으면 낱말이 변경 같아도 변경으로 보지 않습니다


def test_a_new_model_is_made_when_only_the_model_knew(monkeypatch):
    store = Store(reply=new_model("OV_99", base="ASH_12"), kind="new")
    result = ask(monkeypatch, "ASH_12를 베이스 삼아 OV_99를 하나 파려고 합니다", store)
    assert result["status"] == "CREATED" and store.tc.created[0]["model"] == "OV_99" and store.tc.created[0]["spec"]["copyFrom"] == "ASH_12"


# ---------------------------------------------------------------- 2-1. 돌지 않게 하라는 말

SKIPS = [
    ("WAFER_IN Flow는 wafer가 TEST면 안 돌게 해 줘", "WAFER_IN", "wafer", "TEST"), ("WAFER_IN Flow에서 wafer가 TEST인 건은 건너뛰게 해 주세요", "WAFER_IN", "wafer", "TEST"),
    ("DOOR_REP Flow는 zone이 Z9일 때 실행하지 않도록 해 주세요", "DOOR_REP", "zone", "Z9"), ("DOOR_REP Flow, zone이 Z9면 무시하게 해 주세요", "DOOR_REP", "zone", "Z9"),
    ("PUMP_REP Flow는 kind가 DEMO이면 제외해 주세요", "PUMP_REP", "kind", "DEMO"),
]


@pytest.mark.parametrize(("question", "name", "path", "value"), SKIPS)
def test_a_value_to_skip_is_never_added_as_a_value_to_run(monkeypatch, question, name, path, value):
    for test in ("equals", "in", "contains", None):
        text = unclear(monkeypatch, MODEL + question, item("SET", FLOW, name, cond("ADD", path, value, test=test)))
        assert f"{value}일 때만 돌게 할지" in text and "아닐 때 돌게 할지" in text
    change = made(monkeypatch, MODEL + question, item("SET", FLOW, name, cond("ADD", path, value, test="not_equals")))
    assert when(path, "not_equals", value) in leaves(change)["and"]


@pytest.mark.parametrize(("said", "right"), [
    ("50 이상이면", "less_than"), ("50 초과면", "less_than_or_equal"), ("50 이하일 때는", "greater_than"), ("50 미만이면", "greater_than_or_equal"), ("50보다 크면", "less_than_or_equal"),
])
def test_a_size_to_skip_is_turned_around(monkeypatch, said, right):
    question = MODEL + f"DOOR_REP Flow는 speed가 {said} 안 돌게 해 줘"
    assert when("speed", right, 50) in leaves(made(monkeypatch, question, item("SET", FLOW, "DOOR_REP", cond("ADD", "speed", "50", test=right))))["and"]


@pytest.mark.parametrize(("question", "part", "expected"), [
    ("DOOR_REP Flow는 zone이 Z9일 때만 돌고 나머지는 안 타게 해 줘", cond("ADD", "zone", "Z9", test="equals"), when("zone", "equals", "Z9")),
    ("DOOR_REP Flow는 zone이 Z9가 아니면 안 타게 해 줘", cond("ADD", "zone", "Z9", test="equals"), when("zone", "equals", "Z9")),
    ("DOOR_REP Flow는 zone이 Z9가 아니면 그냥 넘어가게 해 줘", cond("ADD", "zone", "Z9", test="equals"), when("zone", "equals", "Z9")),
    ("DOOR_REP Flow는 zone이 Z9면 처리하고 아니면 건너뛰게 해 줘", cond("ADD", "zone", "Z9", test="equals"), when("zone", "equals", "Z9")),
    ("DOOR_REP Flow가 요즘 안 타서 문제예요. zone이 Z9일 때 돌게 해 줘", cond("ADD", "zone", "Z9", test="equals"), when("zone", "equals", "Z9")),
    ("DOOR_REP Flow는 speed가 50 이상일 때만 돌게 해 줘", cond("ADD", "speed", "50", test="greater_than_or_equal"), when("speed", "greater_than_or_equal", 50)),
    ("DOOR_REP Flow는 zone이 Z9가 아닐 때만 돌게 해 줘", cond("ADD", "zone", "Z9", test="not_equals"), when("zone", "not_equals", "Z9")),
])
def test_a_value_to_run_is_added_as_said(monkeypatch, question, part, expected):
    assert expected in leaves(made(monkeypatch, MODEL + question, item("SET", FLOW, "DOOR_REP", part)))["and"]


def test_a_value_called_skip_is_only_a_value(monkeypatch):
    for question in ("DOOR_REP Flow에 mode가 SKIP인 조건 추가해 줘", "DOOR_REP Flow는 mode가 SKIP일 때만 돌게 해 줘"):
        change = made(monkeypatch, MODEL + question, item("SET", FLOW, "DOOR_REP", cond("ADD", "mode", "SKIP", test="equals")))
        assert when("mode", "equals", "SKIP") in leaves(change)["and"]


def test_several_values_to_skip_are_all_skipped(monkeypatch):
    question = MODEL + "DOOR_REP Flow는 zone이 Z8이거나 Z9면 안 타게 해 줘"
    change = made(monkeypatch, question, item("SET", FLOW, "DOOR_REP", cond("ADD", "zone", "Z8", "Z9", test="not_equals")))
    wanted = {"and": [when("side", "equals", "LEFT"), when("zone", "not_equals", "Z8"), when("zone", "not_equals", "Z9")]}
    assert leaves(change) == wanted
    assert "돌게 할지" in unclear(monkeypatch, question, item("SET", FLOW, "DOOR_REP", cond("ADD", "zone", "Z8", "Z9", test="in")))


def test_a_value_to_skip_leaves_the_list_and_the_others_alone(monkeypatch):
    skip = MODEL + "WAFER_OUT Flow는 lane이 L3이면 안 타게 해 주세요"
    assert leaves(made(monkeypatch, skip, item("SET", FLOW, "WAFER_OUT", cond("REMOVE_VALUE", "lane", "L3")))) == {"and": [when("lane", "in", ["L1", "L2"])]}
    assert leaves(made(monkeypatch, MODEL + "WAFER_OUT Flow lane 조건에서 L3은 빼 주세요", item("SET", FLOW, "WAFER_OUT", cond("REMOVE_VALUE", "lane", "L3")))) == {
        "and": [when("lane", "in", ["L1", "L2"])]}
    assert "돌게 할지" in unclear(monkeypatch, MODEL + "WAFER_OUT Flow는 lane이 L9이면 안 타게 해 주세요", item("SET", FLOW, "WAFER_OUT", cond("ADD_VALUE", "lane", "L9")))


def test_the_only_value_to_skip_is_removed_or_turned_over(monkeypatch):
    assert leaves(made(monkeypatch, MODEL + "DOOR_REP Flow에서 side가 LEFT인 조건은 제외해 주세요", item("SET", FLOW, "DOOR_REP", cond("REMOVE", "side", "LEFT")))) is None
    change = made(monkeypatch, MODEL + "DOOR_REP Flow는 side가 LEFT면 안 타게 바꿔 주세요", item("SET", FLOW, "DOOR_REP", cond("SET", "side", "LEFT", test="not_equals")))
    assert leaves(change) == {"and": [when("side", "not_equals", "LEFT")]}


def test_skipping_in_one_flow_says_nothing_of_another(monkeypatch):
    question = MODEL + "WAFER_IN Flow는 zone이 Z9면 안 타게 하고, DOOR_REP Flow는 zone이 Z9일 때만 돌게 해 줘"
    result, tc, _ = turn(monkeypatch, question, item("SET", FLOW, "WAFER_IN", cond("ADD", "zone", "Z9", test="not_equals")), item("SET", FLOW, "DOOR_REP", cond("ADD", "zone", "Z9", test="equals")))
    assert result["status"] == "CREATED" and [leaves(change)["and"][1]["comparison"] for change in tc.proposed[0]] == ["not_equals", "equals"]


def test_the_answer_to_the_question_about_running_is_followed(monkeypatch):
    question = MODEL + "DOOR_REP Flow는 zone이 Z9면 안 타게 해 줘"
    first, _, _ = turn(monkeypatch, question, item("SET", FLOW, "DOOR_REP", cond("ADD", "zone", "Z9", test="equals")))
    right, wrong = (item("SET", FLOW, "DOOR_REP", cond("ADD", "zone", "Z9", test=test)) for test in ("not_equals", "equals"))
    assert when("zone", "not_equals", "Z9") in leaves(made(monkeypatch, "아닐 때 돌게요", right, prior=first))["and"]
    assert "돌게 할지" in unclear(monkeypatch, "아닐 때 돌게요", wrong, prior=first)
    assert when("zone", "equals", "Z9") in leaves(made(monkeypatch, "Z9일 때만 돌게 해 주세요", wrong, prior=first))["and"]


# ---------------------------------------------------------------- 2-2. 어디서 읽을지만 말한 경로

@pytest.mark.parametrize(("question", "part", "expected"), [
    ("WAFER_IN Flow 필드에 toolNo도 실어 주세요. metadata에 있는 값입니다", put("ADD", "toolNo", "metadata"), {"from": "metadata", "path": "toolNo"}),
    ("WAFER_IN Flow에 toolNo 필드를 메타데이터에서 읽어 넣어 주세요", put("ADD", "toolNo", "메타데이터"), {"from": "metadata", "path": "toolNo"}),
    ("WAFER_IN Flow에 lotNo 필드 추가해 줘. data에서 읽으면 돼", put("ADD", "lotNo", "data"), "lotNo"),
    ("WAFER_IN Flow에 shift 필드 추가해 줘. param에 있어", put("ADD", "shift", "param"), {"from": "param", "path": "shift"}),
    ("WAFER_IN Flow의 waferId 필드는 metadata에서 읽게 바꿔 줘", put("SET", "waferId", "metadata"), {"from": "metadata", "path": "waferId"}),
    # 필드의 이름이 metadata이거나 경로를 온전히 말했습니다
    ("WAFER_IN Flow에 metadata 필드 추가해 줘", put("ADD", "metadata", "metadata"), "metadata"),
    ("WAFER_IN Flow에 toolNo 필드를 metadata.eqpNo로 넣어 줘", put("ADD", "toolNo", "metadata.eqpNo"), {"from": "metadata", "path": "eqpNo"}),
])
def test_where_to_read_is_not_what_to_read(monkeypatch, question, part, expected):
    change = made(monkeypatch, MODEL + question, item("SET", FLOW, "WAFER_IN", part))
    assert cells(change)["actionDataIndex"]["fields"][part["name"]] == expected


def test_a_place_without_a_name_is_asked(monkeypatch):
    assert "chamber 필드에 넣을 값의 경로" in unclear(monkeypatch, MODEL + "WAFER_IN Flow의 chamber 필드는 data에서 읽게 바꿔 줘", item("SET", FLOW, "WAFER_IN", put("SET", "chamber", "data")))
    assert "조건에 쓸 경로" in unclear(monkeypatch, MODEL + "DOOR_REP Flow에 metadata가 Z9인 조건 추가해 줘", item("SET", FLOW, "DOOR_REP", cond("ADD", "metadata", "Z9")))
    change = made(monkeypatch, MODEL + "MDF WAFER_MES에 toolNo 필드 추가해 줘. metadata에 있어", item("SET", MDF, "WAFER_MES", put("ADD", "toolNo", "metadata", required=None)))
    assert cells(change)["fields"][-1] == {"name": "toolNo", "var": "toolNo", "required": True}


# ---------------------------------------------------------------- 2-3. 수에 붙은 단위

@pytest.mark.parametrize(("name", "said", "value", "sent"), [
    ("PURGE_SEC", "2분 10초", "2분 10초", "130"), ("PURGE_SEC", "1시간 5분", "1시간 5분", "3900"), ("PURGE_SEC", "2분10초", "2분10초", "130"), ("PURGE_SEC", "2분 10초", "2분", "130"),
    ("PURGE_SEC", "2분 10초", "130", "130"), ("PURGE_SEC", "1시간", "1시간", "3600"), ("VENT_WAIT", "1분 5초", "1분 5초", "65000"), ("PURGE_LIMIT", "6회", "6회", "6"),
    ("PURGE_LIMIT", "6번", "6번", "6"), ("PURGE_LIMIT", "80%", "80%", "80"), ("PURGE_LIMIT", "90도", "90도", "90"), ("PURGE_LIMIT", "12개", "12", "12"),
    ("RUN_MODE", "3회", "3회", "3회"), ("HOLD_TEXT", "1분 30초", "1분 30초", "1분 30초"),  # 지금 값이 수가 아니면 말한 그대로입니다
])
def test_a_number_takes_the_unit_of_its_column(monkeypatch, name, said, value, sent):
    assert made(monkeypatch, MODEL + f"{name} 파라미터를 {said}로 바꿔 줘", item("SET", P, name, value=value))["cells"] == {"value": sent}


def test_what_is_not_a_number_is_asked_where_a_number_was(monkeypatch):
    first, tc, _ = turn(monkeypatch, MODEL + "PURGE_LIMIT 파라미터를 OFF로 바꿔 줘", item("SET", P, "PURGE_LIMIT", value="OFF"))
    assert first["status"] == "ASK" and "지금 4입니다" in first["text"] and not tc.proposed
    assert made(monkeypatch, "OFF요", item("SET", P, "PURGE_LIMIT", value="OFF"), prior=first)["cells"] == {"value": "OFF"}  # 다시 말했으므로 글자를 넣습니다
    assert "어떤 단위의 수로" in unclear(monkeypatch, MODEL + "PURGE_LIMIT 파라미터를 1분 30초로 바꿔 줘", item("SET", P, "PURGE_LIMIT", value="1분 30초"))
    assert "수로 알려" in unclear(monkeypatch, MODEL + "PURGE_LIMIT 파라미터를 12kPa로 바꿔 줘", item("SET", P, "PURGE_LIMIT", value="12kPa"))


def test_values_of_new_rows_stay_as_said(monkeypatch):
    assert made(monkeypatch, MODEL + "WASH_COUNT 파라미터를 3회로 추가해 줘", item("ADD", P, "WASH_COUNT", value="3회"))["cells"] == {"value": "3회"}
    assert made(monkeypatch, MODEL + "WASH_SEC 파라미터를 1분 30초로 추가해 줘", item("ADD", P, "WASH_SEC", value="1분 30초"))["cells"] == {"value": "90"}
    assert "어떤 단위의 수로" in unclear(monkeypatch, MODEL + "WASH_HOLD 파라미터를 1분 30초로 추가해 줘", item("ADD", P, "WASH_HOLD", value="1분 30초"))


def test_spoken_numbers():
    assert [counted(value) for value in ("3회", "80 %", "1,200개", "3회차", "v3번", "12")] == ["3", "80", "1,200", "3회차", "v3번", "12"]
    assert in_unit("1분", "지금 1분 30초인데 1분으로", "s") == ("60", "1분") and in_unit("30초", "30초, 1분", "s") == ("30", "30초") and in_unit("1분 30초", "1분 30초", None) is None


# ---------------------------------------------------------------- 3-1. 화살표

@pytest.mark.parametrize("arrow", ["->", " -> ", "-->", " => ", "→", " ⇒ ", " ~> "])
def test_an_arrow_is_from_and_to(monkeypatch, arrow):
    assert made(monkeypatch, MODEL + f"PURGE_LIMIT 파라미터 값 4{arrow}9로요", item("SET", P, "PURGE_LIMIT", value="9"))["cells"] == {"value": "9"}
    change = made(monkeypatch, MODEL + f"DOOR_REP Flow side 조건 LEFT{arrow}RIGHT", item("SET", FLOW, "DOOR_REP", cond("SET", "side", "RIGHT", test="equals", old="LEFT")))
    assert leaves(change) == {"and": [when("side", "equals", "RIGHT")]}


def test_an_arrow_says_no_size(monkeypatch):
    change = made(monkeypatch, MODEL + "PUMP_REP Flow rpm 조건 100 -> 150", item("SET", FLOW, "PUMP_REP", cond("SET", "rpm", "150", old="100")))
    assert when("rpm", "greater_than_or_equal", 150) in leaves(change)["and"]
    assert made(monkeypatch, MODEL + "PURGE_LIMIT 파라미터 -> 9", item("SET", P, "PURGE_LIMIT", value="9"))["cells"] == {"value": "9"}
    result, tc, _ = turn(monkeypatch, MODEL + "PURGE_LIMIT 파라미터 값 4 -> 9", item("SET", P, "PURGE_LIMIT", value="4"))
    assert not tc.proposed and "이미 말씀하신 값과 같습니다" in result["text"]  # 앞의 수는 지금 값입니다


def test_an_arrow_in_a_name_or_a_quote_is_kept(monkeypatch):
    assert with_called("A->B 6 -> 8", ["A->B"]).split() == ["A->B", "6", "에서", "8"] and with_called("'X->Y'를 3 → 4").split() == ["X->Y", "를", "3", "에서", "4"]
    assert with_called("a >= 3, b <= 4, c <-> d, e <=> f") == "a >= 3, b <= 4, c <-> d, e <=> f"
    assert made(monkeypatch, MODEL + "'A->B' 파라미터 7 -> 8로 바꿔 줘", item("SET", P, "A->B", value="8"))["cells"] == {"value": "8"}


def test_an_arrow_line_after_a_body_is_not_swallowed(monkeypatch):
    question = MODEL + "MDF WAFER_MES 본문을 이걸로 바꿔 줘\nCMD=WAFER\nPURGE_LIMIT 4 -> 9"
    assert "어디까지인지" in unclear(monkeypatch, question, item("SET", MDF, "WAFER_MES", template="CMD=WAFER"))


# ---------------------------------------------------------------- 3-2. 말한 지금 값을 새 값으로 바꾸는 조건

@pytest.mark.parametrize("said", ["IDLE 말고 BUSY로", "IDLE 대신 BUSY로", "IDLE에서 BUSY로", "IDLE -> BUSY", "IDLE이 아니라 BUSY로"])
def test_a_present_value_replaced_by_a_new_one(monkeypatch, said):
    question = MODEL + f"PUMP_REP Flow phase 조건만 {said} 바꿔 줘"
    # 있는 조건과 같은 경로를 새 조건으로 적었으면 바꿀지 더할지 되묻습니다
    assert "phase 조건이 이미 있습니다" in unclear(monkeypatch, question, item("SET", FLOW, "PUMP_REP", cond("ADD", "phase", "BUSY", test="equals")))
    change = made(monkeypatch, question, item("SET", FLOW, "PUMP_REP", cond("SET", "phase", "BUSY", old="IDLE")))
    assert leaves(change) == {"and": [when("phase", "equals", "BUSY"), when("line", "equals", "IDLE"), when("rpm", "greater_than_or_equal", 100)]}


def test_a_copied_condition_is_replaced_too(monkeypatch):
    question = MODEL + "SOCKET 메시지 WAFER_BACK의 Flow는 DOOR_REP Flow 복사해서 만들고 side 조건만 LEFT 말고 RIGHT로 해 줘"
    result, tc, _ = turn(monkeypatch, question, item("ADD", SOCKET, "WAFER_BACK", same_as="DOOR_REP"), item("ADD", FLOW, "WAFER_BACK", cond("ADD", "side", "RIGHT", test="equals"), same_as="DOOR_REP"))
    assert result["status"] == "CREATED" and leaves(tc.proposed[0][1]) == {"and": [when("side", "equals", "RIGHT")]}


def test_only_the_named_condition_is_replaced(monkeypatch):
    add = [cond("ADD", "zone", "BUSY", test="equals")]
    assert "조건에 쓸 경로를" in unclear(monkeypatch, MODEL + "PUMP_REP Flow 조건을 IDLE 말고 BUSY로 바꿔 줘", item("SET", FLOW, "PUMP_REP", *add))  # 27B가 지어낸 경로입니다
    assert "이미 있습니다" in unclear(monkeypatch, MODEL + "PUMP_REP Flow phase 조건은 BUSY로 해 줘", item("SET", FLOW, "PUMP_REP", cond("ADD", "phase", "BUSY", test="equals")))  # 지금 값을 부르지 않았습니다
    change = made(monkeypatch, MODEL + "WAFER_OUT Flow lane 조건은 L3 말고 L4로 바꿔 줘", item("SET", FLOW, "WAFER_OUT", cond("SET", "lane", "L4", old="L3")))
    assert leaves(change) == {"and": [when("lane", "in", ["L1", "L2", "L4"])]}
    change = made(monkeypatch, MODEL + "WAFER_OUT Flow lane 조건에 L3 말고 L4도 넣어 줘", item("SET", FLOW, "WAFER_OUT", cond("ADD_VALUE", "lane", "L4")))
    assert leaves(change) == {"and": [when("lane", "in", ["L1", "L2", "L3", "L4"])]}


# ---------------------------------------------------------------- 3-3·3-4. 있는 행의 안에 더하기

@pytest.mark.parametrize(("question", "reply", "column"), [
    ("MDF WAFER_MES에 toolNo 필드 추가해 줘", item("ADD", MDF, "WAFER_MES", put("ADD", "toolNo", required=None)), "fields"),
    ("MDF WAFER_MES에 필드 하나 추가해 줘. 이름은 toolNo야", item("ADD", MDF, None, put("ADD", "toolNo", required=None)), "fields"),
    ("DOOR_REP Flow에 zone이 Z9인 조건 추가해 줘", item("ADD", FLOW, "DOOR_REP", cond("ADD", "zone", "Z9")), "workflowFilter"),
    ("DOOR_REP Flow에도 zone이 Z9인 조건 넣어 줘", item("SET", FLOW, None, cond("ADD", "zone", "Z9")), "workflowFilter"),
    ("WAFER_IN Flow 필드에 toolNo 넣어 줘", item("ADD", FLOW, "WAFER_IN", put("ADD", "toolNo")), "actionDataIndex"),
])
def test_adding_inside_a_row_changes_the_row(monkeypatch, question, reply, column):
    change = made(monkeypatch, MODEL + question, reply)
    assert change["op"] == "SET" and list(change["cells"]) == [column]


@pytest.mark.parametrize("question", ["MDF WAFER_MES를 toolNo 필드로 추가해 줘", "MDF WAFER_MES 새로 만들어 줘. toolNo 필드에 넣고", "새 MDF WAFER_MES 만들어 줘. 필드는 toolNo", "WAFER_MES라는 MDF를 만들어 줘. 필드는 toolNo"])
def test_making_a_row_that_exists_is_still_refused(monkeypatch, question):
    status, text = asked(monkeypatch, MODEL + question, item("ADD", MDF, "WAFER_MES", put("ADD", "toolNo", required=None)), tc=Tc(rows=ROWS))
    assert status == "REJECTED" and "이미 있습니다" in text
    status, text = asked(monkeypatch, "ASH_12 모델에 Report 10을 만들고 2101 넣어 줘", item("ADD", REPORT, "10", {"edit": "ADD", "kind": "item", "name": "2101"}), comm="SECS")
    assert status == "REJECTED" and "이미 있습니다" in text


def test_a_name_left_out_is_the_only_row_named(monkeypatch):
    first, _, _ = turn(monkeypatch, MODEL + "MDF DOOR_MES에 필드가 모자라요. 더 넣어 주세요", item("SET", MDF, None, put("ADD", "speedNo", required=None)))
    assert first["status"] == "ASK" and "필드의 이름" in first["text"] and "MDF 메시지의 이름" not in first["text"]  # 지어낸 필드 이름은 쓰지 않습니다
    assert [field["name"] for field in cells(made(monkeypatch, "speedNo로 해 주세요", item("ADD", MDF, "DOOR_MES", put("ADD", "speedNo", required=None)), prior=first))["fields"]] == ["side", "speedNo"]


@pytest.mark.parametrize(("question", "items"), [
    ("MDF WAFER_MES랑 DOOR_MES에 필드 추가해 줘", [item("SET", MDF, None, put("ADD", "toolNo", required=None))]),  # 둘을 불렀습니다
    ("MDF에 필드 추가해 줘", [item("SET", MDF, None, put("ADD", "toolNo", required=None))]),
    ("MDF WAFER_MES에 toolNo 필드 추가하고 다른 데도 넣어 줘", [item("SET", MDF, "WAFER_MES", put("ADD", "toolNo", required=None)), item("SET", MDF, None, put("ADD", "toolNo", required=None))]),
    ("MDF WAFER_MES처럼 하나 더 만들어 줘", [item("ADD", MDF, None, same_as="WAFER_MES")]), ("Flow에서 쓰는 WAFER_IN 메시지 지워 줘", [item("REMOVE", FLOW, None)]),
])
def test_a_name_left_out_is_asked_when_it_is_not_clear(monkeypatch, question, items):
    assert "이름을 알려 주세요" in unclear(monkeypatch, MODEL + question, *items)


# ---------------------------------------------------------------- 3-5. 잘못 적은 이름

@pytest.mark.parametrize(("said", "held", "reply"), [
    ("DOOR_RP Flow 지워 줘", "DOOR_REP", item("REMOVE", FLOW, "DOOR_REP")), ("PURGE_SCE 파라미터 12로 바꿔 줘", "PURGE_SEC", item("SET", P, "PURGE_SEC", value="12")),
    ("PURGE_LIMT 파라미터 지워 줘", "PURGE_LIMIT", item("REMOVE", P, "PURGE_LIMIT")), ("MDF DOR_MES 지워 줘", "DOOR_MES", item("REMOVE", MDF, "DOOR_MES")),
    ("WAFER_OT Flow 조건 다 지워 줘", "WAFER_OUT", item("SET", FLOW, "WAFER_OUT", cond("REMOVE", "*"))),
])
def test_a_mistyped_name_is_told(monkeypatch, said, held, reply):
    """27B가 바로잡아 적은 이름이 모델에 있으면 받고 알립니다. 적힌 그대로 옮겼으면 비슷한 이름을 보이며 되묻습니다."""
    result, tc, _ = turn(monkeypatch, MODEL + said, reply)
    assert result["status"] == "CREATED" and tc.proposed[0][0]["name"] == held and re.search(rf"이름을 말씀하지 않아 {held}(?:으)?로 읽었습니다\.", result["text"])
    typed = said.split()[0 if "MDF" not in said else 1]
    text = unclear(monkeypatch, MODEL + said, reply | {"name": typed})
    assert f"{typed}" in text and "이 모델에 없습니다" in text and held in text


@pytest.mark.parametrize("answer", ["아 오타네요. DOOR_REP요", "잘못 적었어요. DOOR_REP입니다", "그거 말고 DOOR_REP요", "DOOR_RP가 아니라 DOOR_REP요", "DOOR_REP요"])
def test_a_corrected_name_is_not_asked_again(monkeypatch, answer):
    reply = item("REMOVE", FLOW, "DOOR_REP")
    first, _, _ = turn(monkeypatch, MODEL + "DOOR_RP Flow 지워 줘", item("REMOVE", FLOW, "DOOR_RP"))
    assert first["status"] == "ASK"
    assert made(monkeypatch, answer, reply, prior=first)["op"] == "REMOVE"


def test_a_name_that_was_not_corrected_is_told(monkeypatch):
    first, _, _ = turn(monkeypatch, MODEL + "GATE_NO 파라미터 추가하고 PURGE_LIMIT도 바꿔 줘", item("SET", P, "PURGE_LIMIT", value=None))
    for said, name in (("PURGE_LIMIT는 9요", "PURGE_LIMIT"), ("값을 잘못 말했네요. PURGE_SEC를 9로요", "PURGE_SEC")):  # 뒤의 것이 바로잡은 것은 값입니다
        result, tc, _ = turn(monkeypatch, said, item("SET", P, name, value="9"), prior=first)
        assert result["status"] == "CREATED" and [change["name"] for change in tc.proposed[0]] == [name] and re.search(r"GATE_NO\S* .*넣지 않았습니다", result["text"])


# ---------------------------------------------------------------- 3-6. 새로 더해 달라는 말

@pytest.mark.parametrize("said", ["레지스터 하나 늘려 주세요", "레지스터가 하나 모자라요", "레지스터가 하나 더 필요해요", "레지스터가 하나 더 있어야 해요", "레지스터 한 개 더 늘렸으면 합니다"])
def test_words_that_ask_for_one_more(monkeypatch, said):
    first, _, _ = turn(monkeypatch, MODEL + f"BATH_STATUS 그룹에 {said}", item("ADD", REGISTER, None, owner="BATH_STATUS"), comm="PLC")
    text = unclear(monkeypatch, "phLevel, FLOAT32", item("ADD", REGISTER, "phLevel", owner="BATH_STATUS", dataType="FLOAT32"), prior=first, comm="PLC")
    assert "워드 오프셋" in text and "추가해 달라고" not in text
    change = made(monkeypatch, "phLevel, FLOAT32, 워드 오프셋 7", item("ADD", REGISTER, "phLevel", owner="BATH_STATUS", dataType="FLOAT32", wordOffset="7"), prior=first, comm="PLC")
    assert change["op"] == "ADD" and change["cells"] == {"dataType": "FLOAT32", "wordOffset": "7"}


def test_who_already_asked_to_add_is_not_told_to_ask(monkeypatch):
    text = unclear(monkeypatch, "ASH_12 모델 그룹이 하나 더 필요해요. BATH_STATUS는 두고 RINSE_STATUS는 바꿔 주세요", item("SET", GROUP, "RINSE_STATUS", pollPeriodMs="500"), comm="PLC")
    assert "추가해 달라고 말씀해" not in text
