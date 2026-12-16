from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import workflow

from nori_ai_broker.registration import ConditionRule
from nori_ai_broker.understanding.slot_period import (
    resolve_conditions, resolve_period, resolve_selectors, window_valid,
)
from nori_ai_broker.understanding.types import (
    NONE_OPTION, ApprovedContext, Clause, ClauseMood, Condition, ConditionTerm, ContextRef,
    DecidedBy, DecisionType, Dependency, DistributiveKind, DistributiveTerm, Draft, Mention,
    MentionType, OffsetStatus, Origin, OutputState, OutputTerm, ParseStatus, Payload, PeriodEdge, PeriodKind,
    PeriodSlots, PeriodTerm,
    RefKind, RefTag, Resolution, Selector, SlotStatus, Source, Span, TargetKind, TargetTerm, TextAnalysis,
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

    def resolve(self, draft: Draft, refs: tuple[ContextRef, ...] = (),
                answers: dict[str, tuple[str, ...]] | None = None) -> Resolution[PeriodSlots]:
        return resolve_period(
            draft, tuple(self.drafts), self.text, ApprovedContext(refs, ZONE.key, at(30, 12)),
            TC, {} if answers is None else answers,
        )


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
    supplied = case.resolve(producer).slot
    assert supplied.start.value == at(9, 6)
    assert supplied.end.evidence == (period,)
    slots = case.resolve(consumer).slot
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
    slots = case.resolve(consumer).slot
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
    slots = case.resolve(consumer).slot
    assert slots.start.dependency == dep(one, Selector.EARLIEST)
    assert slots.end.dependency == dep(two, Selector.EARLIEST)
    assert case.resolve(two).slot.start.value == at(25, 9)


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
    slots = case.resolve(consumer).slot
    assert slots.start.dependency == dep(producer, Selector.LATEST)
    assert slots.end.value == at(27, 15)
    assert case.resolve(other).slot.start.status == SlotStatus.ABSENT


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
    assert case.resolve(producer).slot.start.evidence == (yesterday,)
    slots = case.resolve(consumer).slot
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
    period = case.resolve(consumer).slot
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
    assert case.resolve(consumer).slot.start.dependency == dep(producer, Selector.EARLIEST)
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
    slots = case.resolve(consumer, (ref,)).slot
    assert (slots.start.source, slots.start.value, slots.start.ref) == (Source(kind.value), at(11, 7), "r1")
    assert slots.start.evidence == (start, ref.id)
    missing = case.resolve(consumer).slot
    assert missing.start.status == SlotStatus.UNRESOLVED
    assert missing.end.dependency == dep(producer, Selector.LATEST)
    if kind == PeriodKind.HISTORY:
        assert case.resolve(producer).slot.start.status == SlotStatus.FIXED
    duplicate = replace(ref, id="r2")
    assert case.resolve(consumer, (ref, duplicate)).slot.start.status == SlotStatus.UNRESOLVED


def test_context_end_uses_reference_end():
    case = Case("어제 오전 8시부터 이 기간 끝까지 DLQ를 보여 주세요.")
    case.period("어제 오전 8시부터", at(19, 8), edge=PeriodEdge.FROM)
    end = case.period("이 기간 끝까지", edge=PeriodEdge.TO, kind=PeriodKind.REQUEST)
    draft = case.draft("dlq", "DLQ")
    ref = ContextRef("r1", RefKind.REQUEST, RefTag.PERIOD, None, None, (at(19, 9), at(19, 10)), None, (), (), (), 1)
    slot = case.resolve(draft, (ref,)).slot.end
    assert (slot.value, slot.source, slot.evidence, slot.ref) == (at(19, 10), Source.REQUEST, (end, "r1"), "r1")


def test_leading_period_shared_by_coordinated_outputs():
    case = Case("어제 통신 건수와 DLQ 항목을 보여 주세요.")
    period = case.period("어제", at(19, 0), at(20, 0))
    first = case.draft("communications", "어제 통신 건수", period)
    second = case.draft("dlq", "DLQ 항목")
    for draft in (first, second):
        slots = case.resolve(draft).slot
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
    assert case.resolve(one).slot.start.value == at(20, 9)
    assert case.resolve(two).slot.start.value == at(20, 11)
    slots = case.resolve(consumer).slot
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
    slots = case.resolve(consumer).slot
    assert slots.start.dependency == dep(producer, Selector.LATEST)
    assert slots.end.dependency == dep(producer, Selector.LATEST, 10)
    assert case.resolve(operand).slot.start.value == at(20, 13)
    assert case.resolve(operand).slot.end.value == at(20, 13, 10)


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
    slots = case.resolve(consumer).slot
    assert (slots.start.status, slots.start.evidence) == (SlotStatus.INVALID, (start,))
    assert slots.end.dependency == dep(producer, Selector.LATEST)
    assert case.resolve(producer).slot.start.status == SlotStatus.FIXED
    assert case.resolve(ip).slot.start.status == SlotStatus.ABSENT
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
    slots = case.resolve(consumer).slot
    assert slots.start.dependency == dep(producer, Selector.EARLIEST)
    assert slots.end.status == SlotStatus.INVALID
    assert case.resolve(other).slot.end.status == SlotStatus.ABSENT


def test_certain_reversal_uses_exclusive_producer_end():
    # TC-0882
    case = Case("2026년 11월 7일 09시부터 10시까지 MIX-SPINDLE의 통신 첫 시각을 알아보고, 그 시각을 종료로 같은 날 10시를 시작으로 설정해 DLQ를 조회해 주시겠어요?")
    initial = case.period("2026년 11월 7일 09시부터 10시까지", at(7, 9), at(7, 10))
    earliest = case.value("통신 첫 시각", Selector.EARLIEST)
    end = case.value("그 시각을 종료로", edge=ValueEdge.TO, anaphor=True)
    start = case.period("같은 날 10시", at(7, 10), relative_to=initial, edge=PeriodEdge.POINT)
    producer = case.draft("communications", "MIX-SPINDLE의 통신 첫 시각", earliest)
    consumer = case.draft("dlq", "그 시각을 종료로 같은 날 10시를 시작으로 설정해 DLQ", start, end)
    slots = case.resolve(consumer).slot
    assert slots.start.status == SlotStatus.FIXED
    assert (slots.end.status, slots.end.source) == (SlotStatus.INVALID, Source.DEPENDENCY)
    assert case.resolve(producer).slot.end.status == SlotStatus.FIXED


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
        slots = case.resolve(operand).slot
        assert slots.start.evidence == slots.end.evidence == (mention,)
    assert case.resolve(connection).slot.start.status == SlotStatus.ABSENT


@pytest.mark.parametrize("case_id", ["TC-0775", "TC-0776"])
def test_only_conditional_consumer_is_held(case_id):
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
        Condition(producer.id, "connectionState", value, False, SlotStatus.HELD, (condition,)),
    )
    for draft in (producer, separate):
        assert resolve_conditions(draft, tuple(case.drafts), case.text, TC) == ()
    rule = ConditionRule("connection", (predicate,), "connectionState", value)
    registration = replace(TC, intents={**TC.intents, intent: replace(TC.intents[intent], conditions=(rule,))})
    assert resolve_conditions(consumer, tuple(case.drafts), case.text, registration) == (
        Condition(producer.id, "connectionState", value, True, SlotStatus.FIXED, (condition,)),
    )


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize(
    ("output", "value", "producer_count"),
    [(None, None, 1), (("connection", "connectionState"), None, 1),
     (("connection", "connectionState"), "ONLINE", 0), (("connection", "connectionState"), "ONLINE", 2)],
    ids=["no-predicate", "no-value", "no-producer", "ambiguous-producer"],
)
def test_incomplete_condition_keeps_known_fields_and_is_local(
    registered: bool, output: tuple[str, str] | None, value: str | None, producer_count: int,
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
    registration = TC
    if registered:
        rule = ConditionRule("connection", (predicate,), "connectionState", "ONLINE")
        intent = replace(TC.intents["operational"], conditions=(rule,))
        registration = replace(TC, intents={**TC.intents, "operational": intent})

    producer_id = producers[0].id if producer_count == 1 and output is not None else None
    status = SlotStatus.UNRESOLVED if registered else SlotStatus.HELD
    assert resolve_conditions(consumer, tuple(case.drafts), case.text, registration) == (
        Condition(producer_id, output[1] if output else None, value, registered, status, (mention,)),
    )
    for draft in (*producers, independent):
        assert resolve_conditions(draft, tuple(case.drafts), case.text, registration) == ()


def test_period_decision_is_closed_and_preserves_provenance():
    case = Case("어제나 오늘 통신을 보여 주세요.")
    yesterday = case.period("어제", at(19, 0), at(20, 0))
    today = case.period("오늘", at(20, 0), at(21, 0))
    draft = case.draft("communications", "통신")
    pending = case.resolve(draft)
    (point,) = pending.points
    assert (point.key, point.type, point.subject, point.multiple) == (
        f"{draft.id}/period", DecisionType.PERIOD_ATTACHMENT, draft.id, False,
    )
    assert tuple(option.value for option in point.options) == (yesterday, today, NONE_OPTION)
    assert pending.slot.start.status == SlotStatus.UNRESOLVED
    chosen = case.resolve(draft, answers={point.key: (today,)})
    assert chosen.points == ()
    assert (chosen.slot.start.value, chosen.slot.end.value) == (at(20, 0), at(21, 0))
    assert chosen.slot.start.status == chosen.slot.end.status == SlotStatus.CHOSEN
    assert chosen.slot.end.decided_by == DecidedBy.MODEL_CHOICE
    assert chosen.slot.end.evidence == (today, point.key)
    rejected = case.resolve(draft, answers={point.key: (NONE_OPTION,)})
    assert rejected.points == ()
    assert rejected.slot.start.status == SlotStatus.UNRESOLVED
    incompatible = case.resolve(draft, answers={point.key: ("m99",)})
    assert incompatible.points == ()
    assert incompatible.slot.start.status == SlotStatus.UNRESOLVED


def test_absent_invalid_unparsed_and_window_edges():
    case = Case("어제 권한하고 새벽쯤 DLQ를 보고, 통신도 보여 주세요.",
                "어제 권한하고", "새벽쯤 DLQ를 보고,", "통신도 보여 주세요.")
    period = case.period("어제", at(19, 0), at(20, 0))
    malformed = case.period("새벽쯤", status=ParseStatus.UNPARSED)
    permissions = case.draft("permissions", "권한")
    dlq = case.draft("dlq", "DLQ")
    comm = case.draft("communications", "통신")
    invalid = case.resolve(permissions).slot
    assert invalid.start.status == invalid.end.status == SlotStatus.INVALID
    assert invalid.start.evidence == (period,)
    assert case.resolve(dlq).slot.end.evidence == (malformed,)
    assert case.resolve(dlq).slot.end.status == SlotStatus.UNPARSED
    assert case.resolve(comm).slot.start.status == SlotStatus.UNRESOLVED
    assert window_valid(at(19, 0), at(19, 1), 60)
    assert not window_valid(at(19, 0), at(19, 1) + timedelta(microseconds=1), 60)
    assert not window_valid(at(19, 1), at(19, 1), 60)


def test_reference_with_multiple_producers_requires_a_modifier():
    one = "어제 A의 마지막 통신 시각을 알려 주세요."
    two = "오늘 B의 마지막 통신 시각을 알려 주세요."
    three = "그 마지막 시각부터 13시까지 DLQ를 보여 주세요."
    case = Case(f"{one} {two} {three}", one, two, three)
    a = case.value("마지막 통신 시각", Selector.LATEST)
    b = case.value("마지막 통신 시각", Selector.LATEST, after=len(one))
    boundary = case.value("그 마지막 시각부터", Selector.LATEST, edge=ValueEdge.FROM, anaphor=True)
    case.period("13시까지", end=at(20, 13), edge=PeriodEdge.TO)
    first = case.draft("communications", one, a)
    second = case.draft("communications", two, b)
    consumer = case.draft("dlq", three, boundary)
    (point,) = case.resolve(consumer).points
    assert point.type == DecisionType.PERIOD_ATTACHMENT
    assert tuple(option.value for option in point.options) == (first.id, second.id, NONE_OPTION)
    chosen = case.resolve(consumer, answers={point.key: (second.id,)})
    assert chosen.points == ()
    assert chosen.slot.start.dependency == dep(second, Selector.LATEST)
    assert (chosen.slot.start.status, chosen.slot.start.decided_by) == (SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE)
    assert chosen.slot.end.status == SlotStatus.FIXED
    assert case.resolve(consumer, answers={point.key: (NONE_OPTION,)}).slot.start.status == SlotStatus.UNRESOLVED
    mention = case.mentions[2]
    case.mentions[2] = Mention(mention.id, mention.type, mention.span, mention.clause,
                               ValueTerm((), None, OffsetStatus.NONE, None, ValueEdge.FROM, True, None))
    unresolved = case.resolve(consumer)
    assert unresolved.points == ()
    assert unresolved.slot.start.status == SlotStatus.UNRESOLVED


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
    slots = case.resolve(consumer).slot
    assert slots.start.status == SlotStatus.UNRESOLVED
    assert slots.start.source == Source.NONE
    assert slots.end.value == at(20, 13)
