"""분류 호출 입력과 판정 응답 스키마·검증입니다(analysis-v5.md 5.2, 9)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import deepcopy
from typing import TypedDict, cast

from jsonschema import Draft202012Validator

from ..registration import WorkflowRegistration
from .precedents import Precedent, precedent_text
from .types import (
    KEEP,
    NONE_OPTION,
    SPECIAL_INTENTS,
    Analysis,
    Candidate,
    CandidateVerdict,
    ClauseMood,
    CoverageVerdict,
    DecisionPoint,
    DecisionType,
    Draft,
    ExtraVerdict,
    JsonValue,
    MentionType,
    ModelRequest,
    NeedKind,
    OutputState,
    OutputTerm,
    ParseStatus,
    PeriodEdge,
    PeriodKind,
    PeriodTerm,
    PointVerdict,
    Span,
    TargetKind,
    TargetTerm,
    TextAnalysis,
    UncoveredClause,
    Verdict,
)


POLICY: str = (
    "업무 도우미의 질문 분류기입니다. 사용자 질문을 읽고 '판정 항목'마다 주어진 선택지에서만 고릅니다. "
    "질문에 적힌 내용만 근거로 삼고, 선택지에 없는 값은 쓰지 않습니다."
)

_ACTIONS = {"READ": "조회", "HOW_TO": "사용 방법 안내", "EXPLAIN": "설명", "INVESTIGATE": "원인 조사"}
_MEANINGS = {
    KEEP: "표시한 후보 기능이 질문의 실제 요청과 맞음",
    "NOT_REQUEST": (
        "별도의 요청이 아님(조건·전제·배경·인용·예시·제외·취소, 또는 앞 요청의 표시 방식·조건만 덧붙인 부분). "
        "앞 결과를 이용해 새로 조회해 달라는 부분은 별도 요청입니다."
    ),
    "OUT_OF_SCOPE": (
        "이 시스템과 관계없는 대상·분야의 요청, 또는 조회 기능이 제공하지 않는 정보(예: 기간을 지정할 수 없는 기능에 "
        "과거 시점을 묻는 경우)를 묻는 요청. 이 시스템의 화면·절차·용어·규칙·운영에 관한 질문은 문서 기능입니다."
    ),
    "UNSUPPORTED": "이 시스템에게 직접 변경·실행·조치를 해 달라는 요청",
    "CLARIFY": "질문이 너무 짧거나 가리키는 대상이 없어 무엇을 원하는지 알 수 없음",
    "GENERAL_HELP": "도우미에게 건네는 인사·감사, 또는 도우미 사용법을 묻는 말",
    NONE_OPTION: "어느 선택지도 맞지 않음",
}
_FEATURES = (
    "[시스템 기능] 모두 이 시스템 안의 기능입니다. 시스템 밖의 대상(다른 앱·서비스, 일상·여가 등)에 "
    "관한 요청은 OUT_OF_SCOPE입니다."
)
_CANDIDATES = (
    "a_verdicts: 서버가 단어로 추정한 후보입니다. 추정이 틀릴 수 있으니 시스템 기능 설명과 비교해 고릅니다. "
    "후보 기능이 맞으면 KEEP, 다른 기능이 더 맞으면 그 기능, 요청이 아니면 NOT_REQUEST입니다. "
    "겹치는 후보들이 같은 요청을 가리키면 가장 맞는 하나만 남기고 나머지는 NOT_REQUEST입니다."
)
_NEW_COVERAGE = "후보가 없는 부분입니다. 이 부분의 요청을 고릅니다. "
_MORE_COVERAGE = (
    "후보가 없는 부분입니다. 이 부분에 위 후보와 별개인 새 요청이 있으면 그 요청을 고르고, 위 후보의 요청을 이어 말한 "
    "부분이거나 조건·배경이면 NOT_REQUEST입니다. "
)
_COVERAGE_OUTPUTS = (
    "시스템 기능을 고르면 c_outputs에 그 기능의 산출물 중 질문이 직접 묻는 것만 넣고"
    "(다른 기능의 산출물은 쓰지 않음), 기능이 아닌 선택이면 c_outputs는 []입니다."
)
_POINTS = (
    "c_points: 조회할 산출물입니다. 질문 속 표현이 가리키는 산출물만 고르고, 질문이 따로 묻지 않은 산출물은 "
    "고르지 않습니다. 묻는 산출물이 없으면 NONE입니다."
)
_NO_PERIOD = "기간이나 과거 시점을 지정해 읽을 수 없습니다."
_SHORT_NO_PERIOD = "기간 지정 불가."
_EXTRA = (
    "d_extra: 위 항목이 다루지 않은 별도 요청이 질문에 분명히 있을 때만 a_anchor(근거 위치)·b_kind·c_intent로 "
    "적고, 없으면 []입니다. 근거 위치: "
)
_SHORT_EXTRA = "d_extra: 위 항목 밖의 분명한 별도 요청만 적고, 없으면 []. 근거 위치: "
_SHORT_INSTRUCTIONS = {
    _FEATURES: "[시스템 기능] 시스템 밖의 대상에 관한 요청은 OUT_OF_SCOPE입니다.",
    _CANDIDATES: (
        "a_verdicts: 기능 설명과 비교해 후보가 맞으면 KEEP, 다른 기능이 맞으면 그 기능, 비요청이면 NOT_REQUEST. "
        "겹치는 같은 요청은 가장 맞는 후보만 남기고 나머지는 NOT_REQUEST."
    ),
    "b_coverage: " + _MORE_COVERAGE + _COVERAGE_OUTPUTS: (
        "b_coverage: 별개 요청을 고르고 앞 요청의 반복·조건·배경은 NOT_REQUEST. "
        "c_outputs는 고른 기능에서 직접 물은 산출물만, 기능 선택이 아니면 []."
    ),
    "b_coverage: " + _NEW_COVERAGE + _COVERAGE_OUTPUTS: (
        "b_coverage: 이 부분의 요청을 고릅니다. c_outputs는 고른 기능에서 직접 물은 산출물만, 기능 선택이 아니면 []."
    ),
    _POINTS: "c_points: 질문 속 표현이 가리키는 산출물만 고르고, 없으면 NONE.",
    f"- NOT_REQUEST: {_MEANINGS['NOT_REQUEST']}": (
        "- NOT_REQUEST: 별도 요청 아님(조건·전제·배경·인용·예시·제외·취소, 앞 요청에 덧붙인 표시 방식·조건). "
        "앞 결과로 새로 조회하면 별도 요청."
    ),
    f"- OUT_OF_SCOPE: {_MEANINGS['OUT_OF_SCOPE']}": (
        "- OUT_OF_SCOPE: 시스템과 무관한 요청, 또는 조회 기능에 없는 정보(기간 지정 불가 기능의 과거 시점 등). "
        "시스템의 화면·절차·용어·규칙·운영 질문은 문서 기능."
    ),
}
# 주제 제목과 질문의 낱말을 맞출 때 떼는 일반 조사·어미입니다. 긴 것부터 맞춥니다.
_ENDINGS = tuple(sorted({
    "은", "는", "이", "가", "을", "를", "의", "에", "와", "과", "도", "만", "로", "랑", "나",
    "에서", "에게", "한테", "으로", "부터", "까지", "처럼", "보다", "마다", "이나", "이랑", "에는", "에도", "로는",
    "로도", "와의", "과의", "라고", "라는", "에서는", "에서도", "으로는", "으로도", "이라고", "이라는",
    "하고", "하는", "하면", "하기", "하여", "해서", "해야", "하려면", "하려고", "하는지", "합니다", "했던",
    "한", "할", "해", "했", "되는", "되면", "된", "될", "돼", "됩니다",
}, key=len, reverse=True))
_WORD_BREAK = re.compile(r"\W+")
_INCIDENT_PURPOSES = ("READ", "EXPLAIN", "HOW_TO", "ADMIN_HOW_TO", "INVESTIGATE", "WRITE",
                      "UNSUPPORTED_INFO", "CLARIFY", "NOT_REQUEST", "HELP")
_PURPOSE_ROUTES = {
    "EXPLAIN": "explain", "HOW_TO": "howTo", "ADMIN_HOW_TO": "adminHowTo", "INVESTIGATE": "investigate",
    "WRITE": "UNSUPPORTED", "UNSUPPORTED_INFO": "OUT_OF_SCOPE", "CLARIFY": "CLARIFY",
    "HELP": "GENERAL_HELP", "NOT_REQUEST": "NOT_REQUEST",
}
_INCIDENT_ACTIONS = {"explain": "EXPLAIN", "howTo": "HOW_TO", "adminHowTo": "HOW_TO", "investigate": "INVESTIGATE"}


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


def _quote(question: str, span: Span) -> str:
    return f"「{span.text(question).strip()}」"


def _peers(ref: str, span: Span, spans: dict[str, Span]) -> str:
    names = "·".join(other for other, other_span in spans.items() if other != ref and span.overlaps(other_span))
    return f" ({names}와 겹침)" if names else ""


def _output_names(
    analysis: Analysis, registration: WorkflowRegistration, coverage: dict[str, UncoveredClause],
) -> dict[str, set[str]]:
    names: dict[str, set[str]] = {}
    for item in coverage.values():
        for name, outputs in item.outputs:
            names.setdefault(name, set()).update(outputs)
    draft_intents = {item.draft.id: item.draft.intent for item in analysis.candidates}
    for point in analysis.points:
        name = draft_intents.get(point.subject)
        if point.type == DecisionType.OUTPUTS and name is not None and name in registration.intents:
            rule = registration.intents[name]
            names.setdefault(name, set()).update(option.value for option in point.options if option.value in rule.outputs)
    return names


def _stem(word: str) -> str:
    for ending in _ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 2:
            return word[:-len(ending)]
    return word


def _words(text: str) -> frozenset[str]:
    """공백·문장부호로 자르고 끝의 일반 조사·어미를 뗀 낱말 집합입니다."""
    return frozenset(_stem(word.casefold()) for word in _WORD_BREAK.split(text) if word)


def _ranked_topics(
    question: str, registration: WorkflowRegistration, features: list[str],
) -> tuple[tuple[str, str], ...]:
    """기능 목록에 나오는 문서의 (문서, 주제)를 예산에서 남길 순서로 반환합니다.

    문서마다 질문과 겹치는 낱말이 많은 순서(동점이면 등록 순서)로 정렬하고, 문서 사이에서는 겹침이 같으면
    문서 안 순위가 앞선 주제를 먼저 남겨 한 문서의 주제만 남지 않게 합니다.
    """
    words = _words(question)
    shown = {registration.intents[name].document for name in features}
    entries: list[tuple[tuple[int, int, int], str, str]] = []
    for position, document in enumerate(name for name in registration.documents if name in shown):
        topics = registration.documents[document]
        overlaps = [len(_words(topic) & words) for topic in topics]
        ordered = sorted(range(len(topics)), key=lambda index: (-overlaps[index], index))
        entries.extend(((-overlaps[index], rank, position), document, topics[index])
                       for rank, index in enumerate(ordered))
    return tuple((document, topic) for _, document, topic in sorted(entries))


def _kept_topics(ranked: tuple[tuple[str, str], ...], count: int) -> dict[str, tuple[str, ...]]:
    kept: dict[str, list[str]] = {}
    for document, topic in ranked[:count]:
        kept.setdefault(document, []).append(topic)
    return {document: tuple(topics) for document, topics in kept.items()}


def _feature_lines(
    registration: WorkflowRegistration,
    names: list[str],
    outputs: dict[str, set[str]],
    topics: Mapping[str, tuple[str, ...]],
    no_period: str,
) -> list[str]:
    lines = [_FEATURES]
    listed: dict[str, str] = {}
    for name in names:
        rule = registration.intents[name]
        details = ", ".join(f"{key}({rule.outputs[key].description})"
                            for key in sorted(outputs.get(name, set()) & rule.outputs.keys()))
        tail = f" 산출물: {details}" if details else ""
        if rule.action == "READ" and "period" not in rule.fields:
            tail += f" {no_period}"
        if rule.document is not None and topics.get(rule.document):
            if rule.document in listed:
                tail += f" 문서 주제: 위 {listed[rule.document]} 줄과 같음"
            else:
                tail += " 문서 주제: " + ", ".join(topics[rule.document])
                listed[rule.document] = name
        lines.append(f"- {name} ({_ACTIONS.get(rule.action, rule.action)}): {rule.description}{tail}")
    return lines


def _output_words(text: TextAnalysis, draft: Draft, others: tuple[Span, ...], choices: set[str]) -> str:
    """후보 절 안에서 서버가 찾은 산출물 표현과 그 표현이 가리키는 후보 의도의 산출물입니다.

    others는 같은 절의 다른 후보 구간입니다. 그 구간에만 든 표현은 그 후보의 근거이므로 보이지 않습니다.
    """
    pairs = []
    for mention in text.of_type(MentionType.OUTPUT, draft.clause):
        payload = mention.payload
        # 제외·양보·미대응 표현은 묻는 산출물을 가리키지 않으므로 근거로 보이지 않습니다.
        if not isinstance(payload, OutputTerm) or payload.state != OutputState.POSITIVE:
            continue
        if not draft.span.covers(mention.span) and any(span.covers(mention.span) for span in others):
            continue
        names = dict.fromkeys(name for intent, name in payload.outputs if intent == draft.intent and name in choices)
        if names:
            pairs.append(f"{_quote(text.question, mention.span)}→{'·'.join(names)}")
    return f" 질문 속 표현: {', '.join(dict.fromkeys(pairs))}" if pairs else ""


def _point_lines(
    points: tuple[DecisionPoint, ...],
    candidates: dict[str, Candidate],
    text: TextAnalysis,
    registration: WorkflowRegistration,
    shown_outputs: dict[str, set[str]],
) -> list[str]:
    if not points:
        return []
    question = text.question
    lines = [_POINTS]
    owners = {item.draft.id: (ref, item.draft) for ref, item in candidates.items()}
    for ref, point in zip(_display_ids("D", len(points)), points, strict=True):
        if point.subject not in owners:
            # 표시 후보가 없는 판단은 기존 판단 질문과 선택지 풀이를 전합니다.
            options = ", ".join(option.value if option.value == NONE_OPTION else f"{option.value}({option.label})"
                                for option in point.options)
            lines.append(f"- {ref} {point.subject} {point.question}: {options}")
            continue
        owner, draft = owners[point.subject]
        rule = registration.intents.get(draft.intent)
        descriptions = {
            key: rule.outputs[key].description for key in shown_outputs.get(draft.intent, set()) & rule.outputs.keys()
        } if rule is not None else {}
        options = ", ".join(option.value if option.value == NONE_OPTION
                            else f"{option.value}({descriptions.get(option.value, option.value)})"
                            for option in point.options)
        others = tuple(item.draft.span for item in candidates.values()
                       if item.draft.id != draft.id and item.draft.clause == draft.clause)
        evidence = (_output_words(text, draft, others, {option.value for option in point.options})
                    if point.type == DecisionType.OUTPUTS else "")
        lines.append(f"- {ref} {owner} {_quote(question, draft.span)}({draft.intent})의 산출물: {options}{evidence}")
    return lines


def _feature_names(
    analysis: Analysis,
    registration: WorkflowRegistration,
    candidates: dict[str, Candidate],
    coverage: dict[str, UncoveredClause],
) -> list[str]:
    options_used = {option.value for item in (*candidates.values(), *coverage.values())
                    for option in item.judgement.options}
    names = options_used | {item.draft.intent for item in candidates.values()}
    names.update(_output_names(analysis, registration, coverage))
    if analysis.extra_limit and _extra_anchors(analysis):
        names.update(registration.intents)
    return sorted(names & registration.intents.keys())


def _request_lines(
    analysis: Analysis,
    registration: WorkflowRegistration,
    candidates: dict[str, Candidate],
    coverage: dict[str, UncoveredClause],
    topics: Mapping[str, tuple[str, ...]],
    no_period: str,
    extra: str,
) -> list[str]:
    question = analysis.text.question
    anchors = _extra_anchors(analysis) if analysis.extra_limit else []
    options_used = {option.value for item in (*candidates.values(), *coverage.values())
                    for option in item.judgement.options}
    candidate_intents = {item.draft.intent for item in candidates.values()}
    outputs = _output_names(analysis, registration, coverage)
    features = _feature_names(analysis, registration, candidates, coverage)
    docs = "·".join(name for name in features
                    if registration.intents[name].action in {"HOW_TO", "EXPLAIN"}
                    and registration.intents[name].document is not None)
    meanings = _MEANINGS | {
        "UNSUPPORTED": _MEANINGS["UNSUPPORTED"] + (f"(방법·절차·뜻을 묻는 것은 {docs})" if docs else ""),
    }
    used = options_used | (candidate_intents - registration.intents.keys())
    lines = [f"질문: «{question}»", "", *_feature_lines(registration, features, outputs, topics, no_period), "", "[공통 선택지 뜻]"]
    lines.extend(f"- {value}: {label}" for value, label in meanings.items() if value in used)
    lines.extend(("", "[판정 항목]"))
    spans = {ref: item.draft.span for ref, item in candidates.items()}
    if candidates:
        lines.append(_CANDIDATES)
    for ref, item in candidates.items():
        draft = item.draft
        facts = (" 참고: " + " ".join(item.facts)) if item.facts else ""
        shown = draft.intent if draft.intent in registration.intents else f"{draft.intent}({meanings[draft.intent]})"
        options = ", ".join(f"KEEP({draft.intent} 그대로)" if option.value == KEEP else option.value
                            for option in item.judgement.options)
        lines.append(f"- {ref} {_quote(question, draft.span)}{_peers(ref, draft.span, spans)}: "
                     f"후보 {shown}.{facts} 선택지: {options}")
    if coverage:
        lead = _MORE_COVERAGE if candidates else _NEW_COVERAGE
        lines.append("b_coverage: " + lead + _COVERAGE_OUTPUTS)
    for ref, item in coverage.items():
        options = ", ".join(option.value for option in item.judgement.options)
        lines.append(f"- {ref} {_quote(question, item.span)}{_peers(ref, item.span, spans)}: 선택지: {options}")
    lines.extend(_point_lines(analysis.points, candidates, analysis.text, registration, outputs))
    anchor_spans = {item.id: item.span for item in (*analysis.text.clauses, *analysis.text.mentions)}
    places = ", ".join(f"{anchor}{_quote(question, anchor_spans[anchor])}" for anchor in anchors)
    lines.append(extra + places if places else "d_extra: []")
    return lines


def build_request(
    analysis: Analysis,
    registration: WorkflowRegistration,
    fits: Callable[[ModelRequest], bool],
) -> ModelRequest:
    """입력 예산에 맞는 자연어 판정 항목표와 응답 스키마를 만듭니다.

    예산을 넘으면 실측한 전체 문구를 지킨 채 문서 주제를 남길 순서의 뒤에서부터 먼저 뺍니다. 주제를 모두 빼도 넘을 때만
    머리말·뜻·기능 한계 문구를 짧은 문구로 바꾸고 같은 방식으로 주제를 남깁니다.
    """
    total, renderers = _topic_renderers(analysis, registration)
    for render in renderers:
        request = render(total)
        if fits(request):
            return request
        if fits(render(0)):
            return render(_most_topics(render, fits, total))
    raise ValueError("INPUT_BUDGET_EXCEEDED")


def _topic_renderers(analysis: Analysis, registration: WorkflowRegistration):
    candidates, coverage = _model_judgements(analysis)
    schema = _verdict_schema(analysis, registration, candidates, coverage)
    features = _feature_names(analysis, registration, candidates, coverage)
    ranked = _ranked_topics(analysis.text.question, registration, features)

    def lines(count: int, no_period: str, extra: str) -> list[str]:
        return _request_lines(analysis, registration, candidates, coverage, _kept_topics(ranked, count), no_period, extra)

    def full(count: int) -> ModelRequest:
        return ModelRequest("\n".join(lines(count, _NO_PERIOD, _EXTRA)), schema)

    def compact(count: int) -> ModelRequest:
        shortened = (_SHORT_INSTRUCTIONS.get(line, line) for line in lines(count, _SHORT_NO_PERIOD, _SHORT_EXTRA))
        return ModelRequest("\n".join(shortened), schema)

    return len(ranked), (full, compact)


def accepts_precedents(analysis: Analysis, registration: WorkflowRegistration, request: ModelRequest) -> bool:
    candidates, coverage = _model_judgements(analysis)
    return not candidates and bool(coverage) and request.schema == _verdict_schema(analysis, registration, candidates, coverage)


def with_precedents(analysis: Analysis, registration: WorkflowRegistration, request: ModelRequest,
                    selected: tuple[Precedent, ...], fits: Callable[[ModelRequest], bool]) -> ModelRequest:
    if not selected or not accepts_precedents(analysis, registration, request):
        return request
    total, renderers = _topic_renderers(analysis, registration)
    # 먼저 기존 문구 그대로 시도하고, 같은 렌더러의 문서 주제만 우선순위 뒤에서부터 줄입니다.
    reconstructed = None
    for count in range(len(selected), 0, -1):
        suffix = precedent_text(selected[:count])
        augmented = ModelRequest(request.text + suffix, request.schema)
        if fits(augmented):
            return augmented
        if reconstructed is None:
            for render in renderers:
                found = next((n for n in range(total, -1, -1) if render(n) == request), None)
                if found is not None:
                    reconstructed = (render, found)
                    break
            if reconstructed is None:
                raise ValueError("기존 분류 요청의 주제 렌더링을 재현할 수 없습니다")
        render, keep = reconstructed
        for n in range(keep - 1, -1, -1):
            trimmed = ModelRequest(render(n).text + suffix, request.schema)
            if fits(trimmed):
                return trimmed
    return request


def _most_topics(
    render: Callable[[int], ModelRequest], fits: Callable[[ModelRequest], bool], total: int,
) -> int:
    """주제 0개는 맞고 total개는 넘을 때 남길 수 있는 가장 많은 주제 수입니다.

    주제를 뺄수록 입력이 짧아지므로 이분 탐색합니다.
    """
    fitting, failing = 0, total
    while failing - fitting > 1:
        middle = (fitting + failing) // 2
        if fits(render(middle)):
            fitting = middle
        else:
            failing = middle
    return fitting


def _incident_context(analysis: Analysis, registration: WorkflowRegistration) -> bool:
    if analysis.candidates or len(analysis.uncovered) != 1 or analysis.points or analysis.local_clarify:
        return False
    clauses = analysis.text.clauses
    current = analysis.uncovered[0].clause
    index = next(i for i, clause in enumerate(clauses) if clause.id == current)
    if clauses[index].mood != ClauseMood.REQUEST:
        return False
    background: set[str] = set()
    for clause in reversed(clauses[:index]):
        if clause.mood != ClauseMood.BACKGROUND:
            break
        background.add(clause.id)
    if not background:
        return False
    targets, periods = set(), set()
    for mention in analysis.text.mentions:
        if mention.clause not in background and mention.clause != current:
            continue
        term = mention.payload
        if (isinstance(term, TargetTerm) and term.kind == TargetKind.EXPLICIT and term.value is not None
                and term.target_type in registration.identifier_patterns
                and re.fullmatch(registration.identifier_patterns[term.target_type], term.value)):
            targets.add(mention.clause)
        if (isinstance(term, PeriodTerm) and term.kind == PeriodKind.EXPLICIT and term.edge == PeriodEdge.WINDOW
                and term.status == ParseStatus.VALUE and term.start is not None and term.end is not None):
            periods.add(mention.clause)
    return bool(targets and periods and background.intersection(targets | periods))


def incident_request(analysis: Analysis, registration: WorkflowRegistration, baseline: ModelRequest,
                     owner_system: str) -> ModelRequest | None:
    """실측된 사건 문맥의 단일 요구만 동일한 기능·주제 목록 위에서 범위와 목적부터 고릅니다."""
    if not _incident_context(analysis, registration):
        return None
    scope = owner_system.upper()
    if not scope or scope in {"OTHER", "UNKNOWN", "HELP"}:
        return None
    if any(name not in registration.intents or registration.intents[name].action != action
           for name, action in _INCIDENT_ACTIONS.items()):
        return None
    _, coverage = _model_judgements(analysis)
    (ref, item), = coverage.items()
    choices = tuple(option.value for option in item.judgement.options)
    if not set(_PURPOSE_ROUTES.values()) <= set(choices):
        return None
    read_routes = [name for name in choices if name in registration.intents and registration.intents[name].action == "READ"]
    if not read_routes:
        return None
    schema = deepcopy(baseline.schema)
    properties = cast(dict, schema["properties"])["b_coverage"]["properties"]
    properties[ref] = _object_schema({
        "a_scope": _enum((scope, "OTHER", "UNKNOWN", "HELP"), context=f"{ref}.a_scope"),
        "b_purpose": _enum(_INCIDENT_PURPOSES, context=f"{ref}.b_purpose"),
        "c_read_intent": _enum((*read_routes, NONE_OPTION), context=f"{ref}.c_read_intent"),
        "d_outputs": properties[ref]["properties"]["c_outputs"],
    })
    head = baseline.text.split("\n[공통 선택지 뜻]", 1)[0].rstrip()
    extra = next(line for line in baseline.text.splitlines() if line.startswith("d_extra:"))
    instruction = (
        "[판정 항목]\n"
        f"{ref}: 요청 대상부터 a_scope로 선택. {scope}={scope} 업무·화면·관리·{scope} 연계 장애, "
        "OTHER=다른 시스템·일상 자체, UNKNOWN=대상/뜻 불명, HELP=도우미.\n"
        "b_purpose: READ=실제 값, EXPLAIN=의미·차이, HOW_TO=사용법, ADMIN_HOW_TO=운영관리, "
        "INVESTIGATE=실제 사건의 증거·원인, WRITE=직접 변경·실행, "
        "UNSUPPORTED_INFO=미지원 정보, CLARIFY=불명확, NOT_REQUEST=비요청, HELP=도움말.\n"
        "READ만 c_read_intent에 해당 조회 기능, d_outputs에 직접 물은 그 기능 산출물. 나머지는 NONE과 []. "
        f"{scope}의 사건에 타 시스템이 언급돼도 {scope} 조사라면 {scope}입니다.\n"
        f"{extra}"
    )
    return ModelRequest(head + "\n\n" + instruction, schema)


def _decode_incident(raw: JsonValue) -> JsonValue:
    # 송신 스키마로 검증한 뒤 기존 의도·산출물 및 추가 요청 계약에 다시 결속합니다.
    response = cast(dict, raw)
    (ref, fields), = response["b_coverage"].items()
    scope, purpose = fields["a_scope"], fields["b_purpose"]
    if scope == "OTHER":
        route = "OUT_OF_SCOPE"
    elif scope == "HELP":
        route = "GENERAL_HELP"
    elif scope == "UNKNOWN":
        route = "CLARIFY"
    elif purpose == "READ":
        route = fields["c_read_intent"] if fields["c_read_intent"] != NONE_OPTION else "CLARIFY"
    else:
        route = _PURPOSE_ROUTES[purpose]
    outputs = fields["d_outputs"] if scope not in {"OTHER", "HELP", "UNKNOWN"} and purpose == "READ" else []
    return response | {"b_coverage": {ref: {"b_choice": route, "c_outputs": outputs}}}


def parse_verdict(raw: JsonValue, analysis: Analysis, registration: WorkflowRegistration,
                  *, request: ModelRequest | None = None) -> Verdict:
    """송신 스키마로 응답을 검증합니다. 위반이면 VerdictError입니다.

    PointVerdict.ref는 analysis.points의 위치를 1부터 세어 자리 맞춤 없이 D1, D2 등으로 기록합니다.
    """
    candidates, coverage = _model_judgements(analysis)
    schema = _verdict_schema(analysis, registration, candidates, coverage)
    if request is not None and request.schema != schema:
        # 재구성하여 저장 입력과 일치시킨 typed 요청만 이 경로로 들어옵니다.
        error = next(Draft202012Validator(request.schema).iter_errors(raw), None)
        if error is not None:
            path = ".".join(str(part) for part in error.absolute_path) or "응답"
            raise VerdictError(f"{path}의 판정이 {error.validator} 제약을 위반했습니다")
        raw = _decode_incident(raw)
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
