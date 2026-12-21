"""호출 뒤 결정 순서입니다(analysis-v5.md 5.3, 5.4). 판정을 반영해 요구 그래프를 확정합니다."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from itertools import groupby

from ..registration import WorkflowRegistration
from .mentions import _REQUEST_ASSUME
from .operations import OperationDraft, apply_overflow, build_operations, distribute, merge_needs, resolve_operation
from .slot_period import resolve_conditions, resolve_period, resolve_selectors
from .slot_refs import cancelled_resumes, resolve_outputs, resolve_presentation, resolve_resume, resolve_target
from .types import (
    KEEP, NONE_OPTION, NOT_REQUEST, SPECIAL_INTENTS, Analysis, Answers, ClauseMood, DecidedBy,
    DecisionPoint, DecisionType, Draft, ExtraVerdict, FormatTerm, Independence, IntentTerm, MentionType, Need, NeedKind,
    NonRequest, NonRequestReason, Operation, Origin, OutputSlot, OutputTerm, PeriodSlots, ReferenceKind, ReferenceTerm, RefTag,
    RequirementGraph, SlotStatus, SlotValue, Source, Span, TargetKind, TargetTerm, TextAnalysis, ValueTerm, Verdict,
)


_RESOLVED = frozenset({SlotStatus.FIXED, SlotStatus.CHOSEN})
_NON_REQUEST = frozenset(NonRequestReason) - {NonRequestReason.SELECTOR, NonRequestReason.SELF_CONDITION}
_EXTRA_BOUNDARY = re.compile(r"[,;!?。](?=\s|$)|\n")
_EDGE_PUNCTUATION = ",;.!?。"
_OBJECT_FREE_REQUEST = re.compile(
    r"(?:(?:같이|함께|아울러)\s+)?(?:알려|보여|확인해|조회해)\s*"
    r"(?:줘(?:요)?|주(?:세요|십시오|시겠어요|시겠습니까|실래요|실\s*수\s*있나요|실\s*수\s*있을까요))"
)


@dataclass(frozen=True)
class _Judged:
    draft: Draft
    clarify: bool = False
    outputs: tuple[str, ...] | None = None


def _valid_choices(point: DecisionPoint, choices: tuple[str, ...]) -> bool:
    return (bool(choices) and len(set(choices)) == len(choices) and (point.multiple or len(choices) == 1)
            and (NONE_OPTION not in choices or choices == (NONE_OPTION,))
            and set(choices) <= {option.value for option in point.options})


def _answers(analysis: Analysis, verdict: Verdict) -> Answers:
    choices_by_index: defaultdict[int, list[tuple[str, ...]]] = defaultdict(list)
    for answer in verdict.points:
        index = answer.ref.removeprefix("D")
        if answer.ref.startswith("D") and index.isascii() and index.isdecimal():
            # 자리 맞춤이 있는 송신 ID와 P5가 반환한 위치 ID를 같은 판단으로 봅니다.
            position = index.lstrip("0")
            if position and len(position) <= len(str(len(analysis.points))):
                choices_by_index[int(position)].append(answer.choices)
    answers: Answers = dict.fromkeys(analysis.local_clarify, (NONE_OPTION,))
    for position, point in enumerate(analysis.points, 1):
        if point.key not in answers:
            choices = choices_by_index.get(position, [])
            answers[point.key] = (choices[0] if len(choices) == 1 and _valid_choices(point, choices[0])
                                  else (NONE_OPTION,))
    return answers


def _covers(span: Span, records: tuple[Span, ...]) -> bool:
    end = span.start
    for record in sorted(records):
        if record.start > end:
            break
        end = max(end, record.end)
        if end >= span.end:
            return True
    return False


def _kind(intent: str, operation: Operation | OperationDraft | None,
          registration: WorkflowRegistration) -> NeedKind:
    if intent in SPECIAL_INTENTS:
        return NeedKind(intent)
    if operation is not None:
        return NeedKind.OPERATION
    rule = registration.intents[intent]
    return NeedKind.DOC if rule.action in {"EXPLAIN", "HOW_TO"} and rule.document is not None else NeedKind.READ


def _block_records(text: TextAnalysis) -> tuple[NonRequest, ...]:
    return tuple(record for record in text.non_requests if record.reason in _NON_REQUEST)


def _record(text: TextAnalysis, clause: str, span: Span, reason: NonRequestReason) -> NonRequest:
    return NonRequest(span, reason, clause,
                      tuple(item.id for item in text.mentions if item.clause == clause and span.covers(item.span)))


def _extra_span(text: TextAnalysis, clause: Span, anchor: Span, reserved: tuple[Span, ...]) -> Span | None:
    if not clause.covers(anchor) or any(span.overlaps(anchor) for span in reserved):
        return None
    separators = tuple(Span(match.start(), match.end()) for match in
                       _EXTRA_BOUNDARY.finditer(text.question, clause.start, clause.end))
    boundaries = (*reserved, *separators)
    start = max((span.end for span in boundaries if clause.start <= span.end <= anchor.start), default=clause.start)
    end = min((span.start for span in boundaries if anchor.end <= span.start <= clause.end), default=clause.end)
    while start < anchor.start and (text.question[start].isspace() or text.question[start] in _EDGE_PUNCTUATION):
        start += 1
    while end > anchor.end and (text.question[end - 1].isspace() or text.question[end - 1] in _EDGE_PUNCTUATION):
        end -= 1
    return Span(start, end)


def _extra_requests(analysis: Analysis, extras: tuple[ExtraVerdict, ...], judged: list[_Judged],
                    records: list[NonRequest], operations: tuple[OperationDraft, ...],
                    registration: WorkflowRegistration) -> tuple[_Judged, ...]:
    text = analysis.text
    mentions = {item.id: item for item in text.mentions}
    clauses = {clause.id: clause for clause in text.clauses}
    occupied = {anchor for item in judged for anchor in (*item.draft.anchors, item.draft.clause)}
    occupied.update(mention for record in records for mention in record.mentions)
    occupied.update(record.clause for record in records if record.span.covers(clauses[record.clause].span))
    options: defaultdict[str, set[tuple[str, str]]] = defaultdict(set)
    for extra in extras:
        if extra.anchor not in occupied and (extra.anchor in mentions or extra.anchor in clauses):
            options[extra.anchor].add((extra.intent, extra.kind))
    result: list[_Judged] = []
    # 절과 그 아래 언급을 동시에 추가하면 먼저 등장한 요구가 근거를 차지합니다.
    for anchor in sorted(options, key=lambda item: (mentions[item].span if item in mentions else clauses[item].span, item)):
        mention = mentions.get(anchor)
        clause = clauses[mention.clause if mention is not None else anchor]
        if anchor in occupied:
            continue
        reserved = (*(record.span for record in records),
                    *(item.draft.span for item in (*judged, *result)))
        span = _extra_span(text, clause.span, mention.span if mention is not None else clause.span, reserved)
        if span is None:
            continue
        anchors = tuple(
            item.id for item in text.mentions if item.clause == clause.id and item.id not in occupied
            and span.covers(item.span)
        )
        intents = {intent for intent, _ in options[anchor]}
        intent = min(intents)
        operation = next((item for item in operations if item.intent == intent and item.mention in anchors), None)
        valid = (len(intents) == 1 and (intent in SPECIAL_INTENTS or intent in registration.intents)
                 and (intent, _kind(intent, operation, registration)) in options[anchor])
        draft = Draft(f"E{len(result) + 1}", intent if valid else NeedKind.CLARIFY,
                      anchors, clause.id, span, Origin.EXTRA)
        result.append(_Judged(draft, not valid))
        occupied.update((*anchors, clause.id))
    return tuple(result)


def _pure_presentation(analysis: Analysis, verdict: Verdict, registration: WorkflowRegistration) -> bool:
    if analysis.candidates or not analysis.uncovered or verdict.extra:
        return False
    presentation = resolve_presentation(analysis.text, analysis.context, (), {}, registration=registration).slot
    if presentation.kind is None or presentation.answer.status != SlotStatus.FIXED:
        return False
    mentions = analysis.text.mentions
    return all(isinstance(m.payload, FormatTerm) or (
        isinstance(m.payload, ReferenceTerm) and m.payload.kind == ReferenceKind.ANSWER
    ) for m in mentions) and all(
        any(item.span.covers(m.span) for m in mentions) for item in analysis.uncovered
    )


def _judge(analysis: Analysis, verdict: Verdict, operations: tuple[OperationDraft, ...],
           registration: WorkflowRegistration) -> tuple[tuple[_Judged, ...], tuple[NonRequest, ...]]:
    text = analysis.text
    candidates: defaultdict[str, list[str]] = defaultdict(list)
    coverage: defaultdict[str, list[tuple[str, tuple[str, ...]]]] = defaultdict(list)
    for answer in verdict.candidates:
        candidates[answer.ref].append(answer.choice)
    for answer in verdict.coverage:
        coverage[answer.ref].append((answer.choice, answer.outputs))
    judged: list[_Judged] = []
    records = list(text.non_requests)
    denied: list[Draft] = []
    blocked = _block_records(text)
    spans = tuple(record.span for record in blocked)
    blocked_mentions = {identifier for record in blocked for identifier in record.mentions}
    blocked_mentions.update(mention.id for mention in text.mentions if _covers(mention.span, spans))
    kept: list[Draft] = []
    selected_clauses: set[str] = set()
    for candidate in analysis.candidates:
        draft, point = candidate.draft, candidate.judgement
        if _covers(draft.span, spans) or (draft.anchors and set(draft.anchors) <= blocked_mentions):
            continue
        choices = tuple(candidates[draft.id]) if point.key not in analysis.local_clarify else ()
        choice = choices[0] if len(choices) == 1 and _valid_choices(point, choices) else NONE_OPTION
        if choice == NOT_REQUEST:
            denied.append(draft)
            continue
        intent = draft.intent if choice in {KEEP, NONE_OPTION} else choice
        judged.append(_Judged(replace(draft, intent=intent), choice == NONE_OPTION))
        if choice == KEEP:
            kept.append(draft)
        if choice == KEEP or choice in registration.intents:
            selected_clauses.add(draft.clause)
    model_drafts = tuple(c.draft for c in analysis.candidates if c.judgement.key not in analysis.local_clarify)
    predecessors = {right.id: left for left, right in zip(text.clauses[:-1], text.clauses[1:], strict=True)}
    pure_presentation = _pure_presentation(analysis, verdict, registration)
    for item in analysis.uncovered:
        if _covers(item.span, spans):
            continue
        choices = coverage[item.id] if item.judgement.key not in analysis.local_clarify else []
        choice, outputs = choices[0] if len(choices) == 1 else (NONE_OPTION, ())
        valid_choice = len(choices) == 1 and _valid_choices(item.judgement, (choice,))
        if not valid_choice:
            choice = NONE_OPTION
        elif pure_presentation:
            choice, outputs = NOT_REQUEST, ()
        elif choice == NOT_REQUEST and outputs and len(set(outputs)) == len(outputs):
            # 미대응 범위에 이미 확정된 후보의 산출물만 반복한 경우 독립 요구를 만들지 않습니다.
            parents = [draft for draft in kept if item.span.covers(draft.span)]
            if len(parents) == 1 and parents[0].intent in registration.intents:
                fixed = resolve_outputs(parents[0], model_drafts, text, registration, {}).slot
                if set(outputs) <= {output.name for output in fixed if output.status == SlotStatus.FIXED}:
                    outputs = ()
        elif choice == NONE_OPTION and not outputs:
            # 앞 절의 요청을 마무리하는 목적어 없는 서술어는 같은 요구에 속합니다.
            previous = predecessors.get(item.clause)
            if (previous is not None and previous.id in selected_clauses
                    and _REQUEST_ASSUME.search(previous.span.text(text.question))
                    and not any(item.span.overlaps(m.span) for m in text.mentions)
                    and _OBJECT_FREE_REQUEST.fullmatch(item.span.text(text.question))):
                choice = NOT_REQUEST
        if choice == NOT_REQUEST and not outputs:
            records.append(_record(text, item.clause, item.span, NonRequestReason.BACKGROUND))
            continue
        rule = registration.intents.get(choice)
        allowed = set(rule.outputs) if rule is not None else set()
        valid = choice not in {NONE_OPTION, NOT_REQUEST} and len(set(outputs)) == len(outputs) and set(outputs) <= allowed
        anchors = tuple(part.id for part in text.mentions if part.clause == item.clause
                        and item.span.covers(part.span) and part.id not in blocked_mentions)
        draft = Draft(item.id, choice if valid else NeedKind.CLARIFY, anchors, item.clause, item.span, Origin.UNCOVERED)
        judged.append(_Judged(draft, not valid, outputs if valid and outputs else None))
    for draft in denied:
        peers = tuple(item.draft for item in judged if item.draft.clause == draft.clause)
        if not peers:
            records.append(_record(text, draft.clause, draft.span, NonRequestReason.BACKGROUND))
            continue
        shared = {anchor for peer in peers for anchor in peer.anchors}
        exclusive = tuple(text.mention(anchor) for anchor in draft.anchors if anchor not in shared)
        if exclusive:
            span = Span(min(item.span.start for item in exclusive), max(item.span.end for item in exclusive))
            records.append(NonRequest(span, NonRequestReason.BACKGROUND, draft.clause,
                                      tuple(item.id for item in exclusive)))
    judged.extend(_extra_requests(analysis, verdict.extra, judged, records, operations, registration))
    return tuple(judged), tuple(dict.fromkeys(records))


def _inherited[T](slot: SlotValue[T], value: T | None, ref: str) -> SlotValue[T]:
    if value is None or slot.evidence or slot.source != Source.NONE or slot.status not in {
        SlotStatus.ABSENT, SlotStatus.UNRESOLVED,
    }:
        return slot
    return SlotValue(value, Source.HISTORY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (ref,), ref, None)


def _unfilled[T]() -> SlotValue[T]:
    return SlotValue(None, Source.NONE, SlotStatus.ABSENT, None, (), None, None)


def _operation_outputs(operation: Operation, asserted: tuple[OutputSlot, ...] | None,
                       ) -> tuple[Operation, tuple[OutputSlot, ...]]:
    fixed = tuple(dict.fromkeys(OutputSlot(slot.value, slot.status, slot.decided_by)
                                for operand in operation.operands if (slot := operand.output).value is not None))
    if asserted is None:
        return operation, fixed
    if len(asserted) == len(fixed) == 1 and asserted[0].status in _RESOLVED and asserted[0].name == fixed[0].name:
        return operation, asserted
    operands = tuple(replace(operand, output=replace(operand.output, value=None, status=SlotStatus.UNRESOLVED))
                     for operand in operation.operands)
    return replace(operation, operands=operands), tuple(replace(output, status=SlotStatus.UNRESOLVED)
                                                         for output in asserted)


def _independence(target: SlotValue[str], period: PeriodSlots, operation: Operation | None,
                  has_conditions: bool) -> Independence:
    sources = {target.source, period.start.source, period.end.source}
    if operation is not None:
        sources.update(slot.source for operand in operation.operands
                       for slot in (operand.target, operand.period.start, operand.period.end))
    if Source.DEPENDENCY in sources:
        return Independence.CONSUMER
    return Independence.CONDITIONAL if has_conditions else Independence.INDEPENDENT


def _targetless_slot(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
                     registration: WorkflowRegistration) -> SlotValue[str]:
    peers = tuple(peer for peer in drafts if peer.id != draft.id
                  and (rule := registration.intents.get(peer.intent)) is not None and rule.target_type is not None)
    evidence = tuple(mention.id for mention in text.of_type(MentionType.TARGET, draft.clause)
                     if mention.id in draft.anchors and draft.span.covers(mention.span)
                     and not any(mention.id in peer.anchors for peer in peers))
    if evidence:
        return SlotValue(None, Source.NONE, SlotStatus.INVALID, DecidedBy.SERVER_UNIQUE, evidence, None, None)
    return _unfilled()


def _make_need(item: _Judged, drafts: tuple[Draft, ...], analysis: Analysis, answers: Answers,
               operation: OperationDraft | None, registration: WorkflowRegistration) -> Need:
    draft, text, context = item.draft, analysis.text, analysis.context
    clarify = item.clarify
    target: SlotValue[str] = _unfilled()
    period = PeriodSlots(_unfilled(), _unfilled())
    outputs: tuple[OutputSlot, ...] = ()
    resolved_operation = None
    conditions = ()
    rule = registration.intents.get(draft.intent)
    selectors = resolve_selectors(draft, text, registration)
    resume = resolve_resume(draft, text, context, answers, registration=registration).slot
    if rule is not None:
        if operation is None:
            if rule.target_type is not None:
                target = resolve_target(draft, drafts, text, context, registration, answers).slot
            elif rule.action in {"READ", "INVESTIGATE"}:
                target = _targetless_slot(draft, drafts, text, registration)
            period = resolve_period(draft, drafts, text, context, registration, answers).slot
        else:
            resolved_operation = resolve_operation(operation, drafts, text, context, registration)
        periods = ((period,) if resolved_operation is None
                   else tuple(operand.period for operand in resolved_operation.operands))
        conditions = resolve_conditions(draft, drafts, text, registration, periods=periods)
        if item.outputs is not None:
            outputs = tuple(OutputSlot(name, SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE) for name in item.outputs)
        else:
            outputs = resolve_outputs(draft, drafts, text, registration, answers).slot
        if resolved_operation is not None:
            asserted = outputs if item.outputs is not None or f"{draft.id}/outputs" in answers else None
            resolved_operation, operation_outputs = _operation_outputs(resolved_operation, asserted)
            outputs = operation_outputs or outputs
        inherited = next((ref for ref in context.refs if ref.tag == RefTag.RESUME and ref.id == resume.ref), None)
        if inherited is not None and resolved_operation is None:
            target = _inherited(target, inherited.target if rule.target_type is not None else None, inherited.id)
            if inherited.period is not None and "period" in rule.fields:
                period = PeriodSlots(_inherited(period.start, inherited.period[0], inherited.id),
                                     _inherited(period.end, inherited.period[1], inherited.id))
            if (not clarify and inherited.intent == draft.intent and inherited.outputs
                    and "outputs" not in inherited.missing and set(inherited.outputs) <= set(rule.outputs)
                    and not any(isinstance(m.payload, OutputTerm) for m in text.mentions)):
                outputs = tuple(OutputSlot(name, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE)
                                for name in inherited.outputs)
    intent = NeedKind.CLARIFY if clarify else draft.intent
    kind = _kind(intent, resolved_operation, registration)
    return Need(draft.id, kind, intent, DecidedBy.SERVER_UNIQUE if clarify else DecidedBy.MODEL_CHOICE,
                draft.anchors, draft.clause, draft.span,
                _independence(target, period, resolved_operation, bool(conditions)), target, period, outputs,
                selectors, resolved_operation, conditions, resume)


def _slot_requires_clarification(need: Need, registration: WorkflowRegistration) -> bool:
    rule = registration.intents.get(need.intent)
    return (need.resume.status == SlotStatus.UNRESOLVED
            or (need.target.status == SlotStatus.INVALID and need.target.source != Source.DEPENDENCY)
            or (rule is not None and "period" not in rule.fields and need.period.start.status == SlotStatus.INVALID))


def _clarify_slots(need: Need, registration: WorkflowRegistration) -> Need:
    if _slot_requires_clarification(need, registration):
        return replace(need, kind=NeedKind.CLARIFY, intent=NeedKind.CLARIFY, decided_by=DecidedBy.SERVER_UNIQUE)
    return need


def _own_position(need: Need, text: TextAnalysis) -> int:
    own = (item.span.start for anchor in need.anchors if (
        isinstance((item := text.mention(anchor)).payload, IntentTerm) and need.intent in item.payload.intents
    ) or (
        isinstance(item.payload, OutputTerm) and any(intent == need.intent for intent, _ in item.payload.outputs)
    ) or (need.kind == NeedKind.DOC and item.type == MentionType.DOC))
    return min(own, default=need.span.start)


def _order_same_start(needs: tuple[Need, ...], text: TextAnalysis) -> tuple[Need, ...]:
    ordered: list[Need] = []
    for _, peers in groupby(sorted(needs, key=lambda item: item.span.start), key=lambda item: item.span.start):
        group = tuple(peers)
        if len(group) > 1 and len({item.clause for item in group}) == 1 and all(
            item.independence == Independence.INDEPENDENT and item.kind in {NeedKind.READ, NeedKind.DOC}
            for item in group
        ):
            group = tuple(sorted(group, key=lambda item: _own_position(item, text)))
        ordered.extend(group)
    return tuple(ordered)


def _check_producers(needs: tuple[Need, ...], registration: WorkflowRegistration,
                     ) -> tuple[tuple[Need, ...], tuple[str, ...]]:
    producers = {need.id: need for need in needs if need.kind in {NeedKind.READ, NeedKind.OPERATION, NeedKind.DOC}
                 and not _slot_requires_clarification(need, registration)}
    checked: list[Need] = []
    unanswered: list[str] = []
    for need in needs:
        missing = False

        def check[T](slot: SlotValue[T]) -> SlotValue[T]:
            nonlocal missing
            dependency = slot.dependency
            if dependency is None and not (slot.source == Source.DEPENDENCY and slot.status in _RESOLVED):
                return slot
            if dependency is not None and dependency.producer != need.id:
                producer = producers.get(dependency.producer)
                if producer is not None and any(output.name == dependency.output and output.status in _RESOLVED
                                                for output in producer.outputs):
                    return slot
            missing = True
            return replace(slot, value=None, status=SlotStatus.INVALID, decided_by=DecidedBy.SERVER_UNIQUE,
                           dependency=None)

        def period(slots: PeriodSlots) -> PeriodSlots:
            return PeriodSlots(check(slots.start), check(slots.end))

        conditions = tuple(condition if condition.producer is None or condition.producer in producers else
                           replace(condition, producer=None, status=SlotStatus.HELD) for condition in need.conditions)
        operation = need.operation
        if operation is not None:
            operation = replace(operation, operands=tuple(replace(operand, target=check(operand.target),
                                                                   period=period(operand.period))
                                                          for operand in operation.operands))
        checked.append(replace(need, target=check(need.target), period=period(need.period),
                               operation=operation, conditions=conditions))
        if (missing or conditions != need.conditions) and need.clause is not None:
            unanswered.append(need.clause)
    return tuple(checked), tuple(unanswered)


def _uncovered_evidence(needs: tuple[Need, ...], text: TextAnalysis,
                        records: tuple[NonRequest, ...]) -> tuple[str, ...]:
    covered = {need.clause for need in needs}
    accounted = {identifier for record in records for identifier in record.mentions}
    for need in needs:
        operands = need.operation.operands if need.operation is not None else ()
        targets = (need.target, *(operand.target for operand in operands))
        periods = (need.period, *(operand.period for operand in operands))
        boundaries = tuple(slot for slots in periods for slot in (slots.start, slots.end))
        grounded = {*need.anchors, *(identifier for slot in targets for identifier in slot.evidence),
                    *(identifier for slot in boundaries for identifier in slot.evidence),
                    *need.resume.evidence}
        value_evidence = {identifier for slot in boundaries if slot.source == Source.DEPENDENCY
                          for identifier in slot.evidence}
        grounded.update(term.target_modifier for mention in text.of_type(MentionType.VALUE)
                        if mention.id in value_evidence and isinstance(term := mention.payload, ValueTerm)
                        and term.target_modifier is not None)
        topic_kind = need.kind in {NeedKind.DOC, NeedKind.CLARIFY, NeedKind.UNSUPPORTED, NeedKind.OUT_OF_SCOPE}
        sole_owner = topic_kind and sum(peer.clause == need.clause for peer in needs) == 1
        for mention in text.of_type(MentionType.TARGET, need.clause):
            if not (sole_owner or need.span.covers(mention.span)) or not isinstance(term := mention.payload, TargetTerm):
                continue
            if topic_kind:
                grounded.add(mention.id)
            elif term.kind == TargetKind.ANAPHOR and all(slot.status in _RESOLVED for slot in targets[1:]):
                if (operands and term.count == len(operands)
                        or not operands and need.resume.ref is not None and need.target.status in _RESOLVED):
                    grounded.add(mention.id)
        covered.update(item.clause for item in text.mentions if item.id in grounded)
        accounted.update(grounded)
    requests = tuple(clause for clause in text.clauses if clause.mood == ClauseMood.REQUEST)
    unmatched = tuple(clause.id for clause in requests if clause.id not in covered and not _covers(
        clause.span, tuple(record.span for record in records if record.clause == clause.id)
    ))
    request_ids = {clause.id for clause in requests} - set(unmatched)
    targets = tuple(item.id for item in text.of_type(MentionType.TARGET) if item.clause in request_ids
                    and item.id not in accounted
                    and not _covers(item.span, tuple(record.span for record in text.non_requests)))
    return (*unmatched, *targets)


def decide(analysis: Analysis, verdict: Verdict | None, registration: WorkflowRegistration) -> RequirementGraph:
    """verdict가 None이면 모델에게 묻지 않은 경우입니다. 모델 선택이 필요한 칸은 모두 확인으로 보냅니다."""
    text, context = analysis.text, analysis.context
    verdict = verdict if verdict is not None else Verdict((), (), (), ())
    answers = _answers(analysis, verdict)
    operations = build_operations(text, registration)
    judged, records = _judge(analysis, verdict, operations, registration)
    by_id = {item.draft.id: item for item in judged}
    selected_operations = {item.draft.id: operation for item in judged for operation in operations
                           if item.draft.intent == operation.intent and operation.mention in item.draft.anchors
                           and (item.draft.origin in {Origin.OPERATION, Origin.EXTRA, Origin.UNCOVERED})}
    distribution = distribute(tuple(item.draft for item in judged),
                              tuple(dict.fromkeys(selected_operations.values())), text, answers)
    unselected = {point.subject for point in distribution.points} | {
        point.subject for point in analysis.points if point.type == DecisionType.DISTRIBUTION
        and answers.get(point.key) == (NONE_OPTION,)
    } | {key.removesuffix("/distribution") for key in analysis.local_clarify if key.endswith("/distribution")}
    selected: list[_Judged] = []
    for draft in distribution.slot:
        base = by_id.get(draft.id) or by_id[draft.id.rsplit(".", 1)[0]]
        missing_operation = (draft.origin == Origin.OPERATION and draft.intent in registration.intents
                             and _kind(draft.intent, None, registration) == NeedKind.READ
                             and draft.id not in selected_operations)
        selected.append(replace(base, draft=draft, clarify=(base.clarify or base.draft.id in unselected
                                                           or missing_operation)))
    producers = tuple(item.draft for item in selected if not item.clarify)
    needs = tuple(_make_need(item, producers if not item.clarify else (*producers, item.draft), analysis, answers,
                             selected_operations.get(item.draft.id), registration) for item in selected)
    presentation = resolve_presentation(text, context, tuple(item.draft for item in selected), answers,
                                        registration=registration).slot
    if presentation.kind is not None and presentation.answer.status != SlotStatus.ABSENT:
        formatting = {mention.clause for mention in text.mentions if (
            isinstance(mention.payload, FormatTerm) and mention.payload.kind == presentation.kind
            or isinstance(mention.payload, ReferenceTerm) and mention.payload.kind == ReferenceKind.ANSWER
        )}
        records = tuple(dict.fromkeys((*records, *(
            _record(text, clause.id, clause.span, NonRequestReason.PRESENTATION)
            for clause in text.clauses if clause.id in formatting and not any(need.clause == clause.id for need in needs)
        ))))
    # 합치기는 존재하는 생산자 ID만 재번호화할 수 있습니다.
    needs, invalid_before = _check_producers(needs, registration)
    merged = merge_needs(_order_same_start(needs, text), text)
    needs, invalid_after = _check_producers(merged, registration)
    # 슬롯 오류가 있는 독립 요청도 사용자가 요청한 의도 수에 들어갑니다.
    _, overflow = apply_overflow(tuple(need for need in needs if need.kind != NeedKind.CLARIFY), registration.max_needs)
    needs = tuple(_clarify_slots(need, registration) for need in needs)
    unmatched = _uncovered_evidence(needs, text, records)
    if unmatched and presentation.pure:
        presentation = replace(presentation, pure=False)
    positions = {part.id: part.span for part in (*text.clauses, *text.mentions)}
    unanswered = tuple(sorted(dict.fromkeys((*unmatched, *invalid_before, *invalid_after)), key=positions.__getitem__))
    if overflow is not None:
        needs = ()
    operand_overflow = min((operation.span for identifier, operation in selected_operations.items()
                            if operation.overflow and not by_id[identifier].clarify), default=None)
    if operand_overflow is not None and (overflow is None or operand_overflow < overflow):
        needs, overflow = (), operand_overflow
    return RequirementGraph(needs, records, presentation, overflow, cancelled_resumes(text, context), unanswered)
