"""요구 그래프를 실행 단계의 계획 구조로 바꿉니다(analysis-v5.md 4.3).

출력은 HEAD 376f95a의 planning.build_requirements 반환 구조와 같으며 execution.gather_requirements가 소비합니다.
선행값 결속의 이동은 원문 구간(offsetSpan) 대신 부호 있는 정수 분(offsetMinutes)으로 냅니다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from ..model_contract import fingerprint
from ..references import _canonical_time
from ..registration import IntentRule, WorkflowRegistration
from ..wire import EPOCH
from .types import (
    Dependency, JsonValue, Need, NeedKind, OperandRole, PeriodSlots, RefTag, RequirementGraph, Selector,
    SlotStatus, SlotValue, Source, Span, TextAnalysis,
)


type References = dict[str, dict[str, JsonValue]]
type Inputs = tuple[SlotValue[str], PeriodSlots, str | None, OperandRole | None]

_RESOLVED = frozenset({SlotStatus.FIXED, SlotStatus.CHOSEN})
_HELD = frozenset({SlotStatus.INVALID, SlotStatus.HELD})
_CONTEXT = frozenset({Source.REQUEST, Source.HISTORY})
_SPECIAL_ERRORS: dict[str, str | None] = {
    NeedKind.GENERAL_HELP: None, NeedKind.UNSUPPORTED: "UNSUPPORTED",
    NeedKind.CLARIFY: "PLAN_INVALID", NeedKind.OUT_OF_SCOPE: "OUT_OF_SCOPE",
}


def _span(span: Span) -> dict[str, JsonValue]:
    return {"start": span.start, "end": span.end}


def _reference[T](slot: SlotValue[T], references: References, tag: RefTag) -> dict[str, JsonValue] | None:
    if slot.status not in _RESOLVED or slot.ref is None or slot.source not in _CONTEXT:
        return None
    row = references.get(slot.ref)
    if row is None or row.get("kind") != slot.source:
        return None
    stored_tag = row.get("tag")
    if stored_tag == tag:
        return row
    if slot.source == Source.HISTORY and stored_tag == RefTag.RESUME and tag in {RefTag.TARGET, RefTag.PERIOD}:
        return row
    return None


def _dependency[T](slot: SlotValue[T]) -> Dependency | None:
    if slot.status in _RESOLVED and slot.source == Source.DEPENDENCY:
        if slot.dependency is None:
            raise ValueError("확정된 선행값 칸에 결속이 없습니다")
        return slot.dependency
    return None


def _binding(producer: int, output: str, selector: Selector, offset_minutes: int) -> dict[str, JsonValue]:
    return {"producerNeed": producer, "output": output, "selector": selector.value, "offsetMinutes": offset_minutes}


def _target(slot: SlotValue[str], references: References, positions: dict[str, int], target_type: str | None,
            blocked: dict[str, list[str]], blocked_unknown: dict[str, list[str]]) -> tuple[JsonValue, str | None]:
    if slot.status == SlotStatus.UNRESOLVED:
        return None, "RESOURCE_NOT_FOUND"
    if slot.status not in _RESOLVED:
        return None, None
    dependency = _dependency(slot)
    if dependency is not None:
        return {"kind": "DEPENDENCY", "span": None, "ref": _binding(
            positions[dependency.producer], dependency.output, dependency.selector, dependency.offset_minutes,
        )}, None
    if slot.source in _CONTEXT:
        row = _reference(slot, references, RefTag.TARGET)
        value = None
        if row is not None and target_type is not None:
            if row.get("tag") == RefTag.RESUME:
                value = row.get("target")
            elif row.get("type") == target_type:
                value = row.get("value")
        return (value, None) if isinstance(value, str) else (None, "RESOURCE_NOT_FOUND")
    if slot.source != Source.EXPLICIT or slot.value is None or target_type is None:
        raise ValueError("확정된 대상 칸에 식별자나 대상 유형이 없습니다")
    marker = fingerprint(slot.value)
    if marker in blocked.get(target_type, []):
        return None, "DENIED"
    if marker in blocked_unknown.get(target_type, []):
        return None, "PERMISSION_UNAVAILABLE"
    return slot.value, None


def _edge(slot: SlotValue[datetime], references: References, positions: dict[str, int],
          edge_index: int) -> str | dict[str, JsonValue] | None:
    if slot.status not in _RESOLVED:
        return None
    dependency = _dependency(slot)
    if dependency is not None:
        return {"kind": "DEPENDENCY", "binding": _binding(
            positions[dependency.producer], dependency.output, dependency.selector, dependency.offset_minutes,
        )}
    if slot.source in _CONTEXT:
        row = _reference(slot, references, RefTag.PERIOD)
        values = row.get("period" if row.get("tag") == RefTag.RESUME else "value") if row is not None else None
        if isinstance(values, list) and len(values) == 2 and isinstance(value := values[edge_index], str):
            return value
        return None
    if slot.source != Source.EXPLICIT or slot.value is None:
        raise ValueError("확정된 기간 경계에 시각이 없습니다")
    delta = slot.value - EPOCH
    return _canonical_time((delta.days * 86_400 + delta.seconds, delta.microseconds * 1_000))


def _period(slots: PeriodSlots, references: References, positions: dict[str, int],
            max_minutes: int) -> tuple[JsonValue, str | None]:
    statuses = {slots.start.status, slots.end.status}
    if statuses == {SlotStatus.INVALID} and slots.start.source == slots.end.source == Source.EXPLICIT:
        start_time, end_time = slots.start.value, slots.end.value
        # 명시 기간의 상한 초과는 실행기의 기간 확인으로 전달합니다.
        if (start_time is not None and end_time is not None
                and end_time.astimezone(UTC) - start_time.astimezone(UTC) > timedelta(minutes=max_minutes)):
            return None, "TIME_WINDOW_REQUIRED"
    if statuses & _HELD or statuses == {SlotStatus.ABSENT}:
        return None, None
    start = _edge(slots.start, references, positions, 0)
    end = _edge(slots.end, references, positions, 1)
    if start is None or end is None:
        return None, "TIME_WINDOW_REQUIRED"
    if isinstance(start, str) and isinstance(end, str):
        return [start, end], None
    return {"from": start, "to": end}, None


def _option_blocked(rule: IntentRule, options: dict[str, bool]) -> bool:
    return ((rule.tool is not None and options.get("allowTools") is False)
            or (rule.document is not None and options.get("allowKnowledge") is False))


def _requirement(need: Need, index: int, job_id: UUID, positions: dict[str, int], references: References,
                 registration: WorkflowRegistration, blocked: dict[str, list[str]],
                 blocked_unknown: dict[str, list[str]], options: dict[str, bool]) -> dict[str, JsonValue]:
    item: dict[str, JsonValue] = {
        "id": str(uuid5(NAMESPACE_URL, f"{job_id}/need/{index}")), "index": index, "intent": need.intent,
        "span": _span(need.span), "resumeNeedId": need.resume.ref if need.resume.status in _RESOLVED else None,
    }
    # 특수 의도에 남은 칸은 그래프의 판정 근거이며 계획의 업무 입력에서 제외합니다.
    if need.intent in _SPECIAL_ERRORS:
        return item | {"inputs": [], "outputs": [], "missingOutputs": [], "conditions": [],
                       "dependsOn": [], "operation": None, "error": _SPECIAL_ERRORS[need.intent]}

    rule = registration.intents[need.intent]
    operation = need.operation
    input_slots: tuple[Inputs, ...] = (
        tuple((operand.target, operand.period, operand.output.value, operand.role) for operand in operation.operands)
        if operation else ((need.target, need.period, None, None),)
    )
    statuses = {need.target.status, need.resume.status,
                *(slot.status for slot in need.selectors), *(output.status for output in need.outputs)}
    outputs = [output.name for output in need.outputs if output.status in _RESOLVED]
    missing_outputs = [output.name for output in need.outputs if output.status == SlotStatus.UNRESOLVED]
    unresolved_operands: list[str | None] = []
    if operation:
        statuses.update((operation.status, need.period.start.status, need.period.end.status))
        statuses.update(operand.output.status for operand in operation.operands)
        unresolved_operands = [operand.output.value for operand in operation.operands
                               if operand.output.status == SlotStatus.UNRESOLVED]
    if unresolved_operands:
        missing_outputs.extend(name for name in unresolved_operands if name is not None)
        # 현행 소비자가 산출물 확인을 표시하려면 이름 목록이 필요합니다.
        if not missing_outputs:
            missing_outputs.extend(outputs or list(rule.outputs))
        outputs = [name for name in outputs if name not in missing_outputs]
    dependencies: set[int] = set()
    inputs: list[JsonValue] = []
    for target_slot, period_slots, output, role in input_slots:
        statuses.add(target_slot.status)
        for slot in (target_slot, period_slots.start, period_slots.end):
            dependency = _dependency(slot)
            if dependency is not None:
                dependencies.add(positions[dependency.producer])
        target, target_error = _target(target_slot, references, positions, rule.target_type,
                                       blocked, blocked_unknown)
        period, period_error = _period(period_slots, references, positions, rule.max_minutes)
        if period_error is None:
            statuses.update((period_slots.start.status, period_slots.end.status))
        inputs.append({"target": target, "period": period, "error": target_error or period_error,
                       "output": output, "role": role.value if role is not None else None})

    conditions: list[JsonValue] = []
    for condition in need.conditions:
        producer = positions.get(condition.producer) if condition.producer is not None else None
        if producer is not None:
            dependencies.add(producer)
        if (condition.registered and condition.status in _RESOLVED and producer is not None
                and condition.output is not None and condition.equals is not None):
            conditions.append(_binding(producer, condition.output, Selector.ONLY, 0) | {"equals": condition.equals})
        else:
            statuses.add(SlotStatus.HELD)

    item.update({
        "outputs": outputs, "missingOutputs": list(dict.fromkeys(missing_outputs)), "dependsOn": sorted(dependencies),
        "operation": operation.kind.value if operation else None, "inputs": inputs, "conditions": conditions,
    })
    if rule.optional_document and options.get("allowKnowledge") is not False:
        item["optionalDocument"] = rule.optional_document
    if rule.supplemental_tool and registration.max_supplements:
        item["supplementalTool"] = rule.supplemental_tool
    if (statuses & _HELD or unresolved_operands or need.resume.status == SlotStatus.UNRESOLVED
            or _option_blocked(rule, options)):
        item["error"] = "PLAN_INVALID"
    selectors = {slot.value for slot in need.selectors if slot.status == SlotStatus.FIXED and slot.value is not None}
    # 현행 소비자는 표시 선택 하나를 받습니다. 두 극값의 실행 결속은 각 기간 경계에 남깁니다.
    if len(selectors) == 1:
        selector, = selectors
        item["displaySelector"] = selector.value
    return item


def to_plan(graph: RequirementGraph, text: TextAnalysis, registration: WorkflowRegistration,
            references: dict[str, dict[str, JsonValue]], blocked: dict[str, list[str]],
            blocked_unknown: dict[str, list[str]], job_id: UUID, options: dict[str, bool]) -> dict[str, JsonValue]:
    """references는 준비 단계가 저장한 승인 참조(ID → 저장 행)이고, blocked·blocked_unknown은 대상 유형별 차단 식별자 지문입니다."""
    kind = graph.presentation.kind
    presentation = kind.value if kind is not None else None
    if graph.presentation.pure:
        answer = _reference(graph.presentation.answer, references, RefTag.ANSWER)
        return {"requirements": [], "presentation": presentation, "answer": answer,
                "error": None if answer else "PLAN_INVALID"}
    if graph.overflow is not None:
        return {"requirements": [], "presentation": presentation, "answer": None, "error": "PLAN_INVALID", "overflow": True}

    spans = {part.id: part.span for part in (*text.clauses, *text.mentions)}
    omitted = [spans[identifier] for identifier in graph.unanswered]
    ordered = sorted(enumerate([*(need.span for need in graph.needs), *omitted]), key=lambda entry: entry[1].start)
    count = len(graph.needs)
    # 실행기는 정렬된 계획의 위치로 선행 결과를 찾고, index는 원래 그래프에서 참조를 확인할 때 씁니다.
    positions = {graph.needs[index].id: position for position, (index, _) in enumerate(ordered) if index < count}
    requirements: list[JsonValue] = []
    for index, span in ordered:
        if index < count:
            requirements.append(_requirement(graph.needs[index], index, job_id, positions, references,
                                             registration, blocked, blocked_unknown, options))
        else:
            requirements.append({
                "id": str(uuid5(NAMESPACE_URL, f"{job_id}/omitted/{index - count}")), "index": None,
                "intent": "CLARIFY", "span": _span(span), "outputs": [], "missingOutputs": [],
                "inputs": [], "dependsOn": [], "error": "PLAN_INVALID",
            })
    blocked_option = any(
        _option_blocked(rule, options) for need in graph.needs if (rule := registration.intents.get(need.intent)) is not None
    )
    return {"requirements": requirements, "presentation": presentation, "answer": None,
            "error": "PLAN_INVALID" if blocked_option else None, "searchRounds": registration.max_search_rounds}
