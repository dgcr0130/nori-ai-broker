"""모델이 적은 요구를 서버가 정리하고 세는 규칙을 확인합니다."""

import pytest
from classified import row
from conftest import workflow

from nori_ai_broker.understanding.needs import CountedNeed, ReadNeed, locate, settle
from nori_ai_broker.understanding.types import OperationKind


TC = workflow("tc")
COMM = "communications"


def counted(question: str, *rows: ReadNeed, system: str = "tc") -> list[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    return [(need.intent, need.subjects, need.times) for need in settle(question, rows, workflow(system))]


def located(question: str, *requests: str) -> list[str | None]:
    return [item.span and item.span.text(question)
            for item in locate(question, tuple(ReadNeed(text, None, COMM, ()) for text in requests))]


def test_request_runs_until_the_next_one_starts() -> None:
    question = "EQP-A1의 등록 IP, 현재 LOT를 보여 주고 DLQ 화면은 어디인지 알려 줘"
    assert located(question, "EQP-A1의 등록 IP", "현재 LOT", "DLQ 화면은 어디인지 알려 줘") == [
        "EQP-A1의 등록 IP", "현재 LOT를 보여 주고", "DLQ 화면은 어디인지 알려 줘",
    ]


@pytest.mark.parametrize("request_text", [
    "2026 년 11 월 4 일 DLQ 항목",  # 모델이 숫자 뒤를 띄어 적은 실제 답(TC-0691)
    "2026년 11월 4일 DLQ 목록을 알려 달라는 말",  # 뒷부분을 바꿔 적어도 앞부분으로 찾습니다
])
def test_location_ignores_spacing_and_a_changed_tail(request_text: str) -> None:
    question = "EQP-A1의 등록 IP와 2026년 11월 4일 DLQ 항목을 보여 줘"
    assert located(question, "EQP-A1의 등록 IP", request_text)[1] == "2026년 11월 4일 DLQ 항목을 보여 줘"


def test_unknown_request_has_no_location() -> None:
    assert located("EQP-A1의 등록 IP를 보여 줘", "없는 문장입니다") == [None]


def test_same_name_is_found_at_the_start_of_the_next_clause() -> None:
    question = "DIE-A1의 현재 LOT를 보고, DLQ가 DIE-A1에 있으면 알려 주고, DIE-A1의 등록 포트도 보여 줘"
    assert located(question, "DIE-A1의 현재", "DLQ가", "DIE-A1")[2] == "DIE-A1의 등록 포트도 보여 줘"


def test_one_phrase_may_hold_two_features() -> None:
    question = "EQP-A1의 연결 상태와 현재 LOT"
    assert located(question, question, question) == [question, question]


@pytest.mark.parametrize(("question", "answer", "expected"), [
    # 대상이 있는 '범위 밖'에 등록 기능 낱말이 있으면 그 조회입니다.
    ("EQP-A1의 등록 포트가 뭐야?", row("EQP-A1의 등록 포트", "OUT_OF_SCOPE", "EQP-A1"), [("registration", ("EQP-A1",), ())]),
    ("그 설비 연결 상태 좀", row("그 설비 연결 상태", "CLARIFY"), [("connection", (), ())]),
    # 기능 낱말이 배경으로만 쓰였으면 되돌리지 않습니다.
    ("연결 상태와 상관없이 봐 줘", row("연결 상태와 상관없이", "CLARIFY"), [("CLARIFY", (), ())]),
    ("그거 해 줘", row("그거 해 줘", "CLARIFY"), [("CLARIFY", (), ())]),
    # 하지 말라는 말은 실행 요청이 아닙니다(TC-1149).
    ("설정은 바꾸지 말아 주세요", row("설정은 바꾸지", "UNSUPPORTED"), []),
    ("설정을 바꿔 주세요", row("설정을 바꿔", "UNSUPPORTED"), [("UNSUPPORTED", (), ())]),
    # 앞의 행동만 하지 말라고 한 요청은 그대로 실행 요청입니다(TC-1058).
    ("배치를 검토하지 말고 지금 저장해 줘", row("배치를 검토하지", "UNSUPPORTED"), [("UNSUPPORTED", (), ())]),
    ("어제까지 마지막으로 배포한 모델을 되돌려 줘", row("어제까지 마지막으로", "UNSUPPORTED"), [("UNSUPPORTED", (), ())]),
])
def test_misread_feature_is_restored(question: str, answer: ReadNeed,
                                     expected: list[tuple[str, tuple[str, ...], tuple[str, ...]]]) -> None:
    assert counted(question, answer) == expected


def test_feature_left_out_of_a_phrase_is_added() -> None:
    question = "EQP-A1의 연결 상태와 현재 LOT를 보여 줘"
    assert counted(question, row(question, "connection", "EQP-A1")) == [
        ("connection", ("EQP-A1",), ()), ("operational", ("EQP-A1",), ()),
    ]
    # "상관없이" 앞의 기능은 요청이 아닙니다(TC-0775).
    question = "EQP-A1의 연결 상태와 상관없이 현재 LOT를 보여 줘"
    assert counted(question, row(question, "operational", "EQP-A1")) == [("operational", ("EQP-A1",), ())]


def test_each_target_and_period_is_one_need() -> None:
    question = "EQP-A1과 EQP-A2의 통신 건수를 어제와 오늘 따로 보여 줘"
    assert counted(question, row(question, COMM, "EQP-A1", "EQP-A2", times=("T1", "T2"))) == [
        (COMM, ("EQP-A1",), ("T1",)), (COMM, ("EQP-A1",), ("T2",)),
        (COMM, ("EQP-A2",), ("T1",)), (COMM, ("EQP-A2",), ("T2",)),
    ]


def test_same_target_and_period_is_counted_once() -> None:
    question = "EQP-A1의 어제 통신 건수를 보여 주고 마지막 통신 시각도 알려 줘"
    rows = (row("EQP-A1의 어제", COMM, "EQP-A1"), row("마지막 통신 시각", COMM, "EQP-A1"))
    assert counted(question, *rows) == [(COMM, ("EQP-A1",), ())]


def test_period_is_ignored_for_features_without_one() -> None:
    question = "어제와 오늘 EQP-A1의 연결 상태"
    assert counted(question, row(question, "connection", "EQP-A1", times=("T1", "T2"))) == [("connection", ("EQP-A1",), ())]


def test_period_from_an_earlier_result_replaces_the_named_one() -> None:
    question = "어제 EQP-A1의 마지막 통신 시각을 찾고 그때부터 DLQ를 보여 줘"
    rows = (row("어제 EQP-A1의", COMM, "EQP-A1", times=("T1",)), row("그때부터 DLQ", "dlq", "EQP-A1", times=("T1", "앞결과")))
    assert counted(question, *rows) == [(COMM, ("EQP-A1",), ("T1",)), ("dlq", ("EQP-A1",), ("앞결과",))]


def settled(question: str, *rows: ReadNeed) -> tuple[CountedNeed, ...]:
    return settle(question, rows, TC)


@pytest.mark.parametrize(("calc", "kind"), [("비교", OperationKind.COMPARE), ("합계", OperationKind.SUM),
                                             ("차이", OperationKind.DIFFERENCE)])
def test_registered_calculation_is_one_need_with_its_operands(calc: str, kind: OperationKind) -> None:
    question = f"EQP-A1과 EQP-A2의 어제 통신 건수를 {calc}해 줘"
    need, = settled(question, row(question, COMM, "EQP-A1", "EQP-A2", calc=calc))
    assert need.source.calculation == kind
    assert need.operands == {("EQP-A1", None), ("EQP-A2", None)}


def test_calculation_absorbs_the_values_it_uses() -> None:
    # TC-0244: 각 건수와 그 합계는 요구 하나입니다.
    question = "EQP-A1과 EQP-A2의 어제 통신 건수를 각각 보여 주고 합계도 알려 줘"
    rows = (row("EQP-A1과 EQP-A2의", COMM, "EQP-A1", "EQP-A2"), row("합계도 알려 줘", COMM, "EQP-A1", "EQP-A2", calc="합계"))
    need, = settled(question, *rows)
    assert need.operands == {("EQP-A1", None), ("EQP-A2", None)}
    # 계산이 먼저 적히고 각 값이 뒤에 다시 적혀도 하나입니다.
    assert len(settled(question, *reversed(rows))) == 1


def test_difference_from_a_new_period_keeps_the_earlier_needs() -> None:
    # TC-0784: 앞 결과 뒤 10분의 건수와, 아직 읽지 않은 기준 구간의 차이입니다.
    question = "어제 EQP-A1의 마지막 통신 시각을 찾고 그 뒤 10분 통신 건수를 세고 13시부터 10분과 몇 건 차이인지 알려 줘"
    rows = (row("어제 EQP-A1의", COMM, "EQP-A1", times=("T1",)), row("그 뒤 10분", COMM, "EQP-A1", times=("앞결과",)),
            row("13시부터 10분과", COMM, "EQP-A1", times=("T2",), calc="차이"))
    needs = settled(question, *rows)
    assert [need.times for need in needs] == [("T1",), ("앞결과",), ("T2",)]
    assert [bool(need.operands) for need in needs] == [False, False, True]


def test_calculation_between_different_units_is_out_of_scope() -> None:
    # TC-0237: 시각에서 건수를 뺄 수 없습니다.
    question = "어제 EQP-A1의 마지막 통신 시각과 EQP-A2의 통신 건수를 보여 주고 두 값을 빼 줘"
    rows = (row("어제 EQP-A1의", COMM, "EQP-A1"), row("EQP-A2의 통신 건수", COMM, "EQP-A2"),
            row("두 값을 빼 줘", COMM, "EQP-A1", "EQP-A2", calc="차이"))
    assert counted(question, *rows) == [(COMM, ("EQP-A1",), ()), (COMM, ("EQP-A2",), ()), ("OUT_OF_SCOPE", (), ())]


@pytest.mark.parametrize("calc", ["합계", "차이"])
def test_unregistered_calculation_is_out_of_scope(calc: str) -> None:
    question = f"EQP-A1과 EQP-A2의 등록 포트 {calc}를 구해 줘"
    assert counted(question, row(question, "registration", "EQP-A1", "EQP-A2", calc=calc)) == [("OUT_OF_SCOPE", (), ())]


def test_unregistered_comparison_reads_each_value() -> None:
    question = "EQP-A1과 EQP-A2의 등록 포트를 비교해 줘"
    assert counted(question, row(question, "registration", "EQP-A1", "EQP-A2", calc="비교")) == [
        ("registration", ("EQP-A1",), ()), ("registration", ("EQP-A2",), ()),
    ]
    # 다른 시스템은 그 시스템에 등록된 계산만 씁니다.
    question = "DEVICE-A와 DEVICE-B의 어제 통신 건수를 비교해 줘"
    assert counted(question, row(question, COMM, "DEVICE-A", "DEVICE-B", calc="비교"), system="header") == [
        (COMM, ("DEVICE-A", "DEVICE-B"), ()),
    ]


@pytest.mark.parametrize("intent", ["OUT_OF_SCOPE", "UNSUPPORTED"])
def test_consecutive_refusals_are_one_need(intent: str) -> None:
    question = "가계부에 식비를 더하고 달력에 일정을 넣어 줘"
    need, = settled(question, row("가계부에 식비를", intent), row("달력에 일정을", intent))
    assert need.intent == intent
    assert need.source.span is not None and need.source.span.text(question) == question
    # 사이에 다른 요구가 있으면 각각 답합니다.
    question = "가계부에 식비를 더하고 EQP-A1의 등록 IP를 보여 준 뒤 달력에 일정을 넣어 줘"
    rows = (row("가계부에 식비를", intent), row("EQP-A1의 등록", "registration", "EQP-A1"), row("달력에 일정을", intent))
    assert [need.intent for need in settled(question, *rows)] == [intent, "registration", intent]


def test_documents_with_different_topics_stay_separate() -> None:
    # TC-0730, TC-0821
    question = "DLQ 화면을 여는 방법과 배포를 되돌리는 방법을 알려 줘"
    rows = (row("DLQ 화면을 여는", "howTo"), row("배포를 되돌리는", "howTo"))
    assert [need.intent for need in settled(question, *rows)] == ["howTo", "howTo"]
