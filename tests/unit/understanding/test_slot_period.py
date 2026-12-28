import csv
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from classified import graph, only, row
from conftest import workflow

from nori_ai_broker.registration import ConditionRule, WorkflowRegistration
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.needs import ReadNeed
from nori_ai_broker.understanding.slot_period import (
    resolve_conditions, resolve_period, resolve_selectors, window_valid,
)
from nori_ai_broker.understanding.types import (
    ApprovedContext, Clause, ClauseMood, Condition, ConditionTerm, ContextRef,
    DecidedBy, Dependency, DistributiveKind, DistributiveTerm, Draft, Mention,
    MentionType, Need, OffsetStatus, Origin, OutputState, OutputTerm, ParseStatus, Payload, PeriodEdge, PeriodKind,
    PeriodSlots, PeriodTerm,
    RefKind, RefTag, Selector, SlotStatus, Source, Span, TargetKind, TargetTerm, TextAnalysis,
    ValueEdge, ValueTerm,
)


TC = workflow("tc")
ZONE = ZoneInfo("Asia/Seoul")
COMM = (("communications", "occurredAt"),)


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=ZONE).astimezone(ZoneInfo("UTC"))


def area(question: str, excerpt: str, after: int = 0) -> Span:
    start = question.index(excerpt, after)
    return Span(start, start + len(excerpt))


class Case:
    def __init__(self, question: str, *clauses: str) -> None:
        self.question = question
        self.mentions: list[Mention] = []
        self.drafts: list[Draft] = []
        self.clauses = tuple(
            Clause(f"c{i}", area(question, excerpt), ClauseMood.REQUEST)
            for i, excerpt in enumerate(clauses or (question,), 1)
        )

    @property
    def text(self) -> TextAnalysis:
        return TextAnalysis(self.question, self.clauses, tuple(self.mentions), ())

    def mention(self, kind: MentionType, excerpt: str, payload: Payload, after: int = 0) -> str:
        span = area(self.question, excerpt, after)
        clause = next(c.id for c in self.clauses if c.span.covers(span))
        identifier = f"m{len(self.mentions) + 1}"
        self.mentions.append(Mention(identifier, kind, span, clause, payload))
        return identifier

    def period(self, excerpt: str, start: datetime | None = None, end: datetime | None = None,
               *, edge: PeriodEdge = PeriodEdge.WINDOW, kind: PeriodKind = PeriodKind.EXPLICIT,
               status: ParseStatus = ParseStatus.VALUE, relative_to: str | None = None,
               after: int = 0) -> str:
        return self.mention(
            MentionType.PERIOD, excerpt, PeriodTerm(kind, edge, status, start, end, relative_to), after,
        )

    def value(self, excerpt: str, selector: Selector | None = None, *, edge: ValueEdge = ValueEdge.NONE,
              offset: int | None = None, bad_offset: bool = False, anaphor: bool = False,
              target: str | None = None, after: int = 0) -> str:
        status = OffsetStatus.NOT_INTEGER if bad_offset else (
            OffsetStatus.NONE if offset is None else OffsetStatus.MINUTES
        )
        return self.mention(
            MentionType.VALUE, excerpt,
            ValueTerm(() if anaphor else COMM, selector, status, offset, edge, anaphor, target), after,
        )

    def target(self, excerpt: str, after: int = 0) -> str:
        return self.mention(MentionType.TARGET, excerpt, TargetTerm(TargetKind.EXPLICIT, "EQP", excerpt, None), after)

    def draft(self, intent: str, excerpt: str, *anchors: str, after: int = 0) -> Draft:
        span = area(self.question, excerpt, after)
        clause = next(c.id for c in self.clauses if c.span.covers(span))
        draft = Draft(f"S{len(self.drafts) + 1}", intent, anchors, clause, span, Origin.TERM)
        self.drafts.append(draft)
        return draft

    def resolve(self, draft: Draft, refs: tuple[ContextRef, ...] = ()) -> PeriodSlots:
        return resolve_period(draft, tuple(self.drafts), self.text, ApprovedContext(refs, ZONE, at(30, 12)), TC)


def dep(draft: Draft, selector: Selector, offset: int = 0) -> Dependency:
    return Dependency(draft.id, "occurredAt", selector, offset)


def test_two_extremes_of_one_producer():
    # TC-0753
    case = Case("2026년 11월 9일 06시부터 08시까지 PICK-HONEY의 첫 통신 시각과 마지막 통신 시각을 구한 뒤 두 시각 사이 DLQ를 보여 주실 수 있나요?")
    period = case.period("2026년 11월 9일 06시부터 08시까지", at(9, 6), at(9, 8))
    first = case.value("첫 통신 시각", Selector.EARLIEST)
    last = case.value("마지막 통신 시각", Selector.LATEST)
    between = case.value("두 시각 사이", edge=ValueEdge.BETWEEN, anaphor=True)
    producer = case.draft("communications", "PICK-HONEY의 첫 통신 시각과 마지막 통신 시각", first, last)
    consumer = case.draft("dlq", "두 시각 사이 DLQ", between)
    supplied = case.resolve(producer)
    assert supplied.start.value == at(9, 6)
    assert supplied.end.evidence == (period,)
    slots = case.resolve(consumer)
    assert slots.start.dependency == dep(producer, Selector.EARLIEST)
    assert slots.end.dependency == dep(producer, Selector.LATEST)
    assert slots.start.source == slots.end.source == Source.DEPENDENCY


def test_only_producer_with_an_explicit_end():
    # TC-0760
    case = Case("2026년 11월 21일 07시부터 08시까지 LIFT-CREEK에서 유일하게 발생한 통신의 시각을 찾아 주시고, 그때부터 08시까지 데드레터 큐에 뭐가 들어갔는지 볼 수 있을까요?")
    case.period("2026년 11월 21일 07시부터 08시까지", at(21, 7), at(21, 8))
    only = case.value("유일하게 발생한 통신의 시각", Selector.ONLY)
    start = case.value("그때부터", edge=ValueEdge.FROM, anaphor=True)
    case.period("08시까지", end=at(21, 8), edge=PeriodEdge.TO, after=case.question.index("그때부터"))
    producer = case.draft("communications", "LIFT-CREEK에서 유일하게 발생한 통신의 시각", only)
    consumer = case.draft("dlq", "그때부터 08시까지 데드레터 큐", start)
    slots = case.resolve(consumer)
    assert slots.start.dependency == dep(producer, Selector.ONLY)
    assert (slots.end.source, slots.end.value) == (Source.EXPLICIT, at(21, 8))
    (selector,) = resolve_selectors(producer, case.text, TC)
    assert (selector.status, selector.value, selector.evidence) == (SlotStatus.FIXED, Selector.ONLY, (only,))


def test_target_modifier_selects_each_producer():
    # TC-0763
    case = Case("2026년 11월 25일 09시부터 10시까지 PACK-ORANGE와 PACK-PEACH에서 각각 가장 먼저 통신한 시각을 알려 주고, PACK-ORANGE의 첫 시각부터 PACK-PEACH의 첫 시각까지 PACK-PEACH에서 발생한 통신 건수를 볼 수 있나요?")
    case.period("2026년 11월 25일 09시부터 10시까지", at(25, 9), at(25, 10))
    orange = case.target("PACK-ORANGE")
    peach = case.target("PACK-PEACH")
    first = case.value("가장 먼저 통신한 시각", Selector.EARLIEST)
    after = case.question.index("알려 주고")
    from_target = case.target("PACK-ORANGE", after)
    to_target = case.target("PACK-PEACH", after)
    start = case.value("첫 시각부터", Selector.EARLIEST, edge=ValueEdge.FROM, target=from_target, anaphor=True)
    end = case.value("첫 시각까지", Selector.EARLIEST, edge=ValueEdge.TO, target=to_target, anaphor=True)
    one = case.draft("communications", "PACK-ORANGE와 PACK-PEACH에서 각각 가장 먼저 통신한 시각", orange, first)
    two = case.draft("communications", "PACK-ORANGE와 PACK-PEACH에서 각각 가장 먼저 통신한 시각", peach, first)
    consumer = case.draft("communications", "PACK-ORANGE의 첫 시각부터 PACK-PEACH의 첫 시각까지 PACK-PEACH에서 발생한 통신 건수", start, end)
    slots = case.resolve(consumer)
    assert slots.start.dependency == dep(one, Selector.EARLIEST)
    assert slots.end.dependency == dep(two, Selector.EARLIEST)
    assert case.resolve(two).start.value == at(25, 9)


def test_mixed_boundary_and_separate_request():
    # TC-0764
    case = Case("DIE-LEMON의 2026년 11월 27일 14시부터 15시까지 마지막 통신 시각과, 그때부터 15시까지 DLQ 항목을 확인해 주고, BOND-LIME의 현재 작업 번호도 따로 보여 주시겠어요?")
    case.period("2026년 11월 27일 14시부터 15시까지", at(27, 14), at(27, 15))
    last = case.value("마지막 통신 시각", Selector.LATEST)
    start = case.value("그때부터", edge=ValueEdge.FROM, anaphor=True)
    case.period("15시까지", end=at(27, 15), edge=PeriodEdge.TO, after=case.question.index("그때부터"))
    separate = case.mention(MentionType.DISTRIBUTIVE, "따로", DistributiveTerm(DistributiveKind.SEPARATE))
    producer = case.draft("communications", "DIE-LEMON의 2026년 11월 27일 14시부터 15시까지 마지막 통신 시각", last)
    consumer = case.draft("dlq", "그때부터 15시까지 DLQ 항목", start)
    other = case.draft("operational", "BOND-LIME의 현재 작업 번호도 따로", separate)
    slots = case.resolve(consumer)
    assert slots.start.dependency == dep(producer, Selector.LATEST)
    assert slots.end.value == at(27, 15)
    assert case.resolve(other).start.status == SlotStatus.ABSENT


@pytest.mark.parametrize("target", ["YARN-8", "YARN-3"])
def test_date_modifies_inline_producer(target):
    # NP20A, NP20B
    case = Case(f"어제 YARN-3의 마지막 통신 시각부터 오늘 오전 10시까지 {target}의 DLQ 보여줘")
    yesterday = case.period("어제", at(19, 0), at(20, 0))
    producer_target = case.target("YARN-3")
    start = case.value("마지막 통신 시각부터", Selector.LATEST, edge=ValueEdge.FROM, target=producer_target)
    until = case.period("오늘 오전 10시까지", end=at(20, 10), edge=PeriodEdge.TO)
    producer = case.draft("communications", "YARN-3의 마지막 통신 시각부터", producer_target, start)
    consumer = case.draft("dlq", "오늘 오전 10시까지", start, until)
    assert case.resolve(producer).start.evidence == (yesterday,)
    slots = case.resolve(consumer)
    assert slots.start.dependency == dep(producer, Selector.LATEST)
    assert slots.end.evidence == (until,)
    assert resolve_selectors(consumer, case.text, TC) == ()


@pytest.mark.parametrize("explicit_end", [False, True], ids=["NP18A", "NP18B"])
def test_one_request_displays_both_extremes(explicit_end: bool):
    # NP18A, NP18B
    first = "RIVET-2, 12월 1일 아침 6시~9시 구간에서 맨 처음 통신이랑 맨 마지막 통신이 각각 언제였는지 찾고,"
    second = (
        "맨 처음 통신 시각부터 9시까지 들어온 DLQ 항목도 같이 봐 줘" if explicit_end
        else "그 두 시각 사이에 들어온 DLQ 항목도 같이 봐 줘"
    )
    case = Case(f"{first} {second}", first, second)
    start = datetime(2026, 12, 1, 6, tzinfo=ZONE).astimezone(ZoneInfo("UTC"))
    end = start + timedelta(hours=3)
    case.period("12월 1일 아침 6시~9시", start, end)
    earliest = case.value("맨 처음 통신", Selector.EARLIEST)
    latest = case.value("맨 마지막 통신", Selector.LATEST)
    if explicit_end:
        from_value = case.value("맨 처음 통신 시각부터", Selector.EARLIEST, edge=ValueEdge.FROM, after=len(first))
        case.period("9시까지", end=end, edge=PeriodEdge.TO, after=len(first))
    else:
        from_value = case.value("그 두 시각 사이", edge=ValueEdge.BETWEEN, anaphor=True)
    producer = case.draft("communications", first, earliest, latest)
    consumer = case.draft("dlq", second, from_value)

    selectors = resolve_selectors(producer, case.text, TC)
    assert tuple(slot.value for slot in selectors) == (Selector.EARLIEST, Selector.LATEST)
    assert tuple(slot.evidence for slot in selectors) == ((earliest,), (latest,))
    assert all(slot.source == Source.EXPLICIT and slot.status == SlotStatus.FIXED
               and slot.decided_by == DecidedBy.SERVER_UNIQUE for slot in selectors)
    assert resolve_selectors(consumer, case.text, TC) == ()
    period = case.resolve(consumer)
    assert period.start.dependency == dep(producer, Selector.EARLIEST)
    if explicit_end:
        assert (period.end.source, period.end.value) == (Source.EXPLICIT, end)
    else:
        assert period.end.dependency == dep(producer, Selector.LATEST)


def test_requested_output_can_also_supply_a_boundary():
    case = Case("맨 처음 통신 시각부터 이어서 보고, 맨 마지막 통신 시각과 DLQ도 보여 줘.")
    first = case.value("맨 처음 통신 시각부터", Selector.EARLIEST, edge=ValueEdge.FROM)
    output = case.mention(MentionType.OUTPUT, "통신 시각", OutputTerm(COMM, OutputState.POSITIVE))
    last = case.value("맨 마지막 통신 시각", Selector.LATEST)
    producer = case.draft("communications", "맨 처음 통신 시각부터 이어서 보고, 맨 마지막 통신 시각", first, output, last)
    consumer = case.draft("dlq", "DLQ", first)
    implicit = replace(producer, anchors=(first, output), origin=Origin.PRODUCER,
                       span=area(case.question, "맨 처음 통신 시각부터"))
    boundary_only = replace(producer, anchors=(first, last))

    assert tuple(slot.value for slot in resolve_selectors(producer, case.text, TC)) == (
        Selector.EARLIEST, Selector.LATEST,
    )
    assert case.resolve(consumer).start.dependency == dep(producer, Selector.EARLIEST)
    assert resolve_selectors(consumer, case.text, TC) == ()
    assert resolve_selectors(implicit, case.text, TC) == ()
    (display,) = resolve_selectors(boundary_only, case.text, TC)
    assert display.value == Selector.LATEST


@pytest.mark.parametrize("kind", [PeriodKind.REQUEST, PeriodKind.HISTORY])
def test_approved_context_has_independent_edge_selection(kind):
    if kind == PeriodKind.REQUEST:
        # TC-0750
        first = "MILL-SORREL이 이 기간에 마지막으로 통신한 시각을 찾아 알려 주시고,"
        second = "이 기간 시작부터 그 시각까지 기록된 DLQ 항목도 볼 수 있을까요?"
        given = "이 기간에"
        boundary = "이 기간 시작부터"
        ref_kind = RefKind.REQUEST
    else:
        # TC-0787
        first = "SINTER-SPARK가 2026년 11월 11일 오전 8시부터 9시까지 마지막으로 통신한 시각을 알려 주세요."
        second = "직전 조회 기간의 시작 시각부터 그 마지막 통신 시각까지의 DLQ 항목도 함께 보여 주세요."
        given = "2026년 11월 11일 오전 8시부터 9시까지"
        boundary = "직전 조회 기간의 시작 시각부터"
        ref_kind = RefKind.HISTORY
    case = Case(f"{first} {second}", first, second)
    if kind == PeriodKind.REQUEST:
        case.period(given, kind=kind)
    else:
        case.period(given, at(11, 8), at(11, 9))
    last = case.value("마지막으로 통신한 시각", Selector.LATEST)
    start = case.period(boundary, kind=kind, edge=PeriodEdge.FROM)
    end = case.value("그 시각까지" if kind == PeriodKind.REQUEST else "그 마지막 통신 시각까지",
                     edge=ValueEdge.TO, anaphor=True)
    producer = case.draft("communications", first, last)
    consumer = case.draft("dlq", second, start, end)
    ref = ContextRef("r1", ref_kind, RefTag.PERIOD, None, None, (at(11, 7), at(11, 10)), None, (), (), (), 1)
    slots = case.resolve(consumer, (ref,))
    assert (slots.start.source, slots.start.value, slots.start.ref) == (Source(kind.value), at(11, 7), "r1")
    assert slots.start.evidence == (start, ref.id)
    missing = case.resolve(consumer)
    assert missing.start.status == SlotStatus.UNRESOLVED
    assert missing.end.dependency == dep(producer, Selector.LATEST)
    if kind == PeriodKind.HISTORY:
        assert case.resolve(producer).start.status == SlotStatus.FIXED
    duplicate = replace(ref, id="r2")
    assert case.resolve(consumer, (ref, duplicate)).start.status == SlotStatus.UNRESOLVED


def test_context_end_uses_reference_end():
    case = Case("어제 오전 8시부터 이 기간 끝까지 DLQ를 보여 주세요.")
    case.period("어제 오전 8시부터", at(19, 8), edge=PeriodEdge.FROM)
    end = case.period("이 기간 끝까지", edge=PeriodEdge.TO, kind=PeriodKind.REQUEST)
    draft = case.draft("dlq", "DLQ")
    ref = ContextRef("r1", RefKind.REQUEST, RefTag.PERIOD, None, None, (at(19, 9), at(19, 10)), None, (), (), (), 1)
    slot = case.resolve(draft, (ref,)).end
    assert (slot.value, slot.source, slot.evidence, slot.ref) == (at(19, 10), Source.REQUEST, (end, "r1"), "r1")


def test_leading_period_shared_by_coordinated_outputs():
    case = Case("어제 통신 건수와 DLQ 항목을 보여 주세요.")
    period = case.period("어제", at(19, 0), at(20, 0))
    first = case.draft("communications", "어제 통신 건수", period)
    second = case.draft("dlq", "DLQ 항목")
    for draft in (first, second):
        slots = case.resolve(draft)
        assert slots.start.evidence == slots.end.evidence == (period,)


def test_offsets_on_different_producers():
    # TC-0838
    first = "ETCH-RILL이 2026년 11월 20일 오전 9시부터 10시 사이에 처음 통신한 시각과 오전 11시부터 정오 사이에 마지막으로 통신한 시각을 각각 알려 주세요."
    second = "첫 시각의 5분 전부터 마지막 시각의 5분 후까지 DLQ에 들어간 항목도 볼 수 있을까요?"
    case = Case(f"{first} {second}", first, second)
    case.period("2026년 11월 20일 오전 9시부터 10시 사이", at(20, 9), at(20, 10))
    early = case.value("처음 통신한 시각", Selector.EARLIEST)
    case.period("오전 11시부터 정오 사이", at(20, 11), at(20, 12))
    late = case.value("마지막으로 통신한 시각", Selector.LATEST)
    start = case.value("첫 시각의 5분 전부터", Selector.EARLIEST, edge=ValueEdge.FROM, anaphor=True, offset=-5)
    end = case.value("마지막 시각의 5분 후까지", Selector.LATEST, edge=ValueEdge.TO, anaphor=True, offset=5)
    one = case.draft("communications", "ETCH-RILL이 2026년 11월 20일 오전 9시부터 10시 사이에 처음 통신한 시각", early)
    two = case.draft("communications", "오전 11시부터 정오 사이에 마지막으로 통신한 시각", late)
    consumer = case.draft("dlq", second, start, end)
    assert case.resolve(one).start.value == at(20, 9)
    assert case.resolve(two).start.value == at(20, 11)
    slots = case.resolve(consumer)
    assert slots.start.dependency == dep(one, Selector.EARLIEST, -5)
    assert slots.end.dependency == dep(two, Selector.LATEST, 5)


def test_relative_day_and_offset_duration():
    # TC-0784
    case = Case("2026년 11월 20일 14시부터 15시까지 ROLL-COMET에서 확인한 마지막 통신 시각으로 그 뒤 10분 동안 통신 건수를 세고, 잇달아 생긴 구간과 같은 날 13시부터 13시 10분까지를 기준으로 몇 건 차이였는지 알려 주실래요?")
    initial = case.period("2026년 11월 20일 14시부터 15시까지", at(20, 14), at(20, 15))
    last = case.value("마지막 통신 시각", Selector.LATEST)
    duration = case.value("그 뒤 10분 동안", edge=ValueEdge.BETWEEN, anaphor=True, offset=10)
    baseline = case.period("같은 날 13시부터 13시 10분까지", at(30, 13), at(30, 13, 10), relative_to=initial)
    producer = case.draft("communications", "ROLL-COMET에서 확인한 마지막 통신 시각", last)
    consumer = case.draft("communications", "그 뒤 10분 동안 통신 건수", duration)
    operand = case.draft("communications", "같은 날 13시부터 13시 10분까지", baseline)
    slots = case.resolve(consumer)
    assert slots.start.dependency == dep(producer, Selector.LATEST)
    assert slots.end.dependency == dep(producer, Selector.LATEST, 10)
    assert case.resolve(operand).start.value == at(20, 13)
    assert case.resolve(operand).end.value == at(20, 13, 10)


def test_fractional_offset_and_self_condition_are_local():
    # TC-0880
    condition = "2026년 11월 5일 09시부터 10시까지 CURE-RUBBLE에서 통신이 있었다면"
    first = "마지막으로 기록된 시각을 알려 주세요."
    second = "그 시각에서 정확히 2분 30초 전부터 그 시각까지의 DLQ와 지금 등록 IP를 확인해 주겠어요?"
    case = Case(f"{condition} {first} {second}", condition, first, second)
    case.clauses = (Clause("c1", case.clauses[0].span, ClauseMood.CONDITION), *case.clauses[1:])
    case.period("2026년 11월 5일 09시부터 10시까지", at(5, 9), at(5, 10))
    case.mention(MentionType.CONDITION, "통신이 있었다면", ConditionTerm(True, None, None))
    last = case.value("마지막으로 기록된 시각", Selector.LATEST)
    start = case.value("그 시각에서 정확히 2분 30초 전부터", edge=ValueEdge.FROM, anaphor=True, bad_offset=True)
    end = case.value("그 시각까지", edge=ValueEdge.TO, anaphor=True)
    producer = case.draft("communications", first, last)
    consumer = case.draft("dlq", "그 시각에서 정확히 2분 30초 전부터 그 시각까지의 DLQ", start, end)
    ip = case.draft("registration", "지금 등록 IP")
    slots = case.resolve(consumer)
    assert (slots.start.status, slots.start.evidence) == (SlotStatus.INVALID, (start,))
    assert slots.end.dependency == dep(producer, Selector.LATEST)
    assert case.resolve(producer).start.status == SlotStatus.FIXED
    assert case.resolve(ip).start.status == SlotStatus.ABSENT
    assert resolve_conditions(producer, tuple(case.drafts), case.text, TC) == ()


def test_offset_cap():
    # TC-0881
    case = Case("2026년 11월 5일 오전 10시부터 11시까지 LOAD-DUSK에서 제일 먼저 기록된 통신 시각을 알려 주시고, 그 시점부터 2000분 동안의 DLQ 항목과 현재 운영 상태를 적어 주시겠어요?")
    case.period("2026년 11월 5일 오전 10시부터 11시까지", at(5, 10), at(5, 11))
    earliest = case.value("제일 먼저 기록된 통신 시각", Selector.EARLIEST)
    start = case.value("그 시점부터", edge=ValueEdge.FROM, anaphor=True)
    end = case.value("2000분 동안", edge=ValueEdge.TO, anaphor=True, offset=2000)
    producer = case.draft("communications", "LOAD-DUSK에서 제일 먼저 기록된 통신 시각", earliest)
    consumer = case.draft("dlq", "그 시점부터 2000분 동안의 DLQ 항목", start, end)
    other = case.draft("operational", "현재 운영 상태")
    slots = case.resolve(consumer)
    assert slots.start.dependency == dep(producer, Selector.EARLIEST)
    assert slots.end.status == SlotStatus.INVALID
    assert case.resolve(other).end.status == SlotStatus.ABSENT


def test_certain_reversal_is_left_for_the_answer_to_explain():
    # TC-0882
    case = Case("2026년 11월 7일 09시부터 10시까지 MIX-SPINDLE의 통신 첫 시각을 알아보고, 그 시각을 종료로 같은 날 10시를 시작으로 설정해 DLQ를 조회해 주시겠어요?")
    initial = case.period("2026년 11월 7일 09시부터 10시까지", at(7, 9), at(7, 10))
    earliest = case.value("통신 첫 시각", Selector.EARLIEST)
    end = case.value("그 시각을 종료로", edge=ValueEdge.TO, anaphor=True)
    start = case.period("같은 날 10시", at(7, 10), relative_to=initial, edge=PeriodEdge.POINT)
    producer = case.draft("communications", "MIX-SPINDLE의 통신 첫 시각", earliest)
    consumer = case.draft("dlq", "그 시각을 종료로 같은 날 10시를 시작으로 설정해 DLQ", start, end)
    slots = case.resolve(consumer)
    assert slots.start.status == SlotStatus.FIXED
    # 확실히 뒤집힌 기간도 앞 조회의 시각을 읽어 이유를 답합니다. 조회하지 않는 것은 실행 단계가 지킵니다.
    assert (slots.end.status, slots.end.dependency) == (SlotStatus.FIXED, dep(producer, Selector.EARLIEST))
    assert case.resolve(producer).end.status == SlotStatus.FIXED


@pytest.mark.parametrize("case_id", ["TC-0767", "TC-0769"])
def test_coordinated_targets_share_leading_period(case_id):
    # TC-0767, TC-0769
    if case_id == "TC-0767":
        first = "2026년 11월 12일 07시부터 08시까지 WASH-BRICK와 WASH-STONE의 통신 건수를 각각 보고 합계도 알려 주시고,"
        second = "같은 두 장비의 마지막 연결 상태도 비교해 주시겠어요?"
        period, targets, day, hour = "2026년 11월 12일 07시부터 08시까지", ("WASH-BRICK", "WASH-STONE"), 12, 7
    else:
        first = "2026년 11월 20일 오전 8시부터 오전 9시까지 LABEL-POND의 마지막 발생 시각이 LABEL-LAGOON의 마지막 발생 시각보다 앞섰는지 확인해 주시고,"
        second = "각각 현재 연결 상태도 비교해 주실래요?"
        period, targets, day, hour = "2026년 11월 20일 오전 8시부터 오전 9시까지", ("LABEL-POND", "LABEL-LAGOON"), 20, 8
    case = Case(f"{first} {second}", first, second)
    mention = case.period(period, at(day, hour), at(day, hour + 1))
    first_target, second_target = (case.target(target) for target in targets)
    first_span = f"{period} {targets[0]}" if case_id == "TC-0767" else targets[0]
    operands = (
        case.draft("communications", first_span, first_target),
        case.draft("communications", targets[1], second_target),
    )
    connection = case.draft("connection", second)
    for operand in operands:
        slots = case.resolve(operand)
        assert slots.start.evidence == slots.end.evidence == (mention,)
    assert case.resolve(connection).start.status == SlotStatus.ABSENT


@pytest.mark.parametrize("case_id", ["TC-0775", "TC-0776"])
def test_condition_on_another_need_binds_only_its_consumer(case_id):
    # TC-0775, TC-0776
    if case_id == "TC-0775":
        first = "장비 TEST-KITE가 마지막 관측에서 연결됨으로 확인되면"
        second = "현재 작업 번호를 이어서 확인해 주시고,"
        third = "등록 포트는 연결 상태와 상관없이 확인해 주실래요?"
        predicate, value, intent, other = "연결됨으로 확인되면", "ONLINE", "operational", "registration"
        marker, kind = "상관없이", DistributiveKind.REGARDLESS
    else:
        first = "CURE-RESIN의 마지막 연결 상태를 확인해 연결이 끊겨 있으면"
        second = "2026년 11월 18일 08시부터 09시까지 실제로 오간 통신을 보여 주고,"
        third = "제 권한도 별도로 읽어 주실 수 있나요?"
        predicate, value, intent, other = "연결이 끊겨 있으면", "OFFLINE", "communications", "permissions"
        marker, kind = "별도로", DistributiveKind.SEPARATE
    case = Case(f"{first} {second} {third}", first, second, third)
    case.clauses = (Clause("c1", case.clauses[0].span, ClauseMood.CONDITION), *case.clauses[1:])
    condition = case.mention(MentionType.CONDITION, predicate, ConditionTerm(False, ("connection", "connectionState"), value))
    independent = case.mention(MentionType.DISTRIBUTIVE, marker, DistributiveTerm(kind))
    producer = case.draft("connection", first)
    consumer = case.draft(intent, second, condition)
    separate = case.draft(other, third, independent)
    assert resolve_conditions(consumer, tuple(case.drafts), case.text, TC) == (
        Condition(producer.id, "connectionState", value, (condition,)),
    )
    for draft in (producer, separate):
        assert resolve_conditions(draft, tuple(case.drafts), case.text, TC) == ()


@pytest.mark.parametrize(
    ("output", "value", "producer_count"),
    [(None, None, 1), (("connection", "connectionState"), None, 1),
     (("connection", "connectionState"), "ONLINE", 0), (("connection", "connectionState"), "ONLINE", 2)],
    ids=["no-predicate", "no-value", "no-producer", "ambiguous-producer"],
)
def test_condition_without_a_known_value_or_a_single_producer_is_dropped(
    output: tuple[str, str] | None, value: str | None, producer_count: int,
):
    first = "A의 연결 상태를 확인하고 B의 연결 상태도 확인해 연결됨으로 확인되면"
    second = "현재 작업 번호를 이어서 확인해 주시고,"
    third = "등록 포트는 별도로 확인해 주세요."
    case = Case(f"{first} {second} {third}", first, second, third)
    case.clauses = (replace(case.clauses[0], mood=ClauseMood.CONDITION), *case.clauses[1:])
    predicate = "연결됨으로 확인되면"
    mention = case.mention(MentionType.CONDITION, predicate, ConditionTerm(False, output, value))
    possible = ("A의 연결 상태", "B의 연결 상태")
    producers = tuple(case.draft("connection", excerpt) for excerpt in possible[:producer_count])
    consumer = case.draft("operational", second, mention)
    independent = case.draft("registration", third)
    for draft in (*producers, consumer, independent):
        assert resolve_conditions(draft, tuple(case.drafts), case.text, TC) == ()


def test_two_windows_without_a_choice_are_unresolved():
    case = Case("어제나 오늘 통신을 보여 주세요.")
    case.period("어제", at(19, 0), at(20, 0))
    today = case.period("오늘", at(20, 0), at(21, 0))
    pending = case.resolve(case.draft("communications", "통신"))
    assert pending.start.status == pending.end.status == SlotStatus.UNRESOLVED
    chosen = case.resolve(case.draft("communications", "통신", today))
    assert (chosen.start.value, chosen.end.value) == (at(20, 0), at(21, 0))
    assert chosen.start.status == chosen.end.status == SlotStatus.FIXED
    assert (chosen.end.decided_by, chosen.end.evidence) == (DecidedBy.SERVER_UNIQUE, (today,))


def test_unparsed_and_window_edges():
    case = Case("어제 권한하고 새벽쯤 DLQ를 보고, 통신도 보여 주세요.",
                "어제 권한하고", "새벽쯤 DLQ를 보고,", "통신도 보여 주세요.")
    case.period("어제", at(19, 0), at(20, 0))
    malformed = case.period("새벽쯤", status=ParseStatus.UNPARSED)
    dlq = case.draft("dlq", "DLQ")
    comm = case.draft("communications", "통신")
    assert case.resolve(dlq).end.evidence == (malformed,)
    assert case.resolve(dlq).end.status == SlotStatus.UNPARSED
    assert case.resolve(comm).start.status == SlotStatus.UNRESOLVED
    assert window_valid(at(19, 0), at(19, 1), 60)
    assert not window_valid(at(19, 0), at(19, 1) + timedelta(microseconds=1), 60)
    assert not window_valid(at(19, 1), at(19, 1), 60)


def test_reference_with_multiple_producers_is_unresolved():
    one = "어제 A의 마지막 통신 시각을 알려 주세요."
    two = "오늘 B의 마지막 통신 시각을 알려 주세요."
    three = "그 마지막 시각부터 13시까지 DLQ를 보여 주세요."
    case = Case(f"{one} {two} {three}", one, two, three)
    a = case.value("마지막 통신 시각", Selector.LATEST)
    b = case.value("마지막 통신 시각", Selector.LATEST, after=len(one))
    boundary = case.value("그 마지막 시각부터", Selector.LATEST, edge=ValueEdge.FROM, anaphor=True)
    case.period("13시까지", end=at(20, 13), edge=PeriodEdge.TO)
    case.draft("communications", one, a)
    case.draft("communications", two, b)
    slots = case.resolve(case.draft("dlq", three, boundary))
    assert slots.start.status == SlotStatus.UNRESOLVED
    assert (slots.end.status, slots.end.value) == (SlotStatus.FIXED, at(20, 13))


def test_independence_marker_on_the_consumer_suppresses_dependency():
    first = "마지막 통신 시각을 보여 주세요."
    second = "그때부터 13시까지 DLQ는 별도로 확인해 주세요."
    case = Case(f"{first} {second}", first, second)
    last = case.value("마지막 통신 시각", Selector.LATEST)
    boundary = case.value("그때부터", edge=ValueEdge.FROM, anaphor=True)
    case.period("13시까지", end=at(20, 13), edge=PeriodEdge.TO)
    separate = case.mention(MentionType.DISTRIBUTIVE, "별도로", DistributiveTerm(DistributiveKind.SEPARATE))
    case.draft("communications", first, last)
    consumer = case.draft("dlq", "DLQ", boundary, separate)
    slots = case.resolve(consumer)
    assert slots.start.status == SlotStatus.UNRESOLVED
    assert slots.start.source == Source.NONE
    assert slots.end.value == at(20, 13)


_ROOT = Path(__file__).resolve().parents[3]
_DOCS = _ROOT / "docs/tc-classification-questions"
_SEALED = _ROOT / "tests/fixtures/understanding/sealed_questions.tsv"
_REFERENCE = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)
_DRAFT_MENTIONS = frozenset({
    MentionType.INTENT, MentionType.OUTPUT, MentionType.VALUE, MentionType.TARGET, MentionType.PERIOD,
})


def _question_and_needs(identifier: str) -> tuple[str, str]:
    if identifier.startswith("NP"):
        with _SEALED.open(encoding="utf-8-sig", newline="") as source:
            return next((row["question"], row["needs"]) for row in csv.DictReader(source, delimiter="\t")
                        if row["id"] == identifier)
    prefix = f"- **{identifier}** "
    for path in sorted((_DOCS / "expected").glob("0*.tsv")):
        with path.open(encoding="utf-8-sig", newline="") as source:
            needs = next((row["needs"] for row in csv.DictReader(source, delimiter="\t")
                          if row["id"] == identifier), None)
        if needs is not None:
            lines = (_DOCS / f"{path.stem}.md").read_text(encoding="utf-8-sig").splitlines()
            return next(line.removeprefix(prefix) for line in lines if line.startswith(prefix)), needs
    raise KeyError(identifier)


type ExpectedBoundary = datetime | Dependency | tuple[Source, SlotStatus, datetime | Dependency | None] | None


@dataclass(frozen=True)
class CorpusNeed:
    intent: str
    excerpt: str
    boundaries: tuple[ExpectedBoundary, ExpectedBoundary]
    selectors: tuple[Selector, ...] = ()
    additional: tuple[str, ...] = ()
    origin: Origin = Origin.TERM
    condition: tuple[str, str, str] | None = None


def _corpus_draft(text: TextAnalysis, index: int, need: CorpusNeed) -> Draft:
    scope = area(text.question, need.excerpt)
    clause = next(item for item in text.clauses if item.span.covers(scope))
    regions = (scope, *(area(text.question, phrase) for phrase in need.additional))
    anchors = tuple(
        mention.id for mention in text.mentions if mention.type in _DRAFT_MENTIONS
        and any(region.covers(mention.span) for region in regions)
        and (not isinstance(mention.payload, OutputTerm)
             or any(intent == need.intent for intent, _ in mention.payload.outputs))
    )
    assert anchors, need
    return Draft(f"R{index}", need.intent, anchors, clause.id, scope, need.origin)


def _earliest(producer: int = 1, offset: int = 0) -> Dependency:
    return Dependency(f"R{producer}", "occurredAt", Selector.EARLIEST, offset)


def _latest(producer: int = 1, offset: int = 0) -> Dependency:
    return Dependency(f"R{producer}", "occurredAt", Selector.LATEST, offset)


def _december(day: int, hour: int) -> datetime:
    return datetime(2026, 12, day, hour, tzinfo=ZONE).astimezone(UTC)


def _period_ref(kind: RefKind, start: datetime, end: datetime) -> ContextRef:
    return ContextRef("approved-period", kind, RefTag.PERIOD, None, None, (start, end), None, (), (), (), 1)


def _expected_edge(edge: ExpectedBoundary) -> tuple[Source, SlotStatus, datetime | Dependency | None]:
    if edge is None:
        return Source.NONE, SlotStatus.ABSENT, None
    if isinstance(edge, Dependency):
        return Source.DEPENDENCY, SlotStatus.FIXED, edge
    if isinstance(edge, datetime):
        return Source.EXPLICIT, SlotStatus.FIXED, edge
    return edge


# 정답 TSV의 기간·극값·조건을 P2 경계 단위로 옮깁니다. 연산 기간은 피연산자별로 검사합니다.
_CORPUS_NEEDS = {
    "TC-0753": (
        CorpusNeed("communications", "PICK-HONEY의 첫 통신 시각과 마지막 통신 시각",
                   (at(9, 6), at(9, 8)), (Selector.EARLIEST, Selector.LATEST)),
        CorpusNeed("dlq", "두 시각 사이 DLQ", (_earliest(), _latest())),
    ),
    "TC-0760": (
        CorpusNeed("communications", "LIFT-CREEK에서 유일하게 발생한 통신의 시각",
                   (at(21, 7), at(21, 8)), (Selector.ONLY,), origin=Origin.PRODUCER),
        CorpusNeed("dlq", "그때부터 08시까지 데드레터 큐",
                   (Dependency("R1", "occurredAt", Selector.ONLY, 0), at(21, 8))),
    ),
    "TC-0763": (
        CorpusNeed("communications", "가장 먼저 통신한 시각", (at(25, 9), at(25, 10)),
                   (Selector.EARLIEST,), ("PACK-ORANGE",)),
        CorpusNeed("communications", "가장 먼저 통신한 시각", (at(25, 9), at(25, 10)),
                   (Selector.EARLIEST,), ("PACK-PEACH",)),
        CorpusNeed("communications", "PACK-ORANGE의 첫 시각부터 PACK-PEACH의 첫 시각까지 PACK-PEACH에서 발생한 통신 건수",
                   (_earliest(), _earliest(2))),
    ),
    "TC-0764": (
        CorpusNeed("communications", "DIE-LEMON의 2026년 11월 27일 14시부터 15시까지 마지막 통신 시각",
                   (at(27, 14), at(27, 15)), (Selector.LATEST,)),
        CorpusNeed("dlq", "그때부터 15시까지 DLQ", (_latest(), at(27, 15))),
        CorpusNeed("operational", "BOND-LIME의 현재 작업 번호도 따로", (None, None)),
    ),
    "TC-0784": (
        CorpusNeed("communications", "ROLL-COMET에서 확인한 마지막 통신 시각",
                   (at(20, 14), at(20, 15)), (Selector.LATEST,)),
        CorpusNeed("communications", "그 뒤 10분 동안 통신 건수", (_latest(), _latest(offset=10))),
        CorpusNeed("communications", "같은 날 13시부터 13시 10분까지",
                   (at(20, 13), at(20, 13, 10)), origin=Origin.OPERATION),
        CorpusNeed("communications", "그 뒤 10분 동안 통신 건수", (_latest(), _latest(offset=10)),
                   origin=Origin.OPERATION),
    ),
    "TC-0838": (
        CorpusNeed("communications", "ETCH-RILL이 2026년 11월 20일 오전 9시부터 10시 사이에 처음 통신한 시각",
                   (at(20, 9), at(20, 10)), (Selector.EARLIEST,)),
        CorpusNeed("communications", "오전 11시부터 정오 사이에 마지막으로 통신한 시각",
                   (at(20, 11), at(20, 12)), (Selector.LATEST,), ("ETCH-RILL",)),
        CorpusNeed("dlq", "첫 시각의 5분 전부터 마지막 시각의 5분 후까지 DLQ",
                   (_earliest(offset=-5), _latest(2, 5))),
    ),
    "TC-0880": (
        CorpusNeed("communications", "마지막으로 기록된 시각", (at(5, 9), at(5, 10)),
                   (Selector.LATEST,), ("CURE-RUBBLE",), Origin.PRODUCER),
        CorpusNeed("dlq", "그 시각에서 정확히 2분 30초 전부터 그 시각까지의 DLQ",
                   ((Source.DEPENDENCY, SlotStatus.INVALID, None), _latest())),
        CorpusNeed("registration", "등록 IP", (None, None)),
    ),
    "TC-0881": (
        CorpusNeed("communications", "LOAD-DUSK에서 제일 먼저 기록된 통신 시각",
                   (at(5, 10), at(5, 11)), (Selector.EARLIEST,)),
        CorpusNeed("dlq", "그 시점부터 2000분 동안의 DLQ",
                   (_earliest(), (Source.DEPENDENCY, SlotStatus.INVALID, None))),
        CorpusNeed("operational", "현재 운영 상태", (None, None)),
    ),
    "TC-0882": (
        CorpusNeed("communications", "MIX-SPINDLE의 통신 첫 시각", (at(7, 9), at(7, 10)),
                   (Selector.EARLIEST,)),
        CorpusNeed("dlq", "그 시각을 종료로 같은 날 10시를 시작으로 설정해 DLQ",
                   (at(7, 10), _earliest())),
    ),
    "TC-0750": (
        CorpusNeed("communications", "MILL-SORREL이 이 기간에 마지막으로 통신한 시각",
                   ((Source.REQUEST, SlotStatus.FIXED, at(10, 6)), (Source.REQUEST, SlotStatus.FIXED, at(10, 9))),
                   (Selector.LATEST,)),
        CorpusNeed("dlq", "이 기간 시작부터 그 시각까지 기록된 DLQ",
                   ((Source.REQUEST, SlotStatus.FIXED, at(10, 6)), _latest())),
    ),
    "TC-0787": (
        CorpusNeed("communications", "SINTER-SPARK가 2026년 11월 11일 오전 8시부터 9시까지 마지막으로 통신한 시각",
                   (at(11, 8), at(11, 9)), (Selector.LATEST,)),
        CorpusNeed("dlq", "직전 조회 기간의 시작 시각부터 그 마지막 통신 시각까지의 DLQ",
                   ((Source.HISTORY, SlotStatus.FIXED, at(11, 7)), _latest())),
    ),
    "TC-0775": (
        CorpusNeed("connection", "장비 TEST-KITE가 마지막 관측에서 연결됨으로 확인되면", (None, None)),
        CorpusNeed("operational", "현재 작업 번호를 이어서 확인해 주시고", (None, None),
                   condition=("R1", "ONLINE", "연결됨으로 확인되면")),
        CorpusNeed("registration", "등록 포트는 연결 상태와 상관없이", (None, None)),
    ),
    "TC-0776": (
        CorpusNeed("connection", "CURE-RESIN의 마지막 연결 상태를 확인해 연결이 끊겨 있으면", (None, None)),
        CorpusNeed("communications", "2026년 11월 18일 08시부터 09시까지 실제로 오간 통신",
                   (at(18, 8), at(18, 9)), condition=("R1", "OFFLINE", "연결이 끊겨 있으면")),
        CorpusNeed("permissions", "제 권한도 별도로", (None, None)),
    ),
    "TC-0767": (
        CorpusNeed("communications", "WASH-BRICK", (at(12, 7), at(12, 8)),
                   additional=("통신 건수",), origin=Origin.OPERATION),
        CorpusNeed("communications", "WASH-STONE", (at(12, 7), at(12, 8)),
                   additional=("통신 건수",), origin=Origin.OPERATION),
        CorpusNeed("connection", "같은 두 장비의 마지막 연결 상태", (None, None),
                   additional=("WASH-BRICK",), origin=Origin.OPERATION),
        CorpusNeed("connection", "같은 두 장비의 마지막 연결 상태", (None, None),
                   additional=("WASH-STONE",), origin=Origin.OPERATION),
    ),
    "TC-0769": (
        CorpusNeed("communications", "LABEL-POND의 마지막 발생 시각", (at(20, 8), at(20, 9)),
                   (Selector.LATEST,), origin=Origin.OPERATION),
        CorpusNeed("communications", "LABEL-LAGOON의 마지막 발생 시각", (at(20, 8), at(20, 9)),
                   (Selector.LATEST,), origin=Origin.OPERATION),
        CorpusNeed("connection", "현재 연결 상태", (None, None),
                   additional=("LABEL-POND",), origin=Origin.OPERATION),
        CorpusNeed("connection", "현재 연결 상태", (None, None),
                   additional=("LABEL-LAGOON",), origin=Origin.OPERATION),
    ),
    "NP20A": (
        CorpusNeed("communications", "어제 YARN-3의 마지막 통신 시각부터",
                   (_december(13, 0), _december(14, 0)), (Selector.LATEST,), origin=Origin.PRODUCER),
        CorpusNeed("dlq", "오늘 오전 10시까지 YARN-8의 DLQ", (_latest(), _december(14, 10)),
                   additional=("마지막 통신 시각부터",)),
    ),
    "NP20B": (
        CorpusNeed("communications", "어제 YARN-3의 마지막 통신 시각부터",
                   (_december(13, 0), _december(14, 0)), (Selector.LATEST,), origin=Origin.PRODUCER),
        CorpusNeed("dlq", "오늘 오전 10시까지 YARN-3의 DLQ", (_latest(), _december(14, 10)),
                   additional=("마지막 통신 시각부터",)),
    ),
    "NP18B": (
        CorpusNeed("communications", "12월 1일 아침 6시~9시 구간에서 맨 처음 통신이랑 맨 마지막 통신",
                   (_december(1, 6), _december(1, 9)), (Selector.EARLIEST, Selector.LATEST),
                   additional=("RIVET-2",)),
        CorpusNeed("dlq", "맨 처음 통신 시각부터 9시까지 들어온 DLQ", (_earliest(), _december(1, 9))),
    ),
}


@pytest.mark.parametrize("identifier", _CORPUS_NEEDS)
def test_corpus_period_selectors_and_conditions(identifier: str) -> None:
    question, needs = _question_and_needs(identifier)
    text = analyze_text(question, TC, ZONE, _REFERENCE)
    fixtures = {
        "TC-0750": (_period_ref(RefKind.REQUEST, at(10, 6), at(10, 9)),),
        "TC-0787": (_period_ref(RefKind.HISTORY, at(11, 7), at(11, 10)),),
    }
    context = ApprovedContext(fixtures.get(identifier, ()), ZONE, _REFERENCE)
    expected = _CORPUS_NEEDS[identifier]
    drafts = tuple(_corpus_draft(text, index, need) for index, need in enumerate(expected, 1))
    differences: list[tuple[str, str, object, object]] = []
    for draft, need in zip(drafts, expected, strict=True):
        assert f"{draft.intent}(" in needs
        period = resolve_period(draft, drafts, text, context, TC)
        edges = tuple(
            (slot.source, slot.status, slot.dependency if slot.dependency is not None else slot.value)
            for slot in (period.start, period.end)
        )
        expected_edges = tuple(_expected_edge(item) for item in need.boundaries)
        if edges != expected_edges:
            differences.append((draft.id, "period", expected_edges, edges))
        selectors = tuple((slot.value, slot.source, slot.status) for slot in resolve_selectors(draft, text, TC))
        expected_selectors = tuple((value, Source.EXPLICIT, SlotStatus.FIXED) for value in need.selectors)
        if selectors != expected_selectors:
            differences.append((draft.id, "selectors", expected_selectors, selectors))
        conditions = resolve_conditions(draft, drafts, text, TC)
        expected_conditions = ()
        if need.condition is not None:
            producer, value, phrase = need.condition
            evidence = tuple(item.id for item in text.of_type(MentionType.CONDITION)
                             if item.span.text(question) == phrase)
            assert len(evidence) == 1
            expected_conditions = (Condition(producer, "connectionState", value, evidence),)
        if conditions != expected_conditions:
            differences.append((draft.id, "conditions", expected_conditions, conditions))
        if context.refs:
            no_ref = resolve_period(draft, drafts, text, replace(context, refs=()), TC)
            for original, missing in zip((period.start, period.end), (no_ref.start, no_ref.end), strict=True):
                if original.source in (Source.REQUEST, Source.HISTORY):
                    assert original.ref == context.refs[0].id and missing.status == SlotStatus.UNRESOLVED
                else:
                    assert missing == original
    assert not differences, (needs, differences)


type Asked = tuple[str, ...]


def _asked(*items: Asked) -> tuple[ReadNeed, ...]:
    """(기능, 요구 첫 글자들, 대상, 기간 이름...) 꼴의 모델 응답입니다."""
    return tuple(row(phrase, intent, *filter(None, (target,)), times=times) for intent, phrase, target, *times_ in items
                 for times in (tuple(times_),))


def _window(need: Need) -> tuple[datetime | None, datetime | None]:
    return need.period.start.value, need.period.end.value


@pytest.mark.parametrize(("question", "asked", "expected"), [
    ("11월 9일 오전 6시부터 7시까지 LINE-NEON에서 오류가 났는데, 원인을 조사해 주세요.",
     ("investigate", "11월 9일 오전", "LINE-NEON"), (at(9, 6), at(9, 7))),
    ("11월 10일 오후 2시부터 3시까지 LINE-NEON의 기록이 비었습니다. 그 사건의 근거를 조사해 주세요.",
     ("investigate", "그 사건의 근거", "LINE-NEON"), (at(10, 14), at(10, 15))),
    ("11월 9일 오전 6시 LINE-NEON에서 오류가 났는데, 원인을 조사해 주세요.",
     ("investigate", "11월 9일 오전", "LINE-NEON"), (at(9, 5, 30), at(9, 6, 30))),  # 시각 하나는 그 앞뒤 30분입니다
    # TC-0526
    (_question_and_needs("TC-0526")[0], ("investigate", "2026년 11월 7일", "EQP-HS61"), (at(7, 8, 12), at(7, 8, 20))),
    # TC-0568
    (_question_and_needs("TC-0568")[0], ("investigate", "공통 배포 결과", "EQP-DP34"), (at(11, 9, 16), at(11, 9, 45))),
    # TC-0583
    (_question_and_needs("TC-0583")[0], ("investigate", "2026년 11월 13일", "EQP-OP97"), (at(13, 12, 55), at(13, 13, 11))),
    # TC-0596
    (_question_and_needs("TC-0596")[0], ("investigate", "정상 설비의 같은", "EQP-AL11"), (at(14, 12, 55), at(14, 13, 20))),
    # TC-0599
    (_question_and_needs("TC-0599")[0], ("investigate", "서로 다른 기록", "EQP-IM11"), (at(14, 16), at(14, 16, 30))),
    ("11월 10일 08:36부터 08:48까지 LINE-NEON에서 오류가 났고 잠시 뒤 정상이 됐습니다. "
     "당시 현상의 원인을 조사해 주세요.", ("investigate", "당시 현상의", "LINE-NEON"), (at(10, 8, 36), at(10, 8, 48))),
    ("11월 10일 08:36부터 08:48까지 LINE-NEON이 멈췄고 다시 시작했습니다. "
     "별도로 11월 11일 09:00부터 10:00까지 LINE-CEDAR의 통신 기록을 보여 주세요.",
     ("communications", "별도로 11월", "LINE-CEDAR", "T2"), (at(11, 9), at(11, 10))),
])
def test_background_window_applies_to_the_request(question: str, asked: Asked, expected: tuple[datetime | None, ...]) -> None:
    need, = graph(question, TC, *_asked(asked)).needs
    assert _window(need) == expected


@pytest.mark.parametrize(("question", "asked", "ignored"), [
    ("LINE-NEON의 등록 IP와 11월 12일 오전 8시부터 9시까지 통신 건수를 알려 주세요.",
     (("registration", "LINE-NEON의", "LINE-NEON"), ("communications", "11월 12일 오전", "LINE-NEON")), False),
    ("11월 12일 오전 8시부터 9시까지 LINE-NEON의 통신 건수와 현재 등록 포트를 알려 주세요.",
     (("communications", "11월 12일 오전", "LINE-NEON"), ("registration", "현재 등록 포트", "LINE-NEON")), False),
    ("11월 12일 오전 8시부터 9시까지 LINE-NEON의 등록 포트를 알려 주세요.",
     (("registration", "11월 12일 오전", "LINE-NEON"),), True),
    # TC-0641
    (_question_and_needs("TC-0641")[0],
     (("registration", "PACK-H7의 등록", "PACK-H7"), ("communications", "2026년 11월 25일", "PACK-H7")), False),
])
def test_window_is_ignored_only_when_no_other_request_uses_it(
    question: str, asked: tuple[Asked, ...], ignored: bool,
) -> None:
    result = graph(question, TC, *_asked(*asked))
    period = only(result, "registration").period
    assert period.start.status == period.end.status == SlotStatus.ABSENT and bool(period.start.evidence) == ignored
    assert all(need.period.start.status == SlotStatus.FIXED for need in result.needs if need.intent == "communications")


@pytest.mark.parametrize(("question", "asked"), [
    ("LINE-NEON의 등록 IP가 있더라도 등록 포트가 비어 있나요?", ("registration", "LINE-NEON의", "LINE-NEON")),
    ("어떤 순서로 항목을 구별하면 되나요?", ("explain", "어떤 순서로", "")),
    ("LINE-NEON의 운영 관측값을 볼 수 없으면 그 점도 알려 주세요.", ("operational", "LINE-NEON의", "LINE-NEON")),
    # TC-0065
    (_question_and_needs("TC-0065")[0], ("registration", "설비 EQP-R313", "EQP-R313")),
    # TC-0202
    (_question_and_needs("TC-0202")[0], ("communications", "EQP-L731의", "EQP-L731")),
])
def test_explanation_or_own_result_is_not_an_execution_condition(question: str, asked: Asked) -> None:
    need, = graph(question, TC, *_asked(asked)).needs
    assert need.conditions == ()


@pytest.mark.parametrize(("question", "asked", "selector", "offset"), [
    ("11월 11일 오전 8시부터 9시까지 LINE-NEON의 마지막 통신 시각을 확인해 주세요. 그 시각부터 12분 뒤까지 DLQ를 보여 주세요.",
     (("communications", "11월 11일 오전", "LINE-NEON", "T1"), ("dlq", "그 시각부터 12분", "LINE-NEON", "앞결과")),
     Selector.LATEST, 12),
    ("11월 11일 오전 8시부터 9시까지 LINE-NEON의 첫 통신 시각을 확인해 주세요. 그때부터 7분 후까지 DLQ를 보여 주세요.",
     (("communications", "11월 11일 오전", "LINE-NEON", "T1"), ("dlq", "그때부터 7분", "LINE-NEON", "앞결과")),
     Selector.EARLIEST, 7),
    # TC-0757
    (_question_and_needs("TC-0757")[0],
     (("communications", "2026년 11월 15일", "SEAL-RUSH", "T1"), ("communications", "그 시각부터 20분", "SEAL-RUSH", "앞결과")),
     Selector.LATEST, 20),
])
def test_one_temporal_value_supplies_two_edges(question: str, asked: tuple[Asked, ...], selector: Selector, offset: int) -> None:
    producer, consumer = graph(question, TC, *_asked(*asked)).needs
    assert consumer.period.start.dependency == Dependency(producer.id, "occurredAt", selector, 0)
    assert consumer.period.end.dependency == Dependency(producer.id, "occurredAt", selector, offset)


@pytest.mark.parametrize(("question", "target", "day", "hour", "duration"), [
    ("어제 LINE-NEON의 오전 8시부터 9시까지 통신 건수를 알려 주세요.", "LINE-NEON", 13, 8, 60),
    ("그제 LINE-NEON과의 오후 2시부터 3시까지 통신 건수를 알려 주세요.", "LINE-NEON", 12, 14, 60),
])
def test_relative_day_narrows_to_its_clock_window(question: str, target: str, day: int, hour: int, duration: int) -> None:
    need, = graph(question, TC, row(question, "communications", target)).needs
    assert _window(need) == (_december(day, hour), _december(day, hour) + timedelta(minutes=duration))


@pytest.mark.parametrize(("question", "asked", "hour"), [
    ("11월 12일 오전 8시부터 9시까지 LINE-NEON의 통신 건수를 알려 주세요. 이 시간에 DLQ도 보여 주세요.",
     (("communications", "11월 12일 오전", "LINE-NEON"), ("dlq", "이 시간에 DLQ도", "LINE-NEON")), 8),
    ("11월 12일 오전 8시부터 9시까지 LINE-NEON의 통신 건수와 그때 DLQ에 들어간 항목을 알려 주세요.",
     (("communications", "11월 12일 오전", "LINE-NEON", "T1"), ("dlq", "그때 DLQ에 들어간", "LINE-NEON", "T1")), 8),
    # TC-0634
    (_question_and_needs("TC-0634")[0],
     (("communications", "PUMP-MINT에", "PUMP-MINT"), ("dlq", "이 시간에 데드레터", "PUMP-MINT")), 16),
    # TC-0871
    (_question_and_needs("TC-0871")[0], (("communications", "그 장비의 2026년", "", "T1"), ("dlq", "그때 DLQ에 들어간", "", "T1")), 14),
])
def test_local_time_reference_reuses_the_text_window(question: str, asked: tuple[Asked, ...], hour: int) -> None:
    need = only(graph(question, TC, *_asked(*asked)), "dlq")
    assert _window(need) == (at(12, hour), at(12, hour + 1))
    assert need.period.start.source == need.period.end.source == Source.EXPLICIT


def test_header_uses_only_registered_intents_and_outputs():
    header = workflow("header")
    question = "어제 오전 8시부터 9시까지 LINE-NEON의 통신 기록을 보여 주세요."
    context = ApprovedContext((), ZONE, _REFERENCE)
    text = analyze_text(question, header, ZONE, _REFERENCE)
    scope = text.clauses[0]
    draft = Draft("header", "communications", tuple(item.id for item in text.mentions), scope.id, scope.span, Origin.TERM)
    result = resolve_period(draft, (draft,), text, context, header)
    assert result.start.value == _december(13, 8)
    assert result.end.value == _december(13, 9)
    assert resolve_selectors(draft, text, header) == ()
    assert resolve_conditions(draft, (draft,), text, header) == ()


@pytest.mark.parametrize(("question", "asked", "timed", "window"), [
    # TC-0711
    (_question_and_needs("TC-0711")[0],
     (("dlq", "ETCH-VINE에서", "ETCH-VINE"), ("demoScenario", "데모 실행 결과가", "ETCH-VINE"),
      ("connection", "연결 여부와", "ETCH-VINE"), ("operational", "지금 처리하는 작업", "ETCH-VINE")),
     "dlq", (at(26, 15), at(26, 16))),
    ("LINE-NEON에서 11월 8일 오전 10시부터 11시까지 DLQ로 간 항목과 데모 실행 결과도 알려 주세요.",
     (("dlq", "LINE-NEON에서", "LINE-NEON"), ("demoScenario", "데모 실행 결과도", "LINE-NEON")), "dlq", (at(8, 10), at(8, 11))),
    ("11월 9일 14시부터 15시까지 LINE-CEDAR의 통신 건수와 연결 여부를 알려 주세요.",
     (("communications", "11월 9일 14시", "LINE-CEDAR"), ("connection", "연결 여부를", "LINE-CEDAR")),
     "communications", (at(9, 14), at(9, 15))),
    # TC-0692
    (_question_and_needs("TC-0692")[0],
     (("communications", "WAFER-FLINT의", "WAFER-FLINT"), ("connection", "마지막 연결 상태와", "WAFER-FLINT"),
      ("operational", "현재 LOT도", "WAFER-FLINT")), "communications", (at(2, 10), at(2, 11))),
    ("LINE-CEDAR의 첫 통신 시각과 건수를 어제 오후 2시부터 3시까지 확인하고, 등록 포트도 알려 주세요.",
     (("communications", "LINE-CEDAR의", "LINE-CEDAR"), ("registration", "등록 포트도", "LINE-CEDAR")),
     "communications", (_december(13, 14), _december(13, 15))),
])
def test_window_stays_with_the_timed_request(question: str, asked: tuple[Asked, ...], timed: str,
                                             window: tuple[datetime, datetime]) -> None:
    result = graph(question, TC, *_asked(*asked))
    assert [need.intent for need in result.needs] == [item[0] for item in asked]
    assert _window(only(result, timed)) == window
    for need in result.needs:
        if need.intent != timed:
            assert need.period.start.status == need.period.end.status == SlotStatus.ABSENT


def test_window_directly_modifying_a_query_without_a_period_is_ignored() -> None:
    question = "11월 8일 오전 10시부터 11시까지 LINE-NEON의 데모 실행 결과를 알려 주세요."
    need, = graph(question, TC, row(question, "demoScenario", "LINE-NEON")).needs
    assert need.period.start.status == need.period.end.status == SlotStatus.ABSENT and need.period.start.evidence


def test_header_window_applies_to_two_registered_timed_requests() -> None:
    question = "11월 8일 오전 10시부터 11시까지 DEVICE-ALPHA의 통신 건수와 DLQ 항목을 알려 주세요."
    result = graph(question, workflow("header"), row(question, "communications", "DEVICE-ALPHA"),
                   row("DLQ 항목을", "dlq", "DEVICE-ALPHA"))
    assert [need.intent for need in result.needs] == ["communications", "dlq"]
    for need in result.needs:
        assert _window(need) == (at(8, 10), at(8, 11))
        assert need.period.start.source == need.period.end.source == Source.EXPLICIT


def test_explicit_range_after_a_producer_is_not_an_offset() -> None:
    question = ("11월 11일 오전 8시부터 9시까지 LINE-NEON의 첫 통신 시각을 보여 주세요. "
                "11월 11일 오전 10시부터 11시까지의 DLQ 항목도 확인해 주세요.")
    result = graph(question, TC, row(question, "communications", "LINE-NEON", times=("T1",)),
                   row("11월 11일 오전 10시", "dlq", "LINE-NEON", times=("T2",)))
    need = only(result, "dlq")
    assert need.period.start.source == need.period.end.source == Source.EXPLICIT
    assert _window(need) == (at(11, 10), at(11, 11))


def test_a_separate_date_does_not_narrow_the_previous_day() -> None:
    question = ("어제 LINE-NEON의 통신 건수를 확인해 주세요. "
                "오늘 오전 8시부터 9시까지 LINE-NEON의 DLQ도 보여 주세요.")
    first, second = graph(question, TC, row(question, "communications", "LINE-NEON", times=("T1",)),
                          row("오늘 오전 8시부터", "dlq", "LINE-NEON", times=("T2",))).needs
    assert _window(first) == (_december(13, 0), _december(14, 0))
    assert _window(second) == (_december(14, 8), _december(14, 9))


@pytest.mark.parametrize(("phrase", "kind", "source"), [
    ("직전 조회 기간의 LINE-NEON DLQ도", RefKind.HISTORY, Source.HISTORY),
    ("이 기간에 LINE-NEON의 DLQ도", RefKind.REQUEST, Source.REQUEST),
])
def test_approved_period_reference_does_not_reuse_the_text_window(phrase: str, kind: RefKind, source: Source) -> None:
    question = f"11월 11일 오전 8시부터 9시까지 LINE-NEON의 통신 건수를 보여 주세요. {phrase} 확인해 주세요."
    context = ApprovedContext((_period_ref(kind, at(10, 6), at(10, 7)),), ZONE, _REFERENCE)
    result = graph(question, TC, row(question, "communications", "LINE-NEON"), row(phrase, "dlq", "LINE-NEON"),
                   approved=context)
    need = only(result, "dlq")
    assert need.period.start.source == need.period.end.source == source
    assert _window(need) == (at(10, 6), at(10, 7))


@pytest.mark.parametrize(("question", "asked"), [
    ("LINE-NEON이 연결됨으로 확인되면 현재 작업 번호를 보여 주세요.",
     (("connection", "LINE-NEON이", "LINE-NEON"), ("operational", "현재 작업 번호를", "LINE-NEON"))),
    ("LINE-NEON이 연결됨으로 확인되면 어제 첫 통신 시각을 알려 주세요.",
     (("connection", "LINE-NEON이", "LINE-NEON"), ("communications", "어제 첫 통신", "LINE-NEON"))),
])
def test_a_known_predicate_controls_the_consumer(question: str, asked: tuple[Asked, ...]) -> None:
    producer, consumer = graph(question, TC, *_asked(*asked)).needs
    condition, = consumer.conditions
    assert (condition.producer, condition.output, condition.equals) == (producer.id, "connectionState", "ONLINE")


@pytest.mark.parametrize(("question", "asked", "hours"), [
    # TC-0237
    (_question_and_needs("TC-0237")[0],
     (("communications", "어제 EQP-L770의", "EQP-L770", "T1"), ("communications", "EQP-L771의", "EQP-L771", "T1")), ((0, 24), (0, 24))),
    ("어제 LINE-NEON의 첫 통신 시각과 LINE-CEDAR의 통신 건수를 각각 보여 주세요.",
     (("communications", "어제 LINE-NEON의", "LINE-NEON", "T1"), ("communications", "LINE-CEDAR의", "LINE-CEDAR", "T1")), ((0, 24), (0, 24))),
    ("어제 오전 6시부터 7시까지 LINE-NEON의 통신 건수와 "
     "오전 8시부터 9시까지 LINE-CEDAR의 마지막 통신 시각을 알려 주세요.",
     (("communications", "어제 오전 6시부터", "LINE-NEON", "T1"), ("communications", "오전 8시부터", "LINE-CEDAR", "T2")),
     ((6, 7), (8, 9))),
])
def test_leading_window_shared_by_coordinated_targets(question: str, asked: tuple[Asked, ...],
                                                      hours: tuple[tuple[int, int], tuple[int, int]]) -> None:
    needs = graph(question, TC, *_asked(*asked)).needs
    midnight = _december(13, 0)
    assert [_window(need) for need in needs] == [
        (midnight + timedelta(hours=start), midnight + timedelta(hours=end)) for start, end in hours]


def test_suffix_window_does_not_cross_an_independent_predicate() -> None:
    question = "LINE-NEON의 현재 등록 포트와 구분해서 어제 조사한 이유를 적어 주세요."
    text = analyze_text(question, TC, ZONE, _REFERENCE)
    scope = area(question, "현재 등록 포트")
    clause = next(item for item in text.clauses if item.span.covers(scope))
    anchors = tuple(item.id for item in text.of_type(MentionType.INTENT) if scope.covers(item.span))
    draft = Draft("registration", "registration", anchors, clause.id, scope, Origin.TERM)
    context = ApprovedContext((), ZONE, _REFERENCE)
    period = resolve_period(draft, (draft,), text, context, TC)
    assert period.start.status == period.end.status == SlotStatus.ABSENT


@pytest.mark.parametrize(("question", "target", "status"), [
    # TC-0255
    (_question_and_needs("TC-0255")[0], "EQP-L796", SlotStatus.INVALID),
    ("LINE-NEON의 통신 건수를 11월 1일 오전 8시부터 12월 2일 오전 8시 1분까지 보여 주세요.", "LINE-NEON", SlotStatus.INVALID),
    ("LINE-NEON의 통신 건수를 11월 1일 오전 8시부터 12월 2일 오전 8시까지 보여 주세요.", "LINE-NEON", SlotStatus.FIXED),
])
def test_absolute_window_at_and_above_registered_maximum(question: str, target: str, status: SlotStatus) -> None:
    need, = graph(question, TC, row(question, "communications", target)).needs
    assert need.period.start.status == need.period.end.status == status
    assert need.period.start.value is not None and need.period.end.value is not None
    assert need.period.end.value - need.period.start.value == timedelta(
        minutes=TC.intents[need.intent].max_minutes + (status == SlotStatus.INVALID))


def test_header_coordinated_targets_use_the_registered_target_type() -> None:
    question = "어제 DEVICE-ALPHA의 첫 통신 시각과 DEVICE-BRAVO의 통신 건수를 각각 보여 주세요."
    needs = graph(question, workflow("header"), row(question, "communications", "DEVICE-ALPHA", times=("T1",)),
                  row("DEVICE-BRAVO의", "communications", "DEVICE-BRAVO", times=("T1",))).needs
    assert [need.target.value for need in needs] == ["DEVICE-ALPHA", "DEVICE-BRAVO"]
    assert all(_window(need) == (_december(13, 0), _december(14, 0)) for need in needs)


def test_explicit_end_date_from_previous_clause_is_preserved() -> None:
    # TC-0780
    question, _ = _question_and_needs("TC-0780")
    producer, consumer = graph(question, TC, row(question, "communications", "SORT-CORAL", times=("T1",)),
                               row("이 시각부터 14시까지", "dlq", "BURN-SHELL", times=("앞결과",))).needs
    assert consumer.period.start.dependency == Dependency(producer.id, "occurredAt", Selector.EARLIEST, 0)
    assert (consumer.period.end.source, consumer.period.end.value) == (Source.EXPLICIT, at(2, 14))


@pytest.mark.parametrize(("question", "target", "selector"), [
    # TC-0202
    (_question_and_needs("TC-0202")[0], "EQP-L731", Selector.EARLIEST),
    ("LINE-NEON의 어제 통신 기록에 S2F41이 있다면 마지막 발생 시각을 알려 주세요.", "LINE-NEON", Selector.LATEST),
    ("어제 LINE-CEDAR의 통신 로그에 S1F1이 있다면 최초 발생 시각을 확인해 주세요.", "LINE-CEDAR", Selector.EARLIEST),
    ("LINE-NEON의 어제 통신 기록이 없으면 없다고 표시하고, 있으면 첫 발생 시각을 알려 주세요.", "LINE-NEON", Selector.EARLIEST),
])
def test_own_result_existence_preserves_query_and_selector(question: str, target: str, selector: Selector) -> None:
    need, = graph(question, TC, row(question, "communications", target)).needs
    assert _window(need) == (_december(13, 0), _december(14, 0))
    assert tuple(item.value for item in need.selectors) == (selector,)
    assert need.conditions == ()


@pytest.mark.parametrize(("question", "asked"), [
    # TC-0862
    (_question_and_needs("TC-0862")[0], (("operational", "HEAT-PALM의", "HEAT-PALM"), ("communications", "통신 기록이 둘 다", "HEAT-PALM"))),
    ("LINE-NEON의 오늘 운영 상태와 통신 건수가 필요하지만 어느 기간으로 볼지는 아직 정하지 않았어요. 알려 주세요.",
     (("operational", "LINE-NEON의", "LINE-NEON"), ("communications", "통신 건수가 필요", "LINE-NEON"))),
])
def test_today_snapshot_does_not_supply_an_undecided_window(question: str, asked: tuple[Asked, ...]) -> None:
    snapshot, read = graph(question, TC, *_asked(*asked)).needs
    assert snapshot.period.start.status == snapshot.period.end.status == SlotStatus.ABSENT
    assert read.period.start.status == read.period.end.status == SlotStatus.UNRESOLVED


def test_header_boundary_selector_is_not_a_display_output() -> None:
    header = workflow("header")
    question = "DEVICE-ALPHA의 첫 통신 시각부터 9시까지 통신 건수를 보여 주세요."
    text = analyze_text(question, header, ZONE, _REFERENCE)
    (value,) = text.of_type(MentionType.VALUE)
    assert isinstance(value.payload, ValueTerm) and value.payload.edge == ValueEdge.FROM
    draft = Draft("count", "communications", (value.id,), value.clause, text.clause(value.clause).span, Origin.TERM)
    assert resolve_selectors(draft, text, header) == ()
