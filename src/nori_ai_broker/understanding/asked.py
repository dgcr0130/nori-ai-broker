"""모델이 나눠 적은 줄마다 그 구절이 물은 항목과 조건을 읽고, 같은 조회를 다시 적은 줄을 합쳐도 뜻이 섞이지 않는지 봅니다."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from ..answer_check import asked_names, asked_values, question_words
from ..registration import IntentRule, WorkflowRegistration
from .operations import usable_mentions
from .slot_period import resolve_selectors
from .slot_refs import resolve_outputs
from .types import (
    Clause, ClauseMood, ConditionTerm, Draft, IntentTerm, Mention, Origin, OutputState, OutputTerm, Selector, Span, TextAnalysis, ValueEdge,
    ValueTerm,
)

# "마지막 통신 시각을 알려 주고, 그때 메시지 이름도"처럼 앞에서 고른 그 행을 가리키는 말입니다. "그중"과 "그 구간"은 아닙니다.
_SAME_ROW = re.compile(r"(?<![가-힣])(?:그때|(?:그|해당|이)\s*(?:시각|시점|순간|통신|메시지|기록|항목|건|이벤트))(?![가-힣]*\s*(?:부터|까지|이후|이전))")


@dataclass(frozen=True)
class Asked:
    """한 줄의 구절이 물은 것입니다. 구절에 적지 않은 것은 비어 있습니다."""

    span: Span
    outputs: frozenset[str] = frozenset()
    selectors: tuple[Selector, ...] = ()
    conditions: frozenset[tuple[tuple[str, str], str | int | bool]] = frozenset()
    names: frozenset[str] = frozenset()
    filters: frozenset[tuple[str, tuple[str, ...], bool]] = frozenset()  # 등록된 표시값으로 말한 조건
    named: bool = False  # 기능이나 항목을 부른 말이 있는지
    same_row: bool = False
    derived: bool = False  # 앞 조회의 시각을 기간의 경계로 적었는지


def names_intent(mention: Mention, intent: str) -> bool:
    term = mention.payload
    return (isinstance(term, IntentTerm) and intent in term.intents
            or isinstance(term, OutputTerm | ValueTerm) and any(owner == intent for owner, _ in term.outputs))


def clause_of(span: Span, intent: str, text: TextAnalysis, active: tuple[Mention, ...]) -> Clause:
    """요구 구간에서 기능 낱말이 있는 요청 절을 고르고, 없으면 첫 요청 절을 씁니다."""
    clauses = tuple(clause for clause in text.clauses if clause.span.overlaps(span)) or text.clauses[-1:]
    named = {mention.clause for mention in active if span.covers(mention.span) and names_intent(mention, intent)}
    requests = tuple(clause for clause in clauses if clause.mood == ClauseMood.REQUEST)
    for group in (tuple(clause for clause in requests if clause.id in named), requests,
                  tuple(clause for clause in clauses if clause.id in named), clauses):
        if group:
            return group[0]
    raise ValueError("질문에 절이 없습니다")


def asked_by_rows(places: Iterable[tuple[str, Span]], names: Iterable[str], text: TextAnalysis, registration: WorkflowRegistration
                  ) -> dict[tuple[str, Span], Asked]:
    """(조회 의도, 구간)마다 그 구절이 물은 것입니다. names는 조회할 대상을 적은 이름입니다."""
    active = usable_mentions(text)
    drafts = {}
    for number, (intent, span) in enumerate(dict.fromkeys(places)):
        anchors = tuple(mention.id for mention in active if span.covers(mention.span) and (
            names_intent(mention, intent) or not isinstance(mention.payload, IntentTerm | OutputTerm | ValueTerm)
            or isinstance(mention.payload, ValueTerm) and mention.payload.anaphor))
        drafts[intent, span] = Draft(f"r{number}", intent, anchors, clause_of(span, intent, text, active).id, span, Origin.TERM)
    everyone, targets = tuple(drafts.values()), tuple(names)
    return {place: _asked(draft, everyone, targets, text, registration) for place, draft in drafts.items()}


def _asked(draft: Draft, drafts: tuple[Draft, ...], targets: tuple[str, ...], text: TextAnalysis, registration: WorkflowRegistration) -> Asked:
    rule = registration.intents[draft.intent]
    terms = [text.mention(anchor).payload for anchor in draft.anchors]
    values = [term for term in terms if isinstance(term, ValueTerm)]
    # "통신 기록이 일부만 보인다면"처럼 조건으로만 적은 말은 물은 것이 아닙니다.
    said = text.clause(draft.clause).mood != ClauseMood.CONDITION and (any(isinstance(term, OutputTerm) and term.state == OutputState.POSITIVE for term in terms) or any(
        term.edge == ValueEdge.NONE and not term.anaphor for term in values))
    words = question_words(draft.span.text(text.question), targets)
    filters, _ = asked_values(words, {name: {raw: (raw, shown) for raw, shown in rule.outputs[name].display_values.items()} for name in rule.companions})
    return Asked(
        draft.span,
        frozenset(slot.name for slot in resolve_outputs(draft, drafts, text, registration)) if said else frozenset(),
        tuple(slot.value for slot in resolve_selectors(draft, text, registration) if slot.value is not None),
        frozenset((term.output, term.value) for term in terms if isinstance(term, ConditionTerm)
                  and not term.self_condition and term.output is not None and term.value is not None),
        frozenset(name for name in asked_names(words, frozenset()) if re.search(r"[\d_]", name)),
        frozenset((item["output"], tuple(item["values"]), item["excluded"]) for item in filters),
        any(not isinstance(term, ConditionTerm) and names_intent(text.mention(anchor), draft.intent) for anchor, term in zip(draft.anchors, terms, strict=True)),
        _SAME_ROW.search(words) is not None,
        any(term.edge in {ValueEdge.FROM, ValueEdge.TO, ValueEdge.BETWEEN} for term in values),
    )


def mixes(first: Asked, second: Asked, rule: IntentRule) -> bool:
    """두 구절을 한 요구로 합치면 한쪽의 조건이나 처음·마지막 선택이 다른 쪽의 항목에도 적용되는지입니다."""
    if not second.conditions <= first.conditions:
        return True
    if not all(asked.outputs or asked.selectors for asked in (first, second)):
        return False
    # 함께 읽는 칸이 있는 조회만 질문의 이름과 표시값으로 행을 고릅니다.
    if rule.companions and (first.filters, first.names) != (second.filters, second.names):
        return True
    if set(first.selectors) == set(second.selectors) or first.selectors and second.same_row and not second.selectors:
        return False
    outputs = {name: rule.outputs[name] for name in first.outputs | second.outputs}
    if any(output.evidence != "count" and output.kind != "instant" for output in outputs.values()):
        return True
    unpicked = [asked for asked in (first, second) if not asked.selectors]
    if any(outputs[name].kind == "instant" for asked in unpicked for name in asked.outputs):
        return True
    return len({*first.selectors, *second.selectors}) > 1 and not rule.summary
