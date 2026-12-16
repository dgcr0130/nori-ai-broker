"""호출 전 서버 선분석입니다(analysis-v5.md 5.1). 요구 후보·미대응 절·칸 판단 지점을 만듭니다."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from ..registration import WorkflowRegistration
from .mentions import analyze_text
from .operations import OperationDraft, build_operations, distribute
from .slot_period import resolve_period
from .slot_refs import (
    _CONTINUATION, _reply_slots, cancelled_resumes, resolve_outputs, resolve_presentation, resolve_resume,
    resolve_target,
)
from .types import (
    KEEP, NONE_OPTION, NOT_REQUEST, SPECIAL_INTENTS, Analysis, ApprovedContext, Candidate, Clause, ClauseMood,
    DecisionPoint, DecisionType, DistributiveKind, DistributiveTerm, Draft, FormatTerm, IntentTerm,
    Mention, MentionType, NonRequestReason, OffsetStatus, Option, Origin, OutputState, OutputTerm, ParseStatus, PeriodEdge,
    PeriodKind, PeriodTerm, RefKind, RefTag, ReferenceKind, ReferenceTerm, SlotStatus, SlotValue, Span,
    TargetKind, TargetTerm, TextAnalysis, UncoveredClause, ValueEdge, ValueTerm,
    WriteMood, WriteTerm,
)


_DOCUMENT_ACTIONS = frozenset({"EXPLAIN", "HOW_TO"})
_SPECIAL_ALTERNATIVES = ("OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY")
_SELF_CHECK = re.compile(r"확인\s*(?:할\s*수\s*있나요|해\s*주(?:세요|실래요|시겠어요))")
_DISCOURSE_POINTER = re.compile(
    r"(?<!\w)(?:두\s*항목|둘\s*다|각각|모두|그것|그\s*(?:값|결과))"
    r"(?:(?=$|\W)|(?=(?:이|가|은|는|을|를|도|만|의|과|와|에|에서|로|으로|부터|까지)(?!\w)))"
)
_SENTENCE_END = re.compile(r"[.!?。！？；;\r\n]")
_RESUME_EVIDENCE = frozenset({MentionType.REFERENCE, MentionType.TARGET, MentionType.PERIOD})
_DEFINITE_NONREQUEST = frozenset({
    NonRequestReason.EXCLUDED, NonRequestReason.QUOTED, NonRequestReason.NEGATED, NonRequestReason.CANCELLED,
    NonRequestReason.COMPLETED, NonRequestReason.PARAMETER, NonRequestReason.PRESENTATION, NonRequestReason.SELECTOR,
})
_LABELS = {
    KEEP: "그대로 요청",
    NOT_REQUEST: "요청 아님",
    NONE_OPTION: "해당 없음",
    "GENERAL_HELP": "일반 도움말",
    "UNSUPPORTED": "수행 불가",
    "CLARIFY": "확인 필요",
    "OUT_OF_SCOPE": "범위 밖",
}


def _blocked(text: TextAnalysis) -> frozenset[str]:
    return frozenset(item.id for item in text.mentions if any(
        record.reason != NonRequestReason.SELF_CONDITION and record.clause == item.clause
        and (item.id in record.mentions or record.span.covers(item.span))
        for record in text.non_requests
    ))


def _instant_choices(term: ValueTerm, registration: WorkflowRegistration) -> tuple[tuple[str, str], ...]:
    return tuple(dict.fromkeys(
        (intent, name) for intent, name in term.outputs
        if (rule := registration.intents.get(intent)) is not None
        and (output := rule.outputs.get(name)) is not None
        and output.kind == "instant" and term.selector in output.selectors
    ))


def _term_drafts(text: TextAnalysis, active: tuple[Mention, ...],
                 registration: WorkflowRegistration) -> tuple[Draft, ...]:
    drafts: list[Draft] = []
    followers = {left.id: right for left, right in zip(text.clauses[:-1], text.clauses[1:], strict=True)}
    self_conditions = {record.clause for record in text.non_requests
                       if record.reason == NonRequestReason.SELF_CONDITION}
    for clause in text.clauses:
        local = tuple(item for item in active if item.clause == clause.id)
        values = tuple(item for item in local if isinstance(item.payload, ValueTerm))
        groups: dict[str, list[str]] = {}
        for item in local:
            term = item.payload
            if isinstance(term, IntentTerm):
                for intent in term.intents:
                    if any(isinstance(value.payload, ValueTerm) and value.payload.edge != ValueEdge.NONE
                           and value.span.covers(item.span)
                           and any(name == intent for name, _ in _instant_choices(value.payload, registration))
                           for value in values):
                        continue
                    groups.setdefault(intent, []).append(item.id)
            elif isinstance(term, WriteTerm) and term.mood in {
                WriteMood.IMPERATIVE, WriteMood.ABOUT_ACTION, WriteMood.AMBIGUOUS,
            }:
                drafts.append(Draft("", "UNSUPPORTED", (item.id,), clause.id, item.span, Origin.TERM))

        request = followers.get(clause.id)
        for intent, anchors in groups.items():
            anchors.extend(
                item.id for item in values if isinstance(item.payload, ValueTerm)
                and not item.payload.anaphor and item.payload.edge == ValueEdge.NONE
                and any(name == intent for name, _ in _instant_choices(item.payload, registration))
            )
            if (clause.id in self_conditions and request is not None and request.mood == ClauseMood.REQUEST
                    and _SELF_CHECK.fullmatch(request.span.text(text.question))):
                anchors.extend(item.id for item in local if isinstance(item.payload, OutputTerm)
                               and any(name == intent for name, _ in item.payload.outputs))
                drafts.append(Draft("", intent, tuple(anchors), request.id, request.span, Origin.TERM))
            else:
                drafts.append(Draft("", intent, tuple(anchors), clause.id, clause.span, Origin.TERM))
    return tuple(drafts)


def _renumber_mentions(text: TextAnalysis, additions: tuple[Mention, ...]) -> tuple[TextAnalysis, dict[str, str]]:
    if not additions:
        return text, {item.id: item.id for item in text.mentions}
    ordered = sorted((*text.mentions, *additions), key=lambda item: item.span.start)
    ids = {item.id: f"m{index}" for index, item in enumerate(ordered, 1)}
    mentions: list[Mention] = []
    for item in ordered:
        payload = item.payload
        if isinstance(payload, PeriodTerm) and payload.relative_to is not None:
            payload = replace(payload, relative_to=ids[payload.relative_to])
        elif isinstance(payload, ValueTerm) and payload.target_modifier is not None:
            payload = replace(payload, target_modifier=ids[payload.target_modifier])
        mentions.append(replace(item, id=ids[item.id], payload=payload))
    records = tuple(replace(record, mentions=tuple(ids[anchor] for anchor in record.mentions))
                    for record in text.non_requests)
    return replace(text, mentions=tuple(mentions), non_requests=records), ids


def _discourse_antecedents(text: TextAnalysis, index: int) -> frozenset[str]:
    boundary = text.clauses[index].span.start
    concessions = {record.clause for record in text.non_requests if record.reason == NonRequestReason.CONCESSIVE}
    antecedents: set[str] = set()
    for clause in reversed(text.clauses[:index]):
        if _SENTENCE_END.search(text.question, clause.span.end, boundary):
            break
        if clause.mood != ClauseMood.BACKGROUND and not (
            clause.mood == ClauseMood.CONDITION and clause.id in concessions
        ):
            break
        antecedents.add(clause.id)
        boundary = clause.span.start
    return frozenset(antecedents)


def _discourse_drafts(text: TextAnalysis, resumes: tuple[Draft, ...], registration: WorkflowRegistration
                      ) -> tuple[TextAnalysis, tuple[Draft, ...]]:
    blocked = _blocked(text)
    definite = tuple(record.span for record in text.non_requests if record.reason in _DEFINITE_NONREQUEST)
    resumed = {draft.clause for draft in resumes}
    additions: list[Mention] = []
    inherited: list[Draft] = []
    for index, clause in enumerate(text.clauses):
        if clause.mood != ClauseMood.REQUEST or clause.id in resumed or any(
            item.id not in blocked for item in text.of_type(MentionType.INTENT, clause.id)
        ):
            continue
        matched = (Span(*match.span()) for match in _DISCOURSE_POINTER.finditer(
            text.question, clause.span.start, clause.span.end,
        ))
        pointers = tuple(span for span in matched if not any(record.overlaps(span) for record in definite))
        if not pointers:
            continue
        clauses = _discourse_antecedents(text, index)
        antecedents = tuple(item for item in text.mentions if item.clause in clauses
                            and item.type in {MentionType.INTENT, MentionType.OUTPUT, MentionType.TARGET}
                            and not any(record.covers(item.span) for record in definite))
        intents = tuple(dict.fromkeys(intent for item in antecedents if isinstance(item.payload, IntentTerm)
                                     for intent in item.payload.intents if intent in registration.intents))
        if not intents:
            continue
        cues: list[str] = []
        for span in pointers:
            existing = next((item for item in text.of_type(MentionType.DISTRIBUTIVE, clause.id)
                             if item.span == span), None)
            if existing is not None:
                cues.append(existing.id)
                continue
            identifier = f"{clause.id}/{len(cues)}"
            # 지시어는 앞말의 값을 가리키지만 기간 경계나 새 생산값은 만들지 않습니다.
            term = ValueTerm((), None, OffsetStatus.NONE, None, ValueEdge.NONE, True, None)
            additions.append(Mention(identifier, MentionType.VALUE, span, clause.id, term))
            cues.append(identifier)
        for intent in intents:
            terms = tuple(item for item in antecedents if isinstance(item.payload, IntentTerm)
                          and intent in item.payload.intents)
            term_clauses = {item.clause for item in terms}
            targets = tuple(item for item in antecedents if item.type == MentionType.TARGET)
            scoped_targets = tuple(item for item in targets if item.clause in term_clauses)
            # 각 절이 대상을 명시하면 다른 절의 대상이 같은 후보에 섞이지 않게 합니다.
            selected_targets = scoped_targets or tuple(item for item in targets if item.span.end <= terms[0].span.start)
            anchors = tuple(item.id for item in antecedents if (
                item in selected_targets or item in terms or isinstance(item.payload, OutputTerm) and (
                    any(name == intent for name, _ in item.payload.outputs)
                    or item.clause in term_clauses and item.payload.state == OutputState.UNMATCHED_COORDINATE
                )
            ))
            inherited.append(Draft("", intent, (*anchors, *cues), clause.id, clause.span, Origin.TERM))
    text, ids = _renumber_mentions(text, tuple(additions))
    return text, tuple(replace(draft, anchors=tuple(ids[anchor] for anchor in draft.anchors))
                       for draft in (*resumes, *inherited))


def _resume_background(text: TextAnalysis, previous: Clause | None) -> tuple[Mention, ...]:
    if previous is None or previous.mood != ClauseMood.BACKGROUND:
        return ()
    blocked = tuple(record for record in text.non_requests if record.clause == previous.id
                    and record.reason not in {NonRequestReason.BACKGROUND, NonRequestReason.SELF_CONDITION})
    return tuple(item for item in text.mentions if item.clause == previous.id
                 and item.type in _RESUME_EVIDENCE
                 and not any(item.id in record.mentions or record.span.covers(item.span) for record in blocked)
                 and (not isinstance(item.payload, ReferenceTerm) or item.payload.kind == ReferenceKind.RESUME))


def _redundant_resume_pointer(item: Mention, background: tuple[Mention, ...], supplied: set[str],
                              question: str) -> bool:
    term = item.payload
    if isinstance(term, TargetTerm) and term.kind == TargetKind.ANAPHOR and term.count in (None, 1):
        return sum(peer.id in supplied and isinstance(peer.payload, TargetTerm)
                   and peer.payload.target_type == term.target_type for peer in background) == 1
    if (isinstance(term, PeriodTerm) and term.kind == PeriodKind.HISTORY and term.edge == PeriodEdge.WINDOW
            and item.span.text(question).startswith("그")):
        return sum(peer.id in supplied and isinstance(peer.payload, PeriodTerm)
                   and peer.payload.edge == PeriodEdge.WINDOW for peer in background) == 1
    return False


def _resume_drafts(text: TextAnalysis, context: ApprovedContext,
                   registration: WorkflowRegistration) -> tuple[TextAnalysis, tuple[Draft, ...]]:
    cancelled = set(cancelled_resumes(text, context))
    refs = {ref.id: ref for ref in context.refs
            if ref.kind == RefKind.HISTORY and ref.tag == RefTag.RESUME and ref.id not in cancelled}
    if not refs:
        return text, ()
    blocked = _blocked(text)
    supplied = {item.id for item, slot in _reply_slots(text) if slot in {"target", "period"}}
    previous_by_clause = {right.id: left for left, right in zip(text.clauses[:-1], text.clauses[1:], strict=True)}
    evidence_by_clause: dict[str, tuple[str, ...]] = {}
    references: list[Mention] = []
    for clause in text.clauses:
        if clause.mood != ClauseMood.REQUEST:
            continue
        local = tuple(item for item in text.mentions if item.clause == clause.id and item.id not in blocked)
        if any(item.type == MentionType.INTENT for item in local):
            continue
        background = _resume_background(text, previous_by_clause.get(clause.id))
        own = tuple(item for item in local if item.type in _RESUME_EVIDENCE
                    and (not isinstance(item.payload, ReferenceTerm) or item.payload.kind == ReferenceKind.RESUME)
                    and not _redundant_resume_pointer(item, background, supplied, text.question))
        anchors = tuple(item.id for item in (*background, *own))
        if not any(isinstance(item.payload, ReferenceTerm) for item in own):
            if any(item.type not in {MentionType.TARGET, MentionType.PERIOD} for item in local):
                continue
            if supplied.isdisjoint(anchors):
                continue
            match = _CONTINUATION.search(text.question, clause.span.start, clause.span.end)
            if match is None:
                continue
            span = Span(*match.span())
            if any(record.clause == clause.id and record.span.covers(span)
                   and record.reason != NonRequestReason.SELF_CONDITION for record in text.non_requests):
                continue
            # 짧은 답의 이어받기 표지도 원문 좌표로 남겨 후속 단계에서 같은 참조를 해석합니다.
            references.append(Mention(clause.id, MentionType.REFERENCE, span, clause.id,
                                      ReferenceTerm(ReferenceKind.RESUME, None, None)))
            anchors = (*anchors, clause.id)
        evidence_by_clause[clause.id] = anchors

    text, ids = _renumber_mentions(text, tuple(references))
    drafts: list[Draft] = []
    for clause_id, evidence in evidence_by_clause.items():
        anchors = tuple(ids[anchor] for anchor in evidence)
        draft = Draft("", "CLARIFY", anchors, clause_id, text.clause(clause_id).span, Origin.TERM)
        slot = resolve_resume(draft, text, context, {}, registration=registration).slot
        ref = refs.get(slot.ref) if slot.ref is not None else None
        if ref is not None and ref.intent is not None:
            draft = replace(draft, intent=ref.intent)
        drafts.append(draft)
    return text, tuple(drafts)


def _producer_period(value: Mention, text: TextAnalysis, local: tuple[Mention, ...],
                     active: tuple[Mention, ...]) -> Mention | None:
    def windows(items: tuple[Mention, ...]) -> tuple[Mention, ...]:
        return tuple(item for item in items if isinstance(item.payload, PeriodTerm)
                     and item.payload.edge == PeriodEdge.WINDOW and item.payload.status != ParseStatus.UNPARSED)

    before = tuple(item for item in local if item.span.end <= value.span.start)
    previous = next((clause for clause in reversed(text.clauses)
                     if clause.span.end <= text.clause(value.clause).span.start), None)
    periods = windows(before)
    if not periods and previous is not None and previous.mood == ClauseMood.CONDITION:
        periods = windows(tuple(item for item in active if item.clause == previous.id))
    if len(periods) == 1:
        return periods[0]
    if len(periods) > 1 and any(item.type == MentionType.VALUE for item in before
                               if periods[-2].span.end <= item.span.start < periods[-1].span.start):
        return periods[-1]
    return None


def _producer_targets(value: Mention, period: Mention, target_type: str | None,
                      active: tuple[Mention, ...]) -> tuple[Mention, ...]:
    term = value.payload
    assert isinstance(term, ValueTerm)
    targets = tuple(item for item in active if isinstance(item.payload, TargetTerm)
                    and item.payload.target_type == target_type)
    if term.target_modifier is not None:
        return tuple(item for item in targets if item.id == term.target_modifier)
    local = tuple(item for item in targets if item.clause == value.clause and item.span.end <= value.span.start)
    if not local and value.clause != period.clause:
        local = tuple(item for item in targets if item.clause == period.clause)
    return tuple({item.payload: item for item in reversed(local)}.values())[::-1]


def _producer_drafts(text: TextAnalysis, active: tuple[Mention, ...], terms: tuple[Draft, ...],
                     registration: WorkflowRegistration, operations: tuple[OperationDraft, ...]) -> tuple[Draft, ...]:
    drafts: list[Draft] = []
    claimed = {anchor for draft in terms for anchor in draft.anchors}
    for value in active:
        term = value.payload
        if not isinstance(term, ValueTerm) or term.anaphor or value.id in claimed:
            continue
        choices = _instant_choices(term, registration)
        if len(choices) != 1:
            continue
        intent, _ = choices[0]
        if any(operation.intent == intent and operation.operand_targets and operation.span.covers(value.span)
               for operation in operations):
            continue
        if term.edge != ValueEdge.NONE and any(
            item.clause == value.clause and item.span.end <= value.span.start
            and item.id in claimed and isinstance(item.payload, ValueTerm)
            and item.payload.selector == term.selector
            and choices == _instant_choices(item.payload, registration)
            for item in active
        ):
            continue
        local = tuple(item for item in active if item.clause == value.clause)
        period = _producer_period(value, text, local, active)
        if period is None:
            continue
        targets = _producer_targets(value, period, registration.intents[intent].target_type, active)
        each = any(isinstance(item.payload, DistributiveTerm) and item.payload.kind == DistributiveKind.EACH
                   and item.span.end <= value.span.start for item in local)
        if len(targets) != 1 and not (targets and each and term.edge == ValueEdge.NONE):
            continue
        start = min(item.span.start for item in (*targets, period, value) if item.clause == value.clause)
        span = Span(start, value.span.end)
        drafts.append(Draft("", intent, (value.id, *(item.id for item in targets), period.id),
                            value.clause, span, Origin.PRODUCER))
    return tuple(drafts)


def _bound_term(draft: Draft, local: tuple[Mention, ...], text: TextAnalysis) -> tuple[Draft, ...]:
    display = tuple(text.mention(anchor) for anchor in draft.anchors
                    if text.mention(anchor).type == MentionType.VALUE)
    edges = tuple(item for item in local if isinstance(item.payload, ValueTerm)
                  and item.payload.edge != ValueEdge.NONE)
    if not display or not edges:
        return (draft,)
    last_value = max(item.span.end for item in display)
    boundary = next((item.span.start for item in edges if item.span.start >= last_value), None)
    if boundary is None:
        return (draft,)
    # 표시할 시각의 원래 조회 기간을 그 시각으로 시작하는 후속 구간과 분리합니다.
    before = tuple(anchor for anchor in draft.anchors if text.mention(anchor).span.start < boundary)
    after = tuple(anchor for anchor in draft.anchors if text.mention(anchor).span.start >= boundary)
    producer = replace(draft, anchors=before, span=Span(draft.span.start, boundary))
    if not after:
        return (producer,)
    return producer, replace(draft, anchors=after, span=Span(boundary, draft.span.end))


def _bind_value_scopes(terms: tuple[Draft, ...], producers: tuple[Draft, ...], active: tuple[Mention, ...],
                       text: TextAnalysis, registration: WorkflowRegistration) -> tuple[Draft, ...]:
    result: list[Draft] = []
    for clause in text.clauses:
        local = tuple(item for item in active if item.clause == clause.id)
        scoped = tuple(piece for draft in terms if draft.clause == clause.id
                       for piece in _bound_term(draft, local, text))
        consumers = tuple(
            draft for draft in scoped if (rule := registration.intents.get(draft.intent)) is not None
            and "period" in rule.fields
            and all(text.mention(anchor).type == MentionType.INTENT for anchor in draft.anchors)
        )
        following = {draft: min(text.mention(anchor).span.start for anchor in draft.anchors)
                     for draft in consumers}
        boundaries: dict[Draft, list[Mention]] = {}
        for item in local:
            if not isinstance(item.payload, ValueTerm) or item.payload.edge == ValueEdge.NONE:
                continue
            choice = min((draft for draft, start in following.items() if start >= item.span.end),
                         key=following.__getitem__, default=None)
            if choice is not None:
                boundaries.setdefault(choice, []).append(item)
        producer_periods = {anchor for draft in producers if draft.clause == clause.id
                            for anchor in draft.anchors if text.mention(anchor).type == MentionType.PERIOD}
        for draft in scoped:
            edges = boundaries.get(draft)
            if not edges:
                result.append(draft)
                continue
            first_intent = min(text.mention(anchor).span.start for anchor in draft.anchors)
            start = edges[0].span.start
            has_operation = any(item.type == MentionType.OPERATION for item in local)
            has_display = any(text.mention(anchor).type == MentionType.VALUE for peer in scoped
                              if peer.intent == draft.intent for anchor in peer.anchors)
            end = min((item.span.start for item in local if has_operation and has_display
                       and isinstance(item.payload, PeriodTerm) and item.payload.edge == PeriodEdge.WINDOW
                       and item.span.start > max(text.mention(anchor).span.end for anchor in draft.anchors)),
                      default=draft.span.end)
            span = Span(start, end)
            modifiers = {item.payload.target_modifier for item in edges if isinstance(item.payload, ValueTerm)}
            targets = tuple(item.id for item in local if isinstance(item.payload, TargetTerm)
                            and item.id not in modifiers and start <= item.span.start < first_intent)
            periods = tuple(item.id for item in local if isinstance(item.payload, PeriodTerm)
                            and item.id not in producer_periods and span.covers(item.span))
            outputs = tuple(item.id for item in local if isinstance(item.payload, OutputTerm)
                            and item.payload.state == OutputState.POSITIVE and span.covers(item.span)
                            and any(intent == draft.intent for intent, _ in item.payload.outputs)
                            and not any(edge.span.overlaps(item.span) for edge in edges))
            # V를 같은 의도의 근거 ID로 붙이면 기간 해석기가 그 값을 자체 생산으로 판단합니다.
            edge_anchors = tuple(item.id for item in edges if isinstance(item.payload, ValueTerm)
                                 and (item.payload.anaphor or all(
                                     intent != draft.intent for intent, _ in item.payload.outputs
                                 )))
            result.append(replace(draft, span=span, anchors=(*draft.anchors, *edge_anchors,
                                                            *targets, *periods, *outputs)))
    return tuple(result)


def _operation_draft(operation: OperationDraft, active: tuple[Mention, ...]) -> Draft:
    anchors = tuple(dict.fromkeys((
        operation.mention, *operation.operand_targets, *operation.operand_periods,
        *(item.id for item in active if operation.span.covers(item.span)
          and isinstance(item.payload, IntentTerm) and operation.intent in item.payload.intents),
    )))
    return Draft("", operation.intent, anchors, operation.clause, operation.span, Origin.OPERATION)


def _keep_term(draft: Draft, operations: tuple[OperationDraft, ...], text: TextAnalysis) -> bool:
    if any(text.mention(anchor).type == MentionType.VALUE for anchor in draft.anchors) and any(
        isinstance(item.payload, ValueTerm) and item.payload.edge != ValueEdge.NONE
        and item.span.start >= draft.span.start for item in text.of_type(MentionType.VALUE)
    ):
        # 시각 생산과 파생 구간 조회는 연산에 공급하는 별도 요구입니다.
        return True
    return not any(
        operation.intent == draft.intent
        and all(operation.span.covers(text.mention(anchor).span) for anchor in draft.anchors)
        for operation in operations
    )


def _anchor_after_operation(draft: Draft, operations: tuple[OperationDraft, ...],
                            active: tuple[Mention, ...], text: TextAnalysis) -> Draft:
    first = min(text.mention(anchor).span.start for anchor in draft.anchors)
    previous = max((text.mention(operation.mention).span.end for operation in operations
                    if operation.clause == draft.clause and text.mention(operation.mention).span.end <= first),
                   default=None)
    if previous is None:
        return draft
    targets = tuple(item.id for item in active if item.clause == draft.clause and item.type == MentionType.TARGET
                    and previous <= item.span.start < first)
    return replace(draft, anchors=tuple(dict.fromkeys((*draft.anchors, *targets))))


def _candidate_position(draft: Draft, text: TextAnalysis) -> Span:
    if draft.origin == Origin.OPERATION:
        return text.mention(draft.anchors[0]).span
    return min(text.mention(anchor).span for anchor in draft.anchors)


def _assign_ids(drafts: tuple[Draft, ...], text: TextAnalysis) -> tuple[Draft, ...]:
    return tuple(replace(draft, id=f"S{index}") for index, draft in enumerate(
        sorted(drafts, key=lambda draft: _candidate_position(draft, text)), 1,
    ))


def _options(values: tuple[str, ...], registration: WorkflowRegistration) -> tuple[Option, ...]:
    return tuple(
        Option(name, registration.intents[name].description if name in registration.intents else _LABELS[name])
        for name in dict.fromkeys(values)
    )


def _judgement(draft: Draft, text: TextAnalysis, registration: WorkflowRegistration) -> DecisionPoint:
    write = next((term for anchor in draft.anchors if isinstance(term := text.mention(anchor).payload, WriteTerm)),
                 None)
    key = f"{draft.id}/judgement"
    if write is not None and write.mood in {WriteMood.ABOUT_ACTION, WriteMood.AMBIGUOUS}:
        guides = tuple(name for name, rule in registration.intents.items() if rule.action == "HOW_TO")
        choices = _options(("UNSUPPORTED", *guides, NOT_REQUEST, NONE_OPTION), registration)
        return DecisionPoint(key, DecisionType.WRITE_MOOD, draft.id, "이 쓰기 표현은 어떤 요청인가요?",
                             choices, False)
    grounded = {name for item in text.of_type(MentionType.INTENT, draft.clause)
                if isinstance(item.payload, IntentTerm) for name in item.payload.intents}
    documents = tuple(name for name, rule in registration.intents.items() if rule.action in _DOCUMENT_ACTIONS)
    business = grounded.difference(documents)
    registered = tuple(name for name in registration.intents if not business or name in grounded)
    alternatives = tuple(name for name in (*documents, *_SPECIAL_ALTERNATIVES, *registered) if name != draft.intent)
    choices = _options((KEEP, NOT_REQUEST, *alternatives, NONE_OPTION), registration)
    return DecisionPoint(key, DecisionType.CANDIDATE, draft.id, "이 후보가 나타내는 요청을 골라 주세요.",
                         choices, False)


def _fully_covered(span: Span, records: tuple[Span, ...]) -> bool:
    end = span.start
    for record in sorted(records):
        if record.start > end:
            break
        end = max(end, record.end)
    return end >= span.end


def _uncovered(text: TextAnalysis, drafts: tuple[Draft, ...], registration: WorkflowRegistration
               ) -> tuple[TextAnalysis, tuple[UncoveredClause, ...]]:
    covered = {draft.clause for draft in drafts}
    covered.update(text.mention(anchor).clause for draft in drafts for anchor in draft.anchors)
    requested: list[Clause] = []
    uncertain: list[Clause] = []
    for clause in text.clauses:
        if clause.id in covered:
            continue
        local = tuple(item for item in text.mentions if item.clause == clause.id)
        format_change = any(isinstance(item.payload, FormatTerm) for item in local) and any(
            isinstance(item.payload, ReferenceTerm) and item.payload.kind == ReferenceKind.ANSWER for item in local
        )
        if format_change:
            continue
        records = tuple(record for record in text.non_requests if record.clause == clause.id)
        ordinary = tuple(record.span for record in records if record.reason != NonRequestReason.SELF_CONDITION)
        if clause.mood == ClauseMood.REQUEST and not _fully_covered(clause.span, ordinary):
            requested.append(clause)
        elif not drafts and not _fully_covered(clause.span, tuple(
            record.span for record in records if record.reason in _DEFINITE_NONREQUEST
        )):
            uncertain.append(clause)

    if not drafts and not requested:
        requested = uncertain
        reconsidered = {clause.id for clause in uncertain}
        # 재판정하는 절의 배경 기록은 후속 판정에서 절 전체를 막지 않도록 제거합니다.
        text = replace(text, non_requests=tuple(
            record for record in text.non_requests if record.clause not in reconsidered
            or record.reason not in {NonRequestReason.BACKGROUND, NonRequestReason.CONCESSIVE}
        ))

    choices = _options((*registration.intents, *SPECIAL_INTENTS, NOT_REQUEST, NONE_OPTION), registration)
    outputs = tuple((name, tuple(rule.outputs)) for name, rule in registration.intents.items())
    uncovered: list[UncoveredClause] = []
    for index, clause in enumerate(requested, 1):
        identifier = f"U{index}"
        judgement = DecisionPoint(f"{identifier}/judgement", DecisionType.UNCOVERED, identifier,
                                  "이 절에는 어떤 요청이 있나요?", choices, False)
        uncovered.append(UncoveredClause(identifier, clause.id, clause.span, judgement, outputs))
    return text, tuple(uncovered)


def _registration_facts(draft: Draft, text: TextAnalysis, registration: WorkflowRegistration,
                        target: SlotValue[str], period: SlotValue[datetime]) -> tuple[str, ...]:
    rule = registration.intents.get(draft.intent)
    if rule is None:
        return ()
    facts: list[str] = []
    if rule.target_type is None and target.status == SlotStatus.INVALID:
        facts.extend(f"{draft.intent}는 대상을 받지 않아 '{item.span.text(text.question)}'을(를) 지정할 수 없습니다"
                     for anchor in target.evidence if (item := text.mention(anchor)).clause == draft.clause
                     and isinstance(item.payload, TargetTerm) and item.payload.value is not None)
    if "period" not in rule.fields and period.status == SlotStatus.INVALID:
        facts.extend(f"{draft.intent}는 기간을 받지 않아 '{item.span.text(text.question)}' 기준으로 조회할 수 없습니다"
                     for anchor in period.evidence if (item := text.mention(anchor)).clause == draft.clause
                     and isinstance(item.payload, PeriodTerm) and item.payload.kind == PeriodKind.EXPLICIT)
    if rule.target_type is not None and target.status == SlotStatus.UNRESOLVED and not target.evidence:
        facts.append(f"{draft.intent}에 지정된 대상이 없습니다")
    return tuple(dict.fromkeys(facts))


def analyze(question: str, registration: WorkflowRegistration, context: ApprovedContext,
            admitted: frozenset[DecisionType]) -> Analysis:
    """승인되지 않은 판단 종류는 묻지 않고 local_clarify에 넣습니다(5.4, 6.11)."""
    text = analyze_text(question, registration, ZoneInfo(context.zone), context.reference_time)
    if question and not text.clauses:
        text = replace(text, clauses=(Clause("c1", Span(0, len(question)), ClauseMood.BACKGROUND),))
    text, resumes = _resume_drafts(text, context, registration)
    text, contextual = _discourse_drafts(text, resumes, registration)
    blocked = _blocked(text)
    active = tuple(item for item in text.mentions if item.id not in blocked)
    terms = _term_drafts(text, active, registration)
    operations = build_operations(text, registration)
    producers = _producer_drafts(text, active, terms, registration, operations)
    terms = _bind_value_scopes(terms, producers, active, text, registration)
    initial = _assign_ids((
        *(_anchor_after_operation(draft, operations, active, text)
          for draft in terms if _keep_term(draft, operations, text)),
        *contextual, *producers, *(_operation_draft(operation, active) for operation in operations),
    ), text)
    distribution = distribute(initial, operations, text, {})
    # 의미와 근거가 완전히 같은 초안은 칸 해석에서도 동일하게 취급합니다.
    unique: dict[Draft, Draft] = {}
    for draft in distribution.slot:
        unique.setdefault(replace(draft, id=""), draft)
    drafts = tuple(unique.values())
    text, uncovered = _uncovered(text, drafts, registration)
    candidates: list[Candidate] = []
    points = list(distribution.points)
    local: list[str] = []
    for draft in drafts:
        target = resolve_target(draft, drafts, text, context, registration, {})
        outputs = resolve_outputs(draft, drafts, text, registration, {})
        period = resolve_period(draft, drafts, text, context, registration, {})
        resume = resolve_resume(draft, text, context, {}, registration=registration)
        points.extend((*target.points, *outputs.points, *period.points, *resume.points))
        facts = _registration_facts(draft, text, registration, target.slot, period.slot.start)
        judgement = _judgement(draft, text, registration)
        candidates.append(Candidate(draft, judgement, facts))
        if judgement.type not in admitted:
            local.append(judgement.key)
    points.extend(resolve_presentation(text, context, drafts, {}, registration=registration).points)
    local.extend(item.judgement.key for item in uncovered if item.judgement.type not in admitted)
    positions = {draft.id: _candidate_position(draft, text).start for draft in (*initial, *drafts)}
    positions.update((item.id, item.span.start) for item in text.mentions)
    by_key: dict[str, DecisionPoint] = {}
    for point in sorted(points, key=lambda item: positions.get(item.subject, len(question))):
        by_key.setdefault(point.key, point)
    local.extend(point.key for point in by_key.values() if point.type not in admitted)
    return Analysis(text, context, tuple(candidates), uncovered,
                    tuple(point for point in by_key.values() if point.type in admitted),
                    registration.max_needs + 1, tuple(local))
