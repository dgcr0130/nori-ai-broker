"""대상·산출물·이어받기·답변 참조·형식 칸을 해석합니다(analysis-v5.md 6.3, 6.7, 6.9)."""

from __future__ import annotations

import re
from collections.abc import Iterator

from ..registration import IntentRule, WorkflowRegistration
from .mentions import _DOCUMENT_TARGET_BASIS, _TARGET_NOUN, _TYPE_NOUNS, fits_target_type
from .types import (
    SPECIAL_INTENTS, ApprovedContext, Clause, ClauseMood, ConditionTerm, ContextRef, DecidedBy, Dependency, DocMarker,
    DocTerm, Draft, FormatKind, FormatTerm, IntentTerm, Mention, MentionType, NonRequestReason, Origin, OutputSlot,
    OutputState, OutputTerm, PeriodEdge, PeriodKind, PeriodTerm, Presentation, RefKind, RefTag, ReferenceKind, ReferenceTerm,
    Selector, SlotStatus, SlotValue, Source, Span, TargetKind, TargetTerm, TextAnalysis, ValueEdge, ValueTerm,
    WriteMood, WriteTerm,
)

_CLARIFICATION_REPLY = re.compile(
    r"\s*(?:이요|요|로|으로|입니다|이에요|예요|맞아요|(?:으)?로\s*"
    r"(?:변경|수정|정정)해\s*(?:줘|주세요))?[.?!\s]*$"
)
_ABOUT_TIME = re.compile(r"(?:\s*[0-5]?\d\s*초)?\s*(?:쯤|경|정도|무렵|즈음|정각|전후)?")  # "새벽 4시쯤이요"에서 시각에 붙는 말
_PLURAL_OUTPUTS = re.compile(r"두\s*항목|둘\s*다|각각|모두")
_RECENT_TARGET = re.compile(r"직전|마지막|바로\s*전")
_HISTORY_MODIFIER = re.compile(
    r"(?<!\w)(?:아까|앞서|먼저|이전(?:에)?|직전(?:에)?|전에)(?:\s+[가-힣]+(?:한|던|본|은))?\s+$"
)
_RECENT_REFERENCE = re.compile(r"방금|직전|마지막|바로\s*전")
_CONTINUATION = re.compile(r"마저|이어서|계속")
_SENTENCE_END = re.compile(r"[.;?!。？！\r\n]")
_FOLLOWUP = re.compile(r"(?:도|이어서|함께|마저|아울러)\s|(?:이|그|해당|같은)\s+")
_ADDITIVE = re.compile(r"(?:이어서|아울러|추가로)\s+")
_ADDITIVE_PARTICLE = re.compile(r"(?:은|는|이|가|을|를)?도(?=\s|$)")
_DECLARED_TARGET = re.compile(r"\s*(?:입니다|이에요|예요|이다)\s*$")
_UNSELECTED_TARGET = re.compile(
    r"(?:설비|장비|대상)(?:은|는|이|가|을|를)\s+(?:아직\s+)?"
    r"(?:(?:못|안)\s*(?:고르|고른|골랐|정하|정한|정했|선택)|(?:고르|정하|선택하)(?:지\s*(?:않|못)|기\s*전))"
)
_ANY_NOUN = "|".join((_TARGET_NOUN, *_TYPE_NOUNS.values()))
# "이 설비", "아까 말한 장비", "거기"처럼 대상을 가리키는 말과 "3번 라인"처럼 등록 형식이 아닌 이름입니다.
_POINTED_TARGET = re.compile(
    rf"(?<![가-힣])(?:(?:이|그|저|해당|같은|동일한|위|직전|이전)\s*(?:(?:\d+|한|두|세|네|여러)\s*)?(?:상대\s*)?(?:{_ANY_NOUN})"
    r"|(?:아까|앞서|앞에서|방금|먼저|조금\s*전에?|직전에?|이전에?|전에)\s+(?:[제내]가\s+)?"
    r"(?:말|언급|얘기|이야기|물어|물은|묻|문의|조회|확인|검색|본|봤|보던|고른|선택|지정|알려|보여|찾)[가-힣]*(?:\s+[가-힣]+)?\s+"
    rf"(?:{_ANY_NOUN})"
    r"|(?:거기|그쪽|저쪽|저기)(?:의|에서|에는|에|도|는)?(?=\s|$)|(?:그거|그것|이거|이것)의(?=\s))"
    r"|(?<![\w:.-])(?:[A-Za-z]+\d+[A-Za-z0-9]*|\d+(?:\s*번)?|[A-Z])\s*(?:설비|장비|라인)|(?<![\w-])\d+\s*호기"
)
_POSSESSIVE = re.compile(r"(?:의|에서)\s*")
_EXCEPT = re.compile(r"\s*(?:말고|빼고|제외하고)(?=\s|$)")
_LABEL_MARKER = re.compile(r"(?:이?라는|이?란|인)\s*")
_FILTER_MARKER = re.compile(r"(?:만)?(?:으로|로|과|와|에(?:서)?|의)(?=\s|$)")
_FINITE_END = re.compile(r"[가-힣]+(?:는데|지만|습니다|았고|었고|했고|이고)")
_QUANTIFIED_FILTER = re.compile(r"\d+(?:만|을|를)\s+$")
_SOURCE_MARKER = re.compile(r"(?:의|에서|에(?:는|도)?|로부터|으로부터|된|한)(?=\s|$)|\s+중(?=\s|$)")
_INTERROGATIVE_FIELD = re.compile(r"(?:어느|어떤|무슨)\s+")
_RELATION_QUESTION = re.compile(r"(?:에|와|과)\s+(?:해당하|속하|일치하|대응하|연결되)[가-힣]*(?:지|가)(?:도|는)?(?=\s|$)")
_EQUAL_ATTRIBUTE = re.compile(r"(?:같은|동일한|일치하는)(?=\s)")
_JOINT_REQUEST = re.compile(r"(?<!\w)(?:같이|함께)(?!\w)")
_ATTRIBUTE_SUBJECT = re.compile(r"\s*(?:(?:이|가|은|는)\s+)?")
_CONDITIONAL_SUBJECT = re.compile(r"(?:이|가|은|는)(?=\s|$)")
_REQUESTED_OBJECT_LINK = re.compile(r"(?:을|를)\s+[가-힣]+(?:려는데|려면|려고)\s*$")
_COORDINATE_END = re.compile(r"(?:이|아니|뭐|누구|어디|언제|무엇(?:이)?)고\s*$")
_PAIRED_ATTACHMENT = re.compile(r"(?<!\w)(?:그|각(?:각의)?)\s+[\w-]+(?:에|에게)\s+")
_GROUP_KEY = re.compile(r"(?:같은|동일한)\s*$")
_GROUP_RELATION = re.compile(r"(?:을|를)\s+[가-힣]+(?:는|던|은)\s+")
_ROWS_SEPARATELY = re.compile(r"(?:행|항목|건)(?:마다|별로|도)(?=\s|$)")
_MANY_ROWS = re.compile(r"여럿|복수|여러\s*(?:행|항목|건|개)")
_SOLE_OUTPUT = re.compile(r"\s*만(?!이?\s*아니라|큼)")
_WITHOUT = re.compile(r"\s+없이(?=\s|$)")
_ONLY_PARTICLE = re.compile(r"\S만(?=\s|$)(?!\s*(?:아니라|해도))")
_ROW_COLLECTION = re.compile(r"(?:기록|이력|내역)$")
_ROW_CONTAINER = re.compile(r"(?:기록|로그|이벤트|내역|이력|메시지)$")
_ALSO_REQUESTED = re.compile(r"\s*(?:와|과|이?랑|하고|및|도|,|(?:을|를)(?!\s*(?:보고|기준으로|바탕으로|토대로)))")
_COLLECTION_SCOPE = re.compile(r"(?<!\w)(?:전체|전부|모든|각각)(?:를|을|의|가|이|는|은|도)?(?!\w)")
_VALUE_ADNOMINAL = re.compile(r"(?:한|된|던|하는|나는|온|낸|간|힌)$")
_COORDINATE_PARTICLE = re.compile(r"\s*(?:이?랑|과|와|및)(?=\s|$)")
_ABSENCE_END = re.compile(r"(?:없|비어 있)(?:으)?면\s*$")
_PRESENCE_ONLY = re.compile(r"\s*(?:있|존재하)(?:으)?면\s*")
_EMPTY_RESULT = re.compile(r"(?:비어\s*있는|빈)\s*$")
_FORMAT_OBJECT = re.compile(r"(?:을|를|에(?:서|는|도)?|의|이(?:고|면|라|지)?|과|와|은|는)(?=\s|$)")
_FORMAT_CASE = re.compile(r"^\s*(?:으로|로)(?=\s|$)")
_FORMAT_CASE_END = re.compile(r"(?:으로|로)$")
_LINE_LAYOUT = re.compile(r"(?:[1-9]\d*|한|두|세|네)\s*줄에\s+(?:[1-9]\d*|하나|둘|셋|넷|한|두|세|네)(?=\s|의|$)")
_FORMAT_QUESTION = re.compile(r"(?:어떤|어느|무슨)\s*$")
_FORMAT_SUBORDINATE = re.compile(r"\s*[가-힣]+(?:을\s*때|다면|으면|는데)(?=\s|$)")
_RESULTATIVE_COMPLEMENT = re.compile(r"\s*(?:맞추|맞춰|조정|설정|유지)")
_CORRECTION = re.compile(r"정정|수정|바로잡|바[꾸꿔]|고[쳐치]")
_TARGET_FROM_RESULT = re.compile(
    r"\s*(?:항목\s*)?(?:에(?:서)?\s*(?:적힌|담긴|포함된|나온|있는)\s*(?:상대\s*)?설비"
    r"|(?:상태\s*)?에서\s*(?:꺼내|뽑아|골라|가져와|얻어))[^,.!?;]*"
)
_BLOCKED = frozenset({
    NonRequestReason.EXCLUDED, NonRequestReason.QUOTED, NonRequestReason.NEGATED,
    NonRequestReason.CANCELLED, NonRequestReason.COMPLETED, NonRequestReason.SELECTOR,
})
_MISSING_LABELS = (
    (re.compile(r"설비|장비|대상"), "target"),
    (re.compile(r"기간|시각|시간"), "period"),
    (re.compile(r"산출물|필드|항목"), "outputs"),
)


def _empty(status: SlotStatus, evidence: tuple[str, ...] = (), source: Source = Source.NONE,
           decided_by: DecidedBy | None = None) -> SlotValue[str]:
    return SlotValue(None, source, status, decided_by, evidence, None, None)


def _fixed(value: str, source: Source, evidence: tuple[str, ...], ref: str | None = None) -> SlotValue[str]:
    return SlotValue(value, source, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, evidence, ref, None)


def _in_scope(mention: Mention, draft: Draft) -> bool:
    return mention.id in draft.anchors or mention.clause == draft.clause or draft.span.covers(mention.span)


def _marked(mention: Mention, text: TextAnalysis) -> set[NonRequestReason]:
    return {record.reason for record in text.non_requests
            if mention.id in record.mentions or record.span.covers(mention.span)}


def _active(mention: Mention, text: TextAnalysis) -> bool:
    return not _marked(mention, text).intersection(_BLOCKED)


def _refs(context: ApprovedContext, tag: RefTag, kind: RefKind = RefKind.HISTORY) -> tuple[ContextRef, ...]:
    return tuple(ref for ref in context.refs if ref.tag == tag and ref.kind == kind)


def _ordinal(refs: tuple[ContextRef, ...], ordinal: int | None) -> tuple[ContextRef, ...]:
    if ordinal is None:
        return refs
    if not 1 <= ordinal <= len(refs):
        return ()
    # order는 최근 턴부터 매겨지며 같은 턴에서는 참조의 등장 순서를 보존합니다.
    chronological = sorted(refs, key=lambda ref: -ref.order)
    return tuple(chronological[ordinal - 1:ordinal])


def _preceding_clauses(clause: Clause, text: TextAnalysis) -> Iterator[Clause]:
    boundary = clause.span.start
    for previous in reversed(text.clauses):
        if previous.span.end > boundary:
            continue
        if _SENTENCE_END.search(text.question[previous.span.end:boundary]):
            break
        yield previous
        boundary = previous.span.start


def _target_mentions(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis,
                     target_type: str, registration: WorkflowRegistration) -> tuple[Mention, ...]:
    active = tuple(mention for mention in text.of_type(MentionType.TARGET)
                   if _active(mention, text) and not _is_target_label(mention, draft.intent, text))
    anchored = tuple(mention for mention in active if mention.id in draft.anchors)
    used_by_sibling = {
        anchor for sibling in drafts if sibling.id != draft.id and sibling.intent == draft.intent
        for anchor in sibling.anchors
    }
    local = tuple(mention for mention in active if mention.id not in used_by_sibling)
    contained = tuple(mention for mention in local if draft.span.covers(mention.span))
    same_clause = tuple(mention for mention in local if mention.clause == draft.clause)
    direct = anchored or contained or same_clause
    clause = text.clause(draft.clause)
    if clause.mood == ClauseMood.BACKGROUND:
        return direct

    typed = tuple(mention for mention in active if isinstance(mention.payload, TargetTerm)
                  and mention.payload.target_type == target_type)
    for group in (anchored, contained, same_clause):
        matching = tuple(mention for mention in group if mention in typed)
        if matching:
            return matching
    preceding = tuple(_preceding_clauses(clause, text))
    if _UNSELECTED_TARGET.search(clause.span.text(text.question)):
        return direct
    produced = _value_source_target(draft, drafts, typed, text)
    if produced:
        return produced
    if any(mention.clause == draft.clause for mention in typed):
        return direct

    # 생략된 대상은 같은 문장의 가장 가까운 대상 언급에서 받습니다.
    for previous in preceding:
        explicit = _explicit_targets(typed, {previous.id})
        if explicit:
            return tuple(explicit.values())
        if _UNSELECTED_TARGET.search(previous.span.text(text.question)):
            return direct
        inherited = tuple(item for item in typed if item.clause == previous.id)
        if inherited:
            return inherited
    if clause.mood == ClauseMood.REQUEST:
        investigation_clauses = {item.clause for item in drafts if item.intent in registration.intents
                                 and registration.intents[item.intent].action == "INVESTIGATE"}
        return (_discourse_targets(typed, clause, text, registration.intents[draft.intent].action,
                                   investigation_clauses)
                or _restated_target(draft, clause, typed, text) or direct)
    return direct


def _is_target_label(mention: Mention, intent: str, text: TextAnalysis) -> bool:
    term = mention.payload
    if not isinstance(term, TargetTerm) or term.kind != TargetKind.EXPLICIT:
        return False
    clue = mention.span.text(text.question)
    if _FINITE_END.fullmatch(clue) or (re.fullmatch(r"[가-힣]+", clue) and
                                      _QUANTIFIED_FILTER.search(text.question[:mention.span.start])):
        return True
    for output in text.of_type(MentionType.OUTPUT, mention.clause):
        payload = output.payload
        if not isinstance(payload, OutputTerm) or not any(owner != intent for owner, _ in payload.outputs):
            continue
        if output.span.start == mention.span.start and output.span.end < mention.span.end:
            if _FILTER_MARKER.fullmatch(text.question[output.span.end:mention.span.end]):
                return True
        if mention.span.end <= output.span.start and _LABEL_MARKER.fullmatch(
            text.question[mention.span.end:output.span.start]
        ):
            return True
    return False


def _explicit_targets(mentions: tuple[Mention, ...], clauses: set[str]) -> dict[str, Mention]:
    values: dict[str, Mention] = {}
    for mention in mentions:
        term = mention.payload
        if (mention.clause in clauses and isinstance(term, TargetTerm)
                and term.kind == TargetKind.EXPLICIT and term.value is not None):
            values.setdefault(term.value, mention)
    return values


def _value_source_target(draft: Draft, drafts: tuple[Draft, ...], targets: tuple[Mention, ...],
                         text: TextAnalysis) -> tuple[Mention, ...]:
    current = text.clause(draft.clause)
    previous = next((item for item in reversed(text.clauses) if item.span.end <= current.span.start), None)
    eligible = {current.id} if previous is None else {current.id, previous.id}
    edges = tuple(item for item in text.of_type(MentionType.VALUE) if item.id in draft.anchors and _active(item, text)
                  and isinstance(item.payload, ValueTerm) and item.payload.edge != ValueEdge.NONE)
    inherited: dict[str, Mention] = {}
    for edge in edges:
        assert isinstance(edge.payload, ValueTerm)
        term = edge.payload
        compatible = tuple(
            other for other in drafts
            if other.id != draft.id and other.clause in eligible and any(
                isinstance(item.payload, ValueTerm) and item.id in other.anchors
                and item.span.end <= edge.span.start and _active(item, text)
                and item.payload.edge == ValueEdge.NONE and item.payload.selector is not None
                and (term.selector is None or term.selector == item.payload.selector)
                and any(owner == other.intent and (not term.outputs or (owner, output) in term.outputs)
                        for owner, output in item.payload.outputs)
                for item in text.of_type(MentionType.VALUE, other.clause)
            )
        )
        if not compatible:
            return ()
        for other in compatible:
            local = tuple(item for item in targets if item.id in other.anchors or other.span.covers(item.span))
            values = _explicit_targets(local or targets, {other.clause})
            if len(values) != 1:
                return ()
            if term.target_modifier is not None:
                modifier = text.mention(term.target_modifier).payload
                if not isinstance(modifier, TargetTerm) or modifier.value not in values:
                    return ()
            inherited.update(values)
    return tuple(inherited.values()) if len(inherited) == 1 else ()


def _discourse_targets(mentions: tuple[Mention, ...], clause: Clause, text: TextAnalysis,
                       action: str, investigation_clauses: set[str]) -> tuple[Mention, ...]:
    local = tuple(_preceding_clauses(clause, text))
    boundary = local[-1].span.start if local else clause.span.start
    previous = tuple(item for item in text.clauses if item.span.end <= boundary)
    antecedents: set[str] = set()
    for item in reversed(previous):
        if item.mood == ClauseMood.REQUEST:
            break
        antecedents.add(item.id)
    if action == "INVESTIGATE" and previous and previous[-1].mood == ClauseMood.BACKGROUND:
        antecedents.update(item.id for item in _preceding_clauses(previous[-1], text))
    values = _explicit_targets(mentions, antecedents)
    if len(values) == 1:
        mention = next(iter(values.values()))
        tail = text.question[mention.span.end:text.clause(mention.clause).span.end]
        if action == "INVESTIGATE" or _DECLARED_TARGET.fullmatch(tail) or _FOLLOWUP.search(clause.span.text(text.question)):
            return (mention,)
    if values or not previous:
        return ()
    additive = _ADDITIVE.match(clause.span.text(text.question)) or any(
        item.type in {MentionType.INTENT, MentionType.OUTPUT}
        and _active(item, text) and _ADDITIVE_PARTICLE.match(text.question[item.span.end:clause.span.end])
        for item in text.mentions if item.clause == clause.id
    )
    joint = previous[-1].id in investigation_clauses and _JOINT_REQUEST.search(clause.span.text(text.question))
    if additive or joint or any(
        isinstance(item.payload, ValueTerm) and item.payload.anaphor
        for item in text.of_type(MentionType.VALUE, clause.id)
    ):
        values = _explicit_targets(mentions, {previous[-1].id})
        if len(values) == 1:
            return tuple(values.values())
    return ()


def _restated_target(draft: Draft, clause: Clause, targets: tuple[Mention, ...],
                     text: TextAnalysis) -> tuple[Mention, ...]:
    if not any(
        isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.EXCLUDED
        and _EXCEPT.match(text.question[item.span.end:clause.span.end])
        for item in text.of_type(MentionType.OUTPUT, clause.id)
    ) and not any(
        _EXCEPT.match(text.question[item.span.end:clause.span.end])
        for item in text.of_type(MentionType.INTENT, clause.id)
    ):
        return ()
    following = next((item for item in text.clauses if item.span.start >= clause.span.end), None)
    if following is None or following.mood != ClauseMood.REQUEST:
        return ()
    names = {
        name for item in text.of_type(MentionType.OUTPUT, clause.id)
        if isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE
        for intent, name in item.payload.outputs if intent == draft.intent
    }
    values = _explicit_targets(targets, {following.id})
    if len(values) != 1:
        return ()
    target = next(iter(values.values()))
    repeated = tuple(
        item for item in text.of_type(MentionType.OUTPUT, following.id)
        if isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE
        and any(intent == draft.intent and name in names for intent, name in item.payload.outputs)
    )
    heads = {item.span.start for item in repeated}
    heads.update(
        item.span.start for item in text.of_type(MentionType.INTENT, following.id)
        if isinstance(item.payload, IntentTerm) and draft.intent in item.payload.intents
        and any(item.span.overlaps(output.span) for output in repeated)
    )
    return (target,) if any(
        start >= target.span.end and _POSSESSIVE.fullmatch(text.question[target.span.end:start]) for start in heads
    ) else ()


def _producer_evidence(target: Mention, text: TextAnalysis,
                       registration: WorkflowRegistration, producer_intents: set[str]) -> tuple[str, ...]:
    # T가 생산값을 표시할 수 없어 산출물 언급에서 지시어까지 결속 구문을 확인합니다.
    candidates: list[tuple[bool, Mention]] = []
    for mention in reversed(text.mentions):
        if mention.span.end > target.span.start or not _active(mention, text):
            continue
        payload = mention.payload
        if not isinstance(payload, (IntentTerm, OutputTerm, ValueTerm)):
            continue
        if isinstance(payload, OutputTerm) and payload.state != OutputState.POSITIVE:
            continue
        between = text.question[mention.span.end:target.span.start]
        if _TARGET_FROM_RESULT.fullmatch(between) is None:
            continue
        if isinstance(payload, IntentTerm):
            registered = {intent for intent in payload.intents
                          if intent in registration.intents and len(registration.intents[intent].outputs) == 1}
        else:
            registered = {intent for intent, output in payload.outputs
                          if intent in registration.intents and output in registration.intents[intent].outputs}
        if registered:
            candidates.append((bool(producer_intents.intersection(registered)), mention))
    if not candidates:
        return ()
    # 겹친 용어 중 실제 생산 요구에 속하는 원문 근거를 우선합니다.
    _, producer = max(candidates, key=lambda item: (item[0], -item[1].span.start))
    return (producer.id, target.id)


def _document_target_dependency(mention: Mention, term: TargetTerm, draft: Draft, drafts: tuple[Draft, ...],
                                text: TextAnalysis, registration: WorkflowRegistration) -> SlotValue[str] | None:
    if term.count not in (None, 1) or not _DOCUMENT_TARGET_BASIS.search(draft.span.text(text.question)):
        return None
    # 지시 대상은 선행 문서가 제공하는 동일 대상 유형의 단일 문자열 산출물이어야 합니다.
    candidates = []
    for producer in drafts:
        rule = registration.intents.get(producer.intent)
        if producer.id == draft.id or producer.span.end > mention.span.start or rule is None or rule.document is None:
            continue
        for name, output in rule.outputs.items():
            if output.kind == "string" and output.unit == term.target_type and output.cardinality == "single" and "ONLY" in output.selectors:
                candidates.append((producer, name))
    if len(candidates) != 1:
        return _empty(SlotStatus.INVALID, (mention.id,), Source.DEPENDENCY)
    producer, output = candidates[0]
    return SlotValue(None, Source.DEPENDENCY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE,
                     (*producer.anchors, mention.id), None, Dependency(producer.id, output, Selector.ONLY, 0))


def _target_refs(context: ApprovedContext, target_type: str, kind: RefKind, registration: WorkflowRegistration) -> tuple[ContextRef, ...]:
    return tuple(ref for ref in _refs(context, RefTag.TARGET, kind) if fits_target_type(ref.target_type, ref.target, target_type, registration))


def _context_target(ref: ContextRef, source: Source, evidence: tuple[str, ...]) -> SlotValue[str]:
    if ref.target is None:
        raise ValueError("대상 참조에 값이 없습니다")
    return _fixed(ref.target, source, (*evidence, ref.id), ref.id)


def _anaphor(mention: Mention, term: TargetTerm, text: TextAnalysis, context: ApprovedContext,
             registration: WorkflowRegistration) -> SlotValue[str] | None:
    if term.count not in (None, 1):
        return None
    clause = text.clause(mention.clause).span
    if _HISTORY_MODIFIER.search(text.question[clause.start:mention.span.start]):
        refs = tuple(ref for ref in _target_refs(context, term.target_type, RefKind.HISTORY, registration) if ref.target)
        return _context_target(refs[0], Source.HISTORY, (mention.id,)) if len(refs) == 1 else None
    prior = tuple((item.id, item.payload.value) for item in text.of_type(MentionType.TARGET)
                  if item.span.end <= mention.span.start and _active(item, text)
                  and isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT
                  and item.payload.target_type == term.target_type and item.payload.value is not None)
    if len({value for _, value in prior}) == 1:
        id_, value = prior[0]
        return _fixed(value, Source.EXPLICIT, (mention.id, id_))
    if not prior:
        requested = _target_refs(context, term.target_type, RefKind.REQUEST, registration)
        if requested:
            return _context_target(requested[0], Source.REQUEST, (mention.id,)) if (
                len(requested) == 1 and requested[0].target) else None
        refs = _target_refs(context, term.target_type, RefKind.HISTORY, registration)
        if len(refs) == 1 and refs[0].target:
            return _context_target(refs[0], Source.HISTORY, (mention.id,))
    return None


def resolve_target(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                   registration: WorkflowRegistration) -> SlotValue[str]:
    """6.7. 원문 명시·이번 요청·이력·생산값의 근거에서 대상을 정합니다."""
    rule = registration.intents.get(draft.intent)
    if rule is None or rule.target_type is None:
        return _empty(SlotStatus.ABSENT)
    target_type = rule.target_type
    mentions = _target_mentions(draft, drafts, text, target_type, registration)

    matching = [(item, item.payload) for item in mentions
                if isinstance(item.payload, TargetTerm) and item.payload.target_type == target_type]
    evidence = tuple(item.id for item in mentions)
    if mentions and not matching:
        # 기본 대상이 있는 의도에서 다른 유형의 대상은 이 의도의 대상을 말한 것이 아닙니다.
        return _empty(SlotStatus.INVALID, evidence) if rule.default_target is None else _empty(SlotStatus.UNRESOLVED)

    choices: dict[str, SlotValue[str]] = {}
    for mention, term in matching:
        anchor = (mention.id,)
        if term.kind == TargetKind.EXPLICIT and term.value is not None:
            choices[mention.id] = _fixed(term.value, Source.EXPLICIT, anchor)
        elif term.kind == TargetKind.REQUEST:
            refs = _target_refs(context, target_type, RefKind.REQUEST, registration)
            if len(refs) != 1 or not refs[0].target:
                return _empty(SlotStatus.UNRESOLVED, anchor)
            choices[mention.id] = _context_target(refs[0], Source.REQUEST, anchor)
        elif term.kind == TargetKind.HISTORY:
            refs = tuple(ref for ref in _target_refs(context, target_type, RefKind.HISTORY, registration) if ref.target)
            if len(refs) > 1 and _RECENT_TARGET.search(mention.span.text(text.question)):
                recent = min(ref.order for ref in refs)
                refs = tuple(ref for ref in refs if ref.order == recent)
            elif len(refs) > 1:
                refs = ()
            choices.update((ref.id, _context_target(ref, Source.HISTORY, anchor)) for ref in refs)
        elif term.kind == TargetKind.ANAPHOR:
            document = _document_target_dependency(mention, term, draft, drafts, text, registration) if len(matching) == 1 else None
            if document is not None:
                return document
            producer_intents = {other.intent for other in drafts if other.id != draft.id}
            dependency = _producer_evidence(mention, text, registration, producer_intents)
            if dependency:
                return _empty(SlotStatus.INVALID, dependency, Source.DEPENDENCY)
            resolved = _anaphor(mention, term, text, context, registration)
            if resolved is not None:
                choices[mention.id] = resolved

    if len(choices) == 1:
        return next(iter(choices.values()))
    return _empty(SlotStatus.UNRESOLVED, evidence)


def default_target(rule: IntentRule) -> SlotValue[str]:
    if rule.default_target is None:
        raise ValueError("기본 대상이 없는 의도입니다")
    return _fixed(rule.default_target, Source.DEFAULT, ())


def _refers(mention: Mention, term: TargetTerm, text: TextAnalysis, context: ApprovedContext,
            registration: WorkflowRegistration) -> bool:
    if term.kind == TargetKind.EXPLICIT:
        return True
    if term.kind == TargetKind.ANAPHOR:
        return _anaphor(mention, term, text, context, registration) is not None
    return bool(_target_refs(context, term.target_type, RefKind(term.kind.value), registration))


def unnamed_target(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                   target_type: str, registration: WorkflowRegistration) -> bool:
    """질문이 이 요구의 대상을 말하지도 가리키지도 않았는지 봅니다. 다른 요구의 구간에만 적힌 말은 그 요구의 것입니다."""
    others = tuple(other for other in drafts if other.id != draft.id)
    claimed = {anchor for other in others for anchor in other.anchors}

    def own(span: Span) -> bool:
        return ((draft.span.covers(span) or not any(other.span.covers(span) for other in others))
                and not any(record.reason in _BLOCKED and record.span.covers(span) for record in text.non_requests))

    targets = tuple((mention, mention.payload) for mention in text.of_type(MentionType.TARGET)
                    if isinstance(mention.payload, TargetTerm))
    if any(term.target_type == target_type and mention.id not in claimed and own(mention.span)
           and not _is_target_label(mention, draft.intent, text) for mention, term in targets):
        return False
    pointed = (Span(*match.span()) for pattern in (_POINTED_TARGET, _UNSELECTED_TARGET)
               for match in pattern.finditer(text.question))
    return not any(own(span) and not any(mention.span.overlaps(span) and _refers(mention, term, text, context, registration)
                                         for mention, term in targets) for span in pointed)


def _preceding_background(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis) -> set[str]:
    owned_elsewhere = {other.clause for other in drafts if other.id != draft.id}
    result: set[str] = set()
    for clause in _preceding_clauses(text.clause(draft.clause), text):
        if clause.mood == ClauseMood.REQUEST or clause.id in owned_elsewhere:
            break
        result.add(clause.id)
    return result


def _shared_output_record(names: set[str], rule: IntentRule) -> bool:
    paths = {rule.outputs[name].path for name in names}
    parents = {(path or "").rpartition(".")[0] for path in paths}
    return len(paths) > 1 and len(parents) == 1 and "" not in parents


def _whole_row(rule: IntentRule) -> set[str]:
    outputs = tuple(rule.outputs.values())
    paths = {output.path for output in outputs}
    if len(paths) < 2 or None in paths or not all(
        output.cardinality == "multiple" and output.evidence == "row" for output in outputs
    ):
        return set()
    parents = {path.rpartition(".")[0] for path in paths if path is not None}
    return set(rule.outputs) if len(parents) == 1 else set()


def _record_request(mention: Mention, text: TextAnalysis) -> bool:
    return bool(_ROW_COLLECTION.search(mention.span.text(text.question))
                and _COLLECTION_SCOPE.search(text.clause(mention.clause).span.text(text.question)))


def _selected_value_outputs(draft: Draft, text: TextAnalysis, rule: IntentRule) -> set[str]:
    result: set[str] = set()
    for item in text.of_type(MentionType.VALUE, draft.clause):
        term = item.payload
        if (item.id not in draft.anchors or not isinstance(term, ValueTerm)
                or term.edge != ValueEdge.NONE or term.anaphor or term.selector is None or not _active(item, text)):
            continue
        names = {name for owner, name in term.outputs if owner == draft.intent and name in rule.outputs
                 and term.selector in rule.outputs[name].selectors}
        if len(names) == 1:
            result.update(names)
    return result


def _value_describes_row(draft: Draft, text: TextAnalysis, rule: IntentRule) -> bool:
    modifiers = tuple(
        item for item in text.of_type(MentionType.VALUE, draft.clause)
        if item.id in draft.anchors and _active(item, text)
        and _VALUE_ADNOMINAL.search(item.span.text(text.question))
    )
    return any(
        isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE and _active(item, text)
        and any(owner == draft.intent and name in rule.outputs and rule.outputs[name].evidence == "row"
                for owner, name in item.payload.outputs)
        and any(modifier.span.end <= item.span.start
                and text.question[modifier.span.end:item.span.start].isspace() for modifier in modifiers)
        for item in text.of_type(MentionType.OUTPUT, draft.clause)
    )


def _coordinated_values(draft: Draft, text: TextAnalysis, rule: IntentRule,
                        positive: list[tuple[Mention, set[str]]]) -> list[tuple[Mention, set[str]]]:
    values: list[tuple[Mention, set[str]]] = []
    for mention in text.of_type(MentionType.VALUE, draft.clause):
        term = mention.payload
        if (not isinstance(term, ValueTerm) or term.edge != ValueEdge.NONE or term.anaphor
                or term.selector is None or not (mention.id in draft.anchors or draft.span.covers(mention.span))
                or not _active(mention, text)
                or not _COORDINATE_PARTICLE.match(text.question[mention.span.end:])):
            continue
        names = {name for owner, name in term.outputs if owner == draft.intent and name in rule.outputs}
        if len(names) == 1 and any(
            item.clause == mention.clause and item.span.start > mention.span.end and names.isdisjoint(other_names)
            and not _changes_observation(text, Span(mention.span.end, item.span.start))
            for item, other_names in positive
        ):
            values.append((mention, names))
    return values


def _changes_observation(text: TextAnalysis, gap: Span) -> bool:
    return any(
        gap.covers(item.span) and (
            isinstance(item.payload, TargetTerm)
            or isinstance(item.payload, PeriodTerm) and item.payload.kind == PeriodKind.EXPLICIT
        )
        for item in text.mentions
    )


def _requested_outputs(positive: list[tuple[Mention, set[str]]], text: TextAnalysis, rule: IntentRule,
                       region: Span) -> set[str]:
    requested: set[str] = set()
    scope = region.text(text.question)
    exclusive = any(_SOLE_OUTPUT.match(text.question[item.span.end:region.end]) for item, _ in positive)
    paired_rows = not exclusive and (_ROWS_SEPARATELY.search(scope) or (
        _MANY_ROWS.search(scope) and _PLURAL_OUTPUTS.search(scope)
    ))
    instant = any(rule.outputs[name].kind == "instant" for _, names in positive for name in names)
    for mention, names in positive:
        tail = text.question[mention.span.end:]
        clause = text.clause(mention.clause)
        paired_fields = (not exclusive and _shared_output_record(names, rule)
                         and _PAIRED_ATTACHMENT.search(text.question[mention.span.end:region.end]))
        group_key = (not exclusive and _PLURAL_OUTPUTS.search(scope)
                     and _GROUP_KEY.search(text.question[clause.span.start:mention.span.start])
                     and _GROUP_RELATION.match(tail))
        retain_rows = paired_rows and instant and any(
            rule.outputs[name].cardinality == "multiple" and rule.outputs[name].evidence == "row"
            for name in names
        )
        if paired_fields or group_key or retain_rows:
            requested.update(names)
            continue
        before = text.question[clause.span.start:mention.span.start]
        relational = _INTERROGATIVE_FIELD.match(mention.span.text(text.question)) or any(
            match.end() == len(before) for match in _INTERROGATIVE_FIELD.finditer(before)
        )
        equal_attribute = _EQUAL_ATTRIBUTE.search(mention.span.text(text.question)) or any(
            not before[match.end():].strip() for match in _EQUAL_ATTRIBUTE.finditer(before)
        )
        if (relational and _RELATION_QUESTION.match(tail)) or (
            not exclusive and equal_attribute
            and all(rule.outputs[name].kind == "instant" for name in names)
            and any(item.clause == mention.clause and item.span.start > mention.span.end
                    and all(rule.outputs[name].evidence == "row" for name in values)
                    and re.fullmatch(r"의\s*", text.question[mention.span.end:item.span.start])
                    for item, values in positive)
        ):
            requested.update(names)
            continue
        source = _SOURCE_MARKER.match(tail) and any(
            item.clause == mention.clause and names != values and not _SOURCE_MARKER.match(text.question[item.span.end:])
            for item, values in positive
        )
        generic = any(
            values < names and item.clause == mention.clause
            and (item.span.overlaps(mention.span) or
                 not text.question[min(item.span.end, mention.span.end):max(item.span.start, mention.span.start)].strip())
            for item, values in positive
        )
        modifier = any(
            values.isdisjoint(names) and item.clause == mention.clause and item.span.start >= mention.span.end
            and _ATTRIBUTE_SUBJECT.fullmatch(text.question[mention.span.end:item.span.start])
            and all(rule.outputs[name].cardinality == "multiple" for name in names)
            and all(rule.outputs[name].kind in {"instant", "integer"} for name in values)
            for item, values in positive
        )
        condition = text.clause(mention.clause).mood == ClauseMood.CONDITION and any(
            item.span.start > mention.span.end and text.clause(item.clause).mood == ClauseMood.REQUEST
            and (names.isdisjoint(values) or values < names) for item, values in positive
        )
        conditional_subject = (clause.mood == ClauseMood.CONDITION and _CONDITIONAL_SUBJECT.match(tail)
                               and any(item.clause == mention.clause and item.span.end <= mention.span.start
                                       and names != values and _REQUESTED_OBJECT_LINK.fullmatch(
                                           text.question[item.span.end:mention.span.start])
                                       for item, values in positive))
        counted = any(all(rule.outputs[name].evidence == "count" for name in values) for _, values in positive)
        container = (counted and all(rule.outputs[name].evidence == "row" for name in names)
                     and _ROW_CONTAINER.search(mention.span.text(text.question)) and not _ALSO_REQUESTED.match(tail))
        if not (source or generic or modifier or condition or conditional_subject or container):
            fields = _whole_row(rule) if _record_request(mention, text) else set()
            requested.update(fields if fields and region.covers(mention.span) else names)
    return requested


def _joined_background(draft: Draft, text: TextAnalysis, background: set[str]) -> set[str]:
    current = _explicit_targets(text.of_type(MentionType.TARGET, draft.clause), {draft.clause})
    result: set[str] = set()
    for clause in text.clauses:
        if (clause.id not in background or clause.mood != ClauseMood.BACKGROUND
                or not _COORDINATE_END.search(clause.span.text(text.question))):
            continue
        former = _explicit_targets(text.of_type(MentionType.TARGET, clause.id), {clause.id})
        if not former or not current or former.keys() == current.keys():
            result.add(clause.id)
    return result


def _condition_output_clause(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis) -> str | None:
    clause = text.clause(draft.clause)
    if clause.mood != ClauseMood.CONDITION or any(
        isinstance(item.payload, ConditionTerm) and item.payload.output is not None and not item.payload.self_condition
        for item in text.of_type(MentionType.CONDITION, clause.id)
    ):
        return None
    followers = tuple(item for item in text.clauses if item.span.start >= clause.span.end)
    following = followers[0] if followers else None
    if (following is None or following.mood != ClauseMood.REQUEST
            or _SENTENCE_END.search(text.question[clause.span.end:following.span.start])
            or any(other.clause == following.id for other in drafts)
            or text.of_type(MentionType.TARGET, following.id)):
        return None
    if (_ABSENCE_END.search(clause.span.text(text.question)) and len(followers) >= 3
            and not text.of_type(MentionType.OUTPUT, following.id)):
        alternative, final_request = followers[1:3]
        if (alternative.mood == ClauseMood.CONDITION and final_request.mood == ClauseMood.REQUEST
                and _PRESENCE_ONLY.fullmatch(alternative.span.text(text.question))
                and not _SENTENCE_END.search(text.question[following.span.end:final_request.span.start])
                and not any(other.clause in {alternative.id, final_request.id} for other in drafts)
                and not text.of_type(MentionType.TARGET, final_request.id)):
            return final_request.id
    return following.id


def _displayed_absence(draft: Draft, text: TextAnalysis) -> set[tuple[str, str]]:
    outputs: set[tuple[str, str]] = set()
    preceding = tuple(_preceding_clauses(text.clause(draft.clause), text))
    for display, antecedent in zip(preceding, preceding[1:]):
        if not any(record.clause == display.id and record.reason == NonRequestReason.PRESENTATION
                   for record in text.non_requests):
            continue
        if not _ABSENCE_END.search(antecedent.span.text(text.question)):
            continue
        for item in text.of_type(MentionType.CONDITION, antecedent.id):
            term = item.payload
            if isinstance(term, ConditionTerm) and term.self_condition and term.output is not None:
                if any(text.mention(anchor).clause == antecedent.id for anchor in draft.anchors):
                    outputs.add(term.output)
    return outputs


def _taken_over(mention: Mention, term: OutputTerm, intent: str, text: TextAnalysis, registration: WorkflowRegistration) -> set[str]:
    """대상의 유형 때문에 이 기능이 대신하는 기능의 항목으로만 읽힌 말을 이 기능의 항목으로 읽습니다.

    "OAK-N10 관련 서버 예외"의 "예외"는 서버 오류의 말이지만 설비 로그로 답합니다.
    """
    if not term.outputs or not all(intent in registration.intents[owner].by_target.values() for owner, _ in term.outputs):
        return set()
    said = mention.span.text(text.question)
    return {name for name, output in registration.intents[intent].outputs.items()
            if any(re.fullmatch(pattern, said, re.I) for pattern in output.matches)}


def resolve_outputs(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, registration: WorkflowRegistration,
                    ) -> tuple[OutputSlot, ...]:
    """6.3. 원문이 가리킨 항목을 정합니다. 없으면 앞의 같은 기능이 가리킨 항목, 그것도 없으면 기록 항목 전체입니다."""
    rule = registration.intents.get(draft.intent)
    if rule is None or not rule.outputs:
        return ()
    selected_values = _selected_value_outputs(draft, text, rule)
    if draft.origin == Origin.PRODUCER and selected_values and not _value_describes_row(draft, text, rule):
        return tuple(OutputSlot(name, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE) for name in rule.outputs if name in selected_values)
    states: dict[OutputState, set[str]] = {state: set() for state in OutputState}
    positive_terms: list[tuple[Mention, set[str]]] = []
    siblings = tuple(sibling for sibling in drafts if sibling.id != draft.id and sibling.intent == draft.intent
                     and sibling.clause == draft.clause)
    other_spans = tuple(other.span for other in drafts
                        if other.id != draft.id and other.intent != draft.intent and other.clause == draft.clause)
    scope = draft.span if siblings else text.clause(draft.clause).span
    plural = bool(_PLURAL_OUTPUTS.search(scope.text(text.question))
                  or _PLURAL_OUTPUTS.search(draft.span.text(text.question)))
    preceding = _preceding_background(draft, drafts, text)
    joined = _joined_background(draft, text, preceding)
    condition_request = _condition_output_clause(draft, drafts, text)
    background_clauses = {clause.id for clause in text.clauses
                          if clause.id in preceding and clause.mood == ClauseMood.BACKGROUND and clause.id not in joined}
    for mention in text.of_type(MentionType.OUTPUT):
        if not isinstance(mention.payload, OutputTerm):
            continue
        state = mention.payload.state
        if (state == OutputState.POSITIVE and mention.clause == draft.clause
                and (without := _WITHOUT.match(text.question[mention.span.end:scope.end]))
                and _ONLY_PARTICLE.search(text.question[mention.span.end + without.end():scope.end])):
            state = OutputState.EXCLUDED
        if state == OutputState.POSITIVE and mention.clause in background_clauses:
            state = OutputState.CONCESSIVE
        from_background = mention.clause in preceding and state == OutputState.CONCESSIVE
        if not (_in_scope(mention, draft) or from_background or mention.clause in joined
                or mention.clause == condition_request and state == OutputState.POSITIVE):
            continue
        if mention.id not in draft.anchors and siblings and (
            not draft.span.covers(mention.span) or any(mention.id in sibling.anchors for sibling in siblings)
        ):
            continue
        if (mention.id not in draft.anchors and mention.clause == draft.clause
                and not draft.span.covers(mention.span) and any(span.covers(mention.span) for span in other_spans)):
            continue
        blocked = _BLOCKED - {NonRequestReason.EXCLUDED} if state == OutputState.EXCLUDED else _BLOCKED
        if _marked(mention, text).intersection(blocked):
            continue
        names = ({name for intent, name in mention.payload.outputs if intent == draft.intent and name in rule.outputs}
                 or _taken_over(mention, mention.payload, draft.intent, text, registration))
        if state == OutputState.POSITIVE and names:
            positive_terms.append((mention, names))
        else:
            states[state].update(names)

    output_scope = (Span(scope.start, text.clause(condition_request).span.end)
                    if condition_request is not None else scope)
    positive_terms.extend(_coordinated_values(draft, text, rule, positive_terms))
    states[OutputState.POSITIVE] = _requested_outputs(positive_terms, text, rule, output_scope)
    states[OutputState.POSITIVE].update(name for owner, name in _displayed_absence(draft, text) if owner == draft.intent)
    if not positive_terms:
        states[OutputState.POSITIVE].update(selected_values)
    excluded = states[OutputState.EXCLUDED]
    background = states[OutputState.CONCESSIVE] - excluded
    named = states[OutputState.POSITIVE] - excluded | (background if plural or not states[OutputState.POSITIVE] else set())
    allowed = tuple(name for name in rule.outputs if name not in excluded | (background - named))
    if not named:
        previous = tuple(other for other in drafts[:drafts.index(draft)] if other.intent == draft.intent)
        named = {slot.name for other in previous[-1:]
                 for slot in resolve_outputs(other, drafts, text, registration)}.intersection(allowed)
    names = (tuple(name for name in allowed if name in named)
             or tuple(name for name in allowed if rule.outputs[name].evidence == "row") or allowed)
    return tuple(OutputSlot(name, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE) for name in names)


def _reference_mentions(text: TextAnalysis, kind: ReferenceKind) -> tuple[tuple[Mention, ReferenceTerm], ...]:
    blocked = _BLOCKED
    if kind == ReferenceKind.SKIP_RESUME:
        blocked = blocked - {NonRequestReason.CANCELLED}
    elif kind == ReferenceKind.ANSWER:
        blocked = blocked - {NonRequestReason.SELECTOR}
    return tuple((item, item.payload) for item in text.of_type(MentionType.REFERENCE)
                 if isinstance(item.payload, ReferenceTerm) and item.payload.kind == kind
                 and not _marked(item, text).intersection(blocked))


def _topic_intents(text: TextAnalysis, topic: Span, registration: WorkflowRegistration) -> tuple[str, ...]:
    # 선택 구절의 언급은 새 요구를 만들지 않지만 이전 요구를 고르는 근거가 됩니다.
    blocked = _BLOCKED - {NonRequestReason.SELECTOR}
    intents: dict[str, None] = {}
    actions: dict[str, None] = {}
    for mention in text.mentions:
        if not topic.covers(mention.span) or _marked(mention, text).intersection(blocked):
            continue
        payload = mention.payload
        if isinstance(payload, IntentTerm):
            intents.update(dict.fromkeys(payload.intents))
        elif isinstance(payload, OutputTerm):
            intents.update(dict.fromkeys(intent for intent, _ in payload.outputs))
        elif isinstance(payload, DocTerm):
            action = "EXPLAIN" if payload.marker == DocMarker.EXPLAIN else "HOW_TO"
            actions[action] = None
    registered = {intent: None for intent in intents if intent in registration.intents}
    for action in actions:
        documents = tuple(name for name, rule in registration.intents.items()
                          if rule.action == action and rule.document is not None)
        # 같은 동작의 문서가 여럿이면 일반 문서 표지만으로 특정 문서를 가리키지 않습니다.
        if len(documents) == 1:
            registered[documents[0]] = None
    return tuple(registered)


def _reply_slots(text: TextAnalysis) -> tuple[tuple[Mention, str], ...]:
    slots: list[tuple[Mention, str]] = []
    for item in text.mentions:
        if not _active(item, text):
            continue
        payload = item.payload
        if isinstance(payload, TargetTerm) and payload.kind == TargetKind.EXPLICIT:
            slots.append((item, "target"))
        elif isinstance(payload, PeriodTerm) and payload.kind == PeriodKind.EXPLICIT:
            slots.append((item, "period"))
        elif isinstance(payload, OutputTerm) and payload.state == OutputState.POSITIVE:
            slots.append((item, "outputs"))
    return tuple(slots)


def _names_intent(draft: Draft, text: TextAnalysis) -> bool:
    """이 요구의 절이 기능 이름을 직접 적었는지 봅니다."""
    return any(isinstance(item.payload, IntentTerm) and item.clause == draft.clause and draft.intent in item.payload.intents
               for item in text.mentions)


def _names_other_target(draft: Draft, ref: ContextRef, text: TextAnalysis) -> bool:
    """고쳐 달라는 말 없이 미해결 요구와 다른 대상을 적었으면 새 요구입니다."""
    named = {item.payload.value.casefold() for item in text.of_type(MentionType.TARGET)
             if item.id in draft.anchors and isinstance(item.payload, TargetTerm)
             and item.payload.kind == TargetKind.EXPLICIT and item.payload.value is not None}
    return bool(named) and ref.target is not None and ref.target.casefold() not in named and not _CORRECTION.search(text.question)


def _continued(draft: Draft, refs: tuple[ContextRef, ...], registration: WorkflowRegistration) -> tuple[ContextRef, ...]:
    """이 요구가 이어받을 수 있는 미해결 요구입니다.

    되물은 대상을 다른 유형으로 답하면 그 유형을 받는 기능이 이어받습니다. 같은 기능의 미해결 요구가 있으면 그것이 먼저입니다.
    """
    if draft.intent in SPECIAL_INTENTS:
        return refs
    return tuple(ref for ref in refs if ref.intent == draft.intent) or tuple(
        ref for ref in refs if "target" in ref.missing and ref.intent in registration.intents
        and draft.intent in registration.intents[ref.intent].by_target.values())


def _single_slot(reply_slots: tuple[tuple[Mention, str], ...]) -> tuple[Mention, str] | None:
    """칸 하나만 채운 답의 그 칸입니다. 이름 하나가 여러 유형의 대상으로 읽히거나 항목 낱말을 품어도 답한 것은 하나입니다."""
    targets = tuple(item.span for item, slot in reply_slots if slot == "target")
    given = {(slot, item.span): item for item, slot in reversed(reply_slots)
             if slot != "outputs" or not any(span.covers(item.span) for span in targets)}
    if len(given) != 1:
        return None
    ((slot, _), mention), = given.items()
    return mention, slot


def _short_reply(draft: Draft, text: TextAnalysis, refs: tuple[ContextRef, ...],
                 reply_slots: tuple[tuple[Mention, str], ...], registration: WorkflowRegistration) -> SlotValue[str]:
    if _reference_mentions(text, ReferenceKind.SKIP_RESUME):
        return _empty(SlotStatus.ABSENT)
    clause = text.clause(draft.clause)
    supplied = {slot: item.id for item, slot in reply_slots if slot != "outputs"}
    if _CONTINUATION.search(text.question, clause.span.start, clause.span.end) and not _names_intent(draft, text):
        # 빠졌던 대상·기간을 적고 "이어서"만 말한 답입니다.
        waiting = _continued(draft, tuple(ref for ref in refs if supplied.keys() & set(ref.missing)
                                          and not _names_other_target(draft, ref, text)), registration)
        if len(waiting) == 1:
            return _fixed(waiting[0].id, Source.HISTORY, (*supplied.values(), waiting[0].id), waiting[0].id)
    given = _single_slot(reply_slots)
    if given is None:
        return _empty(SlotStatus.ABSENT)
    mention, slot = given
    after = mention.span.end
    if isinstance(mention.payload, PeriodTerm) and mention.payload.edge == PeriodEdge.POINT:
        after = _ABOUT_TIME.match(text.question, after).end()
    rest = text.question[:mention.span.start] + text.question[after:]
    if not refs or slot == "outputs" or _CLARIFICATION_REPLY.fullmatch(rest) is None:
        return _empty(SlotStatus.ABSENT)
    if len(refs) == 1 and slot in refs[0].missing and _continued(draft, refs, registration):
        return _fixed(refs[0].id, Source.HISTORY, (mention.id, refs[0].id), refs[0].id)
    return _empty(SlotStatus.UNRESOLVED, (mention.id,))


def resolve_resume(draft: Draft, text: TextAnalysis, context: ApprovedContext,
                   registration: WorkflowRegistration) -> SlotValue[str]:
    """6.9. 순번·의도·누락 칸에서 이어받을 미해결 요구를 고릅니다."""
    refs = _refs(context, RefTag.RESUME)
    detected = _reference_mentions(text, ReferenceKind.RESUME)
    references = tuple((item, term) for item, term in detected if _in_scope(item, draft))
    reply_slots = _reply_slots(text)
    if not references:
        return _short_reply(draft, text, refs, reply_slots, registration)

    ordinals = tuple((item, term) for item, term in references if term.ordinal is not None)
    if not ordinals and any(_CONTINUATION.search(item.span.text(text.question)) for item, _ in references):
        current = text.clause(draft.clause)
        previous = next((clause for clause in reversed(text.clauses) if clause.span.end <= current.span.start), None)
        if previous is not None and previous.mood == ClauseMood.BACKGROUND:
            ordinals = tuple((item, term) for item, term in detected
                             if item.clause == previous.id and term.ordinal is not None)
    references = ordinals or references
    evidence = tuple(item.id for item, _ in references)
    cancelled = set(cancelled_resumes(text, context))
    matches: dict[str, SlotValue[str]] = {}
    for _, term in references:
        candidates = _continued(draft, tuple(ref for ref in _ordinal(refs, term.ordinal) if ref.id not in cancelled), registration)
        if term.topic is not None:
            topic = term.topic.text(text.question)
            intents = _topic_intents(text, term.topic, registration)
            if intents:
                candidates = tuple(ref for ref in candidates if ref.intent in intents)
            missing = {name for pattern, name in _MISSING_LABELS if pattern.search(topic)}
            if missing:
                candidates = tuple(ref for ref in candidates if missing.intersection(ref.missing))
            targets = {
                item.payload.value.casefold() for item in text.of_type(MentionType.TARGET)
                if term.topic.covers(item.span) and _active(item, text) and isinstance(item.payload, TargetTerm)
                and item.payload.kind == TargetKind.EXPLICIT and item.payload.value is not None
            }
            if targets:
                candidates = tuple(ref for ref in candidates if ref.target is not None
                                   and ref.target.casefold() in targets)
        supplied = {slot for mention, slot in reply_slots if _in_scope(mention, draft)
                    and (term.topic is None or not term.topic.covers(mention.span))}
        if supplied and term.ordinal is None:
            corrections = _CORRECTION.search(text.clause(draft.clause).span.text(text.question))
            candidates = tuple(ref for ref in candidates if supplied.intersection(ref.missing) or (
                corrections and ("target" in supplied and ref.target is not None
                                 or "period" in supplied and ref.period is not None
                                 or "outputs" in supplied and bool(ref.outputs))
            ))
        candidates = tuple(ref for ref in candidates if not _names_other_target(draft, ref, text))
        matches.update((ref.id, _fixed(ref.id, Source.HISTORY, (*evidence, ref.id), ref.id)) for ref in candidates)
    if len(matches) == 1:
        return next(iter(matches.values()))
    if not matches and _names_intent(draft, text) and all(
            term.ordinal is None and term.topic is None and _CONTINUATION.match(item.span.text(text.question))
            for item, term in references):
        # 기능을 직접 적은 새 요청의 "이어서"는 순서를 뜻합니다.
        return _empty(SlotStatus.ABSENT)
    return _empty(SlotStatus.UNRESOLVED, evidence)


def _format_kind(text: TextAnalysis) -> FormatKind | None:
    for item in text.of_type(MentionType.FORMAT):
        if not isinstance(item.payload, FormatTerm) or not _active(item, text):
            continue
        clause = text.clause(item.clause)
        before = text.question[clause.span.start:item.span.start]
        if _FORMAT_QUESTION.search(before):
            continue
        excerpt = item.span.text(text.question)
        tail = text.question[item.span.end:clause.span.end]
        case = _FORMAT_CASE.match(tail)
        marked = case is not None or _FORMAT_CASE_END.search(excerpt)
        if clause.mood != ClauseMood.REQUEST or excerpt.strip() == "다시":
            continue
        if any(isinstance(write.payload, WriteTerm) and write.span.start >= item.span.end
               and write.payload.mood in {WriteMood.IMPERATIVE, WriteMood.AMBIGUOUS}
               and _active(write, text) for write in text.of_type(MentionType.WRITE, clause.id)):
            continue
        if not marked and _FORMAT_OBJECT.match(tail):
            continue
        if item.payload.kind == FormatKind.LIST and not marked and not _LINE_LAYOUT.match(excerpt):
            continue
        if item.payload.kind == FormatKind.LIST and _EMPTY_RESULT.search(before):
            preceding = next(_preceding_clauses(clause, text), None)
            if preceding and preceding.mood == ClauseMood.CONDITION and _ABSENCE_END.search(
                preceding.span.text(text.question)
            ):
                continue
        if case:
            tail = tail[case.end():]
        if _FORMAT_SUBORDINATE.match(tail) or _RESULTATIVE_COMPLEMENT.match(tail):
            continue
        return item.payload.kind
    return None


def resolve_presentation(text: TextAnalysis, context: ApprovedContext, requested: bool,
                         registration: WorkflowRegistration) -> Presentation:
    """6.9. 형식 표지와 답변 참조로 형식 변경과 이전 답변을 정합니다."""
    kind = _format_kind(text)
    references = _reference_mentions(text, ReferenceKind.ANSWER)
    if kind is None or not references:
        return Presentation(kind, _empty(SlotStatus.ABSENT), False)

    specific = tuple((item, term) for item, term in references if term.topic is not None or term.ordinal is not None)
    references = specific or references
    refs = _refs(context, RefTag.ANSWER)
    candidates: dict[str, SlotValue[str]] = {}
    for item, term in references:
        selected = _ordinal(refs, term.ordinal)
        if term.topic is not None:
            intents = _topic_intents(text, term.topic, registration)
            selected = tuple(ref for ref in selected if set(intents).intersection(ref.answer_intents))
        selector_end = item.span.end if term.topic is None else term.topic.start
        if term.ordinal is None and _RECENT_REFERENCE.search(text.question[item.span.start:selector_end]) and selected:
            latest = min(ref.order for ref in selected)
            selected = tuple(ref for ref in selected if ref.order == latest)
        candidates.update((ref.id, _fixed(ref.id, Source.HISTORY, (item.id, ref.id), ref.id)) for ref in selected)
    pure = not requested
    evidence = tuple(item.id for item, _ in references)
    if len(candidates) == 1:
        return Presentation(kind, next(iter(candidates.values())), pure)
    return Presentation(kind, _empty(SlotStatus.UNRESOLVED, evidence), pure)


def cancelled_resumes(text: TextAnalysis, context: ApprovedContext) -> tuple[str, ...]:
    """6.9. 넘어가거나 건너뛴 미해결 요구의 참조 ID를 돌려줍니다."""
    refs = _refs(context, RefTag.RESUME)
    cancelled: dict[str, None] = {}
    for _, term in _reference_mentions(text, ReferenceKind.SKIP_RESUME):
        candidates = _ordinal(refs, term.ordinal)
        if len(candidates) == 1:
            cancelled[candidates[0].id] = None
    return tuple(cancelled)
