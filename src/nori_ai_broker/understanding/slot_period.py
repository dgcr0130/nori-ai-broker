"""기간 귀속·경계 출처·의존·조건·표시 selector를 해석합니다(analysis-v5.md 6.5, 6.6, 6.8)."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..registration import IntentRule, WorkflowRegistration
from .types import (
    NONE_OPTION, SPECIAL_INTENTS, Answers, ApprovedContext, Clause, ClauseMood, Condition, ConditionTerm,
    DecidedBy, DecisionPoint, DecisionType, Dependency, DistributiveKind, DistributiveTerm, Draft, IntentTerm,
    Mention, MentionType, NonRequestReason, OffsetStatus, Option, Origin, OutputState, OutputTerm, ParseStatus,
    PeriodEdge, PeriodKind, PeriodSlots, PeriodTerm, RefKind, RefTag, Resolution, Selector, SlotStatus, SlotValue, Source,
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
_TIME_EQUALITY = re.compile(r"(?<!\w)(?:그|이|해당)\s*(?:시각|시점)[과와]\s+[^.!?\n]*?같(?:은|을)")
_RESULT_CONDITION = re.compile(
    r"(?:없(?:으)?면|비(?:면|어\s*있으면)|않으면|못하면|이상(?:이)?면|이하(?:이)?면)$"
)
_CONCESSION_END = re.compile(r"(?:더라도|[아어]도|돼도|해도)$")
_CONCESSION_LINK = re.compile(r"(?:더라도|[아어]도|돼도|해도)(?:\s|,)")
_OFFSET_FROM_START = re.compile(r"부터\s*\d+\s*분(?:\s*\d+\s*초)?\s*(?:뒤|후)\s*까지$")
_PERIOD_NOUN = re.compile(r"(?:기간|시간대?|구간|범위)")
_UNDECIDED = re.compile(r"미정|(?:안|못)\s*(?:정|결정|선택)|(?:정하|정해지|결정하|결정되|선택하)지\s*(?:않|못)")
_EXISTENCE = re.compile(r"(?:있|없)(?:다면|으면)$")
_AVAILABLE_VALUE = re.compile(r"(?:있|존재하|확인되|나오|잡히|기록되|발견되)(?:다면|으면|면)$")
_SUBJECT_PARTICLE = re.compile(r"\s*(?:이|가|은|는)?\s*")
_MULTIPLE_SUBJECT = re.compile(r"\s*(?:이|가|은|는)?\s*(?:여러|복수의)\s*$")
_COUNT_CONDITION = re.compile(r"(?:개|건|항목)(?:이)?라면$")
_COMPLETE_LIST = re.compile(r"빠짐없이|누락\s*없이|모두|전부")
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
                and parent.start <= term.start < term.end <= parent.end
                and term.end - term.start < parent.end - parent.start
                and not _JOIN.search(text.question[base.span.end:item.span.start])):
            bases.add(base.id)
    return tuple(item for item in periods if item.id not in bases)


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


def _pick[T](draft: Draft, suffix: str, options: dict[str, tuple[str, T]],
             answers: Answers) -> Resolution[tuple[T, str | None] | None]:
    key = f"{draft.id}/{suffix}"
    if key in answers:
        chosen = answers[key]
        if len(chosen) != 1 or chosen[0] not in options:
            return Resolution(None, ())
        return Resolution((options[chosen[0]][1], key), ())
    if len(options) == 1:
        (_, value), = options.values()
        return Resolution((value, None), ())
    if not options:
        return Resolution(None, ())
    choices = tuple(Option(identifier, label) for identifier, (label, _) in options.items())
    point = DecisionPoint(key, DecisionType.PERIOD_ATTACHMENT, draft.id,
                          "이 요구의 기간 경계는 어느 근거에 해당하나요?",
                          (*choices, Option(NONE_OPTION, "해당 없음")), False)
    return Resolution(None, (point,))


def _pending(draft: Draft, suffix: str, answers: Answers) -> SlotValue[datetime]:
    key = f"{draft.id}/{suffix}"
    if key in answers:
        return _empty(SlotStatus.UNRESOLVED, (key,), decided_by=DecidedBy.MODEL_CHOICE)
    return _empty(SlotStatus.UNRESOLVED)


def _chosen(slot: SlotValue[datetime], key: str | None) -> SlotValue[datetime]:
    if key is None:
        return slot
    status = SlotStatus.CHOSEN if slot.status == SlotStatus.FIXED else slot.status
    return replace(slot, status=status, decided_by=DecidedBy.MODEL_CHOICE, evidence=(*slot.evidence, key))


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
        return frozenset({(term.target_type, value.casefold())})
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
                      text: TextAnalysis, registration: WorkflowRegistration) -> dict[str, tuple[str, Dependency]]:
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
        ): (
            f"{producer.span.text(text.question)} ({dependency.output}, {dependency.selector})", dependency,
        )
        for producer, _, dependency in candidates
    }


def _dependency_boundary(mention: Mention, edge: PeriodEdge, draft: Draft, drafts: tuple[Draft, ...],
                         text: TextAnalysis, registration: WorkflowRegistration, answers: Answers,
                         max_offset: int) -> Resolution[SlotValue[datetime]]:
    term = _value_term(mention)
    evidence = (mention.id,)
    if term.offset_status == OffsetStatus.NOT_INTEGER or (
        term.offset_status == OffsetStatus.MINUTES
        and (type(term.offset_minutes) is not int or abs(term.offset_minutes) > max_offset)
        and not (_value_edge(mention, text) == ValueEdge.BETWEEN and edge == PeriodEdge.FROM)
    ):
        return Resolution(_empty(SlotStatus.INVALID, evidence, Source.DEPENDENCY, DecidedBy.SERVER_UNIQUE), ())
    boundary = "start" if edge == PeriodEdge.FROM else "end"
    suffix = f"period/{boundary}/{mention.id}/producer"
    options = _producer_options(mention, edge, draft, drafts, text, registration)
    picked = _pick(draft, suffix, options, answers)
    if picked.slot is None:
        pending = _pending(draft, suffix, answers)
        return Resolution(replace(pending, source=Source.DEPENDENCY, evidence=(*evidence, *pending.evidence)),
                          picked.points)
    dependency, key = picked.slot
    slot = SlotValue(None, Source.DEPENDENCY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, evidence, None, dependency)
    return Resolution(_chosen(slot, key), ())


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
    # 시각 등식은 결과에서 비교할 값을 가리키며, 조회에는 앞의 완결 구간이 필요합니다.
    if values and _TIME_EQUALITY.search(text.question, start, end):
        previous = _recent_clauses(clause.span.start, text)[:1]
        windows = tuple(item for item in text.of_type(MentionType.PERIOD)
                        if any(item.clause == part.id for part in previous) and _complete_window(item, text))
        if len(windows) == 1:
            return windows[0]
    return None


def _sources(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
             context: ApprovedContext, registration: WorkflowRegistration) -> tuple[tuple[Mention, ...], tuple[Mention, ...]]:
    periods = _narrowed_windows(_attached_periods(draft, drafts, text, registration), text, context.zone)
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
                  registration: WorkflowRegistration, answers: Answers, rule: IntentRule,
                  selected_period: Mention | None = None) -> Resolution[SlotValue[datetime]]:
    mentions = _edge_mentions(periods, values, edge, text)
    suffix = "period/start" if edge == PeriodEdge.FROM else "period/end"
    if selected_period is not None:
        if _period_edge(selected_period, text) == edge:
            boundary = _period_boundary(selected_period, edge, text, context)
            return Resolution(_chosen(boundary, f"{draft.id}/period"), ())
        suffix = f"{suffix}/{selected_period.id}"
    options = {item.id: (item.span.text(text.question), item) for item in sorted(mentions, key=lambda item: item.span)}
    pick = _pick(draft, suffix, options, answers)
    if pick.slot is None:
        # 모호한 언급을 고른 뒤 새 생산자 질문이 생기지 않도록 가능한 경계의 판단을 미리 만듭니다.
        points = tuple(
            point for item in mentions if item.type == MentionType.VALUE
            for point in _dependency_boundary(item, edge, draft, drafts, text, registration, answers,
                                              rule.max_offset).points
        )
        return Resolution(_pending(draft, suffix, answers), (*pick.points, *points) if pick.points else ())
    mention, key = pick.slot
    if mention.type == MentionType.PERIOD:
        return Resolution(_chosen(_period_boundary(mention, edge, text, context), key), ())
    resolved = _dependency_boundary(mention, edge, draft, drafts, text, registration, answers, rule.max_offset)
    return Resolution(_chosen(resolved.slot, key), resolved.points)


def _period_slots(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                  registration: WorkflowRegistration, answers: Answers, rule: IntentRule) -> Resolution[PeriodSlots]:
    periods, values = _sources(draft, drafts, text, context, registration)
    selected_period = None
    if any(_period_edge(mention, text) == PeriodEdge.WINDOW for mention in periods):
        choices = {item.id: (item.span.text(text.question), item) for item in sorted(periods, key=lambda item: item.span)}
        picked = _pick(draft, "period", choices, answers)
        if picked.slot is None:
            pending = _pending(draft, "period", answers)
            if not picked.points:
                return Resolution(PeriodSlots(pending, pending), ())
            partial = tuple(item for item in periods if _period_edge(item, text) != PeriodEdge.WINDOW)
            extra = (
                point for item in partial
                for edge in (PeriodEdge.FROM, PeriodEdge.TO)
                for point in _resolve_edge(draft, edge, partial, values, drafts, text, context,
                                           registration, answers, rule, item).points
            )
            points = tuple({point.key: point for point in (*picked.points, *extra)}.values())
            return Resolution(PeriodSlots(pending, pending), points)
        mention, key = picked.slot
        if _period_edge(mention, text) == PeriodEdge.WINDOW:
            start = _chosen(_period_boundary(mention, PeriodEdge.FROM, text, context), key)
            end = _chosen(_period_boundary(mention, PeriodEdge.TO, text, context), key)
            return Resolution(PeriodSlots(start, end), ())
        periods = tuple(item for item in periods if _period_edge(item, text) != PeriodEdge.WINDOW)
        selected_period = mention
    if not periods and not values and not rule.period_required:
        absent: SlotValue[datetime] = _empty(SlotStatus.ABSENT)
        return Resolution(PeriodSlots(absent, absent), ())
    start = _resolve_edge(draft, PeriodEdge.FROM, periods, values, drafts, text, context,
                          registration, answers, rule, selected_period)
    end = _resolve_edge(draft, PeriodEdge.TO, periods, values, drafts, text, context,
                        registration, answers, rule, selected_period)
    return Resolution(PeriodSlots(start.slot, end.slot), (*start.points, *end.points))


def _bounds(slot: SlotValue[datetime], drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
            registration: WorkflowRegistration, answers: Answers) -> tuple[datetime, datetime] | None:
    if slot.value is not None:
        return slot.value, slot.value
    if slot.dependency is None:
        return None
    dependency = slot.dependency
    producer = next(draft for draft in drafts if draft.id == dependency.producer)
    rule = registration.intents[producer.intent]
    period = _period_slots(producer, drafts, text, context, registration, answers, rule).slot
    start, end = period.start.value, period.end.value
    if start is None or end is None or not window_valid(start, end, rule.max_minutes):
        return None
    shift = timedelta(minutes=dependency.offset_minutes)
    return start + shift, end + shift


def _invalid_window(period: PeriodSlots, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                    registration: WorkflowRegistration, answers: Answers, max_minutes: int) -> PeriodSlots:
    start, end = period.start, period.end
    if start.value is not None and end.value is not None:
        if not window_valid(start.value, end.value, max_minutes):
            return PeriodSlots(replace(start, status=SlotStatus.INVALID), replace(end, status=SlotStatus.INVALID))
        return period
    beginning, ending = start.dependency, end.dependency
    if beginning is not None and ending is not None and (beginning.producer, beginning.output) == (
        ending.producer, ending.output
    ):
        delta = ending.offset_minutes - beginning.offset_minutes
        if beginning.selector == ending.selector:
            return period if 0 < delta <= max_minutes else PeriodSlots(start, replace(end, status=SlotStatus.INVALID))
        if beginning.selector == Selector.LATEST and ending.selector == Selector.EARLIEST and delta <= 0:
            return PeriodSlots(start, replace(end, status=SlotStatus.INVALID))
    lower = _bounds(start, drafts, text, context, registration, answers)
    upper = _bounds(end, drafts, text, context, registration, answers)
    if lower is None or upper is None or lower[0] < upper[1]:
        return period
    return PeriodSlots(
        start if start.dependency is None else replace(start, status=SlotStatus.INVALID),
        end if end.dependency is None else replace(end, status=SlotStatus.INVALID),
    )


def resolve_period(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                   registration: WorkflowRegistration, answers: Answers) -> Resolution[PeriodSlots]:
    """6.5·6.6. 이 요구에 붙는 기간과 시작·끝 경계의 출처를 정합니다."""
    rule = None if draft.intent in SPECIAL_INTENTS else registration.intents[draft.intent]
    if rule is None or "period" not in rule.fields:
        evidence = tuple(
            item.id for item in _attached_periods(draft, drafts, text, registration)
            if _period_term(item).kind == PeriodKind.EXPLICIT
            and not _current_snapshot_day(item, draft, text, rule)
        )
        slot: SlotValue[datetime] = (
            _empty(SlotStatus.INVALID, evidence, Source.EXPLICIT, DecidedBy.SERVER_UNIQUE)
            if evidence else _empty(SlotStatus.ABSENT)
        )
        return Resolution(PeriodSlots(slot, slot), ())
    result = _period_slots(draft, drafts, text, context, registration, answers, rule)
    return Resolution(_invalid_window(result.slot, drafts, text, context, registration, answers, rule.max_minutes),
                      result.points)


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


def _describes_requested_list(mention: Mention, draft: Draft, text: TextAnalysis, rule: IntentRule) -> bool:
    if not (_COUNT_CONDITION.fullmatch(mention.span.text(text.question))
            and _COMPLETE_LIST.search(draft.span.text(text.question))):
        return False
    requested = {
        name for item in text.of_type(MentionType.OUTPUT, draft.clause)
        if _in_scope(item, draft) and _usable(item, text) and isinstance(item.payload, OutputTerm)
        and item.payload.state == OutputState.POSITIVE
        for intent, name in item.payload.outputs
        if intent == draft.intent and name in rule.outputs and rule.outputs[name].cardinality == "multiple"
    }
    return any(
        item.span.end <= mention.span.start and _usable(item, text)
        and _MULTIPLE_SUBJECT.fullmatch(text.question[item.span.end:mention.span.start])
        and isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE
        and any(intent == draft.intent and name in requested for intent, name in item.payload.outputs)
        for item in text.of_type(MentionType.OUTPUT, mention.clause)
    )


def _availability_is_bound(mention: Mention, drafts: tuple[Draft, ...], text: TextAnalysis,
                           registration: WorkflowRegistration, periods: tuple[PeriodSlots, ...]) -> bool:
    if not _AVAILABLE_VALUE.fullmatch(mention.span.text(text.question)):
        return False
    bindings = {slot.dependency for period in periods for slot in (period.start, period.end)
                if slot.dependency is not None and slot.status in {SlotStatus.FIXED, SlotStatus.CHOSEN}}
    return any(
        item.clause == mention.clause and item.span.end <= mention.span.start
        and _SUBJECT_PARTICLE.fullmatch(text.question[item.span.end:mention.span.start])
        and binding.output in _instant_outputs(producer, _value_term(item), registration)
        and binding.selector == _value_term(item).selector
        for binding in bindings for producer in drafts if binding.producer == producer.id
        for item in _produced_values(producer, text, registration)
    )


def resolve_conditions(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
                       registration: WorkflowRegistration, *, periods: tuple[PeriodSlots, ...] = ()
                       ) -> tuple[Condition, ...]:
    """6.8. 조건 언급을 선행 요구·술어·등록 여부의 관계로 남깁니다."""
    if _independent(draft, drafts, text):
        return ()
    rule = registration.intents.get(draft.intent)
    if rule is None:
        return ()
    document = rule.action in ("EXPLAIN", "HOW_TO") or rule.document is not None
    if document and not rule.conditions:
        return ()
    preceding = _preceding_clause(draft, text)
    clause = text.clause(draft.clause)
    conditions: list[Condition] = []
    for mention in text.of_type(MentionType.CONDITION):
        term = mention.payload
        assert isinstance(term, ConditionTerm)
        if term.self_condition or not _usable(mention, text):
            continue
        predicate_text = mention.span.text(text.question)
        if _CONCESSION_END.search(predicate_text) or any(
            item.reason == NonRequestReason.CONCESSIVE and item.span.covers(mention.span)
            for item in text.non_requests
        ):
            continue
        if (mention.id not in draft.anchors
                and not (clause.mood != ClauseMood.CONDITION and mention.clause == clause.id
                         and mention.span.end <= draft.span.end)
                and not (preceding is not None and preceding.mood == ClauseMood.CONDITION
                         and mention.clause == preceding.id)):
            continue
        predicate_output = term.output
        candidates = [
            producer for producer in drafts
            if predicate_output is not None
            and (not document or producer.span.end <= mention.span.start)
            and (_in_scope(mention, producer) or producer.span.end <= mention.span.end)
            and _condition_producer(producer, predicate_output, text, registration)
        ]
        owners = [producer for producer in candidates if _in_scope(mention, producer)]
        if owners:
            candidates = owners
        producer_id = candidates[0].id if len(candidates) == 1 else None
        if producer_id == draft.id:
            continue
        registered = any(
            (predicate_output is None or (item.intent, item.output) == predicate_output)
            and (term.value is None or item.equals == term.value)
            and any(re.search(pattern, predicate_text) for pattern in item.matches)
            for item in rule.conditions
        )
        if document and not registered:
            continue
        if not registered and predicate_output is None and (
            _RESULT_CONDITION.search(predicate_text)
            or _CONCESSION_LINK.search(text.clause(mention.clause).span.text(text.question))
            or _same_result_condition(mention, draft, text, registration)
            or _describes_requested_list(mention, draft, text, rule)
            or _availability_is_bound(mention, drafts, text, registration, periods)
        ):
            continue
        if not registered:
            status = SlotStatus.HELD
        elif producer_id is None or predicate_output is None or term.value is None:
            status = SlotStatus.UNRESOLVED
        else:
            status = SlotStatus.FIXED
        output = predicate_output[1] if predicate_output is not None else None
        conditions.append(Condition(producer_id, output, term.value, registered, status, (mention.id,)))
    return tuple(dict.fromkeys(conditions))


def window_valid(start: datetime, end: datetime, max_minutes: int) -> bool:
    """시작이 끝보다 이르고 구간 길이가 등록 상한 안인지 확인합니다."""
    if start.utcoffset() is not None and end.utcoffset() is not None:
        start, end = start.astimezone(UTC), end.astimezone(UTC)
    return timedelta(0) < end - start <= timedelta(minutes=max_minutes)
