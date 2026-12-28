"""변경안 카드나 거절 뒤에 이어서 한 말입니다. 앞의 말까지 합친 변경안 하나를 다시 만듭니다. 이름과 값은 모두 지어낸 것입니다."""

import json

import pytest

from model_change_case import JOB, MODELS, PROPOSE, RULES, Made, Store, Tc, applied, ask, compact, cond, flow, item, link, new_model, output, put, refused, when
from nori_ai_broker import model_change_request
from nori_ai_broker.json_codec import canonical_json
from nori_ai_broker.model_change import JOINED, LEFT, SAME, asks_kind, follows, planned_changes
from nori_ai_broker.model_change_request import KINDS, KINDS_AFTER, MAX_SCOPES, kind_input

P, FLOW, MDF, SOCKET = "model-parameter", "workflow", "mdf", "socket-message"
TYPE, REPORT, EVENT, DCOP = "variableides", "reportides", "eventides", "dcop-itemes"
CARD = "ASH_12 모델의 LOAD_WAIT 파라미터를 45로 바꿔 줘"
WAIT = item("SET", P, "LOAD_WAIT", value="45")


def talk(monkeypatch, tc, *turns, kind="follow", saving=()):
    """말을 차례로 하고 마지막 결과와 저장소를 돌려줍니다. 둘째 말부터는 27B가 `kind`라고 고릅니다. `saving`은 카드를 적용한 차례(1부터)입니다."""
    prior = recent = store = None
    for number, (question, *replies) in enumerate(turns, 1):
        tc.proposed, tc.created = [], []
        store = Store(tc, list(replies), kind=kind if number > 1 else None)
        prior = json.loads(json.dumps(ask(monkeypatch, question, store, prior=prior, recent=recent)))  # DB에 JSON으로 남습니다
        recent = prior["model"] if prior else recent
        if number in saving:
            applied(tc)
    return prior, store


def changes(store):
    return [(change["op"], change["name"], {column: json.loads(value) if value and value[0] in "[{" else value for column, value in change["cells"].items()}) for change in store.tc.proposed[0]]


# ---------------------------------------------------------------- 합치기

@pytest.mark.parametrize(("question", "reply", "expected"), [
    ("45 말고 50으로 해 주세요", [item("SET", P, "LOAD_WAIT", value="50")], [("SET", "LOAD_WAIT", {"value": "50"})]),
    ("설명도 '투입 전 대기'로 적어 주세요", [item("SET", P, "LOAD_WAIT", value="45", description="투입 전 대기")], [("SET", "LOAD_WAIT", {"value": "45", "description": "투입 전 대기"})]),
    ("RETRY_MAX도 5로 바꿔 주세요", [WAIT, item("SET", P, "RETRY_MAX", value="5")], [("SET", "LOAD_WAIT", {"value": "45"}), ("SET", "RETRY_MAX", {"value": "5"})]),
    ("HB_CHECK 메시지도 지워 주세요", [WAIT, item("REMOVE", SOCKET, "HB_CHECK")], [("SET", "LOAD_WAIT", {"value": "45"}), ("REMOVE", "HB_CHECK", {})]),
])
def test_what_is_said_after_a_card_is_joined_to_it(monkeypatch, question, reply, expected):
    result, store = talk(monkeypatch, Tc(), (CARD, output(WAIT)), (question, output(*reply)))
    assert result["status"] == "CREATED" and changes(store) == expected and result["text"].count(JOINED) == 1, result["text"]
    conversation = store.sent[0].document["conversation"]
    assert [next(iter(turn)) for turn in conversation] == ["user", "proposed", "user"] and conversation[1]["proposed"] == "- 파라미터 LOAD_WAIT 수정\n  - 값: 30 → 45"
    assert store.kinds[0].document["conversation"] == conversation and result["questions"] == [CARD, question]


def test_one_of_two_can_be_taken_out(monkeypatch):
    result, store = talk(monkeypatch, Tc(), ("ASH_12 모델의 LOAD_WAIT는 45로, RETRY_MAX는 5로 바꿔 줘", output(WAIT, item("SET", P, "RETRY_MAX", value="5"))), ("RETRY_MAX는 빼고요", output(WAIT)))
    assert result["status"] == "CREATED" and changes(store) == [("SET", "LOAD_WAIT", {"value": "45"})]
    assert result["text"].count(JOINED) == 1 and SAME not in result["text"]


def test_a_card_that_did_not_change_is_not_called_joined(monkeypatch):
    first = CARD, output(WAIT)
    same, _ = talk(monkeypatch, Tc(), first, ("50이요. 45는 아닙니다", output(WAIT)))
    whole, _ = talk(monkeypatch, Tc(), first)
    assert same["status"] == "CREATED" and same["proposal"] and same["text"].count(SAME) == 1 and JOINED not in same["text"], same["text"]
    assert same["shown"] == whole["shown"] and same["text"].replace(f"{SAME}\n", "") == whole["text"]  # 카드는 그대로 보여 줍니다
    # 바로 앞의 카드와 견줍니다. 그보다 앞의 카드로 돌아간 것은 달라진 것입니다
    more = "RETRY_MAX도 5로 바꿔 주세요", output(WAIT, item("SET", P, "RETRY_MAX", value="5"))
    back, _ = talk(monkeypatch, Tc(), first, more, ("RETRY_MAX는 빼 주세요", output(WAIT)))
    assert back["text"].count(JOINED) == 1 and SAME not in back["text"]
    again, _ = talk(monkeypatch, Tc(), first, more, ("RETRY_MAX는 6이요", more[1]))
    assert again["text"].count(SAME) == 1 and JOINED not in again["text"]


def test_a_card_after_a_question_or_a_refusal_is_compared_with_the_last_card(monkeypatch):
    asked = "RETRY_MAX도 바꿔 주세요", output(WAIT, item("SET", P, "RETRY_MAX"))
    denied = "RETRY_MAX 파라미터도 5로 추가해 주세요", output(WAIT, item("ADD", P, "RETRY_MAX", value="5"))
    fixed, added = item("SET", P, "RETRY_MAX", value="5"), item("ADD", P, "RETRY_LIMIT", value="5")
    for between, status, answer, more in ((asked, "ASK", "5", fixed), (denied, "REJECTED", "그럼 RETRY_LIMIT으로 해 주세요", added)):
        assert talk(monkeypatch, Tc(), (CARD, output(WAIT)), between)[0]["status"] == status
        for reply, expected, other in ((output(WAIT), SAME, JOINED), (output(WAIT, more), JOINED, SAME)):
            result, _ = talk(monkeypatch, Tc(), (CARD, output(WAIT)), between, (answer, reply))
            assert result["status"] == "CREATED" and result["text"].count(expected) == 1 and other not in result["text"], result["text"]


def test_a_long_value_changed_past_what_is_shown_is_not_the_same(monkeypatch):
    """긴 값은 카드의 글에 앞부분만 적습니다. 뒷부분만 달라진 카드를 같다고 하지 않습니다."""
    long = "투입 전에 " + "기다리는 시간입니다 " * 10
    values = f"{long}하나", f"{long}둘"
    questions = f"ASH_12 모델의 LOAD_WAIT 파라미터 설명을 '{values[0]}'로 바꿔 줘", f"설명은 '{values[1]}'로 해 주세요"
    first, second = (output(item("SET", P, "LOAD_WAIT", description=value)) for value in values)
    result, store = talk(monkeypatch, Tc(), (questions[0], first), (questions[1], second))
    assert changes(store) == [("SET", "LOAD_WAIT", {"description": values[1]})] and result["shown"] == talk(monkeypatch, Tc(), (questions[0], first))[0]["shown"]
    assert JOINED in result["text"] and SAME not in result["text"]
    result, _ = talk(monkeypatch, Tc(), (questions[0], first), (questions[1], first))
    assert SAME in result["text"] and JOINED not in result["text"]


def test_a_name_or_value_missing_from_a_refusal_is_filled(monkeypatch):
    first = ("ASH_12 모델에 RETRY_MAX 파라미터를 5로 추가해 줘", output(item("ADD", P, "RETRY_MAX", value="5")))
    result, _ = talk(monkeypatch, Tc(), first)
    assert result["status"] == "REJECTED" and "이미 있습니다" in result["shown"]["refused"] and "저장한 것은 없습니다" not in result["shown"]["refused"]
    result, store = talk(monkeypatch, Tc(), first, ("그럼 RETRY_LIMIT으로 해 주세요", output(item("ADD", P, "RETRY_LIMIT", value="5"))))
    assert result["status"] == "CREATED" and changes(store) == [("ADD", "RETRY_LIMIT", {"value": "5"})] and JOINED not in result["text"]
    assert [next(iter(turn)) for turn in store.sent[0].document["conversation"]] == ["user", "refused", "user"]


def test_a_third_and_a_fourth_word_are_joined_too(monkeypatch):
    more, less = item("SET", P, "RETRY_MAX", value="5"), item("SET", P, "CHAMBER_NO", value="4")
    result, store = talk(monkeypatch, Tc(), (CARD, output(WAIT)), ("RETRY_MAX도 5로", output(WAIT, more)), ("CHAMBER_NO도 4로", output(WAIT, more, less)), ("RETRY_MAX는 빼 주세요", output(WAIT, less)))
    assert result["status"] == "CREATED" and [name for _, name, _ in changes(store)] == ["LOAD_WAIT", "CHAMBER_NO"]
    assert [next(iter(turn)) for turn in store.sent[0].document["conversation"]] == ["user", "proposed"] * 3 + ["user"]


def test_an_answer_to_a_question_keeps_the_card_before_it(monkeypatch):
    """카드 → 이어 말함 → 되물음 → 답의 차례에서도 앞 카드의 내용이 남습니다."""
    result, store = talk(monkeypatch, Tc(), (CARD, output(WAIT)), ("RETRY_MAX도 바꿔 주세요", output(WAIT, item("SET", P, "RETRY_MAX"))), ("5", output(WAIT, item("SET", P, "RETRY_MAX", value="5"))), saving={1})
    assert result["status"] == "CREATED" and changes(store) == [("SET", "RETRY_MAX", {"value": "5"})] and not store.kinds, result["text"]  # 되물은 것에 답한 말은 종류를 묻지 않습니다


# ---------------------------------------------------------------- 종류 고르기

def test_only_a_card_or_a_refusal_opens_the_fourth_choice(monkeypatch):
    first, second = kind_input(CARD), kind_input("50으로요", {"questions": [CARD], "replies": [], "shown": {"proposed": "- 글"}})
    assert first["schema"]["properties"]["what"]["enum"] == list(KINDS) and second["schema"]["properties"]["what"]["enum"] == list(KINDS_AFTER) == ["follow", *KINDS]
    assert json.loads(first["text"]) == {"conversation": [{"user": CARD}]}
    prompts = [model_change_request.proposal_prompt(json.loads(data["text"])) for data in (first, second)]
    assert "follow" not in prompts[0] and "proposed" not in prompts[0] and "- follow:" in prompts[1]
    # 이어 말할 때의 답 형식은 무엇을 말했든 하나입니다
    third = kind_input("빼 주세요", {"questions": [CARD, "50으로요"], "replies": [{"proposed": "- 글"}], "shown": {"refused": "- 다른 글"}})
    assert canonical_json(second["schema"]) == canonical_json(third["schema"])


def test_the_change_step_says_what_a_card_is_only_when_there_is_one(monkeypatch):
    _, first = talk(monkeypatch, Tc(), (CARD, output(WAIT)))
    _, second = talk(monkeypatch, Tc(), (CARD, output(WAIT)), ("50으로 해 주세요", output(item("SET", P, "LOAD_WAIT", value="50"))))
    system = [store.sent[0].body["messages"][0]["content"] for store in (first, second)]
    assert "proposed" not in system[0] and model_change_request._AFTER in system[1] and system[1].replace(model_change_request._AFTER, "") == system[0]
    assert first.sent[0].body["response_format"] == second.sent[0].body["response_format"]


def test_a_word_without_a_name_or_the_model_is_asked_about():
    prior = {"status": "CREATED", "shown": {"proposed": "- 글"}, "shown_scopes": [], "questions": [CARD], "replies": [], "model": "ASH_MODEL_T01_kim", "new": False}
    question = "50으로요"
    plan = refused(question)
    assert asks_kind(plan, question, RULES, prior) and asks_kind(plan | {"answer": "글"}, question, RULES, prior) and not asks_kind(plan, question, RULES, None)
    for changed in ({"status": "ASK"}, {"status": "SEVERAL"}, {"shown": None}, {"shown_scopes": [{"n": n} for n in range(MAX_SCOPES + 1)]}):
        assert not follows(question, prior | changed, RULES)
    assert not follows(question, None, RULES) and not asks_kind(plan | {"error": "LLM_UNAVAILABLE"}, question, RULES, prior)
    assert not follows("적용해 줘", prior, RULES) and not follows("아니 됐어요, 취소할게요", prior, RULES)
    assert follows("적용해 줘", prior | {"status": "REJECTED"}, RULES)  # 적용할 카드가 없습니다
    old = {name: value for name, value in prior.items() if name not in {"shown", "shown_scopes"}}
    assert not follows(question, old, RULES)  # 이 기능이 없던 때에 저장한 결과입니다


def test_another_lookup_and_a_new_request_are_not_joined(monkeypatch):
    first, _ = talk(monkeypatch, Tc(), (CARD, output(WAIT)))
    # 온전히 읽힌 조회는 그 조회로 답합니다
    question = "ASH_12 설비 포트 상태 보여 줘"
    plan = refused(question, others=((question, "EQP_STATUS"),))
    assert planned_changes(plan, question, RULES, JOB["id"], first, None, "other") == plan
    # 앞과 상관없는 다른 변경은 그것만 담습니다
    result, store = talk(monkeypatch, Tc(), (CARD, output(WAIT)), ("ASH_12 모델의 RETRY_MAX 파라미터를 7로 바꿔 줘", output(item("SET", P, "RETRY_MAX", value="7"))), kind="model")
    assert result["status"] == "CREATED" and changes(store) == [("SET", "RETRY_MAX", {"value": "7"})] and JOINED not in result["text"] and result["questions"] == ["ASH_12 모델의 RETRY_MAX 파라미터를 7로 바꿔 줘"]
    assert store.sent[0].document["conversation"] == [{"user": "ASH_12 모델의 RETRY_MAX 파라미터를 7로 바꿔 줘"}]
    result, store = talk(monkeypatch, Tc(), (CARD, output(WAIT)), ("SOCKET 방식 새 모델 WET_9 만들어 줘", new_model("WET_9", comm="SOCKET")), kind="new")
    assert result["status"] == "CREATED" and result["new"] and store.tc.created[0]["model"] == "WET_9" and JOINED not in result["text"]


def test_without_an_answer_it_goes_as_before(monkeypatch):
    first, _ = talk(monkeypatch, Tc(), (CARD, output(WAIT)))
    for question in ("50으로요", "ASH_12 모델의 RETRY_MAX 파라미터를 7로 바꿔 줘"):
        plan = refused(question)
        assert planned_changes(plan, question, RULES, JOB["id"], first, None, None) == planned_changes(plan, question, RULES, JOB["id"], {**first, "shown": None}, None, None)
        assert "before" not in planned_changes(plan, question, RULES, JOB["id"], first, None, None).get("modelChange", {})


@pytest.mark.parametrize(("question", "said"), [("적용해 줘", "적용"), ("아니 됐어요, 취소할게요", None)])
def test_apply_and_cancel_are_answered_without_the_model(monkeypatch, question, said):
    result, store = talk(monkeypatch, Tc(), (CARD, output(WAIT)), (question,))
    assert not store.kinds and not store.sent and not store.tc.proposed and (result is None or result["status"] != "CREATED") and (said is None or said in result["text"])


def test_the_scopes_of_the_card_are_checked_again(monkeypatch):
    """앞 카드의 글은 그때의 권한으로 읽은 것입니다. 그 글을 다시 보내는 두 단계가 모두 그 범위를 확인받습니다."""
    first, _ = talk(monkeypatch, Tc(), (CARD, output(WAIT)))
    marker = {"kind": "QUERY_RESOURCE", "resourceId": "앞에서만 본 자원", "toolId": PROPOSE}
    first = {**first, "shown_scopes": [*first["shown_scopes"], marker]}
    store = Store(Tc(), [output(item("SET", P, "LOAD_WAIT", value="50"))], kind="follow")
    result = ask(monkeypatch, "50으로 해 주세요", store, prior=first)
    assert result["status"] == "CREATED" and first["shown_scopes"][:-1] and all(scope in sent.scopes for sent in (store.kinds[0], store.sent[0]) for scope in first["shown_scopes"])
    assert marker in result["shown_scopes"]  # 셋째 말에서도 확인받습니다


# ---------------------------------------------------------------- 앞 카드를 이미 적용한 뒤

@pytest.mark.parametrize(("comm", "first", "question", "reply", "expected"), [
    # 고친 값을 다시 고칩니다
    ("SOCKET", (CARD, WAIT), "45 말고 50으로 해 주세요", [item("SET", P, "LOAD_WAIT", value="50")], [("SET", "LOAD_WAIT", {"value": "50"})]),
    # 고치기 전의 값으로 되돌립니다
    ("SOCKET", (CARD, WAIT), "다시 30으로 해 주세요", [item("SET", P, "LOAD_WAIT", value="30")], [("SET", "LOAD_WAIT", {"value": "30"})]),
    # 이미 저장한 것은 빼고 더한 것만 남습니다
    ("SOCKET", (CARD, WAIT), "RETRY_MAX도 5로 바꿔 주세요", [WAIT, item("SET", P, "RETRY_MAX", value="5")], [("SET", "RETRY_MAX", {"value": "5"})]),
    # 이미 더한 행은 달라지는 칸만 고칩니다
    ("SOCKET", ("ASH_12 모델에 MIX_SEC 파라미터를 7로 추가해 줘", item("ADD", P, "MIX_SEC", value="7")), "설명은 '교반 시간'으로 넣어 주세요",
     [item("ADD", P, "MIX_SEC", value="7", description="교반 시간")], [("SET", "MIX_SEC", {"description": "교반 시간"})]),
    # 이미 지운 것은 조용히 뺍니다
    ("SOCKET", ("ASH_12 모델의 HB_CHECK 메시지를 지워 줘", item("REMOVE", SOCKET, "HB_CHECK")), "TRAY_IN 설명도 '투입'으로 바꿔 주세요",
     [item("REMOVE", SOCKET, "HB_CHECK"), item("SET", SOCKET, "TRAY_IN", description="투입")], [("SET", "TRAY_IN", {"description": "투입"})]),
    # 이미 더한 행을 지우라는 것은 그 행을 지웁니다
    ("SOCKET", ("ASH_12 모델에 MIX_SEC 파라미터를 7로 추가해 줘", item("ADD", P, "MIX_SEC", value="7")), "MIX_SEC는 다시 지워 주세요", [item("REMOVE", P, "MIX_SEC")], [("REMOVE", "MIX_SEC", {})]),
    # 목록과 조건은 카드에 적은 뒤의 모습에서 이어집니다
    ("SECS", ("ASH_12 모델의 이벤트 7001에 Report 20도 연결해 줘", item("SET", EVENT, "7001", link("ADD", "20", "item"))), "10은 빼 주세요",
     [item("SET", EVENT, "7001", link("ADD", "20", "item"), link("REMOVE", "10", "item"))], [("SET", "7001", {"reportId": "20"})]),
    ("SOCKET", ("ASH_12 모델의 TRAY_OUT Flow에 trayType이 A인 조건을 추가해 줘", item("SET", FLOW, "TRAY_OUT", cond("ADD", "trayType", "A"))), "slotNo 조건은 빼 주세요",
     [item("SET", FLOW, "TRAY_OUT", cond("ADD", "trayType", "A"), cond("REMOVE", "slotNo"))], [("SET", "TRAY_OUT", {"workflowFilter": {"and": [when("trayType", "equals", "A")]}})]),
])
def test_after_the_card_was_applied_only_what_is_left_is_proposed(monkeypatch, comm, first, question, reply, expected):
    result, store = talk(monkeypatch, Tc(comm), (first[0], output(first[1])), (question, output(*reply)), saving={1})
    assert result["status"] == "CREATED" and changes(store) == expected and LEFT in result["text"] and JOINED not in result["text"], result["text"]


def test_the_row_added_by_the_card_is_part_of_the_evidence(monkeypatch):
    """이미 더한 행의 지금 값을 카드에 보이므로 그 행의 범위도 확인받습니다."""
    first = "ASH_12 모델에 MIX_SEC 파라미터를 7로 추가해 줘", output(item("ADD", P, "MIX_SEC", value="7"))
    result, store = talk(monkeypatch, Tc(), first, ("8로 해 주세요", output(item("ADD", P, "MIX_SEC", value="8"))), saving={1})
    ref = next(found["ref"] for found in store.tc.context("MIX_SEC")[1] if found["values"].get("row", {}).get("name") == "MIX_SEC")
    assert "값: 7 → 8" in result["text"] and any(scope.get("rowId") == ref for scope in result["scopes"]), (ref, result["scopes"][:3])


def test_a_question_does_not_say_the_row_stays(monkeypatch):
    result, _ = talk(monkeypatch, Tc(), (CARD, output(WAIT)), ("값을 다른 걸로 바꿔 주세요", output(item("SET", P, "LOAD_WAIT"))), saving={1})
    assert result["status"] == "ASK" and "그대로 둡니다" not in result["text"], result["text"]


def test_applied_and_nothing_left_is_told(monkeypatch):
    turns = (CARD, output(WAIT)), ("45가 맞아요", output(WAIT))
    result, store = talk(monkeypatch, Tc(), *turns, saving={1})
    assert result["status"] == "REJECTED" and "이미 모델에 저장되어 있고" in result["text"] and not store.tc.proposed
    result, store = talk(monkeypatch, Tc(), *turns, ("RETRY_MAX도 5로 바꿔 주세요", output(WAIT, item("SET", P, "RETRY_MAX", value="5"))), saving={1})
    assert result["status"] == "CREATED" and changes(store) == [("SET", "RETRY_MAX", {"value": "5"})]


def test_what_is_already_saved_and_not_said_again_is_told(monkeypatch):
    """"RETRY_MAX는 빼고"는 이미 저장한 값을 되돌리지 않으므로, 그대로 둔다고 알립니다."""
    first = "ASH_12 모델의 LOAD_WAIT는 45로, RETRY_MAX는 5로 바꿔 줘", output(WAIT, item("SET", P, "RETRY_MAX", value="5"))
    result, store = talk(monkeypatch, Tc(), first, ("RETRY_MAX는 빼고 LOAD_WAIT는 60으로요", output(item("SET", P, "LOAD_WAIT", value="60"))), saving={1})
    assert changes(store) == [("SET", "LOAD_WAIT", {"value": "60"})] and "이미 저장한 파라미터 RETRY_MAX는 그대로 둡니다." in result["text"], result["text"]
    assert "넣지 않았습니다" not in result["text"]  # 같은 이름을 두 번 알리지 않습니다


def test_two_cards_applied_one_after_another(monkeypatch):
    retry, chamber = item("SET", P, "RETRY_MAX", value="5"), item("SET", P, "CHAMBER_NO", value="4")
    result, store = talk(monkeypatch, Tc(), (CARD, output(WAIT)), ("RETRY_MAX도 5로 바꿔 주세요", output(WAIT, retry)), ("CHAMBER_NO도 4로 바꿔 주세요", output(WAIT, retry, chamber)), saving={1, 2})
    assert result["status"] == "CREATED" and changes(store) == [("SET", "CHAMBER_NO", {"value": "4"})], result["text"]


def test_a_name_the_card_did_not_have_is_still_refused(monkeypatch):
    for saving in (set(), {1}):
        result, store = talk(monkeypatch, Tc(), (CARD, output(WAIT)), ("RETRY_MAX 파라미터도 5로 추가해 주세요", output(WAIT, item("ADD", P, "RETRY_MAX", value="5"))), saving=saving)
        assert result["status"] == "REJECTED" and "파라미터 RETRY_MAX는 이미 있습니다" in result["text"] and not store.tc.proposed, result["text"]


# ---------------------------------------------------------------- 새 모델 뒤

NEW = "SOCKET 방식 새 모델 WET_9 만들고 MIX_SEC 파라미터를 7로 넣어 줘"
MIX = item("ADD", P, "MIX_SEC", value="7")
MADE = new_model("WET_9", comm="SOCKET", more=True)


def test_a_new_model_not_made_yet_is_proposed_again_with_both(monkeypatch):
    result, store = talk(monkeypatch, Tc(), (NEW, MADE, output(MIX)), ("DRY_SEC 파라미터도 9로 넣어 주세요", MADE, output(MIX, item("ADD", P, "DRY_SEC", value="9"))))
    assert result["status"] == "CREATED" and result["new"] and JOINED in result["text"] and not store.tc.proposed
    assert [made["model"] for made in store.tc.created] == ["WET_9"] and [change["name"] for change in store.tc.created[0]["spec"]["changes"]] == ["MIX_SEC", "DRY_SEC"]


def test_a_new_model_that_did_not_change_is_not_called_joined(monkeypatch):
    plain = "SOCKET 방식 새 모델 WET_9 만들어 줘", new_model("WET_9", comm="SOCKET")
    for first, second in (((NEW, MADE, output(MIX)), ("DRY_SEC도 넣어 주세요", MADE, output(MIX))), (plain, ("이름을 다시 봐 주세요", plain[1]))):
        result, store = talk(monkeypatch, Tc(), first, second)
        assert result["status"] == "CREATED" and result["new"] and store.tc.created and result["text"].count(SAME) == 1 and JOINED not in result["text"], result["text"]


def test_a_new_model_already_made_is_changed(monkeypatch):
    turns = (NEW, MADE, output(MIX)), ("DRY_SEC 파라미터도 9로 넣어 주세요", MADE, output(MIX, item("ADD", P, "DRY_SEC", value="9")))
    result, store = talk(monkeypatch, Tc(), *turns, saving={1})
    assert result["status"] == "CREATED" and not store.tc.created and changes(store) == [("ADD", "DRY_SEC", {"value": "9"})] and result["model"] == "WET_9_T01_kim" and LEFT in result["text"]
    # 그 카드까지 적용한 뒤의 말도 만든 모델을 바꿉니다
    again = "MIX_SEC는 8로 해 주세요", output(item("ADD", P, "MIX_SEC", value="8"), item("ADD", P, "DRY_SEC", value="9"))
    tc = Tc()
    first, _ = talk(monkeypatch, tc, *turns, saving={1})
    target, tc.proposed = tc.others["WET_9_T01_kim"], tc.proposed
    target.proposed = tc.proposed
    applied(target)
    tc.proposed = []
    store = Store(tc, [again[1]], kind="follow")
    result = ask(monkeypatch, again[0], store, prior=first, recent=first["model"])
    assert result["status"] == "CREATED" and changes(store) == [("SET", "MIX_SEC", {"value": "8"})], result["text"]


# ---------------------------------------------------------------- 목록에 넣는 번호

@pytest.mark.parametrize(("question", "reply", "expected", "note"), [
    ("ASH_12 모델 Report 10에 2101 변수도 넣어 줘", item("SET", REPORT, "10", link("ADD", "2101", "item")), "1101, 1102,2101", None),
    ("ASH_12 모델 Report 20에 오븐 온도도 넣어 줘", item("SET", REPORT, "20", link("ADD", "오븐 온도", "item")), "2101,1101", "1101로 읽었습니다"),
    ("ASH_12 모델 Report 20에 9999 변수도 넣어 줘", item("SET", REPORT, "20", link("ADD", "9999", "item")), "2101,9999", None),  # TC가 경고하고 받는 번호입니다
])
def test_a_listed_number_is_a_row_of_the_model(monkeypatch, question, reply, expected, note):
    result, store = talk(monkeypatch, Tc("SECS"), (question, output(reply)))
    assert result["status"] == "CREATED" and changes(store)[0][2]["variableId"].replace(" ", "") == expected.replace(" ", "") and (note is None or note in result["text"]), result["text"]


def test_a_listed_word_that_is_no_row_is_asked_again(monkeypatch):
    question, reply = "ASH_12 모델 Report 20에 챔버 습도도 넣어 줘", item("SET", REPORT, "20", link("ADD", "챔버 습도", "item"))
    result, store = talk(monkeypatch, Tc("SECS"), (question, output(reply)))
    assert result["status"] == "ASK" and "Report 20에 넣을 변수 ID의 번호를 알려 주세요" in result["text"] and "이 모델에 없습니다" in result["text"], result["text"]
    # 설명이 같은 행이 둘이면 고르지 않습니다
    twins = Tc("SECS", rows=[*MODELS["SECS"], Made(TYPE, "1301", {"description": "챔버 습도"}, type="SVID"), Made(TYPE, "1302", {"description": "챔버 습도"}, type="SVID")])
    result, store = talk(monkeypatch, twins, (question, output(reply)))
    assert result["status"] == "ASK" and not store.tc.proposed
    # 행을 다 읽지 못했으면 없다고 단정하지 않습니다
    many = Tc("SECS", rows=[*MODELS["SECS"], *(Made(TYPE, str(number), {"description": None}, type="SVID") for number in range(3000, 3120))])
    result, store = talk(monkeypatch, many, (question, output(reply)))
    assert result["status"] == "ASK" and "번호를 알려 주세요" in result["text"] and "없습니다." not in result["text"].split("알려 주세요.")[1].split("\n")[0], result["text"]


def test_a_number_added_in_the_same_request_can_be_listed(monkeypatch):
    result, store = talk(monkeypatch, Tc("SECS"), ("ASH_12 모델에 SVID 1500을 추가하고 Report 20에 1500도 넣어 줘", output(item("ADD", TYPE, "1500", type="SVID"), item("SET", REPORT, "20", link("ADD", "1500", "item")))))
    assert result["status"] == "CREATED" and changes(store)[1] == ("SET", "20", {"variableId": "2101,1500"})


# ---------------------------------------------------------------- 이름

@pytest.mark.parametrize("name", ["DCOP TEMP_AVG", "DCOP 항목 TEMP_AVG", "TEMP_AVG"])
def test_a_kind_said_before_the_name_is_not_part_of_it(monkeypatch, name):
    result, store = talk(monkeypatch, Tc("SECS"), (f"ASH_12 모델의 {name} 순서를 3으로 바꿔 줘", output(item("SET", DCOP, name, orderRule="3"))))
    assert result["status"] == "CREATED" and changes(store) == [("SET", "TEMP_AVG", {"orderRule": "3"})], result["text"]


def test_a_new_name_is_not_cut_at_the_kind(monkeypatch):
    """떼어도 모델에 있는 이름이 아니거나, 새로 더하는 것이면 그대로 둡니다."""
    for question, change in (("ASH_12 모델의 DCOP TEMP_MAX 순서를 3으로 바꿔 줘", item("SET", DCOP, "DCOP TEMP_MAX", orderRule="3")),
                             ("ASH_12 모델에 DCOP TEMP_AVG를 추가해 줘", item("ADD", DCOP, "DCOP TEMP_AVG", variableId="1101"))):
        result, store = talk(monkeypatch, Tc("SECS"), (question, output(change)))
        assert result["status"] != "CREATED" or changes(store)[0][1] != "TEMP_AVG", result["text"]


@pytest.mark.parametrize("model", ["ASH_12", "ASH_MODEL_T01_kim"])
def test_the_name_of_the_model_is_not_the_name_of_a_new_row(monkeypatch, model):
    tc = Tc()
    question = f"{model} 모델에 파라미터 하나를 5로 추가해 줘"
    result, store = talk(monkeypatch, tc, (question, output(item("ADD", P, model, value="5"))))
    assert result["status"] == "ASK" and "파라미터의 이름을 알려 주세요" in result["text"] and not store.tc.proposed, result["text"]
    result, store = talk(monkeypatch, tc, (question, output(item("ADD", P, model, value="5"))), ("SOAK_SEC", output(item("ADD", P, "SOAK_SEC", value="5"))))
    assert result["status"] == "CREATED" and changes(store) == [("ADD", "SOAK_SEC", {"value": "5"})]
    # 되물은 뒤에도 그 이름이라고 하면 받습니다
    result, store = talk(monkeypatch, tc, (question, output(item("ADD", P, model, value="5"))), (f"이름은 {model}입니다", output(item("ADD", P, model, value="5"))))
    assert result["status"] == "CREATED" and changes(store) == [("ADD", model, {"value": "5"})], result["text"]


def test_a_name_told_once_is_not_asked_again(monkeypatch):
    """새 모델의 이름을 답한 것은 그 안의 행 이름을 답한 것이 아닙니다. 행의 이름을 한 번 답했으면 다음 말에서 다시 묻지 않습니다."""
    group, model = item("ADD", "plc-group", "HEATER", area="INPUT_REGISTER", startAddress="400"), new_model("HEATER", comm="PLC", more=True)
    full = item("ADD", "plc-group", "HEATER", area="INPUT_REGISTER", startAddress="400", readCount="12", pollPeriodMs="3000")
    first, second = ("PLC 방식 새 모델 만들어 줘. PLC 그룹도 하나 넣어 줘", new_model(comm="PLC", more=True)), ("HEATER요. INPUT_REGISTER고 시작 주소는 400이에요", model, output(group))
    result, _ = talk(monkeypatch, Tc(), first, second)
    assert result["status"] == "ASK" and "PLC 그룹의 이름을 알려 주세요" in result["text"], result["text"]
    third = "그룹 이름도 HEATER예요", model, output(group)
    result, _ = talk(monkeypatch, Tc(), first, second, third)
    assert result["status"] == "ASK" and "읽는 개수" in result["text"] and "PLC 그룹의 이름" not in result["text"], result["text"]
    result, store = talk(monkeypatch, Tc(), first, second, third, ("12개 읽고 주기는 3000이요", model, output(full)))
    assert result["status"] == "CREATED" and store.tc.created[0]["spec"]["changes"][0]["name"] == "HEATER", result["text"]


# ---------------------------------------------------------------- 모델의 것이 아니라고 읽은 것

OUT = {"action": "SET", "kind": "not-in-model", "name": None}


@pytest.mark.parametrize(("question", "status", "said"), [
    ("ASH_12 모델 파라미터를 손봐 주세요", "ASK", "파라미터 가운데 어느 것의 무엇을 어떤 값으로 바꿀지"),
    ("ASH_12 모델 LOAD_WAIT를 손봐 주세요", "ASK", "파라미터 LOAD_WAIT에서 무엇을 어떤 값으로 바꿀지"),
])
def test_what_is_in_the_model_is_asked_again(monkeypatch, question, status, said):
    store = Store(Tc(), [output(OUT)], kind="model")
    result = ask(monkeypatch, question, store)
    assert result["status"] == status and said in result["text"], result["text"]


def test_what_is_not_in_the_model_stays_so(monkeypatch):
    question = "ASH_12 모델의 담당자를 홍길동으로 바꿔 줘"
    store = Store(Tc(), [output(OUT | {"name": "담당자"})], kind="model")
    result = ask(monkeypatch, question, store)
    assert result is None or result["status"] not in {"ASK", "CREATED"} and "어떤 값으로" not in result["text"], result["text"]
