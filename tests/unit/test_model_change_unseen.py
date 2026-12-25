"""처음 보는 문장에서 틀린 유형입니다. 유형마다 변경안이 되는 예와, 되면 안 되어 되묻는 예를 함께 둡니다. 이름과 값은 모두 지어낸 것입니다."""

import json

import pytest

from model_change_case import RULES, Made, Tc, cond, flow, item, link, mdf, put, when
from nori_ai_broker.model_change import find_target, route
from test_model_change_kinds import EVENT, FLOW, MDF, P, REPORT, SOCKET, TYPE, asked, cells, made, row


# ---------------------------------------------------------------- 1. "모델"이라는 말 없이 종류 앞에 부른 모델

@pytest.mark.parametrize(("question", "model"), [
    ("OV_31 변수 4001 지워 줘", "OV_31"), ("OV_31 이벤트 5100이랑 5200 꺼 줘", "OV_31"), ("OV_31 변수 중 4001은 지워 줘", "OV_31"), ("OV_31 변수 SVID 4001 삭제해 줘", "OV_31"),
    ("OV_31 리포트 60에 변수 4001 추가해 줘", "OV_31"), ("OV_31 파라미터 SOAK_SEC 12로 바꿔 줘", "OV_31"), ("OV_31 파라미터 SOAK_SEC를 HOLD_SEC랑 같게 해 줘", "OV_31"),
    ("OV_31 파라미터 SOAK_SEC랑 HOLD_SEC 지워 줘", "OV_31"), ("OV_31 파라미터 좀 고치고 싶어. SOAK_SEC는 12로 해 줘", "OV_31"),
    ("OV_31 파라미터 변경 요청합니다. SOAK_SEC 12로 해 주세요", "OV_31"), ("OV_31 메시지 TRAY_DONE 설명을 '대기'로 바꿔 줘", "OV_31"),
    ("OV_31 Flow TRAY_DONE에 lotType이 A인 조건 추가해 줘", "OV_31"), ("OV_31 DCOP 항목 TEMP_AVG 지워 줘", "OV_31"),
    ("OV_LINE_MODEL_T02_park 이벤트 손보려고 해요. 5100 꺼 줘", "OV_LINE_MODEL_T02_park"), ("OV_LINE_MODEL_T02 Flow 하나 추가하고 싶어", "OV_LINE_MODEL_T02"),
    # 뒤에 부른 것이 모델입니다
    ("TRAY_DONE Flow OV_31에 추가해 줘", "OV_31"), ("TRAY_DONE 메시지 OV_31 설비에 추가해 줘", "OV_31"), ("OV_31의 LOAD_MODEL_NO 파라미터 3으로 바꿔 줘", "OV_31"),
    # 앞의 이름이 바꿀 행입니다
    ("HOLD_SEC 파라미터 7로 바꿔 줘", None), ("HOLD_SEC 파라미터를 SOAK_SEC랑 같게 해 줘", None), ("HOLD_SEC 파라미터 SOAK_SEC랑 똑같이 맞춰 줘", None),
    ("HOLD_SEC 파라미터 SOAK_SEC 값으로 맞춰 줘", None), ("HOLD_SEC 파라미터 지우고 SOAK_SEC 추가해 줘", None), ("HOLD_SEC 파라미터는 12로, SOAK_SEC는 5로 바꿔 줘", None),
    ("HOLD_SEC 파라미터, SOAK_SEC 파라미터 지워 줘", None), ("HOLD_SEC 파라미터 지워 줘. SOAK_SEC도 지워 줘", None), ("HOLD_SEC 파라미터 변경 요청합니다. 12로 해 주세요", None),
    ("TRAY_DONE 메시지 수정하고, LOT_END 지워 줘", None),
    ("TRAY_DONE Flow lotType이 A일 때만 돌게 해 줘", None), ("TRAY_DONE Flow CHECK_IN 액션으로 바꿔 줘", None), ("TRAY_DONE Flow waferId 필드 지워 줘", None),
    ("TRAY_DONE Flow에 PRE_CHECK 연결해 줘", None), ("TRAY_DONE 메시지 LOT_END처럼 만들어 줘", None), ("OVEN_TEMP 변수 4001로 추가해 줘", None),
    ("BATH_STATUS 그룹 bathTemp 레지스터 지워 줘", None), ("S6F11 이벤트 7001 연결해 줘", None),
    ("TRAY_DONE 메시지 LOT_END 복사해서 만들어 줘", None), ("TRAY_DONE 메시지 LOT_END랑 완전히 같게 만들어 줘", None), ("TRAY_DONE 메시지 LOT_END 다음에 추가해 줘", None),
    ("BATH_STATUS 그룹 bathTemp 온도 레지스터 지워 줘", None), ("OV_31 그룹 BATH_STATUS에 bathPump 레지스터 추가해 줘", "OV_31"),
    # 종류 바로 뒤의 칸 이름은 바꿀 행이 아니고, 이름 둘이 이어지면 앞의 것이 모델입니다
    ("OV_31 bathTemp 레지스터 scale 0.1로 바꿔 줘", "OV_31"), ("bathTemp 레지스터 scale 0.1로 바꿔 줘", None), ("OV_31에서 bathTemp 레지스터 unit C로 바꿔 줘", "OV_31"),
    ("OV_31의 bathTemp 레지스터 offset 3으로", "OV_31"), ("OV_31 TRAY_DONE Flow actionName CHECK_IN으로 바꿔 줘", "OV_31"), ("TRAY_DONE Flow actionName CHECK_IN으로 바꿔 줘", None),
    ("OV_31 GAS_A DCOP collectionRule MAX로 바꿔 줘", "OV_31"), ("OV_31 BATH_STATUS PLC 그룹 pollPeriodMs 500으로 바꿔 줘", "OV_31"),
    # 어느 쪽이 모델인지 글로는 알 수 없습니다
    ("TRAY_DONE 메시지 OV_31에 설명 '투입'으로 추가해 줘", None), ("OV_31 파라미터 SOAK_SEC 지우고 OV_32에 HOLD_SEC 추가해 줘", None),
])
def test_a_name_before_a_kind_is_the_model_when_the_row_is_named_after_it(question, model):
    assert find_target(question, RULES).name == model


@pytest.mark.parametrize(("question", "kind"), [
    ("OV_31 이벤트 5100 꺼 줘", "CHANGE"), ("OV_31 변수 4001 지워 줘", "CHANGE"), ("OV_LINE_MODEL_T02 파라미터 손보려고요. SOAK_SEC 12로 바꿔 줘", "CHANGE"),
    ("OV_31 파라미터 SOAK_SEC 12로 바꿔 줘", "PARAMETER"),  # 설비의 파라미터일 수 있어 지금처럼 되묻습니다
    ("OV_31 ECID 4001 값을 5로 바꿔 줘", None), ("OV_31 변수 4001 5로 바꿔 줘", None),  # 설비에 값을 넣는 일입니다
    ("OV_31 이벤트 5100 꺼진 거 있어?", None), ("이벤트 5100 꺼 줘", None),
])
def test_a_number_of_a_named_model_is_a_change(question, kind):
    assert route(question, question, RULES).kind == kind


def test_the_model_before_the_kind_is_changed(monkeypatch):
    (change,), _ = made(monkeypatch, "ASH_12 이벤트 7002 켜 줘", item("SET", EVENT, "7002", enabled="true"), comm="SECS")
    assert change["name"] == "7002" and cells(change) == {"enabled": "true"}
    (change,), _ = made(monkeypatch, "ASH_MODEL_T01_kim 파라미터 좀 손보려고요. RETRY_MAX 5로 바꿔 줘", item("SET", P, "RETRY_MAX", value="5"))
    assert change["name"] == "RETRY_MAX" and cells(change) == {"value": "5"}


@pytest.mark.parametrize(("question", "kind"), [
    ("OV_31 모델 TRAY_DONE은 CHECK_IN 액션으로 도는데 PRE_CHECK로 돌려 줘", "CHANGE"), ("OV_31 모델 TRAY_DONE Flow 한번 돌려 줘", None), ("OV_31 모델을 V2로 돌려 줘", None),
    ("OV_31 설비를 AUTO로 돌려 줘", None),
])
def test_turning_to_a_name_is_a_change_and_running_is_not(question, kind):
    assert route(question, question, RULES).kind == kind


# ---------------------------------------------------------------- 2. 지금 값을 함께 말한 요청

@pytest.mark.parametrize(("comm", "question", "reply", "sent"), [
    ("SOCKET", "ASH_12 모델 TRAY_OUT Flow 액션이 지금은 FREE_SLOT 이거든. HOLD_SLOT 으로 해 줘", item("SET", FLOW, "TRAY_OUT", actionName="HOLD_SLOT"), {"actionName": "HOLD_SLOT"}),
    ("SOCKET", "ASH_12 모델 TRAY_OUT은 FREE_SLOT 액션으로 돌고 있는데 HOLD_SLOT으로 돌려 줘", item("SET", FLOW, "TRAY_OUT", actionName="HOLD_SLOT"), {"actionName": "HOLD_SLOT"}),
    ("SECS", "ASH_12 모델 리포트 20에는 지금 2101이 들어 있는데 1101로 바꿔 줘", item("SET", REPORT, "20", variableId="1101"), {"variableId": "1101"}),
])
def test_the_present_value_said_beside_the_new_one_is_not_asked(monkeypatch, comm, question, reply, sent):
    (change,), _ = made(monkeypatch, question, reply, comm=comm)
    assert change["op"] == "SET" and cells(change) == sent


@pytest.mark.parametrize(("question", "reply", "said"), [
    # 바꾸지 않는 칸의 값입니다
    ("ASH_12 모델 JOB_START Flow 액션을 HOLD_JOB으로 바꾸고 START_MES 어쩌고", item("SET", FLOW, "JOB_START", actionName="HOLD_JOB"), "START_MES를 어떻게"),
    ("ASH_12 모델 TRAY_OUT Flow 액션을 HOLD_SLOT으로 바꾸고 READ_TRAY 확인", item("SET", FLOW, "TRAY_OUT", actionName="HOLD_SLOT"), "READ_TRAY를 어떻게"),
])
def test_a_value_of_another_column_is_still_asked(monkeypatch, question, reply, said):
    assert said in asked(monkeypatch, question, reply)[1]


def test_a_present_value_that_is_also_a_named_row_is_asked(monkeypatch):
    """지금 값과 이름이 같은 메시지를 지우라고 했는데 27B가 빠뜨렸으면 말없이 넘기지 않습니다."""
    tc = Tc(rows=[Made(SOCKET, "SCAN_IN"), Made(SOCKET, "SCAN_OUT"), flow("SCAN_IN", "SCAN_OUT")])
    text = asked(monkeypatch, "ASH_12 모델 SCAN_IN Flow 액션을 SCAN_ALL로 바꾸고 SCAN_OUT 메시지는 지워 줘", item("SET", FLOW, "SCAN_IN", actionName="SCAN_ALL"), tc=tc)[1]
    assert "SCAN_OUT" in text and "어떻게" in text


    text = asked(monkeypatch, "ASH_12 모델 리포트 20의 변수를 1101로 바꾸고 변수 2101도 지워 줘", item("SET", REPORT, "20", variableId="1101"), comm="SECS")[1]
    assert "2101에 대해 무엇을" in text


# ---------------------------------------------------------------- 3. 본뜬 행의 내용을 되풀이해 적은 답

COPY = "ASH_12 모델에 JOB_BEGIN 메시지를 JOB_START처럼 만들고 그 Flow도 JOB_START Flow랑 똑같이 만들어 줘"
REPEATED = [cond("ADD", "jobType", "MASS"), cond("ADD", "sheetCount", "0", test="greater_than"), put("ADD", "jobId", "jobId"), put("ADD", "recipe", "recipeName"),
            put("ADD", "tool", "metadata.toolId"), link("ADD", "OVEN_TEMP")]
NEW_JOB = item("ADD", SOCKET, "JOB_BEGIN", same_as="JOB_START")


def test_what_the_copied_row_already_has_is_dropped(monkeypatch):
    changes, _ = made(monkeypatch, COPY, NEW_JOB, item("ADD", FLOW, "JOB_BEGIN", *REPEATED, same_as="JOB_START"))
    assert [(change["node"], change["name"], change["like"]["name"], change["cells"]) for change in changes] == [
        (SOCKET, "JOB_BEGIN", "JOB_START", {}), (FLOW, "JOB_BEGIN", "JOB_START", {})]


def test_what_differs_from_the_copied_row_is_kept(monkeypatch):
    question = COPY.replace("똑같이", "똑같이 하되 lineId 필드를 넣어서")
    _, change = made(monkeypatch, question, NEW_JOB, item("ADD", FLOW, "JOB_BEGIN", *REPEATED, put("ADD", "lineId"), same_as="JOB_START"))[0]
    now = json.loads(row("SOCKET", FLOW, "JOB_START").cells["actionDataIndex"])
    assert cells(change) == {"actionDataIndex": now | {"fields": now["fields"] | {"lineId": "lineId"}}}


@pytest.mark.parametrize(("more", "part", "said"), [
    ("jobType은 TEST일 때만", cond("ADD", "jobType", "MASS"), "jobType 조건의 값"),  # 말한 값 대신 본뜰 값을 적었습니다
    ("recipe 필드는 ppid에서 읽게", put("ADD", "recipe", "recipeName"), "recipe를 어떻게"),
    ("OVEN_TEMP는 빼고", link("ADD", "OVEN_TEMP"), "OVEN_TEMP를 어떻게"),
    ("jobType이 MASS가 아닐 때만", cond("ADD", "jobType", "MASS"), "어떻게 비교할지"),
    ("sizeNo가 3일 때만", cond("ADD", "sizeNo", "4"), "sizeNo 조건의 값"),  # 본뜰 행에 없는 조각은 지금처럼 봅니다
])
def test_a_repeated_part_the_user_spoke_of_is_asked(monkeypatch, more, part, said):
    question = COPY.replace("똑같이 만들어 줘", f"똑같이 하되 {more} 만들어 줘")
    assert said in asked(monkeypatch, question, NEW_JOB, item("ADD", FLOW, "JOB_BEGIN", part, same_as="JOB_START"))[1]


def test_the_list_and_the_fields_of_a_copied_row_are_dropped_too(monkeypatch):
    (change,), _ = made(monkeypatch, "ASH_12 모델에 리포트 30을 10이랑 똑같이 만들어 줘", item("ADD", REPORT, "30", link("ADD", "1101", "item"), link("ADD", "1102", "item"), same_as="10"), comm="SECS")
    assert change["like"]["name"] == "10" and change["cells"] == {}
    (change,), _ = made(monkeypatch, "ASH_12 모델에 리포트 30을 10이랑 똑같이 만들고 2101도 넣어 줘", item(
        "ADD", REPORT, "30", link("ADD", "1101", "item"), link("ADD", "2101", "item"), same_as="10"), comm="SECS")
    assert cells(change) == {"variableId": "1101, 1102, 2101"}
    (change,), _ = made(monkeypatch, "ASH_12 모델에 MDF START_MES2를 START_MES랑 똑같이 만들어 줘", item(
        "ADD", MDF, "START_MES2", put("ADD", "jobId", "jobId", True), put("ADD", "recipe", None, None), same_as="START_MES"))
    assert change["like"]["name"] == "START_MES" and change["cells"] == {}
    assert "recipe를 어떻게" in asked(monkeypatch, "ASH_12 모델에 MDF START_MES2를 START_MES랑 똑같이 만들되 recipe는 필수로 해 줘", item(
        "ADD", MDF, "START_MES2", put("ADD", "recipe", None, False), same_as="START_MES"))[1]


@pytest.mark.parametrize(("question", "value", "sent"), [
    ("ASH_12 모델에 리포트 30을 10처럼 만들고 2101도 추가해 줘", "2101", "1101, 1102, 2101"),
    ("ASH_12 모델에 리포트 30을 10처럼 만들되 변수는 2101로 해 줘", "2101", "2101"),
])
def test_a_list_value_of_a_copied_report_is_read_as_it_was_said(monkeypatch, question, value, sent):
    (change,), _ = made(monkeypatch, question, item("ADD", REPORT, "30", same_as="10", variableId=value), comm="SECS")
    assert cells(change) == {"variableId": sent}


# ---------------------------------------------------------------- 4. 없는 행을 지우거나 바꾸라는 요청

@pytest.mark.parametrize(("comm", "question", "reply", "said"), [
    ("SOCKET", "ASH_12 모델 TRAY_LOST Flow 삭제해 줘", item("REMOVE", FLOW, "TRAY_LOST"), "Flow TRAY_LOST는 이 모델에 없습니다"),
    ("SOCKET", "ASH_12 모델 TRAY_LOST Flow의 액션을 HOLD_SLOT으로 바꿔 줘", item("SET", FLOW, "TRAY_LOST", actionName="HOLD_SLOT"), "Flow TRAY_LOST는 이 모델에 없습니다"),
    ("PLC", "ASH_12 모델 bathPump 레지스터 지워 줘", item("REMOVE", "plc-register", "bathPump"), "PLC 레지스터 bathPump는 이 모델에 없습니다"),
    ("SECS", "ASH_12 모델 변수 9901 지워 줘", item("REMOVE", TYPE, "9901"), "변수 ID 9901은 이 모델에 없습니다"),
])
def test_a_row_that_is_not_there_is_told_before_anything_is_asked(monkeypatch, comm, question, reply, said):
    text = asked(monkeypatch, question, reply, comm=comm)[1]
    assert said in text and "업무 이름을" not in text and "그룹 이름을" not in text and "종류가" not in text


def test_a_new_flow_still_asks_its_work(monkeypatch):
    for action in ("ADD", "SET"):
        text = asked(monkeypatch, "ASH_12 모델 HB_CHECK Flow 추가해 줘. 액션은 PING_BACK", item(action, FLOW, "HB_CHECK", actionName="PING_BACK"))[1]
        assert "넣을 업무 이름을 알려 주세요" in text and "이 모델에 없습니다" not in text


# ---------------------------------------------------------------- 5. 목록의 구분 글자

@pytest.mark.parametrize(("held", "sent"), [("1101, 1102", "1102, 2101"), ("1101,1102", "1102,2101"), ("1101 , 1102", "1102 , 2101"), ("1101", "2101")])
def test_the_separator_is_the_one_before_the_change(monkeypatch, held, sent):
    rows = [Made(REPORT, "70", {"variableId": held, "enabled": "true", "description": None}), *(row("SECS", TYPE, name) for name in ("1101", "2101"))]
    parts = link("REMOVE", "1101", "item"), link("ADD", "2101", "item")
    question = "ASH_12 모델 리포트 70에서 1101 빼고 2101 넣어 줘"
    for order in (parts, parts[::-1]):
        (change,), _ = made(monkeypatch, question, item("SET", REPORT, "70", *order), tc=Tc("SECS", rows=rows))
        assert cells(change) == {"variableId": sent}
    # 두 변경으로 나누어 적어도 같습니다
    (change,), _ = made(monkeypatch, question, *(item("SET", REPORT, "70", part) for part in parts), tc=Tc("SECS", rows=rows))
    assert cells(change) == {"variableId": sent}


# ---------------------------------------------------------------- 6. 말하지 않은 칸은 바뀌지 않는다

FIELDS = Tc(rows=[
    Made(SOCKET, "SCAN_IN"), flow("SCAN_IN", "READ", fields={"TOOLID": {"from": "metadata", "path": "toolId"}, "SLOT": "slotNo", "GRADE": "gradeCode"}), flow("SCAN_OUT", "READ", fields={"X": "toolId", "Y": "slot"}),
    mdf("SCAN_MES", "MES", [("TOOLID", "toolId", False), ("GRADE", "gradeCode", False)]), Made(P, "AUTO", {"value": "Auto", "description": None}),
    flow("SCAN_ALL", "READ", when={"and": [when("mode", "in", ["Auto", "Hand"])]})])


def fields_model():
    return Tc(rows=FIELDS.rows)


@pytest.mark.parametrize(("question", "part", "changed"), [
    ("ASH_12 모델 MDF SCAN_MES에서 TOOLID 필드는 필수로 바꿔 줘", put("SET", "TOOLID", "toolId", True), {"required": True}),
    ("ASH_12 모델 MDF SCAN_MES에서 TOOLID 필드는 필수로 바꿔 줘", put("SET", "TOOLID", "TOOLID", True), {"required": True}),
    ("ASH_12 모델 MDF SCAN_MES에서 TOOLID 필드는 필수로 바꿔 줘", put("SET", "toolid", "toolid", True), {"required": True}),
    ("ASH_12 모델 MDF SCAN_MES에서 TOOLID 필드의 변수를 TOOLID로 바꿔 줘", put("SET", "TOOLID", "TOOLID", None), {"var": "TOOLID"}),
    ("ASH_12 모델 MDF SCAN_MES에서 TOOLID 필드 변수를 eqpNo로 바꾸고 필수로 해 줘", put("SET", "TOOLID", "eqpNo", True), {"var": "eqpNo", "required": True}),
])
def test_the_name_of_a_field_is_not_its_variable(monkeypatch, question, part, changed):
    (change,), _ = made(monkeypatch, question, item("SET", MDF, "SCAN_MES", part), tc=fields_model())
    first, second = json.loads(row_of("SCAN_MES").cells["fields"])
    assert cells(change) == {"fields": [first | changed, second]}


def row_of(name, node=MDF):
    return next(made for made in FIELDS.rows if (made.node, made.name) == (node, name))


@pytest.mark.parametrize(("question", "part"), [
    ("ASH_12 모델 MDF SCAN_MES에서 TOOLID 필드 바꿔 줘", put("SET", "TOOLID", "toolId", None)),
    ("ASH_12 모델 MDF SCAN_MES에서 TOOLID 필드 바꿔 줘", put("SET", "TOOLID", "TOOLID", None)),
    ("ASH_12 모델 MDF SCAN_MES에서 TOOLID 필드를 필수로 바꿔 줘", put("SET", "TOOLID", "machineNo", True)),  # 지어낸 변수
])
def test_a_field_without_a_said_change_is_asked(monkeypatch, question, part):
    asked(monkeypatch, question, item("SET", MDF, "SCAN_MES", part), tc=fields_model())


@pytest.mark.parametrize(("name", "source"), [("TOOLID", "toolId"), ("TOOLID", "TOOLID"), ("TOOLID", "metadata.toolId"), ("GRADE", "gradeCode"), ("GRADE", "grade"), ("GRADE", None)])
def test_a_flow_field_keeps_its_path_when_only_the_trimming_was_said(monkeypatch, name, source):
    question = f"ASH_12 모델 SCAN_IN Flow의 {name} 필드는 앞뒤 공백 없애고 보내게 바꿔 줘"
    (change,), _ = made(monkeypatch, question, item("SET", FLOW, "SCAN_IN", put("SET", name, source, via=["trim"])), tc=fields_model())
    fields = json.loads(row_of("SCAN_IN", FLOW).cells["actionDataIndex"])["fields"]
    now = fields[name] if isinstance(fields[name], dict) else {"from": "data", "path": fields[name]}
    assert cells(change)["actionDataIndex"]["fields"] == fields | {name: now | {"transforms": ["trim"]}}


@pytest.mark.parametrize(("question", "part"), [
    ("ASH_12 모델 SCAN_IN Flow의 SLOT 필드 바꿔 줘", put("SET", "SLOT", "slot")), ("ASH_12 모델 SCAN_IN Flow의 SLOT 필드 바꿔 줘", put("SET", "SLOT", "slotNo")),
    ("ASH_12 모델 SCAN_IN Flow의 GRADE 필드 바꿔 줘", put("SET", "GRADE", "toolId")),  # 모델에 있는 경로여도 말하지 않았습니다
    ("ASH_12 모델 SCAN_IN Flow에 LANE 필드 추가해 줘", put("ADD", "LANE", "slotNo")),
])
def test_a_path_that_was_not_said_is_asked(monkeypatch, question, part):
    assert "경로를" in asked(monkeypatch, question, item("SET", FLOW, "SCAN_IN", part), tc=fields_model())[1]


def test_a_said_path_changes_only_that_field(monkeypatch):
    (change,), _ = made(monkeypatch, "ASH_12 모델 SCAN_IN Flow의 SLOT 필드는 slot에서 읽게 해 줘", item("SET", FLOW, "SCAN_IN", put("SET", "SLOT", "slot")), tc=fields_model())
    fields = json.loads(row_of("SCAN_IN", FLOW).cells["actionDataIndex"])["fields"]
    assert cells(change)["actionDataIndex"]["fields"] == fields | {"SLOT": "slot"}


def test_a_present_value_is_not_rewritten_in_the_letters_of_the_question(monkeypatch):
    (change,), _ = made(monkeypatch, "ASH_12 모델 AUTO 파라미터 설명을 '자동 여부'로. AUTO 맞아", item("SET", P, "AUTO", value="Auto", description="자동 여부"), tc=fields_model())
    assert cells(change) == {"value": "Auto", "description": "자동 여부"}
    (change,), _ = made(monkeypatch, "ASH_12 모델 SCAN_ALL Flow의 mode 조건을 AUTO, hand, TEST 셋으로 바꿔 줘", item(
        "SET", FLOW, "SCAN_ALL", cond("SET", "mode", "Auto", "Hand", "TEST", test="in")), tc=fields_model())
    assert cells(change)["workflowFilter"]["and"][0]["expected"] == ["Auto", "Hand", "TEST"]


def test_two_rows_that_differ_only_in_case_are_told_apart(monkeypatch):
    rows = [Made(P, "Hold", {"value": "1", "description": None}), Made(P, "HOLD", {"value": "2", "description": None})]
    (change,), _ = made(monkeypatch, "ASH_12 모델 HOLD 파라미터 9로 바꿔 줘", item("SET", P, "Hold", value="9"), tc=Tc(rows=rows))
    assert change["name"] == "HOLD"
    assert "HOLD·Hold 가운데" in asked(monkeypatch, "ASH_12 모델 hold 파라미터 9로 바꿔 줘", item("SET", P, "hold", value="9"), tc=Tc(rows=rows))[1]


def test_a_made_up_name_is_not_shown(monkeypatch):
    made_up = "지어낸 이름 " * 60
    for part in (cond("REMOVE", made_up), cond("SET", made_up, "Auto")):
        assert "지어낸" not in asked(monkeypatch, "ASH_12 모델 SCAN_ALL Flow 조건 Auto로 바꿔 줘", item("SET", FLOW, "SCAN_ALL", part), tc=fields_model())[1]


# ---------------------------------------------------------------- 7. 메시지를 복사하며 Flow도 따로 말한 요청

BOTH = "ASH_12 모델 TRAY_OUT 메시지를 TRAY_EXIT로 복사하고 새 Flow는 HOLD_SLOT 액션을 쓰게 해 줘"
EXIT = item("ADD", SOCKET, "TRAY_EXIT", same_as="TRAY_OUT")


@pytest.mark.parametrize("action", ["ADD", "SET"])
@pytest.mark.parametrize("message_first", [True, False])
def test_a_flow_said_beside_a_copied_message_is_copied_too(monkeypatch, action, message_first):
    replies = [EXIT, item(action, FLOW, "TRAY_EXIT", actionName="HOLD_SLOT")]
    changes, _ = made(monkeypatch, BOTH, *(replies if message_first else replies[::-1]))
    change, = [change for change in changes if change["node"] == FLOW]
    assert len(changes) == 2 and (change["op"], change["workflowName"], change["like"]["name"], change["cells"]) == ("ADD", "WORK", "TRAY_OUT", {"actionName": "HOLD_SLOT"})


@pytest.mark.parametrize(("question", "replies"), [
    # 메시지만 복사하라고 했습니다
    ("ASH_12 모델 TRAY_OUT 메시지만 TRAY_EXIT로 복사하고 TRAY_EXIT Flow는 HOLD_SLOT 액션으로 새로 만들어 줘", [EXIT, item("ADD", FLOW, "TRAY_EXIT", actionName="HOLD_SLOT")]),
    # 본뜬 메시지에 Flow가 없습니다
    ("ASH_12 모델 HB_CHECK 메시지를 HB_PING으로 복사하고 새 Flow는 PING_BACK 액션을 쓰게 해 줘", [item("ADD", SOCKET, "HB_PING", same_as="HB_CHECK"), item("ADD", FLOW, "HB_PING", actionName="PING_BACK")]),
    # 다른 이름의 Flow입니다
    ("ASH_12 모델 TRAY_OUT 메시지를 TRAY_EXIT로 복사하고 HB_CHECK Flow를 PING_BACK 액션으로 추가해 줘", [EXIT, item("ADD", FLOW, "HB_CHECK", actionName="PING_BACK")]),
])
def test_another_flow_still_asks_its_work(monkeypatch, question, replies):
    assert "넣을 업무 이름을 알려 주세요" in asked(monkeypatch, question, *replies)[1]


# ---------------------------------------------------------------- 8. 번호로 부른 행의 이름을 비워 적은 답

NUMBER = item("ADD", TYPE, "3301", type="SVID", description=None)


@pytest.mark.parametrize(("question", "name", "action"), [
    ("ASH_12 모델에 SVID 변수 3301을 만들고 Report 20에도 넣어 줘", None, "ADD"), ("ASH_12 모델에 SVID 변수 3301을 만들고 20번 리포트에도 넣어 줘", None, "SET"),
    ("ASH_12 모델에 SVID 변수 3301을 만들고 Report 20에도 넣어 줘", "20", "ADD"),
])
def test_the_only_number_of_the_kind_is_the_row(monkeypatch, question, name, action):
    changes, _ = made(monkeypatch, question, NUMBER, item(action, REPORT, name, link("ADD", "3301", "item")), comm="SECS")
    report, = [change for change in changes if change["node"] == REPORT]
    assert (report["op"], report["name"], cells(report)) == ("SET", "20", {"variableId": "2101,3301"})


@pytest.mark.parametrize(("question", "said"), [
    ("ASH_12 모델에 SVID 변수 3301을 만들고 Report 10, 20에도 넣어 줘", "Report의 이름을"), ("ASH_12 모델에 SVID 변수 3301을 만들고 Report 10이랑 Report 20에 넣어 줘", "Report의 이름을"),
    ("ASH_12 모델에 SVID 변수 3301을 만들고 Report에도 넣어 줘", "Report의 이름을"), ("ASH_12 모델에 SVID 변수 3301이 든 Report 20을 새로 만들어 줘", "이미 있습니다"),
])
def test_an_unclear_number_is_asked(monkeypatch, question, said):
    assert said in asked(monkeypatch, question, NUMBER, item("ADD", REPORT, None, link("ADD", "3301", "item")), comm="SECS")[1]


def test_a_number_another_change_uses_is_not_taken(monkeypatch):
    text = asked(monkeypatch, "ASH_12 모델 Report 20에 1101 넣고 다른 것도 하나 만들어 줘", item("SET", REPORT, "20", link("ADD", "1101", "item")), item("ADD", REPORT, None), comm="SECS")[1]
    assert "Report의 이름을" in text
