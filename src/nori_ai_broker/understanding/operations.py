"""연산·분배·합치기·초과를 처리합니다(analysis-v5.md 6.4, 6.10)."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime

from ..registration import IntentRule, WorkflowRegistration
from .slot_period import resolve_period
from .slot_refs import resolve_target
from .types import (
    NONE_OPTION, Answers, ApprovedContext, Clause, DecidedBy, DecisionPoint, DecisionType,
    DistributiveKind, DistributiveTerm, DocMarker, DocTerm, Draft, Independence, IntentTerm, Mention, MentionType, Need,
    NeedKind,
    NonRequestReason, OffsetStatus, Operand, OperandRole, Operation, OperationKind, OperationTerm, Option, Origin,
    OutputState, OutputTerm, ParseStatus, PeriodEdge, PeriodKind, PeriodSlots, PeriodTerm, ReferenceKind, ReferenceTerm,
    Resolution, Selector,
    SlotStatus, SlotValue, Source, Span, TargetKind, TargetTerm, TextAnalysis, ValueEdge, ValueTerm,
)


@dataclass(frozen=True)
class OperationDraft:
    id: str            # "X1"부터 등장 순
    mention: str       # X 언급 ID
    intent: str        # 이 연산을 등록한 의도
    kind: OperationKind
    clause: str
    span: Span
    operand_targets: tuple[str, ...]  # 피연산자 T 언급 ID(설비 비교)
    operand_periods: tuple[str, ...]  # 피연산자 P 언급 ID(같은 대상의 기간 비교)
    roles: tuple[OperandRole, ...]    # 피연산자 순서와 같은 길이. HELD면 빈 튜플
    status: SlotStatus                # FIXED 또는 HELD(역할 표지 없는 DIFFERENCE)
    overflow: bool                    # 피연산자가 4개를 넘습니다


_SKIPPED = frozenset({
    NonRequestReason.CONCESSIVE, NonRequestReason.EXCLUDED,
    NonRequestReason.QUOTED, NonRequestReason.NEGATED, NonRequestReason.CANCELLED,
    NonRequestReason.COMPLETED, NonRequestReason.PARAMETER, NonRequestReason.PRESENTATION,
})
_COORDINATE = re.compile(r"^[\s,]*(?:각각|(?:그|이|두|같은)\s*(?:두\s*)?(?:장비|설비)|어느\s*(?:쪽|것)|둘의)")
_TARGET_GROUP = re.compile(r"(?<!\w)(?P<count>두|세|네|다섯|[2-9])\s*(?:장비|설비|대상)")
_SAME_ROLE = re.compile(r"(?:같은|동일한|그)\s*$")
_SAME_TIME = re.compile(r"(?:같은|동일한)\s*(?:시간대?|기간|구간)")
_SUBTRACTION = re.compile(r"\s+(?:빼(?:면|서|고|는|기|줘|어)|뺀|뺄)(?=\s|[,.?!]|$)")
_SUBTRACTION_PARTICLE = re.compile(r"(에서|을|를)\s*$")
_INDIRECT_QUESTION = re.compile(r"(?:는지|은지|인지)\s*")
_NOMINAL_PARTICLE = re.compile(r"(?:은|는|이|가|을|를|와|과|의|까지|부터)")
_SOURCE_PARTICLE = re.compile(r"(?:에서|에)(?=\s|$)")
_OUTPUT_REFERENCE = re.compile(r"^[\s,]*(?:그|이|두|같은)\s*")
_DERIVED_WINDOW = re.compile(
    r"(?:(?:그|이|같은|후속|앞의)\s*|"
    r"(?:(?:(?:[가-힣]+\s+)*?[가-힣]+(?:에서|으로|로|게|아|어)|방금)\s+)?"
    r"(?:생긴|구한|만든|정한|나온)\s+)"
    r"(?:구간|기간|시간대|동안|[0-9]+\s*(?:초|분|시간|일|주)(?:\s*동안)?)"
    r"(?=\s|$|(?:이랑|랑|와|과)(?![가-힣]))"
)
_DERIVED_COORDINATE = re.compile(rf",\s*(?=(?:{_DERIVED_WINDOW.pattern})\s*(?:과|와|이랑|랑|및))")
_PRODUCER_CONNECTIVE = re.compile(r"(?:을|를)?\s+[가-힣]+(?:아서|어서|해서|아|어|해|고)\s*[,，]?\s*")
_FRAGMENT_PARTICLES = re.compile(r"[\s,]*(?:(?:의|가|이|을|를|은|는|와|과|랑|에서|에도)[\s,]*)?")
_OUTPUT_CONJUNCTION = re.compile(r"(?:이랑|랑|와|과|및|하고)(?=\s|$)")
_PERIOD_PARTITION = re.compile(r"\s*(?:(?:구간|기간|시간대)\s*)?(?:으)?로\s+나(?:눠(?:서)?|누어(?:서)?|누고)(?=\s|[,.?!]|$)")
_NOMINAL_ADJUNCT = re.compile(r"\s+[^\W\d_]+\s*")
_TEMPORAL_MODIFIER = re.compile(r"\s*(?:지금|현재)\s+")
_STATE_INTERROGATIVE = re.compile(r"\s+[가-힣]*(?:아|어|여|해|돼|되어|려|혀)\s+있(?:나요|습니까|어요|니|는가|는지요)\s*[?.。]?\s*")
_ORDINAL_NUMBERS = {"첫": 1, "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5}
_LOCAL_ORDINAL = re.compile(
    r"(?<![\w-])(?:(?P<number>첫|한|두|세|네|다섯|[1-9][0-9]*)\s*번\s*째|앞의\s*것)"
    r"(?=\s|[.,;!?。]|$|(?:것|요구|조회|값|결과|부터|까지|에서|으로|만|와|과|을|를|은|는|이|가|의)(?![가-힣]))"
)
_OPERAND_LIMIT = 4


def _active(text: TextAnalysis) -> tuple[Mention, ...]:
    return tuple(sorted((
        mention for mention in text.mentions
        if not any(
            item.reason in _SKIPPED and (mention.id in item.mentions or item.span.covers(mention.span))
            for item in text.non_requests
        )
    ), key=lambda mention: mention.span))


def _target_key(mention: Mention) -> tuple[str, str]:
    term = mention.payload
    assert isinstance(term, TargetTerm)
    return term.target_type, term.value.casefold() if term.value is not None else term.kind.value


def _distinct_targets(mentions: tuple[Mention, ...]) -> tuple[Mention, ...]:
    by_value: dict[tuple[str, str], Mention] = {}
    for mention in mentions:
        if isinstance(mention.payload, TargetTerm):
            by_value.setdefault(_target_key(mention), mention)
    return tuple(by_value.values())


def _operand_targets(local: tuple[Mention, ...], prior: tuple[Mention, ...]) -> tuple[Mention, ...]:
    resolved: list[Mention] = []
    for mention in local:
        term = mention.payload
        if not isinstance(term, TargetTerm):
            continue
        if term.kind != TargetKind.ANAPHOR:
            resolved.append(mention)
            continue
        earlier = _distinct_targets(tuple(
            item for item in (*prior, *local)
            if item.span.end <= mention.span.start and isinstance(item.payload, TargetTerm)
            and item.payload.kind == TargetKind.EXPLICIT and item.payload.target_type == term.target_type
        ))
        if len(earlier) != (term.count or 1):
            return ()
        resolved.extend(earlier)
    return _distinct_targets(tuple(resolved))


def _group_targets(text: TextAnalysis, start: int, end: int, mentions: tuple[Mention, ...]) -> tuple[Mention, ...]:
    reference = _TARGET_GROUP.search(text.question, start, end)
    if reference is None:
        return ()
    explicit = tuple(item for item in mentions if item.span.end <= reference.start()
                     and isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT)
    if not explicit:
        return ()
    group = _distinct_targets(tuple(item for item in explicit if item.clause == explicit[-1].clause))
    number = reference["count"]
    count = int(number) if number.isascii() else _ORDINAL_NUMBERS[number]
    return group if len(group) == count else ()


@dataclass(frozen=True)
class _Scope:
    mentions: tuple[Mention, ...]
    targets: tuple[Mention, ...]
    windows: tuple[tuple[Mention, ...], ...]


def _windows(mentions: tuple[Mention, ...]) -> tuple[tuple[Mention, ...], ...]:
    windows: list[tuple[Mention, ...]] = []
    opening: Mention | None = None
    for mention in mentions:
        term = mention.payload
        if isinstance(term, PeriodTerm):
            if term.edge == PeriodEdge.POINT:
                continue
            start, end = term.edge == PeriodEdge.FROM, term.edge == PeriodEdge.TO
        elif isinstance(term, ValueTerm) and term.edge != ValueEdge.NONE:
            start, end = term.edge == ValueEdge.FROM, term.edge == ValueEdge.TO
        else:
            continue
        if opening is not None:
            windows.append((opening, mention) if end else (opening,))
            opening = None
            if end:
                continue
        if start:
            opening = mention
        else:
            windows.append((mention,))
    if opening is not None:
        windows.append((opening,))
    return tuple(windows)


def _intent_names(mentions: tuple[Mention, ...]) -> set[str]:
    intents = tuple((item.span, item.payload.intents) for item in mentions if isinstance(item.payload, IntentTerm))
    names = {name for _, alternatives in intents for name in alternatives}
    for item in mentions:
        if not isinstance(item.payload, OutputTerm) or item.payload.state != OutputState.POSITIVE:
            continue
        # 등록 의도 구절 안의 수식어가 다른 의도의 산출물 용어와 겹칠 수 있습니다.
        covering = {name for span, alternatives in intents if span.covers(item.span) for name in alternatives}
        names.update(name for name, _ in item.payload.outputs if not covering or name in covering)
    return names


def _fragment(clause: Clause, mentions: tuple[Mention, ...], question: str) -> bool:
    if not mentions or any(item.type not in {
        MentionType.TARGET, MentionType.PERIOD, MentionType.INTENT, MentionType.OUTPUT,
    } for item in mentions):
        return False
    position = clause.span.start
    for item in mentions:
        if not _FRAGMENT_PARTICLES.fullmatch(question[position:item.span.start]):
            return False
        position = max(position, item.span.end)
    return _FRAGMENT_PARTICLES.fullmatch(question[position:clause.span.end]) is not None


def _coordinated_fragments(clause: Clause, previous: tuple[Clause, ...], mentions: tuple[Mention, ...],
                           question: str) -> tuple[Mention, ...]:
    fragments: list[tuple[Mention, ...]] = []
    boundary = clause.span.start
    for preceding in sorted(previous, key=lambda item: item.span, reverse=True):
        if re.fullmatch(r"\s*,\s*", question[preceding.span.end:boundary]) is None:
            break
        terms = tuple(item for item in mentions if item.clause == preceding.id)
        if not _fragment(preceding, terms, question):
            break
        fragments.append(terms)
        boundary = preceding.span.start
    return tuple(item for terms in reversed(fragments) for item in terms)


def _coordinate_reference(question: str, start: int, end: int, mentions: tuple[Mention, ...]) -> bool:
    phrase = question[start:end]
    if _COORDINATE.match(phrase):
        return True
    prefix = _OUTPUT_REFERENCE.match(phrase)
    if prefix is None:
        return False
    noun = start + prefix.end()
    return any(
        start <= item.span.start <= noun < item.span.end <= end and (
            isinstance(item.payload, IntentTerm)
            or (isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE)
        )
        for item in mentions
    )


def _consumer_start(terms: tuple[Mention, ...], question: str, start: int, stop: int) -> int:
    before_operation = tuple(item for item in terms if start <= item.span.start and item.span.end <= stop)
    producer: Mention | None = None
    for item in before_operation:
        term = item.payload
        if not isinstance(term, ValueTerm):
            continue
        if term.edge == ValueEdge.NONE and term.selector is not None and not term.anaphor:
            producer = item
        if producer is None or not term.anaphor or term.edge not in {ValueEdge.FROM, ValueEdge.BETWEEN}:
            continue
        if not _PRODUCER_CONNECTIVE.fullmatch(question[producer.span.end:item.span.start]):
            continue
        following = _distinct_targets(tuple(target for target in before_operation if item.span.end <= target.span.start))
        if len(following) >= 2:
            return item.span.start
    return start


def _scope(x: Mention, text: TextAnalysis, active: tuple[Mention, ...]) -> _Scope:
    clause = text.clause(x.clause)
    prior_clauses = tuple(item for item in text.clauses if item.span.end <= clause.span.start)
    previous = max(prior_clauses, key=lambda item: item.span.end, default=None)
    siblings = tuple(item for item in active if item.clause == x.clause)
    previous_x = max((item.span.end for item in siblings
                      if item.type == MentionType.OPERATION and item.span.end <= x.span.start),
                     default=clause.span.start)
    derived_join = _DERIVED_COORDINATE.search(text.question, previous_x, x.span.start)
    local_start = derived_join.end() if derived_join is not None else previous_x
    local_start = _consumer_start(siblings, text.question, local_start, x.span.start)
    next_x = min((item.span.start for item in siblings
                  if item.type == MentionType.OPERATION and item.span.start >= x.span.end),
                 default=clause.span.end)
    # 이어지는 연산의 대상·산출물이 현재 연산의 근거에 섞이지 않도록 연결 어미에서 끊습니다.
    connector = re.search(r"(?:,|고\s+|며\s+|다음\s+)", text.question[x.span.end:next_x])
    if next_x < clause.span.end and connector:
        next_x = x.span.end + connector.start()
    if _OUTPUT_CONJUNCTION.match(text.question, x.span.end):
        next_x = x.span.end
    local = tuple(item for item in siblings if local_start <= item.span.start < next_x)
    earlier = tuple(item for item in active if item.span.end <= local_start)
    nearby = tuple(item for item in earlier if item.clause == x.clause or
                   (previous is not None and item.clause == previous.id))
    phrase = text.question[local_start:x.span.start].lstrip(" ,")
    if local_start == clause.span.start:
        local = (*_coordinated_fragments(clause, prior_clauses, earlier, text.question), *local)
    outputs = tuple(item.span for item in local
                    if isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE)
    local = tuple(item for item in local if not isinstance(item.payload, TargetTerm) or not any(
        span.start < item.span.start < span.end and (
            item.span.end <= span.end or _NOMINAL_PARTICLE.fullmatch(text.question[span.end:item.span.end])
        ) for span in outputs
    ))
    refers_to_window = _DERIVED_WINDOW.match(phrase) is not None
    same_role = (isinstance(x.payload, OperationTerm) and x.payload.role_marker is not None and _SAME_ROLE.search(
        text.question[clause.span.start:x.payload.role_marker.start]
    ) is not None)
    coordinated = refers_to_window or same_role or _coordinate_reference(
        text.question, clause.span.start, x.span.start, siblings,
    ) or any(
        isinstance(item.payload, DistributiveTerm) and item.payload.kind == DistributiveKind.EACH for item in local
    )
    targets = _operand_targets(local, earlier)
    target_mentions = tuple(item for item in local if item.type == MentionType.TARGET)
    if not target_mentions:
        targets = _group_targets(text, local_start, x.span.start, active)
        if not targets and coordinated:
            targets = _operand_targets(nearby, earlier)
    if not _intent_names(local) and coordinated:
        local = (*tuple(item for item in nearby if item.type in {MentionType.INTENT, MentionType.OUTPUT}), *local)
    windows = _windows(local)
    if len(windows) >= 3 and len(windows[0]) == len(windows[1]) == 1:
        source_window, = windows[0]
        boundary, = windows[1]
        term = boundary.payload
        if (isinstance(source_window.payload, PeriodTerm) and isinstance(term, ValueTerm)
                and term.anaphor and term.edge == ValueEdge.BETWEEN and term.offset_status == OffsetStatus.MINUTES):
            values = tuple(item for item in local if isinstance(item.payload, ValueTerm)
                           and item.clause == source_window.clause == boundary.clause
                           and item.payload.edge == ValueEdge.NONE and not item.payload.anaphor
                           and item.payload.selector is not None
                           and source_window.span.end <= item.span.start < item.span.end <= boundary.span.start
                           and not text.question[item.span.end:boundary.span.start].strip())
            if len(values) == 1 and isinstance(value_term := values[0].payload, ValueTerm):
                # 기준값이 관측되는 기간은 해당 값에서 시작하는 피연산자의 기간과 다릅니다.
                windows = windows[1:]
                local = tuple(item for item in local if not (
                    isinstance(item.payload, OutputTerm) and values[0].span.covers(item.span)
                    and set(item.payload.outputs) <= set(value_term.outputs)
                ))
    previous_windows = _windows(nearby)
    if not windows and coordinated:
        windows = previous_windows
    if len(windows) == 1 and refers_to_window:
        derived = tuple(window for window in previous_windows
                        if any(item.type == MentionType.VALUE for item in window))
        if len(derived) == 1:
            windows = (*derived, *windows)
    if not windows and targets and any(item.clause != x.clause for item in targets):
        if len(previous_windows) == 1:
            windows = previous_windows
    if (not targets and len(target_mentions) == 1 and len(windows) >= 2
            and isinstance(target := target_mentions[0].payload, TargetTerm)
            and target.kind == TargetKind.ANAPHOR and target.count in (None, 1)
            and target_mentions[0].span.end <= windows[0][0].span.start):
        # 기간별 피연산자의 공통 대상은 승인 참조를 확인할 때까지 언급으로 보존합니다.
        targets = target_mentions
    return _Scope(local, targets, windows)


def _period_anchor(window: tuple[Mention, ...]) -> Span:
    return Span(window[0].span.start, window[-1].span.end)


def _roles(term: OperationTerm, positions: tuple[Span, ...], x: Mention, text: TextAnalysis) -> tuple[OperandRole, ...]:
    if term.kind != OperationKind.DIFFERENCE:
        return (OperandRole.VALUE,) * len(positions)
    if len(positions) != 2:
        return ()
    first, second = positions
    marker = term.role_marker
    clause = text.clause(x.clause)
    if marker is None:
        subtract = _SUBTRACTION.search(text.question, second.end, clause.span.end)
        if subtract is None:
            return ()
        left = _SUBTRACTION_PARTICLE.search(text.question, first.end, second.start)
        right = _SUBTRACTION_PARTICLE.search(text.question, second.end, subtract.start())
        if left is None or right is None or (left[1] == "에서") == (right[1] == "에서"):
            return ()
        baseline = 1 if left[1] == "에서" else 0
    else:
        if second.end <= clause.span.start and _SAME_ROLE.search(text.question[clause.span.start:marker.start]):
            earlier = tuple(item.payload.role_marker for item in text.of_type(MentionType.OPERATION)
                            if item.span.end <= clause.span.start and isinstance(item.payload, OperationTerm)
                            and item.payload.role_marker is not None
                            and first.start <= item.payload.role_marker.start
                            and item.payload.role_marker.end <= item.span.start)
            if len(set(earlier)) != 1:
                return ()
            marker = earlier[0]
        before = tuple(index for index, span in enumerate(positions) if span.end <= marker.start)
        if not before:
            return ()
        baseline = max(before, key=lambda index: positions[index].end)
    return tuple(OperandRole.BASELINE if index == baseline else OperandRole.COMPARAND for index in range(2))


def build_operations(text: TextAnalysis, registration: WorkflowRegistration) -> tuple[OperationDraft, ...]:
    """6.4의 1~3·5. X 언급마다 범위·피연산자·역할을 정합니다. 등록 연산이 아니면 만들지 않습니다."""
    active = _active(text)
    result: list[OperationDraft] = []
    for mention in active:
        term = mention.payload
        if not isinstance(term, OperationTerm) or any(
            item.reason == NonRequestReason.BACKGROUND and item.span.covers(mention.span)
            for item in text.non_requests
        ):
            continue
        if term.kind == OperationKind.DIFFERENCE and term.role_marker is None and any(
            isinstance(later.payload, OperationTerm) and later.payload.kind == OperationKind.COMPARE
            and later.clause == mention.clause and mention.span.end <= later.span.start
            and _INDIRECT_QUESTION.fullmatch(text.question[mention.span.end:later.span.start])
            for later in active
        ):
            continue
        scope = _scope(mention, text, active)
        types = {item.payload.target_type for item in scope.targets if isinstance(item.payload, TargetTerm)}
        choices = tuple(
            name for name in _intent_names(scope.mentions)
            if (rule := registration.intents.get(name)) is not None and types == {rule.target_type}
            and term.kind in rule.operations
        )
        if term.kind == OperationKind.COMPARE:
            if not choices:
                choices = tuple(name for name, rule in registration.intents.items()
                                if types == {rule.target_type} and term.kind in rule.operations
                                and _display_outputs(rule, mention, text.question))
            elif len(choices) > 1:
                grounded = {name for item in scope.mentions if isinstance(item.payload, IntentTerm)
                            for name in item.payload.intents}
                choices = tuple(name for name in choices if name in grounded or _operation_output(
                    scope, name, term.kind, registration.intents[name], mention, text.question,
                ).status == SlotStatus.FIXED)
        if len(choices) != 1 or not scope.targets:
            continue
        by_period = len(scope.targets) == 1
        positions = (tuple(map(_period_anchor, scope.windows)) if by_period
                     else tuple(item.span for item in scope.targets))
        if len(positions) < 2:
            continue
        roles = _roles(term, positions, mention, text)
        start = min(mention.span.start, positions[0].start, *(item.span.start for item in scope.mentions))
        end = max(mention.span.end, positions[-1].end, *(item.span.end for item in scope.mentions))
        result.append(OperationDraft(
            f"X{len(result) + 1}", mention.id, choices[0], term.kind, mention.clause, Span(start, end),
            () if by_period else tuple(item.id for item in scope.targets),
            tuple(item.id for window in scope.windows for item in window
                  if item.type == MentionType.PERIOD) if by_period else (),
            roles, SlotStatus.FIXED if roles else SlotStatus.HELD, len(positions) > _OPERAND_LIMIT,
        ))
    return tuple(result)


def _display_outputs(rule: IntentRule, trigger: Mention, question: str) -> tuple[str, ...]:
    phrase = trigger.span.text(question)
    return tuple(
        name for name, output in rule.outputs.items() if any(
            re.search(r"\s*".join(map(re.escape, label.split())), phrase, re.I)
            for label in output.display_values.values() if label
        )
    )


def _operation_output(scope: _Scope, intent: str, kind: OperationKind, rule: IntentRule,
                      trigger: Mention, question: str) -> SlotValue[str]:
    mentioned: dict[str, list[str]] = {}
    for item in scope.mentions:
        term = item.payload
        if isinstance(term, OutputTerm) and term.state == OutputState.POSITIVE:
            for owner, name in term.outputs:
                if owner == intent and name in rule.outputs:
                    mentioned.setdefault(name, []).append(item.id)
    values = tuple(item for item in scope.mentions if isinstance(item.payload, ValueTerm)
                   and item.payload.selector is not None and item.payload.edge == ValueEdge.NONE)
    selected = {
        name for item in values if isinstance(item.payload, ValueTerm)
        for owner, name in item.payload.outputs if owner == intent and name in rule.outputs
        and item.payload.selector in rule.outputs[name].selectors
    }
    source_outputs: set[str] = set()
    if selected and kind == OperationKind.COMPARE:
        first_value = min(item.span.start for item in values)
        for name, evidence in mentioned.items():
            if name in selected or rule.outputs[name].cardinality != "multiple":
                continue
            terms = tuple(item for item in scope.mentions if item.id in evidence)
            if all(item.span.end <= first_value for item in terms) and any(
                _SOURCE_PARTICLE.match(question, item.span.end) for item in terms
            ):
                source_outputs.add(name)
    # 별도 O 용어를 등록하지 않은 단일 출력은 그 출력을 요청한 I 언급으로 결속합니다.
    if not mentioned and len(rule.outputs) == 1:
        evidence = [item.id for item in scope.mentions if isinstance(item.payload, IntentTerm)
                    and intent in item.payload.intents]
        mentioned = {name: evidence for name, output in rule.outputs.items() if not output.matches and evidence}
    if not mentioned and kind == OperationKind.COMPARE:
        mentioned = {name: [trigger.id] for name in _display_outputs(rule, trigger, question)}
    eligible = tuple(
        name for name in mentioned
        if name not in source_outputs and (rule.outputs[name].cardinality == "single" or name in selected
            or (kind == OperationKind.COMPARE and rule.outputs[name].kind in {"string", "strings"}))
        and (kind == OperationKind.COMPARE or rule.outputs[name].kind == "integer")
    )
    if len(eligible) == 1:
        (name,) = eligible
        return SlotValue(name, Source.EXPLICIT, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE,
                         tuple(dict.fromkeys(mentioned[name])), None, None)
    candidates = {identifier for ids in mentioned.values() for identifier in ids}
    evidence = tuple(item.id for item in scope.mentions if item.id in candidates)
    return SlotValue(None, Source.NONE, SlotStatus.UNRESOLVED, None, evidence, None, None)


def _target_windows(scope: _Scope, text: TextAnalysis) -> tuple[tuple[Mention, ...], ...]:
    windows: list[tuple[Mention, ...]] = []
    for window in scope.windows:
        term = window[0].payload
        if len(window) == 1 and isinstance(term, PeriodTerm):
            if term.relative_to is not None and any(
                len(prior) == 1 and prior[0].id == term.relative_to and isinstance(base := prior[0].payload, PeriodTerm)
                and term.kind == base.kind == PeriodKind.EXPLICIT
                and term.status == base.status == ParseStatus.VALUE
                and (term.start, term.end) == (base.start, base.end) for prior in windows
            ):
                continue
            if term.kind == PeriodKind.HISTORY and _SAME_TIME.fullmatch(window[0].span.text(text.question)) and len(windows) == 1:
                base = windows[0][0].payload
                if len(windows[0]) == 1 and isinstance(base, PeriodTerm) and base.edge == PeriodEdge.WINDOW:
                    continue
        windows.append(window)
    if not windows:
        return ((),) * len(scope.targets)
    if len(windows) == 1:
        (window,) = windows
        span = _period_anchor(window)
        if span.end <= scope.targets[0].span.start or (
            span.start >= scope.targets[-1].span.end and all(item.type == MentionType.PERIOD for item in window)
        ):
            return (window,) * len(scope.targets)
    preceding = _period_anchor(windows[0]).end <= scope.targets[0].span.start
    groups: list[list[Mention]] = [[] for _ in scope.targets]
    for window in windows:
        span = _period_anchor(window)
        if preceding:
            index = next((i for i, item in enumerate(scope.targets) if span.start < item.span.start),
                         len(scope.targets) - 1)
        else:
            index = max((i for i, item in enumerate(scope.targets) if item.span.start <= span.start), default=0)
        groups[index].extend(window)
    return tuple(tuple(group) for group in groups)


def _operand_period(operation: OperationDraft, index: int, target: Mention, window: tuple[Mention, ...],
                    drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                    registration: WorkflowRegistration) -> PeriodSlots:
    rule = registration.intents[operation.intent]
    # 피연산자마다 귀속된 경계만 P2에 넘기고, 생산 요구와 같은 날의 원래 근거는 유지합니다.
    relevant = window if "period" in rule.fields else ()
    anchors = tuple(item.id for item in relevant if item.type == MentionType.PERIOD)
    clause_id = f"{operation.id}/{index}"
    home = text.clause(operation.clause)
    draft = Draft(clause_id, operation.intent, (target.id, *anchors), clause_id, operation.span, Origin.OPERATION)
    boundary_ids = {item.id for item in relevant if item.type == MentionType.VALUE}
    local_text = replace(
        text, clauses=(*text.clauses, Clause(clause_id, operation.span, home.mood)),
        mentions=tuple(replace(item, clause=clause_id) if item.id in boundary_ids else item for item in text.mentions),
    )
    return resolve_period(draft, drafts, local_text, context, registration, {}).slot


def resolve_operation(operation: OperationDraft, drafts: tuple[Draft, ...], text: TextAnalysis,
                      context: ApprovedContext, registration: WorkflowRegistration) -> Operation:
    """6.4의 6·7. 피연산자마다 대상·기간·산출물 칸을 채운 연산을 만듭니다."""
    trigger = text.mention(operation.mention)
    scope = _scope(trigger, text, _active(text))
    rule = registration.intents[operation.intent]
    output = _operation_output(scope, operation.intent, operation.kind, rule, trigger, text.question)
    if operation.operand_targets:
        targets = tuple(text.mention(identifier) for identifier in operation.operand_targets)
        windows = _target_windows(replace(scope, targets=targets), text)
    else:
        period_ids = set(operation.operand_periods)
        windows = tuple(window for window in scope.windows if all(
            item.id in period_ids for item in window if item.type == MentionType.PERIOD
        ))
        targets = scope.targets * len(windows)
    roles = (None,) * len(targets) if operation.status == SlotStatus.HELD else operation.roles
    operands: list[Operand] = []
    for index, (role, target, window) in enumerate(zip(roles, targets, windows, strict=True), 1):
        target_draft = Draft(f"{operation.id}/{index}/target", operation.intent, (target.id,),
                             target.clause, target.span, Origin.OPERATION)
        slot = resolve_target(target_draft, drafts, text, context, registration, {}).slot
        period = _operand_period(operation, index, target, window, drafts, text, context, registration)
        operands.append(Operand(role, slot, period, output))
    if operation.kind == OperationKind.DIFFERENCE and operation.status == SlotStatus.FIXED:
        operands.sort(key=lambda operand: operand.role != OperandRole.BASELINE)
    return Operation(operation.kind, tuple(operands), operation.status)


def _split_draft(draft: Draft, groups: tuple[tuple[Mention, ...], ...]) -> tuple[Draft, ...]:
    varying = {item.id for group in groups for item in group}
    return tuple(
        replace(draft, id=f"{draft.id}.{index}",
                anchors=tuple(anchor for anchor in draft.anchors
                              if anchor not in varying or anchor in {item.id for item in group}),
                span=(Span(min(item.span.start for item in group), max(item.span.end for item in group))
                      if all(item.clause == draft.clause for item in group) else draft.span))
        for index, group in enumerate(groups, 1)
    )


def _distribution_scope(draft: Draft, drafts: tuple[Draft, ...],
                        active: tuple[Mention, ...]) -> tuple[Mention, ...]:
    scoped = tuple(item for item in active if item.id in draft.anchors or
                   (item.clause == draft.clause and draft.span.covers(item.span)))
    owned = {item.id for item in scoped}
    # 근거 바깥의 표지는 같은 절에서 바로 앞에 있는 요구에 붙습니다.
    trailing = tuple(
        item for item in active if item.type == MentionType.DISTRIBUTIVE and item.clause == draft.clause
        and item.span.start >= draft.span.end and item.id not in owned
        and not any(peer.id != draft.id and peer.clause == draft.clause
                    and peer.span.start <= item.span.start and peer.span.end > draft.span.end for peer in drafts)
    )
    return tuple(sorted((*scoped, *trailing), key=lambda item: item.span))


def _partitioned_periods(draft: Draft, scope: tuple[Mention, ...], question: str) -> tuple[tuple[Mention, ...], ...]:
    periods = tuple(item for item in scope if item.clause == draft.clause and isinstance(item.payload, PeriodTerm)
                    and item.payload.edge == PeriodEdge.WINDOW and draft.span.covers(item.span))
    endings = tuple(index for index, item in enumerate(periods)
                    if _PERIOD_PARTITION.match(question, item.span.end, draft.span.end))
    if len(endings) != 1:
        return ()
    (end,) = endings
    start = end
    while start > 0 and _OUTPUT_CONJUNCTION.fullmatch(
        question[periods[start - 1].span.end:periods[start].span.start].strip()
    ):
        start -= 1
    return tuple((item,) for item in periods[start:end + 1]) if start < end else ()


def _distribution_groups(scope: tuple[Mention, ...], markers: tuple[Mention, ...]) -> tuple[tuple[Mention, ...], ...]:
    periods = tuple(item for item in scope if isinstance(item.payload, PeriodTerm)
                    and item.payload.edge == PeriodEdge.WINDOW)
    if any(isinstance(marker.payload, DistributiveTerm) and marker.payload.kind == DistributiveKind.ENUMERATION
           for marker in markers) and len(periods) > 1:
        return tuple((period,) for period in periods)
    values = tuple(item for item in scope if isinstance(item.payload, ValueTerm)
                   and item.payload.selector is not None and item.payload.edge == ValueEdge.NONE)
    if len(values) > 1 and len(periods) > 1:
        groups = tuple(
            (period, *tuple(item for item in values if period.span.end <= item.span.start < next_period))
            for period, next_period in zip(periods, (*(item.span.start for item in periods[1:]), float("inf")), strict=True)
        )
        if all(len(group) > 1 for group in groups) and sum(len(group) - 1 for group in groups) == len(values):
            signatures = {
                (term.kind, term.edge, term.status, term.start, term.end, term.relative_to)
                for period in periods if isinstance(term := period.payload, PeriodTerm)
            }
            if len(signatures) > 1:
                return groups
    return ()


def _distribution_choice(draft: Draft, answers: Answers) -> Resolution[str]:
    key = f"{draft.id}/distribution"
    if key not in answers:
        point = DecisionPoint(
            key, DecisionType.DISTRIBUTION, draft.id, "각각의 값을 연산에 표시하나요, 설비별로 따로 조회하나요?",
            (Option("OPERAND", "연산에 각 피연산자 값 표시"), Option("SPLIT", "설비별 조회"),
             Option(NONE_OPTION, "해당 없음")), False,
        )
        return Resolution(NONE_OPTION, (point,))
    choice = answers[key]
    if len(choice) != 1 or choice[0] not in {"OPERAND", "SPLIT", NONE_OPTION}:
        raise ValueError(f"{key}의 답이 분배 선택지와 일치하지 않습니다")
    return Resolution(choice[0], ())


def distribute(drafts: tuple[Draft, ...], operations: tuple[OperationDraft, ...], text: TextAnalysis,
               answers: Answers) -> Resolution[tuple[Draft, ...]]:
    """6.4의 4와 6.5의 열거 규칙. 분배·열거 표지로 요구 후보를 나누거나 묶고, 두 가지로 읽히면 판단 지점을 냅니다."""
    active = _active(text)
    result: list[Draft] = []
    points: list[DecisionPoint] = []
    for draft in drafts:
        scope = _distribution_scope(draft, drafts, active)
        partitions = _partitioned_periods(draft, scope, text.question)
        if partitions and draft.origin == Origin.TERM:
            grounds = tuple(item.id for item in scope if item.type in {MentionType.TARGET, MentionType.OUTPUT})
            anchors = tuple(dict.fromkeys((*draft.anchors, *grounds, *(group[0].id for group in partitions))))
            result.extend(_split_draft(replace(draft, anchors=anchors), partitions))
            continue
        markers = tuple(item for item in scope if isinstance(item.payload, DistributiveTerm)
                        and item.payload.kind != DistributiveKind.REGARDLESS)
        if not markers or draft.origin == Origin.OPERATION:
            result.append(draft)
            continue
        targets = _operand_targets(scope, active)
        if not any(item.type == MentionType.TARGET for item in scope):
            targets = _group_targets(text, draft.span.start, draft.span.end, active)
        target_keys = {_target_key(item) for item in targets}
        comparable = tuple(
            (operation, {_target_key(text.mention(identifier)) for identifier in operation.operand_targets})
            for operation in operations if operation.intent == draft.intent and operation.operand_targets
        )
        if any(target_keys == operands and (
            operation.clause == draft.clause or (
                operation.span.overlaps(draft.span)
                and _coordinate_reference(text.question, text.clause(operation.clause).span.start,
                                          text.mention(operation.mention).span.start, active)
            )
        ) for operation, operands in comparable):
            result.append(draft)
            continue
        if len(targets) > 1 and any(operation.clause != draft.clause and target_keys & operands
                                    for operation, operands in comparable):
            choice = _distribution_choice(draft, answers)
            points.extend(choice.points)
            if choice.slot != "SPLIT":
                result.append(draft)
                continue
        groups = _distribution_groups(scope, markers) or (tuple((item,) for item in targets) if len(targets) > 1 else ())
        if not groups:
            result.append(draft)
            continue
        chosen = tuple(item for group in groups for item in group)
        inherited = tuple(item.id for item in (*scope, *chosen)
                          if item.type in {MentionType.PERIOD, MentionType.VALUE} or item in chosen)
        anchors = tuple(dict.fromkeys((*draft.anchors, *inherited, *(marker.id for marker in markers))))
        result.extend(_split_draft(replace(draft, anchors=anchors), groups))
    return Resolution(tuple(result), tuple(points))


def _slot_identity[T](slot: SlotValue[T]) -> tuple[object, ...]:
    unresolved_evidence = slot.evidence if slot.status in {SlotStatus.UNRESOLVED, SlotStatus.INVALID} else ()
    return slot.value, slot.source, slot.status, slot.ref, slot.dependency, unresolved_evidence


def _period_identity(period: PeriodSlots) -> tuple[tuple[object, ...], tuple[object, ...]]:
    return _slot_identity(period.start), _slot_identity(period.end)


def _operands(need: Need) -> tuple[Operand, ...]:
    return need.operation.operands if need.operation is not None else ()


def _referenced_slots(need: Need) -> tuple[SlotValue[str] | SlotValue[datetime] | SlotValue[Selector], ...]:
    return (need.target, need.period.start, need.period.end, *need.selectors, need.resume, *(
        slot for item in _operands(need) for slot in (item.target, item.period.start, item.period.end, item.output)
    ))


def _merge_key(need: Need) -> tuple[object, ...]:
    operation = need.operation
    operation_key = None if operation is None else (
        operation.kind, operation.status, tuple(
            (item.role, _slot_identity(item.target), _period_identity(item.period), _slot_identity(item.output))
            for item in operation.operands
        ), need.span,
    )
    return (need.kind, need.intent, _slot_identity(need.target), _period_identity(need.period),
            tuple(map(_slot_identity, need.selectors)), operation_key, need.conditions, need.independence,
            _slot_identity(need.resume))


def _output_mentions(need: Need, mentions: tuple[Mention, ...]) -> tuple[Mention, ...]:
    outputs = {(need.intent, output.name) for output in need.outputs}
    terms = tuple(item for item in mentions if item.clause == need.clause and isinstance(item.payload, OutputTerm)
                  and item.payload.state == OutputState.POSITIVE and outputs.intersection(item.payload.outputs))
    anchored = tuple(item for item in terms if item.id in need.anchors)
    return anchored or tuple(item for item in terms if need.span.covers(item.span))


def _coordinated_outputs(left: Need, right: Need, mentions: tuple[Mention, ...], question: str) -> bool:
    if left.clause is None or left.clause != right.clause:
        return False
    registered_phrases = tuple(
        item.span for item in mentions if item.clause == left.clause
        and isinstance(item.payload, IntentTerm) and left.intent in item.payload.intents
    )
    for first in _output_mentions(left, mentions):
        for second in _output_mentions(right, mentions):
            before, after = sorted((first.span, second.span))
            if before.end > after.start:
                continue
            for match in _OUTPUT_CONJUNCTION.finditer(question, before.end, after.start):
                # O가 등록 구절의 일부인 경우 접속사 앞뒤의 수식 범위를 I 언급에서 확인합니다.
                tail = question[before.end:match.start()]
                head = question[match.end():after.start]
                tail_licensed = (not tail.strip() or any(
                    span.overlaps(before) and span.end >= before.end + len(tail.rstrip())
                    for span in registered_phrases
                ) or (match.group() in {"이랑", "랑", "와", "과"} and _NOMINAL_ADJUNCT.fullmatch(tail)))
                head_licensed = (not head.strip() or _TEMPORAL_MODIFIER.fullmatch(head) or any(
                    span.overlaps(after) and span.start <= match.end() + len(head) - len(head.lstrip())
                    for span in registered_phrases
                ))
                if tail_licensed and head_licensed:
                    return True
    return False


def _ordered_references(needs: tuple[Need, ...], text: TextAnalysis, mentions: tuple[Mention, ...]) -> set[str]:
    protected: set[str] = set()
    for match in _LOCAL_ORDINAL.finditer(text.question):
        span = Span(*match.span())
        if any(item.span.covers(span) and item.reason in _SKIPPED for item in text.non_requests):
            continue
        if any(item.span.covers(span) and (
            item.type == MentionType.FORMAT
            or isinstance(item.payload, ReferenceTerm) and item.payload.kind == ReferenceKind.ANSWER
        ) for item in mentions):
            continue
        clause = next((item for item in text.clauses if item.span.covers(span)), None)
        if clause is None or not any(
            (need.clause == clause.id or (need.clause is None and need.span.overlaps(clause.span)))
            and need.span.end >= span.end and need.resume.ref is None for need in needs
        ):
            continue
        preceding = tuple(need for need in needs if need.span.end <= span.start)
        number = match["number"]
        if number is None:
            protected.update(item.id for item in preceding[-1:])
        else:
            if number.isascii() and len(number) > len(str(len(preceding))):
                continue
            ordinal = int(number) if number.isascii() else _ORDINAL_NUMBERS[number]
            if ordinal <= len(preceding):
                # 앞 항을 합쳐도 뒤에서 가리키는 순번이 달라집니다.
                protected.update(item.id for item in preceding[:ordinal])
    enumerations = {item.id for item in mentions
                    if isinstance(item.payload, DistributiveTerm) and item.payload.kind == DistributiveKind.ENUMERATION}
    protected.update(need.id for need in needs if enumerations.intersection(need.anchors))
    return protected


def _same_doc_topic(left: Need, right: Need, mentions: tuple[Mention, ...], question: str) -> bool:
    if left.span.text(question).casefold().split() == right.span.text(question).casefold().split():
        return True
    if left.clause is None or left.clause != right.clause or left.span.end > right.span.start:
        return False
    if not _OUTPUT_CONJUNCTION.fullmatch(question[left.span.end:right.span.start].strip()):
        return False
    # 문서 요청 표지가 뒤에만 붙은 등위 논항은 같은 주제 범위를 이룹니다.
    return not any(left.span.covers(item.span) and (
        isinstance(item.payload, DocTerm)
        or (isinstance(item.payload, IntentTerm) and left.intent in item.payload.intents)
    ) for item in mentions) and any(
        item.id in right.anchors and isinstance(item.payload, IntentTerm) and right.intent in item.payload.intents
        for item in mentions
    )


def _doc_repeats_read(need: Need, mentions: tuple[Mention, ...], question: str) -> bool:
    markers = tuple(item for item in mentions if item.clause == need.clause and need.span.covers(item.span)
                    and isinstance(item.payload, DocTerm))
    if len(markers) != 1:
        return False
    (marker,) = markers
    return (marker.payload == DocTerm(DocMarker.HOW) and marker.span.text(question) == "어떻게"
            and any(item.id in need.anchors and item.span.covers(marker.span) for item in mentions)
            and _STATE_INTERROGATIVE.fullmatch(question[marker.span.end:need.span.end]) is not None)


def _can_merge(left: Need, right: Need, protected: set[str], mentions: tuple[Mention, ...], question: str) -> bool:
    if left.id in protected or right.id in protected:
        return False
    if left.kind == right.kind == NeedKind.DOC and not _same_doc_topic(left, right, mentions, question):
        return False
    if any(slot.status == SlotStatus.UNPARSED for item in (left, right)
           for period in (item.period, *(operand.period for operand in _operands(item)))
           for slot in (period.start, period.end)):
        return False
    same_resolved_outputs = (left.kind == right.kind == NeedKind.READ and bool(left.outputs) and bool(right.outputs)
                             and all(output.status in {SlotStatus.FIXED, SlotStatus.CHOSEN}
                                     for output in (*left.outputs, *right.outputs))
                             and {output.name for output in left.outputs} == {output.name for output in right.outputs})
    return _merge_key(left) == _merge_key(right) and (
        left.outputs == right.outputs or same_resolved_outputs or _coordinated_outputs(left, right, mentions, question)
    )


def _renumber(need: Need, identifiers: dict[str, str]) -> Need:
    def slot[T](value: SlotValue[T]) -> SlotValue[T]:
        dep = value.dependency
        return value if dep is None else replace(value, dependency=replace(dep, producer=identifiers[dep.producer]))

    def period(value: PeriodSlots) -> PeriodSlots:
        return PeriodSlots(slot(value.start), slot(value.end))

    operation = need.operation
    if operation is not None:
        operation = replace(operation, operands=tuple(
            replace(item, target=slot(item.target), period=period(item.period), output=slot(item.output))
            for item in operation.operands
        ))
    return replace(
        need, id=identifiers[need.id], target=slot(need.target), period=period(need.period),
        selectors=tuple(map(slot, need.selectors)),
        resume=slot(need.resume), operation=operation,
        conditions=tuple(
            replace(item, producer=identifiers[item.producer]) if item.producer is not None else item
            for item in need.conditions
        ),
    )


def merge_needs(needs: tuple[Need, ...], text: TextAnalysis) -> tuple[Need, ...]:
    """6.10. 모든 칸과 출처가 같은 요구만 합치고 생산·소비·조건·피연산자 참조를 다시 붙입니다."""
    ordered = tuple(sorted(needs, key=lambda item: item.span.start))
    mentions = _active(text)
    references: dict[str, set[str]] = {}
    for need in needs:
        for slot in _referenced_slots(need):
            dependency = slot.dependency
            if dependency is not None:
                references.setdefault(dependency.producer, set()).update(slot.evidence)
        for condition in need.conditions:
            if condition.producer is not None:
                references.setdefault(condition.producer, set())
    referenced = set(references)
    protected = referenced | _ordered_references(ordered, text, mentions)
    targets = {item.id: item.span for item in mentions if isinstance(item.payload, TargetTerm)
               and item.payload.kind == TargetKind.EXPLICIT}
    read_scopes = {(need.clause, need.span) for need in ordered if need.kind == NeedKind.READ
                   and need.target.source == Source.EXPLICIT and need.target.value is not None
                   and any(identifier in targets and need.span.covers(targets[identifier])
                           for identifier in need.target.evidence)}
    boundary_evidence = {item.id for item in mentions
                         if isinstance(item.payload, ValueTerm) and item.payload.edge != ValueEdge.NONE}
    boundary_evidence.intersection_update(identifier for evidence in references.values() for identifier in evidence)
    merged: list[Need] = []
    original_ids: dict[str, str] = {}
    for need in ordered:
        # 동일 범위의 구체적 조회가 이미 상태 의문을 처리합니다.
        if (need.kind == NeedKind.DOC and need.id not in protected and (need.clause, need.span) in read_scopes
                and _doc_repeats_read(need, mentions, text.question)):
            continue
        if (need.independence == Independence.INDEPENDENT and need.anchors
                and set(need.anchors) <= boundary_evidence):
            if need.id not in protected:
                continue
            need = replace(need, independence=Independence.OPERAND_ONLY)
        index = next((i for i, item in enumerate(merged)
                      if _can_merge(item, need, protected, mentions, text.question)), None)
        if index is None:
            original_ids[need.id] = f"n{len(merged) + 1}"
            merged.append(need)
            continue
        first = merged[index]
        original_ids[need.id] = original_ids[first.id]
        outputs = tuple(dict.fromkeys((*first.outputs, *need.outputs)))
        if first.kind == NeedKind.READ and all(output.status in {SlotStatus.FIXED, SlotStatus.CHOSEN}
                                               for output in outputs):
            # 같은 산출물의 서버 확정 근거를 모델 선택보다 우선 보존합니다.
            by_name = {}
            for output in outputs:
                previous = by_name.get(output.name)
                if previous is None or (previous.status == SlotStatus.CHOSEN and output.status == SlotStatus.FIXED):
                    by_name[output.name] = output
            outputs = tuple(by_name.values())
        merged[index] = replace(
            first, span=Span(first.span.start, max(first.span.end, need.span.end)),
            anchors=tuple(dict.fromkeys((*first.anchors, *need.anchors))),
            outputs=outputs,
        )
    return tuple(_renumber(need, original_ids) for need in merged)


def apply_overflow(needs: tuple[Need, ...], limit: int) -> tuple[tuple[Need, ...], Span | None]:
    """6.10. 독립 요구 수가 상한을 넘으면 요구를 비우고 첫 초과 요구의 위치를 돌려줍니다."""
    independent = tuple(
        need for need in needs if need.independence == Independence.INDEPENDENT and (
            need.kind in {NeedKind.READ, NeedKind.OPERATION, NeedKind.DOC}
            or (need.kind == NeedKind.CLARIFY and (
                need.operation is not None or need.outputs or any(
                    slot.evidence for slot in (need.target, need.period.start, need.period.end)
                )
            ))
        )
    )
    if limit < 0:
        raise ValueError("독립 요구 상한은 음수가 될 수 없습니다")
    if len(independent) > limit:
        return (), independent[limit].span
    return needs, None
