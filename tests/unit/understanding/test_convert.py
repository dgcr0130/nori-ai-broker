import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

import pytest
from conftest import workflow

from nori_ai_broker.execution import _execute_need
from nori_ai_broker.model_contract import fingerprint
from nori_ai_broker.understanding.candidates import analyze
from nori_ai_broker.understanding.convert import to_plan
from nori_ai_broker.understanding.decide import decide
from nori_ai_broker.understanding.types import (
    KEEP, ApprovedContext, CandidateVerdict, Clause, ClauseMood, Condition, ContextRef, DecidedBy,
    DecisionType, Dependency, FormatKind, Independence, IntentTerm,
    JsonValue, Mention, MentionType, Need, NeedKind, Operand, OperandRole, Operation,
    OperationKind, OutputSlot, PeriodSlots, PointVerdict, Presentation, RefKind, RefTag,
    RequirementGraph, Selector, SlotStatus, SlotValue, Source, Span, TextAnalysis, Verdict,
)


TC = workflow("tc")
JOB = UUID("448eee92-fc4b-47dc-81ca-5ede888f6c94")
START = datetime(2026, 12, 2, 1, tzinfo=UTC)
END = START + timedelta(hours=2)


def empty[T](status: SlotStatus = SlotStatus.ABSENT) -> SlotValue[T]:
    return SlotValue(None, Source.NONE, status, None, (), None, None)


def fixed[T](value: T, source: Source = Source.EXPLICIT, ref: str | None = None) -> SlotValue[T]:
    return SlotValue(value, source, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (), ref, None)


def window(start: datetime = START, end: datetime = END) -> PeriodSlots:
    return PeriodSlots(fixed(start), fixed(end))


def need(identifier: str, intent: str, span: Span, *outputs: str, target: str | None = None,
         period: PeriodSlots | None = None, kind: NeedKind = NeedKind.READ) -> Need:
    return Need(identifier, kind, intent, DecidedBy.SERVER_UNIQUE, (), None, span,
                Independence.INDEPENDENT, fixed(target) if target else empty(),
                period or PeriodSlots(empty(), empty()),
                tuple(OutputSlot(name, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE) for name in outputs),
                (), None, (), empty())


def plan(question: str, *needs: Need, text: TextAnalysis | None = None,
         references: dict[str, dict[str, JsonValue]] | None = None, options: dict[str, bool] | None = None,
         blocked: dict[str, list[str]] | None = None, unknown: dict[str, list[str]] | None = None,
         presentation: Presentation | None = None, overflow: Span | None = None,
         unanswered: tuple[str, ...] = ()) -> dict[str, JsonValue]:
    graph = RequirementGraph(needs, (), presentation or Presentation(None, empty(), False), overflow, (), unanswered)
    return to_plan(graph, text or TextAnalysis(question, (), (), ()), TC, references or {},
                   blocked or {}, unknown or {}, JOB, options or {})


def item(result: dict[str, JsonValue], position: int = 0) -> dict[str, JsonValue]:
    """HEAD build_requirements의 공통 키와 v5에서 모든 정규 항목에 부여하는 conditions를 대조합니다."""
    requirements = result["requirements"]
    assert isinstance(requirements, list)
    requirement = requirements[position]
    assert isinstance(requirement, dict)
    assert set(requirement) - {"error", "displaySelector", "optionalDocument", "supplementalTool"} == {
        "id", "index", "intent", "span", "outputs", "dependsOn", "resumeNeedId",
        "missingOutputs", "operation", "inputs", "conditions",
    }
    return requirement


def input_value(target: JsonValue, period: JsonValue = None, error: str | None = None,
                output: str | None = None, role: str | None = None) -> dict[str, JsonValue]:
    return {"target": target, "period": period, "error": error, "output": output, "role": role}


def bound(producer: str, selector: Selector, minutes: int = 0) -> SlotValue[datetime]:
    return SlotValue(None, Source.DEPENDENCY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE, (), None,
                     Dependency(producer, "occurredAt", selector, minutes))


def binding(position: int, selector: str, minutes: int, output: str = "occurredAt") -> dict[str, JsonValue]:
    return {"producerNeed": position, "output": output, "selector": selector, "offsetMinutes": minutes}


def test_single_read_has_head_plan_keys_and_stable_id() -> None:
    # NP05A
    question = "LATHE-12 모델에 어떤 SECS 메시지가 정의돼 있는지 알려줄래?"
    span = Span(0, len(question))
    node = need("n1", "modelDefinition", span, "secsMessage", target="LATHE-12")
    result = plan(question, node)
    assert set(result) == {"requirements", "presentation", "answer", "error", "searchRounds"}
    assert result["error"] is result["answer"] is result["presentation"] is None
    assert result["searchRounds"] == TC.max_search_rounds
    assert item(result) == {
        "id": str(uuid5(NAMESPACE_URL, f"{JOB}/need/0")), "index": 0, "intent": "modelDefinition",
        "span": {"start": 0, "end": len(question)}, "outputs": ["secsMessage"], "dependsOn": [],
        "resumeNeedId": None, "missingOutputs": [], "operation": None,
        "inputs": [input_value("LATHE-12")], "conditions": [],
    }
    assert result == plan(question, node)


def test_explicit_period_matches_head_canonical_time() -> None:
    # NP11A 변형. 초 이하와 UTC 변환도 HEAD의 표기를 따릅니다.
    question = "VORTEX-8 통신 기록 12월 2일 오전 10시부터 정오까지 보여줘"
    first = START.astimezone(timezone(timedelta(hours=9))).replace(microsecond=120_000)
    node = need("n1", "communications", Span(0, len(question)), "communications",
                target="VORTEX-8", period=window(first))
    assert item(plan(question, node))["inputs"] == [
        input_value("VORTEX-8", ["2026-12-02T01:00:00.12Z", "2026-12-02T03:00:00Z"])
    ]


@pytest.mark.parametrize("source", [Source.REQUEST, Source.HISTORY])
def test_context_inputs_come_from_stored_rows(source: Source) -> None:
    # TC-0749의 REQUEST와 TC-0787의 HISTORY 기간 자료를 사용합니다.
    question = "그 설비의 지정 기간 통신 건수"
    node = need("n1", "communications", Span(0, len(question)), "count",
                period=PeriodSlots(fixed(START, source, "t1"), fixed(END, source, "t1")))
    node = replace(node, target=fixed("GRAPH-VALUE", source, "r1"))
    period = ["2026-12-02T01:00:00.123456789Z", "2026-12-02T03:00:00Z"]
    refs: dict[str, dict[str, JsonValue]] = {
        "r1": {"tag": "target", "kind": source, "type": "EQP", "value": "STAMP-POLAR"},
        "t1": {"tag": "period", "kind": source, "value": list(period)},
    }
    assert item(plan(question, node, references=refs))["inputs"] == [input_value("STAMP-POLAR", list(period))]
    assert item(plan(question, node))["inputs"] == [input_value(None, error="RESOURCE_NOT_FOUND")]


@pytest.mark.parametrize("split_producers", [False, True])
def test_dependent_period_keeps_each_extremum_producer_and_signed_offset(split_producers: bool) -> None:
    # TC-0753, TC-0838. HEAD의 경계 모양에서 offsetSpan을 offsetMinutes로 바꿉니다.
    first = need("n1", "communications", Span(0, 1), "occurredAt", target="ETCH-RILL", period=window())
    first = replace(first, selectors=(fixed(Selector.EARLIEST),))
    if split_producers:
        last = replace(first, id="n2", span=Span(1, 2), selectors=(fixed(Selector.LATEST),))
    else:
        first = last = replace(first, selectors=(*first.selectors, fixed(Selector.LATEST)))
    start_offset, end_offset = (-5, 5) if split_producers else (0, 0)
    consumer = need("n3", "dlq", Span(2, 3), "entries", target="ETCH-RILL",
                    period=PeriodSlots(bound(first.id, Selector.EARLIEST, start_offset),
                                       bound(last.id, Selector.LATEST, end_offset)))
    producers = (first, last) if split_producers else (first,)
    result = plan("처음끝", *producers, consumer)
    if split_producers:
        assert item(result)["displaySelector"] == "EARLIEST"
        assert item(result, 1)["displaySelector"] == "LATEST"
    else:
        assert "displaySelector" not in item(result)
    assert item(result, len(producers))["dependsOn"] == list(range(len(producers)))
    assert item(result, len(producers))["inputs"] == [input_value("ETCH-RILL", {
        "from": {"kind": "DEPENDENCY", "binding": binding(0, "EARLIEST", start_offset)},
        "to": {"kind": "DEPENDENCY", "binding": binding(len(producers) - 1, "LATEST", end_offset)},
    })]


def test_mixed_dependent_period_keeps_explicit_edge() -> None:
    # NP16A. HEAD _edge의 시간 문자열과 BoundEdge 모양을 검증합니다.
    source = need("n1", "communications", Span(0, 2), "occurredAt", target="DRUM-30", period=window())
    consumer = need("n2", "dlq", Span(2, 4), "entries", target="DRUM-30",
                    period=PeriodSlots(bound("n1", Selector.LATEST), fixed(END)))
    assert item(plan("통신조회", source, consumer), 1)["inputs"] == [input_value("DRUM-30", {
        "from": {"kind": "DEPENDENCY", "binding": binding(0, "LATEST", 0)}, "to": "2026-12-02T03:00:00Z",
    })]


def test_dependent_target_uses_head_target_binding_wrapper() -> None:
    # TC-0878의 형식 경계 대조입니다. 유효한 대상 산출물을 확정한 합성 그래프를 사용합니다.
    source = need("n1", "connection", Span(0, 2), "equipmentId", target="CURE-RESIN")
    node = need("n2", "registration", Span(2, 4), "port")
    target: SlotValue[str] = SlotValue(None, Source.DEPENDENCY, SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE,
                                     (), None, Dependency("n1", "equipmentId", Selector.ONLY, 0))
    chosen = OutputSlot("port", SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE)
    result = item(plan("대상조회", source, replace(node, target=target, outputs=(chosen,))), 1)
    assert result["dependsOn"] == [0]
    assert result["outputs"] == ["port"]
    assert result["inputs"] == [input_value({
        "kind": "DEPENDENCY", "span": None, "ref": binding(0, "ONLY", 0, "equipmentId"),
    })]


@pytest.mark.parametrize(("operation", "roles"), [
    (OperationKind.COMPARE, (OperandRole.VALUE, OperandRole.VALUE)),  # NP07A
    (OperationKind.SUM, (OperandRole.VALUE, OperandRole.VALUE)),  # NP09A
    (OperationKind.DIFFERENCE, (OperandRole.COMPARAND, OperandRole.BASELINE)),  # NP08B
])
def test_operation_has_one_head_input_per_operand(operation: OperationKind, roles: tuple[OperandRole, ...]) -> None:
    operands = tuple(Operand(role, fixed(target), window(), fixed("count"))
                     for role, target in zip(roles, ("ORBIT-A1", "ORBIT-A2"), strict=True))
    node = need("n1", "communications", Span(0, 2), "count", kind=NeedKind.OPERATION)
    node = replace(node, operation=Operation(operation, operands, SlotStatus.FIXED))
    result = item(plan("연산", node))
    period: list[JsonValue] = ["2026-12-02T01:00:00Z", "2026-12-02T03:00:00Z"]
    assert result["operation"] == operation.value
    assert result["inputs"] == [
        input_value("ORBIT-A1", period, output="count", role=roles[0].value),
        input_value("ORBIT-A2", period, output="count", role=roles[1].value),
    ]


@pytest.mark.parametrize(("unresolved_name", "need_outputs", "expected_missing"), [
    (None, (OutputSlot("count", SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE),), ["count"]),
    (None, (OutputSlot("occurredAt", SlotStatus.UNRESOLVED, None),), ["occurredAt"]),
    ("occurredAt", (OutputSlot("count", SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE),), ["occurredAt"]),
    (None, (), list(TC.intents["communications"].outputs)),
])
def test_unresolved_operand_output_requests_output_clarification(
    unresolved_name: str | None, need_outputs: tuple[OutputSlot, ...], expected_missing: list[str],
) -> None:
    # NP07A 변형입니다. HEAD 소비자가 연산을 보류하고 산출물을 확인하는지 대조합니다.
    first = Operand(OperandRole.VALUE, fixed("HELIX-5"), window(), fixed("count"))
    unresolved = replace(first.output, value=unresolved_name, status=SlotStatus.UNRESOLVED, decided_by=None)
    second = replace(first, target=fixed("HELIX-9"), output=unresolved)
    node = need("n1", "communications", Span(0, 2), kind=NeedKind.OPERATION)
    node = replace(node, outputs=need_outputs, operation=Operation(OperationKind.COMPARE, (first, second), SlotStatus.FIXED))
    result = plan("비교", node)
    planned = item(result)

    assert result["error"] is None
    assert planned["error"] == "PLAN_INVALID"
    assert planned["missingOutputs"] == expected_missing
    assert planned["outputs"] == [
        slot.name for slot in need_outputs if slot.status == SlotStatus.FIXED and slot.name not in expected_missing
    ]
    period: list[JsonValue] = ["2026-12-02T01:00:00Z", "2026-12-02T03:00:00Z"]
    assert planned["inputs"] == [
        input_value("HELIX-5", period, output="count", role="VALUE"),
        input_value("HELIX-9", period, output=unresolved_name, role="VALUE"),
    ]
    executed = asyncio.run(_execute_need(None, {"revision": 1}, TC, planned, {}, "비교"))
    assert executed["clarification"] == ["outputs"]
    assert executed["inputs"] == []


def test_held_operation_does_not_hold_independent_read() -> None:
    # TC-0872. HEAD의 역할이 모호한 차이 연산과 같은 항목 오류를 사용합니다.
    first = Operand(None, fixed("FAN-ROOK"), window(), fixed("count"))
    second = replace(first, target=fixed("FAN-MAGPIE"))
    node = need("n1", "communications", Span(0, 2), "count", kind=NeedKind.OPERATION)
    held = replace(node, operation=Operation(OperationKind.DIFFERENCE, (first, second), SlotStatus.HELD))
    keep = need("n2", "modelDefinition", Span(2, 4), "secsMessage", target="FAN-ROOK")
    result = plan("차이정의", held, keep)
    period: list[JsonValue] = ["2026-12-02T01:00:00Z", "2026-12-02T03:00:00Z"]
    assert result["error"] is None
    assert item(result)["operation"] == "DIFFERENCE"
    assert item(result)["error"] == "PLAN_INVALID"
    assert item(result)["inputs"] == [
        input_value("FAN-ROOK", period, output="count"),
        input_value("FAN-MAGPIE", period, output="count"),
    ]
    assert "error" not in item(result, 1)
    assert item(result, 1)["outputs"] == ["secsMessage"]
    assert item(result, 1)["inputs"] == [input_value("FAN-ROOK")]


def test_missing_target_period_and_outputs_use_head_clarification_fields() -> None:
    # TC-0749(대상), NP11B(기간), NP30B(산출물).
    node = need("n1", "communications", Span(0, 2), "count", period=window())
    unresolved = replace(node, target=empty(SlotStatus.UNRESOLVED))
    assert item(plan("조회", unresolved))["inputs"] == [
        input_value(None, ["2026-12-02T01:00:00Z", "2026-12-02T03:00:00Z"], "RESOURCE_NOT_FOUND")
    ]
    node = replace(node, target=fixed("VORTEX-8"))
    for status in (SlotStatus.UNRESOLVED, SlotStatus.UNPARSED):
        incomplete = replace(node, period=PeriodSlots(empty(status), node.period.end))
        assert item(plan("조회", incomplete))["inputs"] == [input_value("VORTEX-8", error="TIME_WINDOW_REQUIRED")]
    output = OutputSlot("occurredAt", SlotStatus.UNRESOLVED, None)
    result = item(plan("조회", replace(node, outputs=(*node.outputs, output))))
    assert result["outputs"] == ["count"]
    assert result["missingOutputs"] == ["occurredAt"]
    assert "error" not in result


@pytest.mark.parametrize("operand", [
    Operand(OperandRole.VALUE, empty(SlotStatus.HELD), window(), fixed("count")),
    Operand(OperandRole.VALUE, fixed("CRANE-7"), window(), empty(SlotStatus.INVALID)),
])
def test_invalid_period_and_operand_hold_only_their_requirement(operand: Operand) -> None:
    # 값이 확정되지 않은 계약 위반은 해당 요구를 보류합니다.
    node = need("n1", "communications", Span(0, 2), "count", target="CRANE-7")
    node = replace(node, period=PeriodSlots(empty(SlotStatus.INVALID), fixed(END)))
    assert item(plan("조회", node))["error"] == "PLAN_INVALID"
    other = Operand(OperandRole.VALUE, fixed("CRANE-8"), window(), fixed("count"))
    operation = Operation(OperationKind.SUM, (operand, other), SlotStatus.FIXED)
    result = plan("합계", replace(node, period=PeriodSlots(empty(), empty()), operation=operation))
    assert result["error"] is None
    assert item(result)["error"] == "PLAN_INVALID"


@pytest.mark.parametrize(("system", "question", "intent", "output", "target"), [
    # TC-0255·TC-0873과 같은 상한 초과에 새 문장을 사용합니다.
    ("tc", "EQP-R301의 2026-09-01T09:00:00+09:00부터 2026-10-05T09:00:00+09:00까지 통신 건수를 알려 주세요.",
     "communications", "count", "EQP-R301"),
    # TC-0290과 같은 상한 초과를 다른 시스템과 새 문장으로 확인합니다.
    ("header", "2026-08-01T12:10:00+09:00부터 2026-09-01T12:11:00+09:00까지 DEVICE-12의 DLQ 항목을 보여 주세요.",
     "dlq", "entries", "DEVICE-12"),
])
def test_overlong_explicit_period_is_input_clarification(
    system: str, question: str, intent: str, output: str, target: str,
) -> None:
    registration = workflow(system)
    context = ApprovedContext((), ZoneInfo(registration.timezone), START)
    analysis = analyze(question, registration, context, frozenset(DecisionType))
    candidate, = analysis.candidates
    assert candidate.draft.intent == intent
    points = tuple(PointVerdict(f"D{index}", (output,)) for index, point in enumerate(analysis.points, 1)
                   if point.type == DecisionType.OUTPUTS)
    verdict = Verdict((CandidateVerdict(candidate.draft.id, KEEP),), (), points, ())
    graph = decide(analysis, verdict, registration)
    node, = graph.needs
    assert node.period.start.status == node.period.end.status == SlotStatus.INVALID
    result = to_plan(graph, analysis.text, registration, {}, {}, {}, JOB, {})
    planned = item(result)
    assert result["error"] is None
    assert planned.get("error") is None
    assert planned["intent"] == intent
    assert planned["outputs"] == [output]
    assert planned["inputs"] == [input_value(target, error="TIME_WINDOW_REQUIRED")]


@pytest.mark.parametrize("status", [SlotStatus.INVALID, SlotStatus.HELD])
def test_invalid_dependency_or_explicit_hold_preserves_independent_read(status: SlotStatus) -> None:
    # TC-0881·TC-0873의 반대 사례입니다. 기간에 대한 실행 보류와 독립 조회를 확인합니다.
    question = "앞의 두 시각을 기준으로 항목을 보고 연결 상태도 알려 주세요."
    producer = need("n1", "communications", Span(0, 8), "occurredAt", target="EQP-R301", period=window())
    if status == SlotStatus.INVALID:
        first = replace(bound("n1", Selector.LATEST, 2000), status=status)
        last = fixed(END)
    else:
        first = replace(fixed(START), status=status)
        last = fixed(START + timedelta(days=40))
    consumer = need("n2", "dlq", Span(9, 18), "entries", target="EQP-R301", period=PeriodSlots(first, last))
    independent = need("n3", "connection", Span(19, len(question)), "connectionState", target="EQP-R301")
    result = plan(question, producer, consumer, independent)
    assert result["error"] is None
    assert item(result, 1)["error"] == "PLAN_INVALID"
    assert item(result, 1)["inputs"] == [input_value("EQP-R301")]
    assert item(result, 2).get("error") is None
    assert item(result, 2)["inputs"] == [input_value("EQP-R301")]


def test_registered_and_held_condition_use_head_condition_keys() -> None:
    # TC-0776. 등록 분기는 같은 조건 형태를 쓰고 TC의 미등록 분기는 보류합니다.
    source = need("n1", "connection", Span(0, 2), "connectionState", target="CURE-RESIN")
    node = need("n2", "communications", Span(2, 4), "communications", target="CURE-RESIN", period=window())
    condition = Condition("n1", "connectionState", "OFFLINE", True, SlotStatus.FIXED, ())
    active = item(plan("조건조회", source, replace(node, conditions=(condition,))), 1)
    assert active["dependsOn"] == [0]
    assert active["conditions"] == [binding(0, "ONLY", 0, "connectionState") | {"equals": "OFFLINE"}]
    assert "error" not in active
    held = replace(node, conditions=(replace(condition, registered=False, status=SlotStatus.HELD),))
    result = plan("조건조회", source, held)
    assert item(result, 1)["error"] == "PLAN_INVALID"
    assert "error" not in item(result)
    unknown = Condition(None, None, None, False, SlotStatus.UNRESOLVED, ())
    result = plan("조건조회", source, replace(node, conditions=(unknown,)))
    assert item(result, 1)["error"] == "PLAN_INVALID"
    assert item(result, 1)["dependsOn"] == []


def test_explicit_blocked_target_uses_head_fingerprint_and_error_priority() -> None:
    # NP05A에 준비 단계 판정을 추가합니다.
    node = need("n1", "modelDefinition", Span(0, 2), "secsMessage", target="LATHE-12")
    matching = {"EQP": [fingerprint("LATHE-12")]}
    other = {"EQP": [fingerprint("OTHER-9")]}
    assert item(plan("조회", node, blocked=matching, unknown=matching))["inputs"] == [input_value(None, error="DENIED")]
    assert item(plan("조회", node, blocked=other, unknown=matching))["inputs"] == [
        input_value(None, error="PERMISSION_UNAVAILABLE")
    ]
    assert item(plan("조회", node, blocked=other))["inputs"] == [input_value("LATHE-12")]


@pytest.mark.parametrize(("kind", "error"), [
    (NeedKind.GENERAL_HELP, None),
    (NeedKind.UNSUPPORTED, "UNSUPPORTED"),  # NP30A
    (NeedKind.CLARIFY, "PLAN_INVALID"),  # TC-0697
    (NeedKind.OUT_OF_SCOPE, "OUT_OF_SCOPE"),  # NP26A
])
def test_special_intent_uses_head_error(kind: NeedKind, error: str | None) -> None:
    node = need("n1", kind.value, Span(0, 2), "count", kind=kind, target="EQP-C101", period=window())
    node = replace(node, outputs=(*node.outputs, OutputSlot("occurredAt", SlotStatus.UNRESOLVED, None)),
                   operation=Operation(OperationKind.SUM, (), SlotStatus.HELD),
                   conditions=(Condition("missing", "count", 0, True, SlotStatus.FIXED, ()),),
                   selectors=(fixed(Selector.LATEST),))
    result = plan("요청", node)
    assert result["error"] is None
    planned = item(result)
    assert planned["error"] == error
    assert planned["operation"] is None
    for key in ("inputs", "outputs", "missingOutputs", "conditions", "dependsOn"):
        assert planned[key] == []
    assert "displaySelector" not in planned


def test_unanswered_tc_0001_keeps_graph_evidence_out_of_work_inputs() -> None:
    # TC-0001
    question = "설비 EQP-C101은 마지막 관측에서 연결된 상태였나요?"
    context = ApprovedContext((), ZoneInfo("Asia/Seoul"), datetime.fromisoformat("2026-12-14T12:00:00+09:00"))
    analysis = analyze(question, TC, context, frozenset(DecisionType))
    graph = decide(analysis, None, TC)
    node, = graph.needs
    assert node.intent == "CLARIFY"
    assert node.target.value == "EQP-C101"
    planned = item(to_plan(graph, analysis.text, TC, {}, {}, {}, JOB, {}))
    assert planned["intent"] == "CLARIFY"
    assert planned["inputs"] == planned["outputs"] == planned["missingOutputs"] == []
    assert planned["error"] == "PLAN_INVALID"


@pytest.mark.parametrize(("question", "intent", "output", "ref_id", "missing", "saved_target", "target", "period"), [
    # TC-0694
    ("2026년 11월 12일 14시부터 15시까지예요. 그 시간으로 이어서 봐 주실래요?", "communications", "count",
     "3e451a6c-f57a-5f06-8d3e-9040cc2f24d2", ("period",), "TCFIX-0694", "TCFIX-0694",
     ("2026-11-12T05:00:00Z", "2026-11-12T06:00:00Z")),
    # TC-0695
    ("설비는 SORT-IBIS고 2026년 11월 15일 07시부터 08시까지예요. 이 두 가지로 이어서 봐 주시겠어요?", "dlq", "entries",
     "e6c450bb-7e4a-5728-baaf-b4976ec17c14", ("target", "period"), None, "SORT-IBIS",
     ("2026-11-14T22:00:00Z", "2026-11-14T23:00:00Z")),
])
def test_resumed_questions_use_original_target_and_confirmed_period(
    question: str, intent: str, output: str, ref_id: str, missing: tuple[str, ...],
    saved_target: str | None, target: str, period: tuple[str, str],
) -> None:
    # tc-1200-v5-full/effective_contexts.json의 두 미해결 참조 행을 사용합니다.
    ref = ContextRef(ref_id, RefKind.HISTORY, RefTag.RESUME, None, saved_target, None, intent,
                     (output,), missing, (), 1)
    references: dict[str, dict[str, JsonValue]] = {
        ref_id: {"kind": "HISTORY", "tag": "resume", "id": ref_id, "intent": intent,
                 "outputs": [output], "missing": list(missing), "target": saved_target, "period": None},
    }
    context = ApprovedContext((ref,), ZoneInfo("Asia/Seoul"), datetime.fromisoformat("2026-12-14T12:00:00+09:00"))
    analysis = analyze(question, TC, context, frozenset(DecisionType))
    candidate, = analysis.candidates
    assert candidate.draft.intent == intent
    points = tuple(PointVerdict(f"D{index}", (output,)) for index, point in enumerate(analysis.points, 1)
                   if point.type == DecisionType.OUTPUTS)
    verdict = Verdict((CandidateVerdict(candidate.draft.id, KEEP),), (), points, ())
    graph = decide(analysis, verdict, TC)
    node, = graph.needs
    assert node.resume.ref == ref_id
    assert node.target.source == (Source.HISTORY if saved_target else Source.EXPLICIT)
    result = to_plan(graph, analysis.text, TC, references, {}, {}, JOB, {})
    planned = item(result)
    assert result["error"] is None and "error" not in planned
    assert planned["intent"] == intent
    assert planned["resumeNeedId"] == ref_id
    assert planned["outputs"] == [output]
    assert planned["inputs"] == [input_value(target, list(period))]


def test_header_registration_keeps_its_intent_outputs_and_resumed_period() -> None:
    registration = workflow("header")
    question = "DEVICE-12 계속 조회"
    intent, output, ref_id = "communications", "count", "resume-header"
    period: list[JsonValue] = ["2026-12-02T01:00:00.123456789Z", "2026-12-02T03:00:00Z"]
    references: dict[str, dict[str, JsonValue]] = {
        ref_id: {"id": ref_id, "kind": "HISTORY", "tag": "resume", "intent": intent,
                 "target": None, "period": period, "outputs": [output], "missing": ["target"]},
    }
    node = need("n1", intent, Span(0, len(question)), output, target="DEVICE-12",
                period=PeriodSlots(fixed(START, Source.HISTORY, ref_id), fixed(END, Source.HISTORY, ref_id)))
    node = replace(node, resume=fixed(ref_id, Source.HISTORY, ref_id))
    graph = RequirementGraph((node,), (), Presentation(None, empty(), False), None, (), ())
    planned = item(to_plan(graph, TextAnalysis(question, (), (), ()), registration, references, {}, {}, JOB, {}))
    assert registration.intents[intent].target_type == "resource"
    assert output in registration.intents[intent].outputs
    assert planned["intent"] == intent
    assert planned["outputs"] == [output]
    assert planned["resumeNeedId"] == ref_id
    assert planned["inputs"] == [input_value("DEVICE-12", period)]


@pytest.mark.parametrize(("intent", "option", "kind"), [
    ("connection", "allowTools", NeedKind.READ),
    ("howTo", "allowKnowledge", NeedKind.DOC),
])
def test_disabled_option_uses_head_item_and_top_level_errors(intent: str, option: str, kind: NeedKind) -> None:
    # TC-0899에 등장하는 읽기와 문서 의도의 옵션을 각각 막습니다.
    node = need("n1", intent, Span(0, 2), kind=kind)
    result = plan("요청", node, options={option: False})
    assert item(result)["error"] == result["error"] == "PLAN_INVALID"


def test_optional_document_and_resume_keep_head_keys() -> None:
    # NP15A, TC-0696.
    node = need("n1", "investigate", Span(0, 2), "observations", target="GEAR-15", period=window())
    assert item(plan("조사", node))["optionalDocument"] == TC.intents["investigate"].optional_document
    assert "optionalDocument" not in item(plan("조사", node, options={"allowKnowledge": False}))
    followup = need("n1", "registration", Span(0, 2), "port", target="BAKE-CINNAMON")
    followup = replace(followup, resume=fixed("ignored-value", Source.HISTORY, "resume-2"))
    assert item(plan("계속", followup))["resumeNeedId"] == "resume-2"
    unresolved = replace(followup, resume=empty(SlotStatus.UNRESOLVED))
    assert item(plan("계속", unresolved))["error"] == "PLAN_INVALID"


@pytest.mark.parametrize("has_answer", [False, True])
def test_pure_presentation_uses_head_short_plan(has_answer: bool) -> None:
    # TC-0644
    answer: dict[str, JsonValue] = {"id": "a1", "tag": "answer", "kind": "HISTORY", "verified": {}, "scopes": []}
    presentation = Presentation(FormatKind.LIST, fixed("a1", Source.HISTORY, "a1"), True)
    result = plan("앞선 답변을 목록으로", references={"a1": answer} if has_answer else {}, presentation=presentation)
    assert result == {"requirements": [], "presentation": "LIST", "answer": answer if has_answer else None,
                      "error": None if has_answer else "PLAN_INVALID"}


def test_overflow_uses_head_short_plan() -> None:
    # TC-0791
    node = need("n1", "connection", Span(0, 2), "connectionState", target="ETCH-WILLOW")
    assert plan("연결 데모", node, overflow=Span(3, 5)) == {
        "requirements": [], "presentation": None, "answer": None, "error": "PLAN_INVALID", "overflow": True,
    }


def test_omissions_sort_by_span_and_bind_to_execution_positions() -> None:
    # HEAD의 생략 항목 키를 쓰고 v5에서는 절과 언급 ID를 CLARIFY로 보존합니다.
    question = "뭐지 처음 기타 디엘큐"
    clause = Clause("c1", Span(0, 2), ClauseMood.REQUEST)
    mention = Mention("m1", MentionType.INTENT, Span(6, 8), "c2", IntentTerm(("dlq",)))
    text = TextAnalysis(question, (clause,), (mention,), ())
    producer = need("n1", "communications", Span(3, 5), "occurredAt", target="DRUM-30", period=window())
    consumer = need("n2", "dlq", Span(9, 12), "entries", target="DRUM-30",
                    period=PeriodSlots(bound("n1", Selector.LATEST), fixed(END)))
    result = plan(question, consumer, producer, text=text, unanswered=("m1", "c1"))
    omitted: dict[str, JsonValue] = {
        "id": str(uuid5(NAMESPACE_URL, f"{JOB}/omitted/1")), "index": None, "intent": "CLARIFY",
        "span": {"start": 0, "end": 2}, "outputs": [], "missingOutputs": [], "inputs": [],
        "dependsOn": [], "error": "PLAN_INVALID",
    }
    requirements = result["requirements"]
    assert isinstance(requirements, list)
    assert requirements[0] == omitted
    assert requirements[2] == omitted | {
        "id": str(uuid5(NAMESPACE_URL, f"{JOB}/omitted/0")), "span": {"start": 6, "end": 8},
    }
    assert item(result, 1)["index"] == 1
    planned = item(result, 3)
    assert planned["index"] == 0
    assert planned["dependsOn"] == [1]
    assert planned["inputs"] == [input_value("DRUM-30", {
        "from": {"kind": "DEPENDENCY", "binding": binding(1, "LATEST", 0)}, "to": "2026-12-02T03:00:00Z",
    })]
