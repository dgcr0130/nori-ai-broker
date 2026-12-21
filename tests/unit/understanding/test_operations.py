import csv
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from conftest import workflow

from nori_ai_broker.understanding.candidates import analyze
from nori_ai_broker.understanding.convert import to_plan
from nori_ai_broker.understanding.decide import decide
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.operations import (
    apply_overflow, build_operations, distribute, merge_needs, resolve_operation,
)
from nori_ai_broker.understanding.types import (
    KEEP, NONE_OPTION, ApprovedContext, CandidateVerdict, Clause, ClauseMood, Condition, ContextRef, CoverageVerdict, DecidedBy,
    DecisionType, Dependency, DistributiveKind, DistributiveTerm, DocMarker, DocTerm, Draft, Independence,
    IntentTerm, Mention, MentionType, Need, NeedKind, NonRequest, NonRequestReason, OffsetStatus, OperandRole,
    OperationKind, OperationTerm, Origin, OutputSlot, OutputState, OutputTerm, ParseStatus, Payload, PeriodEdge,
    PeriodKind, PeriodSlots, PeriodTerm, RefKind, RefTag, ReferenceKind, ReferenceTerm, Selector, SlotStatus, SlotValue,
    Source, Span, TargetKind, TargetTerm, TextAnalysis, ValueEdge, ValueTerm, Verdict,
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
    distribution = distribute((draft,), (operation,), case.text, {})
    assert distribution.slot == (draft,)
    assert distribution.points == ()


def test_coordinated_count_and_sum_across_clauses_need_no_distribution_choice() -> None:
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
    direct = distribute((draft,), (op,), case.text, {})
    assert direct.points == ()
    assert direct.slot == (draft,)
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
    output = case.output("건수")
    each = case.mention("각각", MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.EACH))
    case.operation("합계", OperationKind.SUM)
    anaphor = case.mention("같은 두 장비", MentionType.TARGET, TargetTerm(TargetKind.ANAPHOR, "EQP", None, 2))
    case.intent("마지막 연결 상태", "connection")
    case.operation("비교", OperationKind.COMPARE)
    operations = build_operations(case.text, TC)
    assert [(item.intent, item.kind, item.operand_targets) for item in operations] == [
        (COMM, OperationKind.SUM, targets), ("connection", OperationKind.COMPARE, targets),
    ]
    draft = case.draft(COMM, (*targets, output, each))
    assert distribute((draft,), operations, case.text, {}).slot == (draft,)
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


# NP06B, NP07B, TC-0763
@pytest.mark.parametrize(("left", "right", "word", "intent"), (
    ("ANVIL-01", "ANVIL-02", "각각", "connection"),
    ("HELIX-5", "HELIX-9", "따로따로", COMM),
    ("PACK-ORANGE", "PACK-PEACH", "각각", COMM),
))
def test_distribution_keeps_one_target_per_draft(left: str, right: str, word: str, intent: str) -> None:
    case = Case(f"{left}와 {right}의 값을 {word} 알려 주세요")
    targets = (case.target(left), case.target(right))
    marker = case.mention(word, MentionType.DISTRIBUTIVE, DistributiveTerm(
        DistributiveKind.EACH if word == "각각" else DistributiveKind.SEPARATE,
    ))
    draft = case.draft(intent, (*targets, marker))
    result = distribute((draft,), (), case.text, {})
    assert [(item.id, item.anchors) for item in result.slot] == [
        ("S1.1", (targets[0], marker)), ("S1.2", (targets[1], marker)),
    ]


def test_single_target_separate_is_not_split() -> None:
    # TC-0764
    case = Case("BOND-LIME의 현재 작업 번호도 따로 보여 주시겠어요?")
    target = case.target("BOND-LIME")
    marker = case.mention("따로", MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.SEPARATE))
    draft = case.draft("operational", (target, marker))
    assert distribute((draft,), (), case.text, {}).slot == (draft,)


@pytest.mark.parametrize("separate_period", (False, True))
def test_selector_distribution_by_period(separate_period: bool) -> None:
    # 같은 기간은 NP18B 및 TC-0753, 서로 다른 기간은 TC-0838입니다.
    second_period = "11시부터 정오까지 " if separate_period else ""
    case = Case(f"ETCH-RILL의 9시부터 10시까지 첫 통신 시각과 {second_period}마지막 통신 시각을 각각 알려 주세요")
    t = case.target("ETCH-RILL")
    p1 = case.period("9시부터 10시까지")
    v1 = case.value("첫 통신 시각", Selector.EARLIEST)
    v2 = case.value("마지막 통신 시각", Selector.LATEST)
    marker = case.mention("각각", MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.EACH))
    p2 = case.period(second_period.strip(), START + 2 * HOUR) if separate_period else None
    draft = case.draft(COMM, (t, p1, v1, v2, marker) if p2 is None else (t, p1, v1, p2, v2, marker))
    result = distribute((draft,), (), case.text, {})
    if p2 is None:
        assert result.slot == (draft,)
    else:
        assert [set(item.anchors) for item in result.slot] == [{t, p1, v1, marker}, {t, p2, v2, marker}]


def test_enumerated_periods_get_distinct_drafts() -> None:
    # TC-0836
    case = Case("CLAMP-MYRTLE 통신 건수를 07시부터 08시까지 한 번, 같은 날 15시부터 16시까지 한 번 따로 집계해 주세요")
    t = case.target("CLAMP-MYRTLE")
    o = case.output("건수")
    p1 = case.period("07시부터 08시까지")
    p2 = case.period("같은 날 15시부터 16시까지", START + 8 * HOUR, p1)
    marker = "한 번, 같은 날 15시부터 16시까지 한 번"
    m = case.mention(marker, MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.ENUMERATION))
    draft = case.draft(COMM, (t, o, p1, p2, m))
    result = distribute((draft,), (), case.text, {})
    assert [set(item.anchors) for item in result.slot] == [{t, o, p1, m}, {t, o, p2, m}]
    # 명시한 두 번의 집계는 두 기간 값이 우연히 같아도 별도로 유지합니다.
    same_period = PeriodSlots(fixed(START), fixed(START + HOUR))
    needs = tuple(replace(need(item.id, item.span.start, COMM, "count", "CLAMP-MYRTLE"),
                          anchors=item.anchors, span=item.span, period=same_period) for item in result.slot)
    assert len(merge_needs(needs, case.text)) == 2


def test_cross_clause_distribution_uses_closed_choices() -> None:
    first = "A-01과 A-02의 연결 상태를 비교해 주세요"
    second = "A-01과 A-02의 연결 상태도 각각 보여 주세요"
    case = Case(f"{first}, {second}", first, second)
    case.target("A-01")
    case.target("A-02")
    case.intent("연결 상태", "connection")
    case.operation("비교", OperationKind.COMPARE)
    targets = (case.target("A-01", len(first)), case.target("A-02", len(first)))
    marker = case.mention("각각", MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.EACH))
    draft = case.draft("connection", (*targets, marker), clause=1)
    ops = build_operations(case.text, TC)
    pending = distribute((draft,), ops, case.text, {})
    (point,) = pending.points
    assert point.type == DecisionType.DISTRIBUTION
    assert point.key == "S1/distribution"
    assert tuple(option.value for option in point.options) == ("OPERAND", "SPLIT", NONE_OPTION)
    for answer in ("OPERAND", NONE_OPTION):
        assert distribute((draft,), ops, case.text, {point.key: (answer,)}).slot == (draft,)
    assert len(distribute((draft,), ops, case.text, {point.key: ("SPLIT",)}).slot) == 2


def fixed[T](value: T) -> SlotValue[T]:
    return SlotValue(value, Source.EXPLICIT, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (), None, None)


def absent[T]() -> SlotValue[T]:
    return SlotValue(None, Source.NONE, SlotStatus.ABSENT, None, (), None, None)


def need(identifier: str, position: int, intent: str, output: str, target: str = "JIG-05") -> Need:
    return Need(identifier, NeedKind.READ, intent, DecidedBy.SERVER_UNIQUE, (identifier,), "c1",
                Span(position, position + 1), Independence.INDEPENDENT, fixed(target),
                PeriodSlots(absent(), absent()), (OutputSlot(output, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE),),
                (), None, (), absent())


# NP21A, NP22A·B, NP23A 및 같은 절의 비등위 대조
@pytest.mark.parametrize(("phrase", "term1", "term2", "intent", "first", "other_intent", "second", "count"), (
    ("등록 IP랑 포트 둘 다", "IP", "포트", "registration", "ip", "registration", "port", 1),
    ("등록 IP 및 포트", "IP", "포트", "registration", "ip", "registration", "port", 1),
    ("등록 IP와 포트", "IP", "포트", "registration", "ip", "registration", "port", 1),
    ("등록 IP 값과 포트", "IP", "포트", "registration", "ip", "registration", "port", 1),
    ("등록 포트 번호와 IP", "포트", "IP", "registration", "port", "registration", "ip", 1),
    ("운영 상태하고 현재 LOT", "운영 상태", "LOT", "operational", "operationalState", "operational", "lotStatus", 1),
    ("운영 상태하고 진행 중인 작업", "운영 상태", "진행 중인 작업",
     "operational", "operationalState", "operational", "activeWorks", 1),
    ("연결 상태랑 등록 포트", "연결 상태", "포트", "connection", "connectionState", "registration", "port", 2),
    ("등록 IP를 먼저 조회한 다음 포트", "IP", "포트", "registration", "ip", "registration", "port", 2),
))
def test_merge_coordinated_outputs(phrase: str, term1: str, term2: str, intent: str, first: str,
                                   other_intent: str, second: str, count: int) -> None:
    case = Case(f"JIG-05 {phrase} 알려줘")
    left = case.mention(term1, MentionType.OUTPUT, OutputTerm(((intent, first),), OutputState.POSITIVE))
    right = case.mention(term2, MentionType.OUTPUT, OutputTerm(((other_intent, second),), OutputState.POSITIVE))
    first_span, second_span = area(case.question, term1), area(case.question, term2)
    needs = (replace(need("S2", second_span.start, other_intent, second), span=second_span, anchors=(right,)),
             replace(need("S1", first_span.start, intent, first), span=first_span, anchors=(left,)))
    result = merge_needs(needs, case.text)
    assert len(result) == count
    assert [item.id for item in result] == [f"n{i}" for i in range(1, count + 1)]
    assert tuple(output.name for item in result for output in item.outputs) == (first, second)


def test_merge_uses_registered_phrase_spans_around_the_conjunction() -> None:
    case = Case("LINE-A 측정 한계 및 공개 예정인 비율을 알려 주세요")
    first_phrase, second_phrase = "측정 한계", "공개 예정인 비율"
    intent = "measurement"
    left = case.mention(first_phrase, MentionType.INTENT, IntentTerm((intent,)))
    right = case.mention(second_phrase, MentionType.INTENT, IntentTerm((intent,)))
    low = case.mention("측정", MentionType.OUTPUT, OutputTerm(((intent, "limit"),), OutputState.POSITIVE))
    rate = case.mention("비율", MentionType.OUTPUT, OutputTerm(((intent, "rate"),), OutputState.POSITIVE))
    first_span = area(case.question, first_phrase)
    second_span = area(case.question, second_phrase)
    first = replace(need("S1", first_span.start, intent, "limit", "LINE-A"), span=first_span, anchors=(left, low))
    second = replace(need("S2", second_span.start, intent, "rate", "LINE-A"), span=second_span, anchors=(right, rate))
    (result,) = merge_needs((first, second), case.text)
    assert tuple(item.name for item in result.outputs) == ("limit", "rate")


@pytest.mark.parametrize("reference", ("첫 번째", "두 번째", "앞의 것", "그 시각", "두 번째를 이어서"))
def test_merge_preserves_prior_occurrences_named_by_later_need(reference: str) -> None:
    # TC-0836의 반복 집계와 NP17B의 후속 참조를 같은 슬롯값으로 대조합니다.
    tail_text = f"{reference}부터 집계해 줘" if reference != "두 번째를 이어서" else f"{reference} 확인해 줘"
    case = Case(f"첫 조회. 다음 조회. {tail_text}", "첫 조회", "다음 조회", tail_text)
    first = replace(need("S1", 0, COMM, "occurredAt"), span=area(case.question, "첫 조회"))
    second = replace(first, id="S2", clause="c2", span=area(case.question, "다음 조회"))
    tail = area(case.question, tail_text)
    consumer = replace(need("S3", tail.start, COMM, "count"), clause="c3", span=tail)
    if reference == "두 번째를 이어서":
        case.mention(reference, MentionType.REFERENCE, ReferenceTerm(ReferenceKind.RESUME, 2, None))
    if reference == "그 시각":
        v = case.mention(reference, MentionType.VALUE, ValueTerm(
            (), None, OffsetStatus.NONE, None, ValueEdge.FROM, True, None,
        ))
        dep = Dependency(second.id, "occurredAt", Selector.EARLIEST, 0)
        start = SlotValue(None, Source.DEPENDENCY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (v,), None, dep)
        consumer = replace(consumer, independence=Independence.CONSUMER, period=PeriodSlots(start, absent()))
    result = merge_needs((consumer, second, first), case.text)
    assert [item.id for item in result] == ["n1", "n2", "n3"]
    assert [item.span for item in result] == [first.span, second.span, consumer.span]


def test_merge_does_not_fold_different_selector_requirements() -> None:
    first = replace(need("S1", 0, COMM, "occurredAt"), selectors=(fixed(Selector.EARLIEST),))
    second = replace(first, id="S2", span=Span(2, 3), selectors=(fixed(Selector.LATEST),))
    assert len(merge_needs((first, second), Case("A B").text)) == 2


@pytest.mark.parametrize("chosen_first", [True, False])
def test_merge_equivalent_resolved_read_outputs_prefers_fixed(chosen_first: bool) -> None:
    first = need("S1", 0, COMM, "count")
    second = replace(first, id="S2", span=Span(2, 3))
    chosen = (OutputSlot("count", SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE),)
    if chosen_first:
        first = replace(first, outputs=chosen)
    else:
        second = replace(second, outputs=chosen)
    (merged,) = merge_needs((first, second), Case("A B").text)
    assert merged.outputs == (OutputSlot("count", SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE),)
    assert merged.span == Span(0, 3)


@pytest.mark.parametrize("status,name,target", [(SlotStatus.UNRESOLVED, "count", "JIG-05"),
                                                (SlotStatus.CHOSEN, "occurredAt", "JIG-05"),
                                                (SlotStatus.CHOSEN, "count", "JIG-06")])
def test_merge_preserves_different_or_unresolved_read_outputs(status, name, target) -> None:
    first = need("S1", 0, COMM, "count")
    second = replace(need("S2", 2, COMM, name, target),
                     outputs=(OutputSlot(name, status, DecidedBy.MODEL_CHOICE),))
    assert len(merge_needs((first, second), Case("A B").text)) == 2


def test_merge_preserves_referenced_producers_and_remaps_all_references() -> None:
    # NP17B의 선행 시각을 별도로 유지하고, 피연산자·조건도 같은 번호로 바꿉니다.
    first = need("P1", 2, COMM, "occurredAt")
    second = replace(first, id="P2", span=Span(4, 5), anchors=("m2",))
    dp1 = Dependency("P1", "occurredAt", Selector.EARLIEST, 0)
    dp2 = replace(dp1, producer="P2", offset_minutes=20)
    start: SlotValue[datetime] = SlotValue(None, Source.DEPENDENCY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (), None, dp1)
    end = replace(start, dependency=dp2)
    case = Case("A-01과 A-02 어제 통신 건수 합계")
    case.target("A-01")
    case.target("A-02")
    case.period("어제")
    case.output("건수")
    case.operation("합계", OperationKind.SUM)
    (op,) = build_operations(case.text, TC)
    operation = resolve_operation(op, (), case.text, CONTEXT, TC)
    operand = replace(operation.operands[0], period=PeriodSlots(start, end),
                      target=replace(fixed("A-01"), dependency=dp1),
                      output=replace(operation.operands[0].output, dependency=dp2))
    consumer = replace(need("S3", 6, COMM, "count"), kind=NeedKind.OPERATION, period=PeriodSlots(start, end),
                       independence=Independence.CONSUMER, operation=replace(operation, operands=(operand, operation.operands[1])),
                       conditions=(Condition("P2", "occurredAt", True, True, SlotStatus.FIXED, ("m9",)),))
    prior = need("S0", 0, "registration", "ip")
    duplicate = replace(prior, id="S4", span=Span(1, 2))
    merged = merge_needs((consumer, first, prior, second, duplicate), case.text)
    assert len(merged) == 4
    last = merged[-1]
    assert last.period.start.dependency == replace(dp1, producer="n2")
    assert last.period.end.dependency == replace(dp2, producer="n3")
    assert last.conditions[0].producer == "n3"
    assert last.operation is not None
    assert last.operation.operands[0].target.dependency == replace(dp1, producer="n2")
    assert last.operation.operands[0].output.dependency == replace(dp2, producer="n3")
    assert last.operation.operands[0].period == last.period


def test_unparsed_periods_never_merge() -> None:
    p: SlotValue[datetime] = SlotValue(None, Source.EXPLICIT, SlotStatus.UNPARSED, None, (), None, None)
    first = replace(need("S1", 0, COMM, "count"), period=PeriodSlots(p, p))
    assert len(merge_needs((first, replace(first, id="S2", span=Span(2, 3))), Case("A B").text)) == 2


def test_merge_does_not_count_boundary_restatement_as_independent() -> None:
    # NP18B에서 소비 경계를 이루는 V의 반복은 세 번째 독립 요구가 아닙니다.
    case = Case("첫 통신 시각, 그 시각부터 DLQ")
    boundary = case.mention("그 시각부터", MentionType.VALUE, ValueTerm(
        (), None, OffsetStatus.NONE, None, ValueEdge.FROM, True, None,
    ))
    producer = replace(need("P1", 0, COMM, "occurredAt"), anchors=("m1", "m2"),
                       selectors=(fixed(Selector.EARLIEST), fixed(Selector.LATEST)))
    restatement = replace(producer, id="P2", anchors=(boundary,), span=Span(2, 3))
    dependency = Dependency(producer.id, "occurredAt", Selector.EARLIEST, 0)
    start: SlotValue[datetime] = SlotValue(None, Source.DEPENDENCY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE,
                                          (boundary,), None, dependency)
    consumer = replace(need("C1", 4, "dlq", "entries"), independence=Independence.CONSUMER,
                       period=PeriodSlots(start, fixed(START + HOUR)))
    result = merge_needs((producer, restatement, consumer), case.text)
    assert [item.intent for item in result] == [COMM, "dlq"]
    assert result[0].selectors == producer.selectors
    assert result[1].period.start.dependency == replace(dependency, producer="n1")


def test_fifth_independent_need_causes_no_calls() -> None:
    # TC-0791
    needs = tuple(need(f"S{i}", i, intent, output, "ETCH-WILLOW")
                  for i, (intent, output) in enumerate((
                      ("connection", "connectionState"), ("operational", "lotStatus"),
                      ("registration", "ip"), ("flows", "workflowName"), ("demoScenario", "runState"),
                  )))
    ignored = replace(needs[0], kind=NeedKind.OUT_OF_SCOPE)
    consumer = replace(needs[0], independence=Independence.CONSUMER)
    assert apply_overflow((ignored, consumer, *needs), 4) == ((), needs[4].span)
    assert apply_overflow(needs, 5) == (needs, None)


_REPOSITORY = Path(__file__).resolve().parents[3]
_QUESTIONS = _REPOSITORY / "docs/tc-classification-questions"
_SEALED = (_REPOSITORY.parent / "_ai-broker-handoff/20261211/acceptance/tc-staged"
           / "sealed-pairs-20261215/questions.tsv")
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
    draft = _corpus_draft(text, "S1", operation.intent, first)
    result = distribute((draft,), (operation,), text, {})
    assert not result.points
    assert result.slot == (draft,)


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
    scopes = drafts or tuple(
        _corpus_draft(text, f"S{i}", item.intent, text.clause(item.clause).span.text(text.question))
        for i, item in enumerate(operations, 1)
    )
    if identifier == "TC-0244":
        scopes = (_corpus_draft(text, "S0", COMM, text.clauses[0].span.text(text.question)), *scopes)
    if identifier == "TC-0872":
        scopes = (*scopes, _corpus_draft(text, "S2", "modelDefinition", "FAN-ROOK의 모델 정의"))
    distribution = distribute(scopes, operations, text, {})
    assert distribution.slot == scopes
    assert distribution.points == ()


type DraftExpectation = tuple[tuple[str, ...], tuple[str, ...], tuple[Selector, ...]]

_OTHER_DRAFT_INPUTS = {
    "TC-0763": ((COMM, "PACK-ORANGE의 첫 시각부터 PACK-PEACH의 첫 시각까지 PACK-PEACH에서 발생한 통신 건수"),),
    "TC-0764": ((COMM, "DIE-LEMON의 2026년 11월 27일 14시부터 15시까지 마지막 통신 시각"),
                ("dlq", "그때부터 15시까지 DLQ 항목")),
    "TC-0838": (("dlq", "첫 시각의 5분 전부터 마지막 시각의 5분 후까지 DLQ에 들어간 항목"),),
    "TC-0753": (("dlq", "두 시각 사이 DLQ"),),
    "NP18B": (("dlq", "맨 처음 통신 시각부터 9시까지 들어온 DLQ 항목"),),
    "NP17B": ((COMM, "그 시각부터 20분간 통신 건수"),),
}


def _draft_signature(draft: Draft, text: TextAnalysis) -> DraftExpectation:
    mentions = tuple(text.mention(anchor) for anchor in draft.anchors)
    return (
        tuple(item.payload.value for item in mentions if isinstance(item.payload, TargetTerm)
              and item.payload.value is not None),
        tuple(item.span.text(text.question) for item in mentions if isinstance(item.payload, PeriodTerm)
              and item.payload.edge == PeriodEdge.WINDOW),
        tuple(item.payload.selector for item in mentions if isinstance(item.payload, ValueTerm)
              and item.payload.edge == ValueEdge.NONE and item.payload.selector is not None),
    )


# TC-0836, TC-0763, TC-0764, TC-0838, TC-0753, NP06B, NP07B, NP18B, NP17B
@pytest.mark.parametrize(("identifier", "intent", "phrase", "expected"), (
    ("TC-0836", COMM, "", (
        (("CLAMP-MYRTLE",), ("2026년 11월 14일 07시부터 08시까지",), ()),
        (("CLAMP-MYRTLE",), ("같은 날 15시부터 16시까지",), ()),
    )),
    ("TC-0763", COMM, "2026년 11월 25일 09시부터 10시까지 PACK-ORANGE와 PACK-PEACH에서 각각 가장 먼저 통신한 시각", (
        (("PACK-ORANGE",), ("2026년 11월 25일 09시부터 10시까지",), (Selector.EARLIEST,)),
        (("PACK-PEACH",), ("2026년 11월 25일 09시부터 10시까지",), (Selector.EARLIEST,)),
    )),
    ("TC-0764", "operational", "BOND-LIME의 현재 작업 번호도 따로", ((("BOND-LIME",), (), ()),)),
    ("TC-0838", COMM, "ETCH-RILL이 2026년 11월 20일 오전 9시부터 10시 사이에 처음 통신한 시각과 오전 11시부터 정오 사이에 마지막으로 통신한 시각을 각각", (
        (("ETCH-RILL",), ("2026년 11월 20일 오전 9시부터 10시 사이",), (Selector.EARLIEST,)),
        (("ETCH-RILL",), ("오전 11시부터 정오 사이",), (Selector.LATEST,)),
    )),
    ("TC-0753", COMM, "2026년 11월 9일 06시부터 08시까지 PICK-HONEY의 첫 통신 시각과 마지막 통신 시각", (
        (("PICK-HONEY",), ("2026년 11월 9일 06시부터 08시까지",), (Selector.EARLIEST, Selector.LATEST)),
    )),
    ("NP06B", "connection", "", ((("ANVIL-01",), (), ()), (("ANVIL-02",), (), ()))),
    ("NP07B", COMM, "", (
        (("HELIX-5",), ("12월 9일 오후 1시부터 3시까지",), ()),
        (("HELIX-9",), ("12월 9일 오후 1시부터 3시까지",), ()),
    )),
    ("NP18B", COMM, "RIVET-2, 12월 1일 아침 6시~9시 구간에서 맨 처음 통신이랑 맨 마지막 통신이 각각", (
        (("RIVET-2",), ("12월 1일 아침 6시~9시",), (Selector.EARLIEST, Selector.LATEST)),
    )),
    ("NP17B", COMM, "SPOOL-6의 11월 30일 오후 2시~4시 첫 통신 시각", (
        (("SPOOL-6",), ("11월 30일 오후 2시~4시",), (Selector.EARLIEST,)),
    )),
))
def test_distribution_from_question_corpus(identifier: str, intent: str, phrase: str,
                                           expected: tuple[DraftExpectation, ...]) -> None:
    text, record = _analyze_question(identifier)
    operations = build_operations(text, TC)
    assert not operations, record
    draft = _corpus_draft(text, "S1", intent, phrase or text.clauses[0].span.text(text.question))
    other_drafts = tuple(_corpus_draft(text, f"S{i}", other_intent, other_phrase)
                         for i, (other_intent, other_phrase) in enumerate(
                             _OTHER_DRAFT_INPUTS.get(identifier, ()), 2,
                         ))
    result = distribute((draft, *other_drafts), operations, text, {})
    assert result.points == ()
    assert tuple(_draft_signature(item, text) for item in result.slot[:len(expected)]) == expected, record
    assert result.slot[len(expected):] == other_drafts, record


# NP21A, NP22A, NP23A
@pytest.mark.parametrize(("identifier", "entries", "expected"), (
    ("NP21A", (("registration", "IP", "ip"), ("registration", "포트", "port")), (("ip", "port"),)),
    ("NP22A", (("operational", "운영 상태", "operationalState"), ("operational", "LOT", "lotStatus")),
     (("operationalState", "lotStatus"),)),
    ("NP23A", (("connection", "연결 상태", "connectionState"), ("registration", "포트", "port")),
     (("connectionState",), ("port",))),
))
def test_merge_from_question_corpus(identifier: str, entries: tuple[tuple[str, str, str], ...],
                                    expected: tuple[tuple[str, ...], ...]) -> None:
    text, record = _analyze_question(identifier)
    target = next(item.payload.value for item in text.mentions if isinstance(item.payload, TargetTerm))
    assert target is not None
    drafts = tuple(_corpus_draft(text, f"S{i}", intent, phrase) for i, (intent, phrase, _) in enumerate(entries, 1))
    operations = build_operations(text, TC)
    assert operations == ()
    resolved = distribute(drafts, operations, text, {})
    assert not resolved.points
    needs = tuple(
        replace(need(draft.id, draft.span.start, draft.intent, output, target), anchors=draft.anchors, span=draft.span)
        for draft, (_, _, output) in zip(resolved.slot, entries, strict=True)
    )
    assert tuple(tuple(output.name for output in item.outputs) for item in merge_needs(needs, text)) == expected, record


def test_overflow_from_question_corpus() -> None:
    # TC-0791
    text, record = _analyze_question("TC-0791")
    items = (("connection", "마지막 연결 상태", "connectionState"), ("operational", "현재 LOT", "lotStatus"),
             ("registration", "등록 IP", "ip"), ("flows", "모델 Flow 이름", "workflowName"),
             ("demoScenario", "데모 실행 상태", "runState"))
    drafts = tuple(_corpus_draft(text, f"S{i}", intent, phrase) for i, (intent, phrase, _) in enumerate(items, 1))
    operations = build_operations(text, TC)
    assert operations == ()
    assert distribute(drafts, operations, text, {}).slot == drafts
    needs = tuple(
        replace(need(draft.id, draft.span.start, draft.intent, output, "ETCH-WILLOW"),
                anchors=draft.anchors, span=draft.span)
        for draft, (_, _, output) in zip(drafts, items, strict=True)
    )
    assert apply_overflow(merge_needs(needs, text), TC.max_needs) == ((), drafts[-1].span), record


# TC-1114와 같은 분할 요청 및 합집합 조회 대조입니다.
@pytest.mark.parametrize(("phrase", "windows", "split"), (
    ("오전 7~8시와 9~10시로 나누어 보여 주세요", ("오전 7~8시", "9~10시"), True),
    ("어제와 오늘로 나눠서 확인해 주세요", ("어제", "오늘"), True),
    ("오전 7~8시와 9~10시를 한꺼번에 보여 주세요", ("오전 7~8시", "9~10시"), False),
))
def test_period_partition_respects_explicit_division_in_header(
    phrase: str, windows: tuple[str, str], split: bool,
) -> None:
    header = workflow("header")
    text = analyze_text(f"DEVICE-A의 통신 건수를 {phrase}", header, _ZONE, _REFERENCE)
    periods = tuple(item.id for item in text.of_type(MentionType.PERIOD) if item.span.text(text.question) in windows)
    assert len(periods) == 2
    operation = build_operations(text, header)
    assert not operation
    term = next(item for item in text.of_type(MentionType.INTENT) if isinstance(item.payload, IntentTerm)
                and COMM in item.payload.intents)
    clause = text.clause(term.clause)
    initial = Draft("S1", COMM, (term.id,), term.clause, clause.span, Origin.TERM)
    outcome = distribute((initial,), operation, text, {})
    assert not outcome.points
    if not split:
        assert outcome.slot == (initial,)
        return
    assert [item.id for item in outcome.slot] == ["S1.1", "S1.2"]
    assert [tuple(anchor for anchor in item.anchors if anchor in periods) for item in outcome.slot] == [
        (periods[0],), (periods[1],),
    ]
    assert all(item.intent in header.intents for item in outcome.slot)


def test_partition_keeps_each_unparsed_period_in_the_plan() -> None:
    # TC-1114
    question, record = _read_question("TC-1114")
    analysis = analyze(question, TC, _CORPUS_CONTEXT, frozenset(DecisionType))
    (outside,) = analysis.uncovered
    verdict = Verdict(
        tuple(CandidateVerdict(item.draft.id, KEEP) for item in analysis.candidates),
        (CoverageVerdict(outside.id, "OUT_OF_SCOPE", ()),), (), (),
    )
    graph = decide(analysis, verdict, TC)
    plan = to_plan(graph, analysis.text, TC, {}, {}, {}, UUID(int=0), {})
    assert [item.intent for item in graph.needs] == [COMM, COMM, "OUT_OF_SCOPE"], record
    left, right = graph.needs[:2]
    assert [need.period.start.evidence for need in (left, right)] == [
        (analysis.text.of_type(MentionType.PERIOD)[index].id,) for index in range(2)
    ]
    assert [item["inputs"][0]["error"] for item in plan["requirements"][:2]] == [
        "TIME_WINDOW_REQUIRED", "TIME_WINDOW_REQUIRED",
    ]
    assert [item["inputs"][0]["target"] for item in plan["requirements"][:2]] == ["CVD_063", "CVD_063"]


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


# TC-0819, TC-0827의 후속 분배에 필요한 개수 일치입니다.
@pytest.mark.parametrize(("reference", "prior_count", "expected"), (
    ("두 장비", 2, ("DEVICE-A", "DEVICE-B")),
    ("두 설비", 2, ("DEVICE-A", "DEVICE-B")),
    ("두 설비", 3, ()),
))
def test_distribution_resolves_exact_counted_reference(
    reference: str, prior_count: int, expected: tuple[str, ...],
) -> None:
    case = Case(f"DEVICE-A와 DEVICE-B{'와 DEVICE-C' if prior_count == 3 else ''}의 결과를 조회해 줘. "
                f"{reference}의 건수를 각각 알려 줘",
                f"DEVICE-A와 DEVICE-B{'와 DEVICE-C' if prior_count == 3 else ''}의 결과를 조회해 줘",
                f"{reference}의 건수를 각각 알려 줘")
    targets = tuple(case.mention(name, MentionType.TARGET, TargetTerm(TargetKind.EXPLICIT, "resource", name, None))
                    for name in ("DEVICE-A", "DEVICE-B", "DEVICE-C")[:prior_count])
    output = case.output("건수")
    each = case.mention("각각", MentionType.DISTRIBUTIVE, DistributiveTerm(DistributiveKind.EACH))
    draft = case.draft(COMM, (output, each), 1)
    result = distribute((draft,), build_operations(case.text, workflow("header")), case.text, {})
    if expected:
        assert tuple(part.anchors[-1] for part in result.slot) == targets
        assert all(part.clause == draft.clause and draft.span.covers(part.span) for part in result.slot)
    else:
        assert result.slot == (draft,)


# TC-0792·TC-0794의 오류 슬롯 요구와, 업무 슬롯 없는 확인 및 소비 요구 대조입니다.
@pytest.mark.parametrize(("slot_error", "independence", "counts"), (
    ("target", Independence.INDEPENDENT, True),
    ("period", Independence.INDEPENDENT, True),
    ("target", Independence.CONSUMER, False),
    (None, Independence.INDEPENDENT, False),
))
def test_overflow_counts_a_grounded_clarification_only_when_independent(
    slot_error: str | None, independence: Independence, counts: bool,
) -> None:
    header = workflow("header")
    ordinary = tuple(need(f"S{i}", i, COMM, "count", f"DEVICE-{i}") for i in range(4))
    target = SlotValue(None, Source.EXPLICIT, SlotStatus.INVALID, DecidedBy.SERVER_UNIQUE, ("m1",), None, None)
    period = SlotValue(None, Source.EXPLICIT, SlotStatus.INVALID, DecidedBy.SERVER_UNIQUE, ("m2",), None, None)
    clarification = replace(need("S5", 5, NeedKind.CLARIFY, "count"), kind=NeedKind.CLARIFY,
                            independence=independence, outputs=(), target=target if slot_error == "target" else absent(),
                            period=PeriodSlots(period if slot_error == "period" else absent(), absent()))
    all_needs = (*ordinary, clarification)
    assert apply_overflow(all_needs, header.max_needs) == (((), clarification.span) if counts else (all_needs, None))


# TC-0730의 같은 의도에 속하는 문서 주제를 구별합니다.
@pytest.mark.parametrize(("left", "right", "size"), (
    ("조회 화면을 여는 법", "기록을 지우는 법", 2),
    ("기록을 내려받는 절차", "화면에서 항목을 고르는 절차", 2),
    ("조회 화면을 여는 법", "조회  화면을 여는 법", 1),
))
def test_document_merge_requires_the_same_topic(left: str, right: str, size: int) -> None:
    question = f"{left}. {right}"
    source = Case(question, left, right)
    docs = tuple(replace(need(f"S{i}", i, "howTo", "instructions"), kind=NeedKind.DOC,
                         span=clause.span, clause=clause.id, target=absent())
                 for i, clause in enumerate(source.clauses, 1))
    assert len(merge_needs(docs, source.text)) == size


# TC-0637의 등위 문서 논항은 하나의 질문을 구성합니다.
@pytest.mark.parametrize(("left", "size"), (("기록 목록", 1), ("기록 목록 사용법", 2)))
def test_doc_topic_keeps_coordinated_nouns_with_one_document_marker(left: str, size: int) -> None:
    right = "상세 화면에서 무엇을 볼 수 있는지 알려 주세요"
    question = f"{left}과 {right}"
    case = Case(question)
    first = case.intent("기록 목록", COMM)
    second = case.intent("무엇을 볼 수", "explain")
    if size == 2:
        case.mention("사용법", MentionType.DOC, DocTerm(DocMarker.HOW))
    docs = tuple(replace(need(f"S{i}", i, "explain", "guidance"), kind=NeedKind.DOC, clause="c1",
                         span=area(question, phrase), anchors=(anchor,), target=absent())
                 for i, (phrase, anchor) in enumerate(((left, first), (right, second)), 1))
    result = merge_needs(docs, case.text)
    assert len(result) == size
    if size == 1:
        assert result[0].span.text(question) == question


# TC-0628의 조회 방법과 실제 상태 질문을 구별합니다.
@pytest.mark.parametrize(("predicate", "kinds"), (
    ("표시돼 있나요", (NeedKind.DOC, NeedKind.READ)),
    ("남아 있습니까", (NeedKind.DOC, NeedKind.READ)),
    ("표시돼 있어야 하나요", (NeedKind.DOC, NeedKind.READ, NeedKind.DOC)),
    ("조회하는지 설명해 주세요", (NeedKind.DOC, NeedKind.READ, NeedKind.DOC)),
))
def test_doc_merge_distinguishes_a_method_from_a_concrete_state_question(
    predicate: str, kinds: tuple[NeedKind, ...],
) -> None:
    first = "화면에서 항목 값을 어디서 보는지 알려 주고"
    second = f"DEVICE-A의 항목 값은 지금 어떻게 {predicate}"
    case = Case(f"{first}, {second}?", first, second)
    how_to = case.intent("어디서 보는지", "howTo")
    target = case.target("DEVICE-A")
    read_intent = case.intent("항목 값은", COMM)
    ambiguous = case.intent("지금 어떻게", "howTo")
    case.mention("어떻게", MentionType.DOC, DocTerm(DocMarker.HOW))
    if "설명" in second:
        case.mention("설명", MentionType.DOC, DocTerm(DocMarker.EXPLAIN))
    first_span, second_span = (clause.span for clause in case.clauses)
    guide = replace(need("S1", 0, "howTo", "guidance"), kind=NeedKind.DOC, anchors=(how_to,),
                    span=first_span, target=absent())
    read = replace(need("S2", 1, COMM, "count"), anchors=(read_intent,), clause="c2", span=second_span,
                   target=replace(fixed("DEVICE-A"), evidence=(target,)))
    second_doc = replace(guide, id="S3", anchors=(ambiguous,), clause="c2", span=second_span)

    merged = merge_needs((guide, read, second_doc), case.text)
    assert tuple(item.kind for item in merged) == kinds
    assert merged[0].span == first_span
    assert merged[1].span == second_span
    assert merge_needs((guide, second_doc), case.text)[1].span == second_span


def test_header_reads_still_merge_across_different_request_phrases() -> None:
    header = workflow("header")
    question = "DEVICE-A의 통신 건수를 보여 주세요. DEVICE-A의 통신 건수를 다시 알려 주세요."
    source = analyze_text(question, header, _ZONE, _REFERENCE)
    assert len(source.clauses) == 2
    reads = tuple(replace(need(f"S{i}", i, COMM, "count", "DEVICE-A"),
                          span=clause.span, clause=clause.id)
                  for i, clause in enumerate(source.clauses, 1))
    (merged,) = merge_needs(reads, source)
    assert merged.intent in header.intents
    assert tuple(output.name for output in merged.outputs) == ("count",)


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
