"""고른 대상의 유형을 받는 기능으로 바꾸는 규칙과, 가리키기만 한 말을 되묻기로 두는 규칙을 처음 보는 문장으로 확인합니다."""

import json
from pathlib import Path

import pytest
import yaml
from classified import REFERENCE, SEOUL, context, graph, row
from conftest import CONFIG_ROOT, workflow
from searching import SEARCHES, unsearched
from test_prior_times import reply
from test_tc_new_features import ERRORS, ask
from test_whose import TC_TOOLS

from nori_ai_broker.registration import HostRegistration, _workflow
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.needs import CLARIFY
from nori_ai_broker.understanding.reading import build_reading
from nori_ai_broker.understanding.types import ContextRef, RefKind, RefTag, SlotStatus


TC = workflow("tc")
LOGS = "tc.logs.equipment"
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


def intents(question: str, *rows, approved=None) -> list[tuple[str, str | None]]:
    return [(need.intent, need.target.value) for need in graph(question, TC, *rows, approved=approved).needs]


@pytest.mark.parametrize(("chosen", "fitted", "subject", "questions"), [
    ("connection", "fleet", "DIFF_A", ("DIFF_A 라인 설비들 접속 상태 좀", "지금 DIFF_A 라인에서 연결 안 된 장비", "DIFF_A 라인 전체 연결 여부 봐 줘")),
    ("operational", "fleet", "P2_LINE", ("P2_LINE 장비들 운영 상태 정리해 줘", "P2_LINE 설비들 지금 가동 중이야?", "P2_LINE 설비들 중에 멈춘 거")),
    ("traceSearch", "trace", TRACE, (f"{TRACE} 요청 어디서 느렸어?", f"이 요청 {TRACE} 실패한 이유 문구", f"{TRACE} 처리 구간 좀")),
    ("trace", "traceSearch", "tc-business", ("비즈니스 요청 추적 최근 것들", "최근에 비즈니스가 처리한 trace 보여 줘", "비즈니스 쪽 추적 중에 실패한 거")),
    ("investigate", "investigateService", "tc-gateway", ("어제 게이트웨이가 자꾸 죽은 이유 조사해 줘", "어제 게이트웨이에 무슨 일 있었는지 알아봐 줘", "게이트웨이 타임아웃 원인 좀 파 봐")),
    ("investigateService", "investigate", "CVD-08", ("어제 CVD-08 때문에 서버가 에러 낸 원인", "어제 CVD-08 서버 쪽에서 왜 실패했는지", "오늘 CVD-08 처리 오류 까닭을 조사해 줘")),
    ("serverErrors", "equipmentLogs", "CVD-08", ("어제 CVD-08 때문에 난 서버 경고", "오늘 CVD-08 서버 에러 있었어?", "CVD-08 이름 찍힌 서버 오류 모아 줘")),
    ("serverLogs", "equipmentLogs", "CVD-08", ("어제 CVD-08 서버 로그 줘", "CVD-08 나오는 백엔드 로그 있어?", "오늘 CVD-08 관련해서 서버가 남긴 로그")),
    ("equipmentLogs", "serverLogs", "tc-simulator", ("어제 시뮬레이터 로그 줘", "시뮬레이터가 남긴 로그 보자", "오늘 시뮬레이터 처리 기록 보여 줘")),
])
def test_the_intent_follows_the_type_of_the_chosen_target(chosen: str, fitted: str, subject: str, questions: tuple[str, ...]) -> None:
    for question in questions:
        assert intents(question, row(question, chosen, subject)) == [(fitted, subject)], question


@pytest.mark.parametrize(("question", "intent", "subjects"), [
    # 고른 기능이 받는 유형으로도 읽힙니다.
    ("P2_LINE 연결 상태 알려 줘", "connection", ("P2_LINE",)),
    ("DIFF_LINE_07 운영 상태 어때", "operational", ("DIFF_LINE_07",)),
    ("CVD-08 연결 상태", "connection", ("CVD-08",)),
    ("DIFF_A 설비 연결 상태", "connection", ("DIFF_A",)),
    # 고른 기능이 받는 대상이 하나라도 있습니다.
    ("어제 CVD-08을 처리한 게이트웨이 로그", "equipmentLogs", ("CVD-08", "tc-gateway")),
    ("어제 게이트웨이에서 CVD-08 처리하다 난 서버 오류", "serverErrors", ("tc-gateway", "CVD-08")),
    # 이벤트 코드와 예외 이름은 찾을 값입니다.
    ("오늘 POOL_WAIT_EXPIRED 서버 오류 몇 건이야", "serverErrors", ("POOL_WAIT_EXPIRED",)),
    ("\"POOL_WAIT_EXPIRED\" 찍힌 서버 로그 줘", "serverLogs", ("POOL_WAIT_EXPIRED",)),
    ("어제 SocketTimeoutException 난 서버 오류", "serverErrors", ("SocketTimeoutException",)),
    ("서버에서 POOL_WAIT_EXPIRED 나는 원인 조사해 줘", "investigateService", ("POOL_WAIT_EXPIRED",)),
    # 등록하지 않은 짝과 대상을 고르지 않은 요구입니다.
    ("게이트웨이 파라미터 목록", "parameters", ("tc-gateway",)),
    ("어제 서버 경고 보여 줘", "serverErrors", ()),
    # 이름은 다른 유형이지만 이 기능의 대상을 가리킨 말이 있습니다.
    ("게이트웨이가 아까 처리한 그 추적의 구간", "trace", ("tc-gateway",)),
    ("어제 게이트웨이 때문에 그 설비가 멈춘 원인", "investigate", ("tc-gateway",)),
])
def test_the_chosen_intent_is_kept(question: str, intent: str, subjects: tuple[str, ...]) -> None:
    assert {found for found, _ in intents(question, row(question, intent, *subjects))} == {intent}


def test_an_event_code_beside_the_equipment_is_not_a_target() -> None:
    question = "어제 CVD-08에서 POOL_WAIT_EXPIRED 서버 오류 난 거"
    assert intents(question, row(question, "serverErrors", "CVD-08", "POOL_WAIT_EXPIRED")) == [("equipmentLogs", "CVD-08")]


def test_a_code_shaped_name_called_equipment_is_equipment() -> None:
    question = "어제 ETCH_MAIN 설비 서버 경고"
    assert intents(question, row(question, "serverErrors", "ETCH_MAIN")) == [("equipmentLogs", "ETCH_MAIN")]


@pytest.mark.parametrize(("kind", "question"), [(RefKind.REQUEST, "선택한 설비 서버 경고 보여 줘"), (RefKind.HISTORY, "그 설비 서버 경고도 보여 줘"),
                                                 (RefKind.REQUEST, "오늘 서버 경고 있었어?")])
@pytest.mark.parametrize("name", ["CVD-08", "ETCH_MAIN"])
def test_a_target_from_the_screen_or_the_talk_counts_by_its_type(kind: RefKind, question: str, name: str) -> None:
    approved = context(ContextRef("r1", kind, RefTag.TARGET, "EQP", name, None, None, (), (), (), 1))
    assert intents(question, row(question, "serverErrors", name), approved=approved) == [("equipmentLogs", name)]


def test_fitted_rows_become_one_read() -> None:
    question = "P2_LINE 설비들 연결 상태랑 운영 상태 알려 줘"
    need, = graph(question, TC, row(question, "connection", "P2_LINE"), row("운영 상태", "operational", "P2_LINE")).needs
    assert (need.intent, need.target.value) == ("fleet", "P2_LINE")
    assert {"connectionSummary", "stateSummary"} <= {slot.name for slot in need.outputs}


def test_opening_one_of_the_found_traces_is_kept() -> None:
    question = "게이트웨이에서 제일 느린 요청 하나 찾아서 구간별 시간 보여 줘"
    rows = (row(question, "traceSearch", "tc-gateway"), row("구간별 시간", "trace", "tc-gateway"))
    assert [intent for intent, _ in intents(question, *rows)] == ["traceSearch", "trace"]


def test_the_time_of_the_read_before_is_carried_over() -> None:
    question = "CVD-08 마지막 배포 시각 찾고 그때부터 30분 동안의 서버 로그 보여 줘"
    first, second = graph(question, TC, row(question, "deployHistory", "CVD-08"), row("그때부터 30분", "serverLogs", "CVD-08", times=("앞결과",))).needs
    assert (second.intent, second.target.value) == ("equipmentLogs", "CVD-08")
    assert second.period.start.status == SlotStatus.FIXED and second.period.start.dependency.producer == first.id


def logs(*rows: tuple[str, str, str | None, str | None], tool: str = LOGS) -> dict:
    times = [f"2026-12-13T0{index}:00:00Z" for index in range(1, len(rows) + 1)]
    total = [] if tool == LOGS else [{"total": {"count": len(rows), "firstAt": times[0], "lastAt": times[-1]}}]
    return {tool: reply(tool, "CVD-08", *total, *({"occurredAt": f"2026-12-13T0{index}:00:00Z", "service": "tc-gateway", "level": level, "message": message}
                                          | ({"eventCode": code} if code else {}) | ({"exceptionType": failure} if failure else {})
                                          for index, (level, message, code, failure) in enumerate(rows, 1)))}


ROWS = (("WARN", "느린 응답", "POOL_WAIT_LONG", None), ("ERROR", "연결 고갈", "POOL_WAIT_EXPIRED", "PoolException"),
        ("INFO", "처리 끝", None, None), ("ERROR", "형식 틀림", "VALUE_WRONG", "FormatException"))


@pytest.mark.parametrize(("question", "shown", "hidden"), [
    ("어제 CVD-08 관련 서버 경고", ("느린 응답",), ("연결 고갈", "처리 끝", "형식 틀림")),
    ("어제 CVD-08 관련 서버 오류", ("연결 고갈", "형식 틀림"), ("느린 응답", "처리 끝")),
    ("어제 CVD-08에서 POOL_WAIT_EXPIRED 서버 오류 몇 건이야", ("1건(전체 4건)", "이벤트 코드 POOL_WAIT_EXPIRED"), ("느린 응답", "형식 틀림", "처리 끝")),
    ("어제 CVD-08에서 FormatException 난 서버 로그", ("형식 틀림", "예외 이름 FormatException"), ("느린 응답", "연결 고갈", "처리 끝")),
    ("어제 CVD-08 서버 예외 뭐 났어", ("PoolException", "FormatException"), ("0건",)),
])
def test_the_conditions_are_read_for_the_fitted_intent(monkeypatch: pytest.MonkeyPatch, question: str, shown: tuple, hidden: tuple) -> None:
    # 낱말로 찾는 조회가 없을 때 받은 행을 칸의 값으로 거르는 것을 봅니다. 있을 때는 test_sought.py가 봅니다.
    monkeypatch.setattr("test_tc_new_features.TC", unsearched())
    text, _ = ask(monkeypatch, question, logs(*ROWS), row(question, "serverErrors", "CVD-08", times=("T1",)))
    assert all(word in text for word in shown) and not any(word in text for word in hidden), text


@pytest.mark.parametrize(("question", "word", "shown", "hidden"), [
    ("어제 CVD-08 관련 서버 경고", None, ("느린 응답",), ("연결 고갈", "처리 끝", "형식 틀림")),
    ("어제 CVD-08 관련 서버 오류", None, ("연결 고갈", "형식 틀림"), ("느린 응답", "처리 끝")),
    ("어제 CVD-08에서 POOL_WAIT_EXPIRED 서버 오류 몇 건이야", "POOL_WAIT_EXPIRED", ("“POOL_WAIT_EXPIRED” 낱말이 들어간 설비 관련 서버 로그는 모두 1건입니다", "연결 고갈"), ("느린 응답", "형식 틀림", "처리 끝")),
    ("어제 CVD-08에서 FormatException 난 서버 로그", "FormatException", ("“FormatException” 낱말이 들어간", "형식 틀림"), ("느린 응답", "연결 고갈", "처리 끝")),
    ("어제 CVD-08 서버 예외 뭐 났어", None, ("PoolException", "FormatException"), ("0건",)),
])
def test_a_named_code_is_searched_for_the_fitted_intent(monkeypatch: pytest.MonkeyPatch, question: str, word: str | None, shown: tuple, hidden: tuple) -> None:
    found = [item for item in ROWS if word is None or word in item]
    text, _ = ask(monkeypatch, question, logs(*found, tool=SEARCHES["equipmentLogs"] if word else LOGS), row(question, "serverErrors", "CVD-08", times=("T1",)))
    assert all(part in text for part in shown) and not any(part in text for part in hidden), text


def test_a_plain_list_does_not_show_columns_nobody_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 CVD-08 서버 로그"
    text, _ = ask(monkeypatch, question, logs(*ROWS), row(question, "serverLogs", "CVD-08", times=("T1",)))
    assert "처리 끝" in text and "이벤트 코드" not in text and "값 없음" not in text


# 등록 검사

def registered(intent: str, by_target: object):
    raw = yaml.safe_load(Path(CONFIG_ROOT / "tc.yaml").read_text("utf-8"))
    raw["intents"][intent]["byTarget"] = by_target
    return _workflow(json.dumps(raw, ensure_ascii=False).encode(), HostRegistration("", "", "", "", "", 8, "", TC_TOOLS))[0]


def test_a_pair_is_registered() -> None:
    assert registered("connection", {"LINE": "fleet"}).intents["connection"].by_target == {"LINE": "fleet"}


@pytest.mark.parametrize(("intent", "by_target"), [
    ("connection", {"ROOM": "fleet"}), ("connection", {"LINE": "nothing"}), ("connection", {"LINE": "serverLogs"}),
    ("connection", {"SERVICE": "investigateService"}), ("connection", {"EQP": "operational"}), ("connection", {"LINE": ["fleet"]}),
    ("connection", {}), ("connection", ["LINE"]), ("connection", None),
])
def test_a_wrong_pair_is_refused(intent: str, by_target: object) -> None:
    with pytest.raises(ValueError):
        registered(intent, by_target)


def test_the_pairs_are_not_sent_to_the_model() -> None:
    question = "P2_LINE 설비들 연결 상태"
    without = yaml.safe_load(Path(CONFIG_ROOT / "tc.yaml").read_text("utf-8"))
    for item in without["intents"].values():
        item.pop("byTarget", None)
    plain = _workflow(json.dumps(without, ensure_ascii=False).encode(), HostRegistration("", "", "", "", "", 8, "", TC_TOOLS))[0]
    sent = [build_reading(analyze_text(question, rules, SEOUL, REFERENCE), context(), rules, ()) for rules in (TC, plain)]
    assert sent[0] == sent[1]


# 가리키기만 한 말

@pytest.mark.parametrize("question", ["아까 그 코드에서 거기 말이야", "그 서버 로그 말인데요", "저번에 그 연결 상태", "아까 배포 이력 말이야"])
def test_a_phrase_that_only_points_is_asked_back(question: str) -> None:
    assert [intent for intent, _ in intents(question, row(question, CLARIFY))] == [CLARIFY]


@pytest.mark.parametrize(("question", "intent"), [
    ("그 연결 상태 다시 보여 줘", "connection"), ("그 설비 연결 상태", "connection"), ("등록 IP 조회해 주세요", "registration"), ("그 배포 이력 언제 거야?", "deployHistory"),
])
def test_a_phrase_that_asks_is_still_read(question: str, intent: str) -> None:
    assert [found for found, _ in intents(question, row(question, CLARIFY))] == [intent]


# 행의 이름

@pytest.mark.parametrize("question", ["어제 게이트웨이 서버 에러에서 경고 빼고 오류만", "어제 게이트웨이 서버 오류만 몇 건이야"])
def test_the_rows_are_called_error_logs(monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    rows = [{"occurredAt": f"2026-12-13T0{index}:00:00Z", "service": "tc-gateway", "level": level, "message": f"내용 {index}"} | extra
            for index, (level, extra) in enumerate((("ERROR", {"exceptionType": "PoolException"}), ("ERROR", {}), ("WARN", {})), 1)]
    text, _ = ask(monkeypatch, question, {ERRORS: reply(ERRORS, "tc-gateway", *rows)}, row(question, "serverErrors", "tc-gateway", times=("T1",)))
    assert "오류 로그는 2건" in text or "오류 로그 2건" in text
    assert "예외 2건" not in text and "예외는 2건" not in text
