"""서버가 센 요구를 원문 언급과 승인 문맥에 결속해 요구 그래프로 만듭니다."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from ..registration import IntentRule, WorkflowRegistration
from .asked import clause_of, names_intent
from .mentions import fits_target_type
from .needs import CLARIFY, FOLLOWING, CountedNeed, ReadNeed
from .operations import OperationDraft, build_operations, requested_operation, resolve_operation, usable_mentions
from .reading import Choices
from .slot_period import (
    around_moment, compares_moment, default_period, resolve_conditions, resolve_period, resolve_selectors, undecided_periods, until_now,
)
from .sought import asks_file_text, read_file, read_search
from .slot_refs import (
    default_target, resolve_outputs, resolve_presentation, resolve_resume, resolve_target, unnamed_target,
)
from .types import (
    SPECIAL_INTENTS, ApprovedContext, ContextRef, DecidedBy, Draft, IntentTerm, Mention, MentionType,
    Need, NeedKind, Origin, OutputSlot, OutputTerm, PeriodEdge, PeriodKind, PeriodSlots, PeriodTerm, RefKind, RefTag,
    RequirementGraph, SlotStatus, SlotValue, Source, Span, TargetKind, TargetTerm, TextAnalysis, ValueEdge, ValueTerm,
)


_RESOLVED = frozenset({SlotStatus.FIXED, SlotStatus.CHOSEN})


def _explicit(mention: Mention) -> str | None:
    term = mention.payload
    return term.value if isinstance(term, TargetTerm) and term.kind == TargetKind.EXPLICIT else None


def _typed(mention: Mention, target_type: str) -> bool:
    term = mention.payload
    return isinstance(term, TargetTerm) and term.target_type == target_type


def _nearest(mentions: tuple[Mention, ...], span: Span) -> Mention | None:
    """요구 구간 안, 바로 앞, 뒤의 순서로 가장 가까운 언급을 고릅니다."""
    return min(mentions, default=None, key=lambda item: (
        not span.covers(item.span), item.span.start > span.start, abs(item.span.start - span.start),
    ))


def _accepts_period(intent: str, registration: WorkflowRegistration) -> bool:
    rule = registration.intents.get(intent)
    return rule is not None and "period" in rule.fields


def _subject_mentions(need: CountedNeed, span: Span, active: tuple[Mention, ...],
                      registration: WorkflowRegistration) -> tuple[Mention, ...]:
    rule = registration.intents.get(need.intent)
    if rule is None or rule.target_type is None:
        return ()
    chosen = (_nearest(tuple(item for item in active if _explicit(item) == subject and _typed(item, rule.target_type)), span)
              for subject in need.subjects)
    return tuple(item for item in chosen if item is not None)


def _strays(need: CountedNeed, span: Span, active: tuple[Mention, ...], registration: WorkflowRegistration
            ) -> tuple[Mention, ...]:
    """모델이 다른 유형의 대상만 골랐으면 그 언급을 근거로 남겨 확인을 요청합니다."""
    rule = registration.intents.get(need.intent)
    if rule is None or rule.target_type is None:
        return ()
    chosen = (_nearest(tuple(item for item in active if _explicit(item) == subject), span) for subject in need.subjects)
    return tuple(item for item in chosen if item is not None)


def _other_period(mention: Mention, context: ApprovedContext) -> bool:
    """'이 기간', '10시부터'처럼 하나뿐인 기간 대신 쓰이는 다른 기간 표현입니다."""
    term = mention.payload
    if not isinstance(term, PeriodTerm):
        return False
    if term.kind == PeriodKind.HISTORY:
        return any(ref.kind == RefKind.HISTORY and ref.tag == RefTag.PERIOD for ref in context.refs)
    return term.kind == PeriodKind.REQUEST or term.edge in {PeriodEdge.FROM, PeriodEdge.TO}


def _window_mentions(need: CountedNeed, span: Span, found: Choices, text: TextAnalysis, active: tuple[Mention, ...],
                     context: ApprovedContext, registration: WorkflowRegistration) -> tuple[Mention, ...]:
    """모델이 고른 기간을 씁니다. 질문의 기간이 하나뿐이고 다른 기간 표현이 없으면 그 기간을 씁니다."""
    if not _accepts_period(need.intent, registration):
        return ()
    names = need.times
    windows = tuple(name for name in found.times if name != FOLLOWING)
    if (not names and len(windows) == 1 and not undecided_periods(text)
            and not any(_other_period(item, context) and span.covers(item.span) for item in active)):
        names = windows
    groups = (tuple(item for item in active if item.id in found.times.get(name, ())) for name in names)
    return tuple(item for group in groups if (item := _nearest(group, span)) is not None)


def _belongs(mention: Mention, need: CountedNeed, subjects: tuple[Mention, ...], windows: tuple[Mention, ...],
             producer: bool, undecided: bool) -> bool:
    """요구 구간 안의 언급 중 다른 기능·대상·기간의 것을 뺍니다. 구간 안에 기간을 아직 안 정했다고 적었으면 다른 기간을 대신 쓰지 않습니다."""
    term = mention.payload
    if isinstance(term, IntentTerm):
        return need.intent in term.intents
    if isinstance(term, OutputTerm):
        return any(owner == need.intent for owner, _ in term.outputs)
    if isinstance(term, TargetTerm):
        return not subjects
    if isinstance(term, PeriodTerm):
        return not windows and not undecided and not (FOLLOWING in need.times and term.edge == PeriodEdge.WINDOW)
    if isinstance(term, ValueTerm) and term.edge != ValueEdge.NONE:
        return producer or not windows
    return True


def _asks_value(mention: Mention) -> bool:
    term = mention.payload
    return isinstance(term, OutputTerm) or isinstance(term, ValueTerm) and term.edge == ValueEdge.NONE


def _others_values(index: int, counted: tuple[CountedNeed, ...], span: Span, marks: tuple[Mention | None, ...],
                   active: tuple[Mention, ...]) -> frozenset[str]:
    """한 구절을 대상이나 기간마다 나눈 요구에서, 다른 대상이나 기간 바로 뒤에 적힌 산출물 언급입니다.

    "9시의 처음 시각과 10시의 마지막 시각"처럼 각 대상·기간 뒤에 물은 값이 따로 있을 때만 나눕니다.
    """
    siblings = tuple(position for position, need in enumerate(counted) if need.source is counted[index].source)
    starts = {position: mark.span.start for position in siblings if (mark := marks[position]) is not None}
    if len(starts) < 2 or len(starts) != len(siblings) or not all(span.start <= start < span.end for start in starts.values()):
        return frozenset()
    owners: dict[str, int] = {}
    for mention in active:
        if span.covers(mention.span) and _asks_value(mention):
            before = [start for start in starts.values() if start < mention.span.start]
            if not before:
                return frozenset()
            owners[mention.id] = max(before)
    if set(owners.values()) != set(starts.values()):
        return frozenset()
    return frozenset(identifier for identifier, start in owners.items() if start != starts[index])


def _spans(counted: tuple[CountedNeed, ...], question: str) -> tuple[Span, ...]:
    """원문에서 자리를 찾지 못한 요구는 바로 앞 요구의 자리를 씁니다."""
    result: list[Span] = []
    for need in counted:
        result.append(need.source.span or (result[-1] if result else Span(0, len(question))))
    return tuple(result)


def _produces(index: int, counted: tuple[CountedNeed, ...], registration: WorkflowRegistration) -> bool:
    """뒤 요구가 '앞결과' 기간을 쓰면, 시각을 돌려주는 가장 가까운 앞 요구가 그 시각을 만듭니다."""
    def instants(need: CountedNeed) -> bool:
        rule = registration.intents.get(need.intent)
        return rule is not None and any(output.kind == "instant" for output in rule.outputs.values())

    consumers = (position for position, need in enumerate(counted) if FOLLOWING in need.times)
    return any(index == max((i for i in range(consumer) if instants(counted[i])), default=None) for consumer in consumers)


def _values_read_before(index: int, counted: tuple[CountedNeed, ...], spans: tuple[Span, ...], targets: tuple[tuple[Mention, ...], ...],
                        text: TextAnalysis, active: tuple[Mention, ...]) -> dict[str, int]:
    """이 요구의 구간에 적혔지만 앞 요구가 읽는 시각과, 그 시각을 읽는 요구의 자리입니다.

    "어제 A의 | 마지막 통신 시각부터 10시까지 B의 DLQ"처럼 모델이 앞 조회의 시각부터를 뒤 요구로 나눈 자리입니다.
    앞 요구가 그 시각을 이미 말했으면 그 말을 따릅니다.
    """
    found: dict[str, int] = {}
    if FOLLOWING not in counted[index].times:
        return found
    for mention in active:
        term = mention.payload
        if not isinstance(term, ValueTerm) or term.anaphor or term.selector is None or not spans[index].covers(mention.span):
            continue
        if term.edge == ValueEdge.NONE and not compares_moment(mention, spans[index], text):
            continue
        if any(isinstance(other.payload, ValueTerm) and other.payload.selector == term.selector and other.payload.edge == ValueEdge.NONE
               and other.span.end <= mention.span.start and set(other.payload.outputs) & set(term.outputs) for other in active):
            continue
        owner = text.mention(term.target_modifier) if term.target_modifier else None
        readers = [position for position in range(index)
                   if any(intent == counted[position].intent for intent, _ in term.outputs) and not spans[position].covers(mention.span)
                   and (owner is None or any(_explicit(item) == _explicit(owner) for item in targets[position]))]
        if readers:
            found.update((item.id, readers[-1]) for item in active if item.span.overlaps(mention.span) and (
                item.id == mention.id or isinstance(item.payload, OutputTerm) and names_intent(item, counted[readers[-1]].intent)))
    return found


def _drafts(counted: tuple[CountedNeed, ...], found: Choices, text: TextAnalysis, active: tuple[Mention, ...],
            context: ApprovedContext, registration: WorkflowRegistration) -> tuple[Draft, ...]:
    result = []
    undecided = undecided_periods(text)
    spans = _spans(counted, text.question)
    targets = tuple(_subject_mentions(need, span, active, registration) for need, span in zip(counted, spans, strict=True))
    periods = tuple(_window_mentions(need, span, found, text, active, context, registration)
                    for need, span in zip(counted, spans, strict=True))
    before = tuple(_values_read_before(index, counted, spans, targets, text, active) for index in range(len(counted)))
    for index, (need, span) in enumerate(zip(counted, spans, strict=True)):
        producer = _produces(index, counted, registration)
        subjects, windows = targets[index], periods[index]
        others = frozenset(identifier for marks in (targets, periods) for identifier in _others_values(
            index, counted, span, tuple(mentions[0] if len(mentions) == 1 else None for mentions in marks), active,
        ))
        own = (item for item in active if span.covers(item.span) and item.id not in others and item.id not in before[index]
               and _belongs(item, need, subjects, windows, producer, any(map(span.covers, undecided))))
        lent = (item for item in active if any(values.get(item.id) == index for values in before))
        strays = () if subjects else _strays(need, span, active, registration)
        anchors = sorted(dict.fromkeys((*own, *lent, *subjects, *strays, *windows)), key=lambda item: item.span)
        origin = Origin.OPERATION if need.operands else Origin.PRODUCER if producer else Origin.TERM
        result.append(Draft(f"n{index + 1}", need.intent, tuple(item.id for item in anchors),
                            clause_of(span, need.intent, text, active).id, span, origin))
    return tuple(result)


def _operation(need: CountedNeed, draft: Draft, drafts: tuple[Draft, ...], operations: tuple[OperationDraft, ...],
               text: TextAnalysis, context: ApprovedContext, registration: WorkflowRegistration) -> OperationDraft | None:
    kind = need.source.calculation
    if not need.operands or kind is None:
        return None
    named = next((item for item in operations if item.intent == need.intent and item.kind == kind
                  and draft.span.overlaps(item.span)), None)
    if named is not None:
        return named
    mentions = tuple(text.mention(anchor) for anchor in draft.anchors)
    rule = registration.intents[need.intent]
    targets = tuple(item for item in mentions if _explicit(item) in need.subjects)
    if not targets and (rule.default_target is None or rule.target_type is None
                        or not unnamed_target(draft, drafts, text, context, rule.target_type, registration)):
        return None
    return requested_operation(kind, draft, targets,
                               tuple(item for item in mentions if isinstance(term := item.payload, PeriodTerm)
                                     and term.edge == PeriodEdge.WINDOW), text)


def _empty[T](status: SlotStatus, evidence: tuple[str, ...] = ()) -> SlotValue[T]:
    return SlotValue(None, Source.NONE, status, None, evidence, None, None)


def _ignored_period(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, registration: WorkflowRegistration
                    ) -> PeriodSlots:
    """기간을 받지 않는 조회는 기간 없이 실행하고, 그 구절에 적힌 기간을 적용하지 못한 근거로 남깁니다."""
    others = tuple(other for other in drafts if _accepts_period(other.intent, registration) or other.intent in SPECIAL_INTENTS)
    own = tuple(map(text.mention, draft.anchors))
    asked = max((item.span.start for item in own if item.type == MentionType.INTENT), default=draft.span.start)

    def belongs_elsewhere(period: Mention) -> bool:
        """다른 요구가 쓰는 기간입니다. "어제 연결 상태와 통신 건수"처럼 이 조회 앞에 적은 기간은 함께 말한 것으로 봅니다."""
        term = period.payload
        assert isinstance(term, PeriodTerm)
        if term.kind == PeriodKind.HISTORY or term.relative_to is not None:
            # "그 시간", "당시"는 다른 요구에 적은 기간을 다시 가리킵니다.
            return any(text.mention(anchor).type == MentionType.PERIOD for other in others for anchor in other.anchors)
        users = tuple(other for other in others if period.id in other.anchors)
        return bool(users) and (period.span.end > asked or any(user.span.covers(period.span) for user in users))

    evidence = () if undecided_periods(text) else tuple(
        item.id for item in own if item.type == MentionType.PERIOD and not belongs_elsewhere(item))
    slot = _empty(SlotStatus.ABSENT, evidence)
    return PeriodSlots(slot, slot)


def _referred_target(target: SlotValue[str], need: CountedNeed, target_type: str, context: ApprovedContext,
                     registration: WorkflowRegistration) -> SlotValue[str]:
    """원문에 이름이 없는 대상을 모델이 승인 문맥의 값으로 골랐으면 그 참조에 결속합니다."""
    # 유형이 다른 대상만 적혀 있어도 모델이 고른 이 유형의 승인 대상이 있으면 그 대상을 씁니다.
    other_type = target.status == SlotStatus.INVALID and target.source == Source.NONE
    if target.status != SlotStatus.UNRESOLVED and not other_type or len(need.subjects) != 1:
        return target
    refs = tuple(ref for ref in context.refs if ref.tag == RefTag.TARGET and ref.target == need.subjects[0]
                 and fits_target_type(ref.target_type, ref.target, target_type, registration))
    if not refs:
        return target
    ref = min(refs, key=lambda item: (item.kind != RefKind.REQUEST, item.order))
    source = Source.REQUEST if ref.kind == RefKind.REQUEST else Source.HISTORY
    return SlotValue(ref.target, source, SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE, (*target.evidence, ref.id), ref.id, None)


def _inherited[T](slot: SlotValue[T], value: T | None, ref: str) -> SlotValue[T]:
    if value is None or slot.evidence or slot.source != Source.NONE or slot.status not in {
        SlotStatus.ABSENT, SlotStatus.UNRESOLVED,
    }:
        return slot
    return SlotValue(value, Source.HISTORY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (ref,), ref, None)


def _resumed(need: Need, ref: ContextRef, text: TextAnalysis, registration: WorkflowRegistration) -> Need:
    """이어받은 요구에서 이미 확정됐던 대상·기간·항목을 채웁니다."""
    rule = registration.intents[need.intent]
    target = _inherited(need.target, ref.target if rule.target_type is not None else None, ref.id)
    period = need.period
    if ref.period is not None and "period" in rule.fields:
        period = PeriodSlots(_inherited(period.start, ref.period[0], ref.id), _inherited(period.end, ref.period[1], ref.id))
    outputs = need.outputs
    if (ref.intent == need.intent and ref.outputs and "outputs" not in ref.missing and set(ref.outputs) <= set(rule.outputs)
            and not any(isinstance(item.payload, OutputTerm) and (not item.payload.outputs or any(owner == need.intent for owner, _ in item.payload.outputs))
                        for item in text.mentions)):
        outputs = tuple(OutputSlot(name, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE) for name in ref.outputs)
    return replace(need, target=target, period=period, outputs=outputs)


def _with_default(period: PeriodSlots, fallback: PeriodSlots | None) -> PeriodSlots:
    """어떤 근거도 붙지 않은 빈 기간에만 기본 기간을 씁니다."""
    unsaid: SlotValue[datetime] = _empty(SlotStatus.UNRESOLVED)
    return fallback if fallback is not None and period == PeriodSlots(unsaid, unsaid) else period


def _with_moment(period: PeriodSlots, around: PeriodSlots | None) -> PeriodSlots:
    """기간이 하나도 붙지 않았고 시각 하나를 말했으면 그 앞뒤를 씁니다."""
    unsaid = all(slot.source == Source.NONE and slot.status in {SlotStatus.UNRESOLVED, SlotStatus.ABSENT} and not slot.evidence
                 for slot in (period.start, period.end))
    return around if around is not None and unsaid else period


def _kind(intent: str, operation: OperationDraft | None, registration: WorkflowRegistration) -> NeedKind:
    if intent in SPECIAL_INTENTS:
        return NeedKind(intent)
    if operation is not None:
        return NeedKind.OPERATION
    return NeedKind.DOC if registration.intents[intent].action in {"EXPLAIN", "HOW_TO"} else NeedKind.READ


def _need(draft: Draft, drafts: tuple[Draft, ...], counted: CountedNeed, operation: OperationDraft | None,
          text: TextAnalysis, context: ApprovedContext, registration: WorkflowRegistration) -> Need:
    absent: SlotValue[str] = _empty(SlotStatus.ABSENT)
    need = Need(draft.id, _kind(draft.intent, operation, registration), draft.intent, draft.anchors, draft.clause, draft.span,
                absent, PeriodSlots(_empty(SlotStatus.ABSENT), _empty(SlotStatus.ABSENT)), (),
                resolve_selectors(draft, text, registration), None, (),
                resolve_resume(draft, text, context, registration))
    rule = registration.intents.get(draft.intent)
    if rule is None:
        return need
    need = replace(need, conditions=resolve_conditions(draft, drafts, text, registration),
                   outputs=resolve_outputs(draft, drafts, text, registration))
    ref = next((ref for ref in context.refs if ref.tag == RefTag.RESUME and ref.id == need.resume.ref), None)
    # 앞에서 기간을 되물었는데 이번에도 말하지 않았으면 다시 확인합니다.
    fallback = default_period(rule, draft, drafts, text, context) if ref is None or "period" not in ref.missing else None
    reads = rule.action in {"READ", "INVESTIGATE"}
    ignored = _ignored_period(draft, drafts, text, registration) if reads and "period" not in rule.fields else None
    around = around_moment(draft, drafts, text, context, registration) if "period" in rule.fields else None
    if operation is not None:
        resolved = resolve_operation(operation, drafts, text, context, registration)
        resolved = replace(resolved, operands=tuple(
            replace(operand, period=ignored or until_now(_with_default(_with_moment(operand.period, around), fallback), rule, text, context))
            for operand in resolved.operands))
        fixed = tuple(dict.fromkeys(OutputSlot(slot.value, slot.status, slot.decided_by)
                                    for operand in resolved.operands if (slot := operand.output).value is not None))
        return replace(need, operation=resolved, outputs=fixed or need.outputs)
    unnamed = False
    if rule.target_type is not None:
        target = resolve_target(draft, drafts, text, context, registration)
        unnamed = (rule.default_target is not None and target.status == SlotStatus.UNRESOLVED and not target.evidence
                   and unnamed_target(draft, drafts, text, context, rule.target_type, registration))
        if not unnamed:
            target = _referred_target(target, counted, rule.target_type, context, registration)
    else:
        # 대상을 받지 않는 조회는 이름이 적혀 있어도 그대로 읽습니다. 그 이름은 읽은 값에서 찾아 답합니다.
        target = absent
    need = replace(need, target=target, period=ignored or _with_moment(resolve_period(draft, drafts, text, context, registration), around))
    if ref is not None:
        need = _resumed(need, ref, text, registration)
    need = replace(need, period=until_now(_with_default(need.period, fallback), rule, text, context))
    if unnamed and need.target.status == SlotStatus.UNRESOLVED and (ref is None or "target" not in ref.missing):
        need = replace(need, target=default_target(rule))
    return need


def _with_repeats(need: Need, counted: CountedNeed, registration: WorkflowRegistration) -> Need:
    """같은 조회를 다시 적은 줄이 물은 항목과 처음·마지막 선택을 더합니다. 이름을 새로 부른 줄이면 요구의 구간도 거기까지입니다."""
    if not counted.repeats:
        return need
    rule = registration.intents[need.intent]
    asked = {name for repeat in counted.repeats for name in repeat.outputs}
    held = {slot.name for slot in need.outputs}
    outputs = need.outputs
    if not asked <= held:
        # 앞 줄이 대상과 기간만 적은 것이면 아무것도 말하지 않았을 때의 기본 항목은 물은 것이 아닙니다.
        wanted = asked if counted.unnamed else asked | held
        outputs = tuple(OutputSlot(name, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE) for name in rule.outputs if name in wanted)
    chosen = {slot.value for slot in need.selectors}
    selectors = tuple(SlotValue(selector, Source.EXPLICIT, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (), None, None)
                      for selector in dict.fromkeys(selector for repeat in counted.repeats for selector in repeat.selectors) if selector not in chosen)
    ends = [repeat.span.end for repeat in counted.repeats if repeat.names or repeat.filters]
    return replace(need, outputs=outputs, selectors=(*need.selectors, *selectors), span=Span(need.span.start, max((need.span.end, *ends))))


def _bound(needs: tuple[Need, ...]) -> tuple[Need, ...]:
    """앞 요구의 값을 쓰는 칸은 그 요구가 값을 실제로 돌려줄 때만 남깁니다."""
    produced = {(need.id, output.name) for need in needs if need.intent not in SPECIAL_INTENTS
                for output in need.outputs if output.status in _RESOLVED}

    def check[T](slot: SlotValue[T], owner: str) -> SlotValue[T]:
        dependency = slot.dependency
        if dependency is None or dependency.producer != owner and (dependency.producer, dependency.output) in produced:
            return slot
        return replace(slot, value=None, status=SlotStatus.INVALID, decided_by=DecidedBy.SERVER_UNIQUE, dependency=None)

    def period(slots: PeriodSlots, owner: str) -> PeriodSlots:
        return replace(slots, start=check(slots.start, owner), end=check(slots.end, owner))

    return tuple(replace(
        need, target=check(need.target, need.id), period=period(need.period, need.id),
        operation=need.operation and replace(need.operation, operands=tuple(
            replace(item, target=check(item.target, need.id), period=period(item.period, need.id))
            for item in need.operation.operands
        )),
    ) for need in needs)


def _with_file_text(need: Need, said: str, rule: IntentRule) -> Need:
    """파일을 읽는 요구가 본문을 물었으면 본문 항목을 넣습니다. "… 파일 보여 줘"의 "파일"은 위치를 묻는 말이 아니라 대상을 부르는 말입니다."""
    if need.file is None or rule.file_read is None or not asks_file_text(said):
        return need
    held = {slot.name: slot for slot in need.outputs}
    path = rule.file_read.outputs["text"].path
    held |= {name: OutputSlot(name, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE) for name, output in rule.outputs.items() if output.path == path and name not in held}
    return replace(need, outputs=tuple(held[name] for name in rule.outputs if name in held))


def _with_sought(need: Need, needs: tuple[Need, ...], text: TextAnalysis, registration: WorkflowRegistration) -> Need:
    """질문이 말한 찾을 낱말과 코드 파일을 채웁니다. 요구가 하나면 질문 전체에서, 여럿이면 그 요구의 구간에서 읽습니다."""
    rule = registration.intents.get(need.intent)
    if rule is None:
        return need
    said = text.question if len(needs) == 1 else need.span.text(text.question)
    if rule.file_read is not None:
        return _with_file_text(replace(need, file=read_file(said, need.target.value)), said, rule)

    def targets(item: Need) -> set[str]:
        slots = tuple(operand.target for operand in item.operation.operands) if item.operation else (item.target,)
        return {slot.value for slot in slots if slot.value is not None}

    held, others = targets(need), {value for other in needs for value in targets(other)}
    names = held | {name for value in held for name in registration.aliases.get(rule.target_type or "", {}).get(value, ())}
    names |= {mention.span.text(text.question) for mention in text.of_type(MentionType.TARGET) if _explicit(mention) in held}
    return replace(need, search=read_search(said, names, others, registration, rule))


def build_graph(text: TextAnalysis, context: ApprovedContext, counted: tuple[CountedNeed, ...], found: Choices,
                registration: WorkflowRegistration) -> RequirementGraph:
    """센 요구의 수와 순서를 그대로 지킵니다. 여기서는 칸만 채우고 요구를 더하거나 합치지 않습니다."""
    presentation = resolve_presentation(text, context, bool(counted), registration)
    if not counted and presentation.kind is None:
        counted = (CountedNeed(ReadNeed("", None, CLARIFY, ()), CLARIFY, (), ()),)
    active = usable_mentions(text)
    candidates = build_operations(text, registration)
    drafts = _drafts(counted, found, text, active, context, registration)
    operations = tuple(_operation(need, draft, drafts, candidates, text, context, registration)
                       for need, draft in zip(counted, drafts, strict=True))
    needs = _bound(tuple(_with_repeats(_need(draft, drafts, need, operation, text, context, registration), need, registration)
                         for draft, need, operation in zip(drafts, counted, operations, strict=True)))
    needs = tuple(_with_sought(need, needs, text, registration) for need in needs)
    overflow = needs[registration.max_needs].span if len(needs) > registration.max_needs else None
    return RequirementGraph(needs if overflow is None else (), presentation, overflow)
