"""호출 전 서버 선분석입니다(analysis-v5.md 5.1). 요구 후보·미대응 절·칸 판단 지점을 만듭니다."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime

from ..registration import IntentRule, WorkflowRegistration
from .mentions import analyze_text
from .operations import OperationDraft, build_operations, distribute
from .slot_period import resolve_period
from .slot_refs import (
    _CONTINUATION, _reply_slots, cancelled_resumes, resolve_outputs, resolve_presentation, resolve_resume,
    resolve_target,
)
from .types import (
    KEEP, NONE_OPTION, NOT_REQUEST, SPECIAL_INTENTS, Analysis, ApprovedContext, Candidate, Clause, ClauseMood, ConditionTerm, ContextRef,
    DecisionPoint, DecisionType, DistributiveKind, DistributiveTerm, DocMarker, DocTerm, Draft, FormatTerm, IntentTerm,
    Mention, MentionType, NonRequest, NonRequestReason, OffsetStatus, Option, Origin, OutputState, OutputTerm, ParseStatus, PeriodEdge,
    PeriodKind, PeriodTerm, RefKind, RefTag, ReferenceKind, ReferenceTerm, SlotStatus, SlotValue, Span,
    TargetKind, TargetTerm, TextAnalysis, UncoveredClause, ValueEdge, ValueTerm,
    WriteMood, WriteTerm,
)


_DOCUMENT_ACTIONS = frozenset({"EXPLAIN", "HOW_TO"})
_SPECIAL_ALTERNATIVES = ("OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY")
_SELF_CHECK = re.compile(r"확인\s*(?:할\s*수\s*있나요|해\s*주(?:세요|실래요|시겠어요))")
_SHARED_CHECK = re.compile(r"(?:같이|함께|아울러)\s*(?:알려|보여|확인해)\s*주(?:세요|실래요|시겠어요)")
_ARGUMENT_SEPARATOR = re.compile(
    r"[,，·]|(?:이랑|랑|와|과|및)(?=\s)|(?<!\S)그리고\s+|(?<=[한은난])\s+(?:뒤|후|다음)(?:에)?[,，]?\s+"
)
_COORDINATING_PARTICLE = re.compile(r"(?:이랑|랑|와|과)(?=\s)")
_INDEPENDENT_LIST = re.compile(r"각각|따로|별도로|구분해서|한\s*번에|차례로|하나씩|한\s*줄씩")
_SEPARATE_SOURCE = re.compile(r"(?:에서|에게서|로부터)\s+[가-힣]+(?:한|된|온|낸|는|은|을)(?=\s)")
_COORDINATED_QUESTION = re.compile(r"(?:어떤|어느|무엇|뭐|몇|얼마|어떻게)\s+[^,.?!]{1,30}고$")
_CONNECTIVE_PREDICATE = re.compile(r"(?:[가-힣]+(?:고|며)|[가-힣]+[한은]\s+뒤)\s")
_TOPIC_COMPARISON = re.compile(r"차이가?\s*(?:뭐|뭔|무엇|어떻)|어떻게\s*다른(?:지|가)|구별하는\s*법")
_PROCEDURE = re.compile(r"[가-힣]+는\s+법(?=\W|$|도\b|을\b)")
_SHARED_ARGUMENT = re.compile(r"(?<!\S)(?:같이|함께|아울러|각각)\s+")
_EVIDENCE_QUESTION = re.compile(
    r"때문인지|[아어]서\s+그런|조사(?:해|할|하)|(?:원인|영향|불일치)[^,.?!]{0,35}(?:확인|알려)|"
    r"(?:대조|비교)[^,.?!]{0,45}(?:확정|확인)"
)
_MATCH_EVIDENCE = re.compile(r"맞춰[^,.?!]{0,45}(?:확정|확인)")
_CAUSE_QUESTION = re.compile(
    r"(?:무엇|뭐)(?:이|가)\s*(?:문제|원인)(?:였|이었|인지)|(?:어떤|무슨)\s*(?:문제|원인)(?:가|이)\s*"
)
_EXISTS_CONDITION = re.compile(r"있(?:었다면|다면|으면)$")
_PER_ENTITY = re.compile(r"(?:[가-힣]+별\s+|(?<!\S)각각\s+)")
_ABSENCE = re.compile(r"(?:없|비어\s*있)(?:으)?면\s*$")
_PRESENCE = re.compile(r"있으면")
_DISPLAY_ONLY = re.compile(r"(?:그렇게|별도로|따로|빈\s*[가-힣]+(?:으)?로)\s+표시(?:해|하)(?:\s*주)?[가-힣]*$")
_PARTIAL_OBSERVATION = re.compile(r"(?:일부|부분)(?:적으로)?(?:만)?\s+[^,!?]{0,20}(?:다면|으면)$")
_SOURCE_LOOKUP = re.compile(r"(?:을|를)\s+보고$")
_INCLUSIVE_OUTPUT = re.compile(r"포함(?:한|해(?:서)?)\s*")
_LOOKUP_FAILURE = re.compile(r"(?:조회|검색)(?:이|가)?\s*(?:되(?:지|질)\s*않|안\s*되|실패)")
_LOOKUP_SUCCESS = re.compile(r"(?:조회|검색)(?:는|가)?\s*(?:됐|되었)(?:지만|는데)$")
_CURRENT_LOOKUP = re.compile(r"(?<!\w)(?:이|그|해당)\s*(?:조회|검색)에서\s+")
_ABILITY_QUESTION = re.compile(r"(?:할|볼|읽을|얻을)\s*수\s*있(?:는지|을지|나요)")
_INDIRECT_ALTERNATIVE = re.compile(r"(?:것|거)인지")
_LOOKUP_FAILURE_ALTERNATIVE = re.compile(
    r"(?:조회|검색)(?:을|를|이|가)?\s+[^,.!?]*?(?<!\w)(?:못|안)\s*[가-힣]+\s+(?:것|거)인지"
)
_EMPTY_CHECK = re.compile(r"비어\s*있[^,!?]*$")
_CORRECTED_WINDOW = re.compile(r"(?:맞(?:아요|습니다)|(?:으)?로\s*정정(?:해\s*주세요|합니다))$")
_DISCOURSE_POINTER = re.compile(
    r"(?<!\w)(?:두\s*항목|둘\s*다|각각|모두|그것|그\s*(?:값|결과))"
    r"(?:(?=$|\W)|(?=(?:이|가|은|는|을|를|도|만|의|과|와|에|에서|로|으로|부터|까지)(?!\w)))"
)
_PAIR_FIELDS = re.compile(r"(?<!\w)두\s*칸(?=$|\W|에|의|을|이)")
_LINE_DESTINATION = re.compile(r"(?<!\w)(?:첫|둘째|셋째|넷째|제?\s*\d+\s*(?:번째)?)\s*줄에(?:는|도)?\s+")
_FIELD_LABELS = re.compile(r"[‘“'\"][^’”'\"\r\n]+[’”'\"]")
_SENTENCE_END = re.compile(r"[.!?。！？；;\r\n]")
_REPLACEMENT_FROM = re.compile(r"\s*에서\s*")
_REPLACEMENT_TO = re.compile(r"\s*(?:으)?로(?=\s)")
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


def _trimmed_span(question: str, start: int, end: int) -> Span | None:
    phrase = question[start:end]
    trimmed = phrase.strip()
    if not trimmed:
        return None
    left = start + len(phrase) - len(phrase.lstrip())
    return Span(left, left + len(trimmed))


def _corrected_window(items: tuple[Mention, ...], text: TextAnalysis) -> Mention | None:
    references = tuple(item for item in items if isinstance(item.payload, PeriodTerm)
                       and item.payload.edge == PeriodEdge.WINDOW and item.payload.relative_to is not None)
    if len(references) != 1:
        return None
    reference, = references
    assert isinstance(reference.payload, PeriodTerm) and reference.payload.relative_to is not None
    period = text.mention(reference.payload.relative_to)
    clause = text.clause(period.clause)
    if (clause.mood == ClauseMood.BACKGROUND and clause.span.end <= reference.span.start
            and isinstance(period.payload, PeriodTerm) and period.payload.status == ParseStatus.VALUE
            and period.payload.edge == PeriodEdge.WINDOW and period.payload.relative_to is None
            and _CORRECTED_WINDOW.search(clause.span.text(text.question))):
        return period
    return None


def _argument_parts(text: TextAnalysis, clause: Clause, local: tuple[Mention, ...]) -> tuple[Span, ...]:
    question = text.question
    protected = tuple(item.span for item in local if item.type in {
        MentionType.TARGET, MentionType.PERIOD, MentionType.VALUE,
    } or isinstance(item.payload, DistributiveTerm) and item.payload.kind == DistributiveKind.ENUMERATION)
    protected += tuple(record.span for record in text.non_requests if record.reason in _DEFINITE_NONREQUEST)
    separators = tuple(
        match for match in _ARGUMENT_SEPARATOR.finditer(question, clause.span.start, clause.span.end)
        if not any(span.overlaps(Span(*match.span())) for span in protected)
        and (match.group()[0].isspace() or match.group().strip() in {",", "，", "·", "및", "그리고"} or any(
            item.span.end == match.start() and item.type in {
                MentionType.INTENT, MentionType.OUTPUT, MentionType.DOC,
            } for item in local
        ) or _INDEPENDENT_LIST.search(question, match.end(), clause.span.end) and any(
            0 <= match.start() - item.span.end <= 6 and item.type == MentionType.OUTPUT for item in local
        ) or any(
            0 <= match.start() - item.span.end <= 4 and item.type in {MentionType.INTENT, MentionType.OUTPUT}
            for item in local
        ) and any(
            peer.type == MentionType.DOC and match.end() <= peer.span.start for peer in local
        ))
    )
    if not separators:
        return (clause.span,)
    parts: list[Span] = []
    start = clause.span.start
    next_starts = (*(marker.start() for marker in separators[1:]), clause.span.end)
    for marker, stop in zip(separators, next_starts, strict=True):
        left = tuple(item for item in local if start <= item.span.start and item.span.end <= marker.start())
        right = tuple(item for item in local if marker.end() <= item.span.start < stop)
        output_intents = {name for item in left if isinstance(item.payload, OutputTerm)
                          and item.payload.state == OutputState.POSITIVE for name, _ in item.payload.outputs}
        corrected_argument = bool(output_intents and _corrected_window(left, text) is not None and any(
            isinstance(item.payload, IntentTerm) and output_intents.isdisjoint(item.payload.intents) for item in right
        ))
        if not corrected_argument and not any(item.type in {MentionType.INTENT, MentionType.WRITE}
                   or isinstance(item.payload, ValueTerm) and item.payload.selector is not None
                   and item.payload.edge == ValueEdge.NONE and not item.payload.anaphor for item in left):
            continue
        if any(isinstance(item.payload, DistributiveTerm) and item.payload.kind == DistributiveKind.REGARDLESS
               and not question[marker.end():item.span.start].strip() for item in right):
            continue
        left_intents = {name for item in left if isinstance(item.payload, IntentTerm) for name in item.payload.intents}
        right_intents = {name for item in right if isinstance(item.payload, IntentTerm) for name in item.payload.intents}
        same_outputs = any(isinstance(item.payload, OutputTerm)
                           and any(name in left_intents for name, _ in item.payload.outputs) for item in right)
        distinct_slots = any(item.type in {MentionType.TARGET, MentionType.PERIOD, MentionType.WRITE}
                             or isinstance(item.payload, ValueTerm) and item.payload.edge != ValueEdge.NONE
                             for item in right)
        if (not distinct_slots and marker.group() in {"이랑", "랑", "와", "과", "및"}
                and not any(item.type in {MentionType.DOC, MentionType.TARGET, MentionType.PERIOD} for item in left)
                and _TOPIC_COMPARISON.search(question, marker.end(), stop)):
            continue
        if same_outputs and not right_intents and not any(
            item.type in {MentionType.TARGET, MentionType.WRITE, MentionType.DOC, MentionType.VALUE}
            for item in right
        ) and not any(item.type == MentionType.PERIOD for item in left):
            continue
        display_pair = all(any(isinstance(item.payload, ValueTerm) and item.payload.selector is not None
                               and item.payload.edge == ValueEdge.NONE for item in side) for side in (left, right))
        first_right = next((item.payload for item in right if isinstance(item.payload, IntentTerm)), None)
        if display_pair and (first_right is None or left_intents.intersection(first_right.intents)):
            continue
        parallel_docs = all(any(item.type == MentionType.DOC for item in side) for side in (left, right))
        document_boundary = (any(item.type == MentionType.DOC for item in left) and bool(right_intents)
                             and not any(item.type == MentionType.DOC for item in right))
        serial = marker.group()[0].isspace()
        separate_source = _SEPARATE_SOURCE.search(question, marker.end(), stop) is not None
        standalone = marker.group().strip() == "그리고"
        if (parts and not serial and not standalone and marker.group() not in {",", "，"} and not distinct_slots
                and any(isinstance(item.payload, DocTerm) and item.payload.marker == DocMarker.EXPLAIN
                        for item in right)):
            continue
        if not (distinct_slots or parallel_docs or document_boundary or serial or standalone or separate_source) and (
            right_intents and right_intents <= left_intents or same_outputs and not right_intents
        ):
            continue
        if not right_intents and not distinct_slots and not any(item.type == MentionType.OPERATION for item in right):
            shared = _SHARED_ARGUMENT.search(question, marker.end(), stop)
            separate_topic = (shared is not None and not same_outputs
                              and len(question[marker.end():shared.start()].split()) >= 2
                              and (_PROCEDURE.search(question, start, marker.start()) is not None
                                   or any(item.type == MentionType.DOC for item in left)))
            parallel_procedure = (any(item.type == MentionType.DOC for item in left)
                                  and _PROCEDURE.search(question, marker.end(), clause.span.end) is not None)
            if not (serial or standalone or separate_source or separate_topic or parallel_procedure
                    or _INDEPENDENT_LIST.search(question, clause.span.start, clause.span.end)):
                continue
            following_intents = {name for item in local if item.span.start >= stop
                                 and isinstance(item.payload, IntentTerm) for name in item.payload.intents}
            if following_intents and following_intents <= left_intents:
                continue
        if part := _trimmed_span(question, start, marker.start()):
            parts.append(part)
            start = marker.end()
    if part := _trimmed_span(question, start, clause.span.end):
        parts.append(part)
    return tuple(parts)


def _term_drafts(text: TextAnalysis, active: tuple[Mention, ...],
                 registration: WorkflowRegistration) -> tuple[Draft, ...]:
    drafts: list[Draft] = []
    followers = {left.id: right for left, right in zip(text.clauses[:-1], text.clauses[1:], strict=True)}
    predecessors = {following.id: previous for previous, following in zip(
        text.clauses[:-1], text.clauses[1:], strict=True,
    )}
    self_conditions = {record.clause for record in text.non_requests
                       if record.reason == NonRequestReason.SELF_CONDITION}
    for clause in text.clauses:
        local = tuple(item for item in active if item.clause == clause.id)
        parts = _argument_parts(text, clause, local)
        for part in parts:
            scoped = tuple(item for item in local if part.covers(item.span))
            reply = followers.get(clause.id) if clause.id in self_conditions else None
            following = tuple(item for item in local if item.span.start >= part.end)
            pieces = _argument_drafts(text, clause, part, scoped, registration, tuple(drafts),
                                      following, reply)
            preceding = predecessors.get(clause.id)
            if (preceding is not None and preceding.mood == ClauseMood.BACKGROUND
                    and not _SENTENCE_END.search(text.question, preceding.span.end, clause.span.start)
                    and _COORDINATED_QUESTION.search(preceding.span.text(text.question))):
                pieces = tuple(replace(draft, anchors=(*draft.anchors, *(
                    item.id for item in text.of_type(MentionType.OUTPUT, preceding.id)
                    if isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE
                    and any(intent == draft.intent for intent, _ in item.payload.outputs)
                    and not any(record.reason in _DEFINITE_NONREQUEST and record.span.covers(item.span)
                                for record in text.non_requests)
                ))) for draft in pieces)
            if (reply is not None and preceding is not None and _SHARED_CHECK.fullmatch(reply.span.text(text.question))
                    and not _SENTENCE_END.search(text.question, preceding.span.end, clause.span.start)
                    and not _SENTENCE_END.search(text.question, clause.span.end, reply.span.start)
                    and not any(item.type in {MentionType.TARGET, MentionType.PERIOD} for item in scoped)):
                for piece in pieces:
                    peers = [draft for draft in drafts if draft.clause == preceding.id and draft.intent == piece.intent]
                    if len(peers) != 1 or piece.clause != reply.id:
                        continue
                    earlier = peers[0]
                    evidence = tuple(item.id for item in active if earlier.span.covers(item.span)
                                     and item.type in {MentionType.TARGET, MentionType.PERIOD, MentionType.OUTPUT})
                    joined = replace(piece, span=Span(earlier.span.start, piece.span.end),
                                     anchors=tuple(dict.fromkeys((*earlier.anchors, *evidence, *piece.anchors))))
                    drafts.remove(earlier)
                    pieces = tuple(joined if item == piece else item for item in pieces)
            drafts.extend(pieces)
    parallel_documents = tuple(draft for draft in drafts if registration.intents.get(draft.intent) is not None
                               and registration.intents[draft.intent].document is not None)
    return tuple(draft for draft in drafts if draft in parallel_documents or not any(
        peer.clause == draft.clause and peer.span == draft.span
        and any(other.clause == peer.clause and other.span != peer.span for other in parallel_documents)
        and not any(draft.span.covers(item.span) and item.type in {MentionType.TARGET, MentionType.PERIOD,
                                                                  MentionType.WRITE} for item in active)
        for peer in parallel_documents
    ))


def _observation_end(source: Clause, following: tuple[Clause, ...], text: TextAnalysis,
                     local: dict[str, tuple[Mention, ...]]) -> tuple[Clause, Clause | None, bool] | None:
    if not following:
        return None
    first, *rest = following
    question = text.question
    phrase, reply = source.span.text(question), first.span.text(question)
    if first.mood == ClauseMood.REQUEST and source.mood == ClauseMood.CONDITION:
        if _PARTIAL_OBSERVATION.search(phrase):
            return first, None, False
        if (_ABSENCE.search(phrase) and _DISPLAY_ONLY.fullmatch(reply) and all(
            item.type in {MentionType.DISTRIBUTIVE, MentionType.FORMAT} for item in local[first.id]
        )):
            if (len(rest) >= 2 and rest[0].mood == ClauseMood.CONDITION
                    and _PRESENCE.fullmatch(rest[0].span.text(question))):
                return rest[1], first, False
            if rest and any(isinstance(item.payload, ConditionTerm) and item.payload.self_condition
                            for item in local[source.id]):
                return rest[0], first, True
    if source.mood == ClauseMood.REQUEST:
        if first.mood == ClauseMood.REQUEST and _SOURCE_LOOKUP.search(phrase) and _INCLUSIVE_OUTPUT.search(reply):
            return first, None, False
        if (rest and first.mood == ClauseMood.BACKGROUND and _LOOKUP_FAILURE.search(phrase)
                and _LOOKUP_SUCCESS.fullmatch(reply) and _EMPTY_CHECK.search(rest[0].span.text(question))):
            return rest[0], None, False
    return None


def _comments_on_lookup(source: Clause, reply: Clause, text: TextAnalysis, rule: IntentRule,
                        source_terms: tuple[Mention, ...], reply_terms: tuple[Mention, ...]) -> bool:
    if (source.mood != ClauseMood.REQUEST or reply.mood != ClauseMood.REQUEST
            or _SENTENCE_END.search(text.question, source.span.end, reply.span.start)
            or any(item.type in {MentionType.TARGET, MentionType.OPERATION, MentionType.WRITE, MentionType.VALUE}
                   for item in reply_terms)):
        return False
    phrase = reply.span.text(text.question)
    if "period" not in rule.fields and _CURRENT_LOOKUP.search(phrase) and _ABILITY_QUESTION.search(phrase):
        return True
    return bool(any(item.type == MentionType.PERIOD for item in source_terms)
                and not any(item.type == MentionType.PERIOD for item in reply_terms)
                and _INDIRECT_ALTERNATIVE.search(source.span.text(text.question))
                and _LOOKUP_FAILURE_ALTERNATIVE.search(phrase))


def _join_observations(text: TextAnalysis, active: tuple[Mention, ...], drafts: tuple[Draft, ...],
                       registration: WorkflowRegistration) -> tuple[TextAnalysis, tuple[Draft, ...]]:
    local = {clause.id: tuple(item for item in active if item.clause == clause.id) for clause in text.clauses}
    result = list(drafts)
    records: list[NonRequest] = []
    self_conditions: set[str] = set()
    investigations = tuple(name for name, rule in registration.intents.items() if rule.action == "INVESTIGATE")
    for index, source in enumerate(text.clauses):
        start_drafts = tuple(draft for draft in result if draft.clause == source.id and draft.span == source.span)
        if len(start_drafts) != 1:
            continue
        (first,) = start_drafts
        rule = registration.intents.get(first.intent)
        if index + 1 < len(text.clauses) and rule is not None and rule.action == "READ":
            reply = text.clauses[index + 1]
            peers = tuple(draft for draft in result if draft.clause == reply.id)
            if (len(investigations) == 1 and source.mood == ClauseMood.CONDITION
                    and reply.mood == ClauseMood.REQUEST and not peers
                    and not _SENTENCE_END.search(text.question, source.span.end, reply.span.start)
                    and _EXISTS_CONDITION.search(source.span.text(text.question))
                    and _CAUSE_QUESTION.search(reply.span.text(text.question))
                    and not any(isinstance(item.payload, ConditionTerm) and not item.payload.self_condition
                                for item in local[source.id])):
                anchors = tuple(dict.fromkeys((*first.anchors, *(item.id for item in local[source.id]
                                     if item.type in {MentionType.TARGET, MentionType.PERIOD}))))
                result.remove(first)
                result.append(replace(first, intent=investigations[0], anchors=anchors, clause=reply.id,
                                      span=Span(source.span.start, reply.span.end)))
                continue
            if (len(peers) == 1 and peers[0].intent == first.intent and peers[0].span == reply.span
                    and _comments_on_lookup(source, reply, text, rule,
                                            local[source.id], local[reply.id])):
                result.remove(peers[0])
                records.append(NonRequest(reply.span, NonRequestReason.BACKGROUND, reply.id,
                                          tuple(item.id for item in local[reply.id])))
        bridge = _observation_end(source, text.clauses[index + 1:index + 4], text, local)
        if bridge is None:
            continue
        end, display, include_source = bridge
        crossed = tuple(clause for clause in text.clauses[index:] if clause.span.end <= end.span.end)
        if end.mood != ClauseMood.REQUEST or any(_SENTENCE_END.search(text.question, left.span.end, right.span.start)
                                               for left, right in zip(crossed, crossed[1:])):
            continue
        if any(record.reason in _DEFINITE_NONREQUEST and record.clause in {item.id for item in crossed}
               for record in text.non_requests):
            continue
        peers = tuple(draft for draft in result if draft.clause == end.id)
        if (rule is None or rule.action != "READ" or len(peers) > 1
                or any(peer.intent != first.intent or peer.span != end.span for peer in peers)
                or any(item.type in {MentionType.TARGET, MentionType.PERIOD, MentionType.WRITE,
                                     MentionType.OPERATION, MentionType.REFERENCE} for item in local[end.id])):
            continue
        outputs = tuple(item for item in local[end.id] if isinstance(item.payload, OutputTerm)
                        and item.payload.state == OutputState.POSITIVE
                        and any(intent == first.intent for intent, _ in item.payload.outputs))
        values = tuple(item for item in local[end.id] if isinstance(item.payload, ValueTerm)
                       and item.payload.edge == ValueEdge.NONE and not item.payload.anaphor
                       and any(intent == first.intent for intent, _ in _instant_choices(item.payload, registration)))
        if not outputs or source.mood == ClauseMood.CONDITION and not (include_source or values):
            continue
        evidence = tuple(item.id for item in local[source.id] if item.type in {MentionType.TARGET, MentionType.PERIOD}
                         or include_source and isinstance(item.payload, OutputTerm)
                         and item.payload.state == OutputState.POSITIVE)
        anchors = tuple(dict.fromkeys((*first.anchors, *evidence, *(item.id for item in (*outputs, *values)),
                                       *(anchor for peer in peers for anchor in peer.anchors))))
        result.remove(first)
        for peer in peers:
            result.remove(peer)
        result.append(replace(first, clause=end.id, anchors=anchors, span=end.span))
        if display is not None:
            records.append(NonRequest(display.span, NonRequestReason.PRESENTATION, display.id,
                                      tuple(item.id for item in local[display.id])))
        for clause in crossed[:-1]:
            for item in local[clause.id]:
                term = item.payload
                if (isinstance(term, ConditionTerm) and not term.self_condition
                        and term.output is None and term.value is None):
                    self_conditions.add(item.id)
                    records.append(NonRequest(item.span, NonRequestReason.SELF_CONDITION, item.clause, (item.id,)))
    mentions = tuple(replace(item, payload=replace(item.payload, self_condition=True))
                     if item.id in self_conditions and isinstance(item.payload, ConditionTerm) else item
                     for item in text.mentions)
    return replace(text, mentions=mentions, non_requests=(*text.non_requests, *records)), tuple(result)


def _restore_corrected_requests(text: TextAnalysis, active: tuple[Mention, ...], drafts: tuple[Draft, ...],
                                registration: WorkflowRegistration) -> tuple[Draft, ...]:
    result = list(drafts)
    for source, correction, clause in zip(text.clauses[:-2], text.clauses[1:-1], text.clauses[2:], strict=True):
        if source.mood != ClauseMood.BACKGROUND or clause.mood != ClauseMood.REQUEST:
            continue
        prior = tuple(item for item in text.mentions if item.clause == source.id and not any(
            record.reason in _DEFINITE_NONREQUEST and record.span.overlaps(item.span) for record in text.non_requests
        ))
        named = {name for item in prior if isinstance(item.payload, IntentTerm) for name in item.payload.intents}
        if len(named) != 1:
            continue
        intent, = named
        rule = registration.intents[intent]
        targets = tuple(item for item in prior if isinstance(item.payload, TargetTerm)
                        and item.payload.kind == TargetKind.EXPLICIT and item.payload.target_type == rule.target_type)
        if "period" not in rule.fields or len(targets) != 1:
            continue
        target, = targets
        local = tuple(item for item in active if item.clause == clause.id)
        for span in _argument_parts(text, clause, local):
            if any(draft.clause == clause.id and draft.span.overlaps(span) for draft in drafts):
                continue
            scoped = tuple(item for item in local if span.covers(item.span))
            period = _corrected_window(scoped, text)
            outputs = tuple(item.id for item in scoped if isinstance(item.payload, OutputTerm)
                            and item.payload.state == OutputState.POSITIVE
                            and any(name == intent for name, _ in item.payload.outputs))
            if period is None or period.clause != correction.id or not outputs:
                continue
            result.append(Draft("", intent, (target.id, period.id, *outputs), clause.id, span, Origin.TERM))
            if not any(item.type == MentionType.TARGET for item in local):
                result = [replace(draft, anchors=(*draft.anchors, target.id))
                          if draft.clause == clause.id and not draft.span.overlaps(span)
                          and (peer := registration.intents.get(draft.intent)) is not None
                          and peer.target_type == rule.target_type else draft for draft in result]
    return tuple(result)


def _repeated_layout_field(intent: str, anchors: list[str], earlier: tuple[Draft, ...], local: tuple[Mention, ...],
                           text: TextAnalysis, span: Span) -> bool:
    start = min(text.mention(anchor).span.start for anchor in anchors)
    if not any(match.end() == start for match in _LINE_DESTINATION.finditer(text.question, span.start, start)):
        return False
    previous = tuple(draft.span for draft in earlier if draft.intent == intent and draft.span.end <= span.start)
    fields = {name for item in local if isinstance(item.payload, OutputTerm)
              and item.payload.state == OutputState.POSITIVE for owner, name in item.payload.outputs
              if owner == intent}
    known = {name for item in text.of_type(MentionType.OUTPUT)
             if any(part.covers(item.span) for part in previous) and isinstance(item.payload, OutputTerm)
             and item.payload.state == OutputState.POSITIVE for owner, name in item.payload.outputs
             if owner == intent}
    return bool(fields and fields <= known)


def _argument_drafts(text: TextAnalysis, clause: Clause, span: Span, local: tuple[Mention, ...],
                     registration: WorkflowRegistration, earlier: tuple[Draft, ...],
                     following: tuple[Mention, ...], self_reply: Clause | None) -> tuple[Draft, ...]:
    drafts: list[Draft] = []
    values = tuple(item for item in local if isinstance(item.payload, ValueTerm))
    imperative = next((item for item in local if isinstance(item.payload, WriteTerm)
                       and item.payload.mood == WriteMood.IMPERATIVE), None)
    writes_object = imperative is not None and not any(item.type in {
        MentionType.DOC, MentionType.OPERATION,
    } for item in local)
    groups: dict[str, list[str]] = {}
    for item in local:
        term = item.payload
        if isinstance(term, IntentTerm):
            if (writes_object and imperative is not None and item.span.end <= imperative.span.start
                    and not _CONNECTIVE_PREDICATE.search(text.question, item.span.end, imperative.span.start)):
                continue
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
            drafts.append(Draft("", "UNSUPPORTED", (item.id,), clause.id, span, Origin.TERM))

    docs = {name for name in groups if registration.intents[name].action in _DOCUMENT_ACTIONS
            and registration.intents[name].document is not None}
    explicit_explanation = next((item for item in local if isinstance(item.payload, DocTerm)
                                 and item.payload.marker == DocMarker.EXPLAIN), None)
    topic = _TOPIC_COMPARISON.search(text.question, span.start, span.end)
    procedure = _PROCEDURE.search(text.question, span.start, span.end)
    explanations = {name for name in docs if registration.intents[name].action == "EXPLAIN"}
    if topic and explanations and not procedure:
        for name in docs - explanations:
            if all(text.mention(anchor).span.overlaps(Span(*topic.span())) for anchor in groups[name]):
                del groups[name]
        docs.intersection_update(groups)
    if groups and (topic or procedure) and not docs and not any(
        item.type in {MentionType.TARGET, MentionType.PERIOD, MentionType.WRITE} for item in local
    ):
        action = "HOW_TO" if procedure else "EXPLAIN"
        names = tuple(name for name, rule in registration.intents.items() if rule.action == action and rule.document)
        if procedure:
            prior = tuple(dict.fromkeys(peer.intent for peer in earlier
                                       if peer.clause == clause.id and peer.intent in names))
            names = prior or names
        if names:
            anchors = tuple(dict.fromkeys(identifier for group in groups.values() for identifier in group))
            return tuple(Draft("", name, anchors, clause.id, span, Origin.TERM) for name in names)
    if not docs and groups and span != clause.span and explicit_explanation is not None and not any(
        item.type in {MentionType.TARGET, MentionType.PERIOD, MentionType.WRITE} for item in local
    ):
        explanatory = tuple(name for name, rule in registration.intents.items() if rule.action == "EXPLAIN")
        if explanatory:
            return tuple(Draft("", name, (explicit_explanation.id,), clause.id, span, Origin.TERM)
                         for name in explanatory)
    marker = next((item.span.start for item in local if item.type == MentionType.DOC), None)
    if marker is None:
        marker = min((item.span.start for item in local if isinstance(item.payload, IntentTerm)
                      and docs.intersection(item.payload.intents)), default=span.end)
    has_query_argument = any(item.type in {MentionType.TARGET, MentionType.PERIOD} for item in local)
    separate_reads = {draft.intent for draft in earlier}
    following_intents = {name for item in following if isinstance(item.payload, IntentTerm)
                         for name in item.payload.intents}
    following_outputs = {name for item in following if isinstance(item.payload, OutputTerm)
                         and item.payload.state == OutputState.POSITIVE for name, _ in item.payload.outputs}
    separate_reads.update(following_intents & following_outputs)
    if any(item.type in {MentionType.TARGET, MentionType.PERIOD} for item in following):
        separate_reads.update(following_intents)
    procedure_start = min((text.mention(anchor).span.start for name in docs
                           if registration.intents[name].action == "HOW_TO" for anchor in groups[name]),
                          default=span.end)
    for intent, anchors in groups.items():
        if (not has_query_argument and registration.intents[intent].action == "READ"
                and _repeated_layout_field(intent, anchors, earlier, local, text, span)):
            continue
        if docs and intent not in docs and not has_query_argument:
            last_anchor = max(text.mention(anchor).span.end for anchor in anchors)
            if intent in separate_reads and marker < span.end and last_anchor <= marker:
                continue
            if (last_anchor <= procedure_start < span.end
                    and not _CONNECTIVE_PREDICATE.search(text.question, last_anchor, procedure_start)):
                continue
        anchors.extend(
            item.id for item in values if isinstance(item.payload, ValueTerm)
            and not item.payload.anaphor and item.payload.edge == ValueEdge.NONE
            and any(name == intent for name, _ in _instant_choices(item.payload, registration))
        )
        if (self_reply is not None and self_reply.mood == ClauseMood.REQUEST and (
            _SELF_CHECK.fullmatch(self_reply.span.text(text.question))
            or _SHARED_CHECK.fullmatch(self_reply.span.text(text.question))
        )):
            anchors.extend(item.id for item in local if item.type in {MentionType.TARGET, MentionType.PERIOD}
                           or isinstance(item.payload, OutputTerm)
                           and any(name == intent for name, _ in item.payload.outputs))
            drafts.append(Draft("", intent, tuple(anchors), self_reply.id, self_reply.span, Origin.TERM))
        else:
            if span != clause.span and not values:
                anchors.extend(item.id for item in local if item.type == MentionType.TARGET)
            drafts.append(Draft("", intent, tuple(dict.fromkeys(anchors)), clause.id, span, Origin.TERM))
    return tuple(drafts)


def _share_prefix_periods(terms: tuple[Draft, ...], active: tuple[Mention, ...], text: TextAnalysis,
                          registration: WorkflowRegistration) -> tuple[Draft, ...]:
    shared: dict[Draft, str] = {}
    for first, second in zip(terms[:-1], terms[1:], strict=True):
        rule = registration.intents.get(first.intent)
        if (first.clause != second.clause or first.intent != second.intent or rule is None
                or "period" not in rule.fields or first.span.end > second.span.start
                or _ARGUMENT_SEPARATOR.search(text.question, first.span.end, second.span.start) is None):
            continue
        leading = tuple(item for item in active if first.span.covers(item.span)
                        and isinstance(item.payload, PeriodTerm) and item.payload.edge == PeriodEdge.WINDOW
                        and not any(other.clause == first.clause
                                    and other.type in {MentionType.TARGET, MentionType.INTENT, MentionType.VALUE}
                                    and other.span.start < item.span.start for other in active))
        if len(leading) == 1 and not any(
            second.span.covers(item.span) and (item.type == MentionType.PERIOD
            or isinstance(item.payload, ValueTerm) and item.payload.edge != ValueEdge.NONE) for item in active
        ):
            shared[first] = shared[second] = leading[0].id
    return tuple(replace(draft, anchors=tuple(dict.fromkeys((*draft.anchors, shared[draft]))))
                 if draft in shared else draft for draft in terms)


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
        matched = tuple(Span(*match.span()) for match in _DISCOURSE_POINTER.finditer(
            text.question, clause.span.start, clause.span.end,
        ))
        field_pointer = _PAIR_FIELDS.search(text.question, clause.span.start, clause.span.end)
        field_labels: tuple[Span, ...] = ()
        if (index and field_pointer is not None and text.clauses[index - 1].mood == ClauseMood.BACKGROUND
                and any(item.id not in blocked for item in text.of_type(MentionType.TARGET, clause.id))):
            previous = text.clauses[index - 1]
            labels = tuple(Span(*match.span()) for match in _FIELD_LABELS.finditer(
                text.question, previous.span.start, previous.span.end,
            ))
            if len(labels) == 2 and _PAIR_FIELDS.search(text.question, labels[-1].end, previous.span.end):
                field_labels = labels
                matched = (*matched, Span(*field_pointer.span()))
        pointers = tuple(span for span in matched if not any(record.overlaps(span) for record in definite))
        if not pointers:
            continue
        clauses = _discourse_antecedents(text, index)
        antecedents = tuple(item for item in text.mentions if item.clause in clauses
                            and item.type in {MentionType.INTENT, MentionType.OUTPUT, MentionType.TARGET}
                            and not any(record.covers(item.span) for record in definite))
        if field_labels:
            antecedents = tuple(item for item in text.mentions
                                if item.type in {MentionType.INTENT, MentionType.OUTPUT}
                                and any(label.covers(item.span) for label in field_labels)
                                and not any(record.reason in _DEFINITE_NONREQUEST - {NonRequestReason.QUOTED}
                                            and record.span.covers(item.span) for record in text.non_requests))
        intents = tuple(dict.fromkeys(intent for item in antecedents if isinstance(item.payload, IntentTerm)
                                     for intent in item.payload.intents if intent in registration.intents))
        if not intents or field_labels and len(intents) != len(field_labels):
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
            own_targets = tuple(item.id for item in text.of_type(MentionType.TARGET, clause.id)
                                if item.id not in blocked) if field_labels else ()
            inherited.append(Draft("", intent, (*anchors, *cues, *own_targets), clause.id, clause.span, Origin.TERM))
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


def _resume_target_replacement(draft: Draft, previous: Clause, ref: ContextRef, target_type: str,
                               text: TextAnalysis, blocked: frozenset[str]) -> tuple[Draft, NonRequest] | None:
    local = tuple(item for item in text.mentions if item.clause == previous.id and item.id not in blocked)
    intents = {name for item in local if isinstance(item.payload, IntentTerm) for name in item.payload.intents}
    writes = tuple(item for item in local if isinstance(item.payload, WriteTerm)
                   and item.payload.mood == WriteMood.IMPERATIVE)
    targets = tuple((item, item.payload) for item in local if isinstance(item.payload, TargetTerm)
                    and item.payload.kind == TargetKind.EXPLICIT and item.payload.target_type == target_type)
    if intents != {ref.intent} or len(writes) != 1 or len(targets) != 2:
        return None
    (old, original), (new, replacement) = targets
    if (original.value != ref.target or replacement.value == original.value
            or new.span.end > writes[0].span.start or any(
                text.mention(anchor).type == MentionType.TARGET for anchor in draft.anchors
            ) or not _REPLACEMENT_FROM.fullmatch(text.question[old.span.end:new.span.start])
            or not _REPLACEMENT_TO.match(text.question, new.span.end, writes[0].span.start)):
        return None
    # 승인 참조의 기존 대상과 출발값이 일치할 때만 새 대상을 참조 정정에 붙입니다.
    corrected = replace(draft, clause=previous.id, span=Span(previous.span.start, draft.span.end),
                        anchors=(*draft.anchors, new.id))
    return corrected, NonRequest(old.span, NonRequestReason.PARAMETER, previous.id, (old.id,))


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
    intents_by_clause: dict[str, str] = {}
    references: list[Mention] = []
    for clause in text.clauses:
        if clause.mood != ClauseMood.REQUEST:
            continue
        local = tuple(item for item in text.mentions if item.clause == clause.id and item.id not in blocked)
        named = {name for item in local if isinstance(item.payload, IntentTerm) for name in item.payload.intents}
        direct = any(isinstance(item.payload, ReferenceTerm) and item.payload.kind == ReferenceKind.RESUME
                     for item in local)
        if named and (len(named) != 1 or not direct):
            continue
        background = _resume_background(text, previous_by_clause.get(clause.id))
        own = tuple(item for item in local if item.type in _RESUME_EVIDENCE
                    and (not isinstance(item.payload, ReferenceTerm) or item.payload.kind == ReferenceKind.RESUME)
                    and not _redundant_resume_pointer(item, background, supplied, text.question))
        anchors = tuple(item.id for item in (*background, *own))
        if named:
            intents_by_clause[clause.id] = next(iter(named))
            anchors = (*anchors, *(item.id for item in local if item.type == MentionType.INTENT))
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
    blocked = _blocked(text)
    drafts: list[Draft] = []
    displaced: list[NonRequest] = []
    for clause_id, evidence in evidence_by_clause.items():
        anchors = tuple(ids[anchor] for anchor in evidence)
        named_intent = intents_by_clause.get(clause_id)
        draft = Draft("", named_intent or "CLARIFY", anchors, clause_id, text.clause(clause_id).span, Origin.TERM)
        slot = resolve_resume(draft, text, context, {}, registration=registration).slot
        ref = refs.get(slot.ref) if slot.ref is not None else None
        if ref is not None and ref.intent is not None:
            draft = replace(draft, intent=ref.intent)
            previous = previous_by_clause.get(clause_id)
            rule = registration.intents.get(ref.intent)
            if (previous is not None and previous.mood == ClauseMood.REQUEST and named_intent == ref.intent
                    and rule is not None and rule.target_type is not None
                    and ref.target_type in {None, rule.target_type}):
                correction = _resume_target_replacement(draft, previous, ref, rule.target_type, text, blocked)
                if correction is not None:
                    corrected, old = correction
                    if resolve_resume(corrected, text, context, {}, registration=registration).slot.ref == ref.id:
                        draft = corrected
                        displaced.append(old)
        elif named_intent is not None:
            continue
        drafts.append(draft)
    return replace(text, non_requests=(*text.non_requests, *displaced)), tuple(drafts)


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
    followers = {left.id: right for left, right in zip(text.clauses[:-1], text.clauses[1:], strict=True)}
    for value in active:
        term = value.payload
        if not isinstance(term, ValueTerm) or term.anaphor:
            continue
        choices = _instant_choices(term, registration)
        if len(choices) != 1:
            continue
        intent, _ = choices[0]
        clause = text.clause(value.clause)
        next_clause = followers.get(clause.id)
        following = tuple(item for item in active if next_clause is not None and item.clause == next_clause.id
                          and next_clause.mood == ClauseMood.REQUEST)
        conditional = (clause.mood == ClauseMood.CONDITION and term.edge == ValueEdge.NONE
                       and any(isinstance(item.payload, ValueTerm) and item.payload.edge != ValueEdge.NONE
                               for item in following))
        repeated_display = tuple(item for item in following if isinstance(item.payload, ValueTerm)
                                 and item.payload.edge == ValueEdge.NONE and item.payload.selector == term.selector
                                 and _instant_choices(item.payload, registration) == choices)
        operand = any(operation.intent == intent and (operation.operand_targets or repeated_display)
                      and operation.span.covers(value.span) for operation in operations)
        if operand and (len(repeated_display) != 1 or any(
            item.type in {MentionType.INTENT, MentionType.TARGET, MentionType.PERIOD, MentionType.WRITE}
            for item in following
        )):
            continue
        if value.id in claimed and not (conditional or operand and repeated_display):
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
        display = tuple(item.id for item in repeated_display) if operand else ()
        drafts.append(Draft("", intent, (value.id, *(item.id for item in targets), period.id, *display),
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
    boundary = next((item.span.start for item in edges if last_value <= item.span.start < draft.span.end), None)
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
            and not any(text.mention(anchor).type == MentionType.VALUE for anchor in draft.anchors)
            and any(text.mention(anchor).type == MentionType.INTENT for anchor in draft.anchors)
        )
        following = {draft: min(text.mention(anchor).span.start for anchor in draft.anchors
                                if text.mention(anchor).type == MentionType.INTENT)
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
            first_intent = following[draft]
            start = min((item.span.start for item in local if isinstance(item.payload, PeriodTerm)
                         and item.payload.edge != PeriodEdge.WINDOW and item.id not in producer_periods
                         and draft.span.start <= item.span.start < edges[0].span.start),
                        default=edges[0].span.start)
            has_operation = any(item.type == MentionType.OPERATION for item in local)
            has_display = any(text.mention(anchor).type == MentionType.VALUE for peer in scoped
                              if peer.intent == draft.intent for anchor in peer.anchors)
            end = min((item.span.start for item in local if has_operation and has_display
                       and isinstance(item.payload, PeriodTerm) and item.payload.edge == PeriodEdge.WINDOW
                       and item.span.start > max(text.mention(anchor).span.end for anchor in draft.anchors)),
                      default=draft.span.end)
            neighbor = min((peer for peer in scoped if peer.span.start > end),
                           key=lambda peer: peer.span.start, default=None)
            if (neighbor is not None and (rule := registration.intents.get(neighbor.intent)) is not None
                    and "period" not in rule.fields
                    and (marker := _COORDINATING_PARTICLE.match(text.question, end, neighbor.span.start)) is not None):
                # 기간이 끝나는 논항에 붙은 조사를 그 논항의 구간에 보존합니다.
                end = marker.end()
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
    values = tuple(term for anchor in draft.anchors if isinstance(term := text.mention(anchor).payload, ValueTerm))
    if any(term.edge == ValueEdge.NONE for term in values) and any(
        isinstance(item.payload, ValueTerm) and item.payload.edge != ValueEdge.NONE
        and item.span.start >= draft.span.start for item in text.of_type(MentionType.VALUE)
    ):
        # 시각 생산은 파생 구간을 쓰는 연산과 별도 요구입니다.
        return True
    return not any(
        operation.intent == draft.intent and (not values or operation.clause == draft.clause)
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
    return draft.span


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
        grounded = any(isinstance(item.payload, IntentTerm) and draft.span.covers(item.span)
                       and any(registration.intents[name].action not in _DOCUMENT_ACTIONS for name in item.payload.intents)
                       for item in text.of_type(MentionType.INTENT, draft.clause))
        outside = ("OUT_OF_SCOPE",) if not grounded and write.mood == WriteMood.AMBIGUOUS else ()
        choices = _options(("UNSUPPORTED", *guides, *outside, NOT_REQUEST, NONE_OPTION), registration)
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


def _request_prefix(clause: Clause, previous: Clause | None, text: TextAnalysis) -> Clause | None:
    if (previous is None or clause.mood != ClauseMood.REQUEST or previous.mood == ClauseMood.REQUEST
            or _SENTENCE_END.search(text.question, previous.span.end, clause.span.start)
            or any(record.clause == previous.id and record.reason in _DEFINITE_NONREQUEST
                   for record in text.non_requests)):
        return None
    return previous


def _scope_topic(draft: Draft, clauses: dict[str, Clause], text: TextAnalysis,
                 registration: WorkflowRegistration) -> Draft:
    clause = text.clause(draft.clause)
    prefix = _request_prefix(clause, clauses.get(clause.id), text)
    if prefix is None or draft.span.start != clause.span.start:
        return draft
    rule = registration.intents.get(draft.intent)
    if (draft.intent == "UNSUPPORTED" and prefix.mood == ClauseMood.CONDITION
            or rule is not None and rule.document is not None
            and not any(item.type in {MentionType.TARGET, MentionType.PERIOD}
                        for item in text.mentions if draft.span.covers(item.span))):
        return replace(draft, span=Span(prefix.span.start, draft.span.end))
    return draft


def _investigation_drafts(text: TextAnalysis, active: tuple[Mention, ...], terms: tuple[Draft, ...],
                          registration: WorkflowRegistration) -> tuple[Draft, ...]:
    rules = tuple((name, rule) for name, rule in registration.intents.items() if rule.action == "INVESTIGATE")
    if not rules:
        return ()
    drafts: list[Draft] = []
    background: set[str] = set()
    for clause in text.clauses:
        if clause.mood == ClauseMood.BACKGROUND:
            background.add(clause.id)
            continue
        context = background | {clause.id}
        background.clear()
        if clause.mood != ClauseMood.REQUEST:
            continue
        cue = _EVIDENCE_QUESTION.search(text.question, clause.span.start, clause.span.end)
        if cue is None and context != {clause.id}:
            cue = _MATCH_EVIDENCE.search(text.question, clause.span.start, clause.span.end)
        if cue is None or any(record.reason in _DEFINITE_NONREQUEST and record.span.overlaps(Span(*cue.span()))
                              for record in text.non_requests):
            continue
        local = tuple(item for item in active if item.clause == clause.id)
        intents = tuple(item for item in local if item.type == MentionType.INTENT)
        per_entity = _PER_ENTITY.search(text.question, clause.span.start, clause.span.end) is not None
        evidence = intents or tuple(item for item in local if per_entity and isinstance(item.payload, OutputTerm)
                                    and item.payload.state == OutputState.POSITIVE and item.payload.outputs)
        if not evidence or any(isinstance(item.payload, DocTerm) and item.payload.marker == DocMarker.EXPLAIN
                                for item in local) or any(
            registration.intents[term.intent].action == "INVESTIGATE"
            for term in terms if term.intent in registration.intents
        ):
            continue
        slots = tuple(item for item in text.mentions if item.clause in context and not any(
            record.reason in _DEFINITE_NONREQUEST and record.span.overlaps(item.span) for record in text.non_requests))
        periods = tuple(item for item in slots if isinstance(item.payload, PeriodTerm)
                        and item.payload.kind == PeriodKind.EXPLICIT and item.payload.edge == PeriodEdge.WINDOW
                        and item.payload.relative_to is None)
        for name, rule in rules:
            targets: dict[str, Mention] = {}
            for item in slots:
                term = item.payload
                if (isinstance(term, TargetTerm) and term.kind == TargetKind.EXPLICIT and term.value is not None
                        and term.target_type == rule.target_type):
                    targets.setdefault(term.value, item)
            distributed = per_entity and len(targets) > 1 and not text.of_type(MentionType.TARGET, clause.id)
            if len(periods) == 1 and (len(targets) == 1 and intents or distributed):
                period, = periods
                for target in targets.values():
                    drafts.append(Draft("", name, (target.id, period.id, *(item.id for item in evidence)),
                                        clause.id, clause.span, Origin.TERM))
    return tuple(drafts)


def _uncovered(text: TextAnalysis, drafts: tuple[Draft, ...], registration: WorkflowRegistration
               ) -> tuple[TextAnalysis, tuple[UncoveredClause, ...]]:
    covered = {draft.clause for draft in drafts}
    covered.update(text.mention(anchor).clause for draft in drafts for anchor in draft.anchors)
    requested: list[Clause] = []
    uncertain: list[Clause] = []
    predecessors = {right.id: left for left, right in zip(text.clauses[:-1], text.clauses[1:], strict=True)}
    for clause in text.clauses:
        local = tuple(item for item in text.mentions if item.clause == clause.id)
        format_change = any(isinstance(item.payload, FormatTerm) for item in local) and any(
            isinstance(item.payload, ReferenceTerm) and item.payload.kind == ReferenceKind.ANSWER for item in local
        )
        if format_change:
            continue
        records = tuple(record for record in text.non_requests if record.clause == clause.id)
        ordinary = tuple(record.span for record in records if record.reason != NonRequestReason.SELF_CONDITION)
        if clause.id in covered:
            own = tuple(draft.span for draft in drafts if draft.clause == clause.id)
            if clause.mood == ClauseMood.REQUEST and own:
                active = tuple(item for item in local if not any(span.covers(item.span) for span in ordinary))
                requested.extend(replace(clause, span=part) for part in _argument_parts(text, clause, active)
                                 if not any(span.overlaps(part) for span in own)
                                 and not _fully_covered(part, ordinary))
            continue
        if clause.mood == ClauseMood.REQUEST and not _fully_covered(clause.span, ordinary):
            prefix = _request_prefix(clause, predecessors.get(clause.id), text)
            if prefix is not None and (prefix.mood == ClauseMood.CONDITION or not drafts and not any(
                item.type in {MentionType.TARGET, MentionType.PERIOD} for item in text.mentions
                if item.clause == prefix.id
            )):
                clause = replace(clause, span=Span(prefix.span.start, clause.span.end))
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
    text = analyze_text(question, registration, context.zone, context.reference_time)
    if question and not text.clauses:
        text = replace(text, clauses=(Clause("c1", Span(0, len(question)), ClauseMood.BACKGROUND),))
    text, resumes = _resume_drafts(text, context, registration)
    text, contextual = _discourse_drafts(text, resumes, registration)
    blocked = _blocked(text)
    active = tuple(item for item in text.mentions if item.id not in blocked)
    resumed = {(draft.clause, draft.intent) for draft in resumes}
    replacements = tuple(draft for draft in resumes if draft.span.end > text.clause(draft.clause).span.end)
    terms = tuple(draft for draft in _term_drafts(text, active, registration)
                  if (draft.clause, draft.intent) not in resumed and not any(
                      renewal.span.covers(draft.span) and (draft.intent == renewal.intent
                          or draft.clause == renewal.clause and draft.intent == "UNSUPPORTED")
                      for renewal in replacements
                  ))
    text, terms = _join_observations(text, active, terms, registration)
    terms = _restore_corrected_requests(text, active, terms, registration)
    terms = _share_prefix_periods(terms, active, text, registration)
    operations = build_operations(text, registration)
    producers = _producer_drafts(text, active, terms, registration, operations)
    terms = tuple(draft for draft in terms if not any(
        draft.clause == producer.clause and draft.intent == producer.intent and producer.anchors[0] in draft.anchors
        for producer in producers
    ))
    terms = _bind_value_scopes(terms, producers, active, text, registration)
    predecessors = {right.id: left for left, right in zip(text.clauses[:-1], text.clauses[1:], strict=True)}
    initial = _assign_ids((
        *(_scope_topic(_anchor_after_operation(draft, operations, active, text), predecessors, text, registration)
          for draft in terms if _keep_term(draft, operations, text)),
        *_investigation_drafts(text, active, terms, registration), *contextual, *producers,
        *(_operation_draft(operation, active) for operation in operations),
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
