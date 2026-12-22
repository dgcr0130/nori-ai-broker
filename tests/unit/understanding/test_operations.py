import csv
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import workflow

from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.operations import build_operations, resolve_operation
from nori_ai_broker.understanding.types import (
    ApprovedContext, Clause, ClauseMood, ContextRef, DecidedBy, Dependency, DistributiveKind, DistributiveTerm, Draft,
    IntentTerm, Mention, MentionType, NonRequest, NonRequestReason, OffsetStatus, OperandRole, OperationKind,
    OperationTerm, Origin, OutputState, OutputTerm, ParseStatus, Payload, PeriodEdge, PeriodKind, PeriodSlots,
    PeriodTerm, RefKind, RefTag, Selector, SlotStatus, SlotValue, Source, Span, TargetKind, TargetTerm, TextAnalysis,
    ValueEdge, ValueTerm,
)


TC = workflow("tc")
START = datetime(2026, 11, 20, 5, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
CONTEXT = ApprovedContext((), ZoneInfo("Asia/Seoul"), START)
COMM = "communications"


def area(question: str, phrase: str, after: int = 0) -> Span:
    start = question.index(phrase, after)
    return Span(start, start + len(phrase))


class Case:
    def __init__(self, question: str, *clauses: str) -> None:
        self.question = question
        self.clauses = tuple(Clause(f"c{i}", area(question, phrase), ClauseMood.REQUEST)
                             for i, phrase in enumerate(clauses or (question,), 1))
        self.mentions: list[Mention] = []

    @property
    def text(self) -> TextAnalysis:
        return TextAnalysis(self.question, self.clauses, tuple(sorted(self.mentions, key=lambda m: m.span)), ())

    def mention(self, phrase: str, kind: MentionType, payload: Payload, after: int = 0) -> str:
        span = area(self.question, phrase, after)
        clause = next(item.id for item in self.clauses if item.span.covers(span))
        identifier = f"m{len(self.mentions) + 1}"
        self.mentions.append(Mention(identifier, kind, span, clause, payload))
        return identifier

    def target(self, phrase: str, after: int = 0) -> str:
        return self.mention(phrase, MentionType.TARGET, TargetTerm(TargetKind.EXPLICIT, "EQP", phrase, None), after)

    def period(self, phrase: str, start: datetime = START, relative_to: str | None = None,
               duration: timedelta = HOUR) -> str:
        return self.mention(phrase, MentionType.PERIOD, PeriodTerm(
            PeriodKind.EXPLICIT, PeriodEdge.WINDOW, ParseStatus.VALUE, start, start + duration, relative_to,
        ))

    def intent(self, phrase: str, intent: str) -> str:
        return self.mention(phrase, MentionType.INTENT, IntentTerm((intent,)))

    def output(self, phrase: str, output: str = "count", after: int = 0) -> str:
        return self.mention(phrase, MentionType.OUTPUT, OutputTerm(((COMM, output),), OutputState.POSITIVE), after)

    def value(self, phrase: str, selector: Selector) -> str:
        return self.mention(phrase, MentionType.VALUE, ValueTerm(
            ((COMM, "occurredAt"),), selector, OffsetStatus.NONE, None, ValueEdge.NONE, False, None,
        ))

    def operation(self, phrase: str, kind: OperationKind, marker: str | None = None) -> str:
        return self.mention(phrase, MentionType.OPERATION, OperationTerm(
            kind, area(self.question, marker) if marker else None,
        ))

    def draft(self, intent: str, anchors: tuple[str, ...], clause: int = 0, identifier: str = "S1") -> Draft:
        home = self.clauses[clause]
        return Draft(identifier, intent, anchors, home.id, home.span, Origin.TERM)


# NP06A, NP07A, NP09B, TC-0240, TC-0244
@pytest.mark.parametrize(("question", "left", "right", "period", "term", "cue", "kind", "marker"), (
    ("ANVIL-01이랑 ANVIL-02 마지막 연결 상태가 서로 같은지 비교해 줘",
     "ANVIL-01", "ANVIL-02", "", "마지막 연결 상태", "비교", OperationKind.COMPARE, ""),
    ("12월 9일 오후 1시부터 3시까지 HELIX-5와 HELIX-9 중 통신 건수가 더 많은 쪽이 어디야?",
     "HELIX-5", "HELIX-9", "12월 9일 오후 1시부터 3시까지", "건수", "더 많은", OperationKind.COMPARE, ""),
    ("ORBIT-A1, ORBIT-A2 두 장비의 11월 28일 통신 건수 합계 좀 내줘",
     "ORBIT-A1", "ORBIT-A2", "11월 28일", "건수", "합계", OperationKind.SUM, ""),
    ("어제 EQP-L755와 EQP-L756의 통신 건수를 합산하되 각 설비 건수도 따로 보여 주실래요?",
     "EQP-L755", "EQP-L756", "어제", "건수", "합산", OperationKind.SUM, "따로"),
    ("설비 EQP-L783과 EQP-L784의 어제 TC 통신 로그에서 수신(RECV) 건수를 각각 보여 주고, 두 건수의 합계도 알려 주실 수 있나요?",
     "EQP-L783", "EQP-L784", "어제", "건수", "합계", OperationKind.SUM, "각각"),
))
def test_operation_values(question: str, left: str, right: str, period: str, term: str, cue: str,
                          kind: OperationKind, marker: str) -> None:
    case = Case(question)
    targets = (case.target(left), case.target(right))
    intent = COMM if period else "connection"
    evidence = case.output(term) if period else case.intent(term, intent)
    periods = (case.period(period),) if period else ()
    x = case.operation(cue, kind)
    marks = (case.mention(marker, MentionType.DISTRIBUTIVE, DistributiveTerm(
        DistributiveKind.EACH if marker == "각각" else DistributiveKind.SEPARATE,
    )),) if marker else ()
    draft = case.draft(intent, (*targets, evidence, *periods, x, *marks))
    (operation,) = build_operations(case.text, TC)
    assert operation.operand_targets == targets
    assert operation.roles == (OperandRole.VALUE, OperandRole.VALUE)
    resolved = resolve_operation(operation, (draft,), case.text, CONTEXT, TC)
    assert tuple(item.target.value for item in resolved.operands) == (left, right)
    assert {item.output for item in resolved.operands} == {
        SlotValue("count" if period else "connectionState", Source.EXPLICIT, SlotStatus.FIXED,
                  DecidedBy.SERVER_UNIQUE, (evidence,), None, None),
    }
    assert {item.period.start.value for item in resolved.operands} == ({START} if period else {None})


def test_coordinated_count_and_sum_across_clauses_share_operands() -> None:
    # TC-0244
    first = "EQP-L783과 EQP-L784의 어제 TC 통신 로그에서 수신(RECV) 건수를 각각 보여 주고"
    second = "두 건수의 합계도 알려 주실 수 있나요?"
    case = Case(f"{first}, {second}", first, second)
    targets = (case.target("EQP-L783"), case.target("EQP-L784"))
    p = case.period("어제")
    o = case.output("건수")
    case.output("건수", after=len(first))
    a = case.mention("각각", MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.EACH))
    case.operation("합계", OperationKind.SUM)
    draft = case.draft(COMM, (*targets, p, o, a))
    (op,) = build_operations(case.text, TC)
    assert op.operand_targets == targets
    result = resolve_operation(op, (draft,), case.text, CONTEXT, TC)
    assert {item.period.start.value for item in result.operands} == {START}


def test_counted_operand_anaphor_binds_only_prior_explicit_targets() -> None:
    first = "화면의 설비와 WASH-BRICK와 WASH-STONE의 통신 건수"
    second = "같은 두 장비의 연결 상태를 비교해 줘"
    case = Case(f"{first}, {second}", first, second)
    case.mention("화면의 설비", MentionType.TARGET, TargetTerm(TargetKind.REQUEST, "EQP", None, None))
    targets = (case.target("WASH-BRICK"), case.target("WASH-STONE"))
    case.mention("같은 두 장비", MentionType.TARGET, TargetTerm(TargetKind.ANAPHOR, "EQP", None, 2))
    case.intent("연결 상태", "connection")
    case.operation("비교", OperationKind.COMPARE)
    (operation,) = build_operations(case.text, TC)
    assert operation.operand_targets == targets


def test_comma_separated_target_fragment_and_operation_limit() -> None:
    # NP09B의 첫 설비가 쉼표 앞의 명사구로 분리될 수 있습니다.
    fragments = ("ORBIT-A1", "ORBIT-A2", "ORBIT-A3", "ORBIT-A4", "ORBIT-A5의 어제 통신 건수 합계")
    case = Case(", ".join(fragments), *fragments)
    targets = tuple(case.target(f"ORBIT-A{i}") for i in range(1, 6))
    case.period("어제")
    case.output("건수")
    case.operation("합계", OperationKind.SUM)
    text = replace(case.text, non_requests=tuple(
        NonRequest(fragment.span, NonRequestReason.BACKGROUND, fragment.id, (target,))
        for fragment, target in zip(case.clauses[:-1], targets[:-1], strict=True)
    ))
    (operation,) = build_operations(text, TC)
    assert operation.operand_targets == targets
    assert operation.overflow


def test_ambiguous_or_unregistered_operation_is_left_for_candidate_analysis() -> None:
    case = Case("A-01과 A-02의 연결 상태와 통신 건수를 비교하고 차이를 알려 주세요")
    case.target("A-01")
    case.target("A-02")
    case.intent("연결 상태", "connection")
    case.output("건수")
    case.operation("비교", OperationKind.COMPARE)
    assert build_operations(case.text, TC) == ()
    case = Case("A-01과 A-02의 등록 포트 차이를 알려 주세요")
    case.target("A-01")
    case.target("A-02")
    case.intent("등록 포트", "registration")
    case.operation("차이", OperationKind.DIFFERENCE)
    assert build_operations(case.text, TC) == ()


# NP08A 및 네 역할 표지
@pytest.mark.parametrize("marker", ("기준으로", "보다", "에 비해", "대비"))
def test_difference_periods_and_roles(marker: str) -> None:
    case = Case(f"QUILL-4 통신 건수 어제 오전 8시부터 10시까지 {marker} 오늘 오전 8시부터 10시까지 몇 건 늘었어?")
    case.target("QUILL-4")
    case.output("건수")
    before = case.period("어제 오전 8시부터 10시까지", START - timedelta(days=1))
    after = case.period("오늘 오전 8시부터 10시까지")
    case.operation("늘었어", OperationKind.DIFFERENCE, marker)
    (operation,) = build_operations(case.text, TC)
    assert operation.operand_periods == (before, after)
    resolved = resolve_operation(operation, (), case.text, CONTEXT, TC)
    assert [(item.role, item.target.value, item.period.start.value) for item in resolved.operands] == [
        (OperandRole.BASELINE, "QUILL-4", START - timedelta(days=1)),
        (OperandRole.COMPARAND, "QUILL-4", START),
    ]


def test_separate_operations_and_counted_target_anaphor() -> None:
    # TC-0767
    first = "07시부터 08시까지 WASH-BRICK와 WASH-STONE의 통신 건수를 각각 보고 합계도 알려 주시고"
    second = "같은 두 장비의 마지막 연결 상태도 비교해 주시겠어요?"
    case = Case(f"{first}, {second}", first, second)
    case.period("07시부터 08시까지")
    targets = (case.target("WASH-BRICK"), case.target("WASH-STONE"))
    case.output("건수")
    case.mention("각각", MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.EACH))
    case.operation("합계", OperationKind.SUM)
    anaphor = case.mention("같은 두 장비", MentionType.TARGET, TargetTerm(TargetKind.ANAPHOR, "EQP", None, 2))
    case.intent("마지막 연결 상태", "connection")
    case.operation("비교", OperationKind.COMPARE)
    operations = build_operations(case.text, TC)
    assert [(item.intent, item.kind, item.operand_targets) for item in operations] == [
        (COMM, OperationKind.SUM, targets), ("connection", OperationKind.COMPARE, targets),
    ]
    altered = replace(case.text, mentions=tuple(
        replace(item, payload=TargetTerm(TargetKind.ANAPHOR, "EQP", None, 3)) if item.id == anaphor else item
        for item in case.text.mentions
    ))
    assert len(build_operations(altered, TC)) == 1


def test_compare_twice_and_period_does_not_leak_to_connection() -> None:
    # TC-0769
    first = "오전 8시부터 오전 9시까지 LABEL-POND의 마지막 발생 시각이 LABEL-LAGOON의 마지막 발생 시각보다 앞섰는지"
    second = "각각 현재 연결 상태도 비교해 주실래요?"
    case = Case(f"{first}, {second}", first, second)
    case.period("오전 8시부터 오전 9시까지")
    case.target("LABEL-POND")
    case.target("LABEL-LAGOON")
    occurrence = "마지막 발생 시각"
    case.output(occurrence, "occurredAt")
    case.output(occurrence, "occurredAt", case.question.index("LABEL-LAGOON"))
    case.value(occurrence, Selector.LATEST)
    case.mention(occurrence, MentionType.VALUE, ValueTerm(
        ((COMM, "occurredAt"),), Selector.LATEST, OffsetStatus.NONE, None, ValueEdge.NONE, False, None,
    ), case.question.index("LABEL-LAGOON"))
    case.operation("앞섰는지", OperationKind.COMPARE, "보다")
    case.mention("각각", MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.EACH))
    case.intent("현재 연결 상태", "connection")
    case.operation("비교", OperationKind.COMPARE)
    timed, connection = build_operations(case.text, TC)
    left = resolve_operation(timed, (), case.text, CONTEXT, TC)
    right = resolve_operation(connection, (), case.text, CONTEXT, TC)
    assert [(item.output.value, item.period.start.value) for item in left.operands] == [("occurredAt", START)] * 2
    assert [(item.output.value, item.period.start.status) for item in right.operands] == [
        ("connectionState", SlotStatus.ABSENT),
    ] * 2


@pytest.mark.parametrize(("reference", "separate_clause"), (
    ("잇달아 생긴 구간", True),
    ("앞에서 구한 구간", True),
    ("그렇게 정한 10분", True),
    ("방금 만든 시간대", False),
    ("앞 단계에서 구한 기간", False),
    ("앞의 기간", False),
))
def test_dependent_comparand_uses_producer_plus_ten_minutes(reference: str, separate_clause: bool) -> None:
    # TC-0784
    first = "14시부터 15시까지 ROLL-COMET에서 확인한 마지막 통신 시각으로 그 뒤 10분 동안 통신 건수를 세고"
    particle = "와" if reference.endswith("시간대") else "과"
    second = f"{reference}{particle} 같은 날 13시부터 13시 10분까지를 기준으로 몇 건 차이였는지 알려 주실래요?"
    clauses = (first, second) if separate_clause else ()
    case = Case(f"{first}, {second}", *clauses)
    p = case.period("14시부터 15시까지")
    t = case.target("ROLL-COMET")
    v = case.value("마지막 통신 시각", Selector.LATEST)
    boundary = case.mention("그 뒤 10분 동안", MentionType.VALUE, ValueTerm(
        (), None, OffsetStatus.MINUTES, 10, ValueEdge.BETWEEN, True, None,
    ))
    count = case.output("건수")
    case.period("같은 날 13시부터 13시 10분까지", START - HOUR, p, timedelta(minutes=10))
    case.output("몇 건")
    case.operation("차이", OperationKind.DIFFERENCE, "기준으로")
    producer = replace(case.draft(COMM, (p, t, v)), span=area(case.question, "마지막 통신 시각"))
    consumer = replace(case.draft(COMM, (t, boundary, count), identifier="S2"),
                       span=area(case.question, "그 뒤 10분 동안 통신 건수를 세고"))
    (op,) = build_operations(case.text, TC)
    result = resolve_operation(op, (producer, consumer), case.text, CONTEXT, TC)
    assert tuple(item.role for item in result.operands) == (OperandRole.BASELINE, OperandRole.COMPARAND)
    by_role = {operand.role: operand for operand in result.operands}
    assert by_role[OperandRole.BASELINE].period.start.value == START - HOUR
    assert by_role[OperandRole.BASELINE].period.end.value == START - HOUR + timedelta(minutes=10)
    assert by_role[OperandRole.COMPARAND].period.start.dependency == Dependency("S1", "occurredAt", Selector.LATEST, 0)
    assert by_role[OperandRole.COMPARAND].period.end.dependency == Dependency("S1", "occurredAt", Selector.LATEST, 10)
    for status, minutes in ((OffsetStatus.MINUTES, 2000), (OffsetStatus.MINUTES, -5), (OffsetStatus.NOT_INTEGER, None)):
        bad = replace(case.text, mentions=tuple(
            replace(item, payload=ValueTerm((), None, status, minutes, ValueEdge.BETWEEN, True, None))
            if item.id == boundary else item for item in case.text.mentions
        ))
        invalid = resolve_operation(op, (producer, consumer), bad, CONTEXT, TC)
        assert invalid.operands[1].period.end.status == SlotStatus.INVALID


def test_held_difference_does_not_assign_roles() -> None:
    # TC-0872
    first = "FAN-ROOK와 FAN-MAGPIE의 2026년 11월 19일 오전 9시부터 10시까지의 통신 건수 차이를 보여 주시고"
    second = "FAN-ROOK의 모델 정의도 알려 주시겠어요?"
    case = Case(f"{first}, {second}", first, second)
    targets = (case.target("FAN-ROOK"), case.target("FAN-MAGPIE"))
    output = case.output("건수")
    start = datetime(2026, 11, 19, tzinfo=timezone.utc)
    period = case.period("2026년 11월 19일 오전 9시부터 10시까지", start)
    case.operation("차이", OperationKind.DIFFERENCE)
    (op,) = build_operations(case.text, TC)
    assert (op.status, op.roles) == (SlotStatus.HELD, ())
    assert op.operand_targets == targets
    resolved = resolve_operation(op, (), case.text, CONTEXT, TC)
    assert resolved.status == SlotStatus.HELD
    assert [item.target.value for item in resolved.operands] == ["FAN-ROOK", "FAN-MAGPIE"]
    for item in resolved.operands:
        assert item.role is None
        assert item.target.source == item.period.start.source == item.period.end.source == Source.EXPLICIT
        assert (item.period.start.value, item.period.end.value) == (start, start + HOUR)
        assert item.period.start.evidence == item.period.end.evidence == (period,)
        assert item.output == SlotValue("count", Source.EXPLICIT, SlotStatus.FIXED,
                                        DecidedBy.SERVER_UNIQUE, (output,), None, None)


@pytest.mark.parametrize("ambiguous", (False, True))
def test_unresolved_operation_output_preserves_other_slots(ambiguous: bool) -> None:
    case = Case("EQP-L755와 EQP-L756의 어제 통신 건수와 마지막 발생 시각을 비교해 주세요")
    case.target("EQP-L755")
    case.target("EQP-L756")
    case.period("어제")
    case.intent("통신", COMM)
    evidence = ()
    if ambiguous:
        evidence = (case.output("건수"), case.output("마지막 발생 시각", "occurredAt"))
        case.value("마지막 발생 시각", Selector.LATEST)
    case.operation("비교", OperationKind.COMPARE)
    (op,) = build_operations(case.text, TC)
    resolved = resolve_operation(op, (), case.text, CONTEXT, TC)
    assert resolved.status == SlotStatus.FIXED
    assert [item.role for item in resolved.operands] == [OperandRole.VALUE, OperandRole.VALUE]
    assert [item.target.value for item in resolved.operands] == ["EQP-L755", "EQP-L756"]
    assert all(item.period.start.value == START for item in resolved.operands)
    assert all(item.output == SlotValue(None, Source.NONE, SlotStatus.UNRESOLVED, None, evidence, None, None)
               for item in resolved.operands)


def test_request_operand_and_window_require_a_unique_approved_reference() -> None:
    # TC-0749
    case = Case("이 화면에서 고른 설비와 STAMP-POLAR의 통신 건수를 화면에 지정한 기간으로 비교해 주세요")
    case.mention("이 화면에서 고른 설비", MentionType.TARGET, TargetTerm(TargetKind.REQUEST, "EQP", None, None))
    case.target("STAMP-POLAR")
    case.output("건수")
    case.mention("화면에 지정한 기간", MentionType.PERIOD, PeriodTerm(
        PeriodKind.REQUEST, PeriodEdge.WINDOW, ParseStatus.VALUE, None, None, None,
    ))
    case.operation("비교", OperationKind.COMPARE)
    refs = (
        ContextRef("r1", RefKind.REQUEST, RefTag.TARGET, "EQP", "STAMP-OTHER", None, None, (), (), (), 0),
        ContextRef("t1", RefKind.REQUEST, RefTag.PERIOD, None, None, (START, START + HOUR), None, (), (), (), 0),
    )
    (op,) = build_operations(case.text, TC)
    found = resolve_operation(op, (), case.text, replace(CONTEXT, refs=refs), TC)
    assert [(item.target.value, item.target.source, item.period.start.ref) for item in found.operands] == [
        ("STAMP-OTHER", Source.REQUEST, "t1"), ("STAMP-POLAR", Source.EXPLICIT, "t1"),
    ]
    missing = resolve_operation(op, (), case.text, CONTEXT, TC)
    assert missing.operands[0].target.status == missing.operands[1].period.start.status == SlotStatus.UNRESOLVED


def test_each_equipment_uses_its_own_period() -> None:
    # TC-0245
    case = Case("EQP-L785의 12월 6일 오전 8시부터 9시까지 통신 건수와 EQP-L786의 12월 7일 오후 8시부터 9시까지 통신 건수를 비교해 주세요")
    case.target("EQP-L785")
    case.target("EQP-L786")
    case.period("12월 6일 오전 8시부터 9시까지", START)
    case.period("12월 7일 오후 8시부터 9시까지", START + timedelta(days=1, hours=12))
    case.output("건수")
    case.output("건수", after=case.question.index("EQP-L786"))
    case.operation("비교", OperationKind.COMPARE)
    (op,) = build_operations(case.text, TC)
    result = resolve_operation(op, (), case.text, CONTEXT, TC)
    assert [item.period.start.value for item in result.operands] == [START, START + timedelta(days=1, hours=12)]


_REPOSITORY = Path(__file__).resolve().parents[3]
_QUESTIONS = _REPOSITORY / "docs/tc-classification-questions"
_SEALED = _REPOSITORY / "tests/fixtures/understanding/sealed_questions.tsv"
_ZONE = ZoneInfo("Asia/Seoul")
_REFERENCE = datetime(2026, 12, 14, 3, tzinfo=timezone.utc)
_CORPUS_CONTEXT = ApprovedContext((), _ZONE, _REFERENCE)


def test_header_sum_resolves_a_registered_output_reference() -> None:
    header = workflow("header")
    first = "설비 DEVICE-A와 DEVICE-B의 어제 통신 로그에서 수신(RECV) 개수를 각각 보여 주고"
    second = "두 개수의 합계도 알려 주실 수 있나요?"
    text = analyze_text(f"{first}, {second}", header, _ZONE, _REFERENCE)
    (operation,) = build_operations(text, header)
    assert operation.intent in header.intents
    assert operation.kind == OperationKind.SUM
    assert operation.kind.value in header.intents[operation.intent].operations
    resolved = resolve_operation(operation, (), text, _CORPUS_CONTEXT, header)
    assert tuple(item.target.value for item in resolved.operands) == ("DEVICE-A", "DEVICE-B")
    assert all(item.output.value == "count" and item.output.value in header.intents[operation.intent].outputs
               for item in resolved.operands)


def test_header_does_not_supply_unregistered_comparison() -> None:
    header = workflow("header")
    text = analyze_text("DEVICE-A와 DEVICE-B의 연결 상태를 비교해 주세요", header, _ZONE, _REFERENCE)
    assert build_operations(text, header) == ()


def _read_question(identifier: str) -> tuple[str, str]:
    if identifier.startswith("NP"):
        with _SEALED.open(encoding="utf-8-sig", newline="") as source:
            return next((row["question"], row["needs"]) for row in csv.DictReader(source, delimiter="\t")
                        if row["id"] == identifier)
    pattern = re.compile(rf"^- \*\*{identifier}\*\* (.+)$", re.MULTILINE)
    for expected in sorted((_QUESTIONS / "expected").glob("0*.tsv")):
        with expected.open(encoding="utf-8-sig", newline="") as source:
            matched = next((row for row in csv.reader(source, delimiter="\t") if row and row[0] == identifier), None)
        if matched is not None:
            markdown = _QUESTIONS / f"{expected.stem}.md"
            found = pattern.search(markdown.read_text(encoding="utf-8"))
            assert found is not None, identifier
            return found[1], matched[1]
    raise KeyError(identifier)


def _analyze_question(identifier: str) -> tuple[TextAnalysis, str]:
    question, expected = _read_question(identifier)
    return analyze_text(question, TC, _ZONE, _REFERENCE), expected


def _corpus_draft(text: TextAnalysis, identifier: str, intent: str, phrase: str) -> Draft:
    span = area(text.question, phrase)
    clause = next(item for item in text.clauses if item.span.covers(span))
    return Draft(identifier, intent, tuple(item.id for item in text.mentions if span.covers(item.span)),
                 clause.id, span, Origin.TERM)


def _local_window(month: int, day: int, start: int = 0, end: int = 24,
                  minutes: int = 0) -> tuple[datetime, datetime]:
    base = datetime(2026, month, day, tzinfo=_ZONE).astimezone(timezone.utc)
    return base + timedelta(hours=start), base + timedelta(hours=end, minutes=minutes)


def _absolute_window(period: PeriodSlots) -> tuple[datetime | None, datetime | None]:
    return period.start.value, period.end.value


type WindowExpectation = tuple[datetime | None, datetime | None] | tuple[Dependency, Dependency]
type OperandExpectation = tuple[str, OperandRole | None, WindowExpectation]
type OperationExpectation = tuple[OperationKind, str, tuple[OperandExpectation, ...]]


def _pair(left: str, right: str, period: WindowExpectation = (None, None),
          role: OperandRole | None = OperandRole.VALUE) -> tuple[OperandExpectation, ...]:
    return ((left, role, period), (right, role, period))


# TC-0240, TC-0244, TC-0767, TC-0769, TC-0784, TC-0872 및 봉인 NP06A·NP07A·NP08A·NP09B
@pytest.mark.parametrize(("identifier", "expected"), (
    ("TC-0240", ((OperationKind.SUM, "count", _pair("EQP-L755", "EQP-L756", _local_window(12, 13))),)),
    ("TC-0244", ((OperationKind.SUM, "count", _pair("EQP-L783", "EQP-L784", _local_window(12, 13))),)),
    ("TC-0767", (
        (OperationKind.SUM, "count", _pair("WASH-BRICK", "WASH-STONE", _local_window(11, 12, 7, 8))),
        (OperationKind.COMPARE, "connectionState", _pair("WASH-BRICK", "WASH-STONE")),
    )),
    ("TC-0769", (
        (OperationKind.COMPARE, "occurredAt", _pair("LABEL-POND", "LABEL-LAGOON", _local_window(11, 20, 8, 9))),
        (OperationKind.COMPARE, "connectionState", _pair("LABEL-POND", "LABEL-LAGOON")),
    )),
    ("TC-0784", ((OperationKind.DIFFERENCE, "count", (
        ("ROLL-COMET", OperandRole.BASELINE, _local_window(11, 20, 13, 13, 10)),
        ("ROLL-COMET", OperandRole.COMPARAND, (
            Dependency("S1", "occurredAt", Selector.LATEST, 0), Dependency("S1", "occurredAt", Selector.LATEST, 10),
        )),
    )),)),
    ("TC-0872", ((OperationKind.DIFFERENCE, "count", _pair("FAN-ROOK", "FAN-MAGPIE", _local_window(11, 19, 9, 10), None)),)),
    ("NP06A", ((OperationKind.COMPARE, "connectionState", _pair("ANVIL-01", "ANVIL-02")),)),
    ("NP07A", ((OperationKind.COMPARE, "count", _pair("HELIX-5", "HELIX-9", _local_window(12, 9, 13, 15))),)),
    ("NP08A", ((OperationKind.DIFFERENCE, "count", (
        ("QUILL-4", OperandRole.BASELINE, _local_window(12, 13, 8, 10)),
        ("QUILL-4", OperandRole.COMPARAND, _local_window(12, 14, 8, 10)),
    )),)),
    ("NP09B", ((OperationKind.SUM, "count", _pair("ORBIT-A1", "ORBIT-A2", _local_window(11, 28))),)),
))
def test_operation_from_question_corpus(identifier: str, expected: tuple[OperationExpectation, ...]) -> None:
    text, record = _analyze_question(identifier)
    drafts = tuple(_corpus_draft(text, f"S{i}", intent, span) for i, (intent, span) in enumerate((
        (COMM, "2026년 11월 20일 14시부터 15시까지 ROLL-COMET에서 확인한 마지막 통신 시각"),
        (COMM, "그 뒤 10분 동안 통신 건수를 세고"),
    ), 1)) if identifier == "TC-0784" else ()
    operations = build_operations(text, TC)
    assert tuple(item.kind for item in operations) == tuple(kind for kind, _, _ in expected), record
    for draft, (_, output, operands) in zip(operations, expected, strict=True):
        result = resolve_operation(draft, drafts, text, _CORPUS_CONTEXT, TC)
        assert result.status == (SlotStatus.HELD if operands[0][1] is None else SlotStatus.FIXED)
        compared = tuple(
            (item.target.value, item.role, (item.period.start.dependency, item.period.end.dependency)
             if item.period.start.dependency is not None else _absolute_window(item.period))
            for item in result.operands
        )
        assert compared == operands, record
        assert {item.output.value for item in result.operands} == {output}, record
        assert {item.output.status for item in result.operands} == {SlotStatus.FIXED}, record
        for item, (_, _, period) in zip(result.operands, operands, strict=True):
            if period == (None, None):
                assert item.period.start.status == item.period.end.status == SlotStatus.ABSENT, record
            else:
                source = Source.DEPENDENCY if isinstance(period[0], Dependency) else Source.EXPLICIT
                assert item.period.start.source == item.period.end.source == source, record


# NP08B, TC-0229, TC-0230, TC-0242의 격조사와 빼기 서술형입니다.
@pytest.mark.parametrize(("phrase", "expected"), (
    ("오늘 통신 건수에서 어제 통신 건수를 뺀 차이를 알려줘", (_local_window(12, 13), _local_window(12, 14))),
    ("어제 통신 건수를 오늘 통신 건수에서 빼면 몇 건인가요?", (_local_window(12, 13), _local_window(12, 14))),
    ("오늘과 어제의 통신 건수 차이를 알려줘", None),
))
def test_subtraction_uses_object_and_source_particles(
    phrase: str, expected: tuple[tuple[datetime, datetime], tuple[datetime, datetime]] | None,
) -> None:
    header = workflow("header")
    text = analyze_text(f"DEVICE-A의 {phrase}", header, _ZONE, _REFERENCE)
    (operation,) = build_operations(text, header)
    result = resolve_operation(operation, (), text, _CORPUS_CONTEXT, header)
    if expected is None:
        assert result.status == SlotStatus.HELD
        assert tuple(item.role for item in result.operands) == (None, None)
    else:
        assert tuple(item.role for item in result.operands) == (OperandRole.BASELINE, OperandRole.COMPARAND)
        assert tuple(_absolute_window(item.period) for item in result.operands) == expected


# TC-0012, TC-0014 및 TC-0228의 비교 근거를 다른 문장으로 확인합니다.
@pytest.mark.parametrize(("question", "targets", "output"), (
    ("EQP-A11과 EQP-A12의 마지막 관측 연결 상태를 비교해 주세요", ("EQP-A11", "EQP-A12"), "connectionState"),
    ("EQP-A11과 EQP-A12 가운데 연결 끊김으로 관측된 곳이 있나요?", ("EQP-A11", "EQP-A12"), "connectionState"),
    ("EQP-A11과 EQP-A12의 연결 상태와 통신 건수를 알려 주세요", (), None),
))
def test_compared_values_require_registered_evidence(
    question: str, targets: tuple[str, ...], output: str | None,
) -> None:
    text = analyze_text(question, TC, _ZONE, _REFERENCE)
    operations = build_operations(text, TC)
    if output is None:
        assert not operations
        return
    (operation,) = operations
    resolved = resolve_operation(operation, (), text, _CORPUS_CONTEXT, TC)
    assert tuple(operand.target.value for operand in resolved.operands) == targets
    assert tuple(operand.output.value for operand in resolved.operands) == (output,) * len(targets)


def test_indirect_larger_question_and_comparison_share_one_operation() -> None:
    # TC-0228의 간접 의문 뒤에 비교 요청이 이어집니다.
    header = workflow("header")
    question = "어제 DEVICE-A와 DEVICE-B의 통신 건수를 보여 주고 어느 쪽이 더 많았는지 비교해 주세요"
    text = analyze_text(question, header, _ZONE, _REFERENCE)
    (operation,) = build_operations(text, header)
    assert operation.kind == OperationKind.COMPARE
    resolved = resolve_operation(operation, (), text, _CORPUS_CONTEXT, header)
    assert tuple(operand.target.value for operand in resolved.operands) == ("DEVICE-A", "DEVICE-B")


def test_compare_keeps_registered_collection_output() -> None:
    # TC-0238, TC-0239의 비교는 한 산출물의 복수 값을 나란히 보여 줍니다.
    header = workflow("header")
    text = analyze_text("어제 DEVICE-A와 DEVICE-B의 통신 내역을 비교해 주세요", header, _ZONE, _REFERENCE)
    (operation,) = build_operations(text, header)
    results = resolve_operation(operation, (), text, _CORPUS_CONTEXT, header)
    assert tuple(operand.output.value for operand in results.operands) == ("communications", "communications")


def test_compare_does_not_select_the_collection_containing_the_requested_value() -> None:
    # TC-0243의 원본 집합과 비교할 시각 산출물을 분리합니다.
    header = workflow("header")
    text = analyze_text("어제 DEVICE-A와 DEVICE-B의 통신 로그에서 최초 발생 시각을 비교해 주세요",
                        header, _ZONE, _REFERENCE)
    (operation,) = build_operations(text, header)
    result = resolve_operation(operation, (), text, _CORPUS_CONTEXT, header)
    assert tuple(operand.output.value for operand in result.operands) == ("occurredAt", "occurredAt")


def test_comparison_does_not_consume_an_output_suffix_as_a_third_target() -> None:
    # TC-0239에서 산출물 구절의 끝에 붙은 조사는 독립 대상의 근거가 아닙니다.
    case = Case("DEVICE-A와 DEVICE-B의 어제 항목 이름을 비교해 주세요")
    targets = (case.target("DEVICE-A"), case.target("DEVICE-B"))
    case.period("어제")
    case.output("항목 이름", "communications")
    case.target("이름을")
    case.operation("비교", OperationKind.COMPARE)
    (operation,) = build_operations(case.text, TC)
    assert operation.operand_targets == targets


# TC-0758의 생산 요청 뒤에 붙는 비교에서 생산 기간과 소비 기간을 구별합니다.
@pytest.mark.parametrize(("selector_phrase", "join", "selector"), (
    ("최초 발생 시각", "찾아", Selector.EARLIEST),
    ("마지막 발생 시각", "구해서", Selector.LATEST),
    ("마지막 발생 시각", "별도로 알려 주고", Selector.LATEST),
))
def test_operation_uses_the_consumer_window_after_a_value_producer(
    selector_phrase: str, join: str, selector: Selector,
) -> None:
    header = workflow("header")
    producer_phrase = f"9시부터 10시까지 DEVICE-A의 {selector_phrase}을 {join}"
    independent = join == "별도로 알려 주고"
    consumer_period = "11시부터 12시까지" if independent else "그 시각부터 10시까지"
    consumer_phrase = f"{consumer_period} DEVICE-A와 DEVICE-B의 통신 건수를 비교해 주세요"
    question = f"{producer_phrase} {consumer_phrase}"
    case = Case(question, producer_phrase, consumer_phrase) if independent else Case(question)
    producer_period = case.period("9시부터 10시까지")
    first_target = case.mention("DEVICE-A", MentionType.TARGET, TargetTerm(TargetKind.EXPLICIT, "resource", "DEVICE-A", None))
    value = case.value(selector_phrase, selector)
    case.output(selector_phrase, "occurredAt")
    if independent:
        case.period(consumer_period, START + 2 * HOUR)
    else:
        case.mention("그 시각부터", MentionType.VALUE, ValueTerm(
            (), None, OffsetStatus.NONE, None, ValueEdge.FROM, True, None,
        ))
        case.mention("10시까지", MentionType.PERIOD, PeriodTerm(
            PeriodKind.EXPLICIT, PeriodEdge.TO, ParseStatus.VALUE, None, START + HOUR, producer_period,
        ), after=len(producer_phrase))
    first_consumer = case.mention("DEVICE-A", MentionType.TARGET,
                                 TargetTerm(TargetKind.EXPLICIT, "resource", "DEVICE-A", None),
                                 after=len(producer_phrase))
    second_consumer = case.mention("DEVICE-B", MentionType.TARGET,
                                  TargetTerm(TargetKind.EXPLICIT, "resource", "DEVICE-B", None))
    case.output("건수")
    case.operation("비교", OperationKind.COMPARE)
    producer = replace(case.draft(COMM, (producer_period, first_target, value)),
                       span=area(question, producer_phrase))
    (draft,) = build_operations(case.text, header)
    assert draft.operand_targets == (first_consumer, second_consumer)
    comparison = resolve_operation(draft, (producer,), case.text, _CORPUS_CONTEXT, header)
    assert draft.intent in header.intents
    assert tuple(operand.output.value for operand in comparison.operands) == ("count", "count")
    for operand in comparison.operands:
        if independent:
            assert _absolute_window(operand.period) == (START + 2 * HOUR, START + 3 * HOUR)
            assert operand.period.start.dependency is None
        else:
            assert operand.period.start.dependency == Dependency("S1", "occurredAt", selector, 0)
            assert operand.period.end.value == START + HOUR


# TC-0773의 공통 대상 지시어와 두 개의 비교 기간입니다.
@pytest.mark.parametrize(("reference", "periods", "approval_count"), (
    ("그 장비에서", "어제 통신 건수와 오늘 통신 건수", 1),
    ("그 설비에서", "그제 통신 건수와 어제 통신 건수", 1),
    ("그 장비에서", "어제 통신 건수와 오늘 통신 건수", 2),
))
def test_period_comparison_resolves_one_shared_approved_target(
    reference: str, periods: str, approval_count: int,
) -> None:
    header = workflow("header")
    text = analyze_text(f"{reference} {periods}를 비교해 주세요", header, _ZONE, _REFERENCE)
    targets = text.of_type(MentionType.TARGET)
    (target,) = targets
    assert isinstance(target.payload, TargetTerm)
    approved = tuple(ContextRef(f"r{i}", RefKind.REQUEST, RefTag.TARGET, target.payload.target_type,
                                f"DEVICE-{i}", None, None, (), (), (), 0) for i in range(approval_count))
    (draft,) = build_operations(text, header)
    assert draft.intent in header.intents
    assert draft.operand_periods == tuple(item.id for item in text.of_type(MentionType.PERIOD))
    result = resolve_operation(draft, (), text, replace(_CORPUS_CONTEXT, refs=approved), header)
    assert tuple(item.output.value for item in result.operands) == ("count", "count")
    assert tuple(item.role for item in result.operands) == (OperandRole.VALUE, OperandRole.VALUE)
    assert result.operands[0].period != result.operands[1].period
    for operand in result.operands:
        if approval_count == 1:
            assert (operand.target.source, operand.target.value) == (Source.REQUEST, "DEVICE-0")
        else:
            assert operand.target.status == SlotStatus.UNRESOLVED
