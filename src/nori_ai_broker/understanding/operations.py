"""등록된 계산의 피연산자와 역할을 정합니다."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from ..registration import IntentRule, WorkflowRegistration
from .slot_period import resolve_period
from .slot_refs import default_target, resolve_target
from .mentions import called_as
from .types import (
    ApprovedContext, Clause, DecidedBy, DistributiveKind, DistributiveTerm, Draft, IntentTerm, Mention, MentionType, NonRequestReason, OffsetStatus, Operand,
    OperandRole, Operation, OperationKind, OperationTerm, Origin, OutputState, OutputTerm, ParseStatus, PeriodEdge,
    PeriodKind, PeriodSlots, PeriodTerm, SlotStatus, SlotValue, Source, Span, TargetKind, TargetTerm, TextAnalysis,
    ValueEdge, ValueTerm,
)


@dataclass(frozen=True)
class Scope:
    """계산 하나가 쓰는 언급과 피연산자 후보입니다."""

    mentions: tuple[Mention, ...]
    targets: tuple[Mention, ...]
    windows: tuple[tuple[Mention, ...], ...]


@dataclass(frozen=True)
class OperationDraft:
    id: str            # "X1"부터 등장 순
    trigger: Mention | None  # 계산을 요청한 X 언급. 원문의 등록 낱말로 찾지 못했으면 None
    scope: Scope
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
_ORDINAL_NUMBERS = {"첫": 1, "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5}
_OPERAND_LIMIT = 4


def usable_mentions(text: TextAnalysis) -> tuple[Mention, ...]:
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
    return called_as(term.target_type), term.value.casefold() if term.value is not None else term.kind.value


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


def _scope(x: Mention, text: TextAnalysis, active: tuple[Mention, ...]) -> Scope:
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
    target_mentions = _distinct_targets(local)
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
    return Scope(local, targets, windows)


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
    active = usable_mentions(text)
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
        types = {called_as(item.payload.target_type) for item in scope.targets if isinstance(item.payload, TargetTerm)}
        choices = tuple(
            name for name in _intent_names(scope.mentions)
            if (rule := registration.intents.get(name)) is not None and rule.target_type is not None and types == {called_as(rule.target_type)}
            and term.kind in rule.operations
        )
        if term.kind == OperationKind.COMPARE:
            if not choices:
                choices = tuple(name for name, rule in registration.intents.items()
                                if rule.target_type is not None and types == {called_as(rule.target_type)} and term.kind in rule.operations
                                and _display_outputs(rule, mention.span.text(text.question)))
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
            f"X{len(result) + 1}", mention, scope, choices[0], term.kind, mention.clause, Span(start, end),
            () if by_period else tuple(item.id for item in scope.targets),
            tuple(item.id for window in scope.windows for item in window
                  if item.type == MentionType.PERIOD) if by_period else (),
            roles, SlotStatus.FIXED if roles else SlotStatus.HELD, len(positions) > _OPERAND_LIMIT,
        ))
    return tuple(result)


def requested_operation(kind: OperationKind, draft: Draft, targets: tuple[Mention, ...], windows: tuple[Mention, ...],
                        text: TextAnalysis) -> OperationDraft | None:
    """모델이 읽은 대상과 기간으로 계산을 구성합니다. 계산을 요청하는 말투를 서버가 알아보지 못했을 때 씁니다.

    targets가 비어 있으면 의도의 기본 대상을 기간마다 계산합니다.
    """
    by_period = len(targets) < 2
    positions = tuple(item.span for item in (windows if by_period else targets))
    if len(positions) < 2:
        return None
    active = usable_mentions(text)
    local = tuple(item for item in active if draft.span.covers(item.span))
    if draft.intent not in _intent_names(local):
        # "합계도 알려 줘"처럼 앞 구절의 값을 받는 계산은 앞에 적힌 산출물을 씁니다.
        local = active
    trigger = next((item for item in local if isinstance(item.payload, OperationTerm) and item.payload.kind == kind), None)
    roles = _roles(trigger.payload, positions, trigger, text) if (
        trigger is not None and isinstance(trigger.payload, OperationTerm)
    ) else () if kind == OperationKind.DIFFERENCE else (OperandRole.VALUE,) * len(positions)
    return OperationDraft(
        draft.id, trigger, Scope(local, targets, tuple((item,) for item in windows)), draft.intent, kind, draft.clause, draft.span,
        () if by_period else tuple(item.id for item in targets), tuple(item.id for item in windows) if by_period else (),
        roles, SlotStatus.FIXED if roles else SlotStatus.HELD, len(positions) > _OPERAND_LIMIT,
    )


def _display_outputs(rule: IntentRule, phrase: str) -> tuple[str, ...]:
    return tuple(
        name for name, output in rule.outputs.items() if any(
            re.search(r"\s*".join(map(re.escape, label.split())), phrase, re.I)
            for label in output.display_values.values() if label
        )
    )


def _operation_output(scope: Scope, intent: str, kind: OperationKind, rule: IntentRule,
                      trigger: Mention | None, question: str) -> SlotValue[str]:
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
    if not mentioned and kind == OperationKind.COMPARE and trigger is not None:
        mentioned = {name: [trigger.id] for name in _display_outputs(rule, trigger.span.text(question))}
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


def _target_windows(scope: Scope, text: TextAnalysis) -> tuple[tuple[Mention, ...], ...]:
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


def _operand_period(operation: OperationDraft, index: int, target: Mention | None, window: tuple[Mention, ...],
                    drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
                    registration: WorkflowRegistration) -> PeriodSlots:
    rule = registration.intents[operation.intent]
    # 피연산자마다 귀속된 경계만 P2에 넘기고, 생산 요구와 같은 날의 원래 근거는 유지합니다.
    relevant = window if "period" in rule.fields else ()
    anchors = tuple(item.id for item in relevant if item.type == MentionType.PERIOD)
    clause_id = f"{operation.id}/{index}"
    home = text.clause(operation.clause)
    draft = Draft(clause_id, operation.intent, (*((target.id,) if target else ()), *anchors), clause_id, operation.span,
                  Origin.OPERATION)
    boundary_ids = {item.id for item in relevant if item.type == MentionType.VALUE}
    local_text = replace(
        text, clauses=(*text.clauses, Clause(clause_id, operation.span, home.mood)),
        mentions=tuple(replace(item, clause=clause_id) if item.id in boundary_ids else item for item in text.mentions),
    )
    return resolve_period(draft, drafts, local_text, context, registration)


def resolve_operation(operation: OperationDraft, drafts: tuple[Draft, ...], text: TextAnalysis,
                      context: ApprovedContext, registration: WorkflowRegistration) -> Operation:
    """6.4의 6·7. 피연산자마다 대상·기간·산출물 칸을 채운 연산을 만듭니다."""
    scope = operation.scope
    rule = registration.intents[operation.intent]
    output = _operation_output(scope, operation.intent, operation.kind, rule, operation.trigger, text.question)
    targets: tuple[Mention | None, ...]
    if operation.operand_targets:
        named = tuple(text.mention(identifier) for identifier in operation.operand_targets)
        targets, windows = named, _target_windows(replace(scope, targets=named), text)
    else:
        period_ids = set(operation.operand_periods)
        windows = tuple(window for window in scope.windows if all(
            item.id in period_ids for item in window if item.type == MentionType.PERIOD
        ))
        targets = (scope.targets or (None,)) * len(windows)
    roles = (None,) * len(targets) if operation.status == SlotStatus.HELD else operation.roles
    operands: list[Operand] = []
    for index, (role, target, window) in enumerate(zip(roles, targets, windows, strict=True), 1):
        if target is None:
            slot = default_target(rule)
        else:
            target_draft = Draft(f"{operation.id}/{index}/target", operation.intent, (target.id,),
                                 target.clause, target.span, Origin.OPERATION)
            slot = resolve_target(target_draft, drafts, text, context, registration)
        period = _operand_period(operation, index, target, window, drafts, text, context, registration)
        operands.append(Operand(role, slot, period, output))
    if operation.kind == OperationKind.DIFFERENCE and operation.status == SlotStatus.FIXED:
        operands.sort(key=lambda operand: operand.role != OperandRole.BASELINE)
    return Operation(operation.kind, tuple(operands), operation.status)
