from dataclasses import replace
from datetime import UTC, datetime

import pytest
from conftest import workflow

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
    ContextRef,
    DecidedBy,
    DecisionType,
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
    return ApprovedContext(refs, "Asia/Seoul", datetime(2026, 12, 16, tzinfo=UTC))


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


@pytest.mark.parametrize(("intent", "status_with_target"), [
    ("permissions", SlotStatus.INVALID), ("howTo", SlotStatus.INVALID), ("CLARIFY", SlotStatus.INVALID),
])
def test_intents_without_target(intent: str, status_with_target: SlotStatus) -> None:
    registration = workflow("tc")
    text = _text("확인해 줘")
    draft = _draft(text, intent)
    assert resolve_target(draft, (draft,), text, _context(), registration, {}).slot.status == SlotStatus.ABSENT
    text = _text("EQP-1 확인해 줘", _target("EQP-1", TargetKind.EXPLICIT, "EQP-1"))
    draft = _draft(text, intent, "m1")
    assert resolve_target(draft, (draft,), text, _context(), registration, {}).slot.status == status_with_target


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
        result = resolve_resume(draft, text, _context(*refs), {})
        assert (result.slot.value, result.slot.ref, result.slot.status) == ("n2", "n2", SlotStatus.FIXED)
    ambiguous_intent = replace(first, intent="registration")
    start, continuation = question.split(". ")
    clauses = (Clause("c1", _span(question, start), ClauseMood.BACKGROUND),
               Clause("c2", _span(question, continuation), ClauseMood.REQUEST))
    text = replace(text, clauses=clauses, mentions=(*text.mentions[:2], replace(text.mentions[2], clause="c2")))
    draft = replace(draft, clause="c2", span=clauses[1].span)
    result = resolve_resume(draft, text, _context(ambiguous_intent, second), {})
    assert (result.slot.value, result.slot.ref, result.slot.status) == ("n2", "n2", SlotStatus.FIXED)


def test_resume_missing_target_and_short_reply() -> None:
    # TC-0697
    first = _ref("n1", RefTag.RESUME, intent="connection", missing=("target",))
    second = _ref("n2", RefTag.RESUME, intent="registration", missing=("target",))
    question = "빠진 설비는 BAKE-HELIUM이에요. 그 설비로 마저 확인해 주시겠어요?"
    text = _text(question, _target("BAKE-HELIUM", TargetKind.EXPLICIT, "BAKE-HELIUM"),
                 ("마저 확인", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.RESUME, None, None)))
    result = resolve_resume(_draft(text, "CLARIFY"), text, _context(first, second), {})
    assert (result.slot.status, result.points) == (SlotStatus.UNRESOLVED, ())
    text = _text("EQP-1이요", _target("EQP-1", TargetKind.EXPLICIT, "EQP-1"))
    result = resolve_resume(_draft(text, "connection"), text, _context(first), {})
    assert (result.slot.value, result.slot.decided_by) == ("n1", DecidedBy.SERVER_UNIQUE)


def test_resume_topic_choice_round_trip() -> None:
    question = "앞에서 못 끝낸 설비 건을 이어서 확인해 주세요"
    topic = _span(question, "설비")
    text = _text(question, ("못 끝낸 설비 건", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.RESUME, None, topic)))
    draft = _draft(text, "CLARIFY")
    context = _context(_ref("n1", RefTag.RESUME, intent="connection", missing=("target",)),
                       _ref("n2", RefTag.RESUME, intent="registration", missing=("target",)),
                       _ref("n3", RefTag.RESUME, intent="communications", missing=("period",)))
    result = resolve_resume(draft, text, context, {})
    point, = result.points
    assert (point.key, point.type) == ("S1/resume", DecisionType.REFERENCE)
    assert tuple(option.value for option in point.options) == ("n1", "n2", NONE_OPTION)
    result = resolve_resume(draft, text, context, {point.key: ("n2",)})
    assert (result.slot.value, result.slot.status, result.slot.decided_by) == (
        "n2", SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE)
    assert not result.points
    result = resolve_resume(draft, text, context, {point.key: (NONE_OPTION,)})
    assert (result.slot.status, result.slot.decided_by) == (SlotStatus.UNRESOLVED, DecidedBy.MODEL_CHOICE)
    result = resolve_resume(draft, text, _context(*context.refs[:2]), {})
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
    result = resolve_resume(_draft(text, "permissions"), text, context, {})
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
    result = resolve_presentation(text, context, (), {})
    assert result.slot.pure and result.slot.kind == FormatKind.LIST
    assert (result.slot.answer.value, result.slot.answer.source, result.slot.answer.status) == (
        "a1", Source.HISTORY, SlotStatus.FIXED)
    result = resolve_presentation(_text("권한을 알려줘"), context, (), {})
    assert result.slot.kind is None and not result.slot.pure
    assert result.slot.answer.status == SlotStatus.ABSENT


def test_answer_topic_round_trip() -> None:
    # TC-0646
    question = "앞의 답들 중 DLQ 조회 방법을 설명한 답만 골라 세 줄 이내로 줄여 주시겠어요?"
    topic = "DLQ 조회 방법을 설명한"
    text = _text(question, ("앞의 답들", MentionType.REFERENCE, ReferenceTerm(ReferenceKind.ANSWER, None, None)),
                 (topic + " 답", MentionType.REFERENCE,
                            ReferenceTerm(ReferenceKind.ANSWER, None, _span(question, topic))),
                 ("세 줄 이내", MentionType.FORMAT, FormatTerm(FormatKind.BRIEF)))
    how = _ref("a1", RefTag.ANSWER, answer_intents=("howTo",))
    unrelated = _ref("a2", RefTag.ANSWER, answer_intents=("registration",))
    explain = _ref("a3", RefTag.ANSWER, answer_intents=("explain",))
    result = resolve_presentation(text, _context(how, unrelated), (), {})
    assert result.slot.pure and result.slot.answer.value == "a1"
    assert not resolve_presentation(text, _context(how), (_draft(text, "permissions"),), {}).slot.pure
    assert resolve_presentation(text, _context(unrelated), (), {}).slot.answer.status == SlotStatus.UNRESOLVED
    context = _context(how, unrelated, explain)
    result = resolve_presentation(text, context, (), {})
    point, = result.points
    assert (point.key, point.type, point.multiple) == ("presentation/answer", DecisionType.REFERENCE, False)
    assert tuple(option.value for option in point.options) == ("a1", "a3", NONE_OPTION)
    result = resolve_presentation(text, context, (), {point.key: ("a3",)})
    assert (result.slot.answer.value, result.slot.answer.status, result.slot.answer.decided_by) == (
        "a3", SlotStatus.CHOSEN, DecidedBy.MODEL_CHOICE)
    assert not result.points
    result = resolve_presentation(text, context, (), {point.key: (NONE_OPTION,)})
    assert result.slot.answer.status == SlotStatus.UNRESOLVED
