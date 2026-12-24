"""센 요구의 수와 순서를 지키면서 대상·기간·산출물 칸을 채우는지 확인합니다."""

import csv
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from classified import SEOUL, context, graph, only, row
from conftest import workflow

from nori_ai_broker.understanding.needs import ReadNeed
from nori_ai_broker.understanding.types import (
    ContextRef, Dependency, FormatKind, Need, NeedKind, OperationKind, RefKind, RefTag, Selector, SlotStatus, Source,
)


TC = workflow("tc")
COMM = "communications"
_ROOT = Path(__file__).resolve().parents[3]


def corpus(identifier: str) -> str:
    """질문 묶음에서 원문을 읽습니다."""
    if identifier.startswith("NP"):
        with (_ROOT / "tests/fixtures/understanding/sealed_questions.tsv").open(encoding="utf-8", newline="") as source:
            return next(item[1] for item in csv.reader(source, delimiter="\t") if item and item[0] == identifier)
    for path in sorted((_ROOT / "docs/tc-classification-questions").glob("0*.md")):
        found = re.search(rf"^- \*\*{identifier}(?:\*\*)?[^\n]*?\*\*\s*(.+)$", path.read_text(encoding="utf-8"), re.M)
        if found:
            return found[1].strip()
    raise KeyError(identifier)


def period(need: Need) -> tuple[str | None, str | None]:
    """한국 시간으로 적은 기간 경계입니다."""
    first, last = (slot.value and slot.value.astimezone(SEOUL).strftime("%m-%d %H:%M")
                   for slot in (need.period.start, need.period.end))
    return first, last


def slots(needs: tuple[Need, ...]) -> list[tuple[str, str | None, tuple[str | None, str | None], tuple[str, ...]]]:
    return [(need.intent, need.target.value, period(need), tuple(output.name for output in need.outputs)) for need in needs]


NO_PERIOD = (None, None)


def test_number_and_order_of_needs_are_kept() -> None:
    question = "EQP-A1의 등록 IP와 연결 상태를 보여 주고, DLQ 화면은 어디로 들어가는지 알려 줘"
    result = graph(question, TC, row("EQP-A1의 등록 IP", "registration", "EQP-A1"), row("연결 상태를", "connection", "EQP-A1"),
                   row("DLQ 화면은 어디", "howTo"))
    assert [(need.id, need.kind) for need in result.needs] == [
        ("n1", NeedKind.READ), ("n2", NeedKind.READ), ("n3", NeedKind.DOC),
    ]
    assert slots(result.needs)[:2] == [("registration", "EQP-A1", NO_PERIOD, ("ip",)),
                                       ("connection", "EQP-A1", NO_PERIOD, ("connectionState",))]
    assert result.overflow is None


def test_each_target_keeps_the_shared_period() -> None:
    # NP07B: "따로따로"
    question = "HELIX-5와 HELIX-9의 12월 9일 오후 1시부터 3시까지 통신 건수를 따로따로 알려 줘"
    result = graph(question, TC, row(question, COMM, "HELIX-5", "HELIX-9"))
    assert slots(result.needs) == [(COMM, name, ("12-09 13:00", "12-09 15:00"), ("count",)) for name in ("HELIX-5", "HELIX-9")]


def test_each_period_is_one_need() -> None:
    # TC-0836: "한 번, 같은 날 … 한 번"
    question = "CLAMP-A1 통신 건수를 2026년 11월 14일 07시부터 08시까지 한 번, 같은 날 15시부터 16시까지 한 번 따로 집계해 줘"
    result = graph(question, TC, row(question, COMM, "CLAMP-A1", times=("T1", "T2")))
    assert [period(need) for need in result.needs] == [("11-14 07:00", "11-14 08:00"), ("11-14 15:00", "11-14 16:00")]


def test_targets_with_their_own_periods() -> None:
    question = "EQP-A1의 12월 6일 통신 건수와 EQP-A2의 12월 7일 DLQ 항목을 보여 줘"
    result = graph(question, TC, row("EQP-A1의 12월", COMM, "EQP-A1", times=("T1",)),
                   row("EQP-A2의 12월", "dlq", "EQP-A2", times=("T2",)))
    assert slots(result.needs) == [(COMM, "EQP-A1", ("12-06 00:00", "12-07 00:00"), ("count",)),
                                   ("dlq", "EQP-A2", ("12-07 00:00", "12-08 00:00"), ("entries",))]


@pytest.mark.parametrize("times", [(), ("T1",)])
def test_the_only_period_is_used_even_when_the_model_leaves_it_out(times: tuple[str, ...]) -> None:
    question = "2026년 11월 12일 14시부터 15시까지예요. 그 시간의 EQP-A1 통신 건수를 봐 줘"
    result = graph(question, TC, row(question, COMM, "EQP-A1", times=times))
    assert period(result.needs[0]) == ("11-12 14:00", "11-12 15:00")


def test_undecided_period_is_not_filled_in() -> None:
    question = "어제 EQP-A1의 통신 건수를 보여 주고, DLQ도 보고 싶은데 시간대는 아직 안 정했어"
    first, second = graph(question, TC, row("어제 EQP-A1의", COMM, "EQP-A1"), row("DLQ도 보고", "dlq", "EQP-A1")).needs
    assert period(first) == ("12-13 00:00", "12-14 00:00")
    assert second.period.start.status == SlotStatus.UNRESOLVED
    # 한 구절에 적힌 "오늘"은 진행 작업의 것이고 통신 시간대는 정하지 않았습니다(TC-0862).
    question = "EQP-A1의 오늘 현재 작업과 통신 기록이 필요한데 통신을 어느 시간대로 볼지는 아직 안 정했어요"
    _, records = graph(question, TC, row(question, "operational", "EQP-A1"), row(question, COMM, "EQP-A1")).needs
    assert records.intent == COMM and records.period.start.status == SlotStatus.UNRESOLVED


@pytest.mark.parametrize(("question", "second"), [
    ("어제 EQP-A1과 EQP-A2의 통신 건수를 각각 보여 주고, 두 건수의 합계도 알려 줘", "두 건수의"),
    # 서버의 낱말 규칙이 계산으로 알아보지 못하는 말투도 모델이 읽은 대상으로 계산합니다.
    ("어제 EQP-A1과 EQP-A2의 통신 건수를 각각 보여 주고 합계도 알려 줘", "합계도"),
    ("EQP-A1과 EQP-A2의 어제 통신 건수 합계", None),
    ("어제 EQP-A1이랑 EQP-A2가 주고받은 통신 건수를 다 합치면 몇 건이야?", None),
])
def test_registered_calculation_is_one_operation(question: str, second: str | None) -> None:
    rows = (row(question, COMM, "EQP-A1", "EQP-A2", calc="없음" if second else "합계"),
            *((row(second, COMM, "EQP-A1", "EQP-A2", calc="합계"),) if second else ()))
    need, = graph(question, TC, *rows).needs
    assert need.kind == NeedKind.OPERATION and need.operation is not None
    assert need.operation.kind == OperationKind.SUM
    assert [operand.target.value for operand in need.operation.operands] == ["EQP-A1", "EQP-A2"]
    assert {(period(replace(need, period=operand.period)), operand.output.value) for operand in need.operation.operands} == {
        (("12-13 00:00", "12-14 00:00"), "count"),
    }


def test_two_periods_of_one_target_are_compared() -> None:
    question = "EQP-A1의 어제 통신 건수와 오늘 통신 건수를 견주어 줘"
    need, = graph(question, TC, row(question, COMM, "EQP-A1", times=("T1", "T2"), calc="비교")).needs
    assert need.operation is not None and need.operation.kind == OperationKind.COMPARE
    assert [period(replace(need, period=operand.period)) for operand in need.operation.operands] == [
        ("12-13 00:00", "12-14 00:00"), ("12-14 00:00", "12-15 00:00"),
    ]


def test_later_need_uses_the_time_found_by_the_earlier_one() -> None:
    # NP17B
    question = "SPOOL-6의 11월 30일 오후 2시~4시 첫 통신 시각을 찾고, 그 시각부터 20분간 통신 건수를 알려 줘"
    first, second = graph(question, TC, row("SPOOL-6의 11월", COMM, "SPOOL-6", times=("T1",)),
                          row("그 시각부터 20분간", COMM, "SPOOL-6", times=("앞결과",))).needs
    assert period(first) == ("11-30 14:00", "11-30 16:00")
    assert [output.name for output in first.outputs] == ["occurredAt"]
    assert (second.period.start.dependency, second.period.end.dependency) == (
        Dependency("n1", "occurredAt", Selector.EARLIEST, 0), Dependency("n1", "occurredAt", Selector.EARLIEST, 20),
    )


def test_period_between_two_found_times() -> None:
    # TC-0753, NP18B
    question = "2026년 11월 9일 06시부터 08시까지 PICK-A1의 첫 통신 시각과 마지막 통신 시각을 찾고, 두 시각 사이 DLQ를 보여 줘"
    first, second = graph(question, TC, row("2026년 11월 9일", COMM, "PICK-A1", times=("T1",)),
                          row("두 시각 사이 DLQ", "dlq", "PICK-A1", times=("앞결과",))).needs
    assert [slot.value for slot in first.selectors] == [Selector.EARLIEST, Selector.LATEST]
    assert (second.period.start.dependency, second.period.end.dependency) == (
        Dependency("n1", "occurredAt", Selector.EARLIEST, 0), Dependency("n1", "occurredAt", Selector.LATEST, 0),
    )


def test_needs_over_the_limit_are_not_run() -> None:
    # TC-0791
    question = "ETCH-A1의 마지막 연결 상태, 현재 LOT, 등록 IP, 모델 Flow 이름, 데모 실행 상태를 보여 줘"
    rows = tuple(row(text, intent, "ETCH-A1") for text, intent in (
        ("ETCH-A1의 마지막", "connection"), ("현재 LOT", "operational"), ("등록 IP", "registration"),
        ("모델 Flow", "flows"), ("데모 실행", "demoScenario"),
    ))
    result = graph(question, TC, *rows)
    assert result.needs == ()
    assert result.overflow is not None and result.overflow.text(question).startswith("데모 실행")
    question = "ETCH-A1의 마지막 연결 상태, 현재 LOT, 등록 IP, 모델 Flow 이름을 보여 줘"
    assert len(graph(question, TC, *rows[:TC.max_needs]).needs) == TC.max_needs


def test_need_without_a_location_uses_the_previous_one() -> None:
    question = "EQP-A1의 등록 IP와 포트를 보여 줘"
    located = row("EQP-A1의 등록 IP", "registration", "EQP-A1")
    missing = ReadNeed("원문에 없는 구절", None, "connection", ("EQP-A1",))
    text_first, second = _graph_unchecked(question, located, missing)
    assert second.span == text_first.span
    assert second.target.value == "EQP-A1"


def _graph_unchecked(question: str, *rows: ReadNeed) -> tuple[Need, ...]:
    from nori_ai_broker.understanding.graph import build_graph
    from nori_ai_broker.understanding.mentions import analyze_text
    from nori_ai_broker.understanding.needs import settle
    from nori_ai_broker.understanding.reading import choices

    approved = context()
    text = analyze_text(question, TC, approved.zone, approved.reference_time)
    return build_graph(text, approved, settle(text, approved, rows, TC), choices(text, approved), TC).needs


def test_target_named_only_in_the_approved_context() -> None:
    refs = tuple(ContextRef(f"h{order}", RefKind.HISTORY, RefTag.TARGET, "EQP", name, None, None, (), (), (), order)
                 for order, name in enumerate(("EQP-NEW", "EQP-OLD"), 1))
    question = "예전에 본 그 설비의 등록 IP를 보여 줘"
    need, = graph(question, TC, row(question, "registration", "EQP-OLD"), approved=context(*refs)).needs
    assert (need.target.value, need.target.source, need.target.ref) == ("EQP-OLD", Source.HISTORY, "h2")


def test_resumed_need_inherits_its_confirmed_slots() -> None:
    # TC-0694
    start, end = datetime(2026, 11, 12, 5, tzinfo=UTC), datetime(2026, 11, 12, 6, tzinfo=UTC)
    ref = ContextRef("pending", RefKind.HISTORY, RefTag.RESUME, None, "EQP-A1", (start, end), COMM, ("count",), ("outputs",), (), 1)
    question = "앞에서 못 끝낸 통신 조회를 이어서 보여 줘"
    need = only(graph(question, TC, row(question, COMM), approved=context(ref)), COMM)
    assert need.resume.ref == "pending"
    assert (need.target.value, need.target.source) == ("EQP-A1", Source.HISTORY)
    assert (need.period.start.value, need.period.end.value) == (start, end)


def test_format_change_alone_has_no_needs() -> None:
    # TC-0644
    answer = ContextRef("a1", RefKind.HISTORY, RefTag.ANSWER, None, None, None, None, (), (), ("connection",), 1)
    result = graph("방금 답변을 목록으로 다시 정리해 줘", TC, approved=context(answer))
    assert result.needs == ()
    assert result.presentation.pure and result.presentation.kind == FormatKind.LIST


def test_empty_reading_becomes_a_clarification() -> None:
    need, = graph("그거 좀 부탁해", TC).needs
    assert (need.intent, need.kind) == ("CLARIFY", NeedKind.CLARIFY)


def test_period_on_a_feature_without_one_is_kept_as_evidence() -> None:
    question = "어제 EQP-A1의 등록 IP를 보여 줘"
    need, = graph(question, TC, row(question, "registration", "EQP-A1")).needs
    assert need.period.start.status == need.period.end.status == SlotStatus.ABSENT and need.period.start.evidence


# 질문 묶음의 원문에서 요구별 대상·기간을 확인합니다.
@pytest.mark.parametrize(("identifier", "rows", "expected"), [
    ("TC-0763", (("2026년 11월 25일", COMM, ("PACK-ORANGE", "PACK-PEACH"), ("T1",)),
                 ("PACK-ORANGE의 첫 시각", COMM, ("PACK-PEACH",), ("앞결과",))),
     [("PACK-ORANGE", ("11-25 09:00", "11-25 10:00")), ("PACK-PEACH", ("11-25 09:00", "11-25 10:00")), ("PACK-PEACH", NO_PERIOD)]),
    ("TC-0838", (("ETCH-RILL이", COMM, ("ETCH-RILL",), ("T1", "T2")), ("첫 시각의 5분", "dlq", ("ETCH-RILL",), ("앞결과",))),
     [("ETCH-RILL", ("11-20 09:00", "11-20 10:00")), ("ETCH-RILL", ("11-20 11:00", "11-20 12:00")), ("ETCH-RILL", NO_PERIOD)]),
    ("NP06B", (("", "connection", ("ANVIL-01", "ANVIL-02"), ()),), [("ANVIL-01", NO_PERIOD), ("ANVIL-02", NO_PERIOD)]),
])
def test_needs_from_the_question_corpus(
    identifier: str, rows: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...],
    expected: list[tuple[str, tuple[str | None, str | None]]],
) -> None:
    question = corpus(identifier)
    result = graph(question, TC, *(row(text or question, intent, *subjects, times=times) for text, intent, subjects, times in rows))
    assert [(need.target.value, period(need)) for need in result.needs] == expected
    for need in result.needs:
        if period(need) == NO_PERIOD and need.intent != "connection":
            assert need.period.start.dependency is not None and need.period.end.dependency is not None
