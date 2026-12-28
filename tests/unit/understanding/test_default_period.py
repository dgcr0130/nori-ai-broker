"""질문이 기간을 말하지 않았을 때만 등록된 기본 기간을 쓰는지 확인합니다."""

import asyncio
from datetime import timedelta

import pytest
from classified import REFERENCE, context, graph, row
from conftest import workflow
from test_target_execution import JOB, execute, result
from wide import failures, load, raw

from nori_ai_broker import execution
from nori_ai_broker.answers import answer_draft, build_result
from nori_ai_broker.authorization import Scope
from nori_ai_broker.host import QueryResult
from nori_ai_broker.registration import WorkflowRegistration
from nori_ai_broker.understanding.convert import to_plan
from nori_ai_broker.understanding.types import ContextRef, RefKind, RefTag, RequirementGraph, SlotStatus, Source


DAY = ["2026-12-13T03:00:00Z", "2026-12-14T03:00:00Z"]  # 기준 시각까지 24시간
ERRORS = "에러 로그 보여 줘"


def registered(minutes: int | None = 1440) -> WorkflowRegistration:
    value = raw()
    value["intents"]["failures"] = failures()
    if minutes is not None:
        for name in ("errors", "failures"):
            value["intents"][name]["defaultMinutes"] = minutes
    return load(value)


WIDE = registered()


def planned(built: RequirementGraph, refs: dict[str, dict] | None = None) -> list[dict]:
    return to_plan(built, WIDE, refs or {}, {}, {}, JOB["id"], {})["requirements"]


def ask(question: str, *subjects: str, refs: tuple[ContextRef, ...] = (), registration: WorkflowRegistration = WIDE) -> dict:
    """계획에 남은 입력 하나입니다."""
    built = graph(question, registration, row(question, "errors", *subjects), approved=context(*refs))
    item, = to_plan(built, registration, {}, {}, {}, JOB["id"], {})["requirements"]
    values, = item["inputs"]
    return values


@pytest.mark.parametrize("question", [
    "게이트웨이 에러 로그 보여 줘", "최근 게이트웨이 에러 로그 보여 줘", "지금 게이트웨이 에러 로그 보여 줘",
    "게이트웨이 T3 시간 초과 에러 로그 보여 줘", "게이트웨이 에이전트 에러 로그 보여 줘", "게이트웨이 에러 건수까지 알려 줘",
    "게이트웨이 에러 로그 100건 보여 줘", "게이트웨이 에러가 몇 시에 났는지 로그로 보여 줘", "게이트웨이 우선순위 낮은 에러 로그 보여 줘",
])
def test_unspoken_period_uses_the_default(question: str) -> None:
    values = ask(question, "tc-gateway")
    assert (values["period"], values["error"], values["periodSource"]) == (DAY, None, "DEFAULT")
    assert "targetSource" not in values


def test_both_defaults_are_marked() -> None:
    values = ask(ERRORS)
    assert (values["target"], values["targetSource"], values["period"], values["periodSource"]) == (
        "tc-business", "DEFAULT", DAY, "DEFAULT")


@pytest.mark.parametrize("question", [f"게이트웨이 {ERRORS}", f"요즘 게이트웨이 {ERRORS}"])
def test_without_the_key_the_period_is_asked(question: str) -> None:
    values = ask(question, "tc-gateway", registration=registered(None))
    assert (values["period"], values["error"]) == (None, "TIME_WINDOW_REQUIRED") and "periodSource" not in values


def test_spoken_period_is_used_as_is() -> None:
    values = ask(f"2026-12-01T00:00:00Z부터 2026-12-01T02:00:00Z까지 게이트웨이 {ERRORS}", "tc-gateway")
    assert values["period"] == ["2026-12-01T00:00:00Z", "2026-12-01T02:00:00Z"] and "periodSource" not in values


@pytest.mark.parametrize("period", [
    "2월 30일", "2026-13-01", "13/45", "2026-12-02T00:00:00Z부터 2026-12-01T00:00:00Z까지", "오전 13시부터 오후 2시까지",  # 틀린 기간
    "2026-12-01T00:00:00Z까지", "며칠 전", "요즘", "새벽", "한 시간 전", "조금 전", "교대 끝날 즈음", "방금", "last 3 hours",  # 끝이 없거나 서버가 시각으로 바꾸지 못하는 기간
    "그때", "그 시각", "같은 기간", "그 기간", "아까", "그날",  # 가리키는 기간이 없는 지시어
    "배포 이후", "배포 후", "재시작한 뒤", "연결이 끊겼을 때", "점검하기 전",  # 조회하지 않은 사건의 시각
])
def test_wrong_or_vague_period_is_still_asked(period: str) -> None:
    values = ask(f"{period} 게이트웨이 {ERRORS}", "tc-gateway")
    assert (values["period"], values["error"]) == (None, "TIME_WINDOW_REQUIRED") and "periodSource" not in values


# 시각 하나만 말했으면 그 앞뒤 30분을 읽습니다

@pytest.mark.parametrize(("period", "start", "end"), [
    ("10시", "2026-12-14T00:30:00Z", "2026-12-14T01:30:00Z"), ("오늘 새벽 4시쯤", "2026-12-13T18:30:00Z", "2026-12-13T19:30:00Z"),
    ("어제 오후 4시 30분경", "2026-12-13T07:00:00Z", "2026-12-13T08:00:00Z"), ("오늘 오전 9시 정각", "2026-12-13T23:30:00Z", "2026-12-14T00:30:00Z"),
    ("오늘 09:10:15에", "2026-12-13T23:40:15Z", "2026-12-14T00:40:15Z"), ("어제 오후 2시", "2026-12-13T04:30:00Z", "2026-12-13T05:30:00Z"),
    ("오늘 오전 11시 50분쯤", "2026-12-14T02:20:00Z", DAY[1]),  # 끝은 질문한 때를 넘지 않습니다
])
def test_a_single_time_reads_half_an_hour_on_each_side(period: str, start: str, end: str) -> None:
    values = ask(f"{period} 게이트웨이 {ERRORS}", "tc-gateway")
    assert (values["period"], values["error"], values["periodSpoken"]) == ([start, end], None, "AROUND") and "periodSource" not in values


@pytest.mark.parametrize("period", [
    "내일 오후 4시", "오늘 오후 9시쯤",  # 아직 오지 않은 시각
    "오늘 오전 9시까지", "오늘 오전 9시쯤까지", "오늘 오전 9시쯤부터", "오늘 오전 9시 이전", "오늘 오전 9시 직후", "오늘 오전 9시 전후 10분",
    "오늘 오전 8시쯤과 9시쯤", "어제 오후 4시쯤과 오늘 오전 9시쯤",  # 시각이 둘
])
def test_other_words_about_a_time_stay_asked(period: str) -> None:
    values = ask(f"{period} 게이트웨이 {ERRORS}", "tc-gateway")
    assert (values["period"], values["error"]) == (None, "TIME_WINDOW_REQUIRED") and "periodSpoken" not in values


def test_a_start_a_day_and_a_window_are_not_widened() -> None:
    for period, window in (("오늘 오전 9시부터", ["2026-12-14T00:00:00Z", DAY[1]]), ("어제", ["2026-12-12T15:00:00Z", "2026-12-13T15:00:00Z"]),
                           ("오늘 오전 9시부터 10시까지", ["2026-12-14T00:00:00Z", "2026-12-14T01:00:00Z"])):
        values = ask(f"{period} 게이트웨이 {ERRORS}", "tc-gateway")
        assert values["period"] == window and values.get("periodSpoken") != "AROUND"


def test_a_time_not_decided_or_pointed_at_is_asked() -> None:
    for question in (f"오늘 오전 9시쯤 게이트웨이 {ERRORS}. 기간은 아직 안 정했어", f"오늘 오전 9시쯤 알람이 떴는데 그때 게이트웨이 {ERRORS}"):
        built = graph(question, WIDE, row(question[question.index("게이트웨이") - (3 if "그때" in question else 0):], "errors", "tc-gateway"))
        assert planned(built)[0]["inputs"][0]["error"] == "TIME_WINDOW_REQUIRED"


def test_each_need_takes_its_own_time_and_compared_ones_share_it() -> None:
    question = "오늘 오전 9시쯤 게이트웨이 에러 로그를 보여 주고, 어제 오후 2시쯤 비즈니스 에러 로그도 보여 줘"
    first, second = planned(graph(question, WIDE, row(question, "errors", "tc-gateway"), row("어제 오후 2시쯤", "errors", "tc-business")))
    assert [item["inputs"][0]["period"] for item in (first, second)] == [["2026-12-13T23:30:00Z", "2026-12-14T00:30:00Z"], ["2026-12-13T04:30:00Z", "2026-12-13T05:30:00Z"]]
    question = "오늘 오전 9시쯤 게이트웨이와 비즈니스 에러 건수를 비교해 줘"
    item, = planned(graph(question, WIDE, row(question, "errors", "tc-gateway", "tc-business", calc="비교")))
    assert [(values["period"], values["periodSpoken"]) for values in item["inputs"]] == [(["2026-12-13T23:30:00Z", "2026-12-14T00:30:00Z"], "AROUND")] * 2


def test_the_answer_says_the_time_was_widened(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"eventCode": "E1", "occurredAt": "2026-12-14T00:00:00Z"}]
    for period, said in (("오늘 오전 9시쯤", "시각 하나를 말씀하셔서 그 앞뒤 30분("), ("오늘 오전 11시 50분쯤", "그 30분 전부터 질문하신 때까지(")):
        question = f"{period} 게이트웨이 {ERRORS}"
        for found in (result("wide.errors", "tc-gateway", rows), QueryResult("EMPTY")):
            need, (request,) = execute(monkeypatch, WIDE, question, "errors", found, "tc-gateway")
            assert request["periodSpoken"] == "AROUND" and need["error"] is None
            gathered = {"error": None, "requirements": [need], "hasFacts": bool(need["facts"])}
            text = build_result(gathered, answer_draft(JOB, gathered, WIDE, question), []).assistant_text
            assert text.count(said) == 1 and "기간을 말씀하지 않" not in text


@pytest.mark.parametrize("question", ["오늘 새벽 4시쯤이요", "오늘 새벽 4시", "새벽 4시경입니다", "오늘 새벽 4시 정각이요", "앞에서 못 끝낸 조회를 이어서 오늘 새벽 4시쯤으로 보여 줘"])
def test_a_time_answered_to_the_question_back_fills_the_waiting_need(question: str) -> None:
    resume = ContextRef("n1", RefKind.HISTORY, RefTag.RESUME, None, "tc-gateway", None, "errors", ("event",), ("period",), (), 1)
    need, = graph(question, WIDE, row(question, "errors"), approved=context(resume)).needs
    assert (need.resume.ref, need.target.value, need.period.around) == ("n1", "tc-gateway", True)
    assert [slot.value.strftime("%d %H:%M") for slot in (need.period.start, need.period.end)] == ["13 18:30", "13 19:30"]


def test_the_widened_time_is_the_period_of_the_next_question(monkeypatch: pytest.MonkeyPatch) -> None:
    question = f"오늘 오전 9시쯤 게이트웨이 {ERRORS}"
    window = ["2026-12-13T23:30:00Z", "2026-12-14T00:30:00Z"]
    need, _ = execute(monkeypatch, WIDE, question, "errors", result("wide.errors", "tc-gateway", [{"eventCode": "E1", "occurredAt": "2026-12-14T00:00:00Z"}]), "tc-gateway")
    scopes = need["scopes"]
    history = [{"id": JOB["id"], "revision": "rev", "status": "SUCCEEDED", "position": 1, "snapshot": None, "question": question,
                "answer": "답", "result": {"status": "SUCCESS"}, "result_dependencies": {"hostScopes": scopes},
                "gathered": {"requirements": [need], "error": None, "hasFacts": True},
                "plan": {"requirements": [{"id": need["id"], "intent": "errors", "error": None}], "error": None}}]
    turn, = asyncio.run(execution._prompt_history(None, {"revision": "rev", "permission_codes": []}, WIDE, history,
                                                  {Scope.load(scope): "ALLOW" for scope in scopes}))
    assert [item["value"] for item in turn["references"] if item["tag"] == "period"] == [window]


# 기준 시각은 2026-12-14(월) 12:00 KST입니다.
@pytest.mark.parametrize(("period", "start", "end"), [
    ("최근 3시간", "2026-12-14T00:00:00Z", DAY[1]), ("최근 24시간", *DAY), ("1시간 이내", "2026-12-14T02:00:00Z", DAY[1]),
    ("두 시간 전부터", "2026-12-14T01:00:00Z", DAY[1]), ("지난주", "2026-12-06T15:00:00Z", "2026-12-13T15:00:00Z"),
    ("이번 달", "2026-11-30T15:00:00Z", "2026-12-31T15:00:00Z"), ("월요일", "2026-12-13T15:00:00Z", "2026-12-14T15:00:00Z"),
    ("어젯밤", "2026-12-13T09:00:00Z", "2026-12-13T21:00:00Z"), ("어제 9시부터 지금까지", "2026-12-13T00:00:00Z", DAY[1]),
    ("어제 저녁 6시부터 9시까지", "2026-12-13T09:00:00Z", "2026-12-13T12:00:00Z"),
])
def test_read_period_is_sent_instead_of_the_default(period: str, start: str, end: str) -> None:
    for question in (f"{period} 게이트웨이 {ERRORS}", f"게이트웨이 {period} {ERRORS}"):
        values = ask(question, "tc-gateway")
        assert (values["period"], values["error"]) == ([start, end], None) and "periodSource" not in values


@pytest.mark.parametrize(("period", "start"), [
    ("어제 9시부터", "2026-12-13T00:00:00Z"), ("9시부터", "2026-12-14T00:00:00Z"), ("12월 10일부터", "2026-12-09T15:00:00Z"),
    ("12월 10일 이후", "2026-12-09T15:00:00Z"), ("어젯밤부터", "2026-12-13T09:00:00Z"), ("어제 저녁 9시부터", "2026-12-13T12:00:00Z"), ("새벽 5시부터", "2026-12-13T20:00:00Z"),
])
def test_start_without_an_end_runs_until_now(period: str, start: str) -> None:
    values = ask(f"{period} 게이트웨이 {ERRORS}", "tc-gateway")
    assert (values["period"], values["error"]) == ([start, DAY[1]], None)
    assert (values["periodSource"], values["periodSpoken"]) == ("DEFAULT", "START")
    # 기본 기간을 등록하지 않은 조회도 같습니다.
    assert ask(f"{period} 게이트웨이 {ERRORS}", "tc-gateway", registration=registered(None)) == values


@pytest.mark.parametrize("question", [
    "게이트웨이의 어제 9시 에러 로그를 보고 싶은데 시작은 정했고 끝나는 시각은 아직 정하지 않았어도 조회할 수 있나요?",  # TC-0259
    "어제 9시부터 게이트웨이 에러 로그 보여 줘. 끝은 아직 안 정했어", "어제 9시부터 두 시간 동안 게이트웨이 에러 로그 보여 줘",
    "어제 9시부터 점심까지 게이트웨이 에러 로그 보여 줘", "어제 9시부터 첫 장애 시각까지 게이트웨이 에러 로그 보여 줘",
    "어제 저녁 2시부터 게이트웨이 에러 로그 보여 줘", "밤 11시부터 게이트웨이 에러 로그 보여 줘", "내일부터 게이트웨이 에러 로그 보여 줘", "12월 20일부터 게이트웨이 에러 로그 보여 줘",
])
def test_end_is_asked_when_it_may_be_something_else(question: str) -> None:
    values = ask(question, "tc-gateway")
    assert (values["period"], values["error"]) == (None, "TIME_WINDOW_REQUIRED") and "periodSource" not in values


@pytest.mark.parametrize("period", ["최근 6개월", "10월 1일부터"])
def test_period_over_the_limit_is_asked_not_cut(period: str) -> None:
    values = ask(f"{period} 게이트웨이 {ERRORS}", "tc-gateway")
    assert (values["period"], values["error"]) == (None, "TIME_WINDOW_REQUIRED")


def test_length_after_an_earlier_event_stays_with_that_event() -> None:
    window = "어제 게이트웨이의 마지막 장애 시각을 알려 줘. "
    for words in ("그 시각부터 30분 동안", "그 시각 5분 전부터 5분 후까지"):
        question = f"{window}{words} 비즈니스 에러 로그도 보여 줘"
        built = graph(question, WIDE, row(window.strip(), "failures", "tc-gateway"),
                      row(words, "errors", "tc-business", times=("앞결과",)))
        first, second = planned(built)
        assert first["inputs"][0]["period"] == ["2026-12-12T15:00:00Z", "2026-12-13T15:00:00Z"]
        assert second["dependsOn"] == [0] and "periodSource" not in second["inputs"][0]


def test_open_start_is_shared_by_compared_queries() -> None:
    question = "어제 9시부터 게이트웨이와 비즈니스 에러 건수를 비교해 줘"
    item, = planned(graph(question, WIDE, row(question, "errors", "tc-gateway", "tc-business", calc="비교")))
    assert [(values["period"], values["periodSource"]) for values in item["inputs"]] == [
        (["2026-12-13T00:00:00Z", DAY[1]], "DEFAULT")] * 2


def test_spoken_start_is_kept_while_the_target_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 9시부터 에러 로그 보여 줘"
    period = ["2026-12-13T00:00:00Z", DAY[1]]
    need, (request,) = execute(monkeypatch, WIDE, question, "errors",
                               result("wide.errors", "tc-business", [{"eventCode": "E1", "occurredAt": "2026-12-14T00:00:00Z"}]))
    for kept in (request, need["inputs"][0], need["facts"]["event"]):
        assert (kept["period"], kept["periodSource"], kept["periodSpoken"]) == (period, "DEFAULT", "START")
    need, _ = execute(monkeypatch, WIDE, question, "errors", QueryResult("RESOURCE_NOT_FOUND"))
    assert need["clarification"] == ["target"] and need["confirmedPeriod"] == period


def test_period_beside_a_document_or_an_outside_request_is_not_asked() -> None:
    tc = workflow("tc")
    question = "지난주 바뀐 설비 등록 절차를 설명해 줘"
    item, = to_plan(graph(question, tc, row(question, "explain")), tc, {}, {}, {}, JOB["id"], {})["requirements"]
    assert "error" not in item
    # TC-1148: 구절이 나뉘지 않아 문장 전체를 본 조회도 업무 밖 요구에 딸린 기간을 자기 것으로 보지 않습니다.
    question = "격리 사유와 이번 주 휴가 일수를 알려 줘"
    first, second = planned(graph(question, WIDE, row(question, "quarantine"), row(question, "OUT_OF_SCOPE")))
    assert "error" not in first and second["error"] == "OUT_OF_SCOPE"


def test_night_window_beside_its_day_replaces_the_day() -> None:
    for window, start, end in (("밤 11시부터 새벽 2시까지", "2026-12-13T14:00:00Z", "2026-12-13T17:00:00Z"),
                               ("밤 12시부터 1시까지", "2026-12-13T15:00:00Z", "2026-12-13T16:00:00Z")):
        assert ask(f"어제 게이트웨이의 {window} {ERRORS}", "tc-gateway")["period"] == [start, end]


@pytest.mark.parametrize("period", ["어제", "최근 1시간", "어제 저녁 6시부터 9시까지", "어제 오후 2시", "2월 30일", "어제 9시부터"])
def test_current_value_is_read_without_the_spoken_period(monkeypatch: pytest.MonkeyPatch, period: str) -> None:
    question = f"{period} ETC_004 연결 상태 보여 줘"
    need, (request,) = execute(monkeypatch, WIDE, question, "connection", result("wide.connection", "ETC_004", [{"state": "ONLINE"}]), "ETC_004")
    assert request["arguments"] == {"eqp": "ETC_004"} and need["error"] is None and need["clarification"] == []
    for kept in (request, need["inputs"][0], need["facts"]["state"]):
        assert (kept["target"], kept["period"], kept["periodIgnored"]) == ("ETC_004", None, True)
    assert "confirmedPeriod" not in need


@pytest.mark.parametrize("question", ["ETC_004 연결 상태 보여 줘", "지금 ETC_004 연결 상태 보여 줘", "ETC_004 연결 상태 보여 줘. 기간은 아직 안 정했어"])
def test_nothing_is_marked_without_a_spoken_period(monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    need, (request,) = execute(monkeypatch, WIDE, question, "connection", result("wide.connection", "ETC_004", [{"state": "ONLINE"}]), "ETC_004")
    assert all("periodIgnored" not in kept for kept in (request, need["inputs"][0], need["facts"]["state"]))


@pytest.mark.parametrize(("question", "first", "second", "ignored"), [
    # 기간이 에러 로그에만 적혔으면 연결 상태에는 표시하지 않습니다(TC-0714).
    ("ETC_004 연결 상태를 확인하고, 어제 게이트웨이 에러 로그를 보여 줘", "ETC_004 연결", "게이트웨이 에러", False),
    ("ETC_004 연결 상태와 어제 게이트웨이 에러 로그를 보여 줘", "ETC_004 연결", "어제 게이트웨이", False),
    # 두 조회 앞에 함께 적었으면 연결 상태에는 적용하지 못한 것입니다.
    ("어제 ETC_004 연결 상태와 게이트웨이 에러 로그를 보여 줘", "어제 ETC_004", "게이트웨이 에러", True),
])
def test_period_shared_with_a_query_that_takes_it(question: str, first: str, second: str, ignored: bool) -> None:
    state, errors = planned(graph(question, WIDE, row(first, "connection", "ETC_004"), row(second, "errors", "tc-gateway")))
    assert "error" not in state and state["inputs"][0]["period"] is None
    assert state["inputs"][0].get("periodIgnored", False) == ignored
    assert errors["inputs"][0]["period"] == ["2026-12-12T15:00:00Z", "2026-12-13T15:00:00Z"] and "periodIgnored" not in errors["inputs"][0]


def test_period_pointing_at_another_query_is_not_marked() -> None:
    question = "어제 게이트웨이 에러 로그를 보여 주고, 그 시간과 비교하게 ETC_004 연결 상태도 알려 줘"
    _, state = planned(graph(question, WIDE, row("어제 게이트웨이", "errors", "tc-gateway"), row("그 시간과 비교하게", "connection", "ETC_004")))
    assert "error" not in state and "periodIgnored" not in state["inputs"][0]


def test_both_compared_current_values_are_marked() -> None:
    tc = workflow("tc")
    question = "어제 EQP-A1과 EQP-A2의 연결 상태를 비교해 줘"
    item, = to_plan(graph(question, tc, row(question, "connection", "EQP-A1", "EQP-A2", calc="비교")), tc, {}, {}, {}, JOB["id"], {})["requirements"]
    assert item["operation"] == "COMPARE" and [values["periodIgnored"] for values in item["inputs"]] == [True, True]


def test_ignored_period_does_not_reach_the_next_question(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 ETC_004 연결 상태 보여 줘"
    missing, _ = execute(monkeypatch, WIDE, question, "connection", QueryResult("RESOURCE_NOT_FOUND"), "ETC_004")
    assert missing["clarification"] == ["target"] and "confirmedPeriod" not in missing
    need, _ = execute(monkeypatch, WIDE, question, "connection", result("wide.connection", "ETC_004", [{"state": "ONLINE"}]), "ETC_004")
    scopes = need["scopes"]
    history = [{"id": JOB["id"], "revision": "rev", "status": "SUCCEEDED", "position": 1, "snapshot": None, "question": question,
                "answer": "답", "result": {"status": "SUCCESS"}, "result_dependencies": {"hostScopes": scopes},
                "gathered": {"requirements": [need], "error": None, "hasFacts": True},
                "plan": {"requirements": [{"id": need["id"], "intent": "connection", "error": None}], "error": None}}]
    turn, = asyncio.run(execution._prompt_history(None, {"revision": "rev", "permission_codes": []}, WIDE, history,
                                                  {Scope.load(scope): "ALLOW" for scope in scopes}))
    assert [item["tag"] for item in turn["references"] if item["tag"] != "answer"] == ["target"]
    # 기간을 받는 조회로 넘어가면 승인 문맥에 기간이 없으므로 되묻습니다.
    tc, following = workflow("tc"), "통신 기록도 보여 줘"
    target = ContextRef("h1", RefKind.HISTORY, RefTag.TARGET, "EQP", "ETC_004", None, None, (), (), (), 1)
    built = graph(following, tc, row(following, "communications", "ETC_004"), approved=context(target))
    assert built.needs[0].period.start.status == SlotStatus.UNRESOLVED


def test_undecided_period_is_asked() -> None:
    assert ask(f"게이트웨이 {ERRORS}. 기간은 아직 안 정했어", "tc-gateway")["error"] == "TIME_WINDOW_REQUIRED"


@pytest.mark.parametrize("name", ["주간 서버", "12월 서버", "월요일 서버"])
def test_name_of_the_target_is_not_a_period(name: str) -> None:
    value = raw()
    value["identifiers"]["SERVICE"]["aliases"]["tc-gateway"].append(name)
    value["intents"]["errors"]["defaultMinutes"] = 1440
    named = load(value)
    assert ask(f"{name} {ERRORS}", "tc-gateway", registration=named)["period"] == DAY
    # 이름 바로 뒤에 말한 기간은 읽습니다.
    assert ask(f"{name} 3시간 전부터 {ERRORS}", "tc-gateway", registration=named)["period"] == ["2026-12-14T00:00:00Z", DAY[1]]


def period_ref(kind: RefKind) -> ContextRef:
    window = (REFERENCE - timedelta(days=3), REFERENCE - timedelta(days=2))
    return ContextRef("t1" if kind == RefKind.REQUEST else "h1", kind, RefTag.PERIOD, None, None, window, None, (), (), (),
                      0 if kind == RefKind.REQUEST else 1)


@pytest.mark.parametrize(("words", "kind", "source"), [
    ("화면에서 고른 기간", RefKind.REQUEST, Source.REQUEST), ("같은 기간", RefKind.HISTORY, Source.HISTORY),
])
def test_pointed_period_comes_before_the_default(words: str, kind: RefKind, source: Source) -> None:
    question = f"{words} 게이트웨이 {ERRORS}"
    built = graph(question, WIDE, row(question, "errors", "tc-gateway"), approved=context(period_ref(kind)))
    assert {built.needs[0].period.start.source, built.needs[0].period.end.source} == {source}


def test_unpointed_screen_period_is_not_borrowed() -> None:
    question = f"게이트웨이 {ERRORS}"
    built = graph(question, WIDE, row(question, "errors", "tc-gateway"), approved=context(period_ref(RefKind.REQUEST)))
    assert built.needs[0].period.start.source == Source.DEFAULT


@pytest.mark.parametrize(("missing", "status"), [(("period",), SlotStatus.UNRESOLVED), (("target",), SlotStatus.FIXED)])
def test_period_asked_before_is_asked_again(missing: tuple[str, ...], status: SlotStatus) -> None:
    resume = ContextRef("n1", RefKind.HISTORY, RefTag.RESUME, None, "tc-gateway", None, "errors", ("event",), missing, (), 1)
    question = "앞에서 못 끝낸 에러 조회를 이어서 보여 줘"
    built = graph(question, WIDE, row(question, "errors"), approved=context(resume))
    assert built.needs[0].resume.ref == "n1" and built.needs[0].period.start.status == status


def test_period_taken_from_an_earlier_query_is_not_replaced() -> None:
    window = "2026-12-01T00:00:00Z부터 2026-12-02T00:00:00Z까지 "
    question = "게이트웨이의 마지막 장애 시각을 알려 줘. 그 시각부터 30분 동안 비즈니스 에러 로그도 보여 줘"
    following = row("그 시각부터 30분", "errors", "tc-business", times=("앞결과",))
    first, second = planned(graph(window + question, WIDE, row(window, "failures", "tc-gateway"), following))
    assert "periodSource" not in first["inputs"][0] | second["inputs"][0] and second["dependsOn"] == [0]
    assert second["inputs"][0]["period"]["from"]["binding"]["selector"] == "LATEST"
    # 이어받는 말은 뒤 조회의 기간이므로, 앞 조회의 기간을 말하지 않았으면 앞 조회는 기본 기간으로 읽고 그 사실을 답에 적습니다.
    first, second = planned(graph(question, WIDE, row(question, "failures", "tc-gateway"), following))
    assert first["inputs"][0]["periodSource"] == "DEFAULT" and "periodSource" not in second["inputs"][0] and second["dependsOn"] == [0]
    # 앞 조회가 고른 시각이 없으면 "그때"가 무엇인지 모르므로 기본 기간으로 읽지 않습니다.
    unpicked = "게이트웨이의 장애를 알려 줘. 그 시각부터 30분 동안 비즈니스 에러 로그도 보여 줘"
    first, *_ = planned(graph(unpicked, WIDE, row(unpicked, "failures", "tc-gateway"), following))
    assert first["inputs"][0]["error"] == "TIME_WINDOW_REQUIRED"


def test_compared_queries_share_the_default() -> None:
    question = "게이트웨이와 비즈니스 에러 건수를 비교해 줘"
    item, = planned(graph(question, WIDE, row(question, "errors", "tc-gateway", "tc-business", calc="비교")))
    assert "error" not in item and [values["target"] for values in item["inputs"]] == ["tc-gateway", "tc-business"]
    assert [(values["period"], values["periodSource"]) for values in item["inputs"]] == [(DAY, "DEFAULT")] * 2
    item, = planned(graph(f"2월 30일 {question}", WIDE, row(f"2월 30일 {question}", "errors", "tc-gateway", "tc-business", calc="비교")))
    assert all("periodSource" not in values for values in item["inputs"])


def test_defaults_are_kept_in_the_ledger_and_the_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"eventCode": "E1", "occurredAt": "2026-12-14T00:00:00Z"}]
    need, (request,) = execute(monkeypatch, WIDE, ERRORS, "errors", result("wide.errors", "tc-business", rows))
    assert request["arguments"] == {"service": "tc-business", "from": DAY[0], "to": DAY[1]}
    for kept in (request, need["inputs"][0], need["facts"]["event"]):
        assert (kept["targetSource"], kept["periodSource"], kept["period"]) == ("DEFAULT", "DEFAULT", DAY)
    need, (request,) = execute(monkeypatch, WIDE, f"2026-12-14T00:00:00Z부터 2026-12-14T02:00:00Z까지 게이트웨이 {ERRORS}", "errors",
                               result("wide.errors", "tc-gateway", rows), "tc-gateway")
    for kept in (request, need["inputs"][0], need["facts"]["event"]):
        assert "targetSource" not in kept and "periodSource" not in kept


def test_unspoken_period_is_not_confirmed_for_the_next_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "에러 로그 보여 줘"
    item, = planned(graph(question, WIDE, row(question, "errors")))
    item["inputs"][0].update(refScopes=[], refDocuments=[], error="RESOURCE_NOT_FOUND", target=None)
    need = asyncio.run(execution._execute_need(None, JOB, WIDE, item, {}, question))
    assert need["clarification"] == ["target"] and "confirmedPeriod" not in need


def test_empty_default_period_still_says_where_it_looked(monkeypatch: pytest.MonkeyPatch) -> None:
    need, _ = execute(monkeypatch, WIDE, ERRORS, "errors", QueryResult("EMPTY"))
    assert need["error"] is None and need["inputs"][0]["period"] == DAY and need["inputs"][0]["periodSource"] == "DEFAULT"
