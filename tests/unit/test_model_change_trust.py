"""27B가 맞게 읽은 답을 막지 않고, 질문과 어긋나는 답은 막는지입니다. 자리마다 받는 예와 막는 예를 함께 둡니다. 이름과 값은 모두 지어낸 것입니다."""

import json

import pytest

from model_change_case import JOB, RULES, Made, Store, Tc, ask, cond, flow, item, link, mdf, output, put, refused, when
from nori_ai_broker.model_change import asks_kind, planned_changes
from nori_ai_broker.model_change_request import proposal_prompt
from nori_ai_broker.model_change_words import guesses, respelled, says_no, says_yes, unit_in
from test_model_change_kinds import DCOP, EVENT, FLOW, MDF, P, REGISTER, REPORT, SOCKET, TYPE, cells

ROWS = [
    *(Made(SOCKET, name) for name in ("GATE_OPEN", "GATE_OPEN_2", "GATE_SHUT", "CMD=KNOCK", "BELT_RUN", "BELT_STOP")),
    flow("GATE_OPEN", "READ_GATE", when={"and": [when("lane", "equals", "L1"), when("holdNo", "not_equals", "H0"), when("speed", "greater_than", 5)]}, template="GATE_MES", dcop=["GATE_TEMP", "GATE_RPM"],
         fields={"gateId": "gateId", "note": {"from": "data", "path": "gateNote", "transforms": ["trim"]}}),
    flow("GATE_SHUT", "FREE_GATE", when={"and": [when("lane", "in", ["L1", "L2"])]}, fields={"gateId": "gateNo"}, dcop=["GATE_RPM"]),
    flow("BELT_RUN", "SAVE_BELT", when={"and": [when("recipe", "contains", "WASH")]}), flow("BELT_RUN", "WATCH_BELT", owner="ALERT"),
    Made(P, "SOAK_SEC", {"value": "20", "description": None}), Made(P, "SOAK_LIMIT", {"value": "4", "description": None}), Made(P, "DRY_MODE", {"value": "AUTO", "description": None}),
    mdf("GATE_MES", "MES", [("gateId", "gateId", True), ("grade", "gradeCode", False), ("shift", "shiftNo", False)]),
    mdf("GATE_EQP", "EQP", [("GATE", "gateId", True), ("SIDE", "sideNo", False)], "CMD=GATE GATE={GATE}"),
    *(Made(DCOP, name, {"variableId": name.lower(), "collectionRule": "LAST", "calculationRule": None, "orderRule": "1"}) for name in ("GATE_TEMP", "GATE_RPM", "BELT_AMP"))]
EVENTS = [Made(TYPE, "3101", {"description": "온도"}, type="SVID"), Made(TYPE, "3102", {"description": "압력"}, type="SVID"), Made(TYPE, "3201", {"description": None}, type="DVID"),
          Made(REPORT, "60", {"variableId": "3101,3102", "enabled": "true", "description": None}), Made(REPORT, "61", {"variableId": "3201", "enabled": "true", "description": None}),
          *(Made(EVENT, name, {"reportId": "60", "enabled": on, "description": None}) for name, on in (("8001", "true"), ("8002", "true"), ("8009", "false")))]
TANK = [Made("plc-group", name, {"area": "COIL", "startAddress": "10", "readCount": "9", "pollPeriodMs": "500"}) for name in ("TANK_A", "TANK_B")] + [
    Made(REGISTER, name, {"wordOffset": "2", "dataType": kind}, owner) for name, kind, owner in (
        ("valveOn", "BOOL", "TANK_A"), ("alarmOn", "BOOL", "TANK_A"), ("tankTemp", "INT16", "TANK_A"), ("spareOn", "BOOL", "TANK_B"))]
M = "OV_31 모델 "


def turn(monkeypatch, question, *items, rows=ROWS, comm="SOCKET", prior=None, kind="model"):
    store = Store(Tc(comm, rows=rows, known=["OV_31"]), output(*items), kind=kind)
    return ask(monkeypatch, question, store, prior=prior), store.tc


def sent(monkeypatch, question, *items, **more):
    """만든 변경들과 답 글입니다."""
    result, tc = turn(monkeypatch, question, *items, **more)
    assert result["status"] == "CREATED", result["text"]
    return tc.proposed[0], result["text"]


def one(monkeypatch, question, *items, **more):
    (change,), _ = sent(monkeypatch, question, *items, **more)
    return change


def stopped(monkeypatch, question, *items, status="ASK", **more):
    result, tc = turn(monkeypatch, question, *items, **more)
    assert result["status"] == status and not tc.proposed, result["text"]
    return result


# ---------------------------------------------------------------- 1·2. 띄어 쓰거나 기호가 든 이름

@pytest.mark.parametrize("name", ["GATE_SHUT", "gate shut"])
@pytest.mark.parametrize("said", ["gate shut", "Gate-Shut", "GATESHUT", "gate_shut"])
def test_a_name_without_its_signs_is_the_only_row_like_it(monkeypatch, said, name):
    change = one(monkeypatch, M + f"{said} 플로우 액션을 HOLD_GATE로 바꿔 주세요", item("SET", FLOW, name, actionName="HOLD_GATE"))
    assert (change["op"], change["name"]) == ("SET", "GATE_SHUT")


def test_a_path_without_its_signs_is_the_known_path(monkeypatch):
    change = one(monkeypatch, M + "GATE_OPEN Flow에서 hold no 조건 빼 주세요", item("SET", FLOW, "GATE_OPEN", cond("REMOVE", "holdNo")))
    assert [leaf["path"] for leaf in cells(change)["workflowFilter"]["and"]] == ["lane", "speed"]


def test_a_part_of_a_longer_name_is_not_the_name(monkeypatch):
    assert respelled("gate open 2 지우고 gate open은 두고", "GATE_OPEN", ["GATE_OPEN_2"]) == "gate open 2 지우고 GATE_OPEN은 두고"
    assert "이름을 말씀하지 않아 GATE_OPEN으로 읽었습니다." in sent(monkeypatch, M + "gate open 2 메시지 지워 주세요", item("REMOVE", SOCKET, "GATE_OPEN"))[1]
    # 새 이름은 말한 글자 그대로여야 합니다
    assert "이름을 알려 주세요" in stopped(monkeypatch, M + "소켓 메시지 gate lock 추가해 주세요", item("ADD", SOCKET, "GATE_LOCK"))["text"]


def test_a_name_with_signs_is_a_name_when_the_model_has_it(monkeypatch):
    first = stopped(monkeypatch, M + "CMD=KNOCK 처리하는 Flow가 없네요. 하나 만들어 주세요", item("ADD", FLOW, "CMD=KNOCK"))
    assert "업무 이름을" in first["text"] and "Flow의 이름을" not in first["text"]
    change = one(monkeypatch, "액션은 SAVE_KNOCK이고 업무는 WORK로요. 아니다, ALERT로 해 주세요", item("ADD", FLOW, "CMD=KNOCK", owner="ALERT", actionName="SAVE_KNOCK"), prior=first)
    assert (change["name"], change["workflowName"], change["cells"]) == ("CMD=KNOCK", "ALERT", {"actionName": "SAVE_KNOCK"})
    assert "이름을" in stopped(monkeypatch, M + "CMD=BELL 처리하는 Flow 만들어 주세요", item("ADD", FLOW, "CMD=BELL", owner="WORK", actionName="X"))["text"]  # 모델에 없는 이름입니다


# ---------------------------------------------------------------- 3. 모두를 부른 말

def off(*names):
    return [item("SET", EVENT, name, enabled="false") for name in names]


@pytest.mark.parametrize("said", ["Event는 전부 꺼 주세요", "이벤트 모두 꺼 주세요", "이벤트 다 꺼 주세요", "이벤트 셋 다 꺼 주세요"])
def test_every_row_of_a_kind(monkeypatch, said):
    changes, text = sent(monkeypatch, M + said, *off("8001", "8002", "8009"), rows=EVENTS, comm="SECS")
    assert [change["name"] for change in changes] == ["8001", "8002"] and "Event 8009는 이미 꺼져 있습니다." in text


def test_every_row_that_is_already_so_is_refused(monkeypatch):
    rows = [Made(EVENT, name, {"reportId": None, "enabled": "false", "description": None}) for name in ("8001", "8002")]
    assert "이미 말씀하신 값과 같습니다" in stopped(monkeypatch, M + "Event는 전부 꺼 주세요", *off("8001", "8002"), rows=rows, comm="SECS", status="REJECTED")["text"]


def test_a_row_set_apart_from_every_row_is_not_changed(monkeypatch):
    question = M + "Event 8001 빼고 전부 꺼 주세요"
    assert one(monkeypatch, question, *off("8002"), rows=EVENTS, comm="SECS")["name"] == "8002"


def move(*names, owner="TANK_A"):
    return [item("SET", REGISTER, name, owner=owner, wordOffset="7") for name in names]


def test_every_row_with_a_said_value(monkeypatch):
    question = M + "TANK_A 그룹의 BOOL 레지스터 전부 워드 오프셋 7로 옮겨 주세요"
    changes, _ = sent(monkeypatch, question, *move("alarmOn", "valveOn"), rows=TANK, comm="PLC")
    assert {change["name"] for change in changes} == {"alarmOn", "valveOn"}


def test_rows_nobody_called_are_told(monkeypatch):
    """모델에 있는 이름이면 되묻지 않고, 말하지 않은 이름을 한 줄에 묶어 알립니다."""
    _, text = sent(monkeypatch, M + "이벤트 꺼 주세요", *off("8001", "8002"), rows=EVENTS, comm="SECS")
    assert "이름을 말씀하지 않아 8001, 8002로 읽었습니다." in text
    assert "말씀하지 않아" not in sent(monkeypatch, M + "이벤트 8001 꺼 주세요", *off("8001"), rows=EVENTS, comm="SECS")[1]
    many = [Made(P, f"P_{index}", {"value": "1", "description": None}) for index in range(9)]
    assert stopped(monkeypatch, M + "파라미터 전부 5로 바꿔 주세요", *(item("SET", P, f"P_{index}", value="5") for index in range(8)), rows=many, status="SEVERAL")


# ---------------------------------------------------------------- 4. 되물은 것에 "둘 다요"

def test_both_of_what_was_asked(monkeypatch):
    def keep(*owners):
        return [item("SET", FLOW, "BELT_RUN", owner=owner, actionName="KEEP_BELT") for owner in owners]

    first = stopped(monkeypatch, M + "BELT_RUN Flow 액션을 KEEP_BELT로 바꿔 주세요", *keep("WORK"))
    assert "WORK·ALERT에 모두 있습니다" in first["text"]
    for said in ("둘 다요", "전부요", "둘 다 해 주세요"):
        changes, _ = sent(monkeypatch, said, *keep("WORK", "ALERT"), prior=first)
        assert {change["workflowName"] for change in changes} == {"WORK", "ALERT"}
    assert "모두 있습니다" in stopped(monkeypatch, "둘 다요", *keep("WORK"), prior=first)["text"]  # 하나만 적었습니다


# ---------------------------------------------------------------- 5. 목록에 없는 말로 한 동작

def test_a_condition_dropped_in_other_words(monkeypatch):
    kept = cond("SET", "lane", "L1", test="equals")
    for said in ("holdNo 따지는 건 됐고 lane이랑 speed만 보고 타게 해 주세요", "holdNo 조건은 이제 필요가 사라졌습니다", "holdNo 조건은 없던 걸로 해 주세요"):
        for parts in ([cond("REMOVE", "holdNo", "H0", test="not_equals")], [cond("REMOVE", "holdNo", "H0", test="not_equals"), kept]):
            change = one(monkeypatch, M + "GATE_OPEN Flow에서 " + said, item("SET", FLOW, "GATE_OPEN", *parts))
            assert [leaf["path"] for leaf in cells(change)["workflowFilter"]["and"]] == ["lane", "speed"]


def test_a_condition_with_only_its_present_value_is_asked(monkeypatch):
    text = stopped(monkeypatch, M + "GATE_OPEN Flow의 speed 기준을 지금보다 높게 잡아 주세요", item("SET", FLOW, "GATE_OPEN", cond("SET", "speed", "5", test="greater_than")))["text"]
    assert "speed 조건을 어떤 값으로" in text and "지금은 data.speed greater_than 5" in text


@pytest.mark.parametrize("said", ["소켓 메시지 / LID_OPEN / 신규", "소켓 메시지 LID_OPEN 신설", "소켓 메시지 LID_OPEN이 생깁니다. 받게 해 주세요"])
def test_a_new_row_in_other_words(monkeypatch, said):
    changes, _ = sent(monkeypatch, M + f"변경 요청\n{said}\n파라미터 / SOAK_LIMIT / 삭제", item("ADD", SOCKET, "LID_OPEN"), item("REMOVE", P, "SOAK_LIMIT"))
    assert [(change["op"], change["name"]) for change in changes] == [("ADD", "LID_OPEN"), ("REMOVE", "SOAK_LIMIT")]


@pytest.mark.parametrize("said", ["SOAK_LIMIT 파라미터는 이제 필요 없어요", "SOAK_LIMIT 파라미터는 없던 걸로 해 주세요", "SOAK_LIMIT 파라미터는 폐기입니다"])
def test_a_row_removed_in_other_words(monkeypatch, said):
    assert one(monkeypatch, M + said, item("REMOVE", P, "SOAK_LIMIT"))["op"] == "REMOVE"


def test_on_and_off_in_other_words(monkeypatch):
    assert cells(one(monkeypatch, M + "이벤트 8001은 중단시켜 주세요", *off("8001"), rows=EVENTS, comm="SECS")) == {"enabled": "false"}


# ---------------------------------------------------------------- 6. 행 안의 것을 빼라는 말

@pytest.mark.parametrize(("comm", "question", "kind", "name", "part", "column", "left"), [
    ("SOCKET", "GATE_EQP MDF를 보니 SIDE 필드가 안 쓰이네요. 이 필드 정의는 지우는 걸로 가시죠", MDF, "GATE_EQP", put("REMOVE", "SIDE", "sideNo", required=False), "fields", [{"name": "GATE", "var": "gateId", "required": True}]),
    ("SOCKET", "GATE_SHUT Flow에 걸린 lane 조건은 지워 주세요", FLOW, "GATE_SHUT", cond("REMOVE", "lane"), "workflowFilter", None),
    ("SOCKET", "GATE_OPEN Flow에 연결된 GATE_TEMP DCOP은 끊어 주세요", FLOW, "GATE_OPEN", link("REMOVE", "GATE_TEMP"), "dcopItems", ["GATE_RPM"]),
    ("SECS", "Report 60에 든 3102는 지워 주세요", REPORT, "60", link("REMOVE", "3102", "item"), "variableId", "3101"),
])
def test_removing_inside_a_row_never_removes_the_row(monkeypatch, comm, question, kind, name, part, column, left):
    change = one(monkeypatch, M + question, item("REMOVE", kind, name, part), rows=EVENTS if comm == "SECS" else ROWS, comm=comm)
    assert change["op"] == "SET" and cells(change) == {column: left}


def test_a_row_without_parts_is_removed(monkeypatch):
    assert one(monkeypatch, M + "GATE_EQP MDF 지워 주세요", item("REMOVE", MDF, "GATE_EQP"))["op"] == "REMOVE"


# ---------------------------------------------------------------- 7. 단위를 모르는 시간

@pytest.mark.parametrize("value", ["3", "3분"])
def test_a_time_needs_the_unit_of_its_column(monkeypatch, value):
    first = stopped(monkeypatch, M + "REST_TIME 파라미터 신설해서 3분으로 잡아 주세요", item("ADD", P, "REST_TIME", value=value))
    assert "3분을 어떤 단위의 수로 넣을지" in first["text"]
    for said, told, value_sent in (("초 단위로요", "180", "180"), ("초로 넣어 주세요", "3분", "180"), ("ms요", "3", "180000"), ("분이요", "3", "3"), ("180으로 넣어 주세요", "180", "180")):
        assert one(monkeypatch, said, item("ADD", P, "REST_TIME", value=told), prior=first)["cells"] == {"value": value_sent}


@pytest.mark.parametrize(("name", "said", "value", "wanted"), [
    ("REST_SEC", "3분", "3", "180"), ("REST_MS", "3초", "3", "3000"), ("REST_MIN", "3분", "3분", "3"), ("REST_MIN", "120초", "120", "2"), ("REST_COUNT", "3회", "3회", "3회"), ("REST_TIME", "3", "3", "3"),
])
def test_a_time_follows_the_unit_in_the_name(monkeypatch, name, said, value, wanted):
    assert one(monkeypatch, M + f"{name} 파라미터를 {said}으로 추가해 주세요", item("ADD", P, name, value=value))["cells"] == {"value": wanted}


def test_a_time_for_a_number_without_a_unit_is_asked(monkeypatch):
    assert "지금 값은 4입니다" in stopped(monkeypatch, M + "SOAK_LIMIT 파라미터를 3분으로 바꿔 주세요", item("SET", P, "SOAK_LIMIT", value="3"))["text"]
    assert one(monkeypatch, M + "DRY_MODE 파라미터를 3분으로 바꿔 주세요", item("SET", P, "DRY_MODE", value="3분"))["cells"]["value"].startswith("3")  # 지금 값이 수가 아닙니다
    assert [unit_in(text) for text in ("초 단위로요", "밀리초요", "분이요", "3초요", "초나 분이요", "초기화요")] == ["s", "ms", "m", None, None, None]


# ---------------------------------------------------------------- 8. 다듬기만 없애라는 말

@pytest.mark.parametrize("said", ["trim 처리만 없애고 gateNote 값을 그대로 넘겨 주세요", "gateNote 원문 그대로 보내 주세요", "공백 제거를 하지 말아 주세요"])
def test_only_the_trimming_is_dropped(monkeypatch, said):
    question = M + f"GATE_OPEN Flow의 note 필드는 {said}"
    via = {"via": []} if "trim" in said or "공백" in said else {}
    change = one(monkeypatch, question, item("SET", FLOW, "GATE_OPEN", put("SET", "note", "data.gateNote", **via)))
    assert cells(change)["actionDataIndex"]["fields"] == {"gateId": "gateId", "note": {"from": "data", "path": "gateNote"}}


def test_trimming_is_not_dropped_without_a_word(monkeypatch):
    question = M + "GATE_OPEN Flow의 note 필드는 앞뒤 공백 없애고 보내게 해 주세요"
    assert "이미 말씀하신 값과 같습니다" in stopped(monkeypatch, question, item("SET", FLOW, "GATE_OPEN", put("SET", "note", "data.gateNote", via=["trim"])), status="REJECTED")["text"]
    assert "경로를" in stopped(monkeypatch, M + "GATE_OPEN Flow의 note 필드 바꿔 주세요", item("SET", FLOW, "GATE_OPEN", put("SET", "note", "data.gateNote")))["text"]


# ---------------------------------------------------------------- 9·10. Flow가 보내는 MDF, 다른 Flow와 같게

def test_the_sent_message_is_unlinked_and_the_fields_stay(monkeypatch):
    question = M + "GATE_OPEN Flow에서 GATE_MES 연결만 빼 주세요. 필드는 그대로 두시고요"
    for reply in (item("SET", FLOW, "GATE_OPEN", link("REMOVE", "GATE_MES")), item("SET", FLOW, "GATE_OPEN", mdfTemplateName=None)):
        index = cells(one(monkeypatch, question, reply))["actionDataIndex"]
        assert "mdfTemplateName" not in index and set(index["fields"]) == {"gateId", "note"}
    index = cells(one(monkeypatch, M + "GATE_SHUT Flow에 GATE_EQP 연결해 주세요", item("SET", FLOW, "GATE_SHUT", link("ADD", "GATE_EQP"))))["actionDataIndex"]
    assert index == {"mdfTemplateName": "GATE_EQP", "fields": {"gateId": "gateNo"}}
    assert "연결되어 있지 않습니다" in stopped(monkeypatch, M + "GATE_OPEN Flow에서 BELT_AMP 연결 빼 주세요", item("SET", FLOW, "GATE_OPEN", link("REMOVE", "BELT_AMP")), status="REJECTED")["text"]
    assert "values의 mdfTemplateName" in proposal_prompt({"conversation": [], "kinds": [{"id": "workflow", "label": "Flow", "columns": {"actionName": "action"}}, {"id": "not-in-model", "label": "x"}]})


@pytest.mark.parametrize(("said", "part", "column", "wanted"), [
    ("에 물리는 DCOP를 GATE_OPEN Flow랑 같게 맞춰 주세요", put("SET", "dcop"), "dcopItems", ["GATE_RPM", "GATE_TEMP"]),
    ("의 조건을 GATE_OPEN이랑 똑같이 해 주세요", None, "workflowFilter", json.loads(ROWS[6].cells["workflowFilter"])),
    ("의 필드를 GATE_OPEN Flow와 같게 해 주세요", None, "actionDataIndex", {"fields": json.loads(ROWS[6].cells["actionDataIndex"])["fields"]}),
])
def test_a_part_like_another_flow(monkeypatch, said, part, column, wanted):
    reply = item("SET", FLOW, "GATE_SHUT", part) if part else item("SET", FLOW, "GATE_SHUT", same_as="GATE_OPEN")
    assert cells(one(monkeypatch, M + "GATE_SHUT Flow" + said, reply)) == {column: wanted}


def test_like_another_flow_without_saying_what_is_asked(monkeypatch):
    assert "무엇을 어떻게" in stopped(monkeypatch, M + "GATE_SHUT Flow를 GATE_OPEN이랑 같게 해 주세요", item("SET", FLOW, "GATE_SHUT", same_as="GATE_OPEN"))["text"]
    # 다른 Flow를 부르지 않았으면 지어낸 연결입니다
    assert "DCOP 항목 BELT_AMP를 말씀하신 것이 맞는지" in stopped(monkeypatch, M + "GATE_SHUT Flow에 DCOP 하나 연결해 주세요", item("SET", FLOW, "GATE_SHUT", link("ADD", "BELT_AMP")))["text"]


# ---------------------------------------------------------------- 11. 본뜬 Flow의 메시지

def test_the_message_of_a_copied_flow_is_made_too(monkeypatch):
    changes, _ = sent(monkeypatch, M + "GATE_SHUT2를 추가하는데 GATE_SHUT하고 똑같이 처리되면 됩니다", item("ADD", FLOW, "GATE_SHUT2", same_as="GATE_SHUT"))
    assert [(change["node"], change["op"], change["like"]["name"]) for change in changes] == [(SOCKET, "ADD", "GATE_SHUT"), (FLOW, "ADD", "GATE_SHUT")]
    change = one(monkeypatch, M + "BELT_STOP Flow를 GATE_SHUT처럼 만들어 주세요", item("ADD", FLOW, "BELT_STOP", same_as="GATE_SHUT"))  # 메시지는 이미 있습니다
    assert (change["node"], change["name"]) == (FLOW, "BELT_STOP")


def test_a_flow_without_its_message_is_asked_before_it_is_sent(monkeypatch):
    reply = item("ADD", FLOW, "LID_OPEN", owner="WORK", actionName="READ_LID")
    first = stopped(monkeypatch, M + "LID_OPEN Flow를 업무 WORK, 액션 READ_LID로 추가해 주세요", reply)
    assert "SOCKET 메시지 LID_OPEN도 함께 추가하는 것이 맞는지" in first["text"]
    changes, _ = sent(monkeypatch, "네", reply, prior=first)
    assert {(change["node"], change["name"]) for change in changes} == {(FLOW, "LID_OPEN"), (SOCKET, "LID_OPEN")}


# ---------------------------------------------------------------- 짐작을 보이고 받는 답

def test_yes_and_no():
    assert all(map(says_yes, ("네", "네, 맞아요", "응 그거", "맞습니다", "ㅇㅇ", "그거요"))) and not any(map(says_yes, ("네트워크요", "어디요", "그거 말고요", "아니요", "GATE_OPEN이요")))
    assert says_no("아니요, GATE_SHUT이요") and says_no("그거 말고요") and not says_no("네")
    assert guesses("A는 이 모델에 없습니다. B를 말씀하신 것인지 확인해 주세요.\n- C에서 D를 빼는 것이 맞는지 알려 주세요.\n- 값을 알려 주세요.") == ["B", "C에서 D를 빼는"]


def test_yes_to_a_corrected_name(monkeypatch):
    first = stopped(monkeypatch, M + "DRY_MOD 파라미터 지워 주세요", item("REMOVE", P, "DRY_MOD"))
    assert "DRY_MODE를 말씀하신 것이 맞는지" in first["text"]
    assert one(monkeypatch, "네 맞아요", item("REMOVE", P, "DRY_MODE"), prior=first)["name"] == "DRY_MODE"


def test_a_guessed_part_is_confirmed(monkeypatch):
    """새로 넣는 조각의 이름을 말하지 않았으면 27B의 짐작을 보이고 되묻습니다. 고치거나 빼는 조각은 그 행에 있으면 받습니다."""
    reply = item("SET", FLOW, "GATE_SHUT", link("ADD", "BELT_AMP"))
    first = stopped(monkeypatch, M + "GATE_SHUT Flow에 DCOP 하나 연결해 주세요", reply)
    assert "Flow GATE_SHUT에서 DCOP 항목 BELT_AMP를 말씀하신 것이 맞는지" in first["text"]
    assert cells(one(monkeypatch, "네 맞아요", reply, prior=first)) == {"dcopItems": ["BELT_AMP", "GATE_RPM"]}
    for no in ("아니요", "그거 말고요"):  # 아니라고 한 짐작을 다시 적은 답입니다
        assert "말씀하신 것이 맞는지" not in stopped(monkeypatch, no, reply, prior=first)["text"]
    change = one(monkeypatch, M + "GATE_OPEN Flow에서 속도 보는 조건은 빼 주세요", item("SET", FLOW, "GATE_OPEN", cond("REMOVE", "speed")))
    assert [leaf["path"] for leaf in cells(change)["workflowFilter"]["and"]] == ["lane", "holdNo"]
    change = one(monkeypatch, M + "MDF GATE_MES에서 등급 필드 빼 주세요", item("SET", MDF, "GATE_MES", put("REMOVE", "grade", required=None)))
    assert [field["name"] for field in cells(change)["fields"]] == ["gateId", "shift"]


def test_every_field_is_named_by_all(monkeypatch):
    parts = [put("SET", name, required=True) for name in ("gateId", "grade", "shift")]
    fields = cells(one(monkeypatch, M + "MDF GATE_MES 필드는 전부 필수로 바꿔 주세요", item("SET", MDF, "GATE_MES", *parts)))["fields"]
    assert all(field["required"] for field in fields)


def test_a_value_that_also_runs_the_flow_is_joined_by_or(monkeypatch):
    question = M + "BELT_RUN Flow 업무 WORK는 recipe에 RINSE가 들어간 것도 타게 해 주세요"
    change = one(monkeypatch, question, item("SET", FLOW, "BELT_RUN", cond("ADD", "recipe", "RINSE", test="contains", by="OR"), owner="WORK"))
    assert "or" in cells(change)["workflowFilter"]


def test_the_words_of_what_is_asked(monkeypatch):
    text = stopped(monkeypatch, M + "GATE_OPEN Flow에 필드 하나 추가해 주세요", item("SET", FLOW, "GATE_OPEN", put("ADD", "slotNo")))["text"]
    assert "Flow GATE_OPEN에 넣을 필드의 이름을 알려 주세요." in text
    text = stopped(monkeypatch, M + "GATE_SHUT Flow의 조건을 L1, L2로 해 주세요", item("SET", FLOW, "GATE_SHUT", actionName="FREE_GATE"))["text"]
    assert "필드은" not in text and "그것" not in text


# ---------------------------------------------------------------- 12. 변경인지 가르기

def plan(question, kind, *parts, others=(), prior=None):
    return planned_changes(refused(question, *parts, others=others), question, RULES, JOB["id"], prior, kind=kind)


@pytest.mark.parametrize(("question", "intent"), [
    ("OV_31 모델의 SOAK_SEC 파라미터는 45가 맞습니다. 그렇게 되어야 해요", "parameters"), ("OV_31 모델 MDF GATE_MES의 grade, shift 둘 다 필수로 돌려 주세요", "modelDefinition"),
    ("OV_31 모델 S6F11 Flow가 다른 라인 것까지 다 받고 있어요. 조건을 걸어야 할 것 같습니다", "flows"),
])
def test_what_only_the_model_knew_is_a_change(question, intent):
    planned = refused(question, others=[(question, intent)])
    assert asks_kind(planned, question, RULES, None)
    changed = planned_changes(planned, question, RULES, JOB["id"], kind="model")
    assert [need["intent"] for need in changed["requirements"]] == ["UNSUPPORTED"] and changed["modelChange"]["model"] == "OV_31"
    assert planned_changes(planned, question, RULES, JOB["id"], kind="other") == planned


@pytest.mark.parametrize("question", ["OV_31 모델 파라미터 이름·값 세트로", "OV_31 모델 Flow 조건 뭐 있어요", "OV_31 모델의 파라미터 목록만 보여 주시면 됩니다", "OV_31 모델 메시지와 Flow 액션"])
def test_a_list_of_names_or_a_look_is_still_a_lookup(question):
    planned = refused(question, others=[(question, "modelDefinition")])
    assert planned_changes(planned, question, RULES, JOB["id"], kind="model") == planned


def test_other_is_never_a_change():
    question = "OV_31 모델 수정은 다 끝났으니까 체크인하고 설비에 배포만 해 주시면 됩니다"
    planned = plan(question, "other")
    assert "modelChange" not in planned and "TC 화면에서 할 수 있습니다" in planned["requirements"][0]["notice"]
    assert "modelChange" not in plan("OV_31 모델 SOAK_SEC 파라미터 9로 바꿔 주세요", "other") and plan("OV_31 모델 SOAK_SEC 파라미터 9로 바꿔 주세요", None)["modelChange"]["model"] == "OV_31"


def test_a_new_request_after_a_cancel_keeps_the_model(monkeypatch):
    first = stopped(monkeypatch, M + "Report 60에 변수 하나만 더 넣어 주세요", item("ADD", REPORT, None, link("ADD", "3201", "item")), rows=EVENTS, comm="SECS")
    question = "아, 아까 그건 취소하고요. 점검용으로 쓰던 Report 61이나 지워 주세요"
    assert asks_kind(refused(question), question, RULES, first)
    for kind in ("model", None):
        changed = plan(question, kind, prior=first)["modelChange"]
        assert (changed["model"], changed["questions"], changed["replies"]) == ("OV_31", [question], []) and "취소" not in changed["request"]
    assert "modelChange" not in plan(question, "other", prior=first)
    change = one(monkeypatch, question, item("REMOVE", REPORT, "61"), rows=EVENTS, comm="SECS", prior=first)
    assert (change["op"], change["name"]) == ("REMOVE", "61")
    for only in ("됐어요, 안 할래요", "취소해 주세요", "아까 그건 취소하고요"):
        assert not asks_kind(refused(only), only, RULES, first) and "modelChange" not in plan(only, None, prior=first)


def test_a_held_value_outside_the_list_is_not_an_error(monkeypatch):
    rows = [*TANK, Made(REGISTER, "oldFlag", {"wordOffset": "2", "dataType": "BCD9"}, "TANK_A")]
    change = one(monkeypatch, M + "레지스터 oldFlag 워드 오프셋을 7로 바꿔 주세요", item("SET", REGISTER, "oldFlag", owner="TANK_A", wordOffset="7", dataType="BCD9"), rows=rows, comm="PLC")
    assert cells(change) == {"wordOffset": "7"}
