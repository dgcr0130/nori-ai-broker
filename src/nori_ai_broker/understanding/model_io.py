"""분류 호출 입력과 판정 응답 스키마·검증입니다(analysis-v5.md 5.2, 9)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import TypedDict, cast

from jsonschema import Draft202012Validator

from ..registration import WorkflowRegistration
from .types import (
    SPECIAL_INTENTS,
    Analysis,
    Candidate,
    CandidateVerdict,
    CoverageVerdict,
    DecisionPoint,
    DecisionType,
    ExtraVerdict,
    JsonValue,
    ModelRequest,
    NeedKind,
    PointVerdict,
    Span,
    UncoveredClause,
    Verdict,
)


POLICY: str = (
    "원문 근거로 선택지에서 고릅니다. 근거가 없으면 NONE입니다. 값을 만들지 않습니다. "
    "추가 요청은 허용 근거의 실제 요청만 냅니다. "
    "decision→decisions, 질문 ID→questions, type 없으면 common_candidate_options+options. "
    "미대응 outputs→coverage_outputs(생략 시 intents의 outputs). 좌표 [시작,끝), mentions [종류,시작,끝]."
)


class VerdictError(ValueError):
    """모델 응답이 판정 스키마나 선택지를 어겼습니다(CONTRACT_INVALID)."""


class _CandidateAnswer(TypedDict):
    b_choice: str


class _CoverageAnswer(TypedDict):
    b_choice: str
    c_outputs: list[str]


class _PointAnswer(TypedDict):
    b_choice: list[str]


class _ExtraAnswer(TypedDict):
    a_anchor: str
    b_kind: str
    c_intent: str


class _Response(TypedDict):
    a_verdicts: dict[str, _CandidateAnswer]
    b_coverage: dict[str, _CoverageAnswer]
    c_points: dict[str, _PointAnswer]
    d_extra: list[_ExtraAnswer]


def _display_ids(prefix: str, count: int) -> Iterator[str]:
    width = max(2, len(str(count)))
    return (f"{prefix}{index:0{width}}" for index in range(1, count + 1))


def _model_judgements(analysis: Analysis) -> tuple[dict[str, Candidate], dict[str, UncoveredClause]]:
    local_clarify = set(analysis.local_clarify)
    candidates = [item for item in analysis.candidates if f"{item.draft.id}/judgement" not in local_clarify]
    coverage = [item for item in analysis.uncovered if item.judgement.key not in local_clarify]
    return (
        dict(zip(_display_ids("S", len(candidates)), candidates, strict=True)),
        dict(zip(_display_ids("U", len(coverage)), coverage, strict=True)),
    )


def _extra_anchors(analysis: Analysis) -> list[str]:
    # 사용자에게 확인할 절도 이미 확인 대상으로 잡혀 있으므로 추가 요청의 근거에서 뺍니다.
    covered_clauses = {item.clause for item in analysis.uncovered}
    used = {anchor for candidate in analysis.candidates for anchor in candidate.draft.anchors}
    used.update(candidate.draft.clause for candidate in analysis.candidates)
    used.update(covered_clauses)
    used.update(mention.id for mention in analysis.text.mentions if mention.clause in covered_clauses)
    used.update(mention_id for record in analysis.text.non_requests for mention_id in record.mentions)
    available = {mention.id for mention in analysis.text.mentions} | {clause.id for clause in analysis.text.clauses}
    return sorted(available - used)


def _bigrams(text: str, patterns: Iterable[str]) -> set[tuple[str, str]]:
    normalized = unicodedata.normalize("NFC", text).casefold()
    for pattern in patterns:
        normalized = re.sub(pattern, " 식별자 ", normalized, flags=re.I)
    normalized = re.sub(r"\d{4}-\d{2}-\d{2}|\d+(?:[.,]\d+)?", " 숫자 ", normalized)
    normalized = " ".join(normalized.split())
    return set(zip(normalized, normalized[1:]))


def _with_contrast_examples(
    request: ModelRequest,
    question: str,
    registration: WorkflowRegistration,
    fits: Callable[[ModelRequest], bool],
) -> ModelRequest:
    patterns = registration.identifier_patterns.values()
    ranked: list[tuple[float, str]] = []
    try:
        query = _bigrams(question, patterns)
        if not query:
            return request
        for pair_id, examples in registration.contrast_pairs.items():
            references = [_bigrams(cast(str, example["text"]), patterns) for example in examples]
            score = max(len(query & reference) / len(query | reference) for reference in references)
            if score > 0:
                ranked.append((-score, pair_id))
        selected: list[JsonValue] = []
        accepted = request
        for _, pair_id in sorted(ranked):
            pair: list[JsonValue] = [
                {
                    "action": cast(str, example["action"]),
                    "intent": cast(str, example["intent"]),
                    "outputs": list(cast(list[str], example["outputs"])),
                    "text": cast(str, example["text"]),
                }
                for example in registration.contrast_pairs[pair_id]
            ]
            examples = [*selected, *pair]
            trial = ModelRequest(request.document | {"examples": examples}, request.schema)
            if fits(trial):
                selected = examples
                accepted = trial
                if len(selected) == 4:
                    break
        return accepted
    except (KeyError, TypeError, ValueError, re.error):
        # 선택 예를 만들 수 없으면 필수 분류 입력만 사용합니다(009 SPEC 4.3.4).
        return request


def _object_schema(properties: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
        "type": "object",
    }


def _enum(values: Iterable[str], *, context: str) -> dict[str, JsonValue]:
    choices: list[JsonValue] = [value for value in dict.fromkeys(values)]
    if not choices:
        raise ValueError(f"{context}의 선택지가 비어 있습니다")
    return {"enum": choices}


def _choice_enum(point: DecisionPoint) -> dict[str, JsonValue]:
    return _enum((option.value for option in point.options), context=f"{point.key}.b_choice")


def _coverage_schema(uncovered: UncoveredClause) -> dict[str, JsonValue]:
    outputs = dict.fromkeys(output for _, choices in uncovered.outputs for output in choices)
    output_schema: dict[str, JsonValue] = {"maxItems": len(outputs), "type": "array"}
    if outputs:
        output_schema = {"items": _enum(outputs, context=f"{uncovered.id}.c_outputs"), **output_schema}
    return _object_schema({
        "b_choice": _choice_enum(uncovered.judgement),
        "c_outputs": output_schema,
    })


def _extra_schema(analysis: Analysis, registration: WorkflowRegistration) -> dict[str, JsonValue]:
    anchors = _extra_anchors(analysis)
    if not anchors or analysis.extra_limit == 0:
        return {"maxItems": 0, "type": "array"}
    return {
        "items": _object_schema({
            "a_anchor": _enum(anchors, context="d_extra.a_anchor"),
            "b_kind": _enum((kind.value for kind in NeedKind), context="d_extra.b_kind"),
            "c_intent": _enum(sorted(set(registration.intents) | set(SPECIAL_INTENTS)), context="d_extra.c_intent"),
        }),
        "maxItems": analysis.extra_limit,
        "type": "array",
    }


def _verdict_schema(
    analysis: Analysis,
    registration: WorkflowRegistration,
    candidates: dict[str, Candidate],
    coverage: dict[str, UncoveredClause],
) -> dict[str, JsonValue]:
    points = _object_schema({
        ref: _object_schema({
            "b_choice": {
                "items": _choice_enum(point),
                "maxItems": len(point.options) if point.multiple else 1,
                "minItems": 1,
                "type": "array",
            },
        })
        for ref, point in zip(_display_ids("D", len(analysis.points)), analysis.points, strict=True)
    })
    return _object_schema({
        "a_verdicts": _object_schema({
            ref: _object_schema({"b_choice": _choice_enum(candidate.judgement)})
            for ref, candidate in candidates.items()
        }),
        "b_coverage": _object_schema({ref: _coverage_schema(item) for ref, item in coverage.items()}),
        "c_points": points,
        "d_extra": _extra_schema(analysis, registration),
    })


def _share(table: dict[str, JsonValue], prefix: str, value: dict[str, JsonValue]) -> str:
    for ref, previous in table.items():
        if value == previous:
            return ref
    ref = f"{prefix}{len(table) + 1}"
    table[ref] = value
    return ref


def _span(span: Span) -> list[JsonValue]:
    return [span.start, span.end]


def _intent_documents(
    registration: WorkflowRegistration, names: set[str], outputs: Mapping[str, set[str]],
) -> dict[str, JsonValue]:
    documents: dict[str, JsonValue] = {}
    for name in sorted(names.intersection(registration.intents)):
        rule = registration.intents[name]
        entry: dict[str, JsonValue] = {"action": rule.action, "description": rule.description}
        if rule.operations:
            entry["operations"] = sorted(rule.operations)
        if name in outputs:
            entry["outputs"] = {key: rule.outputs[key].description for key in sorted(outputs[name] & rule.outputs.keys())}
        if rule.period_required:
            entry["needs_period"] = True
        if rule.target_type is not None:
            entry["target"] = rule.target_type
        documents[name] = entry
    return documents


def _request_document(
    analysis: Analysis,
    registration: WorkflowRegistration,
    candidates: dict[str, Candidate],
    coverage: dict[str, UncoveredClause],
) -> dict[str, JsonValue]:
    decisions: dict[str, JsonValue] = {}
    coverage_outputs: dict[str, JsonValue] = {}
    output_names: dict[str, set[str]] = {}
    labels: dict[str, JsonValue] = {}
    questions: dict[str, JsonValue] = {}
    intent_names: set[str] = set()
    descriptions = {name: rule.description for name, rule in registration.intents.items()}
    extra_anchors = _extra_anchors(analysis)
    if analysis.extra_limit and extra_anchors:
        # 추가 요청의 의도 enum은 등록 의도 전체를 받습니다.
        intent_names.update(descriptions)
    used_mentions = set(extra_anchors)
    point_refs = {point.subject for point in analysis.points}
    point_refs.update(option.value for point in analysis.points for option in point.options)
    candidate_options = [
        {option.value for option in item.judgement.options} for item in candidates.values()
        if item.judgement.type == DecisionType.CANDIDATE
    ]
    common_options = set.intersection(*candidate_options) if len(candidate_options) > 1 else set()

    def use_decision(point: DecisionPoint, definitions: Mapping[str, str]) -> str:
        used_mentions.add(point.subject)
        used_mentions.update(option.value for option in point.options)
        if point.question not in questions:
            questions[point.question] = f"Q{len(questions) + 1}"
        decision: dict[str, JsonValue] = {"question": questions[point.question]}
        if point.type != DecisionType.CANDIDATE:
            decision["type"] = point.type.value
        overrides: dict[str, JsonValue] = {}
        for option in point.options:
            if option.value in definitions:
                if definitions[option.value] != option.label:
                    overrides[option.value] = option.label
            elif labels.setdefault(option.value, option.label) != option.label:
                overrides[option.value] = option.label
        if overrides:
            decision["labels"] = overrides
        if point.type != DecisionType.UNCOVERED:
            decision["options"] = [option.value for option in point.options
                                   if point.type != DecisionType.CANDIDATE or option.value not in common_options]
        if point.multiple:
            decision["multiple"] = True
        return _share(decisions, "J", decision)

    candidate_entries: dict[str, JsonValue] = {}
    for ref, candidate in candidates.items():
        draft = candidate.draft
        intent_names.add(draft.intent)
        intent_names.update(option.value for option in candidate.judgement.options)
        used_mentions.update(draft.anchors)
        entry: dict[str, JsonValue] = {
            "anchors": list(draft.anchors), "clause": draft.clause, "intent": draft.intent,
            "span": _span(draft.span),
            "decision": use_decision(candidate.judgement, descriptions),
        }
        if draft.id in point_refs:
            entry["subject"] = draft.id
        if candidate.facts:
            entry["facts"] = list(candidate.facts)
        candidate_entries[ref] = entry

    uncovered_entries: dict[str, JsonValue] = {}
    for ref, item in coverage.items():
        intent_names.update(option.value for option in item.judgement.options)
        for name, outputs in item.outputs:
            output_names.setdefault(name, set()).update(outputs)
        intent_names.update(name for name, _ in item.outputs)
        entry: dict[str, JsonValue] = {
            "clause": item.clause, "span": _span(item.span),
            "decision": use_decision(item.judgement, descriptions),
            "options": [{"value": option.value} for option in item.judgement.options],
        }
        if item.id in point_refs:
            entry["subject"] = item.id
        eligible = {option.value for option in item.judgement.options if option.value in registration.intents}
        registered = {name: set(registration.intents[name].outputs) for name in eligible}
        if {name: set(outputs) for name, outputs in item.outputs} != registered:
            entry["outputs"] = _share(coverage_outputs, "O", {name: list(outputs) for name, outputs in item.outputs})
        uncovered_entries[ref] = entry

    draft_intents = {candidate.draft.id: candidate.draft.intent for candidate in analysis.candidates}
    point_entries: dict[str, JsonValue] = {}
    for ref, point in zip(_display_ids("D", len(analysis.points)), analysis.points, strict=True):
        intent = draft_intents.get(point.subject)
        rule = registration.intents.get(intent) if intent is not None else None
        definitions: dict[str, str] = {}
        if point.type == DecisionType.OUTPUTS and rule is not None and intent is not None:
            definitions = {option.value: rule.outputs[option.value].description
                           for option in point.options if option.value in rule.outputs}
            output_names.setdefault(intent, set()).update(definitions)
            intent_names.add(intent)
        point_entries[ref] = {"subject": point.subject, "decision": use_decision(point, definitions)}

    document: dict[str, JsonValue] = {
        "candidates": candidate_entries,
        "clauses": {clause.id: _span(clause.span) for clause in analysis.text.clauses},
        "common_candidate_options": sorted(common_options),
        "decisions": decisions,
        "extra_limit": analysis.extra_limit,
        "intents": _intent_documents(registration, intent_names, output_names),
        "labels": labels,
        "mentions": {
            mention.id: [mention.type.value, mention.span.start, mention.span.end]
            for mention in analysis.text.mentions if mention.id in used_mentions
        },
        "points": point_entries,
        "question": analysis.text.question,
        "questions": {ref: question for question, ref in questions.items()},
        "uncovered": uncovered_entries,
    }
    if coverage_outputs:
        document["coverage_outputs"] = coverage_outputs
    return document


def build_request(
    analysis: Analysis,
    registration: WorkflowRegistration,
    fits: Callable[[ModelRequest], bool],
) -> ModelRequest:
    """판정 요청을 만들고 예산에 맞는 대조 예를 붙입니다."""
    candidates, coverage = _model_judgements(analysis)
    document = _request_document(analysis, registration, candidates, coverage)
    request = ModelRequest(document, _verdict_schema(analysis, registration, candidates, coverage))
    if not fits(request):
        raise ValueError("INPUT_BUDGET_EXCEEDED")
    if registration.contrast_enabled:
        return _with_contrast_examples(request, analysis.text.question, registration, fits)
    return request


def parse_verdict(raw: JsonValue, analysis: Analysis, registration: WorkflowRegistration) -> Verdict:
    """송신 스키마로 응답을 검증합니다. 위반이면 VerdictError입니다.

    PointVerdict.ref는 analysis.points의 위치를 1부터 세어 자리 맞춤 없이 D1, D2 등으로 기록합니다.
    """
    candidates, coverage = _model_judgements(analysis)
    schema = _verdict_schema(analysis, registration, candidates, coverage)
    error = next(Draft202012Validator(schema).iter_errors(raw), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "응답"
        raise VerdictError(f"{path}의 판정이 {error.validator} 제약을 위반했습니다")
    response = cast(_Response, raw)
    return Verdict(
        candidates=tuple(
            CandidateVerdict(candidate.draft.id, response["a_verdicts"][ref]["b_choice"])
            for ref, candidate in candidates.items()
        ),
        coverage=tuple(
            CoverageVerdict(item.id, response["b_coverage"][ref]["b_choice"],
                            tuple(response["b_coverage"][ref]["c_outputs"]))
            for ref, item in coverage.items()
        ),
        points=tuple(
            PointVerdict(f"D{index}", tuple(response["c_points"][ref]["b_choice"]))
            for index, ref in enumerate(_display_ids("D", len(analysis.points)), 1)
        ),
        extra=tuple(ExtraVerdict(item["a_anchor"], item["b_kind"], item["c_intent"]) for item in response["d_extra"]),
    )
