"""분류 호출 입력과 판정 응답 스키마·검증입니다(analysis-v5.md 5.2, 9)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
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
    ExtraVerdict,
    JsonValue,
    ModelRequest,
    NeedKind,
    PointVerdict,
    UncoveredClause,
    Verdict,
)


POLICY: str = (
    "현재 질문의 원문과 표시된 근거를 읽고 각 판단에 제공된 선택지 안에서만 고릅니다. "
    "원문에 선택을 가르는 근거가 없으면 NONE을 고릅니다. "
    "대상, 기간, 산출물, 생산자 등 어떤 값이나 식별자도 새로 만들지 않습니다. "
    "추가 요청은 허용된 근거 ID의 언급이나 절에 실제 요청이 있을 때만 냅니다."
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


def _decision_document(point: DecisionPoint) -> dict[str, JsonValue]:
    return {
        "multiple": point.multiple,
        "options": [{"label": option.label, "value": option.value} for option in point.options],
        "question": point.question,
        "subject": point.subject,
        "type": point.type.value,
    }


def _candidate_document(
    candidate: Candidate, question: str, registration: WorkflowRegistration,
) -> dict[str, JsonValue]:
    draft = candidate.draft
    description = (
        candidate.judgement.question if draft.intent in SPECIAL_INTENTS
        else registration.intents[draft.intent].description
    )
    return {
        **_decision_document(candidate.judgement),
        "anchors": list(draft.anchors),
        "clause": draft.clause,
        "description": description,
        "facts": list(candidate.facts),
        "intent": draft.intent,
        "text": draft.span.text(question),
    }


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


def _enum(values: Iterable[str]) -> JsonValue:
    choices: list[JsonValue] = [value for value in dict.fromkeys(values)]
    return {"enum": choices} if choices else False


def _choice_enum(point: DecisionPoint) -> JsonValue:
    return _enum(option.value for option in point.options)


def _coverage_schema(uncovered: UncoveredClause) -> dict[str, JsonValue]:
    outputs = dict.fromkeys(output for _, choices in uncovered.outputs for output in choices)
    return _object_schema({
        "b_choice": _choice_enum(uncovered.judgement),
        "c_outputs": {
            "items": _enum(outputs),
            "maxItems": len(outputs),
            "type": "array",
        },
    })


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
    extra: dict[str, JsonValue] = {
        "items": _object_schema({
            "a_anchor": _enum(_extra_anchors(analysis)),
            "b_kind": _enum(kind.value for kind in NeedKind),
            "c_intent": _enum(sorted(set(registration.intents) | set(SPECIAL_INTENTS))),
        }),
        "maxItems": analysis.extra_limit,
        "type": "array",
    }
    return _object_schema({
        "a_verdicts": _object_schema({
            ref: _object_schema({"b_choice": _choice_enum(candidate.judgement)})
            for ref, candidate in candidates.items()
        }),
        "b_coverage": _object_schema({ref: _coverage_schema(item) for ref, item in coverage.items()}),
        "c_points": points,
        "d_extra": extra,
    })


def build_request(
    analysis: Analysis,
    registration: WorkflowRegistration,
    fits: Callable[[ModelRequest], bool],
) -> ModelRequest:
    """판정 요청을 만들고 예산에 맞는 대조 예를 붙입니다."""
    question = analysis.text.question
    candidates, coverage = _model_judgements(analysis)
    document: dict[str, JsonValue] = {
        "candidates": {
            ref: _candidate_document(candidate, question, registration)
            for ref, candidate in candidates.items()
        },
        "clauses": [
            {"id": clause.id, "start": clause.span.start, "end": clause.span.end, "text": clause.span.text(question)}
            for clause in analysis.text.clauses
        ],
        "extra_limit": analysis.extra_limit,
        "intents": {
            name: {
                "action": rule.action,
                "description": rule.description,
                "operations": sorted(rule.operations),
                "outputs": {output_id: output.description for output_id, output in sorted(rule.outputs.items())},
                "period_required": rule.period_required,
                "target_type": rule.target_type,
            }
            for name, rule in sorted(registration.intents.items())
        },
        "mentions": [
            {
                "id": mention.id, "type": mention.type.value,
                "start": mention.span.start, "end": mention.span.end, "text": mention.span.text(question),
            }
            for mention in analysis.text.mentions
        ],
        "points": {
            ref: _decision_document(point)
            for ref, point in zip(_display_ids("D", len(analysis.points)), analysis.points, strict=True)
        },
        "question": question,
        "uncovered": {
            ref: {
                **_decision_document(item.judgement),
                "clause": item.clause,
                "outputs": {intent: list(outputs) for intent, outputs in item.outputs},
                "text": item.span.text(question),
            }
            for ref, item in coverage.items()
        },
    }
    request = ModelRequest(document, _verdict_schema(analysis, registration, candidates, coverage))
    if not fits(request):
        raise ValueError("INPUT_BUDGET_EXCEEDED")
    if registration.contrast_enabled:
        return _with_contrast_examples(request, question, registration, fits)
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
