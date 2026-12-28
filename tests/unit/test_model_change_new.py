"""새 모델과 브랜치를 만들어 달라는 요청, 그리고 변경안을 만든 다음 말입니다. 이름과 값은 모두 지어낸 것입니다."""

import pytest

from model_change_case import CONTEXT, JOB, PROPOSE, PROPOSE_NEW, RULES, Store, Tc, ask, item, new_model, output, refused
from nori_ai_broker import model_change
from nori_ai_broker.model_change import SAVED_BY_USER, combined, planned_changes, route
from nori_ai_broker.scheduler import CHANGE_STAGE, KIND_STAGE, NEW_MODEL_STAGE

P, SOCKET = "model-parameter", "socket-message"
OTHERS = (Tc("PLC", name="BATH_MODEL_T01_kim", known=("PL_1",)), Tc("SECS", name="CVD_MODEL_T01_kim", known=("CV_1",)))


def run(monkeypatch, question, *replies, prior=None, recent=None, job=JOB):
    store = Store(Tc(others=OTHERS), list(replies))
    return ask(monkeypatch, question, store, prior=prior, recent=recent, job=job), store


def spec(**more):
    return {"commInterface": None, "maker": None, "suffix": None, "copyFrom": None, "copyVersion": None, "changes": []} | more


@pytest.mark.parametrize(("question", "reply", "model", "sent", "said"), [
    ("ASH_12 모델을 본떠서 WET_9 모델 새로 만들어 줘", new_model("WET_9", base="ASH_12"), "WET_9", spec(copyFrom="ASH_12"), "본뜬 모델: ASH_12 모델의 최신 저장 버전"),
    ("ASH_12 모델 26.07.01.0000 버전을 복사해서 WET_9 모델 만들어 줘", new_model("WET_9", base="ASH_12", version="26.07.01.0000"), "WET_9",
     spec(copyFrom="ASH_12", copyVersion="26.07.01.0000"), "26.07.01.0000 버전"),
    ("SOCKET 방식 새 모델 WET_9 만들어 줘. 제조사는 HANBIT", new_model("WET_9", comm="SOCKET", maker="HANBIT"), "WET_9", spec(commInterface="SOCKET", maker="HANBIT"), "제조사: HANBIT"),
    ("ASH_MODEL 아래에 브랜치 만들어 줘, 접미사는 T07", new_model("ASH_MODEL", branch=True, suffix="T07"), "ASH_MODEL", spec(suffix="T07"), "만들 브랜치: ASH_MODEL_T07_kim"),
    ("ASH_12 설비 모델에서 브랜치 하나 따 줘", new_model("ASH_12", branch=True), "ASH_MODEL", spec(copyFrom="ASH_12"), "만들 브랜치: ASH_MODEL_T01_kim"),
])
def test_a_new_model_or_branch_is_proposed(monkeypatch, question, reply, model, sent, said):
    result, store = run(monkeypatch, question, reply)
    assert result["status"] == "CREATED" and store.tc.created == [{"model": model, "spec": sent}] and said in result["text"], result["text"]
    assert result["text"].endswith(SAVED_BY_USER) and "[마스킹]" not in result["text"] and not store.tc.proposed
    assert ("새로 만듭니다" in result["text"]) == (model == "WET_9") and ("이미 있는 루트 모델입니다" in result["text"]) == (model == "ASH_MODEL")
    assert result["proposal"]["kind"] == "TC_MODEL_CHANGE" and len(result["proposal"]) == 4 and combined(None, result).payload["proposal"] == result["proposal"]
    assert [stage for stage in store.stages if stage.startswith("model-change.")] == [KIND_STAGE, NEW_MODEL_STAGE, model_change.RESULT_STAGE]  # 함께 바꿀 것이 없으면 한 번만 묻습니다


def test_changes_said_together_are_read_in_a_second_step(monkeypatch):
    question = "ASH_12 모델을 본떠서 WET_9 모델 만들고 LOAD_WAIT 파라미터는 55로, HB_CHECK 메시지는 빼 줘"
    first, second = new_model("WET_9", base="ASH_12", more=True), output(item("SET", P, "LOAD_WAIT", value="55"), item("REMOVE", SOCKET, "HB_CHECK"))
    result, store = run(monkeypatch, question, first, second)
    changes = store.tc.created[0]["spec"]["changes"]
    assert result["status"] == "CREATED" and [(change["op"], change["name"]) for change in changes] == [("SET", "LOAD_WAIT"), ("REMOVE", "HB_CHECK")]
    assert store.sent[0].document["new"] is True and "rows" not in store.sent[0].document and store.sent[1].document["new_model"] == "WET_9"
    assert "값: 30 → 55" in result["text"]
    # 둘째 물음이 이름을 빠뜨리면 넣지 않았다고 알립니다
    result, store = run(monkeypatch, question, first, output(item("SET", P, "LOAD_WAIT", value="55")))
    assert result["status"] == "CREATED" and "HB_CHECK는 이 변경안에 넣지 않았습니다." in result["text"] and len(store.tc.created[0]["spec"]["changes"]) == 1
    # 첫 물음이 함께 바꿀 것을 놓쳐도 종류와 이름을 말했으면 둘째 물음을 합니다
    result, store = run(monkeypatch, question, new_model("WET_9", base="ASH_12"), second)
    assert len(store.sent) == 2 and len(store.tc.created[0]["spec"]["changes"]) == 2


def test_an_empty_model_can_start_with_rows(monkeypatch):
    result, store = run(monkeypatch, "PLC 방식 새 모델 WET_9 만들고 SCAN_SEC 파라미터를 3으로 넣어 줘", new_model("WET_9", comm="PLC", more=True), output(item("ADD", P, "SCAN_SEC", value="3")))
    assert result["status"] == "CREATED" and store.tc.created[0]["spec"]["commInterface"] == "PLC" and store.tc.created[0]["spec"]["changes"][0]["op"] == "ADD"
    assert "빈 모델에서 시작합니다" in result["text"] and store.sent[1].document["rows"] == {}


@pytest.mark.parametrize(("question", "replies", "status", "said"), [
    ("새 모델 하나 만들어 줘", [], "ASK", "새로 만들 모델의 이름을"),
    ("WET_9라는 새 모델 만들어 줘", [new_model("WET_9")], "ASK", "어떤 통신 방식(SECS, SOCKET, PLC)"),
    ("WET_9라는 새 모델 만들어 줘", [new_model("WET_9", comm="SOCKET")], "ASK", "어떤 통신 방식"),  # 27B가 고른 통신 방식은 근거가 아닙니다
    ("ASH_12랑 같은 모델 하나 만들어 줘", [new_model("ASH_NEW", base="ASH_12")], "ASK", "새로 만들 모델의 이름을"),  # 지어낸 이름
    ("SOCKET 방식 새 모델 ASH_MODEL 만들어 줘", [new_model("ASH_MODEL", comm="SOCKET")], "REJECTED", "ASH_MODEL 모델이 이미 있습니다"),
    ("NO_ROOT 모델 아래에 브랜치 만들어 줘", [new_model("NO_ROOT", branch=True)], "NOT_FOUND", "NO_ROOT를 모델이나 설비에서 찾지 못했거나"),
    ("ASH_MODEL_T01_kim 모델 아래에 브랜치 만들어 줘", [new_model("ASH_MODEL_T01_kim", branch=True)], "REJECTED", "루트 이름으로 요청해 주세요"),
    ("NO_BASE 모델을 본떠서 WET_9 모델 만들어 줘", [new_model("WET_9", base="NO_BASE")], "REJECTED", "본뜰 모델 'NO_BASE'"),
])
def test_what_is_missing_or_impossible_is_told(monkeypatch, question, replies, status, said):
    result, store = run(monkeypatch, question, *replies)
    assert result["status"] == status and said in result["text"] and "저장한 것은 없습니다" in result["text"] and not store.tc.created, result["text"]


def test_a_maker_and_a_suffix_that_were_not_said_are_not_sent(monkeypatch):
    result, store = run(monkeypatch, "SOCKET 방식 새 모델 WET_9 만들어 줘", new_model("WET_9", comm="SOCKET", maker="NORI", suffix="T01", version="1.0"))
    assert store.tc.created == [{"model": "WET_9", "spec": spec(commInterface="SOCKET")}] and "NORI" not in result["text"]


def test_the_answer_to_a_question_goes_on(monkeypatch):
    first, _ = run(monkeypatch, "새 모델 하나 만들어 줘")
    second, _ = run(monkeypatch, "WET_9로", new_model("WET_9"), prior=first)
    assert second["status"] == "ASK" and "통신 방식" in second["text"]
    third, store = run(monkeypatch, "소켓이요", new_model("WET_9", comm="SOCKET"), prior=second)
    assert third["status"] == "CREATED" and [next(iter(turn)) for turn in store.sent[0].document["conversation"]] == ["user", "asked", "user", "asked", "user"]
    assert third["model"] == "WET_9_T01_kim"  # 다음 말의 "이 모델"입니다


def test_this_model_is_copied_only_when_it_was_said(monkeypatch):
    result, store = run(monkeypatch, "이 모델을 본떠서 WET_9 모델 만들어 줘", new_model("WET_9", base="current"), recent="ASH_12")
    assert result["status"] == "CREATED" and store.tc.created[0]["spec"]["copyFrom"] == "ASH_12"
    result, store = run(monkeypatch, "SOCKET 방식 새 모델 WET_9 만들어 줘", new_model("WET_9", base="current", comm="SOCKET"), recent="ASH_12")
    assert store.tc.created[0]["spec"]["copyFrom"] is None


def test_a_restart_sends_neither_step_twice(monkeypatch):
    question = "ASH_12 모델을 본떠서 WET_9 모델 만들고 LOAD_WAIT 파라미터는 55로 해 줘"
    store = Store(Tc(others=OTHERS), [new_model("WET_9", base="ASH_12", more=True), output(item("SET", P, "LOAD_WAIT", value="55"))])
    first = ask(monkeypatch, question, store)
    tools = [tool for tool, _ in store.tc.calls]
    assert first["status"] == "CREATED" and len(store.sent) == 2 and tools == [CONTEXT, CONTEXT, PROPOSE_NEW]
    for lost in ((model_change.RESULT_STAGE,), (model_change.RESULT_STAGE, "workflow.read/0/propose")):
        for stage in lost:
            del store.stages[stage]  # 그 단계를 저장하기 직전에 멈췄습니다
        assert ask(monkeypatch, question, store) == first and len(store.sent) == 2
    assert {NEW_MODEL_STAGE, CHANGE_STAGE} <= store.stages.keys() and [tool for tool, _ in store.tc.calls].count(CONTEXT) == 2


@pytest.mark.parametrize("codes", [["MODEL_READ"], ["MODEL_WRITE"], []])
def test_without_the_write_permission_nothing_is_sent(monkeypatch, codes):
    result, store = run(monkeypatch, "SOCKET 방식 새 모델 WET_9 만들어 줘", job=JOB | {"permission_codes": codes})
    assert result["status"] == "DENIED" and "권한이 없어" in result["text"] and not store.tc.calls and not store.sent


@pytest.mark.parametrize(("tool", "status", "said"), [(CONTEXT, "TIMEOUT", "변경안을 만들지 못했습니다"), (PROPOSE_NEW, "TIMEOUT", "만들어졌는지 확인하지 못해"), (PROPOSE_NEW, "SOURCE_UNAVAILABLE", "만들어졌는지 확인하지 못해")])
def test_a_failure_never_says_the_model_was_made(monkeypatch, tool, status, said):
    store = Store(Tc(others=OTHERS), [new_model("WET_9", comm="SOCKET")])
    store.tc.status[tool] = status
    result = ask(monkeypatch, "SOCKET 방식 새 모델 WET_9 만들어 줘", store)
    assert result["status"] == "FAILED" and said in result["text"] and "만들었습니다" not in result["text"] and result["proposal"] is None


@pytest.mark.parametrize("question", [
    "PLC 모델 하나 새로 만들어줄래", "브랜치 하나 따줘 ASH_MODEL로", "ASH_12랑 똑같은 모델로 WET_9 하나 만들어 줘", "WET_9 모델 신규 생성 부탁드려요", "SECS로 WET_MODEL 새로 만들어 줘",
])
def test_a_new_model_request_is_told_apart(question):
    assert route(question, question, RULES).kind == "NEW"


@pytest.mark.parametrize("question", [
    "ASH_12 모델에 LOT_X 메시지 새로 만들어 줘", "ASH_12 모델에 새 Flow 하나 추가해 줘", "ASH_MODEL에 파라미터 새로 만들어 줘", "새 모델 버전 배포해 줘",
])
def test_a_new_row_is_not_a_new_model(question):
    assert route(question, question, RULES).kind != "NEW"


# ---------------------------------------------------------------- 변경안을 만든 다음 말

@pytest.mark.parametrize("question", ["적용해 줘", "저장해", "응 그렇게 해", "좋아요 적용해 주세요", "네 그대로 진행해 주세요", "ㅇㅇ 반영해줘"])
def test_applying_is_left_to_the_card(monkeypatch, question):
    """규칙 14: 적용하지 않고, 새 변경안도 만들지 않습니다."""
    first = ask(monkeypatch, "ASH_12 모델의 LOAD_WAIT 파라미터를 45로 바꿔 줘", Store(reply=output(item("SET", P, "LOAD_WAIT", value="45"))))
    result, store = run(monkeypatch, question, prior=first)
    assert result["status"] == "APPLY" and '"적용"을 눌러 주세요' in result["text"] and result["proposal"] is None and not store.tc.calls and not store.sent
    assert combined(None, result).result_status == "EMPTY"
    assert ask(monkeypatch, question, Store()) is None  # 앞에 변경안이 없으면 이 답이 아닙니다


def test_another_request_after_a_proposal_is_not_applying(monkeypatch):
    first = ask(monkeypatch, "ASH_12 모델의 LOAD_WAIT 파라미터를 45로 바꿔 줘", Store(reply=output(item("SET", P, "LOAD_WAIT", value="45"))))
    question = "이 모델의 RETRY_MAX 파라미터도 5로 바꿔서 저장해 줘"
    result, store = run(monkeypatch, question, output(item("SET", P, "RETRY_MAX", value="5")), prior=first, recent="ASH_12")
    assert result["status"] == "CREATED" and [tool for tool, _ in store.tc.calls] == [CONTEXT, PROPOSE]
    assert "modelChange" not in planned_changes(refused("ASH_12 설비 재시작해 줘"), "ASH_12 설비 재시작해 줘", RULES, JOB["id"], first)
