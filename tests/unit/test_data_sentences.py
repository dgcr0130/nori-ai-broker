"""조회 값을 말하는 문장의 검증입니다. 모델이 흔히 쓰는 맞는 문장은 살리고, 어긋난 문장은 버리는지 함께 봅니다."""

import pytest
from answer_cases import DAY, drafted, fact, need, operand

from nori_ai_broker.answer_check import rejection

RUN_IDS = {"r1": "run-a5a8a854c00e", "r2": "run-b1c2d3e4f5a6", "r3": "run-c9d8e7f6a5b4"}
RUN_STATES = {"r1": "CANCELED", "r2": "RUNNING", "r3": "RUNNING"}
RUN_TIMES = {"r1": "2026-12-23T04:46:55Z", "r2": "2026-12-23T03:10:00Z", "r3": "2026-12-23T02:05:00Z"}


def runs():
    return need(operand({"id": fact("실행 ID", RUN_IDS), "state": fact("실행 상태", RUN_STATES),
                         "at": fact("실행 생성 시각", RUN_TIMES, "instant")}, period=DAY)), "어제 EQP-A에서 실행된 워크플로 실행 상태와 생성 시각 알려 줘"


def connection():
    return need(operand({"state": fact("연결 상태", {"a": "C"}, display={"C": "연결됨", "D": "끊김"}),
                         "at": fact("연결 변경 시각", {"a": "2026-12-23T04:46:55Z"}, "instant"),
                         "port": fact("포트", {"a": 5000}, "integer")})), "EQP-A 지금 연결돼 있어?"


def absent():
    return need(operand({"count": fact("장애 건수", 0, "integer", unit="건", summary=True)}, "EMPTY", period=DAY)), "어제 EQP-A 장애 몇 건이야"


def difference():
    sides = [operand({"count": fact("장애 건수", count, "integer", unit="건", summary=True)}, target=target, period=DAY, role=role)
             for count, target, role in ((5, "EQP-A", "COMPARAND"), (3, "EQP-B", "BASELINE"))]
    return need(*sides, operation="DIFFERENCE", comparison=2), "어제 EQP-A와 EQP-B 장애 건수 차이"


def judged(case, text, words):
    item, question = case()
    _, draft = drafted(item, question=question)
    cited = [entry for entry in draft.facts if any(word in entry.text for word in words)]
    assert cited
    return rejection(text, cited, draft.question, draft.facts)


@pytest.mark.parametrize(("case", "text", "words"), [
    (runs, "어제 EQP-A에서는 총 3건이 실행되었습니다.", ["실행 전체"]),
    (runs, "EQP-A에서 어제 생성된 실행은 전체 3건입니다.", ["실행 전체"]),
    (runs, "RUNNING 상태인 실행이 2건, CANCELED 상태인 실행이 1건입니다.", ["RUNNING 2건", "CANCELED 1건"]),
    (runs, "가장 최근에 생성된 실행은 run-a5a8a854c00e로, 상태는 CANCELED입니다.", ["가장 최근("]),
    (runs, "가장 최근 실행은 2026-12-23 13:46:55에 생성된 run-a5a8a854c00e이며 현재 CANCELED 상태입니다.", ["가장 최근("]),
    (connection, "네, EQP-A는 현재 연결되어 있습니다.", ["연결됨"]),
    (connection, "EQP-A는 연결된 상태이며, 2026-12-23 13:46:55에 연결 상태가 변경되었습니다.", ["연결됨"]),
    (connection, "EQP-A의 연결 상태는 연결됨이고 포트는 5000입니다.", ["연결됨"]),
    (absent, "어제 EQP-A에서 발생한 장애는 없습니다.", ["장애 건수"]),
    (absent, "어제 EQP-A의 장애 건수는 0건입니다.", ["장애 건수"]),
    (absent, "어제 EQP-A에서는 장애가 한 건도 없었습니다.", ["장애 건수"]),
    (difference, "EQP-A의 장애가 EQP-B보다 2건 더 많습니다.", ["더"]),
    (difference, "두 설비의 장애 건수 차이는 2건입니다.", ["더"]),
    (difference, "EQP-A는 5건, EQP-B는 3건으로 EQP-A가 2건 더 많습니다.", ["더"]),
    (difference, "EQP-B보다 EQP-A의 장애가 2건 더 많습니다.", ["더"]),
    (difference, "EQP-B의 장애 건수가 EQP-A보다 2건 적습니다.", ["더"]),
])
def test_right_sentence_is_kept(case, text, words) -> None:
    assert judged(case, text, words) is None


@pytest.mark.parametrize(("case", "text", "words"), [
    (runs, "RUNNING 상태인 실행이 1건, CANCELED 상태인 실행이 2건입니다.", ["RUNNING 2건", "CANCELED 1건"]),
    (runs, "어제 실행은 모두 실패했습니다.", ["실행 전체"]),
    (runs, "가장 먼저 생성된 실행은 run-a5a8a854c00e입니다.", ["가장 최근("]),
    (runs, "run-b1c2d3e4f5a6은 CANCELED이고 run-a5a8a854c00e는 RUNNING입니다.", ["실행 ID run-a5a8a854c00e", "실행 ID run-b1c2d3e4f5a6"]),
    (runs, "실행은 전체 3건이며 오늘도 계속 실행 중입니다.", ["실행 전체"]),
    (connection, "EQP-A는 연결되어 있지 않습니다.", ["연결됨"]),
    (connection, "아니요, EQP-A는 연결이 끊겨 있습니다.", ["연결됨"]),
    (connection, "EQP-A는 2026-12-23 13:46:55부터 정상적으로 연결되어 있습니다.", ["연결됨"]),
    (connection, "EQP-A는 연결되어 있으며 통신 문제는 없습니다.", ["연결됨"]),
    (connection, "EQP-A의 연결 상태는 연결됨이고 포트는 5001입니다.", ["연결됨"]),
    (absent, "EQP-B의 장애는 없습니다.", ["장애 건수"]),
    (absent, "어제 EQP-A의 장애는 1건입니다.", ["장애 건수"]),
    (difference, "EQP-A의 장애가 EQP-B보다 2건 적습니다.", ["더"]),
    (difference, "EQP-A는 3건, EQP-B는 5건으로 EQP-A가 2건 더 많습니다.", ["더"]),
    (difference, "EQP-A는 5건, EQP-B는 3건으로 EQP-B가 2건 더 많습니다.", ["더"]),
    (difference, "EQP-A보다 EQP-B의 장애가 2건 더 많습니다.", ["더"]),
    (difference, "EQP-B가 5건으로 EQP-A보다 2건 더 많습니다.", ["더"]),
])
def test_wrong_sentence_is_dropped(case, text, words) -> None:
    assert judged(case, text, words) is not None
