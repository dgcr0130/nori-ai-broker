import csv
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import workflow

from nori_ai_broker.understanding.candidates import analyze
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.slot_refs import (
    cancelled_resumes,
    resolve_outputs,
    resolve_presentation,
    resolve_resume,
    resolve_target,
)
from nori_ai_broker.understanding.types import (
    NONE_OPTION,
    ApprovedContext,
    Clause,
    ClauseMood,
    ConditionTerm,
    ContextRef,
    DecidedBy,
    DecisionType,
    DocMarker,
    DocTerm,
    Draft,
    FormatKind,
    FormatTerm,
    IntentTerm,
    Mention,
    MentionType,
    NonRequest,
    NonRequestReason,
    Origin,
    OutputState,
    OutputTerm,
    Payload,
    ReferenceKind,
    ReferenceTerm,
    RefKind,
    RefTag,
    SlotStatus,
    Source,
    Span,
    TargetKind,
    TargetTerm,
    TextAnalysis,
)


def _span(question: str, token: str) -> Span:
    start = question.index(token)
    return Span(start, start + len(token))


def _text(question: str, *items: tuple[str, MentionType, Payload]) -> TextAnalysis:
    mentions = tuple(
        Mention(f"m{index}", kind, _span(question, token), "c1", payload)
        for index, (token, kind, payload) in enumerate(items, 1)
    )
    return TextAnalysis(question, (Clause("c1", Span(0, len(question)), ClauseMood.REQUEST),), mentions, ())


def _draft(text: TextAnalysis, intent: str, *anchors: str, id_: str = "S1") -> Draft:
    return Draft(id_, intent, anchors, "c1", text.clauses[0].span, Origin.TERM)


def _context(*refs: ContextRef) -> ApprovedContext:
    return ApprovedContext(refs, ZoneInfo("Asia/Seoul"), datetime(2026, 12, 16, tzinfo=UTC))


def _ref(id_: str, tag: RefTag, *, kind: RefKind = RefKind.HISTORY, target: str | None = None,
         target_type: str | None = None, order: int = 1, intent: str | None = None,
         missing: tuple[str, ...] = (), answer_intents: tuple[str, ...] = ()) -> ContextRef:
    return ContextRef(id_, kind, tag, target_type, target, None, intent, (), missing, answer_intents, order)


def _target(token: str, kind: TargetKind, value: str | None = None) -> tuple[str, MentionType, TargetTerm]:
    return token, MentionType.TARGET, TargetTerm(kind, "EQP", value, None)


def _output(token: str, intent: str, output: str, state: OutputState = OutputState.POSITIVE
            ) -> tuple[str, MentionType, OutputTerm]:
    outputs = ((intent, output),) if output else ()
    return token, MentionType.OUTPUT, OutputTerm(outputs, state)


def test_request_target_requires_unique_approved_ref() -> None:
    # TC-0749
    text = _text("이 화면에서 고른 설비와 STAMP-POLAR의 통신 건수를 비교해 주세요",
                 _target("이 화면에서 고른 설비", TargetKind.REQUEST),
                 _target("STAMP-POLAR", TargetKind.EXPLICIT, "STAMP-POLAR"))
    draft = _draft(text, "communications", "m1")
    explicit = _draft(text, "communications", "m2", id_="S2")
    registration = workflow("tc")
    approved = _ref("r1", RefTag.TARGET, kind=RefKind.REQUEST, target="EQP-1", target_type="EQP")
    wrong_type = _ref("r2", RefTag.TARGET, kind=RefKind.REQUEST, target="X", target_type="OTHER")
    duplicate = _ref("r3", RefTag.TARGET, kind=RefKind.REQUEST, target="EQP-2", target_type="EQP")
    for context in (_context(wrong_type), _context(approved, duplicate)):
        result = resolve_target(draft, (draft, explicit), text, context, registration, {})
        assert result.slot.status == SlotStatus.UNRESOLVED
        assert not result.points
    result = resolve_target(draft, (draft, explicit), text, _context(approved, wrong_type), registration, {})
    assert (result.slot.value, result.slot.source, result.slot.ref) == ("EQP-1", Source.REQUEST, "r1")
    assert result.slot.status == SlotStatus.FIXED
    assert resolve_target(explicit, (draft, explicit), text, _context(), registration, {}).slot.evidence == ("m2",)
    unpartitioned = _draft(text, "communications", "m1", "m2")
    result = resolve_target(unpartitioned, (unpartitioned,), text, _context(), registration, {})
    assert result.slot.status == SlotStatus.UNRESOLVED


def test_explicit_choice_round_trip() -> None:
    text = _text("EQP-1과 EQP-2 포트 알려줘", _target("EQP-1", TargetKind.EXPLICIT, "EQP-1"),
                 _target("EQP-2", TargetKind.EXPLICIT, "EQP-2"))
    draft = _draft(text, "registration")
    registration = workflow("tc")
    result = resolve_target(draft, (draft,), text, _context(), registration, {})
    point, = result.points
    assert (point.key, point.type, point.multiple) == ("S1/target", DecisionType.REFERENCE, False)
    assert tuple(option.value for option in point.options) == ("m1", "m2", NONE_OPTION)
    result = resolve_target(draft, (draft,), text, _context(), registration, {point.key: ("m2",)})
    assert not result.points
    assert (result.slot.value, result.slot.source, result.slot.evidence) == ("EQP-2", Source.EXPLICIT, ("m2",))
    assert (result.slot.status, result.slot.decided_by) == (SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE)
    result = resolve_target(draft, (draft,), text, _context(), registration, {point.key: (NONE_OPTION,)})
    assert result.slot.status == SlotStatus.UNRESOLVED


@pytest.mark.parametrize("intent", ["permissions", "howTo", "CLARIFY"])
def test_intents_without_target(intent: str) -> None:
    registration = workflow("tc")
    text = _text("확인해 줘")
    draft = _draft(text, intent)
    assert resolve_target(draft, (draft,), text, _context(), registration, {}).slot.status == SlotStatus.ABSENT
    text = _text("EQP-1 확인해 줘", _target("EQP-1", TargetKind.EXPLICIT, "EQP-1"))
    draft = _draft(text, intent, "m1")
    assert resolve_target(draft, (draft,), text, _context(), registration, {}).slot.status == SlotStatus.ABSENT


@pytest.mark.parametrize(("question", "producer", "output", "consumer", "identifier", "anaphor", "own"), [
    # TC-0878
    ("DIE-AZURE에 연결돼 있던 상대 설비가 있으면 그 이름을 마지막 연결 상태에서 꺼내 해당 상대 설비의 현재 LOT를 보여 주고, "
     "DIE-AZURE 자체의 등록 포트도 알려 주시겠어요?", "connection", "연결 상태", "operational", "DIE-AZURE",
     "해당 상대 설비", "DIE-AZURE 자체"),
    # TC-0879
    ("2026년 11월 20일 10시부터 11시까지 BOND-MARSH에서 DLQ 항목에 적힌 설비 가운데 하나를 골라 "
     "그 설비의 연결을 확인하고, BOND-MARSH의 현재 LOT도 보여 주겠어요?", "dlq", "DLQ 항목",
     "connection", "BOND-MARSH", "그 설비", "BOND-MARSH의"),
])
def test_producer_output_cannot_supply_target(question: str, producer: str, output: str, consumer: str,
                                               identifier: str, anaphor: str, own: str) -> None:
    produced = {"connection": "connectionState", "dlq": "entries"}[producer]
    text = _text(question, _target(identifier, TargetKind.EXPLICIT, identifier),
                 _output(output, producer, produced), _target(anaphor, TargetKind.ANAPHOR),
                 _target(own, TargetKind.EXPLICIT, identifier))
    source = _draft(text, producer, "m1", "m2")
    use = _draft(text, consumer, "m3", id_="S2")
    independent = _draft(text, "registration" if producer == "connection" else "operational", "m4", id_="S3")
    drafts = source, use, independent
    registration = workflow("tc")
    result = resolve_target(use, drafts, text, _context(), registration, {})
    assert (result.slot.status, result.slot.source) == (SlotStatus.INVALID, Source.DEPENDENCY)
    for draft in (source, independent):
        assert resolve_target(draft, drafts, text, _context(), registration, {}).slot.value == identifier
    # 현재 등록은 두 산출물의 matches가 비어 있어 의도 언급만 있을 수 있습니다.
    token = "DLQ" if producer == "dlq" else output
    intent_mention = Mention("m2", MentionType.INTENT, _span(question, token), "c1", IntentTerm((producer,)))
    text = replace(text, mentions=(text.mentions[0], intent_mention, *text.mentions[2:]))
    result = resolve_target(use, drafts, text, _context(), registration, {})
    assert (result.slot.status, result.slot.source) == (SlotStatus.INVALID, Source.DEPENDENCY)


def test_anaphor_prefers_prior_explicit_and_requires_unique_history_fallback() -> None:
    registration = workflow("tc")
    refs = (_ref("h1", RefTag.TARGET, target="EQP-2", target_type="EQP"),
            _ref("h2", RefTag.TARGET, target="EQP-3", target_type="EQP"))
    text = _text("EQP-1 상태와 그 설비 포트를 알려줘", _target("EQP-1", TargetKind.EXPLICIT, "EQP-1"),
                 _target("그 설비", TargetKind.ANAPHOR))
    draft = _draft(text, "registration", "m2")
    result = resolve_target(draft, (draft,), text, _context(*refs), registration, {})
    assert (result.slot.value, result.slot.source) == ("EQP-1", Source.EXPLICIT)
    text = _text("그 설비 포트를 알려줘", _target("그 설비", TargetKind.ANAPHOR))
    draft = _draft(text, "registration", "m1")
    result = resolve_target(draft, (draft,), text, _context(refs[0]), registration, {})
    assert (result.slot.value, result.slot.source, result.slot.ref) == ("EQP-2", Source.HISTORY, "h1")
    assert resolve_target(draft, (draft,), text, _context(*refs), registration, {}).slot.status == SlotStatus.UNRESOLVED


def test_history_target_requires_a_discriminator_before_emitting_point() -> None:
    refs = tuple(_ref(f"h{index}", RefTag.TARGET, target=f"EQP-{index}", target_type="EQP") for index in (1, 2))
    context = _context(*refs)
    registration = workflow("tc")
    text = _text("이전에 조회한 설비 포트를 알려줘", _target("이전에 조회한 설비", TargetKind.HISTORY))
    draft = _draft(text, "registration")
    result = resolve_target(draft, (draft,), text, context, registration, {})
    assert not result.points and result.slot.status == SlotStatus.UNRESOLVED
    text = _text("직전 조회한 설비 포트를 알려줘", _target("직전 조회한 설비", TargetKind.HISTORY))
    draft = _draft(text, "registration")
    result = resolve_target(draft, (draft,), text, context, registration, {})
    point, = result.points
    assert tuple(option.value for option in point.options) == ("h1", "h2", NONE_OPTION)
    result = resolve_target(draft, (draft,), text, context, registration, {point.key: ("h2",)})
    assert (result.slot.value, result.slot.ref, result.slot.status) == ("EQP-2", "h2", SlotStatus.CHOSEN)


@pytest.mark.parametrize(("question", "intent", "terms", "expected"), [
    # TC-0048
    ("EQP-O222가 처리 중인 LOT 항목이 비어 있더라도 진행 중인 작업 ID가 있다면 확인할 수 있나요?",
     "operational", (("LOT", "lotStatus", OutputState.CONCESSIVE),
                     ("작업 ID", "activeWorks", OutputState.POSITIVE)), ("activeWorks",)),
    # TC-0065
    ("설비 EQP-R313은 등록 IP가 있더라도 등록 포트가 비어 있나요?",
     "registration", (("IP", "ip", OutputState.CONCESSIVE), ("포트", "port", OutputState.POSITIVE)), ("port",)),
    # NP27A
    ("URN-60 등록 IP 말고 포트만 알려줘", "registration",
     (("IP", "ip", OutputState.EXCLUDED), ("포트", "port", OutputState.POSITIVE)), ("port",)),
    # NP27B
    ("URN-60 등록 포트 말고 IP만 알려줘", "registration",
     (("포트", "port", OutputState.EXCLUDED), ("IP", "ip", OutputState.POSITIVE)), ("ip",)),
    # NP21A
    ("PRISM-9 등록 IP랑 포트 둘 다 알려줘", "registration",
     (("IP", "ip", OutputState.POSITIVE), ("포트", "port", OutputState.POSITIVE)), ("ip", "port")),
    # NP22A
    ("NOZZLE-14 운영 상태하고 현재 LOT 알려줘", "operational",
     (("운영 상태", "operationalState", OutputState.POSITIVE),
      ("LOT", "lotStatus", OutputState.POSITIVE)), ("operationalState", "lotStatus")),
    # NP22B
    ("NOZZLE-14 운영 상태하고 진행 중인 작업 알려줘", "operational",
     (("운영 상태", "operationalState", OutputState.POSITIVE),
      ("진행 중인 작업", "activeWorks", OutputState.POSITIVE)), ("operationalState", "activeWorks")),
])
def test_fixed_outputs(question: str, intent: str, terms: tuple[tuple[str, str, OutputState], ...],
                       expected: tuple[str, ...]) -> None:
    text = _text(question, *(_output(token, intent, output, state) for token, output, state in terms))
    draft = _draft(text, intent)
    result = resolve_outputs(draft, (draft,), text, workflow("tc"), {})
    assert not result.points
    assert tuple(item.name for item in result.slot) == expected
    assert all((item.status, item.decided_by) == (SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE) for item in result.slot)


def test_outputs_are_scoped_to_intent() -> None:
    # NP23A
    text = _text("JIG-05 연결 상태랑 등록 포트 같이 봐줄래?",
                 _output("연결 상태", "connection", "connectionState"), _output("등록 포트", "registration", "port"))
    drafts = _draft(text, "connection"), _draft(text, "registration", id_="S2")
    registration = workflow("tc")
    for draft, expected in zip(drafts, ("connectionState", "port"), strict=True):
        result = resolve_outputs(draft, drafts, text, registration, {})
        assert tuple(item.name for item in result.slot) == (expected,)


@pytest.mark.parametrize(("question", "intent", "terms", "chosen"), [
    # TC-0037
    ("EQP-O213은 운영 상태가 조회되더라도 진행 작업이 비어 있을 수 있는데, 현재 두 항목이 각각 어떻게 나오나요?",
     "operational", (("운영 상태", "operationalState", OutputState.CONCESSIVE),
                     ("진행 작업", "activeWorks", OutputState.POSITIVE)), ("operationalState", "activeWorks")),
    # TC-0148
    ("설비 EQP-F604의 모델에 등록된 워크플로와 대응 메시지를 쌍으로 확인해 주실래요?", "flows",
     (("워크플로", "", OutputState.UNMATCHED_COORDINATE), ("대응 메시지", "messageName", OutputState.POSITIVE)),
     ("workflowName", "messageName")),
    # NP30B
    ("LATCH-88 설비 지금 가동 중이야?", "operational", (), ("operationalState",)),
])
def test_output_choices_round_trip(question: str, intent: str, terms: tuple[tuple[str, str, OutputState], ...],
                                   chosen: tuple[str, ...]) -> None:
    registration = workflow("tc")
    text = _text(question, *(_output(token, intent, output, state) for token, output, state in terms))
    draft = _draft(text, intent)
    result = resolve_outputs(draft, (draft,), text, registration, {})
    point, = result.points
    assert (point.key, point.type, point.multiple) == ("S1/outputs", DecisionType.OUTPUTS, True)
    assert tuple(option.value for option in point.options) == (*registration.intents[intent].outputs, NONE_OPTION)
    accepted = resolve_outputs(draft, (draft,), text, registration, {point.key: chosen})
    assert not accepted.points
    assert tuple(item.name for item in accepted.slot) == chosen
    assert all((item.status, item.decided_by) == (SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE) for item in accepted.slot)
    unresolved = resolve_outputs(draft, (draft,), text, registration, {point.key: (NONE_OPTION,)})
    assert not unresolved.points
    assert {item.status for item in unresolved.slot} == {SlotStatus.UNRESOLVED}


def test_concessive_clause_can_supply_candidates_to_plural_request() -> None:
    # TC-0037
    first = "EQP-O213은 운영 상태가 조회되더라도"
    request = "진행 작업이 비어 있을 수 있는데 현재 두 항목이 각각 어떻게 나오나요"
    question = f"{first} {request}?"
    text = _text(question, _output("운영 상태", "operational", "operationalState", OutputState.CONCESSIVE),
                 _output("진행 작업", "operational", "activeWorks"))
    clauses = (Clause("c1", _span(question, first), ClauseMood.CONDITION),
               Clause("c2", _span(question, request), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses, mentions=(text.mentions[0], replace(text.mentions[1], clause="c2")))
    draft = Draft("S1", "operational", (), "c2", clauses[1].span, Origin.UNCOVERED)
    result = resolve_outputs(draft, (draft,), text, workflow("tc"), {})
    point, = result.points
    assert point.type == DecisionType.OUTPUTS
    assert "operationalState" in {option.value for option in point.options}


def test_concessive_background_supplies_equipment_to_work_request() -> None:
    # TC-0048
    first = "EQP-O222가 처리 중인 LOT 항목이 비어 있더라도"
    request = "진행 중인 작업 ID를 확인할 수 있나요"
    question = f"{first} {request}?"
    text = _text(question, _target("EQP-O222", TargetKind.EXPLICIT, "EQP-O222"))
    clauses = (Clause("c1", _span(question, first), ClauseMood.CONDITION),
               Clause("c2", _span(question, request), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses, non_requests=(
        NonRequest(clauses[0].span, NonRequestReason.CONCESSIVE, "c1", ("m1",)),
    ))
    draft = Draft("S1", "operational", (), "c2", clauses[1].span, Origin.TERM)
    result = resolve_target(draft, (draft,), text, _context(), workflow("tc"), {})
    assert (result.slot.value, result.slot.status) == ("EQP-O222", SlotStatus.FIXED)


@pytest.mark.parametrize(("values", "separator", "expected"), [
    (("NODE-2", "NODE-2"), ", ", "NODE-2"),
    (("NODE-2", "NODE-3"), ", ", None),
    (("NODE-2", "NODE-3"), ". ", None),
])
def test_header_omitted_target_uses_nearest_request_clause(
    values: tuple[str, str], separator: str, expected: str | None,
) -> None:
    registration = workflow("header")
    intent = "communications"
    target_type = registration.intents[intent].target_type
    assert target_type is not None
    first = "NODE-1을 확인해 주시고"
    nearest = f"{values[0]}와 {values[1]}의 현황을 봐 주시고"
    request = "그때부터의 기록도 보여 주세요"
    question = f"{first}, {nearest}{separator}{request}"
    clauses = tuple(Clause(f"c{index}", _span(question, phrase), ClauseMood.REQUEST)
                    for index, phrase in enumerate((first, nearest, request), 1))
    mentions = (
        Mention("m1", MentionType.TARGET, _span(question, "NODE-1"), "c1",
                TargetTerm(TargetKind.EXPLICIT, target_type, "NODE-1", None)),
        Mention("m2", MentionType.TARGET, _span(question, values[0]), "c2",
                TargetTerm(TargetKind.EXPLICIT, target_type, values[0], None)),
        Mention("m3", MentionType.TARGET, Span(question.rindex(values[1]), question.rindex(values[1]) + len(values[1])),
                "c2", TargetTerm(TargetKind.EXPLICIT, target_type, values[1], None)),
    )
    text = TextAnalysis(question, clauses, mentions, ())
    preceding = Draft("S1", intent, ("m2", "m3"), "c2", clauses[1].span, Origin.TERM)
    current = Draft("S2", intent, (), "c3", clauses[2].span, Origin.TERM)
    drafts = (preceding, current)
    result = resolve_target(current, drafts, text, _context(), registration, {})
    if expected is not None:
        assert (result.slot.value, result.slot.source, result.slot.evidence) == (expected, Source.EXPLICIT, ("m2",))
        assert not result.points
    elif separator == ". ":
        assert result.slot.status == SlotStatus.UNRESOLVED
        assert not result.points
    else:
        point, = result.points
        assert tuple(option.value for option in point.options) == ("m2", "m3", NONE_OPTION)
        chosen = resolve_target(current, drafts, text, _context(), registration, {point.key: ("m3",)})
        assert (chosen.slot.value, chosen.slot.source, chosen.slot.status) == ("NODE-3", Source.EXPLICIT, SlotStatus.CHOSEN)


def test_target_owned_by_split_sibling_does_not_trigger_inheritance() -> None:
    first = "EQP-1의 IP를 보여 주시고"
    second = "EQP-2와 별도 대상을 조회해 주세요"
    question = f"{first}, {second}"
    text = _text(question, _target("EQP-1", TargetKind.EXPLICIT, "EQP-1"),
                 _target("EQP-2", TargetKind.EXPLICIT, "EQP-2"))
    clauses = (Clause("c1", _span(question, first), ClauseMood.REQUEST),
               Clause("c2", _span(question, second), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses, mentions=(text.mentions[0], replace(text.mentions[1], clause="c2")))
    current = Draft("S1", "registration", (), "c2", clauses[1].span, Origin.TERM)
    sibling = replace(current, id="S2", anchors=("m2",))
    result = resolve_target(current, (current, sibling), text, _context(), workflow("tc"), {})
    assert result.slot.status == SlotStatus.UNRESOLVED
    assert not result.points


@pytest.mark.parametrize(("word", "name"), [("기록", "communications"), ("건수", "count")])
def test_header_background_output_is_eligible_only_with_plural_reference(word: str, name: str) -> None:
    registration = workflow("header")
    intent = "communications"
    first = f"{word}는 이미 나와 있는데"
    for plural in (False, True):
        request = "시각과 두 항목을 모두 알려 주세요" if plural else "시각을 알려 주세요"
        question = f"{first}, {request}"
        text = _text(question, _output(word, intent, name), _output("시각", intent, "occurredAt"))
        clauses = (Clause("c1", _span(question, first), ClauseMood.BACKGROUND),
                   Clause("c2", _span(question, request), ClauseMood.REQUEST))
        text = replace(text, clauses=clauses, mentions=(text.mentions[0], replace(text.mentions[1], clause="c2")))
        draft = Draft("S1", intent, ("m2",), "c2", clauses[1].span, Origin.TERM)
        result = resolve_outputs(draft, (draft,), text, registration, {})
        if plural:
            point, = result.points
            assert point.type == DecisionType.OUTPUTS
            assert {option.value for option in point.options} == {*registration.intents[intent].outputs, NONE_OPTION}
            chosen = resolve_outputs(draft, (draft,), text, registration, {point.key: (name, "occurredAt")})
            assert {slot.name for slot in chosen.slot} == {name, "occurredAt"}
            assert all(slot.status == SlotStatus.CHOSEN for slot in chosen.slot)
        else:
            assert not result.points
            assert tuple(slot.name for slot in result.slot) == ("occurredAt",)


def test_excluded_output_is_never_a_model_option() -> None:
    # NP27A
    text = _text("URN-60 등록 IP 말고 페어와 포트를 알려줘",
                 _output("IP", "registration", "ip", OutputState.EXCLUDED),
                 _output("페어", "registration", "", OutputState.UNMATCHED_COORDINATE),
                 _output("포트", "registration", "port"))
    draft = _draft(text, "registration")
    result = resolve_outputs(draft, (draft,), text, workflow("tc"), {})
    point, = result.points
    assert tuple(option.value for option in point.options) == ("port", NONE_OPTION)
    result = resolve_outputs(draft, (draft,), text, workflow("tc"), {point.key: ("ip",)})
    assert {(item.name, item.status) for item in result.slot} == {("port", SlotStatus.UNRESOLVED)}


def test_resume_ordinal_is_chronological_and_stable_within_turn() -> None:
    # TC-0696
    question = "앞에서 못 끝낸 두 가지 중 두 번째 조회의 설비는 BAKE-CINNAMON입니다. 둘째 건만 이어서 확인해 주시겠어요?"
    text = _text(question, ("앞에서 못 끝낸 두 가지 중 두 번째", MentionType.REFERENCE,
                            ReferenceTerm(ReferenceKind.RESUME, 2, None)),
                 _target("BAKE-CINNAMON", TargetKind.EXPLICIT, "BAKE-CINNAMON"),
                 ("이어서 확인", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.RESUME, None, None)))
    draft = _draft(text, "registration")
    for order in (1, 2):
        first = _ref("n1", RefTag.RESUME, intent="connection", missing=("target",), order=order)
        second = _ref("n2", RefTag.RESUME, intent="registration", missing=("target",))
        refs = (first, second) if order == 1 else (second, first)
        result = resolve_resume(draft, text, _context(*refs), {}, registration=workflow("tc"))
        assert (result.slot.value, result.slot.ref, result.slot.status) == ("n2", "n2", SlotStatus.FIXED)
    ambiguous_intent = replace(first, intent="registration")
    start, continuation = question.split(". ")
    clauses = (Clause("c1", _span(question, start), ClauseMood.BACKGROUND),
               Clause("c2", _span(question, continuation), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses, mentions=(*text.mentions[:2], replace(text.mentions[2], clause="c2")))
    draft = replace(draft, clause="c2", span=clauses[1].span)
    result = resolve_resume(draft, text, _context(ambiguous_intent, second), {}, registration=workflow("tc"))
    assert (result.slot.value, result.slot.ref, result.slot.status) == ("n2", "n2", SlotStatus.FIXED)


def test_resume_missing_target_and_short_reply() -> None:
    # TC-0697
    first = _ref("n1", RefTag.RESUME, intent="connection", missing=("target",))
    second = _ref("n2", RefTag.RESUME, intent="registration", missing=("target",))
    question = "빠진 설비는 BAKE-HELIUM이에요. 그 설비로 마저 확인해 주시겠어요?"
    text = _text(question, _target("BAKE-HELIUM", TargetKind.EXPLICIT, "BAKE-HELIUM"),
                 ("마저 확인", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.RESUME, None, None)))
    result = resolve_resume(_draft(text, "CLARIFY"), text, _context(first, second), {}, registration=workflow("tc"))
    assert (result.slot.status, result.points) == (SlotStatus.UNRESOLVED, ())
    text = _text("EQP-1이요", _target("EQP-1", TargetKind.EXPLICIT, "EQP-1"))
    result = resolve_resume(_draft(text, "connection"), text, _context(first), {}, registration=workflow("tc"))
    assert (result.slot.value, result.slot.decided_by) == ("n1", DecidedBy.SERVER_UNIQUE)


def test_resume_topic_choice_round_trip() -> None:
    question = "앞에서 못 끝낸 설비 건을 이어서 확인해 주세요"
    topic = _span(question, "설비")
    text = _text(question, ("못 끝낸 설비 건", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.RESUME, None, topic)))
    draft = _draft(text, "CLARIFY")
    context = _context(_ref("n1", RefTag.RESUME, intent="connection", missing=("target",)),
                       _ref("n2", RefTag.RESUME, intent="registration", missing=("target",)),
                       _ref("n3", RefTag.RESUME, intent="communications", missing=("period",)))
    result = resolve_resume(draft, text, context, {}, registration=workflow("tc"))
    point, = result.points
    assert (point.key, point.type) == ("S1/resume", DecisionType.REFERENCE)
    assert tuple(option.value for option in point.options) == ("n1", "n2", NONE_OPTION)
    result = resolve_resume(draft, text, context, {point.key: ("n2",)}, registration=workflow("tc"))
    assert (result.slot.value, result.slot.status, result.slot.decided_by) == (
        "n2", SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE)
    assert not result.points
    result = resolve_resume(draft, text, context, {point.key: (NONE_OPTION,)}, registration=workflow("tc"))
    assert (result.slot.status, result.slot.decided_by) == (SlotStatus.UNRESOLVED, DecidedBy.MODEL_CHOICE)
    result = resolve_resume(draft, text, _context(*context.refs[:2]), {}, registration=workflow("tc"))
    assert (result.slot.status, result.points) == (SlotStatus.UNRESOLVED, ())


def test_cancelled_resume_does_not_attach_to_new_request() -> None:
    # TC-0698
    question = "방금 문의한 LOT 건은 넘어가고, 지금 제 계정에 부여된 TC 권한만 확인해 주시겠어요?"
    text = _text(question, ("방금 문의한 LOT 건", MentionType.REFERENCE,
                            ReferenceTerm(ReferenceKind.RESUME, None, None)),
                 ("넘어가고", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.SKIP_RESUME, None, None)))
    text = replace(text, non_requests=(NonRequest(_span(question, "방금 문의한 LOT 건은 넘어가고"),
                                                  NonRequestReason.CANCELLED, "c1", ("m1", "m2")),))
    context = _context(_ref("n1", RefTag.RESUME, intent="operational"))
    assert cancelled_resumes(text, context) == ("n1",)
    result = resolve_resume(_draft(text, "permissions"), text, context, {}, registration=workflow("tc"))
    assert (result.slot.source, result.slot.status) == (Source.NONE, SlotStatus.ABSENT)
    text = _text("두 번째는 건너뛰고 권한만 알려줘", ("두 번째는 건너뛰고", MentionType.REFERENCE,
                                                   ReferenceTerm(ReferenceKind.SKIP_RESUME, 2, None)))
    context = _context(context.refs[0], _ref("n2", RefTag.RESUME, intent="registration"))
    assert cancelled_resumes(text, context) == ("n2",)


def test_pure_format_change_selects_previous_answer() -> None:
    # TC-0644
    question = "앞선 답변 두 개 중 첫 번째만 글머리표 목록으로 바꿔 주시겠어요?"
    text = _text(question, ("앞선 답변 두 개 중 첫 번째", MentionType.REFERENCE,
                            ReferenceTerm(ReferenceKind.ANSWER, 1, None)),
                 ("글머리표 목록", MentionType.FORMAT, FormatTerm(FormatKind.LIST)))
    context = _context(_ref("a2", RefTag.ANSWER), _ref("a1", RefTag.ANSWER, order=2))
    result = resolve_presentation(text, context, (), {}, registration=workflow("tc"))
    assert result.slot.pure and result.slot.kind == FormatKind.LIST
    assert (result.slot.answer.value, result.slot.answer.source, result.slot.answer.status) == (
        "a1", Source.HISTORY, SlotStatus.FIXED)
    result = resolve_presentation(_text("권한을 알려줘"), context, (), {}, registration=workflow("tc"))
    assert result.slot.kind is None and not result.slot.pure
    assert result.slot.answer.status == SlotStatus.ABSENT


def test_answer_topic_round_trip() -> None:
    # TC-0646
    question = "앞의 답들 중 DLQ 조회 방법을 설명한 답만 골라 세 줄 이내로 줄여 주시겠어요?"
    topic = "DLQ 조회 방법을 설명한"
    text = _text(question, ("앞의 답들", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.ANSWER, None, None)),
                 (topic + " 답", MentionType.REFERENCE,
                            ReferenceTerm(ReferenceKind.ANSWER, None, _span(question, topic))),
                 ("방법", MentionType.INTENT, IntentTerm(("howTo",))),
                 ("설명", MentionType.INTENT, IntentTerm(("explain",))),
                 ("세 줄 이내", MentionType.FORMAT, FormatTerm(FormatKind.BRIEF)))
    how = _ref("a1", RefTag.ANSWER, answer_intents=("howTo",))
    unrelated = _ref("a2", RefTag.ANSWER, answer_intents=("registration",))
    explain = _ref("a3", RefTag.ANSWER, answer_intents=("explain",))
    result = resolve_presentation(text, _context(how, unrelated), (), {}, registration=workflow("tc"))
    assert result.slot.pure and result.slot.answer.value == "a1"
    assert not resolve_presentation(text, _context(how), (_draft(text, "permissions"),), {},
                                    registration=workflow("tc")).slot.pure
    assert resolve_presentation(text, _context(unrelated), (), {},
                                registration=workflow("tc")).slot.answer.status == SlotStatus.UNRESOLVED
    context = _context(how, unrelated, explain)
    result = resolve_presentation(text, context, (), {}, registration=workflow("tc"))
    point, = result.points
    assert (point.key, point.type, point.multiple) == ("presentation/answer", DecisionType.REFERENCE, False)
    assert tuple(option.value for option in point.options) == ("a1", "a3", NONE_OPTION)
    result = resolve_presentation(text, context, (), {point.key: ("a3",)}, registration=workflow("tc"))
    assert (result.slot.answer.value, result.slot.answer.status, result.slot.answer.decided_by) == (
        "a3", SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE)
    assert not result.points
    result = resolve_presentation(text, context, (), {point.key: (NONE_OPTION,)}, registration=workflow("tc"))
    assert result.slot.answer.status == SlotStatus.UNRESOLVED


@pytest.mark.parametrize(("topic", "intent"), [("건수", "communications"), ("데드레터 큐", "dlq")])
def test_header_answer_topic_uses_registered_mentions(topic: str, intent: str) -> None:
    registration = workflow("header")
    question = f"앞의 답들 중 {topic}를 설명한 답만 세 줄 이내로 줄여 주세요"
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    context = _context(_ref("a1", RefTag.ANSWER, answer_intents=("communications",)),
                       _ref("a2", RefTag.ANSWER, answer_intents=("dlq",)))
    result = resolve_presentation(text, context, (), {}, registration=registration)
    assert result.slot.pure
    assert (result.slot.answer.status, result.slot.answer.ref) == (
        SlotStatus.FIXED, "a1" if intent == "communications" else "a2")


def test_header_answer_topic_ignores_unregistered_word() -> None:
    registration = workflow("header")
    question = "앞의 답들 중 포트를 설명한 답만 세 줄 이내로 줄여 주세요"
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    context = _context(_ref("a1", RefTag.ANSWER, answer_intents=("registration",)),
                       _ref("a2", RefTag.ANSWER, answer_intents=("communications",)))
    result = resolve_presentation(text, context, (), {}, registration=registration)
    assert result.slot.answer.status == SlotStatus.UNRESOLVED
    assert not result.points


def test_header_resume_uses_output_topic_without_treating_it_as_a_reply() -> None:
    registration = workflow("header")
    question = "앞에서 못 끝낸 건수 건을 이어서 확인해 주세요"
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    topic = _span(question, "건수")
    selector = Mention("resume", MentionType.REFERENCE, topic, text.clauses[0].id,
                       ReferenceTerm(ReferenceKind.RESUME, None, topic))
    references = tuple(item for item in text.mentions if item.type != MentionType.REFERENCE)
    text = replace(text, mentions=(*references, selector))
    draft = _draft(text, "CLARIFY")
    context = _context(_ref("n1", RefTag.RESUME, intent="communications", missing=("period",)),
                       _ref("n2", RefTag.RESUME, intent="dlq", missing=("period",)))
    result = resolve_resume(draft, text, context, {}, registration=registration)
    assert (result.slot.status, result.slot.ref) == (SlotStatus.FIXED, "n1")


@pytest.mark.parametrize(("marker", "action"), [
    (DocMarker.HOW, "HOW_TO"), (DocMarker.PROCEDURE, "HOW_TO"), (DocMarker.EXPLAIN, "EXPLAIN"),
])
def test_topic_doc_marker_uses_registration_action(marker: DocMarker, action: str) -> None:
    registration = workflow("header")
    tc = workflow("tc")
    rule = next(rule for rule in tc.intents.values() if rule.action == action)
    question = "순서를 다룬 답만 짧게 정리해 주세요"
    text = _text(question, ("순서", MentionType.DOC, DocTerm(marker)),
                 ("순서를 다룬 답만", MentionType.REFERENCE,
                  ReferenceTerm(ReferenceKind.ANSWER, None, _span(question, "순서"))),
                 ("짧게", MentionType.FORMAT, FormatTerm(FormatKind.BRIEF)))
    context = _context(_ref("a1", RefTag.ANSWER, answer_intents=("guide",)),
                       _ref("a2", RefTag.ANSWER, answer_intents=("communications",)))
    assert resolve_presentation(text, context, (), {}, registration=registration).slot.answer.status == SlotStatus.UNRESOLVED
    registration = replace(registration, intents={**registration.intents, "guide": rule})
    result = resolve_presentation(text, context, (), {}, registration=registration)
    assert (result.slot.answer.status, result.slot.answer.ref) == (SlotStatus.FIXED, "a1")


def test_topic_document_variant_requires_intent_evidence() -> None:
    registration = workflow("tc")
    question = "앞의 답들 중 백업 방법을 설명한 답만 짧게 정리해 주세요"
    text = _text(question, ("방법", MentionType.DOC, DocTerm(DocMarker.HOW)),
                 ("방법", MentionType.INTENT, IntentTerm(("howTo",))),
                 ("백업 방법을 설명한 답만", MentionType.REFERENCE,
                  ReferenceTerm(ReferenceKind.ANSWER, None, _span(question, "백업 방법"))),
                 ("짧게", MentionType.FORMAT, FormatTerm(FormatKind.BRIEF)))
    normal = _ref("a1", RefTag.ANSWER, answer_intents=("howTo",))
    admin = _ref("a2", RefTag.ANSWER, answer_intents=("adminHowTo",))
    result = resolve_presentation(text, _context(normal, admin), (), {}, registration=registration)
    assert (result.slot.answer.status, result.slot.answer.ref) == (SlotStatus.FIXED, "a1")
    actual = analyze_text(question, registration, _SEOUL, _REFERENCE)
    result = resolve_presentation(actual, _context(normal, admin), (), {}, registration=registration)
    assert (result.slot.answer.status, result.slot.answer.ref) == (SlotStatus.FIXED, "a2")
    assert not result.points


def test_resume_doc_topic_uses_registration_action() -> None:
    tc = workflow("tc")
    question = "앞에서 못 끝낸 순서 건을 이어서 확인해 주세요"
    topic = _span(question, "순서")
    text = _text(question, ("순서", MentionType.DOC, DocTerm(DocMarker.PROCEDURE)),
                 ("못 끝낸 순서 건", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.RESUME, None, topic)))
    registration = workflow("header")
    registration = replace(registration, intents={**registration.intents, "guide": tc.intents["howTo"]})
    context = _context(_ref("n1", RefTag.RESUME, intent="guide", missing=("outputs",)),
                       _ref("n2", RefTag.RESUME, intent="dlq", missing=("outputs",)))
    result = resolve_resume(_draft(text, "CLARIFY"), text, context, {}, registration=registration)
    assert (result.slot.status, result.slot.ref) == (SlotStatus.FIXED, "n1")


_REPO = Path(__file__).resolve().parents[3]
_QUESTIONS = _REPO / "docs" / "tc-classification-questions"
_SEALED = (_REPO.parent / "_ai-broker-handoff" / "20261211" / "acceptance" / "tc-staged"
           / "sealed-pairs-20261215" / "questions.tsv")
_SEOUL = ZoneInfo("Asia/Seoul")
_REFERENCE = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)


def _case_row(path: Path, case_id: str) -> dict[str, str] | None:
    with path.open(encoding="utf-8-sig", newline="") as source:
        return next((row for row in csv.DictReader(source, delimiter="\t") if row["id"] == case_id), None)


def _original_case(case_id: str) -> tuple[str, dict[str, str]]:
    if case_id.startswith("NP"):
        sealed = _case_row(_SEALED, case_id)
        assert sealed is not None, case_id
        return sealed["question"], sealed
    prefix = f"- **{case_id}** "
    for path in sorted(_QUESTIONS.glob("0[1-4]-*.md")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith(prefix):
                expected = _case_row(_QUESTIONS / "expected" / path.with_suffix(".tsv").name, case_id)
                assert expected is not None, case_id
                return line.removeprefix(prefix), expected
    raise AssertionError(f"문항 원문을 찾을 수 없습니다. {case_id}")


def _original_draft(text: TextAnalysis, id_: str, intent: str, clause_id: str,
                    excerpts: tuple[str, ...]) -> Draft:
    scope = text.clause(clause_id).span
    regions = tuple(_span(text.question, excerpt) for excerpt in excerpts)
    mentions = tuple(item for item in text.mentions
                     if item.type in {MentionType.INTENT, MentionType.OUTPUT, MentionType.VALUE,
                                      MentionType.TARGET, MentionType.PERIOD}
                     and any(region.covers(item.span) for region in regions))
    assert all(any(region.covers(item.span) for item in mentions) for region in regions)
    span = (Span(min(m.span.start for m in mentions), max(m.span.end for m in mentions))
            if mentions else scope)
    origin = (Origin.TERM if any(isinstance(m.payload, IntentTerm) and intent in m.payload.intents for m in mentions)
              else Origin.UNCOVERED)
    return Draft(id_, intent, tuple(item.id for item in mentions), clause_id, span, origin)


def _read_needs(expected: dict[str, str]) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    return tuple((intent, target, tuple(outputs.split(",")) if outputs != "-" else ())
                 for intent, target, outputs in re.findall(r"(?:^| \|\| )(\w+)\(([^;]+);[^;]+;([^;]+);",
                                                           expected["needs"]))


# TC-0048, TC-0065, TC-0037, TC-0148, NP27A, NP27B, NP30B, NP21A, NP22A, NP23A
@pytest.mark.parametrize(("case_id", "scopes", "model_outputs"), [
    ("TC-0048", (("c3", ("EQP-O222", "진행 중인 작업 ID")),), False),
    ("TC-0065", (("c2", ("EQP-R313", "등록 포트")),), False),
    ("TC-0037", (("c3", ("EQP-O213", "운영 상태", "진행 작업")),), True),
    ("TC-0148", (("c1", ("EQP-F604", "워크플로와 대응 메시지")),), True),
    ("NP27A", (("c1", ("URN-60 등록 IP 말고 포트",)),), False),
    ("NP27B", (("c1", ("URN-60 등록 포트 말고 IP",)),), False),
    ("NP30B", (("c1", ("LATCH-88 설비 지금 가동 중",)),), True),
    ("NP21A", (("c1", ("PRISM-9 등록 IP랑 포트",)),), False),
    ("NP22A", (("c1", ("NOZZLE-14 운영 상태하고 현재 LOT",)),), False),
    ("NP23A", (("c1", ("JIG-05", "연결 상태")), ("c1", ("JIG-05", "등록 포트"))), False),
])
def test_original_registered_outputs(case_id: str, scopes: tuple[tuple[str, tuple[str, ...]], ...],
                                     model_outputs: bool) -> None:
    question, expected = _original_case(case_id)
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    needs = _read_needs(expected)
    drafts = tuple(_original_draft(text, f"S{number}", intent, clause, anchors)
                   for number, ((intent, _, _), (clause, anchors)) in enumerate(zip(needs, scopes, strict=True), 1))
    context = ApprovedContext((), _SEOUL, _REFERENCE)
    for draft, (_, target, outputs) in zip(drafts, needs, strict=True):
        target_slot = resolve_target(draft, drafts, text, context, registration, {}).slot
        assert (target_slot.status, target_slot.source, target_slot.value) == (
            SlotStatus.FIXED, Source.EXPLICIT, target.removeprefix("EXPLICIT:"))
        result = resolve_outputs(draft, drafts, text, registration, {})
        if model_outputs:
            point, = result.points
            assert (point.key, point.type, point.multiple) == (f"{draft.id}/outputs", DecisionType.OUTPUTS, True)
            assert {option.value for option in point.options} == {*registration.intents[draft.intent].outputs, NONE_OPTION}
            result = resolve_outputs(draft, drafts, text, registration, {point.key: outputs})
        assert not result.points
        assert set(slot.name for slot in result.slot) == set(outputs)
        status = SlotStatus.CHOSEN if model_outputs else SlotStatus.FIXED
        assert all(slot.status == status for slot in result.slot)


# TC-0760, TC-0882, NP18A, NP18B, NP19B
@pytest.mark.parametrize("case_id", ["TC-0760", "TC-0882", "NP18A", "NP18B", "NP19B"])
def test_original_omitted_target_uses_preceding_request(case_id: str) -> None:
    question, expected = _original_case(case_id)
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    (first_intent, _, _), (second_intent, target, _) = _read_needs(expected)
    first, second = text.clauses
    mention, = text.of_type(MentionType.TARGET, first.id)
    assert not text.of_type(MentionType.TARGET, second.id)
    source = Draft("S1", first_intent, (mention.id,), first.id, first.span, Origin.TERM)
    consumer = Draft("S2", second_intent, (), second.id, second.span, Origin.TERM)
    result = resolve_target(consumer, (source, consumer), text, _context(), registration, {})
    assert (result.slot.value, result.slot.source, result.slot.evidence) == (
        target.removeprefix("EXPLICIT:"), Source.EXPLICIT, (mention.id,))
    assert result.slot.status == SlotStatus.FIXED


def test_original_approved_request_target() -> None:
    # TC-0749
    question, expected = _original_case("TC-0749")
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    pairs = tuple(re.findall(r"VALUE\d\((?:대상 )?(\w+)(?::([\w-]+))?, 기간 REQUEST, 산출물 (\w+)\)",
                            expected["needs"]))
    needs = _read_needs(expected)
    assert pairs == (("REQUEST", "", "count"), ("EXPLICIT", "STAMP-POLAR", "count"))
    operands = (
        _original_draft(text, "S1a", needs[0][0], "c1", ("이 화면에서 고른 설비", "통신 건수", "화면에 지정한 기간")),
        _original_draft(text, "S1b", needs[0][0], "c1", ("STAMP-POLAR의 통신 건수", "화면에 지정한 기간")),
    )
    target = _ref("r1", RefTag.TARGET, kind=RefKind.REQUEST, target="SCREEN-SELECT", target_type="EQP")
    period = replace(_ref("t1", RefTag.PERIOD, kind=RefKind.REQUEST),
                     period=(datetime(2026, 12, 14, 1, tzinfo=UTC), datetime(2026, 12, 14, 2, tzinfo=UTC)))
    port = _original_draft(text, "S2", needs[1][0], "c1", ("STAMP-POLAR의 등록 포트",))
    drafts = (*operands, port)
    for context, first_status in ((ApprovedContext((target, period), _SEOUL, _REFERENCE), SlotStatus.FIXED),
                                  (ApprovedContext((period,), _SEOUL, _REFERENCE), SlotStatus.UNRESOLVED)):
        first = resolve_target(operands[0], drafts, text, context, registration, {}).slot
        assert (first.status, first.value, first.ref) == (
            first_status, target.target if first_status == SlotStatus.FIXED else None,
            target.id if first_status == SlotStatus.FIXED else None)
        if first_status == SlotStatus.FIXED:
            assert first.source == Source(pairs[0][0])
        second = resolve_target(operands[1], drafts, text, context, registration, {}).slot
        assert (second.status, second.source, second.value) == (SlotStatus.FIXED, Source(pairs[1][0]), pairs[1][1])
        for draft, (_, _, output) in zip(operands, pairs, strict=True):
            assert tuple(slot.name for slot in resolve_outputs(draft, drafts, text, registration, {}).slot) == (output,)
        independent = resolve_target(port, drafts, text, context, registration, {}).slot
        assert (independent.status, independent.value) == (SlotStatus.FIXED, needs[1][1].removeprefix("EXPLICIT:"))
        assert tuple(slot.name for slot in resolve_outputs(port, drafts, text, registration, {}).slot) == needs[1][2]


# TC-0878, TC-0879
@pytest.mark.parametrize(("case_id", "scopes"), [
    ("TC-0878", (("c1", ("DIE-AZURE에 연결돼",)), ("c2", ("해당 상대 설비의 현재 LOT",)),
                 ("c3", ("DIE-AZURE 자체의 등록 포트",)))),
    ("TC-0879", (("c1", ("2026년 11월 20일 10시부터 11시까지 BOND-MARSH에서 DLQ",)),
                 ("c1", ("그 설비의 연결",)), ("c2", ("BOND-MARSH의 현재 LOT",)))),
])
def test_original_produced_target_is_invalid(case_id: str, scopes: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
    question, expected = _original_case(case_id)
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    needs = _read_needs(expected)
    drafts = tuple(_original_draft(text, f"S{number}", intent, clause, anchors)
                   for number, ((intent, _, _), (clause, anchors)) in enumerate(zip(needs, scopes, strict=True), 1))
    context = ApprovedContext((), _SEOUL, _REFERENCE)
    for draft, (_, target, outputs) in zip(drafts, needs, strict=True):
        resolved = resolve_target(draft, drafts, text, context, registration, {})
        if target == "DEPENDENCY":
            assert (resolved.slot.status, resolved.slot.source, resolved.slot.value) == (
                SlotStatus.INVALID, Source.DEPENDENCY, None)
            produced, consumer = (text.mention(id_) for id_ in resolved.slot.evidence)
            assert isinstance(produced.payload, IntentTerm)
            assert drafts[0].intent in produced.payload.intents
            assert consumer.id in draft.anchors and consumer.type == MentionType.TARGET
        else:
            assert (resolved.slot.status, resolved.slot.source, resolved.slot.value) == (
                SlotStatus.FIXED, Source.EXPLICIT, target.removeprefix("EXPLICIT:"))
        assert tuple(slot.name for slot in resolve_outputs(draft, drafts, text, registration, {}).slot) == outputs


# TC-0696, TC-0697, TC-0698
@pytest.mark.parametrize(("case_id", "clause", "anchors", "status", "retained", "cancelled"), [
    ("TC-0696", "c2", ("BAKE-CINNAMON",), SlotStatus.FIXED, "n2", ()),
    ("TC-0697", "c2", ("그 설비",), SlotStatus.UNRESOLVED, None, ()),
    ("TC-0698", "c1", (), SlotStatus.ABSENT, None, ("n1",)),
])
def test_original_resume(case_id: str, clause: str, anchors: tuple[str, ...], status: SlotStatus,
                         retained: str | None, cancelled: tuple[str, ...]) -> None:
    question, expected = _original_case(case_id)
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    (intent, target, outputs), = _read_needs(expected)
    draft = _original_draft(text, "S1", intent, clause, anchors)
    if cancelled:
        refs = (replace(_ref("n1", RefTag.RESUME, intent="operational", missing=("target",)), outputs=("lotStatus",)),)
    else:
        refs = (_ref("n1", RefTag.RESUME, intent="connection", missing=("target",), order=2),
                replace(_ref("n2", RefTag.RESUME, intent="registration", missing=("target",)), outputs=("port",)))
    context = ApprovedContext(refs, _SEOUL, _REFERENCE)
    result = resolve_resume(draft, text, context, {}, registration=registration)
    assert (result.slot.status, result.slot.ref, result.slot.value) == (status, retained, retained)
    assert not result.points
    assert cancelled_resumes(text, context) == cancelled
    if retained:
        assert result.slot.source == Source.HISTORY
        resumed = next(ref for ref in refs if ref.id == retained)
        assert (resumed.intent, resumed.outputs) == (intent, outputs)
        resolved = resolve_target(draft, (draft,), text, context, registration, {}).slot
        assert (resolved.status, resolved.value) == (SlotStatus.FIXED, target.removeprefix("EXPLICIT:"))
    if cancelled:
        assert resolve_target(draft, (draft,), text, context, registration, {}).slot.status == SlotStatus.ABSENT
        assert tuple(slot.name for slot in resolve_outputs(draft, (draft,), text, registration, {}).slot) == outputs


# TC-0644, TC-0646
@pytest.mark.parametrize("case_id", ["TC-0644", "TC-0646"])
def test_original_pure_presentation(case_id: str) -> None:
    question, expected = _original_case(case_id)
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    assert expected["needs"] == "-"
    older = _ref("a1", RefTag.ANSWER, order=2, answer_intents=("howTo",))
    newer = _ref("a2", RefTag.ANSWER, order=1, answer_intents=("registration",))
    context = ApprovedContext((newer, older), _SEOUL, _REFERENCE)
    if case_id == "TC-0646":
        intent_ids = {item.id for item in text.of_type(MentionType.INTENT)}
        assert intent_ids and intent_ids <= {id_ for record in text.non_requests
                                            if record.reason == NonRequestReason.SELECTOR for id_ in record.mentions}
    result = resolve_presentation(text, context, (), {}, registration=registration)
    assert result.slot.pure and result.slot.kind == FormatKind(expected["presentation"])
    assert (result.slot.answer.status, result.slot.answer.source, result.slot.answer.ref) == (
        SlotStatus.FIXED, Source.HISTORY, older.id)
    assert not result.points


@pytest.mark.parametrize(("first", "second", "wanted"), [
    ("기록에", "건수", "count"), ("기록의", "발생 시각", "occurredAt"),
    ("기록과", "발생 시각", "communications,occurredAt"),
])
def test_header_output_source_and_coordinate(first: str, second: str, wanted: str) -> None:
    registration = workflow("header")
    other = {"건수": "count", "발생 시각": "occurredAt"}[second]
    text = _text(f"{first} {second}를 알려 주세요", _output("기록", "communications", "communications"),
                 _output(second, "communications", other))
    draft = _draft(text, "communications")
    result = resolve_outputs(draft, (draft,), text, registration, {})
    assert not result.points
    assert {slot.name for slot in result.slot} == set(wanted.split(","))


@pytest.mark.parametrize(("kind", "word", "question", "expected"), [
    (FormatKind.LIST, "목록", "처리할 목록을 확인해 주세요", None),
    (FormatKind.BRIEF, "짧게", "간격을 짧게 맞춰 주세요", None),
    (FormatKind.LIST, "목록", "조회 결과를 목록으로 정리해 주세요", FormatKind.LIST),
    (FormatKind.BRIEF, "짧게", "결과를 짧게 알려 주세요", FormatKind.BRIEF),
])
def test_format_has_a_presentation_role(kind: FormatKind, word: str, question: str,
                                        expected: FormatKind | None) -> None:
    text = _text(question, (word, MentionType.FORMAT, FormatTerm(kind)))
    assert resolve_presentation(text, _context(), (), {}, registration=workflow("header")).slot.kind == expected


@pytest.mark.parametrize(("background", "followup", "values", "expected"), [
    ("EQP-A에 문제가 생겼습니다", "원인을 조사해 주세요", ("EQP-A",), "EQP-A"),
    ("EQP-B와 EQP-C에서 문제가 생겼습니다", "원인을 조사해 주세요", ("EQP-B", "EQP-C"), None),
    ("대상은 EQP-D입니다", "현재 상태를 보여 주세요", ("EQP-D",), "EQP-D"),
    ("EQP-E의 상태를 알려 주세요", "새로 등록 정보를 확인해 주세요", ("EQP-E",), None),
])
def test_target_carries_only_with_cross_sentence_evidence(
    background: str, followup: str, values: tuple[str, ...], expected: str | None,
) -> None:
    question = f"{background}. {followup}"
    text = _text(question, *(_target(v, TargetKind.EXPLICIT, v) for v in values))
    intent = "investigate" if "조사" in followup else "operational"
    first_mood = ClauseMood.REQUEST if background.endswith("주세요") else ClauseMood.BACKGROUND
    clauses = (Clause("c1", _span(question, background), first_mood),
               Clause("c2", _span(question, followup), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses)
    draft = Draft("S1", intent, (), "c2", clauses[1].span, Origin.TERM)
    result = resolve_target(draft, (draft,), text, _context(), workflow("tc"), {})
    assert result.slot.value == expected
    assert result.slot.source == (Source.EXPLICIT if expected else Source.NONE)


@pytest.mark.parametrize(("kind", "approved"), [
    (TargetKind.ANAPHOR, ("EQP-2",)), (TargetKind.ANAPHOR, ("EQP-2", "EQP-3")),
    (TargetKind.EXPLICIT, ("EQP-2",)),
])
def test_approved_selection_does_not_fill_an_explicit_target(
    kind: TargetKind, approved: tuple[str, ...],
) -> None:
    word = "그 장비" if kind == TargetKind.ANAPHOR else "EQP-1"
    text = _text(f"{word} 상태를 알려 주세요", _target(word, kind, word if kind == TargetKind.EXPLICIT else None))
    draft = _draft(text, "connection")
    refs = tuple(_ref(f"r{i}", RefTag.TARGET, kind=RefKind.REQUEST, target=value, target_type="EQP")
                 for i, value in enumerate(approved))
    result = resolve_target(draft, (draft,), text, _context(*refs), workflow("tc"), {})
    expected = ((Source.EXPLICIT, "EQP-1") if kind == TargetKind.EXPLICIT else
                (Source.REQUEST, approved[0]) if len(approved) == 1 else (Source.NONE, None))
    assert (result.slot.source, result.slot.value) == expected


@pytest.mark.parametrize(("question", "other", "target_value"), [
    ("EQP-1에서 SAMPLE-2라는 기록을 확인해 주세요", "SAMPLE-2", "EQP-1"),
    ("EQP-1에서 SAMPLE-2인 기록을 확인해 주세요", "SAMPLE-2", "EQP-1"),
    ("EQP-1과 SAMPLE-2의 등록을 확인해 주세요", "SAMPLE-2", None),
])
def test_registered_output_label_is_not_an_equipment_target(question: str, other: str,
                                                            target_value: str | None) -> None:
    items = (_target("EQP-1", TargetKind.EXPLICIT, "EQP-1"), _target(other, TargetKind.EXPLICIT, other))
    text = _text(question, *items, *([_output("기록", "communications", "communications")] if "기록" in question else []))
    draft = _draft(text, "registration")
    result = resolve_target(draft, (draft,), text, _context(), workflow("tc"), {})
    assert result.slot.value == target_value
    assert bool(result.points) == (target_value is None)


@pytest.mark.parametrize(("word", "expected"), [("방금", "a2"), ("마지막", "a2"), ("이전", None)])
def test_answer_recency_requires_an_explicit_selector(word: str, expected: str | None) -> None:
    text = _text(f"{word} 답을 짧게 줄여 주세요", (f"{word} 답", MentionType.REFERENCE,
                  ReferenceTerm(ReferenceKind.ANSWER, None, None)), ("짧게", MentionType.FORMAT, FormatTerm(FormatKind.BRIEF)))
    previous = _ref("a1", RefTag.ANSWER, order=2)
    recent = _ref("a2", RefTag.ANSWER, order=1)
    result = resolve_presentation(text, _context(previous, recent), (), {}, registration=workflow("header"))
    assert result.slot.answer.ref == expected


@pytest.mark.parametrize(("prefix", "expected"), [("등록 항목이", {"ip", "port"}), ("다른 장치의 등록 항목이", {"port"})])
def test_background_coordinate_requires_a_shared_subject(prefix: str, expected: set[str]) -> None:
    first = f"{prefix} IP이고"
    second = "EQP-NEW의 포트도 확인해 주세요" if prefix.startswith("다른") else "포트도 확인해 주세요"
    question = f"{first}, {second}"
    text = _text(question, _output("IP", "registration", "ip"), _output("포트", "registration", "port"))
    if prefix.startswith("다른"):
        target = Mention("m3", MentionType.TARGET, _span(question, "다른 장치"), "c1",
                         TargetTerm(TargetKind.EXPLICIT, "EQP", "EQP-OLD", None))
        current = Mention("m4", MentionType.TARGET, _span(question, "EQP-NEW"), "c2",
                          TargetTerm(TargetKind.EXPLICIT, "EQP", "EQP-NEW", None))
        text = replace(text, mentions=(*text.mentions, target, current))
    clauses = (Clause("c1", _span(question, first), ClauseMood.BACKGROUND),
               Clause("c2", _span(question, second), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses, mentions=tuple(replace(m, clause="c2") if m.id=="m2" else m for m in text.mentions))
    draft = Draft("S1", "registration", ("m2",), "c2", clauses[1].span, Origin.TERM)
    result = resolve_outputs(draft, (draft,), text, workflow("tc"), {})
    assert not result.points
    assert {slot.name for slot in result.slot} == expected


@pytest.mark.parametrize(("verb", "expected"), [("정정해", "n1"), ("바로잡아", "n1"), ("확인해", None)])
def test_resume_can_correct_an_already_known_slot(verb: str, expected: str | None) -> None:
    question = f"보류한 요구의 어제 기간을 {verb} 주세요"
    text = analyze_text(question, workflow("tc"), _SEOUL, _REFERENCE)
    reference = Mention("resume", MentionType.REFERENCE, _span(question, "보류한 요구"), "c1",
                        ReferenceTerm(ReferenceKind.RESUME, None, None))
    text = replace(text, mentions=(*tuple(m for m in text.mentions if m.type != MentionType.REFERENCE), reference))
    draft = _draft(text, "registration")
    pending = replace(_ref("n1", RefTag.RESUME, intent="registration", missing=("outputs",)),
                      period=(_REFERENCE, _REFERENCE.replace(hour=4)))
    result = resolve_resume(draft, text, _context(pending), {}, registration=workflow("tc"))
    assert result.slot.ref == expected


@pytest.mark.parametrize(("condition", "expected"), [(None, "count"), ("ONLINE", "communications")])
def test_conditional_background_passes_only_unbound_output_request(condition: str | None,
                                                            expected: str) -> None:
    first = "기록이 남아 있으면"
    second = "건수를 보여 주세요"
    question = f"{first}, {second}"
    text = _text(question, _output("기록", "communications", "communications"),
                 ("있으면", MentionType.CONDITION,
                  ConditionTerm(False, ("communications", "communications") if condition else None, condition)),
                 _output("건수", "communications", "count"))
    clauses = (Clause("c1", _span(question, first), ClauseMood.CONDITION),
               Clause("c2", _span(question, second), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses, mentions=(*text.mentions[:2], replace(text.mentions[2], clause="c2")))
    draft = Draft("S1", "communications", (), "c1", clauses[0].span, Origin.TERM)
    result = resolve_outputs(draft, (draft,), text, workflow("header"), {})
    assert tuple(slot.name for slot in result.slot) == (expected,)


def test_answer_topic_recency_word_describes_the_topic_only() -> None:
    question = "마지막 기록을 설명한 답만 짧게 줄여 주세요"
    text = _text(question, _output("기록", "communications", "communications"),
                 ("마지막 기록을 설명한 답", MentionType.REFERENCE,
                  ReferenceTerm(ReferenceKind.ANSWER, None, _span(question, "마지막 기록"))),
                 ("짧게", MentionType.FORMAT, FormatTerm(FormatKind.BRIEF)))
    old = _ref("a1", RefTag.ANSWER, order=2, answer_intents=("communications",))
    new = _ref("a2", RefTag.ANSWER, order=1, answer_intents=("communications",))
    result = resolve_presentation(text, _context(old, new), (), {}, registration=workflow("header"))
    point, = result.points
    assert {option.value for option in point.options} == {"a1", "a2", NONE_OPTION}


@pytest.mark.parametrize(("mood", "expected"), [
    (ClauseMood.CONDITION, "EQP-A"), (ClauseMood.REQUEST, "EQP-A"), (ClauseMood.BACKGROUND, None),
])
def test_followup_condition_uses_same_sentence_target(mood: ClauseMood, expected: str | None) -> None:
    first = "EQP-A의 상태를 알려 주시고"
    second = "기록이 남아 있다면"
    request = "그 내용도 확인해 주세요"
    question = f"{first}, {second} {request}"
    text = _text(question, _target("EQP-A", TargetKind.EXPLICIT, "EQP-A"))
    clauses = (Clause("c1", _span(question, first), ClauseMood.REQUEST),
               Clause("c2", _span(question, second), mood),
               Clause("c3", _span(question, request), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses)
    source = Draft("S1", "connection", ("m1",), "c1", clauses[0].span, Origin.TERM)
    consumer = Draft("S2", "communications", (), "c2", clauses[1].span, Origin.TERM)
    result = resolve_target(consumer, (source, consumer), text, _context(), workflow("tc"), {})
    assert result.slot.value == expected


@pytest.mark.parametrize(("intent", "question", "status"), [
    ("permissions", "EQP-7의 등록 포트와 제 권한을 보여 주세요", SlotStatus.ABSENT),
    ("explain", "EQP-7의 등록 포트와 조회 절차의 의미를 알려 주세요", SlotStatus.ABSENT),
    ("registration", "EQP-7의 등록 포트를 보여 주세요", SlotStatus.FIXED),
])
def test_target_slot_follows_registered_requirement(intent: str, question: str, status: SlotStatus) -> None:
    text = _text(question, _target("EQP-7", TargetKind.EXPLICIT, "EQP-7"))
    draft = _draft(text, intent)
    result = resolve_target(draft, (draft,), text, _context(), workflow("tc"), {})
    assert result.slot.status == status
    assert result.slot.evidence == (("m1",) if status == SlotStatus.FIXED else ())


# TC-0153, TC-0157, TC-0622, TC-0729, TC-0178, TC-0199
@pytest.mark.parametrize(("case_id", "intent"), [
    ("TC-0153", "flows"), ("TC-0157", "flows"), ("TC-0622", "flows"),
    ("TC-0729", "flows"), ("TC-0178", "communications"), ("TC-0199", "communications"),
])
def test_original_preserves_distinct_requested_outputs(case_id: str, intent: str) -> None:
    question, expected = _original_case(case_id)
    registration = workflow("tc")
    analysis = analyze(question, registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    draft, = tuple(item for item in drafts if item.intent == intent)
    _, _, outputs = next(need for need in _read_needs(expected) if need[0] == intent)
    result = resolve_outputs(draft, drafts, analysis.text, registration, {})
    assert not result.points
    assert {slot.name for slot in result.slot if slot.status == SlotStatus.FIXED} == set(outputs)


@pytest.mark.parametrize(("question", "scope"), [
    ("RACK-RED의 모델 Flow에서 각 작업에 붙은 메시지명을 알려 주세요", ("workflowName", "messageName")),
    ("RACK-RED의 Flow에서 각 작업에 붙은 메시지명만 알려 주세요", ("messageName",)),
])
def test_distributed_relationship_preserves_paired_fields(question: str, scope: tuple[str, ...]) -> None:
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    draft = _draft(text, "flows")
    result = resolve_outputs(draft, (draft,), text, registration, {})
    assert {slot.name for slot in result.slot} == set(scope)


@pytest.mark.parametrize(("phrase", "expected"), [
    ("같은 이름의 행도 발생 시각별로 나눠 주세요", {"communications", "occurredAt"}),
    ("발생 시각만 알려 주세요", {"occurredAt"}),
])
def test_header_rows_and_timestamps_preserve_both_roles(phrase: str, expected: set[str]) -> None:
    question = f"기록에 있는 {phrase}"
    text = _text(question, _output("기록", "communications", "communications"),
                 _output("발생 시각", "communications", "occurredAt"))
    draft = _draft(text, "communications")
    result = resolve_outputs(draft, (draft,), text, workflow("header"), {})
    assert not result.points
    assert {slot.name for slot in result.slot} == expected


# TC-0748
@pytest.mark.parametrize(("question", "include_history", "source", "value"), [
    ("아까 말한 그 설비를 확인해 주세요", True, Source.HISTORY, "EQP-OLD"),
    ("먼저 확인했던 그 장비를 확인해 주세요", True, Source.HISTORY, "EQP-OLD"),
    ("아까 말한 그 설비를 확인해 주세요", False, Source.NONE, None),
    ("화면에서 선택한 설비를 확인해 주세요", True, Source.REQUEST, "EQP-NOW"),
])
def test_target_history_cue_does_not_use_current_selection(
    question: str, include_history: bool, source: Source, value: str | None,
) -> None:
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    draft = _draft(text, "connection")
    history = _ref("h1", RefTag.TARGET, target="EQP-OLD", target_type="EQP")
    current = _ref("r1", RefTag.TARGET, kind=RefKind.REQUEST, target="EQP-NOW", target_type="EQP")
    context = _context(current, history) if include_history else _context(current)
    result = resolve_target(draft, (draft,), text, context, registration, {})
    assert (result.slot.source, result.slot.value) == (source, value)


def test_original_targets_approved_history_with_a_competing_request_ref() -> None:
    # TC-0748
    question, expected = _original_case("TC-0748")
    registration = workflow("tc")
    intent, source, _ = _read_needs(expected)[0]
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    clause = text.clauses[0]
    mention, = text.of_type(MentionType.TARGET, clause.id)
    draft = Draft("S1", intent, (mention.id,), clause.id, clause.span, Origin.TERM)
    history = _ref("h1", RefTag.TARGET, target="TCFIX-0748-HISTORY", target_type="EQP")
    current = _ref("r1", RefTag.TARGET, kind=RefKind.REQUEST, target="TCFIX-0748-REQUEST", target_type="EQP")
    result = resolve_target(draft, (draft,), text, _context(current, history), registration, {})
    assert (result.slot.source, result.slot.ref, result.slot.value) == (source, history.id, history.target)


# TC-0184, TC-0603, NP12A와 같은 형식 구조
@pytest.mark.parametrize(("question", "marker", "kind", "expected"), [
    ("결과를 표로 볼 수 있나요", "표로", FormatKind.LIST, FormatKind.LIST),
    ("검토 결과를 목록으로 뽑아줄래", "목록으로", FormatKind.LIST, FormatKind.LIST),
    ("상태마다 한 줄씩 들려주실래요", "한 줄씩", FormatKind.BRIEF, FormatKind.BRIEF),
    ("각 결과를 한 줄에 하나의 항목으로 보여 주세요", "한 줄에 하나의 항", FormatKind.LIST, FormatKind.LIST),
    ("작업 목록을 찾아 줘", "목록", FormatKind.LIST, None),
    ("최근 상태를 다시 보여 줘", "다시", FormatKind.RESTYLE, None),
    ("화면에서 목록으로 돌아왔을 때 실패가 여전한지 알려 줘", "목록으로", FormatKind.LIST, None),
])
def test_format_uses_grammatical_attachment(question: str, marker: str, kind: FormatKind,
                                           expected: FormatKind | None) -> None:
    text = _text(question, (marker, MentionType.FORMAT, FormatTerm(kind)))
    assert resolve_presentation(text, _context(), (), {}, registration=workflow("header")).slot.kind == expected


# TC-1079
@pytest.mark.parametrize("question", [
    "실패한 실행의 상태 값만 성공으로 바꿔 줘.",
    "지정한 설정의 값만 기본값으로 바꿔 줘.",
])
def test_write_value_modifier_is_not_answer_presentation(question: str) -> None:
    registration = workflow("tc")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    assert resolve_presentation(text, _context(), (), {}, registration=registration).slot.kind is None


@pytest.mark.parametrize(("question", "mood", "expected"), [
    ("건수를 알아보려는데 이력이 누락됐다면 나중에 알려 주세요", ClauseMood.CONDITION, {"count"}),
    ("건수와 이력을 요청해 주세요", ClauseMood.REQUEST, {"count", "communications"}),
])
def test_header_conditional_subject_is_not_an_additional_output(
    question: str, mood: ClauseMood, expected: set[str],
) -> None:
    registration = workflow("header")
    text = _text(question, _output("건수", "communications", "count"),
                 _output("이력", "communications", "communications"))
    text = replace(text, clauses=(replace(text.clauses[0], mood=mood),))
    draft = _draft(text, "communications")
    result = resolve_outputs(draft, (draft,), text, registration, {})
    assert {slot.name for slot in result.slot} == expected


@pytest.mark.parametrize(("alternative", "expected"), [
    ("있으면", "occurredAt"),
    ("다른 자료가 있으면", "communications"),
])
def test_missing_result_branch_keeps_the_output_of_the_presence_branch(alternative: str, expected: str) -> None:
    question = f"기록이 없으면 그렇게 표시하고, {alternative} 발생 시각을 알려 주세요"
    registration = workflow("header")
    text = _text(question, _output("기록", "communications", "communications"),
                 _output("발생 시각", "communications", "occurredAt"))
    parts = ("기록이 없으면", "그렇게 표시하고", alternative, "발생 시각을 알려 주세요")
    clauses = tuple(Clause(f"c{index}", _span(question, part),
                           ClauseMood.CONDITION if index % 2 else ClauseMood.REQUEST)
                    for index, part in enumerate(parts, 1))
    text = replace(text, clauses=clauses, mentions=(text.mentions[0], replace(text.mentions[1], clause="c4")))
    draft = _draft(text, "communications")
    assert tuple(slot.name for slot in resolve_outputs(draft, (draft,), text, registration, {}).slot) == (expected,)


def test_empty_result_description_does_not_set_overall_format() -> None:
    question = "기록이 없으면 빈 목록으로 표시하고, 기록이 있으면 건수를 알려 주세요"
    text = _text(question, ("목록으로", MentionType.FORMAT, FormatTerm(FormatKind.LIST)))
    clauses = (Clause("c1", _span(question, "기록이 없으면"), ClauseMood.CONDITION),
               Clause("c2", _span(question, "빈 목록으로 표시하고"), ClauseMood.REQUEST),
               Clause("c3", _span(question, "기록이 있으면 건수를 알려 주세요"), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses, mentions=(replace(text.mentions[0], clause="c2"),))
    assert resolve_presentation(text, _context(), (), {}, registration=workflow("header")).slot.kind is None


# TC-0606, TC-0721, TC-1138, TC-0642
@pytest.mark.parametrize(("case_id", "intent"), [
    ("TC-0606", "communications"), ("TC-0721", "demoScenario"),
    ("TC-1138", "demoScenario"), ("TC-0642", "operational"),
])
def test_a2_original_output_attachment_and_scope(case_id: str, intent: str) -> None:
    question, expected = _original_case(case_id)
    registration = workflow("tc")
    analysis = analyze(question, registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    draft, = (item for item in drafts if item.intent == intent)
    _, _, outputs = next(need for need in _read_needs(expected) if need[0] == intent)
    result = resolve_outputs(draft, drafts, analysis.text, registration, {})
    assert not result.points
    assert {slot.name for slot in result.slot} == set(outputs)


@pytest.mark.parametrize(("phrase", "outputs"), [
    ("시뮬레이터 실행 이력 전체를 보여 주세요", {"runId", "scenarioId", "mode", "runState", "createdAt"}),
    ("모든 데모 실행 기록을 보여 주세요", {"runId", "scenarioId", "mode", "runState", "createdAt"}),
    ("데모 실행 기록도 함께 보여 주세요", {"runId"}),
    ("데모 실행 ID만 보여 주세요", {"runId"}),
    ("데모 실행 기록에서 모드만 보여 주세요", {"mode"}),
])
def test_record_noun_requests_registered_row_fields(phrase: str, outputs: set[str]) -> None:
    registration = workflow("tc")
    analysis = analyze(f"EQP-13의 {phrase}", registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    draft, = (item for item in drafts if item.intent == "demoScenario")
    result = resolve_outputs(draft, drafts, analysis.text, registration, {})
    assert not result.points
    assert {slot.name for slot in result.slot} == outputs


@pytest.mark.parametrize(("phrase", "outputs"), [
    ("현재 작업 없이 운영 상태 값만 표시해 주세요", {"operationalState"}),
    ("운영 상태 빼고 작업 번호만 보여 주세요", {"activeWorks"}),
    ("운영 상태와 작업 번호를 함께 보여 주세요", {"activeWorks", "operationalState"}),
])
def test_output_exclusion_preserves_requested_coordinates(phrase: str, outputs: set[str]) -> None:
    registration = workflow("tc")
    text = analyze_text(f"EQP-21에서 {phrase}", registration, _SEOUL, _REFERENCE)
    draft = _draft(text, "operational")
    result = resolve_outputs(draft, (draft,), text, registration, {})
    assert not result.points
    assert {slot.name for slot in result.slot} == outputs


@pytest.mark.parametrize(("phrase", "outputs"), [
    ("처음 통신한 시각이랑 그 구간의 건수를 보여 주세요", {"occurredAt", "count"}),
    ("처음 통신한 시각과 그 시간에 해당하는 로그를 보여 주세요", {"occurredAt", "communications"}),
    ("처음 통신한 시각부터 오전 10시까지 통신 건수를 보여 주세요", {"count"}),
    ("처음 통신한 시각과 DEVICE-7의 건수를 보여 주세요", {"count"}),
])
def test_header_selected_value_only_joins_a_requested_output(phrase: str, outputs: set[str]) -> None:
    registration = workflow("header")
    text = analyze_text(f"DEVICE-6의 어제 오전 8시부터 9시까지 {phrase}", registration, _SEOUL, _REFERENCE)
    draft = _draft(text, "communications")
    result = resolve_outputs(draft, (draft,), text, registration, {})
    assert not result.points
    assert {slot.name for slot in result.slot} == outputs


# TC-0711, TC-0842, TC-0864
@pytest.mark.parametrize(("case_id", "intent", "value"), [
    ("TC-0711", "connection", "ETCH-VINE"), ("TC-0842", "registration", "PUNCH-GREEN"),
    ("TC-0864", "connection", None),
])
def test_a2_original_target_scope(case_id: str, intent: str, value: str | None) -> None:
    question, _ = _original_case(case_id)
    registration = workflow("tc")
    analysis = analyze(question, registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    draft, = (item for item in drafts if item.intent == intent)
    result = resolve_target(draft, drafts, analysis.text, _context(), registration, {})
    assert result.slot.value == value
    assert result.slot.source == (Source.EXPLICIT if value else Source.NONE)


# TC-0141, TC-0264, TC-0763, TC-0877
@pytest.mark.parametrize(("case_id", "intent", "outputs"), [
    ("TC-0141", "demoScenario", {"mode", "runState", "runId"}),
    ("TC-0264", "communications", {"communications", "occurredAt"}),
    ("TC-0763", "communications", {"occurredAt"}),
    ("TC-0877", "communications", {"occurredAt"}),
])
def test_a3_original_outputs(case_id: str, intent: str, outputs: set[str]) -> None:
    question, _ = _original_case(case_id)
    registration = workflow("tc")
    analysis = analyze(question, registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    relevant = [draft for draft in drafts if draft.intent == intent and
                (case_id not in {"TC-0763", "TC-0877"} or draft.origin == Origin.PRODUCER)]
    assert len(relevant) == (2 if case_id == "TC-0763" else 1)
    for draft in relevant:
        result = resolve_outputs(draft, drafts, analysis.text, registration, {})
        assert not result.points
        assert {item.name for item in result.slot} == outputs


# TC-0599, TC-0781, TC-0838, TC-0884
@pytest.mark.parametrize(("case_id", "intent", "clause", "expected"), [
    ("TC-0599", "investigate", "c3", "EQP-IM11"),
    ("TC-0781", "communications", "c1", "LASER-GRANITE"),
    ("TC-0838", "dlq", "c2", "ETCH-RILL"),
    ("TC-0884", "communications", "c2", "DRY-EMBER"),
    ("TC-0884", "modelDefinition", "c2", "DRY-EMBER"),
])
def test_a3_original_target(case_id: str, intent: str, clause: str, expected: str) -> None:
    question, _ = _original_case(case_id)
    registration = workflow("tc")
    analysis = analyze(question, registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    draft, = (item for item in drafts if item.intent == intent and item.clause == clause
              and item.origin == Origin.TERM)
    result = resolve_target(draft, drafts, analysis.text, _context(), registration, {})
    assert result.slot.source == Source.EXPLICIT
    assert result.slot.value == expected


@pytest.mark.parametrize(("question", "answer"), [
    ("DEVICE-61의 통신 건수를 묻던 건 어제로 정할게요.", "r1"),
    ("DEVICE-62의 통신 건수를 묻던 건 그저께로 정할게요.", "r2"),
    ("DEVICE-63의 통신 건수를 묻던 건 어제로 정할게요.", None),
])
def test_header_resume_topic_narrows_approved_target(question: str, answer: str | None) -> None:
    registration = workflow("header")
    text = analyze_text(question, registration, _SEOUL, _REFERENCE)
    draft = _draft(text, "communications")
    refs = tuple(_ref(f"r{index}", RefTag.RESUME, target=f"DEVICE-{60 + index}",
                      intent="communications", missing=("period",)) for index in (1, 2))
    result = resolve_resume(draft, text, _context(*refs), {}, registration=registration)
    assert result.slot.ref == answer
    assert result.slot.status == (SlotStatus.FIXED if answer else SlotStatus.UNRESOLVED)


@pytest.mark.parametrize(("question", "value"), [
    ("LINE-6의 어제 DLQ를 보여 주세요. 어제 통신 건수도 보여 주세요.", "LINE-6"),
    ("DLQ 말고 통신 기록을 보고 싶어요. LINE-6의 통신 기록을 펼쳐 주세요.", "LINE-6"),
    ("DLQ 말고 통신 기록을 보고 싶어요. LINE-6의 DLQ를 펼쳐 주세요.", None),
    ("LINE-6의 어제 DLQ를 보여 주세요. 장비를 아직 정하지 못했지만 통신 건수도 보여 주세요.", None),
    ("LINE-6과 LINE-7의 어제 DLQ를 보여 주세요. 어제 통신 건수도 보여 주세요.", None),
])
def test_header_target_carries_only_with_matching_scope(question: str, value: str | None) -> None:
    registration = workflow("header")
    analysis = analyze(question, registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    draft = next(item for item in drafts if item.intent == "communications")
    result = resolve_target(draft, drafts, analysis.text, _context(), registration, {})
    assert result.slot.value == value


@pytest.mark.parametrize(("phrase", "token", "outputs"), [
    ("어느 ID에 속하는지도 알려 주세요", "어느 ID", {"runId", "mode"}),
    ("어떤 ID와 일치하는지 보여 주세요", "ID", {"runId", "mode"}),
    ("실행 ID에서 확인한 모드만 보여 주세요", "실행 ID", {"mode"}),
])
def test_relational_request_preserves_the_queried_field(
    phrase: str, token: str, outputs: set[str],
) -> None:
    if "모드" not in phrase:
        phrase = f"모드가 {phrase}"
    text = _text(phrase, _output(token, "demoScenario", "runId"), _output("모드", "demoScenario", "mode"))
    draft = _draft(text, "demoScenario")
    assert {item.name for item in resolve_outputs(draft, (draft,), text, workflow("tc"), {}).slot} == outputs


@pytest.mark.parametrize(("phrase", "expected"), [
    ("같은 시각의 이벤트를 볼 수 있나요", {"communications", "occurredAt"}),
    ("동일한 시각의 이벤트를 보여 주세요", {"communications", "occurredAt"}),
    ("같은 시각의 이벤트 건수만 보여 주세요", {"count"}),
])
def test_header_timestamp_equality_preserves_row_and_time_evidence(phrase: str, expected: set[str]) -> None:
    question = f"DEVICE-11의 기간 끝과 {phrase}"
    labels = [_output("시각", "communications", "occurredAt"), _output("이벤트", "communications", "communications")]
    if "건수" in phrase:
        labels.append(_output("건수", "communications", "count"))
    text = _text(question, *labels)
    draft = _draft(text, "communications")
    result = resolve_outputs(draft, (draft,), text, workflow("header"), {})
    assert not result.points
    assert {item.name for item in result.slot} == expected


@pytest.mark.parametrize(("lead", "suffix", "expected"), [
    ("DEVICE-41의 어제 통신 내역에서", "처음 통신한 시각", {"occurredAt"}),
    ("LINE-42의 그저께 통신 기록에서", "마지막으로 통신한 시각", {"occurredAt"}),
])
def test_header_producer_uses_registered_value_output(lead: str, suffix: str, expected: set[str]) -> None:
    registration = workflow("header")
    text = analyze_text(f"{lead} {suffix}을 알려 주세요.", registration, _SEOUL, _REFERENCE)
    value, = text.of_type(MentionType.VALUE)
    draft = replace(_draft(text, "communications", value.id), origin=Origin.PRODUCER)
    result = resolve_outputs(draft, (draft,), text, registration, {})
    assert not result.points
    assert {item.name for item in result.slot} == expected


@pytest.mark.parametrize(("query", "value"), [
    ("그때부터 오전 11시까지 DLQ 항목을 보여 주세요.", "DEVICE-24"),
    ("첫 시각의 3분 전부터 오전 11시까지 DLQ 항목을 보여 주세요.", "DEVICE-24"),
    ("그때부터 오전 11시까지 DEVICE-25의 DLQ 항목을 보여 주세요.", "DEVICE-25"),
    ("오전 10시부터 11시까지 DLQ 항목을 보여 주세요.", None),
])
def test_header_consumer_requires_a_link_to_share_the_producer_target(query: str, value: str | None) -> None:
    registration = workflow("header")
    question = f"DEVICE-24의 어제 오전 9시부터 10시 사이에 처음 통신한 시각을 알려 주세요. {query}"
    analysis = analyze(question, registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    draft, = (item for item in drafts if item.intent == "dlq")
    assert resolve_target(draft, drafts, analysis.text, _context(), registration, {}).slot.value == value


@pytest.mark.parametrize(("lead", "question", "expected"), [
    ("EQP-F71에서 서로 다른 오류", "어디까지 같은 사건인지 조사해 주세요", "EQP-F71"),
    ("EQP-F72에서 두 오류", "같은 원인인지 조사해 주세요", "EQP-F72"),
    ("EQP-F72와 EQP-F73에서 두 오류", "같은 원인인지 조사해 주세요", None),
])
def test_investigation_inherits_only_a_unique_target_in_the_report(
    lead: str, question: str, expected: str | None,
) -> None:
    report = "이어서 영향이 신고됐습니다"
    text = analyze_text(f"{lead}, {report}. {question}", workflow("tc"), _SEOUL, _REFERENCE)
    parts = (lead, report, question)
    clauses = tuple(Clause(f"c{index}", _span(text.question, part),
                           ClauseMood.BACKGROUND if index == 2 else ClauseMood.REQUEST)
                    for index, part in enumerate(parts, 1))
    mentions = tuple(replace(item, clause=next(clause.id for clause in clauses if clause.span.covers(item.span)))
                     for item in text.of_type(MentionType.TARGET))
    text = replace(text, clauses=clauses, mentions=mentions, non_requests=())
    draft = Draft("S1", "investigate", (), "c3", clauses[2].span, Origin.TERM)
    assert resolve_target(draft, (draft,), text, _context(), workflow("tc"), {}).slot.value == expected


# TC-0860
def test_original_resume_targets_the_named_open_requirement() -> None:
    question, _ = _original_case("TC-0860")
    registration = workflow("tc")
    refs = tuple(_ref(id_, RefTag.RESUME, target=value, intent="communications", missing=("period",))
                 for id_, value in (("r1", "VENT-ASH"), ("r2", "VENT-COPPER")))
    context = _context(*refs)
    analysis = analyze(question, registration, context, frozenset(DecisionType))
    draft, = (item.draft for item in analysis.candidates if item.draft.intent == "communications")
    assert resolve_resume(draft, analysis.text, context, {}, registration=registration).slot.ref == "r1"


# TC-0196
def test_selected_value_can_modify_an_event_instead_of_replacing_its_outputs() -> None:
    question, _ = _original_case("TC-0196")
    registration = workflow("tc")
    analysis = analyze(question, registration, _context(), frozenset(DecisionType))
    drafts = tuple(item.draft for item in analysis.candidates)
    draft, = (item for item in drafts if item.intent == "communications")
    result = resolve_outputs(draft, drafts, analysis.text, registration, {})
    assert not result.points
    assert {item.name for item in result.slot} == {"communications", "occurredAt"}
