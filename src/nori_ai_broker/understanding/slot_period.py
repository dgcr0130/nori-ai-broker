"""기간 귀속·경계 출처·의존·조건·표시 selector를 해석합니다(analysis-v5.md 6.5, 6.6, 6.8)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..registration import IntentRule, WorkflowRegistration
from .mentions import called_as
from .types import (
    SPECIAL_INTENTS, ApprovedContext, Clause, ClauseMood, Condition, ConditionTerm,
    DecidedBy, Dependency, DistributiveKind, DistributiveTerm, Draft, IntentTerm,
    Mention, MentionType, NonRequestReason, OffsetStatus, Origin, OutputState, OutputTerm, ParseStatus,
    PeriodEdge, PeriodKind, PeriodSlots, PeriodTerm, RefKind, RefTag, Selector, SlotStatus, SlotValue, Source,
    Span, TargetKind, TargetTerm, TextAnalysis, ValueEdge, ValueTerm,
)

_INDEPENDENT = frozenset({DistributiveKind.SEPARATE, DistributiveKind.REGARDLESS})
_EXCLUDED = frozenset({
    NonRequestReason.EXCLUDED, NonRequestReason.QUOTED, NonRequestReason.NEGATED,
    NonRequestReason.CANCELLED, NonRequestReason.COMPLETED, NonRequestReason.PRESENTATION,
})
_START_EDGES = frozenset({PeriodEdge.FROM, PeriodEdge.WINDOW})
_END_EDGES = frozenset({PeriodEdge.TO, PeriodEdge.WINDOW})
_COORDINATOR = re.compile(r"\s*(?:와|과|및|하고|랑|[·,])\s*")
_POINT_ROLE = re.compile(r"\s*(?:을|를)?\s*(시작|종료|끝)(?:\s*(?:시각|시점))?\s*(?:으로|로)")
_SENTENCE_END = re.compile(r"[!?。\n]|\.(?!\d)")
_INDEPENDENT_PREFIX = re.compile(r"\s*(?:별개로|별도로|따로|또한|또|현재|지금|최근)\s")
_NEW_SCOPE = re.compile(r"(?:^|\s)(?:현재|지금|별개로|별도로|따로|또|그리고|같은\s+\S+의|[이그]\s+\S+의)")
_NEW_POSSESSOR = re.compile(r"(?:^|\s)(?:[제내]|우리)\s|\s\S+의\s")
_JOIN = re.compile(r"(?:와|과|랑|하고|,|·)(?=\s|$)|(?:^|\s)및\s")
_SCOPE_CONNECTIVE = re.compile(r"[,;]|\S+(?:해서|아서|어서|면서|하고|[았었였했]고)(?=\s|$)")
_LOCAL_TIME = re.compile(
    r"(?<!\w)(?:그때|(?:이|그|같은|해당)\s*(?:시간대|시간|기간|구간))(?:에(?:서)?|의|을|를|은|는)?(?!\w)"
)
_SAME = r"(?:(?:정확히|완전히|서로)\s*)?(?:똑?같은|동일한|일치(?:하는|한))"
# "같은 시각 이후", "같은 항목은 빼고"처럼 그 시각 하나를 묻지 않는 말입니다.
_SAME_ONLY = r"(?!\s*(?:부터|까지|이후|이전|전후|앞뒤|무렵|쯤|경|대(?![가-힣])|전|후|뒤))(?![^,.?!]{0,16}?(?:빼고|빼\s*줘|제외|말고|아닌))"
# 시각 바로 뒤에 "과 발생 시각이 같은", "과 같은 시각의", "과 정확히 일치하는"이 이어지는 자리입니다. "과 같은 날"은 아닙니다.
_SAME_MOMENT = re.compile(
    rf"\s*(?:과|와|이?랑|하고)\s+(?:(?:[가-힣A-Za-z]+\s+){{0,2}}?[가-힣]*(?:시각|시점|시간)(?:이|도)?\s+{_SAME}(?!\s*(?:날|시간|기간|구간))"
    rf"|{_SAME}\s*(?:시각|시점)|(?:정확히|완전히)\s*(?:똑?같은|동일한|일치(?:하는|한))(?!\s*(?:날|시간|기간|구간))){_SAME_ONLY}"
)
_COMPARED_TIME = re.compile(r"(?:시각|시점|시간)이\s+$")
_SAME_AS_COMPARED = re.compile(rf"\s*(?:과|와|이?랑|하고)\s+{_SAME}{_SAME_ONLY}")
# 비교할 시각을 따로 적지 않고 앞에서 찾은 시각을 가리키는 "같은 시각에"입니다. "어제와 같은 시각"은 아닙니다.
_SAME_TIME = re.compile(rf"(?<![가-힣])(?<![과와랑]\s)(?<!정확히\s)(?:정확히\s*)?(?:똑?같은|동일한)\s*(?:시각|시점)(?=에|의|\s|$){_SAME_ONLY}")
# "그 시각부터 30분 동안의 건수와, 같은 30분 구간의 DLQ"처럼 앞 요구가 쓴 구간을 함께 쓰는 말입니다.
_SHARED_WINDOW = re.compile(r"(?<![가-힣])(?:똑?같은|동일한|그|해당)\s*(?:\d+\s*(?:초|분|시간)\s*)?(?:구간|기간|시간대|동안)")
_CONCESSION_END = re.compile(r"(?:더라도|[아어]도|돼도|해도)$")
_OFFSET_FROM_START = re.compile(r"부터\s*\d+\s*분(?:\s*\d+\s*초)?\s*(?:뒤|후)\s*까지$")
_PERIOD_NOUN = re.compile(r"(?:기간|시간대?|구간|범위)")
_UNDECIDED = re.compile(r"미정|(?:안|못)\s*(?:정|결정|선택)|(?:정하|정해지|결정하|결정되|선택하)지\s*(?:않|못)")
_EXISTENCE = re.compile(r"(?:있|없)(?:다면|으면)$")
# 기간 파서가 시각으로 바꾸지 못하는 말까지 모아, 질문이 기간을 말했는지만 가립니다. 넓게 잡아 틀리면 되묻습니다.
_UNIT = (r"(?:초|분|시|일|주|개월|달|월|분기|년|해)"
         r"(?=간|전|후|뒤|동안|부터|까지|에|의|치|내|이내|대|쯤|정도|경|짜리|이|은|는|을|를|만|로|날|반|째|[^가-힣]|$)")
_AFTER_EVENT = r"(?=에|의|부터|까지|로|마다|[^가-힣]|$)"
_PERIOD_WORD = re.compile("|".join((
    rf"(?<![A-Za-z\d_-])\d[\d.,]*\s*{_UNIT}",
    rf"(?<![가-힣])(?:한|두|세|네|다섯|여섯|일곱|여덟|아홉|열|열한|열두|반|몇)\s*(?:시간|(?!시){_UNIT})",
    r"(?<![가-힣])(?:한|두|세|네|다섯|여섯|일곱|여덟|아홉|열|열한|열두)\s*시(?=에|부터|까지|쯤|경|반|\s*\d)",
    r"며칠\s*(?:간|동안|전|사이|새|치)|하루|이틀|사흘|나흘|닷새|열흘|보름|일주일|반나절|종일",
    r"오늘|어제|그제|그저께|내일|모레|금일|전일|작일|당일|익일|전날|간밤|어젯밤|새벽|아침|오전|오후|저녁|정오|자정|야간|주간",
    r"(?<![가-힣])(?:밤|낮)(?=에|부터|까지|동안|[^가-힣]|$)",
    r"지난|저번|이번\s*(?:주|달|월|분기|해|년)|올해|작년|금년|금주|금월|전주|전월|당월|연초|연말|월초|월말|주초|주말|평일|[월화수목금토일]요일",
    r"방금|아까|앞서|요즘|요새|근래|최근\s*들어|얼마\s*전|동안|여태|(?:지금|현재|이제)까지|처음부터",
    r"(?<!에)이전(?!트)|이후|이래로|고\s*나서|직전|직후|전후|앞뒤|당시|그때",
    rf"(?<![가-힣])(?:그|이|해당|같은|동일한)\s*(?:시각|시점|시간|구간|날|때|무렵|즈음|뒤|후|전){_AFTER_EVENT}",
    rf"[가-힣]\s*(?:후|무렵|즈음){_AFTER_EVENT}|[가-힣]\s+(?:뒤|전|때){_AFTER_EVENT}|[가-힣](?<=[한된난은긴진친킨낸인])\s+다음{_AFTER_EVENT}",
    r"기간|시간대(?!별)|시간\s*범위|(?:조회|특정|일정)\s*구간|같은\s*(?:조건|범위)|똑같|동일하게|마찬가지",
    r"\d{1,2}:\d{2}|\d{4}\s*[-./]\s*\d{1,2}|(?<![\w./-])\d{1,2}\s*/\s*\d{1,2}(?![\w./-])",
    r"(?<![A-Za-z\d_-])\d+\s*(?:h|hrs?|d|w|m|mins?)(?![A-Za-z\d])",
    r"(?<![A-Za-z])(?:today|yesterday|tonight|last|past|previous|since|during|between|before|after|ago|hours?|minutes?|days?"
    r"|weeks?|months?|morning|afternoon|evening)(?![A-Za-z])",
)), re.I)
# "5시까지"처럼 오전인지 오후인지 말하지 않은 시각입니다.
_HALF_DAY_UNSAID = re.compile(r"(?<![\d:])(?:[1-9]|1[0-2])\s*시(?!간)")
_HALF_DAY_SAID = re.compile(r"새벽|아침|오전|낮|오후|저녁|밤")
# "1초 넘게 걸린"의 1초는 조회할 기간이 아니라 걸린 시간의 기준입니다.
_THRESHOLD = re.compile(r"\d[\d.,]*\s*(?:초|분|시간|ms|밀리초)\s*(?:을|를|이|가|보다)?\s*(?:넘|이상|이하|초과|미만|안에|이내|오래|길)[^,.?!]{0,6}?(?:걸[린리렸]|소요|지연|느[린리])"
                        r"|(?:걸린\s*시간|소요\s*시간|응답\s*시간|지연)(?:이|은|가|는)?\s*\d[\d.,]*\s*(?:초|분|시간|ms|밀리초)")
AROUND_MINUTES = 30  # "4시쯤"의 앞뒤로 읽는 분
_SECONDS = re.compile(r"(?<=분)\s*([0-5]?\d)\s*초(?!\s*(?:전|후|뒤|동안|간))")
# "4시쯤부터", "4시 이전", "4시대"처럼 그 시각의 앞뒤가 아닌 때를 가리키는 말입니다.
_NOT_AROUND = re.compile(r"\s*(?:쯤|경|정도|무렵|즈음|정각)?\s*(?:(?:이|직)?전(?!후|체)|(?:이|직)?후(?!보)|뒤|부터|까지|동안|(?:을|를|이|가)?\s*(?:넘|지나|지난))|대(?=에|의|를|는|로|\s|$)")
_SAME_AS_AROUND = re.compile(r"전후|앞뒤|[가-힣]\s*(?:무렵|즈음)|[가-힣]\s+때")  # 말한 시각과 같은 때를 다시 부르는 말
_TWO_INSTANTS = re.compile(r"(?:두|2\s*개의)\s*(?:시각|시점|시간)\s*사이")


def _empty[T](status: SlotStatus, evidence: tuple[str, ...] = (), source: Source = Source.NONE,
              decided_by: DecidedBy | None = None) -> SlotValue[T]:
    return SlotValue(None, source, status, decided_by, evidence, None, None)


def _period_term(mention: Mention) -> PeriodTerm:
    assert isinstance(mention.payload, PeriodTerm)
    return mention.payload


def _value_term(mention: Mention) -> ValueTerm:
    assert isinstance(mention.payload, ValueTerm)
    return mention.payload


def _period_edge(mention: Mention, text: TextAnalysis) -> PeriodEdge:
    edge = _period_term(mention).edge
    if edge == PeriodEdge.POINT and (role := _POINT_ROLE.match(text.question, mention.span.end)):
        return PeriodEdge.FROM if role[1] == "시작" else PeriodEdge.TO
    return edge


def _in_scope(mention: Mention, draft: Draft) -> bool:
    return mention.id in draft.anchors or (mention.clause == draft.clause and draft.span.covers(mention.span))


def _usable(mention: Mention, text: TextAnalysis) -> bool:
    return not any(
        item.reason in _EXCLUDED and (mention.id in item.mentions or item.span.covers(mention.span))
        for item in text.non_requests
    )


def _independent(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis) -> bool:
    for marker in text.of_type(MentionType.DISTRIBUTIVE, draft.clause):
        term = marker.payload
        assert isinstance(term, DistributiveTerm)
        if term.kind not in _INDEPENDENT or not _usable(marker, text):
            continue
        anchors = {other.id for other in drafts if marker.id in other.anchors}
        if anchors:
            if draft.id in anchors:
                return True
            continue
        if _in_scope(marker, draft):
            return True
        if any(_in_scope(marker, other) for other in drafts):
            continue
        peers = [other for other in drafts if other.clause == draft.clause and other.span.end <= marker.span.start]
        if peers and draft.span.end == max(other.span.end for other in peers):
            return True
    return False


def _instant_outputs(draft: Draft, value: ValueTerm, registration: WorkflowRegistration) -> tuple[str, ...]:
    rule = registration.intents.get(draft.intent)
    if rule is None:
        return ()
    return tuple(dict.fromkeys(
        name for intent, name in value.outputs
        if intent == draft.intent and name in rule.outputs and rule.outputs[name].kind == "instant"
    ))


def _requested_value_outputs(draft: Draft, value: Mention, text: TextAnalysis,
                             outputs: tuple[str, ...]) -> tuple[str, ...]:
    requested = {
        output for mention in text.of_type(MentionType.OUTPUT, value.clause)
        if mention.id in draft.anchors and mention.span.overlaps(value.span) and _usable(mention, text)
        and isinstance(mention.payload, OutputTerm) and mention.payload.state == OutputState.POSITIVE
        for intent, output in mention.payload.outputs if intent == draft.intent
    }
    return tuple(output for output in outputs if output in requested)


def _value_is_produced(draft: Draft, mention: Mention, text: TextAnalysis,
                       registration: WorkflowRegistration) -> bool:
    term = _value_term(mention)
    outputs = _instant_outputs(draft, term, registration)
    if term.anaphor or not outputs:
        return False
    if term.edge == ValueEdge.NONE or draft.origin == Origin.PRODUCER:
        return True
    if draft.span.end == mention.span.end and term.target_modifier in draft.anchors:
        return True
    # 등록 의도가 같아도 후속 건수 요구에 붙은 경계 시각은 그 요구의 출력이 아닙니다.
    return bool(_requested_value_outputs(draft, mention, text, outputs))


def _produced_values(draft: Draft, text: TextAnalysis, registration: WorkflowRegistration) -> tuple[Mention, ...]:
    return tuple(
        mention for mention in text.of_type(MentionType.VALUE)
        if mention.id in draft.anchors and _usable(mention, text)
        and _value_is_produced(draft, mention, text, registration)
    )


def _boundary_mentions(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
                       registration: WorkflowRegistration) -> tuple[Mention, ...]:
    produced = _produced_values(draft, text, registration)
    references = tuple(item.span for item in text.of_type(MentionType.PERIOD, draft.clause)
                       if _period_term(item).kind != PeriodKind.EXPLICIT and _usable(item, text))
    candidates = tuple(
        item for item in text.of_type(MentionType.VALUE)
        if (item.clause == draft.clause or item.id in draft.anchors)
        and _value_term(item).edge != ValueEdge.NONE and _usable(item, text)
        and item not in produced
        and not any(span.covers(item.span) for span in references)
    )
    scoped = tuple(item for item in candidates if _in_scope(item, draft))
    if scoped:
        return scoped
    if _SHARED_WINDOW.search(text.question, draft.span.start, draft.span.end):
        return tuple(item for item in candidates if item.span.end <= draft.span.start)
    return tuple(
        item for item in candidates
        if item.span.end <= draft.span.end and not any(
            other.id != draft.id and _in_scope(item, other)
            and item not in _produced_values(other, text, registration)
            for other in drafts
        )
    )


def _coordinated(first: Draft, second: Draft, text: TextAnalysis) -> bool:
    if first.clause != second.clause:
        return False
    shared = set(first.anchors).intersection(second.anchors)
    if any(text.mention(anchor).type == MentionType.OPERATION for anchor in shared):
        return True
    left, right = sorted((first.span, second.span))
    return left.end <= right.start and _COORDINATOR.fullmatch(text.question[left.end:right.start]) is not None


def _preceding_clause(draft: Draft, text: TextAnalysis) -> Clause | None:
    clause = text.clause(draft.clause)
    return max(
        (item for item in text.clauses if item.span.end <= clause.span.start),
        key=lambda item: item.span.end, default=None,
    )


def _topic(draft: Draft, text: TextAnalysis) -> Span | None:
    terms = [
        item.span for item in text.mentions if item.id in draft.anchors and item.clause == draft.clause
        and (item.type in (MentionType.INTENT, MentionType.OUTPUT)
             or isinstance(item.payload, ValueTerm) and item.payload.edge == ValueEdge.NONE)
    ]
    return Span(min(item.start for item in terms), max(item.end for item in terms)) if terms else None


def _coordination_gap(text: TextAnalysis, left: Span, right: Span, target_type: str) -> str:
    gap = text.question[left.end:right.start]
    modifiers = tuple(
        item for item in text.of_type(MentionType.TARGET)
        if left.end <= item.span.start and item.span.end < right.start and _usable(item, text)
        and isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT
        and item.payload.target_type == target_type and text.question[item.span.end] == "의"
    )
    if len(modifiers) != 1:
        return gap
    (modifier,) = modifiers
    # 등위 항의 등록 대상은 그 항의 주어만 바꾸므로 별개의 기간 수식으로 보지 않습니다.
    return text.question[left.end:modifier.span.start] + text.question[modifier.span.end + 1:right.start]


def undecided_periods(text: TextAnalysis) -> tuple[Span, ...]:
    """"시간대는 아직 안 정했어요"처럼 조회할 기간을 정하지 않았다고 적은 자리입니다."""
    found: list[Span] = []
    for clause in text.clauses:
        words = clause.span.text(text.question)
        for noun in _PERIOD_NOUN.finditer(words):
            if (undecided := _UNDECIDED.search(words, noun.end())) is not None:
                found.append(Span(clause.span.start + noun.start(), clause.span.start + undecided.end()))
    return tuple(found)


def _outside_names(text: TextAnalysis) -> str:
    """대상 이름을 가린 질문입니다. 이름에 든 글자는 기간이 아닙니다."""
    return _covered(text.question, (item.span for item in text.of_type(MentionType.TARGET)
                                    if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT))


def _covered(question: str, spans: Iterable[Span]) -> str:
    for span in spans:
        question = question[:span.start] + "·" * (span.end - span.start) + question[span.end:]
    return question


def _followers(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis) -> tuple[Span, ...]:
    """이 요구가 고른 시각을 "그때부터"처럼 이어받아 자기 기간으로 쓰는 뒤 요구의 구간입니다. 그 말은 이 요구의 기간이 아닙니다."""
    picked = [mention.span.end for mention in text.of_type(MentionType.VALUE) if mention.id in draft.anchors and draft.span.covers(mention.span)
              and _value_term(mention).selector is not None and not _value_term(mention).anaphor and _value_term(mention).edge == ValueEdge.NONE]
    if not picked:
        return ()
    return tuple(other.span for other in drafts if other.span.start >= draft.span.end and any(
        _value_term(mention).anaphor and other.span.covers(mention.span) for mention in text.of_type(MentionType.VALUE)))


def _period_spoken(text: TextAnalysis, followers: tuple[Span, ...]) -> bool:
    """질문이 기간이나 다른 조회의 시각을 말했는지 봅니다. 틀린 날짜와 해석하지 못한 말도 말한 것입니다."""
    if text.of_type(MentionType.PERIOD) or any(
        (term.anaphor or term.edge != ValueEdge.NONE) and not any(span.covers(mention.span) for span in followers)
        for mention in text.of_type(MentionType.VALUE) for term in (_value_term(mention),)
    ):
        return True
    words = _outside_names(text)
    words = _covered(words, (*followers, *(Span(*match.span()) for match in _THRESHOLD.finditer(words))))
    return _PERIOD_WORD.search(words) is not None


def default_period(rule: IntentRule, draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext) -> PeriodSlots | None:
    """질문이 기간을 전혀 말하지 않았을 때 쓰는 등록된 기본 기간입니다."""
    if rule.default_minutes is None or _period_spoken(text, _followers(draft, drafts, text)):
        return None
    end = context.reference_time
    return PeriodSlots(_default_edge(end - timedelta(minutes=rule.default_minutes)), _default_edge(end))


def _default_edge(value: datetime) -> SlotValue[datetime]:
    return SlotValue(value, Source.DEFAULT, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (), None, None)


def until_now(period: PeriodSlots, rule: IntentRule, text: TextAnalysis, context: ApprovedContext) -> PeriodSlots:
    """"어제 9시부터"처럼 시작만 말한 기간을 지금까지로 채웁니다. 끝을 말한 흔적이 있으면 확인하도록 비워 둡니다."""
    start = period.start
    if (start.source != Source.EXPLICIT or start.value is None or period.end != _empty(SlotStatus.UNRESOLVED)
            or start.value >= context.reference_time or _end_spoken(text)):
        return period
    end = _default_edge(context.reference_time)
    if window_valid(start.value, context.reference_time, rule.max_minutes):
        return PeriodSlots(start, end)
    return PeriodSlots(replace(start, status=SlotStatus.INVALID), replace(end, status=SlotStatus.INVALID))


def around_moment(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                  registration: WorkflowRegistration) -> PeriodSlots | None:
    """"4시쯤"처럼 시각 하나만 말한 요구가 읽을 그 앞뒤의 기간입니다. 다른 때나 앞 조회의 시각도 말했으면 확인하도록 비워 둡니다."""
    points = {item.id for item in text.of_type(MentionType.PERIOD)
              if _period_term(item).kind == PeriodKind.EXPLICIT and _period_edge(item, text) == PeriodEdge.POINT}
    if not points or _UNDECIDED.search(text.question):
        return None
    # 어느 요구에 붙는지는 "4시부터 5시까지"와 같은 규칙으로 정합니다.
    spread = replace(text, mentions=tuple(
        replace(item, payload=replace(_period_term(item), edge=PeriodEdge.WINDOW)) if item.id in points else item for item in text.mentions))
    attached = _attached_periods(draft, drafts, spread, registration)
    if len(attached) != 1 or attached[0].id not in points or _boundary_mentions(draft, drafts, text, registration):
        return None
    point = text.mention(attached[0].id)
    term, seconds = _period_term(point), _SECONDS.match(text.question, point.span.end)
    moment, _ = _dates(point, text, context.zone) if term.status == ParseStatus.VALUE else (None, None)
    after = Span(point.span.start, seconds.end()) if seconds else point.span
    if moment is None or _NOT_AROUND.match(text.question, after.end):
        return None
    words = _outside_names(text)
    words = _covered(words, (after, *(item.span for item in text.of_type(MentionType.PERIOD)), *_followers(draft, drafts, text),
                             *(Span(*match.span()) for match in _THRESHOLD.finditer(words))))
    scope = Span(0, len(words)) if len(drafts) == 1 else text.clause(draft.clause).span
    if any(_SAME_AS_AROUND.fullmatch(match[0]) is None for match in _PERIOD_WORD.finditer(scope.text(words))):
        return None
    moment += timedelta(seconds=int(seconds[1]) if seconds else 0)
    if moment > context.reference_time:
        return None
    evidence = (point.id,) if term.relative_to is None else (point.id, term.relative_to)
    start, end = (SlotValue(edge, Source.EXPLICIT, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, evidence, None, None)
                  for edge in (moment - timedelta(minutes=AROUND_MINUTES), min(moment + timedelta(minutes=AROUND_MINUTES), context.reference_time)))
    return PeriodSlots(start, end, True)


def _end_spoken(text: TextAnalysis) -> bool:
    periods = text.of_type(MentionType.PERIOD)
    if (any(_period_edge(item, text) not in _START_EDGES or _period_term(item).status == ParseStatus.UNPARSED for item in periods)
            or any(term.anaphor or term.edge != ValueEdge.NONE for term in map(_value_term, text.of_type(MentionType.VALUE)))):
        return True
    rest = _covered(_outside_names(text), (item.span for item in periods))
    return _UNDECIDED.search(rest) is not None or "까지" in rest or _PERIOD_WORD.search(rest) is not None


def _current_snapshot_day(period: Mention, draft: Draft, text: TextAnalysis, rule: IntentRule | None) -> bool:
    if (rule is None or rule.action != "READ" or "period" in rule.fields
            or period.span.text(text.question) != "오늘"):
        return False
    clause = text.clause(draft.clause)
    following = next((item for item in text.clauses if item.span.start >= clause.span.end), None)
    if following is None or following.mood == ClauseMood.REQUEST:
        return False
    tail = following.span.text(text.question)
    return bool(_PERIOD_NOUN.search(tail) and _UNDECIDED.search(tail))


def _local_period_owners(period: Mention, peers: tuple[Draft, ...], text: TextAnalysis,
                         registration: WorkflowRegistration) -> set[str]:
    topics = sorted(
        ((scope, draft) for draft in peers if (scope := _topic(draft, text)) is not None),
        key=lambda item: item[0],
    )
    if len(topics) < 2 or _period_edge(period, text) != PeriodEdge.WINDOW:
        return set()
    explicit = {draft.id for draft in peers if period.id in draft.anchors}
    if explicit:
        return explicit
    before = [index for index, (scope, _) in enumerate(topics) if scope.start < period.span.start]
    after = [index for index, (scope, _) in enumerate(topics) if scope.start >= period.span.end]
    if before and (not after or text.question[topics[before[-1]][0].end:period.span.start].rstrip().endswith("(")):
        return {topics[before[-1]][1].id}
    if not after:
        return set()
    first_scope, first = topics[after[0]]
    owners = {first.id}
    first_rule = registration.intents.get(first.intent)
    if before or _current_snapshot_day(period, first, text, first_rule):
        return owners
    # 문두의 구간은 같은 조회 범위에 속하는 등위 명사구까지만 공유합니다.
    for scope, peer in topics[after[0] + 1:]:
        if any(
            first_scope.end <= item.span.start and item.span.end <= scope.start and _usable(item, text)
            for item in text.of_type(MentionType.PERIOD, peer.clause)
        ):
            break
        if peer.intent == first.intent and (
            scope == first_scope or peer.origin == first.origin == Origin.OPERATION
        ):
            owners.add(peer.id)
            first_scope = scope
            continue
        gap = text.question[first_scope.end:scope.start]
        peer_rule = registration.intents.get(peer.intent)
        if peer.intent == first.intent and peer_rule is not None and peer_rule.target_type is not None:
            gap = _coordination_gap(text, first_scope, scope, peer_rule.target_type)
        between = gap + scope.text(text.question)
        if (first_rule is None or peer_rule is None or first_rule.action != peer_rule.action
                or ("period" in first_rule.fields and "period" not in peer_rule.fields)
                or _NEW_SCOPE.search(between) or _NEW_POSSESSOR.search(between) or _SENTENCE_END.search(between)
                or not _JOIN.search(gap)):
            break
        owners.add(peer.id)
        first_scope = scope
    return owners


def _recent_clauses(before: int, text: TextAnalysis) -> tuple[Clause, ...]:
    clauses = []
    for clause in reversed(text.clauses):
        if clause.span.end > before:
            continue
        if len(_SENTENCE_END.findall(text.question[clause.span.end:before])) > 1:
            break
        clauses.append(clause)
    return tuple(clauses)


def _complete_window(mention: Mention, text: TextAnalysis) -> bool:
    term = _period_term(mention)
    return (
        term.kind == PeriodKind.EXPLICIT and term.edge == PeriodEdge.WINDOW
        and term.start is not None and term.end is not None and term.start < term.end and _usable(mention, text)
    )


def _explicit_targets(mentions: tuple[Mention, ...]) -> set[tuple[str, str | None]]:
    return {(item.payload.target_type, item.payload.value) for item in mentions
            if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT}


def _background_clauses(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis) -> tuple[Clause, ...]:
    clause = text.clause(draft.clause)
    if clause.mood != ClauseMood.REQUEST or _INDEPENDENT_PREFIX.match(clause.span.text(text.question)):
        return ()
    clauses: list[Clause] = []
    next_clause = clause
    background_in_sentence = False
    claimed = {item.clause for item in drafts if item.id != draft.id}
    for previous in _recent_clauses(clause.span.start, text):
        crosses_sentence = bool(_SENTENCE_END.search(text.question[previous.span.end:next_clause.span.start]))
        if crosses_sentence:
            background_in_sentence = False
        next_clause = previous
        if previous.mood == ClauseMood.REQUEST:
            if previous.id in claimed or crosses_sentence:
                break
            if not background_in_sentence:
                continue
        elif previous.mood == ClauseMood.BACKGROUND:
            background_in_sentence = True
        else:
            continue
        clauses.append(previous)
    return tuple(clauses)


def _background_window(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis) -> Mention | None:
    targets = _explicit_targets(text.of_type(MentionType.TARGET, draft.clause))
    windows: list[Mention] = []
    for previous in _background_clauses(draft, drafts, text):
        previous_targets = _explicit_targets(text.of_type(MentionType.TARGET, previous.id))
        if targets and previous_targets and targets.isdisjoint(previous_targets):
            break
        windows.extend(item for item in text.of_type(MentionType.PERIOD, previous.id)
                       if _complete_window(item, text))
    return windows[0] if len(windows) == 1 else None


def _same_result_condition(mention: Mention, draft: Draft, text: TextAnalysis,
                           registration: WorkflowRegistration) -> bool:
    term = mention.payload
    if (not isinstance(term, ConditionTerm) or term.output is not None or term.value is not None
            or not _EXISTENCE.fullmatch(mention.span.text(text.question))):
        return False
    antecedent = text.of_type(MentionType.INTENT, mention.clause)
    if not any(isinstance(item.payload, IntentTerm) and draft.intent in item.payload.intents and _usable(item, text)
               for item in antecedent):
        return False
    prior_targets = _explicit_targets(text.of_type(MentionType.TARGET, mention.clause))
    local_targets = _explicit_targets(text.of_type(MentionType.TARGET, draft.clause))
    if local_targets and prior_targets and local_targets.isdisjoint(prior_targets):
        return False
    return bool(resolve_selectors(draft, text, registration))


def _narrowed_windows(periods: tuple[Mention, ...], text: TextAnalysis,
                      zone: ZoneInfo | timezone) -> tuple[Mention, ...]:
    bases: set[str] = set()
    for item in periods:
        term = _period_term(item)
        if not _complete_window(item, text) or term.relative_to is None:
            continue
        base = text.mention(term.relative_to)
        parent = _period_term(base)
        if base not in periods or base.clause != item.clause or not _complete_window(base, text):
            continue
        assert parent.start is not None and parent.end is not None and term.start is not None and term.end is not None
        left, right = parent.start.astimezone(zone), parent.end.astimezone(zone)
        if (left.time() == right.time() == datetime.min.time()
                and right.date() - left.date() == timedelta(days=1)
                and parent.start <= term.start <= parent.end
                and term.end - term.start < parent.end - parent.start
                and not _JOIN.search(text.question[base.span.end:item.span.start])):
            bases.add(base.id)
    return tuple(item for item in periods if item.id not in bases)


def _without_split_days(periods: tuple[Mention, ...], text: TextAnalysis) -> tuple[Mention, ...]:
    """"같은 날 한국 시간 오후 1시까지"처럼 날 바로 뒤에 그 날의 시각을 적었으면, 날은 조회 구간이 아니라 그 시각의 날짜입니다."""
    def dates(day: Mention, item: Mention) -> bool:
        base, term = _period_term(day), _period_term(item)
        return (term.kind == PeriodKind.EXPLICIT and term.status == ParseStatus.VALUE and term.relative_to is not None
                and term.relative_to in {day.id, base.relative_to} and day.span.end < item.span.start
                and text.question[day.span.end:item.span.start].isspace())

    return tuple(day for day in periods if not (_complete_window(day, text) and any(dates(day, item) for item in periods)))


def _attached_periods(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
                      registration: WorkflowRegistration) -> tuple[Mention, ...]:
    rule = registration.intents.get(draft.intent)
    accepts_period = rule is not None and "period" in rule.fields
    clause_ids = {draft.clause}
    preceding = _preceding_clause(draft, text)
    if preceding is not None and preceding.mood == ClauseMood.CONDITION and any(
        isinstance(mention.payload, ConditionTerm)
        and (mention.payload.self_condition or _same_result_condition(mention, draft, text, registration))
        for mention in text.of_type(MentionType.CONDITION, preceding.id)
    ):
        clause_ids.add(preceding.id)
    periods = tuple(
        item for item in text.of_type(MentionType.PERIOD)
        if (item.clause in clause_ids or item.id in draft.anchors) and _usable(item, text)
        and (not accepts_period or _period_edge(item, text) != PeriodEdge.POINT)
    )
    owned = tuple(item for item in periods if _in_scope(item, draft))
    anchored = tuple(item for item in periods if item.id in draft.anchors)
    if any(_period_edge(item, text) == PeriodEdge.WINDOW for item in anchored):
        return anchored
    peers = tuple(other for other in drafts if other.clause == draft.clause)
    values = {other.id: _produced_values(other, text, registration) for other in peers}
    has_boundary = bool(_boundary_mentions(draft, drafts, text, registration))
    attached: list[Mention] = []
    for period in periods:
        owners = _local_period_owners(period, peers, text, registration)
        if owners and draft.id not in owners:
            continue
        if period in owned:
            attached.append(period)
            continue
        if any(
            _period_edge(item, text) == _period_edge(period, text) == PeriodEdge.WINDOW
            for item in owned
        ):
            continue
        if any(
            _in_scope(period, other) and not _coordinated(draft, other, text)
            for other in peers if other.id != draft.id
        ):
            continue
        if period.span.start >= draft.span.end:
            gap = text.question[draft.span.end:period.span.start]
            if not owners and (len(peers) > 1 or _SCOPE_CONNECTIVE.search(gap)):
                continue

        # P와 다음 시각 출력 사이에 다른 기간이 끼면 그 출력의 기간으로 보지 않습니다.
        next_period = min(
            (item.span.start for item in periods if item.span.start >= period.span.end), default=len(text.question),
        )
        following = [
            (identifier, value) for identifier, mentions in values.items() for value in mentions
            if period.span.end <= value.span.start < next_period
        ]
        if following:
            first = min(value.span.start for _, value in following)
            owners = {identifier for identifier, value in following if value.span.start == first}
            if draft.id in owners:
                attached.append(period)
                continue
            if not accepts_period or any(
                _value_term(value).edge != ValueEdge.NONE for _, value in following if value.span.start == first
            ):
                continue
            if has_boundary:
                continue

        if any(
            values[other.id] and period.span.start >= other.span.end
            and draft.span.end <= other.span.end
            for other in peers if other.id != draft.id
        ):
            continue
        attached.append(period)
    return tuple(attached)


def _only[T](options: dict[str, T]) -> T | None:
    """후보가 하나일 때만 고릅니다. 여럿이면 확인이 필요합니다."""
    return next(iter(options.values())) if len(options) == 1 else None


def _dates(mention: Mention, text: TextAnalysis, zone: ZoneInfo | timezone) -> tuple[datetime | None, datetime | None]:
    term = _period_term(mention)
    if term.relative_to is None:
        return term.start, term.end
    base = text.mention(term.relative_to)
    if base.span.start >= mention.span.start:
        raise ValueError(f"{mention.id}의 같은 날 기준은 앞 기간이어야 합니다")
    base_start, _ = _dates(base, text, zone)
    if base_start is None:
        return None, None
    date = base_start.astimezone(zone).date()
    clock = term.start if term.start is not None else term.end
    if clock is None:
        return None, None
    shift = date - clock.astimezone(zone).date()
    if shift == timedelta(days=-1):
        return term.start, term.end  # "어제 …의 밤 12시"는 그날에 이어지는 다음 날 0시입니다.
    start = None if term.start is None else (term.start.astimezone(zone) + shift).astimezone(term.start.tzinfo)
    end = None if term.end is None else (term.end.astimezone(zone) + shift).astimezone(term.end.tzinfo)
    return start, end


def _period_boundary(mention: Mention, edge: PeriodEdge, text: TextAnalysis,
                     context: ApprovedContext) -> SlotValue[datetime]:
    term = _period_term(mention)
    source = Source(term.kind.value)
    evidence = (mention.id,)
    if term.status == ParseStatus.UNPARSED:
        return _empty(SlotStatus.UNPARSED, evidence, source, DecidedBy.SERVER_UNIQUE)
    ref_id = None
    if term.kind == PeriodKind.EXPLICIT:
        start, end = _dates(mention, text, context.zone)
        if term.relative_to is not None:
            evidence = (*evidence, term.relative_to)
    else:
        refs = tuple(ref for ref in context.refs if ref.kind == RefKind(term.kind.value) and ref.tag == RefTag.PERIOD)
        if len(refs) != 1 or refs[0].period is None:
            return _empty(SlotStatus.UNRESOLVED, evidence, source)
        (ref,) = refs
        start, end = ref.period
        ref_id = ref.id
        evidence = (*evidence, ref.id)
    value = start if edge == PeriodEdge.FROM or term.edge == PeriodEdge.POINT else end
    if value is None:
        return _empty(SlotStatus.UNPARSED, evidence, source, DecidedBy.SERVER_UNIQUE)
    return SlotValue(value, source, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, evidence, ref_id, None)


def _target_values(mention: Mention, text: TextAnalysis) -> frozenset[tuple[str, str]]:
    term = mention.payload
    if isinstance(term, TargetTerm):
        value = term.value if term.value is not None else mention.span.text(text.question)
        return frozenset({(called_as(term.target_type), value.casefold())})
    return frozenset()


def _chronological_pair(first: Draft, second: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
                        registration: WorkflowRegistration) -> tuple[str, ...]:
    windows: list[tuple[datetime, datetime, str]] = []
    for producer in (first, second):
        periods = _attached_periods(producer, drafts, text, registration)
        if len(periods) != 1:
            return ()
        term = _period_term(periods[0])
        if (term.kind != PeriodKind.EXPLICIT or term.status != ParseStatus.VALUE
                or term.start is None or term.end is None or term.start >= term.end):
            return ()
        windows.append((term.start, term.end, producer.id))
    earlier, later = sorted(windows)
    return (earlier[2], later[2]) if earlier[1] <= later[0] else ()


def _producer_options(mention: Mention, edge: PeriodEdge, draft: Draft, drafts: tuple[Draft, ...],
                      text: TextAnalysis, registration: WorkflowRegistration) -> dict[str, Dependency]:
    term = _value_term(mention)
    modifier = _target_values(text.mention(term.target_modifier), text) if term.target_modifier else frozenset()
    offset = term.offset_minutes or 0
    if _value_edge(mention, text) == ValueEdge.BETWEEN and edge == PeriodEdge.FROM:
        offset = 0
    candidates: list[tuple[Draft, Mention, Dependency]] = []
    for producer in drafts:
        if producer.id == draft.id:
            continue
        targets = frozenset().union(*(
            _target_values(text.mention(anchor), text) for anchor in producer.anchors
        ))
        if modifier and not modifier.intersection(targets) and term.target_modifier not in producer.anchors:
            continue
        for value in _produced_values(producer, text, registration):
            if value.id != mention.id and value.span.end > mention.span.start:
                continue
            produced = _value_term(value)
            if term.selector is not None and term.selector != produced.selector:
                continue
            if produced.selector is None:
                continue
            for output in _instant_outputs(producer, produced, registration):
                if term.outputs and (producer.intent, output) not in term.outputs:
                    continue
                if produced.selector not in registration.intents[producer.intent].outputs[output].selectors:
                    continue
                candidates.append((producer, value, Dependency(producer.id, output, produced.selector, offset)))

    direct = [item for item in candidates if item[1].id == mention.id]
    if direct:
        candidates = direct
    if _value_edge(mention, text) == ValueEdge.BETWEEN and term.offset_status == OffsetStatus.NONE and term.selector is None:
        distinct = {(dep.producer, dep.output, dep.selector) for _, _, dep in candidates}
        if len({(producer, output) for producer, output, _ in distinct}) == 1 and {
            selector for _, _, selector in distinct
        } == {Selector.EARLIEST, Selector.LATEST}:
            selector = Selector.EARLIEST if edge == PeriodEdge.FROM else Selector.LATEST
            candidates = [item for item in candidates if item[2].selector == selector]
        elif (len(candidates) == 2 and len({dep.producer for _, _, dep in candidates}) == 2
              and _TWO_INSTANTS.fullmatch(mention.span.text(text.question))):
            ordered = _chronological_pair(candidates[0][0], candidates[1][0], drafts, text, registration)
            if ordered:
                producer = ordered[0 if edge == PeriodEdge.FROM else 1]
                candidates = [item for item in candidates if item[2].producer == producer]

    options = list(dict.fromkeys(dependency for _, _, dependency in candidates))
    if len(options) > 1 and term.target_modifier is None and term.selector is None:
        return {}
    counts = {option.producer: sum(other.producer == option.producer for other in options) for option in options}
    return {
        dependency.producer if counts[dependency.producer] == 1 else (
            f"{dependency.producer}/{dependency.output}/{dependency.selector}"
        ): dependency
        for _, _, dependency in candidates
    }


def _dependency_boundary(mention: Mention, edge: PeriodEdge, draft: Draft, drafts: tuple[Draft, ...],
                         text: TextAnalysis, registration: WorkflowRegistration, max_offset: int) -> SlotValue[datetime]:
    term = _value_term(mention)
    evidence = (mention.id,)
    if term.offset_status == OffsetStatus.NOT_INTEGER or (
        term.offset_status == OffsetStatus.MINUTES
        and (type(term.offset_minutes) is not int or abs(term.offset_minutes) > max_offset)
        and not (_value_edge(mention, text) == ValueEdge.BETWEEN and edge == PeriodEdge.FROM)
    ):
        return _empty(SlotStatus.INVALID, evidence, Source.DEPENDENCY, DecidedBy.SERVER_UNIQUE)
    dependency = _only(_producer_options(mention, edge, draft, drafts, text, registration))
    if dependency is None:
        return _empty(SlotStatus.UNRESOLVED, evidence, Source.DEPENDENCY)
    return SlotValue(None, Source.DEPENDENCY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, evidence, None, dependency)


def _referenced_window(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
                       registration: WorkflowRegistration, periods: tuple[Mention, ...],
                       values: tuple[Mention, ...]) -> Mention | None:
    if any(_value_term(item).edge != ValueEdge.POINT for item in values):
        return None
    if len(periods) == 1:
        (period,) = periods
        term = _period_term(period)
        if (term.kind == PeriodKind.EXPLICIT and term.relative_to is not None
                and period.span.text(text.question) == "당시"):
            base = text.mention(term.relative_to)
            if base.span.end <= period.span.start and _complete_window(base, text):
                # 사건을 가리키는 대용어가 날짜로도 파싱되면 원래 조회 구간을 유지합니다.
                return base
    if any(_period_term(item).kind == PeriodKind.REQUEST
           or not _LOCAL_TIME.fullmatch(item.span.text(text.question)) for item in periods):
        return None
    clause = text.clause(draft.clause)
    topic = _topic(draft, text)
    start = max(clause.span.start, draft.span.start)
    end = topic.start if topic is not None else draft.span.end
    for match in _LOCAL_TIME.finditer(text.question, start, end):
        if re.match(r"\s*(?:부터|까지)", text.question[match.end():]):
            continue
        if any(value.span.end <= match.start() for other in drafts if other.id != draft.id
               for value in _produced_values(other, text, registration)):
            continue
        recent = {item.id for item in _recent_clauses(clause.span.start, text)[:1]}
        windows = tuple(item for item in text.of_type(MentionType.PERIOD)
                        if item.clause in recent | {draft.clause} and item.span.end <= match.start()
                        and _complete_window(item, text))
        if not windows:
            background = {item.id for item in _background_clauses(draft, drafts, text)}
            windows = tuple(item for item in text.of_type(MentionType.PERIOD)
                            if item.clause in background and _complete_window(item, text))
        if len(windows) == 1:
            return windows[0]
    return None


def _sources(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
             context: ApprovedContext, registration: WorkflowRegistration) -> tuple[tuple[Mention, ...], tuple[Mention, ...]]:
    periods = _narrowed_windows(_without_split_days(_attached_periods(draft, drafts, text, registration), text), text, context.zone)
    if _independent(draft, drafts, text):
        return periods, ()
    values = _boundary_mentions(draft, drafts, text, registration)
    if window := _referenced_window(draft, drafts, text, registration, periods, values):
        return (window,), ()
    if (not periods and all(_value_term(item).edge == ValueEdge.POINT for item in values)
            and (window := _background_window(draft, drafts, text))):
        return (window,), ()
    return periods, values


def _value_edge(mention: Mention, text: TextAnalysis) -> ValueEdge:
    term = _value_term(mention)
    if term.edge == ValueEdge.TO and term.offset_status != OffsetStatus.NONE and _OFFSET_FROM_START.search(
        mention.span.text(text.question)
    ):
        return ValueEdge.BETWEEN
    return term.edge


def _edge_mentions(periods: tuple[Mention, ...], values: tuple[Mention, ...],
                   edge: PeriodEdge, text: TextAnalysis) -> tuple[Mention, ...]:
    period_edges = _START_EDGES if edge == PeriodEdge.FROM else _END_EDGES
    value_edge = ValueEdge.FROM if edge == PeriodEdge.FROM else ValueEdge.TO
    matching_periods = tuple(item for item in periods if _period_edge(item, text) in period_edges)
    matching_values = tuple(item for item in values if _value_edge(item, text) in {value_edge, ValueEdge.BETWEEN})
    if matching_periods or matching_values:
        return (*matching_periods, *matching_values)
    other_periods = _END_EDGES if edge == PeriodEdge.FROM else _START_EDGES
    other_value = ValueEdge.TO if edge == PeriodEdge.FROM else ValueEdge.FROM
    if any(_period_edge(item, text) in other_periods for item in periods) or any(
        _value_term(item).edge == other_value for item in values
    ):
        return tuple(item for item in values if _value_term(item).edge == ValueEdge.POINT)
    return ()


def _resolve_edge(draft: Draft, edge: PeriodEdge, periods: tuple[Mention, ...], values: tuple[Mention, ...],
                  drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                  registration: WorkflowRegistration, rule: IntentRule) -> SlotValue[datetime]:
    mention = _only({item.id: item for item in _edge_mentions(periods, values, edge, text)})
    if mention is None:
        return _empty(SlotStatus.UNRESOLVED)
    if mention.type == MentionType.PERIOD:
        return _period_boundary(mention, edge, text, context)
    return _dependency_boundary(mention, edge, draft, drafts, text, registration, rule.max_offset)


def _period_slots(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                  registration: WorkflowRegistration, rule: IntentRule) -> PeriodSlots:
    periods, values = _sources(draft, drafts, text, context, registration)
    if any(_period_edge(mention, text) == PeriodEdge.WINDOW for mention in periods):
        mention = _only({item.id: item for item in periods})
        if mention is None:
            pending: SlotValue[datetime] = _empty(SlotStatus.UNRESOLVED)
            return PeriodSlots(pending, pending)
        return PeriodSlots(_period_boundary(mention, PeriodEdge.FROM, text, context),
                           _period_boundary(mention, PeriodEdge.TO, text, context))
    if not periods and not values and not rule.period_required:
        absent: SlotValue[datetime] = _empty(SlotStatus.ABSENT)
        return PeriodSlots(absent, absent)
    return PeriodSlots(*(_resolve_edge(draft, edge, periods, values, drafts, text, context, registration, rule)
                         for edge in (PeriodEdge.FROM, PeriodEdge.TO)))


def compares_moment(mention: Mention, span: Span, text: TextAnalysis) -> bool:
    """구간 안에서 이 시각과 같은 시각만 묻는지 봅니다. "그 시각과 발생 시각이 같은", "발생 시각이 그 시각과 같은"입니다."""
    if _value_term(mention).edge not in {ValueEdge.POINT, ValueEdge.NONE}:
        return False
    patterns = [_SAME_MOMENT]
    if _COMPARED_TIME.search(text.question, 0, mention.span.start) is not None:
        patterns.append(_SAME_AS_COMPARED)
    matches = (pattern.match(text.question, mention.span.end) for pattern in patterns)
    return any(match is not None and span.start < match.end() <= span.end for match in matches)


def _same_moment(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, registration: WorkflowRegistration,
                 rule: IntentRule) -> SlotValue[datetime] | None:
    """"그 시각과 발생 시각이 같은 DLQ"처럼 앞 조회의 시각 하나만 묻는 요구의 그 시각입니다."""
    produced = _produced_values(draft, text, registration)
    for item in text.of_type(MentionType.VALUE):
        if item not in produced and _usable(item, text) and compares_moment(item, draft.span, text):
            return _dependency_boundary(item, PeriodEdge.FROM, draft, drafts, text, registration, rule.max_offset)
    if _SAME_TIME.search(text.question, draft.span.start, draft.span.end) is None:
        return None
    earlier = [value for producer in drafts if producer.id != draft.id
               for value in _produced_values(producer, text, registration) if value.span.end <= draft.span.start]
    if len(earlier) != 1:
        return None
    return _dependency_boundary(earlier[0], PeriodEdge.FROM, draft, drafts, text, registration, rule.max_offset)


def _bounds(slot: SlotValue[datetime], drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
            registration: WorkflowRegistration) -> tuple[datetime, datetime] | None:
    if slot.value is not None:
        return slot.value, slot.value
    if slot.dependency is None:
        return None
    dependency = slot.dependency
    producer = next(draft for draft in drafts if draft.id == dependency.producer)
    rule = registration.intents[producer.intent]
    period = _period_slots(producer, drafts, text, context, registration, rule)
    start, end = period.start.value, period.end.value
    if start is None or end is None or not window_valid(start, end, rule.max_minutes):
        return None
    shift = timedelta(minutes=dependency.offset_minutes)
    return start + shift, end + shift


def _reads_as_afternoon(period: PeriodSlots, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                        registration: WorkflowRegistration) -> bool:
    """"오후 3시~5시 사이의 마지막 시각부터 5시까지"처럼, 그대로는 반드시 뒤집히고 오후로 읽으면 맞는 끝 시각입니다. 어느 쪽인지 되묻습니다."""
    lower = _bounds(period.start, drafts, text, context, registration)
    end = period.end
    if lower is None or end.value is None or end.source != Source.EXPLICIT or not end.value <= lower[0] < end.value + timedelta(hours=12):
        return False
    said = text.mention(end.evidence[0]).span.text(text.question)
    return _HALF_DAY_UNSAID.search(said) is not None and _HALF_DAY_SAID.search(said) is None


def _invalid_window(period: PeriodSlots, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                    registration: WorkflowRegistration, max_minutes: int) -> PeriodSlots:
    start, end = period.start, period.end
    if start.value is not None and end.value is not None:
        if not window_valid(start.value, end.value, max_minutes):
            return PeriodSlots(replace(start, status=SlotStatus.INVALID), replace(end, status=SlotStatus.INVALID))
        return period
    beginning, ending = start.dependency, end.dependency
    if start.value is not None or end.value is not None:
        # 한쪽을 질문에 적었으면, 앞 조회의 시각을 읽은 뒤 두 시각을 견주어 조회하지 않는 이유를 답합니다.
        return period if not _reads_as_afternoon(period, drafts, text, context, registration) else (
            PeriodSlots(replace(start, status=SlotStatus.INVALID), end))
    if beginning is not None and ending is not None and (beginning.producer, beginning.output) == (
        ending.producer, ending.output
    ):
        delta = ending.offset_minutes - beginning.offset_minutes
        if beginning.selector == ending.selector:
            return period if 0 < delta <= max_minutes else PeriodSlots(start, replace(end, status=SlotStatus.INVALID))
        if beginning.selector == Selector.LATEST and ending.selector == Selector.EARLIEST and delta <= 0:
            return PeriodSlots(start, replace(end, status=SlotStatus.INVALID))
    lower = _bounds(start, drafts, text, context, registration)
    upper = _bounds(end, drafts, text, context, registration)
    if lower is None or upper is None or lower[0] < upper[1]:
        return period
    return PeriodSlots(
        start if start.dependency is None else replace(start, status=SlotStatus.INVALID),
        end if end.dependency is None else replace(end, status=SlotStatus.INVALID),
    )


def resolve_period(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                   registration: WorkflowRegistration) -> PeriodSlots:
    """6.5·6.6. 이 요구에 붙는 기간과 시작·끝 경계의 출처를 정합니다. 시작과 끝이 같은 선행값이면 그 시각 하나입니다."""
    rule = None if draft.intent in SPECIAL_INTENTS else registration.intents[draft.intent]
    if rule is None or "period" not in rule.fields:
        absent: SlotValue[datetime] = _empty(SlotStatus.ABSENT)
        return PeriodSlots(absent, absent)
    if (moment := _same_moment(draft, drafts, text, registration, rule)) is not None:
        return PeriodSlots(moment, moment)
    return _invalid_window(_period_slots(draft, drafts, text, context, registration, rule),
                           drafts, text, context, registration, rule.max_minutes)


def resolve_selectors(draft: Draft, text: TextAnalysis,
                      registration: WorkflowRegistration) -> tuple[SlotValue[Selector], ...]:
    """요구가 표시할 극값을 원문 순서대로 모읍니다."""
    rule = registration.intents.get(draft.intent)
    if rule is None:
        return ()
    production_windows = tuple(
        mention for mention in text.of_type(MentionType.PERIOD)
        if draft.origin == Origin.PRODUCER and mention.id in draft.anchors
        and _period_term(mention).edge == PeriodEdge.WINDOW and _usable(mention, text)
    )
    choices: dict[Selector, list[str]] = {}
    for mention in sorted(text.of_type(MentionType.VALUE), key=lambda item: item.span):
        if not _in_scope(mention, draft) or not _usable(mention, text):
            continue
        term = _value_term(mention)
        if term.selector is None:
            continue
        outputs = _instant_outputs(draft, term, registration)
        if term.edge != ValueEdge.NONE or term.anaphor:
            own_window = (
                not term.anaphor and mention.id in draft.anchors
                and any(window.span.end <= mention.span.start for window in production_windows)
            )
            if not own_window:
                outputs = (
                    () if draft.origin == Origin.PRODUCER else _requested_value_outputs(draft, mention, text, outputs)
                )
        if any(term.selector in rule.outputs[output].selectors for output in outputs):
            choices.setdefault(term.selector, []).append(mention.id)
    return tuple(
        SlotValue(selector, Source.EXPLICIT, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, tuple(evidence), None, None)
        for selector, evidence in choices.items()
    )


def _condition_producer(draft: Draft, output: tuple[str, str], text: TextAnalysis,
                        registration: WorkflowRegistration) -> bool:
    intent, name = output
    rule = registration.intents.get(draft.intent)
    if draft.intent != intent or rule is None or name not in rule.outputs:
        return False
    anchored = {
        candidate for identifier in draft.anchors
        if isinstance(term := text.mention(identifier).payload, OutputTerm) and term.state == OutputState.POSITIVE
        for candidate in term.outputs if candidate[0] == intent
    }
    return not anchored or output in anchored


def resolve_conditions(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
                       registration: WorkflowRegistration) -> tuple[Condition, ...]:
    """6.8. 앞선 다른 요구의 값으로 정해지는 조건만 실행 조건으로 남깁니다. 자기 결과에 대한 조건은 답변에서 다룹니다."""
    rule = registration.intents.get(draft.intent)
    if rule is None or _independent(draft, drafts, text):
        return ()
    # 문서 안내는 등록된 조건이 있을 때만 앞 조회의 값을 기다립니다.
    document = rule.action not in {"READ", "INVESTIGATE"}
    if document and not rule.conditions:
        return ()
    preceding = _preceding_clause(draft, text)
    clause = text.clause(draft.clause)
    conditions: list[Condition] = []
    for mention in text.of_type(MentionType.CONDITION):
        term = mention.payload
        assert isinstance(term, ConditionTerm)
        if (term.self_condition or term.output is None or term.value is None or not _usable(mention, text)
                or _CONCESSION_END.search(mention.span.text(text.question)) or any(
                    item.reason == NonRequestReason.CONCESSIVE and item.span.covers(mention.span)
                    for item in text.non_requests)):
            continue
        if (mention.id not in draft.anchors
                and not (clause.mood != ClauseMood.CONDITION and mention.clause == clause.id
                         and mention.span.end <= draft.span.end)
                and not (preceding is not None and preceding.mood == ClauseMood.CONDITION
                         and mention.clause == preceding.id)):
            continue
        if document and not any((item.intent, item.output) == term.output and item.equals == term.value and any(
                re.search(pattern, mention.span.text(text.question)) for pattern in item.matches) for item in rule.conditions):
            continue
        candidates = [producer for producer in drafts
                      if (_in_scope(mention, producer) or producer.span.end <= mention.span.end)
                      and (not document or producer.span.end <= mention.span.start)
                      and _condition_producer(producer, term.output, text, registration)]
        owners = [producer for producer in candidates if _in_scope(mention, producer)] or candidates
        if len(owners) == 1 and owners[0].id != draft.id:
            conditions.append(Condition(owners[0].id, term.output[1], term.value, (mention.id,)))
    return tuple(dict.fromkeys(conditions))


def window_valid(start: datetime, end: datetime, max_minutes: int) -> bool:
    """시작이 끝보다 이르고 구간 길이가 등록 상한 안인지 확인합니다."""
    if start.utcoffset() is not None and end.utcoffset() is not None:
        start, end = start.astimezone(UTC), end.astimezone(UTC)
    return timedelta(0) < end - start <= timedelta(minutes=max_minutes)
