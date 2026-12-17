import json
from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from conftest import workflow
from jsonschema import Draft202012Validator

from nori_ai_broker.execution import _classification_input, _classification_request
from nori_ai_broker.json_codec import canonical_json
from nori_ai_broker.model_contract import ModelProfile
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
    PointVerdict,
    RefKind,
    RefTag,
    Span,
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
    assert [line for line in compact.text.splitlines() if line.startswith("- ")] == [
        line for line in full.text.splitlines() if line.startswith("- ")
    ]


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
