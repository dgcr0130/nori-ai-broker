import json
from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from conftest import workflow
from jsonschema import Draft202012Validator

from nori_ai_broker.execution import _classification_input, _classification_request
from nori_ai_broker.json_codec import canonical_json
from nori_ai_broker.model_contract import ModelInputError, ModelProfile
from nori_ai_broker.understanding.candidates import analyze
from nori_ai_broker.understanding.model_io import VerdictError, _enum, build_request, parse_verdict
from nori_ai_broker.wire import mask_text
from nori_ai_broker.understanding.types import (
    KEEP,
    NONE_OPTION,
    NOT_REQUEST,
    SPECIAL_INTENTS,
    Analysis,
    ApprovedContext,
    Candidate,
    CandidateVerdict,
    Clause,
    ClauseMood,
    ContextRef,
    CoverageVerdict,
    DecisionPoint,
    DecisionType,
    Draft,
    ExtraVerdict,
    IntentTerm,
    JsonValue,
    Mention,
    MentionType,
    ModelRequest,
    NeedKind,
    NonRequest,
    NonRequestReason,
    Option,
    Origin,
    OutputState,
    OutputTerm,
    ParseStatus,
    PeriodEdge,
    PeriodKind,
    PeriodTerm,
    PointVerdict,
    RefKind,
    RefTag,
    Span,
    TargetKind,
    TargetTerm,
    TextAnalysis,
    UncoveredClause,
    Verdict,
)


def _point(
    key: str, kind: DecisionType, subject: str, choices: tuple[str, ...], *, multiple: bool = False
) -> DecisionPoint:
    options = tuple(Option(value, f"{value} 설명") for value in (*choices, NONE_OPTION))
    return DecisionPoint(key, kind, subject, "원문에 근거해 골라 주세요.", options, multiple)


def _empty(question: str = "") -> Analysis:
    context = ApprovedContext((), ZoneInfo("Asia/Seoul"), datetime(2026, 12, 16, tzinfo=UTC))
    return Analysis(TextAnalysis(question, (), (), ()), context, (), (), (), 5, ())


def _fits(_: ModelRequest) -> bool:
    return True


@pytest.fixture
def analysis() -> Analysis:
    # TC-0110과 TC-0148의 질문을 이어 붙여 후보와 미대응 절을 함께 검증합니다.
    first = "제 계정에서 지난달에 부여돼 있던 COMM_LOG_READ 권한을 당시 기준으로 조회할 수 있나요?"
    second = "설비 EQP-F604의 모델에 등록된 워크플로와 대응 메시지를 쌍으로 확인해 주실래요?"
    third = "이미 처리한 권한 변경은 빼고 통신 기록도 보여 주세요."
    second_end = len(first) + 1 + len(second)
    question = f"{first} {second} {third}"
    clauses = (
        Clause("c1", Span(0, len(first)), ClauseMood.REQUEST),
        Clause("c2", Span(len(first) + 1, second_end), ClauseMood.REQUEST),
        Clause("c3", Span(second_end + 1, len(question)), ClauseMood.REQUEST),
    )
    permission = question.index("권한")
    workflow_name = question.index("워크플로")
    communications = question.index("통신 기록")
    excluded = question.index("권한 변경")
    mentions = (
        Mention("m1", MentionType.INTENT, Span(permission, permission + 2), "c1", IntentTerm(("permissions",))),
        Mention("m2", MentionType.INTENT, Span(workflow_name, workflow_name + 4), "c2", IntentTerm(("flows",))),
        Mention("m3", MentionType.INTENT, Span(communications, communications + 5), "c3",
                IntentTerm(("communications",))),
        Mention("m4", MentionType.INTENT, Span(excluded, excluded + 5), "c3", IntentTerm(("permissions",))),
    )
    non_request = NonRequest(Span(excluded, excluded + 5), NonRequestReason.EXCLUDED, "c3", ("m4",))
    draft = Draft("S7", "permissions", ("m1",), "c1", clauses[0].span, Origin.TERM)
    candidate = Candidate(
        draft, _point("S7/judgement", DecisionType.CANDIDATE, "S7", (KEEP, NOT_REQUEST, "OUT_OF_SCOPE")),
        ("본인 권한은 현재 활성 목록만 조회합니다.",),
    )
    uncovered = UncoveredClause(
        "U1", "c2", clauses[1].span, _point("U1/judge", DecisionType.UNCOVERED, "U1", ("flows", "explain")),
        (("flows", ("workflowName", "messageName")), ("explain", ("guidance",))),
    )
    points = (
        _point("U1/outputs", DecisionType.OUTPUTS, "U1", ("workflowName", "messageName"), multiple=True),
        _point("U1/ref", DecisionType.REFERENCE, "U1", ("h1",)),
    )
    ref = ContextRef("h1", RefKind.HISTORY, RefTag.ANSWER, None, "이력 비공개 값", None,
                     None, (), (), (), 1)
    empty = _empty(question)
    return Analysis(
        TextAnalysis(question, clauses, mentions, (non_request,)), replace(empty.context, refs=(ref,)),
        (candidate,), (uncovered,), points, 1, ("S7/미승인",),
    )


def _raw() -> dict[str, JsonValue]:
    return {
        "a_verdicts": {"S01": {"b_choice": "OUT_OF_SCOPE"}},
        "b_coverage": {"U01": {"b_choice": "flows", "c_outputs": ["workflowName", "messageName"]}},
        "c_points": {"D01": {"b_choice": ["workflowName", "messageName"]}, "D02": {"b_choice": ["h1"]}},
        "d_extra": [{"a_anchor": "m3", "b_kind": "READ", "c_intent": "flows"}],
    }


def _object(value: JsonValue) -> dict[str, JsonValue]:
    assert isinstance(value, dict)
    return value


def _array(value: JsonValue) -> list[JsonValue]:
    assert isinstance(value, list)
    return value


def _assert_supported_schema(schema: JsonValue) -> None:
    node = _object(schema)
    if "enum" in node:
        assert _array(node["enum"])
    for child in _object(node.get("properties", {})).values():
        _assert_supported_schema(child)
    if "items" in node:
        _assert_supported_schema(node["items"])


def test_document_quotes_evidence_and_lists_choices_in_schema_order(analysis: Analysis) -> None:
    registration = workflow("tc")
    request = build_request(analysis, registration, _fits)
    candidate = analysis.candidates[0]
    covered = analysis.uncovered[0]
    assert request.text.startswith(f"질문: «{analysis.text.question}»\n\n[시스템 기능]")
    assert (f"- S01 「{candidate.draft.span.text(analysis.text.question)}」: 후보 permissions. "
            "참고: 본인 권한은 현재 활성 목록만 조회합니다. 선택지: "
            "KEEP(permissions 그대로), NOT_REQUEST, OUT_OF_SCOPE, NONE") in request.text
    assert (f"- U01 「{covered.span.text(analysis.text.question)}」: 선택지: "
            "flows, explain, NONE") in request.text
    assert "m3「통신 기록」" in request.text
    assert "m4「" not in request.text
    assert "이력 비공개 값" not in request.text
    assert "S7/미승인" not in request.text
    output = registration.intents["flows"].outputs["workflowName"]
    assert f"workflowName({output.description})" in request.text
    assert _classification_input(request)["text"] == request.text


def test_overlapping_candidate_and_coverage_both_show_the_peer(analysis: Analysis) -> None:
    first = analysis.candidates[0]
    second = replace(first, draft=replace(first.draft, id="S8"))
    clause = replace(analysis.uncovered[0], span=first.draft.span)
    source = replace(analysis, candidates=(first, second), uncovered=(clause,))
    text = build_request(source, workflow("tc"), _fits).text
    assert "(S02와 겹침): 후보" in text
    assert "(S01와 겹침): 후보" in text
    assert "(S01·S02와 겹침): 선택지" in text


def _profile() -> ModelProfile:
    return ModelProfile.model_validate({
        "transport": "vllm-openai", "role": "classification", "endpoint": "qwen", "quality": "validated",
        "model": "chat-model", "tokenizer": "test-tokenizer", "template": "test-template",
        "timeout_seconds": 5, "input_tokens": 7168, "output_tokens": 2048, "context_tokens": 9216,
        "evidence_tokens": 0, "template_token_overhead": 128, "prompt": "질문을 분류합니다.",
        "output_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    })


def _incident_analysis() -> Analysis:
    question = "어제 EQP-TEST62에 장애가 있었습니다. 원인을 찾아 주시겠어요?"
    boundary = question.index("원인")
    clauses = (Clause("c1", Span(0, boundary - 1), ClauseMood.BACKGROUND),
               Clause("c2", Span(boundary, len(question)), ClauseMood.REQUEST))
    start = datetime(2026, 12, 15, tzinfo=UTC)
    end = datetime(2026, 12, 16, tzinfo=UTC)
    target_start = question.index("EQP-")
    mentions = (Mention("m1", MentionType.PERIOD, Span(0, 2), "c1",
                        PeriodTerm(PeriodKind.EXPLICIT, PeriodEdge.WINDOW, ParseStatus.VALUE, start, end, None)),
                Mention("m2", MentionType.TARGET, Span(target_start, target_start + len("EQP-TEST62")), "c1",
                        TargetTerm(TargetKind.EXPLICIT, "EQP", "EQP-TEST62", None)))
    registration = workflow("tc")
    choices = (*registration.intents, *SPECIAL_INTENTS, NOT_REQUEST)
    uncovered = UncoveredClause("U1", "c2", clauses[1].span, _point("U1/judgement", DecisionType.UNCOVERED, "U1", choices),
                                tuple((name, tuple(rule.outputs)) for name, rule in registration.intents.items()))
    return replace(_empty(question), text=TextAnalysis(question, clauses, mentions, ()), uncovered=(uncovered,))


@pytest.mark.parametrize("owner", ["tc", "other-system"])
def test_incident_request_keeps_baseline_topics_and_saved_flat_schema(owner: str) -> None:
    source, registry = _incident_analysis(), workflow("tc")
    profile = _profile()
    flat = _classification_request(source, registry, (profile,))
    typed = _classification_request(source, registry, (profile,), owner_system=owner)
    assert typed != flat
    assert [line for line in typed.text.splitlines() if "문서 주제:" in line] == [
        line for line in flat.text.splitlines() if "문서 주제:" in line]
    fields = typed.schema["properties"]["b_coverage"]["properties"]["U01"]
    assert fields["required"] == ["a_scope", "b_purpose", "c_read_intent", "d_outputs"]
    assert fields["properties"]["a_scope"]["enum"] == [owner.upper(), "OTHER", "UNKNOWN", "HELP"]
    assert _classification_request(source, registry, (profile,), owner_system=owner, stored_schema=flat.schema) == flat
    assert _classification_request(source, registry, (profile,), owner_system=owner, stored_schema=typed.schema) == typed
    _, body, _ = profile.prepare(_classification_input(typed))
    assert body["n"] == 1 and body["stream"] is False


def test_incident_request_falls_back_to_original_budgeted_body(monkeypatch) -> None:
    source, registry, profile = _incident_analysis(), workflow("tc"), _profile()
    flat = _classification_request(source, registry, (profile,))
    original = ModelProfile.prepare

    def prepare(self, data):
        if "a_scope" in data["schema"]["properties"]["b_coverage"]["properties"]["U01"]["properties"]:
            raise ModelInputError("모델 입력 토큰 한도를 넘었습니다")
        return original(self, data)

    monkeypatch.setattr(ModelProfile, "prepare", prepare)
    assert _classification_request(source, registry, (profile,), owner_system="tc") == flat


@pytest.mark.parametrize("mutation", ["no_background", "invalid_target", "missing_period", "missing_route", "wrong_action", "point", "multiple"])
def test_incident_gate_preserves_flat_contract_outside_proven_conditions(mutation: str) -> None:
    source, registry = _incident_analysis(), workflow("tc")
    if mutation == "no_background":
        source = replace(source, text=replace(source.text, clauses=(replace(source.text.clauses[0], mood=ClauseMood.CONDITION),
                                                                     source.text.clauses[1])))
    elif mutation == "invalid_target":
        source = replace(source, text=replace(source.text, mentions=(source.text.mentions[0], replace(
            source.text.mentions[1], payload=TargetTerm(TargetKind.EXPLICIT, "EQP", "invalid", None)))))
    elif mutation == "missing_period":
        source = replace(source, text=replace(source.text, mentions=source.text.mentions[1:]))
    elif mutation == "missing_route":
        registry = replace(registry, intents={k: v for k, v in registry.intents.items() if k != "investigate"})
    elif mutation == "wrong_action":
        registry = replace(registry, intents=dict(registry.intents) | {"investigate": replace(registry.intents["investigate"], action="READ")})
    elif mutation == "point":
        source = replace(source, points=(_point("U1/outputs", DecisionType.OUTPUTS, "U1", ("count",)),))
    else:
        source = replace(source, uncovered=(*source.uncovered, replace(source.uncovered[0], id="U2")))
    profile = _profile()
    assert _classification_request(source, registry, (profile,), owner_system="tc") == _classification_request(source, registry, (profile,))


@pytest.mark.parametrize("scope,purpose,route,outputs,expected,expected_outputs", [
    ("TC", "INVESTIGATE", "NONE", [], "investigate", ()),
    ("TC", "READ", "connection", ["connectionState"], "connection", ("connectionState",)),
    ("TC", "READ", "NONE", [], "CLARIFY", ()),
    ("OTHER", "READ", "connection", ["connectionState"], "OUT_OF_SCOPE", ()),
    ("UNKNOWN", "INVESTIGATE", "NONE", [], "CLARIFY", ()),
    ("HELP", "WRITE", "NONE", [], "GENERAL_HELP", ()),
    ("TC", "WRITE", "NONE", [], "UNSUPPORTED", ()),
    ("TC", "ADMIN_HOW_TO", "NONE", [], "adminHowTo", ()),
])
def test_incident_decode_validates_and_preserves_existing_coverage(scope, purpose, route, outputs, expected, expected_outputs) -> None:
    source, registry = _incident_analysis(), workflow("tc")
    request = _classification_request(source, registry, (_profile(),), owner_system="tc")
    raw = {"a_verdicts": {}, "b_coverage": {"U01": {"a_scope": scope, "b_purpose": purpose,
            "c_read_intent": route, "d_outputs": outputs}}, "c_points": {}, "d_extra": []}
    verdict = parse_verdict(raw, source, registry, request=request)
    assert verdict.coverage == (CoverageVerdict("U1", expected, expected_outputs),)
    # 원래 출력 계약은 유지되고 typed 입력에 flat 응답을 섞을 수 없습니다.
    flat = raw | {"b_coverage": {"U01": {"b_choice": expected, "c_outputs": list(expected_outputs)}}}
    assert parse_verdict(flat, source, registry) == verdict
    with pytest.raises(VerdictError):
        parse_verdict(flat, source, registry, request=request)


@pytest.mark.parametrize("field,value", [("a_scope", "OTHER_SYSTEM"), ("b_purpose", "UNKNOWN"),
                                         ("c_read_intent", "investigate"), ("d_outputs", ["imaginary"]),
                                         ("d_extra", [{"a_anchor": "unknown", "b_kind": "READ", "c_intent": "connection"}])])
def test_incident_decode_rejects_invalid_typed_schema(field, value) -> None:
    source, registry = _incident_analysis(), workflow("tc")
    request = _classification_request(source, registry, (_profile(),), owner_system="tc")
    fields = {"a_scope": "TC", "b_purpose": "INVESTIGATE", "c_read_intent": "NONE", "d_outputs": []}
    raw = {"a_verdicts": {}, "b_coverage": {"U01": fields}, "c_points": {}, "d_extra": []}
    (raw if field == "d_extra" else fields)[field] = value
    with pytest.raises(VerdictError):
        parse_verdict(raw, source, registry, request=request)


def test_header_request_fits_and_uses_only_registered_intents_and_outputs() -> None:
    registration = workflow("header")
    profile = _profile()
    base = _empty("어제 DEVICE-15의 통신 기록과 DLQ 건수를 보여 주세요.")
    header = analyze(base.text.question, registration, base.context, frozenset(DecisionType))
    request = _classification_request(header, registration, (profile,))
    profile.prepare(_classification_input(request))
    _assert_supported_schema(request.schema)
    assert request.text.startswith(f"질문: «{base.text.question}»")
    assert "[시스템 기능]" in request.text
    assert "방법·절차·뜻을 묻는 것은 )" not in request.text
    definitions = request.text.split("[공통 선택지 뜻]")[0].splitlines()
    names = {line.split()[1] for line in definitions if line.startswith("- ")}
    assert names and names <= registration.intents.keys()
    for name in names:
        assert registration.intents[name].description in request.text


def test_large_request_fits_after_shortening_fixed_instructions() -> None:
    # TC-0803
    question = (
        "BAKE-MANGROVE의 마지막 연결 상태와 참조로 등록된 포트, TC 사용자 화면에서 모델을 확인하는 방법, "
        "현재 LOT, 그 설비 모델에 정의된 MES 메시지 종류가 궁금한데 같이 정리할 수 있나요?"
    )
    registration = workflow("tc")
    source = analyze(question, registration, _empty().context, frozenset(DecisionType))
    full = build_request(source, registration, _fits)
    compact = _classification_request(source, registration, (_profile(),))
    assert compact.schema == full.schema
    assert len(compact.text.encode()) < len(full.text.encode())
    assert compact.text.startswith(f"질문: «{question}»")
    # 압축은 머리말·뜻·기능 한계 문구와 문서 주제만 줄이고 판정 항목 줄은 그대로 둡니다.
    assert [line for line in compact.text.splitlines() if line.startswith(("- S", "- U", "- D"))] == [
        line for line in full.text.splitlines() if line.startswith(("- S", "- U", "- D"))
    ]
    assert "기간 지정 불가." in compact.text


def test_schema_order_matches_canonical_bytes_for_double_digit_ids(analysis: Analysis) -> None:
    registration = workflow("tc")
    source = analysis.candidates[0]
    candidates = tuple(
        replace(source, draft=replace(source.draft, id=f"S{index}")) for index in range(1, 12)
    )
    uncovered = tuple(replace(analysis.uncovered[0], id=f"U{index}") for index in range(11, 0, -1))
    points = tuple(replace(analysis.points[0], key=f"S{index}/outputs") for index in range(1, 12))
    expanded = replace(analysis, candidates=candidates, uncovered=uncovered, points=points)
    request = build_request(expanded, registration, _fits)
    Draft202012Validator.check_schema(request.schema)
    ordered = json.dumps(request.schema, ensure_ascii=False, separators=(",", ":")).encode()
    assert ordered == canonical_json(request.schema)
    properties = _object(request.schema["properties"])
    assert list(properties) == ["a_verdicts", "b_coverage", "c_points", "d_extra"]
    for field, prefix in (("a_verdicts", "S"), ("b_coverage", "U"), ("c_points", "D")):
        expected = [f"{prefix}{index:02}" for index in range(1, 12)]
        field_schema = _object(properties[field])
        assert list(_object(field_schema["properties"])) == field_schema["required"] == expected
    raw: dict[str, JsonValue] = {
        "a_verdicts": {f"S{index:02}": {"b_choice": KEEP} for index in range(1, 12)},
        "b_coverage": {f"U{index:02}": {"b_choice": "flows", "c_outputs": []} for index in range(1, 12)},
        "c_points": {f"D{index:02}": {"b_choice": [NONE_OPTION]} for index in range(1, 12)},
        "d_extra": [],
    }
    Draft202012Validator(request.schema).validate(raw)
    verdict = parse_verdict(raw, expanded, registration)
    assert [item.ref for item in verdict.coverage] == [item.id for item in uncovered]
    assert [item.ref for item in verdict.points] == [f"D{index}" for index in range(1, 12)]


def test_local_clarify_omits_candidate_and_coverage_from_the_model(analysis: Analysis) -> None:
    registration = workflow("tc")
    asked_candidate = replace(analysis.candidates[0], draft=replace(analysis.candidates[0].draft, id="S8"))
    asked_coverage = replace(
        analysis.uncovered[0], id="U2",
        judgement=replace(analysis.uncovered[0].judgement, key="U2/confirmed"),
    )
    analysis = replace(
        analysis,
        candidates=(*analysis.candidates, asked_candidate),
        uncovered=(*analysis.uncovered, asked_coverage),
        local_clarify=("S7/judgement", analysis.uncovered[0].judgement.key),
    )
    request = build_request(analysis, registration, _fits)
    assert "- S01 「" in request.text and "- U01 「" in request.text
    assert "- S02 「" not in request.text and "- U02 「" not in request.text
    validator = Draft202012Validator(request.schema)
    raw = _raw()
    validator.validate(raw)
    verdict = parse_verdict(raw, analysis, registration)
    assert [item.ref for item in verdict.candidates] == ["S8"]
    assert [item.ref for item in verdict.coverage] == ["U2"]
    for field, added in (
        ("a_verdicts", {"S02": {"b_choice": KEEP}}),
        ("b_coverage", {"U02": {"b_choice": "flows", "c_outputs": []}}),
    ):
        invalid = raw | {field: _object(raw[field]) | added}
        assert not validator.is_valid(invalid)
        with pytest.raises(VerdictError):
            parse_verdict(invalid, analysis, registration)


@pytest.mark.parametrize("system", ["tc", "header"])
def test_empty_objects_and_unavailable_extra_anchors(system: str) -> None:
    registration = workflow(system)
    analysis = _empty()
    request = build_request(analysis, registration, _fits)
    _assert_supported_schema(request.schema)
    Draft202012Validator.check_schema(request.schema)
    properties = _object(request.schema["properties"])
    for field in ("a_verdicts", "b_coverage", "c_points"):
        assert properties[field] == {
            "additionalProperties": False, "properties": {}, "required": [], "type": "object",
        }
    assert properties["d_extra"] == {"maxItems": 0, "type": "array"}
    raw = {"a_verdicts": {}, "b_coverage": {}, "c_points": {}, "d_extra": []}
    Draft202012Validator(request.schema).validate(raw)
    assert parse_verdict(raw, analysis, registration) == Verdict((), (), (), ())
    extra = {"a_anchor": "m1", "b_kind": "READ", "c_intent": next(iter(registration.intents))}
    assert not Draft202012Validator(request.schema).is_valid(raw | {"d_extra": [extra]})
    with pytest.raises(VerdictError):
        parse_verdict(raw | {"d_extra": [extra]}, analysis, registration)


def test_zero_extra_limit_omits_items_even_with_available_anchors(analysis: Analysis) -> None:
    registration = workflow("tc")
    raw = _raw()
    assert parse_verdict(raw, analysis, registration).extra
    disabled = replace(analysis, extra_limit=0)
    schema = build_request(disabled, registration, _fits).schema
    _assert_supported_schema(schema)
    assert _object(schema["properties"])["d_extra"] == {"maxItems": 0, "type": "array"}
    empty_extra = raw | {"d_extra": []}
    Draft202012Validator(schema).validate(empty_extra)
    assert parse_verdict(empty_extra, disabled, registration).extra == ()
    with pytest.raises(VerdictError):
        parse_verdict(raw, disabled, registration)


def test_uncovered_clause_with_no_registration_outputs_has_valid_schema(analysis: Analysis) -> None:
    no_outputs = replace(analysis.uncovered[0], outputs=())
    analysis = replace(analysis, uncovered=(no_outputs,))
    schema = build_request(analysis, workflow("tc"), _fits).schema
    _assert_supported_schema(schema)
    Draft202012Validator.check_schema(schema)
    coverage = _object(_object(schema["properties"])["b_coverage"])
    decision = _object(_object(coverage["properties"])["U01"])
    assert _object(decision["properties"])["c_outputs"] == {"maxItems": 0, "type": "array"}
    raw = _raw() | {"b_coverage": {"U01": {"b_choice": NONE_OPTION, "c_outputs": []}}}
    Draft202012Validator(schema).validate(raw)
    assert parse_verdict(raw, analysis, workflow("tc")).coverage == (CoverageVerdict("U1", NONE_OPTION, ()),)
    with pytest.raises(VerdictError):
        parse_verdict(_raw(), analysis, workflow("tc"))


def test_empty_enum_reports_its_context() -> None:
    with pytest.raises(ValueError, match="S01.b_choice"):
        _enum(iter(()), context="S01.b_choice")


def test_multiple_choices_and_internal_ids_round_trip(analysis: Analysis) -> None:
    request = build_request(analysis, workflow("tc"), _fits)
    raw = _raw()
    Draft202012Validator(request.schema).validate(raw)
    assert parse_verdict(raw, analysis, workflow("tc")) == Verdict(
        (CandidateVerdict("S7", "OUT_OF_SCOPE"),),
        (CoverageVerdict("U1", "flows", ("workflowName", "messageName")),),
        (PointVerdict("D1", ("workflowName", "messageName")), PointVerdict("D2", ("h1",))),
        (ExtraVerdict("m3", "READ", "flows"),),
    )
    coverage = {"b_choice": "flows", "c_outputs": ["guidance"]}
    verdict = parse_verdict(raw | {"b_coverage": {"U01": coverage}}, analysis, workflow("tc"))
    assert verdict.coverage[0].outputs == ("guidance",)
    extra_schema = _object(_object(request.schema["properties"])["d_extra"])
    extra_fields = _object(_object(extra_schema["items"])["properties"])
    assert extra_schema["maxItems"] == 1
    assert _object(extra_fields["a_anchor"])["enum"] == ["c3", "m3"]
    assert _object(extra_fields["b_kind"])["enum"] == [kind.value for kind in NeedKind]
    assert _object(extra_fields["c_intent"])["enum"] == sorted(set(workflow("tc").intents) | set(SPECIAL_INTENTS))


def test_extra_allows_unused_clause_and_rejects_unregistered_intent(analysis: Analysis) -> None:
    registration = workflow("tc")
    schema = build_request(analysis, registration, _fits).schema
    validator = Draft202012Validator(schema)
    extra = {"a_anchor": "c3", "b_kind": "OUT_OF_SCOPE", "c_intent": "OUT_OF_SCOPE"}
    raw = _raw() | {"d_extra": [extra]}
    validator.validate(raw)
    assert parse_verdict(raw, analysis, registration).extra == (ExtraVerdict("c3", "OUT_OF_SCOPE", "OUT_OF_SCOPE"),)
    invalid = _raw() | {"d_extra": [extra | {"c_intent": "madeUp"}]}
    assert not validator.is_valid(invalid)
    with pytest.raises(VerdictError):
        parse_verdict(invalid, analysis, registration)


@pytest.mark.parametrize("anchor", ["c2", "m2", "m4"])
def test_extra_rejects_anchors_for_covered_and_non_request_text(analysis: Analysis, anchor: str) -> None:
    registration = workflow("tc")
    schema = build_request(analysis, registration, _fits).schema
    raw = _raw() | {"d_extra": [{"a_anchor": anchor, "b_kind": "READ", "c_intent": "flows"}]}
    assert not Draft202012Validator(schema).is_valid(raw)
    with pytest.raises(VerdictError):
        parse_verdict(raw, analysis, registration)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("unexpected", None),
        ("a_verdicts", []),
        ("a_verdicts", {}),
        ("a_verdicts", {"S7": {"b_choice": KEEP}}),
        ("a_verdicts", {"S01": {"a_ref": "S01", "b_choice": KEEP}}),
        ("a_verdicts", {"S01": {"b_choice": "madeUp"}}),
        ("a_verdicts", {"S01": {"b_choice": True}}),
        ("b_coverage", {"U01": {"b_choice": "flows"}}),
        ("b_coverage", {"U01": {"b_choice": KEEP, "c_outputs": []}}),
        ("b_coverage", {"U01": {"b_choice": "flows", "c_outputs": "workflowName"}}),
        ("b_coverage", {"U01": {"b_choice": "flows", "c_outputs": ["messageName"] * 4}}),
        ("b_coverage", {"U01": {"b_choice": "flows", "c_outputs": ["madeUp"]}}),
        ("c_points", {"D01": {"b_choice": ["workflowName"]}, "D02": {"b_choice": []}}),
        ("c_points", {"D01": {"b_choice": ["workflowName"]}, "D02": {"b_choice": ["h1", NONE_OPTION]}}),
        ("c_points", {"D01": {"b_choice": ["workflowName"] * 4}, "D02": {"b_choice": ["h1"]}}),
        ("c_points", {"D01": {"b_choice": ["h1"]}, "D02": {"b_choice": ["h1"]}}),
        ("d_extra", {}),
        ("d_extra", [False]),
        ("d_extra", [{"a_anchor": "m1", "b_kind": "READ", "c_intent": "flows"}]),
        ("d_extra", [{"a_anchor": "c1", "b_kind": "READ", "c_intent": "flows"}]),
        ("d_extra", [{"a_anchor": "m3", "b_kind": "OTHER", "c_intent": "flows"}]),
        ("d_extra", [{"a_anchor": "m3", "b_kind": "READ", "c_intent": 1}]),
        ("d_extra", [{"a_anchor": "m3", "b_kind": "READ", "c_intent": ""}]),
        ("d_extra", [{"a_anchor": "m3", "b_kind": "READ", "c_intent": "flows"}] * 2),
    ],
)
def test_schema_violations_raise_verdict_error(analysis: Analysis, field: str, value: JsonValue) -> None:
    with pytest.raises(VerdictError):
        parse_verdict(_raw() | {field: value}, analysis, workflow("tc"))


def test_missing_top_level_key_raises_verdict_error(analysis: Analysis) -> None:
    raw = _raw()
    del raw["d_extra"]
    with pytest.raises(VerdictError):
        parse_verdict(raw, analysis, workflow("tc"))


def test_duplicates_are_preserved_for_per_judgement_validation(analysis: Analysis) -> None:
    registration = workflow("tc")
    expanded = replace(analysis, extra_limit=2)
    request = build_request(expanded, registration, _fits)
    raw = _raw()
    raw["b_coverage"] = {"U01": {"b_choice": "flows", "c_outputs": ["messageName", "messageName"]}}
    raw["c_points"] = {"D01": {"b_choice": ["workflowName", "workflowName"]}, "D02": {"b_choice": ["h1"]}}
    raw["d_extra"] = _array(raw["d_extra"]) * 2
    assert b'"uniqueItems"' not in canonical_json(request.schema)
    Draft202012Validator(request.schema).validate(raw)
    verdict = parse_verdict(raw, expanded, registration)
    assert verdict.coverage[0].outputs == ("messageName", "messageName")
    assert verdict.points[0].choices == ("workflowName", "workflowName")
    assert verdict.extra == (ExtraVerdict("m3", "READ", "flows"),) * 2


def test_base_request_over_budget_is_rejected() -> None:
    with pytest.raises(ValueError, match="^INPUT_BUDGET_EXCEEDED$"):
        build_request(_empty("요청합니다."), workflow("tc"), lambda _: False)


def test_document_and_schema_bytes_are_deterministic(analysis: Analysis) -> None:
    registration = workflow("tc")
    reordered = replace(registration, intents=dict(reversed(tuple(registration.intents.items()))))
    first = build_request(analysis, registration, _fits)
    for candidate in (build_request(analysis, registration, _fits), build_request(analysis, reordered, _fits)):
        assert first.text.encode() == candidate.text.encode()
        assert canonical_json(first.schema) == canonical_json(candidate.schema)


def _feature_line(text: str, name: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(f"- {name} ("))


def _topics_of(line: str) -> list[str]:
    _, marker, tail = line.partition(" 문서 주제: ")
    assert marker
    return tail.split(", ")


def _whole_clause(question: str) -> Analysis:
    # 남은 절이 추가 요청 근거가 되어 모든 등록 기능이 기능 목록에 나옵니다.
    empty = _empty(question)
    clause = Clause("c1", Span(0, len(question)), ClauseMood.REQUEST)
    return replace(empty, text=TextAnalysis(question, (clause,), (), ()), extra_limit=1)


def test_document_topics_are_listed_once_per_shared_document(analysis: Analysis) -> None:
    registration = workflow("tc")
    text = build_request(analysis, registration, _fits).text
    explain = _feature_line(text, "explain")
    assert sorted(_topics_of(explain)) == sorted(registration.documents["document.user"])
    assert sorted(_topics_of(_feature_line(text, "adminHowTo"))) == sorted(registration.documents["document.admin"])
    assert _feature_line(text, "howTo").endswith(" 문서 주제: 위 explain 줄과 같음")
    assert "문서 주제" not in _feature_line(text, "investigate")
    assert "문서 주제" not in _feature_line(text, "connection")
    assert text.count("공통 FAQ·오해 정정") == 1


def test_document_topics_are_ordered_by_shared_words_with_the_question() -> None:
    # TC-0512
    question = "메트릭 대시보드에서 알람 정책을 일상 점검하려면 어떻게 하나요?"
    registration = workflow("tc")
    text = build_request(_whole_clause(question), registration, _fits).text
    admin = _topics_of(_feature_line(text, "adminHowTo"))
    assert admin[:2] == ["메트릭·대시보드·알람", "일상 점검과 운영 로그 조회"]
    rest = [topic for topic in registration.documents["document.admin"] if topic not in admin[:2]]
    assert admin[2:] == rest


def test_topics_are_cut_by_rank_before_shortening_instructions() -> None:
    # TC-0512
    question = "메트릭 대시보드에서 알람 정책을 일상 점검하려면 어떻게 하나요?"
    registration = workflow("tc")
    source = _whole_clause(question)
    full = build_request(source, registration, _fits).text
    user = _topics_of(_feature_line(full, "explain"))
    admin = _topics_of(_feature_line(full, "adminHowTo"))
    limit = len(full.encode()) - 1
    cut = build_request(source, registration, lambda request: len(request.text.encode()) <= limit).text
    # 주제 전부에만 모자라면 전체 문구를 그대로 두고 남길 순서의 뒤에서부터 주제를 뺍니다.
    assert "기간 지정 불가." not in cut
    assert "기간이나 과거 시점을 지정해 읽을 수 없습니다." in cut
    # 겹침이 없는 주제는 문서마다 같은 순위끼리 번갈아 남기므로 문서가 긴 쪽의 마지막 주제부터 뺍니다.
    assert _topics_of(_feature_line(cut, "explain")) == user[:-1]
    assert _topics_of(_feature_line(cut, "adminHowTo")) == admin
    bare = build_request(source, registration, lambda request: "문서 주제" not in request.text
                         and "기간이나 과거 시점을 지정해 읽을 수 없습니다." in request.text).text
    assert bare.splitlines() == [line.split(" 문서 주제: ")[0] for line in full.splitlines()]


def test_instructions_are_shortened_only_when_full_wording_without_topics_overflows() -> None:
    # TC-0512
    question = "메트릭 대시보드에서 알람 정책을 일상 점검하려면 어떻게 하나요?"
    registration = workflow("tc")
    source = _whole_clause(question)
    full = build_request(source, registration, _fits).text
    bare = build_request(source, registration, lambda request: "문서 주제" not in request.text
                         and "기간이나 과거 시점을 지정해 읽을 수 없습니다." in request.text).text
    limit = len(bare.encode()) - 1
    compact = build_request(source, registration, lambda request: len(request.text.encode()) <= limit).text
    assert "기간 지정 불가." in compact
    assert "기간이나 과거 시점을 지정해 읽을 수 없습니다." not in compact
    assert len(compact.encode()) <= limit
    listed = [line.split(" 문서 주제: ")[1] for line in compact.splitlines()
              if " 문서 주제: " in line and not line.endswith("줄과 같음")]
    full_topics = set(_topics_of(_feature_line(full, "explain")) + _topics_of(_feature_line(full, "adminHowTo")))
    assert {topic for tail in listed for topic in tail.split(", ")} <= full_topics


def test_output_point_shows_the_question_words_for_its_candidate_outputs() -> None:
    # TC-0732, TC-0824
    question = "EQP-A01의 작업 번호와 EQP-B02의 운영 상태를 알려 주시고, LOT은 빼 주세요. 통신 기록도 보여 주세요."
    first = question.index("통신") - 1
    clauses = (Clause("c1", Span(0, first), ClauseMood.REQUEST),
               Clause("c2", Span(first + 1, len(question)), ClauseMood.REQUEST))
    work = question.index("작업 번호")
    state = question.index("운영 상태")
    lot = question.index("LOT")
    record = question.index("기록")
    mentions = (
        Mention("m1", MentionType.OUTPUT, Span(work, work + 5), "c1",
                OutputTerm((("operational", "activeWorks"),), OutputState.POSITIVE)),
        Mention("m2", MentionType.OUTPUT, Span(lot, lot + 3), "c1",
                OutputTerm((("operational", "lotStatus"),), OutputState.EXCLUDED)),
        Mention("m3", MentionType.OUTPUT, Span(record, record + 2), "c2",
                OutputTerm((("operational", "operationalState"), ("communications", "communications")),
                           OutputState.POSITIVE)),
        # 같은 절의 다른 후보 구간에만 든 표현은 그 후보의 근거입니다.
        Mention("m4", MentionType.OUTPUT, Span(state, state + 5), "c1",
                OutputTerm((("operational", "operationalState"),), OutputState.POSITIVE)),
    )
    draft = Draft("S1", "operational", ("m1",), "c1", Span(0, work + 5), Origin.TERM)
    other = Draft("S2", "operational", ("m4",), "c1", Span(question.index("EQP-B02"), state + 5), Origin.TERM)
    judgement = _point("S1/judgement", DecisionType.CANDIDATE, "S1", (KEEP, NOT_REQUEST))
    candidates = (Candidate(draft, judgement, ()), Candidate(other, replace(judgement, key="S2/judgement"), ()))
    point = _point("S1/outputs", DecisionType.OUTPUTS, "S1", ("operationalState", "lotStatus", "activeWorks"),
                   multiple=True)
    source = replace(_empty(question), text=TextAnalysis(question, clauses, mentions, ()),
                     candidates=candidates, points=(point,), extra_limit=0)
    text = build_request(source, workflow("tc"), _fits).text
    line = next(line for line in text.splitlines() if line.startswith("- D01 "))
    assert line.endswith(", NONE 질문 속 표현: 「작업 번호」→activeWorks")
    assert ("c_points: 조회할 산출물입니다. 질문 속 표현이 가리키는 산출물만 고르고, 질문이 따로 묻지 않은 산출물은 "
            "고르지 않습니다. 묻는 산출물이 없으면 NONE입니다.") in text


def test_read_feature_without_period_field_states_its_limit(analysis: Analysis) -> None:
    registration = workflow("tc")
    text = build_request(analysis, registration, _fits).text
    limit = " 기간이나 과거 시점을 지정해 읽을 수 없습니다."
    for name, rule in registration.intents.items():
        line = _feature_line(text, name)
        assert line.endswith(limit) == (rule.action == "READ" and "period" not in rule.fields)
    assert _feature_line(text, "permissions").endswith(limit)
    assert not _feature_line(text, "communications").endswith(limit)


def test_meanings_of_out_of_scope_and_non_request(analysis: Analysis) -> None:
    text = build_request(analysis, workflow("tc"), _fits).text
    assert ("- OUT_OF_SCOPE: 이 시스템과 관계없는 대상·분야의 요청, 또는 조회 기능이 제공하지 않는 정보(예: 기간을 지정할 수 "
            "없는 기능에 과거 시점을 묻는 경우)를 묻는 요청. 이 시스템의 화면·절차·용어·규칙·운영에 관한 질문은 문서 기능입니다.") in text
    assert ("- NOT_REQUEST: 별도의 요청이 아님(조건·전제·배경·인용·예시·제외·취소, 또는 앞 요청의 표시 방식·조건만 덧붙인 부분). "
            "앞 결과를 이용해 새로 조회해 달라는 부분은 별도 요청입니다.") in text


@pytest.mark.parametrize("question", ["어제 DEVICE-15의 통신 기록과 DLQ 건수를 보여 주세요.", "설정 방법을 알려 주세요."])
def test_header_registration_without_documents_lists_only_its_features(question: str) -> None:
    registration = workflow("header")
    for source in (_whole_clause(question), analyze(question, registration, _empty().context, frozenset(DecisionType))):
        request = _classification_request(source, registration, (_profile(),))
        Draft202012Validator.check_schema(request.schema)
        assert "문서 주제" not in request.text
        assert "기간이나 과거 시점" not in request.text
        features = request.text.split("[공통 선택지 뜻]")[0].splitlines()
        names = {line.split()[1] for line in features if line.startswith("- ")}
        assert names <= registration.intents.keys()
    assert {line.split()[1] for line in build_request(_whole_clause(question), registration, _fits).text.split(
        "[공통 선택지 뜻]")[0].splitlines() if line.startswith("- ")} == set(registration.intents)
