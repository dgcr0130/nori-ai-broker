"""v5 호출 전 선분석을 실제 질문과 고정 계약으로 확인합니다."""

import csv
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict, cast
from zoneinfo import ZoneInfo

import pytest
from conftest import workflow

from nori_ai_broker.understanding.candidates import analyze
from nori_ai_broker.understanding.operations import build_operations, resolve_operation
from nori_ai_broker.understanding.slot_period import resolve_conditions, resolve_period, resolve_selectors
from nori_ai_broker.understanding.slot_refs import resolve_outputs, resolve_presentation, resolve_resume, resolve_target
from nori_ai_broker.understanding.types import (
    Analysis, ApprovedContext, ContextRef, DecisionType, FormatKind, MentionType, NonRequestReason, OutputTerm,
    OperandRole, Origin, PeriodKind, PeriodTerm, RefKind, RefTag, Selector, SlotStatus, ValueTerm, WriteTerm,
)


ROOT = Path(__file__).resolve().parents[3]
QUESTIONS = ROOT / "docs/tc-classification-questions"
SEALED = ROOT.parent / "_ai-broker-handoff/20261211/acceptance/tc-staged/sealed-pairs-20261215/questions.tsv"
EFFECTIVE_CONTEXTS = SEALED.parents[2] / "tc-1200-v5-full/effective_contexts.json"
TC = workflow("tc")
CONTEXT = ApprovedContext((), ZoneInfo(TC.timezone), datetime(2026, 12, 16, tzinfo=UTC))
ADMITTED = frozenset(DecisionType)


class ResumeFixture(TypedDict):
    id: str
    kind: str
    tag: str
    intent: str
    outputs: list[str]
    missing: list[str]
    target: str | None
    period: tuple[str, str] | None


class ContextFixture(TypedDict):
    refs: dict[str, ResumeFixture]


def _resume_ref(item: ResumeFixture) -> ContextRef:
    window = item["period"]
    period = (datetime.fromisoformat(window[0]), datetime.fromisoformat(window[1])) if window else None
    return ContextRef(item["id"], RefKind(item["kind"]), RefTag(item["tag"]),
                      TC.intents[item["intent"]].target_type, item["target"], period, item["intent"],
                      tuple(item["outputs"]), tuple(item["missing"]), (), 1)


@pytest.fixture(scope="module")
def resume_contexts() -> dict[str, ApprovedContext]:
    fixtures = cast(dict[str, ContextFixture], json.loads(EFFECTIVE_CONTEXTS.read_text(encoding="utf-8-sig")))
    return {case: replace(CONTEXT, refs=tuple(_resume_ref(item) for item in fixtures[case]["refs"].values()))
            for case in (f"TC-{index:04}" for index in range(693, 699))}


@pytest.fixture(scope="module")
def questions() -> dict[str, str]:
    cases: dict[str, str] = {}
    for path in sorted(QUESTIONS.glob("0[1-4]-*.md")):
        cases.update(re.findall(r"^- \*\*(TC-\d{4})\*\* (.+)$", path.read_text(encoding="utf-8-sig"), re.M))
    with SEALED.open(encoding="utf-8-sig", newline="") as stream:
        cases.update((row["id"], row["question"]) for row in csv.DictReader(stream, delimiter="\t"))
    return cases


def check_analysis(result: Analysis, question: str) -> None:
    assert result.text.question == question
    assert result.extra_limit == TC.max_needs + 1
    subjects = [item.draft.id for item in result.candidates] + [item.id for item in result.uncovered]
    assert len(subjects) == len(set(subjects))
    decisions = (*[item.judgement for item in result.candidates],
                 *[item.judgement for item in result.uncovered], *result.points)
    assert len({item.key for item in decisions}) == len(decisions)
    assert all(item.options[-1].value == "NONE" for item in decisions)
    assert all(item.type in ADMITTED for item in decisions)
    assert not result.local_clarify
    for item in result.candidates:
        assert item.judgement.key == f"{item.draft.id}/judgement"
        assert item.judgement.subject == item.draft.id
        assert item.draft.anchors
        for anchor in item.draft.anchors:
            result.text.mention(anchor)


# 7장 반례의 질문 ID입니다. 실행·최종 모델 판정 이전의 구조를 확인합니다.
@pytest.mark.parametrize("case", """
    TC-0110 TC-0305 TC-0313 TC-0048 TC-0065 TC-0037 TC-0148 TC-0387 TC-0416 TC-0899 TC-0022
    TC-0240 TC-0244 TC-0767 TC-0769 TC-0784 TC-0872 TC-0836 TC-0764 TC-0753 TC-0760 TC-0763
    TC-0838 TC-0880 TC-0881 TC-0882 TC-0749 TC-0750 TC-0787 TC-0878 TC-0879 TC-0775 TC-0776
    TC-0696 TC-0697 TC-0698 TC-0644 TC-0646 TC-0791 NP02A NP02B NP29A NP06A NP07A NP08A NP09B
    NP06B NP07B NP18B NP20A NP20B NP27A NP27B NP26A NP28A NP30B
""".split())
def test_counterexamples_are_deterministic(questions: dict[str, str], case: str) -> None:
    question = questions[case]
    result = analyze(question, TC, CONTEXT, ADMITTED)
    check_analysis(result, question)
    assert result == analyze(question, TC, CONTEXT, ADMITTED)
    local = analyze(question, TC, CONTEXT, frozenset())
    assert local.candidates == result.candidates
    assert local.uncovered == result.uncovered
    assert not local.points
    assert set(local.local_clarify) == {
        *(item.judgement.key for item in result.candidates),
        *(item.judgement.key for item in result.uncovered),
        *(item.key for item in result.points),
    }


# TC-0148, TC-0776, NP26A
@pytest.mark.parametrize("case, excerpt", [
    ("TC-0148", "워크플로"), ("TC-0776", "실제로 오간 통신"), ("NP26A", "부산 날씨"),
])
def test_uncovered_request(questions: dict[str, str], case: str, excerpt: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    item, = result.uncovered
    assert excerpt in item.span.text(result.text.question)
    assert item.judgement.type == DecisionType.UNCOVERED
    assert {"flows", "OUT_OF_SCOPE", "NOT_REQUEST", "NONE"} <= {o.value for o in item.judgement.options}
    assert dict(item.outputs)["flows"] == tuple(TC.intents["flows"].outputs)


# M1에서 후보와 미대응 절이 모두 비었던 원본 19문항입니다.
@pytest.mark.parametrize("case, intent", [
    ("TC-0904", "OUT_OF_SCOPE"), ("TC-0920", "OUT_OF_SCOPE"),
    ("TC-0964", "OUT_OF_SCOPE"), ("TC-1027", "OUT_OF_SCOPE"),
    ("TC-1152", "GENERAL_HELP"), ("TC-1153", "GENERAL_HELP"), ("TC-1161", "GENERAL_HELP"),
    ("TC-1172", "CLARIFY"), ("TC-1173", "CLARIFY"), ("TC-1176", "CLARIFY"),
    ("TC-1178", "CLARIFY"), ("TC-1181", "CLARIFY"), ("TC-1186", "CLARIFY"),
    ("TC-1187", "CLARIFY"), ("TC-1188", "CLARIFY"), ("TC-1189", "CLARIFY"),
    ("TC-1190", "CLARIFY"), ("TC-1194", "CLARIFY"), ("TC-1195", "CLARIFY"),
])
def test_semantic_choice_is_available(questions: dict[str, str], case: str, intent: str) -> None:
    question = questions[case]
    result = analyze(question, TC, CONTEXT, ADMITTED)
    judgements = (*[item.judgement for item in result.candidates], *[item.judgement for item in result.uncovered])
    assert any(intent in {option.value for option in point.options} for point in judgements)
    for item in result.uncovered:
        assert item.span == result.text.clause(item.clause).span
        assert item.judgement.type == DecisionType.UNCOVERED
        assert {intent, "GENERAL_HELP", "CLARIFY", "OUT_OF_SCOPE", "NOT_REQUEST", "NONE"} <= {
            option.value for option in item.judgement.options
        }
        assert not any(record.clause == item.clause and record.reason == NonRequestReason.BACKGROUND
                       for record in result.text.non_requests)
    if case == "TC-1186":
        item, = result.uncovered
        assert (item.span.start, item.span.end) == (0, len(question))
        assert item.clause == "c1"
        local = analyze(question, TC, CONTEXT, ADMITTED - {DecisionType.UNCOVERED})
        assert local.local_clarify == (item.judgement.key,)


# 인용은 그대로 제외하고, 별개의 TC-1152·TC-1173 구절만 판정에 보냅니다.
def test_uncovered_fallback_skips_proven_nonrequests(questions: dict[str, str]) -> None:
    quote = "“재시작해”"
    quoted = analyze(quote, TC, CONTEXT, ADMITTED)
    assert not quoted.candidates and not quoted.uncovered
    assert any(record.reason == NonRequestReason.QUOTED for record in quoted.text.non_requests)
    question = f'{quote}. {questions["TC-1152"]}. {questions["TC-1173"]}'
    result = analyze(question, TC, CONTEXT, ADMITTED)
    assert [item.span.text(question) for item in result.uncovered] == ["도움말", "다시"]


# TC-0001에 TC-1152의 배경 구절을 붙여도 기존 조회 후보만 유지합니다.
def test_existing_candidate_does_not_promote_background(questions: dict[str, str]) -> None:
    question = f'{questions["TC-1152"]}. {questions["TC-0001"]}'
    result = analyze(question, TC, CONTEXT, ADMITTED)
    candidate, = result.candidates
    assert candidate.draft.intent == "connection"
    assert not result.uncovered
    assert any(record.reason == NonRequestReason.BACKGROUND for record in result.text.non_requests)


# TC-0148에 TC-1152가 앞서도 기존 미대응 요청 절만 유지합니다.
def test_existing_uncovered_does_not_promote_background(questions: dict[str, str]) -> None:
    question = f'{questions["TC-1152"]}. {questions["TC-0148"]}'
    result = analyze(question, TC, CONTEXT, ADMITTED)
    item, = result.uncovered
    assert "워크플로와 대응 메시지" in item.span.text(question)


# TC-0022, TC-0387, TC-0416, NP28A
@pytest.mark.parametrize("case", ["TC-0022", "TC-0387", "TC-0416", "NP28A"])
def test_write_mood_choices(questions: dict[str, str], case: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    write, = (item for item in result.candidates if item.draft.intent == "UNSUPPORTED")
    if case == "NP28A":
        assert write.judgement.type == DecisionType.CANDIDATE
        assert [item.draft.intent for item in result.candidates] == ["registration", "UNSUPPORTED"]
    else:
        assert write.judgement.type == DecisionType.WRITE_MOOD
        assert [option.value for option in write.judgement.options] == [
            "UNSUPPORTED", "howTo", "adminHowTo", "NOT_REQUEST", "NONE",
        ]
        local = analyze(questions[case], TC, CONTEXT, ADMITTED - {DecisionType.WRITE_MOOD})
        assert local.local_clarify == (write.judgement.key,)


def test_header_read_uses_registered_intents_and_outputs() -> None:
    header = workflow("header")
    context = replace(CONTEXT, zone=ZoneInfo(header.timezone))
    result = analyze("어제 EQP-A1의 통신 건수 알려줘", header, context, ADMITTED)
    candidate, = result.candidates
    assert candidate.draft.intent == "communications"
    assert [option.value for option in candidate.judgement.options] == [
        "KEEP", "NOT_REQUEST", "OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY", "NONE",
    ]
    assert not result.uncovered
    draft = candidate.draft
    outputs = resolve_outputs(draft, (draft,), result.text, header, {}).slot
    assert [slot.name for slot in outputs] == ["count"]


def test_header_write_mood_has_no_document_intents() -> None:
    header = workflow("header")
    context = replace(CONTEXT, zone=ZoneInfo(header.timezone))
    result = analyze("이 값을 설정해야 하나요?", header, context, ADMITTED)
    candidate, = result.candidates
    assert candidate.judgement.type == DecisionType.WRITE_MOOD
    assert [option.value for option in candidate.judgement.options] == ["UNSUPPORTED", "NOT_REQUEST", "NONE"]


# NP26A의 범위 밖 요청과 TC-1152의 짧은 구절을 header 등록으로 검증합니다.
@pytest.mark.parametrize("question", ["이번 주말 부산 날씨를 알려 주세요.", "도움말"])
def test_header_uncovered_offers_only_registered_outputs(question: str) -> None:
    header = workflow("header")
    context = replace(CONTEXT, zone=ZoneInfo(header.timezone))
    result = analyze(question, header, context, ADMITTED)
    item, = result.uncovered
    assert [option.value for option in item.judgement.options] == [
        "communications", "dlq", "GENERAL_HELP", "UNSUPPORTED", "CLARIFY", "OUT_OF_SCOPE",
        "NOT_REQUEST", "NONE",
    ]
    assert dict(item.outputs) == {"communications": ("communications", "occurredAt", "count"), "dlq": ("entries",)}


def test_document_choices_follow_registration_action() -> None:
    header = workflow("header")
    registration = replace(header, intents={
        **header.intents,
        "describeValue": TC.intents["explain"],
        "guideValue": TC.intents["howTo"],
    })
    context = replace(CONTEXT, zone=ZoneInfo(registration.timezone))
    read = analyze("어제 EQP-A1의 통신 건수 알려줘", registration, context, ADMITTED)
    candidate, = read.candidates
    assert [option.value for option in candidate.judgement.options] == [
        "KEEP", "NOT_REQUEST", "describeValue", "guideValue", "OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY", "NONE",
    ]
    write = analyze("이 값을 설정해야 하나요?", registration, context, ADMITTED)
    candidate, = write.candidates
    assert [option.value for option in candidate.judgement.options] == [
        "UNSUPPORTED", "guideValue", "NOT_REQUEST", "NONE",
    ]


# TC-0899, TC-0644, TC-0646, NP02A, NP02B, NP29A
@pytest.mark.parametrize("case", ["TC-0899", "TC-0644", "TC-0646", "NP02A", "NP02B", "NP29A"])
def test_nonrequest_is_not_a_write_candidate(questions: dict[str, str], case: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    assert all(item.draft.intent != "UNSUPPORTED" for item in result.candidates)
    if case in {"TC-0644", "TC-0646"}:
        assert not result.candidates and not result.uncovered


# NP30B
def test_output_points(questions: dict[str, str]) -> None:
    result = analyze(questions["NP30B"], TC, CONTEXT, ADMITTED)
    point, = (point for point in result.points if point.type == DecisionType.OUTPUTS)
    assert point.multiple
    assert {"activeWorks", "NONE"} <= {option.value for option in point.options}
    local = analyze(questions["NP30B"], TC, CONTEXT, ADMITTED - {DecisionType.OUTPUTS})
    assert point not in local.points
    assert local.local_clarify == (point.key,)


# TC-0037
def test_request_with_plural_reference_inherits_preceding_terms(questions: dict[str, str]) -> None:
    question = questions["TC-0037"]
    result = analyze(question, TC, CONTEXT, ADMITTED)
    candidate, = result.candidates
    assert candidate.draft.intent == "operational"
    assert candidate.draft.span.text(question) == "현재 두 항목이 각각 어떻게 나오나요"
    assert not result.uncovered
    anchors = tuple(result.text.mention(anchor) for anchor in candidate.draft.anchors)
    assert {"운영 상태", "진행 작업", "EQP-O213", "두 항목", "각각"} <= {
        item.span.text(question) for item in anchors
    }
    assert resolve_target(candidate.draft, (candidate.draft,), result.text, CONTEXT, TC, {}).slot.value == "EQP-O213"


@pytest.mark.parametrize("system, question, intents, pointer", [
    ("tc", "EQP-A1의 등록 포트가 비어 있더라도 그 값을 알려 주세요.", ("registration",), "그 값"),
    ("header", "어제 EQP-A1의 통신 건수가 비어 있을 수 있는데, 그 결과를 알려 주세요.",
     ("communications",), "그 결과"),
    ("header", "어제 EQP-A1의 통신 건수가 비어 있더라도 DLQ도 비어 있을 수 있는데, 둘 다 어떻게 나오나요?",
     ("communications", "dlq"), "둘 다"),
])
def test_discourse_reference_uses_registered_antecedents(
    system: str, question: str, intents: tuple[str, ...], pointer: str,
) -> None:
    registration = workflow(system)
    context = replace(CONTEXT, zone=ZoneInfo(registration.timezone))
    result = analyze(question, registration, context, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    assert tuple(draft.intent for draft in drafts) == intents
    assert not result.uncovered
    for draft in drafts:
        anchors = tuple(result.text.mention(anchor) for anchor in draft.anchors)
        assert any(item.clause == draft.clause and item.span.text(question) == pointer for item in anchors)
        assert any(item.clause != draft.clause and item.type == MentionType.INTENT for item in anchors)
        outputs = resolve_outputs(draft, drafts, result.text, registration, {}).slot
        assert {slot.name for slot in outputs} <= set(registration.intents[draft.intent].outputs)
    assert all({option.value for option in item.judgement.options} <= {
        *registration.intents, "KEEP", "NOT_REQUEST", "OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY", "NONE",
    } for item in result.candidates)


def test_discourse_intents_keep_their_own_antecedent_targets() -> None:
    header = workflow("header")
    context = replace(CONTEXT, zone=ZoneInfo(header.timezone))
    question = "어제 EQP-A1의 통신 건수가 비어 있더라도 EQP-B2의 DLQ도 비어 있을 수 있는데, 둘 다 어떻게 나오나요?"
    result = analyze(question, header, context, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    assert {draft.intent: resolve_target(draft, drafts, result.text, context, header, {}).slot.value
            for draft in drafts} == {"communications": "EQP-A1", "dlq": "EQP-B2"}


@pytest.mark.parametrize("question", [
    "EQP-A1의 등록 포트가 비어 있을 수도 있습니다. 그 값을 알려 주세요.",
    "EQP-A1의 등록 포트가 비어 있으면 그 값을 알려 주세요.",
    "EQP-A1의 등록 포트가 비어 있더라도 바로 알려 주세요.",
])
def test_discourse_reference_requires_same_sentence_and_antecedent(question: str) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    last = result.text.clauses[-1]
    assert all(item.draft.clause != last.id for item in result.candidates)
    assert any(item.clause == last.id for item in result.uncovered)


# TC-0065, NP27A, NP27B
@pytest.mark.parametrize("case, output", [("TC-0065", "port"), ("NP27A", "port"), ("NP27B", "ip")])
def test_excluded_output(questions: dict[str, str], case: str, output: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    draft, = (item.draft for item in result.candidates)
    slots = resolve_outputs(draft, (draft,), result.text, TC, {}).slot
    assert tuple(slot.name for slot in slots) == (output,)


# TC-0240, TC-0244, TC-0767, TC-0769, TC-0872, TC-0749, NP06A, NP07A, NP08A, NP09B
@pytest.mark.parametrize("case, count", [
        ("TC-0240", 1), ("TC-0244", 1), ("TC-0767", 2),
        ("TC-0769", 2), ("TC-0872", 1), ("TC-0749", 1), ("NP06A", 1),
        ("NP07A", 1), ("NP08A", 1), ("NP09B", 1),
])
def test_operation_absorbs_operand_requests(questions: dict[str, str], case: str, count: int) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    operations = build_operations(result.text, TC)
    assert len(operations) == count
    drafts = [item.draft for item in result.candidates if item.draft.origin == Origin.OPERATION]
    assert len(drafts) == count
    assert all(op.mention in draft.anchors for op, draft in zip(operations, drafts, strict=True))
    assert all(item.draft.intent not in {op.intent for op in operations} for item in result.candidates
               if item.draft.origin != Origin.OPERATION)
    assert not result.uncovered


# TC-0836, NP06B, NP07B
@pytest.mark.parametrize("case", ["TC-0836", "NP06B", "NP07B"])
def test_distribution_keeps_distinct_evidence(questions: dict[str, str], case: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    first, second = (item.draft for item in result.candidates)
    assert first.intent == second.intent
    assert first.span < second.span
    assert first.anchors != second.anchors


# NP06A/B의 비교와 분배를 별개의 절로 놓은 대조입니다.
def test_distribution_approval() -> None:
    question = "A-01과 A-02의 연결 상태를 비교해 주세요. A-01과 A-02의 연결 상태도 각각 보여 주세요."
    result = analyze(question, TC, CONTEXT, ADMITTED)
    point, = (item for item in result.points if item.type == DecisionType.DISTRIBUTION)
    assert [item.value for item in point.options] == ["OPERAND", "SPLIT", "NONE"]
    local = analyze(question, TC, CONTEXT, ADMITTED - {DecisionType.DISTRIBUTION})
    assert local.local_clarify == (point.key,)
    assert local.points == tuple(item for item in result.points if item != point)


# TC-0584
def test_period_attachment_approval(questions: dict[str, str]) -> None:
    question = questions["TC-0584"]
    result = analyze(question, TC, CONTEXT, ADMITTED)
    point, = (item for item in result.points if item.type == DecisionType.PERIOD_ATTACHMENT)
    local = analyze(question, TC, CONTEXT, ADMITTED - {DecisionType.PERIOD_ATTACHMENT})
    assert local.local_clarify == (point.key,)
    assert local.points == tuple(item for item in result.points if item != point)


# TC-0228
def test_equivalent_period_evidence_does_not_require_approval(questions: dict[str, str]) -> None:
    result = analyze(questions["TC-0228"], TC, CONTEXT, ADMITTED - {DecisionType.PERIOD_ATTACHMENT})
    assert not any(point.type == DecisionType.PERIOD_ATTACHMENT for point in result.points)
    assert result.local_clarify == ()


# NP20A, NP20B, TC-0750, TC-0760, TC-0880
@pytest.mark.parametrize("case", ["NP20A", "NP20B", "TC-0750", "TC-0760", "TC-0880"])
def test_producer_anchors(questions: dict[str, str], case: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    producer, = (item.draft for item in result.candidates if item.draft.origin == Origin.PRODUCER)
    assert producer.intent == "communications"
    anchors = [result.text.mention(anchor) for anchor in producer.anchors]
    assert {item.type for item in anchors} == {MentionType.TARGET, MentionType.PERIOD, MentionType.VALUE}
    if case.startswith("NP20"):
        assert next(item for item in anchors if item.type == MentionType.PERIOD).span.text(result.text.question) == "어제"
    if case == "TC-0750":
        assert any(isinstance(item.payload, PeriodTerm) and item.payload.kind == PeriodKind.REQUEST for item in anchors)
    assert [item.draft.intent for item in result.candidates].count("communications") == 1
    assert any(item.draft.intent == "dlq" for item in result.candidates)


# TC-0313, TC-0791
def test_candidate_choice_scope_and_order(questions: dict[str, str]) -> None:
    explanation = analyze(questions["TC-0313"], TC, CONTEXT, ADMITTED)
    assert [item.draft.intent for item in explanation.candidates] == ["registration", "connection", "explain"]
    for item in explanation.candidates:
        values = [option.value for option in item.judgement.options]
        assert values[:2] == ["KEEP", "NOT_REQUEST"]
        assert item.draft.intent not in values
        assert "permissions" not in values
    overflow = analyze(questions["TC-0791"], TC, CONTEXT, ADMITTED)
    assert [item.draft.intent for item in overflow.candidates] == [
        "connection", "operational", "registration", "flows", "demoScenario",
    ]


# TC-0110의 기간 미지원 사실을 같은 등록 의도의 명시적 언급으로 검증합니다.
def test_period_constraint_fact() -> None:
    result = analyze("제 권한을 어제 기준으로 확인해 주세요.", TC, CONTEXT, ADMITTED)
    candidate, = result.candidates
    assert candidate.draft.intent == "permissions"
    assert candidate.facts == ("permissions는 기간을 받지 않아 '어제' 기준으로 조회할 수 없습니다",)
    assert "OUT_OF_SCOPE" in {option.value for option in candidate.judgement.options}


# TC-0110, TC-0698
@pytest.mark.parametrize("case, intent", [
    pytest.param("TC-0110", "permissions", marks=pytest.mark.xfail(
        strict=True, reason="mentions.analyze_text가 COMM_LOG_READ 권한의 I를 만들지 않습니다",
    )),
    pytest.param("TC-0698", "permissions", marks=pytest.mark.xfail(
        strict=True, reason="mentions.analyze_text가 새 권한 요청에 I를 만들지 않습니다",
    )),
])
def test_registered_candidate_missing_from_mentions(questions: dict[str, str], case: str, intent: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    candidate, = result.candidates
    assert candidate.draft.intent == intent
    assert not result.uncovered


# TC-0048, TC-0880
@pytest.mark.parametrize("case, intent, output", [
    ("TC-0048", "operational", "activeWorks"), ("TC-0880", "communications", "occurredAt"),
])
def test_self_condition_preserves_request(
    questions: dict[str, str], case: str, intent: str, output: str,
) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    assert any(record.reason == NonRequestReason.SELF_CONDITION for record in result.text.non_requests)
    drafts = tuple(item.draft for item in result.candidates)
    draft, = (item for item in drafts if item.intent == intent)
    assert not result.uncovered
    assert not resolve_conditions(draft, drafts, result.text, TC)
    if case == "TC-0048":
        outputs = resolve_outputs(draft, drafts, result.text, TC, {}).slot
        assert [(slot.name, slot.status) for slot in outputs] == [(output, SlotStatus.FIXED)]
        assert resolve_target(draft, drafts, result.text, CONTEXT, TC, {}).slot.value == "EQP-O222"
    else:
        value, = (term for anchor in draft.anchors if isinstance(term := result.text.mention(anchor).payload, ValueTerm))
        assert value.outputs == ((intent, output),)
        assert value.selector == Selector.LATEST


# TC-0305
def test_document_choice_with_no_equipment(questions: dict[str, str]) -> None:
    result = analyze(questions["TC-0305"], TC, CONTEXT, ADMITTED)
    candidate, = result.candidates
    assert candidate.draft.intent == "operational"
    assert len(candidate.draft.anchors) == 2
    assert candidate.facts == ("operational에 지정된 대상이 없습니다",)
    assert "explain" in {option.value for option in candidate.judgement.options}


# TC-0899, TC-0775, TC-0878, TC-0879
@pytest.mark.parametrize("case, intents", [
    ("TC-0899", {"connection", "adminHowTo"}),
    ("TC-0775", {"operational", "registration"}),
    ("TC-0878", {"connection", "operational", "registration"}),
    ("TC-0879", {"dlq", "operational"}),
])
def test_independent_terms_remain_available(questions: dict[str, str], case: str, intents: set[str]) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    assert intents <= {item.draft.intent for item in result.candidates}
    assert all(not isinstance(result.text.mention(anchor).payload, WriteTerm)
               for item in result.candidates for anchor in item.draft.anchors)


# TC-0764, TC-0753, TC-0763, TC-0838, NP18B, NP20A, NP20B
@pytest.mark.parametrize("case, intent, offsets, selectors", [
    ("TC-0764", "dlq", (0, None), (Selector.LATEST,)),
    ("TC-0753", "dlq", (0, 0), (Selector.EARLIEST, Selector.LATEST)),
    ("TC-0763", "communications", (0, 0), (Selector.EARLIEST, Selector.EARLIEST)),
    ("TC-0838", "dlq", (-5, 5), (Selector.EARLIEST, Selector.LATEST)),
    ("NP18B", "dlq", (0, None), (Selector.EARLIEST, Selector.LATEST)),
        ("NP20A", "dlq", (0, None), (Selector.LATEST,)),
        ("NP20B", "dlq", (0, None), (Selector.LATEST,)),
])
def test_production_and_consumption_remain_bound(
    questions: dict[str, str], case: str, intent: str, offsets: tuple[int | None, int | None],
    selectors: tuple[Selector, ...],
) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    producer_selectors = tuple(slot.value for draft in drafts for slot in resolve_selectors(draft, result.text, TC))
    assert producer_selectors == selectors
    consumer = next(draft for draft in reversed(drafts) if draft.intent == intent)
    slots = resolve_period(consumer, drafts, result.text, CONTEXT, TC, {}).slot
    assert tuple(slot.dependency.offset_minutes if slot.dependency else None for slot in (slots.start, slots.end)) == offsets
    if case.startswith("NP20"):
        assert slots.start.dependency is not None
        assert slots.start.dependency.selector == Selector.LATEST
        target = resolve_target(consumer, drafts, result.text, CONTEXT, TC, {}).slot
        assert target.value == ("YARN-8" if case == "NP20A" else "YARN-3")


# TC-0880, TC-0881, TC-0882, TC-0787
@pytest.mark.parametrize("case, statuses", [
    ("TC-0880", (SlotStatus.INVALID, SlotStatus.FIXED)),
    ("TC-0881", (SlotStatus.FIXED, SlotStatus.INVALID)),
    ("TC-0882", (SlotStatus.FIXED, SlotStatus.INVALID)),
    ("TC-0787", (SlotStatus.UNRESOLVED, SlotStatus.FIXED)),
])
def test_consumer_checks_do_not_remove_producer(
    questions: dict[str, str], case: str, statuses: tuple[SlotStatus, SlotStatus],
) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    producer = next(draft for draft in drafts if draft.intent == "communications")
    consumer = next(draft for draft in drafts if draft.intent == "dlq")
    produced = resolve_period(producer, drafts, result.text, CONTEXT, TC, {}).slot
    consumed = resolve_period(consumer, drafts, result.text, CONTEXT, TC, {}).slot
    assert (produced.start.status, produced.end.status) == (SlotStatus.FIXED, SlotStatus.FIXED)
    assert (consumed.start.status, consumed.end.status) == statuses
    assert all(draft.intent != "UNSUPPORTED" for draft in drafts)


# TC-0784
def test_difference_keeps_producer_and_derived_read(questions: dict[str, str]) -> None:
    result = analyze(questions["TC-0784"], TC, CONTEXT, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    producer, consumer, difference = drafts
    assert difference.origin == Origin.OPERATION
    period = resolve_period(consumer, drafts, result.text, CONTEXT, TC, {}).slot
    assert period.end.dependency is not None
    assert period.end.dependency.producer == producer.id
    assert period.end.dependency.offset_minutes == 10


# TC-0784
def test_difference_has_two_operands_with_roles(questions: dict[str, str]) -> None:
    result = analyze(questions["TC-0784"], TC, CONTEXT, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    operation, = build_operations(result.text, TC)
    resolved = resolve_operation(operation, drafts, result.text, CONTEXT, TC)
    assert tuple(item.role for item in resolved.operands) == (OperandRole.BASELINE, OperandRole.COMPARAND)


# TC-0872, TC-0749
@pytest.mark.parametrize("case, intent", [("TC-0872", "modelDefinition"), ("TC-0749", "registration")])
def test_operation_and_independent_read(questions: dict[str, str], case: str, intent: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    operation, = build_operations(result.text, TC)
    resolved = resolve_operation(operation, drafts, result.text, CONTEXT, TC)
    if case == "TC-0872":
        assert resolved.status == SlotStatus.HELD
    else:
        assert resolved.operands[0].target.status == SlotStatus.UNRESOLVED
    independent, = (draft for draft in drafts if draft.intent == intent)
    target = resolve_target(independent, drafts, result.text, CONTEXT, TC, {}).slot
    assert target.status == SlotStatus.FIXED


# TC-0644, TC-0646, TC-0696, TC-0697
@pytest.mark.parametrize("case", ["TC-0644", "TC-0646", "TC-0696", "TC-0697"])
def test_reference_scopes(questions: dict[str, str], case: str) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    assert not result.candidates
    if case in {"TC-0644", "TC-0646"}:
        assert not result.uncovered
        assert not result.points
        assert result.text.of_type(MentionType.FORMAT)
    else:
        assert len(result.uncovered) == 1
        assert not any(point.type == DecisionType.REFERENCE for point in result.points)


# TC-0693, TC-0694, TC-0695, TC-0696, TC-0697
@pytest.mark.parametrize("case, intent, reference_index, clues", [
    ("TC-0693", "connection", 0, ("ETCH-BIRCH",)),
    ("TC-0694", "communications", 0, ("2026년 11월 12일 14시부터 15시까지",)),
    ("TC-0695", "dlq", 0, ("SORT-IBIS", "2026년 11월 15일 07시부터 08시까지")),
    ("TC-0696", "registration", 1, ("앞에서 못 끝낸 두 가지 중 두 번째", "BAKE-CINNAMON")),
    ("TC-0697", "CLARIFY", None, ("BAKE-HELIUM",)),
])
def test_resume_candidates(
    questions: dict[str, str], resume_contexts: dict[str, ApprovedContext], case: str, intent: str,
    reference_index: int | None, clues: tuple[str, ...],
) -> None:
    context = resume_contexts[case]
    result = analyze(questions[case], TC, context, ADMITTED)
    candidate, = result.candidates
    draft = candidate.draft
    assert draft.intent == intent
    assert draft.span == result.text.clause(draft.clause).span
    assert not result.uncovered
    anchors = tuple(result.text.mention(anchor) for anchor in draft.anchors)
    assert set(clues) <= {item.span.text(result.text.question) for item in anchors}
    assert any(item.type == MentionType.REFERENCE for item in anchors)
    assert all(item.type in {MentionType.REFERENCE, MentionType.TARGET, MentionType.PERIOD} for item in anchors)
    resume = resolve_resume(draft, result.text, context, {}, registration=TC)
    assert resume.slot.ref == (context.refs[reference_index].id if reference_index is not None else None)
    assert not resume.points
    assert not any(point.type == DecisionType.REFERENCE for point in result.points)
    if case in {"TC-0694", "TC-0695"}:
        period = resolve_period(draft, (draft,), result.text, context, TC, {}).slot
        assert period.start.status == period.end.status == SlotStatus.FIXED
        assert [item.id for item in result.text.mentions] == [f"m{i}" for i in range(1, len(result.text.mentions) + 1)]
    if case in {"TC-0693", "TC-0695", "TC-0696"}:
        assert resolve_target(draft, (draft,), result.text, context, TC, {}).slot.value == clues[-1 if case == "TC-0696" else 0]


# TC-0698
def test_cancelled_reference_is_not_resumed(
    questions: dict[str, str], resume_contexts: dict[str, ApprovedContext],
) -> None:
    result = analyze(questions["TC-0698"], TC, resume_contexts["TC-0698"], ADMITTED)
    assert all(item.draft.intent == "permissions" for item in result.candidates)
    assert not any(point.key.endswith("/resume") for point in result.points)


# TC-0646의 주제와 일치하는 승인 답변이 두 개인 경우입니다.
def test_presentation_reference_approval(questions: dict[str, str]) -> None:
    refs = tuple(ContextRef(f"a{i}", RefKind.HISTORY, RefTag.ANSWER, None, None, None, None,
                            (), (), ("dlq", "howTo"), i) for i in (1, 2))
    context = ApprovedContext(refs, CONTEXT.zone, CONTEXT.reference_time)
    question = questions["TC-0646"]
    result = analyze(question, TC, context, ADMITTED)
    point, = result.points
    assert point.type == DecisionType.REFERENCE
    assert {item.value for item in point.options} == {"a1", "a2", "NONE"}
    assert resolve_presentation(result.text, context, (), {}, registration=TC).slot.kind == FormatKind.BRIEF
    local = analyze(question, TC, context, ADMITTED - {DecisionType.REFERENCE})
    assert not local.points
    assert local.local_clarify == (point.key,)


def test_corpus_analysis(questions: dict[str, str]) -> None:
    assert sum(key.startswith("TC-") for key in questions) == 1200
    assert sum(key.startswith("NP") for key in questions) == 60
    for case, question in questions.items():
        try:
            check_analysis(analyze(question, TC, CONTEXT, ADMITTED), question)
        except AssertionError as error:
            raise AssertionError(case) from error


# TC-1057·1072·1076의 요청 논항과 인용 경계 대조입니다.
@pytest.mark.parametrize(("question", "focus"), [
    ("목록에서 맨 끝 행만 삭제해 주세요.", "목록에서 맨 끝 행만 삭제해 주세요"),
    ("알림 간격을 20분으로 바꿔 주세요.", "알림 간격을 20분으로 바꿔 주세요"),
    ("‘재시작해’라는 문구는 예시예요. 화면 설정은 변경해 주세요.", "화면 설정은 변경해 주세요"),
])
def test_write_scope_includes_arguments(question: str, focus: str) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    draft, = (item.draft for item in result.candidates if item.draft.intent == "UNSUPPORTED")
    assert draft.span.text(question) == focus


# TC-1109·1112의 공유 술어와 TC-0065의 같은 요구 대조입니다.
@pytest.mark.parametrize(("question", "missing"), [
    ("EQP-A1의 등록 포트와 내 휴가 잔여 일수를 구분해서 알려 주세요.", "내 휴가 잔여 일수"),
    ("EQP-A1의 연결 상태랑 부산행 버스 출발 시각을 한 번에 알려 줘.", "부산행 버스 출발 시각"),
    ("EQP-A1의 등록 포트를 확인한 뒤 야구 경기 시작 시각을 알려 주세요.", "야구 경기 시작 시각"),
    ("EQP-A1의 등록 IP와 포트를 각각 알려 주세요.", None),
])
def test_shared_predicate_retains_independent_uncovered_argument(question: str, missing: str | None) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    if missing is None:
        assert not result.uncovered
        assert len(result.candidates) == 1
    else:
        item, = result.uncovered
        assert missing in item.span.text(question)
        assert not item.span.overlaps(result.candidates[0].draft.span)


# TC-0657·0669와 NP10A·B의 등위 요구입니다.
@pytest.mark.parametrize(("question", "ordered"), [
    ("EQP-A1의 등록 포트와 EQP-B2의 연결 상태를 알려 주세요.", ("registration", "connection")),
    ("EQP-A1의 연결 상태, EQP-B2의 등록 포트를 알려 주세요.", ("connection", "registration")),
    ("EQP-A1의 등록 IP와 EQP-B2의 등록 포트를 알려 주세요.", ("registration", "registration")),
    ("EQP-A1의 등록 IP와 EQP-B2의 등록 IP를 알려 주세요.", ("registration", "registration")),
])
def test_coordinated_requirements_keep_their_own_source_order(question: str, ordered: tuple[str, ...]) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    first, second = tuple(item.draft for item in result.candidates)
    assert (first.intent, second.intent) == ordered
    assert "EQP-A1" in first.span.text(question) and "EQP-B2" not in first.span.text(question)
    assert "EQP-B2" in second.span.text(question) and "EQP-A1" not in second.span.text(question)
    assert first.span.end <= second.span.start


# TC-0706과 TC-0313의 문서 주제와 독립 조회 대조입니다.
@pytest.mark.parametrize(("question", "ordered"), [
    ("EQP-A1의 등록 포트를 알려 주세요. 화면에서 등록값 보는 방법과 제 로그인 권한도 알려 주세요.",
     ("registration", "howTo", "permissions")),
    ("EQP-A1의 연결 상태를 보여 주세요. 연결 상태를 화면에서 확인하는 방법도 알려 주세요.",
     ("connection", "howTo")),
    ("화면에서 등록값 보는 방법과 EQP-A1의 실제 등록 포트를 각각 알려 주세요.",
     ("howTo", "registration")),
])
def test_document_topic_does_not_duplicate_earlier_read(question: str, ordered: tuple[str, ...]) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    assert tuple(item.draft.intent for item in result.candidates) == ordered


# TC-0662의 문서 주제를 독립 운영 조회로 재사용하지 않습니다.
def test_document_comparison_does_not_repeat_an_operational_read(questions: dict[str, str]) -> None:
    result = analyze(questions["TC-0662"], TC, CONTEXT, ADMITTED)
    assert [item.draft.intent for item in result.candidates].count("operational") == 1
    assert any(item.draft.intent == "explain" for item in result.candidates)


@pytest.mark.parametrize(("case", "intents"), [
    ("TC-0662", ("registration", "operational", "explain")),
    ("TC-0681", ("permissions", "connection", "howTo")),
    ("TC-0682", ("operational", "demoScenario", "howTo")),
    ("TC-0709", ("modelDefinition", "connection", "operational", "howTo")),
    ("TC-0846", ("connection", "howTo")),
])
def test_document_complement_does_not_create_a_read(
    questions: dict[str, str], case: str, intents: tuple[str, ...],
) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    assert tuple(candidate.draft.intent for candidate in result.candidates) == intents


@pytest.mark.parametrize("case", ["TC-0043", "TC-0219"])
def test_lookup_scope_and_failure_explanation_reuse_the_requested_read(
    questions: dict[str, str], case: str,
) -> None:
    result = analyze(questions[case], TC, CONTEXT, ADMITTED)
    candidate, = result.candidates
    assert candidate.draft.clause == result.text.clauses[0].id
    assert result.uncovered == ()


def test_conditional_observation_is_evidence_for_cause_question(questions: dict[str, str]) -> None:
    # TC-1150
    result = analyze(questions["TC-1150"], TC, CONTEXT, ADMITTED)
    assert tuple(candidate.draft.intent for candidate in result.candidates) == ("investigate", "UNSUPPORTED")
    assert result.uncovered == ()


# TC-0095의 공통 요청과 TC-0752의 다른 의도 산출물 대조입니다.
@pytest.mark.parametrize(("question", "name"), [
    ("EQP-M421의 MES 메시지 이름은 어떤 것들이고, SOCKET 정의는 무엇인가요?", "MES"),
    ("EQP-M421의 SOCKET 메시지 이름은 어떤 것들이고, MES 정의는 무엇인가요?", "SOCKET"),
])
def test_coordinated_background_output_has_candidate_evidence(question: str, name: str) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    candidate, = result.candidates
    assert any(result.text.mention(anchor).type == MentionType.OUTPUT
               and result.text.mention(anchor).span.text(question) == name for anchor in candidate.draft.anchors)


# TC-0752·0781의 명시 경계와 선행 시각 혼합입니다.
@pytest.mark.parametrize("name", ["첫", "마지막"])
def test_value_consumer_keeps_explicit_boundary(name: str) -> None:
    question = f"어제 EQP-A1의 {name} 통신 시각을 확인하고, 08시부터 그 시각까지 DLQ 항목을 알려 주세요."
    result = analyze(question, TC, CONTEXT, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    producer, consumer = drafts
    assert producer.intent == "communications" and consumer.intent == "dlq"
    assert consumer.span.text(question).startswith("08시부터")
    assert any(result.text.mention(anchor).span.text(question) == "08시부터" for anchor in consumer.anchors)


# TC-0693·0694와 같은 보충값이 들어오되 이어받기 요청 절에 등록 용어도 있습니다.
@pytest.mark.parametrize(("case", "question", "intent", "field"), [
    ("TC-0693", "ETCH-BIRCH예요. 그 설비의 연결 상태를 계속 확인해 주시겠어요?", "connection", MentionType.TARGET),
    ("TC-0694", "어제 오전 8시부터 9시까지예요. 그 시간으로 통신 건수를 이어서 확인해 주세요.",
     "communications", MentionType.PERIOD),
])
def test_named_resume_retains_previous_clause_argument(
    resume_contexts: dict[str, ApprovedContext], case: str, question: str, intent: str, field: MentionType,
) -> None:
    context = resume_contexts[case]
    analysis = analyze(question, TC, context, ADMITTED)
    candidate, = analysis.candidates
    draft = candidate.draft
    assert draft.intent == intent
    assert any(item.type == field and item.clause != draft.clause for item in
               (analysis.text.mention(anchor) for anchor in draft.anchors))
    assert resolve_resume(draft, analysis.text, context, {}, registration=TC).slot.ref == context.refs[0].id
    without_context = analyze(question, TC, CONTEXT, ADMITTED)
    ordinary, = without_context.candidates
    assert resolve_resume(ordinary.draft, without_context.text, CONTEXT, {}, registration=TC).slot.ref is None


# TC-0064의 자기 존재 조건과 별도 대상 대조입니다.
@pytest.mark.parametrize(("question", "count"), [
    ("EQP-A1의 등록 IP를 확인하고, 등록 포트가 있으면 같이 알려 주세요.", 1),
    ("EQP-A1의 등록 포트를 확인하고, 등록 IP가 있으면 함께 알려 주세요.", 1),
    ("EQP-A1의 등록 IP를 확인하고, EQP-B2의 등록 포트가 있으면 같이 알려 주세요.", 2),
    ("EQP-A1의 등록 IP를 먼저 확인해 주세요. 등록 포트가 있으면 같이 알려 주세요.", 2),
])
def test_self_condition_join_only_shares_same_request(question: str, count: int) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    assert len([item for item in result.candidates if item.draft.intent == "registration"]) == count
    assert not result.uncovered


def test_header_coordinated_scope_uses_registered_intents_and_targets() -> None:
    header = workflow("header")
    context = replace(CONTEXT, zone=ZoneInfo(header.timezone))
    analysis = analyze("어제 EQP-A1의 통신 건수와 EQP-B2의 DLQ 항목을 알려 주세요.", header, context, ADMITTED)
    drafts = tuple(item.draft for item in analysis.candidates)
    assert tuple(draft.intent for draft in drafts) == ("communications", "dlq")
    assert [resolve_target(draft, drafts, analysis.text, context, header, {}).slot.value
            for draft in drafts] == ["EQP-A1", "EQP-B2"]
    assert not analysis.uncovered


# TC-0237: 문두 기간은 등위 조회에 공유되고 새 기간은 독립합니다.
@pytest.mark.parametrize(("system", "question", "shared"), [
    ("tc", "어제 EQP-A1의 마지막 통신 시각과 EQP-B2의 통신 건수를 각각 알려 주세요.", True),
    ("header", "어제 EQP-A1의 마지막 통신 시각과 오늘 EQP-B2의 통신 건수를 각각 알려 주세요.", False),
])
def test_parallel_reads_distinguish_shared_prefix_from_local_window(
    system: str, question: str, shared: bool,
) -> None:
    registration = workflow(system)
    analysis = analyze(question, registration, CONTEXT, ADMITTED)
    drafts = tuple(item.draft for item in analysis.candidates)
    first, second = (resolve_period(draft, drafts, analysis.text, CONTEXT, registration, {}).slot for draft in drafts)
    assert first.start.status == second.start.status == SlotStatus.FIXED
    assert (first.start.value == second.start.value) is shared


# TC-0692: 같은 조회의 시각·건수에 뒤따르는 공통 기간을 붙입니다.
@pytest.mark.parametrize("system", ["tc", "header"])
def test_coordinated_outputs_keep_trailing_window(system: str) -> None:
    registration = workflow(system)
    analysis = analyze("EQP-A1의 최초 통신 시각과 건수를 어제 기준으로 알려 주세요.", registration, CONTEXT, ADMITTED)
    candidate, = analysis.candidates
    assert not analysis.uncovered
    draft = candidate.draft
    period = resolve_period(draft, (draft,), analysis.text, CONTEXT, registration, {}).slot
    assert period.start.status == period.end.status == SlotStatus.FIXED
    assert {slot.name for slot in resolve_outputs(draft, (draft,), analysis.text, registration, {}).slot} == {
        "occurredAt", "count",
    }


# TC-0733: 실제 조회와 설명의 등위 주제를 분리합니다.
def test_read_scope_excludes_terms_from_explanation_topic(questions: dict[str, str]) -> None:
    analysis = analyze(questions["TC-0733"], TC, CONTEXT, ADMITTED)
    read, = (item.draft for item in analysis.candidates if item.draft.intent == "modelDefinition")
    explanation, = (item.draft for item in analysis.candidates if item.draft.intent == "explain")
    assert read.span.end <= explanation.span.start
    assert "모델 메시지 정의와 실제 통신 기록" in explanation.span.text(analysis.text.question)
    outputs = resolve_outputs(read, tuple(item.draft for item in analysis.candidates), analysis.text, TC, {})
    assert {slot.name for slot in outputs.slot} == {"secsMessage", "socketMessage", "mesMessage"}


# TC-1113과 독립 요청이 나란히 있는 대조입니다.
@pytest.mark.parametrize(("question", "intents"), [
    ("TC 권한 코드가 뜻하는 바를 설명해 주고 내 권한을 늘려 줘.", ("explain", "UNSUPPORTED")),
    ("EQP-A1의 등록 포트를 확인하고 EQP-B2의 등록 포트도 변경해 주세요.",
     ("registration", "UNSUPPORTED")),
])
def test_write_object_does_not_become_another_read(question: str, intents: tuple[str, ...]) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    assert tuple(item.draft.intent for item in result.candidates) == intents


# TC-0761: 명시한 시작 경계와 생산값 종료 경계를 같은 소비 후보에 보존합니다.
def test_dependency_edge_stays_with_its_consumer(questions: dict[str, str]) -> None:
    analysis = analyze(questions["TC-0761"], TC, CONTEXT, ADMITTED)
    producer, consumer, independent = (item.draft for item in analysis.candidates)
    assert {analysis.text.mention(anchor).span.text(analysis.text.question) for anchor in consumer.anchors} >= {
        "오후 2시부터", "그 시각까지",
    }
    assert consumer.span.end <= independent.span.start
    period = resolve_period(consumer, (producer, consumer, independent), analysis.text, CONTEXT, TC, {}).slot
    assert period.end.dependency is not None and period.end.dependency.producer == producer.id
    independent_period = resolve_period(independent, (producer, consumer, independent), analysis.text, CONTEXT, TC, {}).slot
    assert independent_period.start.status == independent_period.end.status == SlotStatus.ABSENT


# TC-0851: 이어받을 대상이 승인 문맥과 일치할 때만 앞 문장의 대상 정정을 결합합니다.
@pytest.mark.parametrize("original", ["TAPE-PLUME", "TAPE-CEDAR"])
def test_target_replacement_is_owned_by_the_approved_resume(original: str) -> None:
    source = cast(dict[str, ContextFixture], json.loads(EFFECTIVE_CONTEXTS.read_text(encoding="utf-8-sig")))
    context = replace(CONTEXT, refs=tuple(replace(_resume_ref(item), target_type=None)
                                         for item in source["TC-0851"]["refs"].values()))
    question = f"먼저 요청한 DLQ의 설비를 {original}에서 TAPE-BEECH로 바꿔 주세요. 같은 DLQ만 이어서 확인해 주세요."
    result = analyze(question, TC, context, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    displaced = {question[record.span.start:record.span.end] for record in result.text.non_requests
                 if record.reason == NonRequestReason.PARAMETER}
    if original == "TAPE-PLUME":
        resumed, = drafts
        assert resolve_resume(resumed, result.text, context, {}, registration=TC).slot.ref == context.refs[0].id
        assert resolve_target(resumed, drafts, result.text, context, TC, {}).slot.value == "TAPE-BEECH"
        assert original in displaced
    else:
        assert any(draft.intent == "UNSUPPORTED" for draft in drafts)
        assert original not in displaced


# TC-1126, TC-1137, TC-1019
@pytest.mark.parametrize(("question", "focused"), [
    ("어제 DEVICE-R1의 통신 건수를 알려 주고, 잔액이 부족하면 송금을 보류해 줘.",
     "잔액이 부족하면 송금을 보류해 줘"),
    ("어제 DEVICE-R2의 DLQ 항목을 보여 주고, 냉장고 문이 열려 있으면 따로 알려 줘.",
     "냉장고 문이 열려 있으면 따로 알려 줘"),
    ("그 안내는 취소했어요. 오늘 식단을 짜 줘.", "오늘 식단을 짜 줘"),
])
def test_unmatched_request_retains_its_own_condition(question: str, focused: str) -> None:
    result = analyze(question, workflow("header"), CONTEXT, ADMITTED)
    assert any(item.span.text(question) == focused for item in result.uncovered)
    assert all("취소했어요" not in item.span.text(question) for item in result.uncovered)


# TC-0543, TC-0558, TC-0582
@pytest.mark.parametrize(("question", "expected"), [
    ("어제 EQP-A1에서 경고가 반복됐는데, 설정값과 통신 기록을 대조해 원인을 조사해 주세요.", True),
    ("어제 EQP-A2의 통신 내역에서 기록이 비어 있는 게 변경 때문인지 조사해 주세요.", True),
    ("어제 EQP-A3의 통신 기록을 보여 주고, 시험 문제가 틀린 이유도 알려 주세요.", False),
])
def test_evidence_request_exposes_registered_investigation(question: str, expected: bool) -> None:
    for registration in (TC, workflow("header")):
        result = analyze(question, registration, CONTEXT, ADMITTED)
        assert any(registration.intents[draft.intent].action == "INVESTIGATE" for item in result.candidates
                   if (draft := item.draft).intent in registration.intents) == (expected and registration is TC)


# TC-0680, TC-0716, TC-1132
@pytest.mark.parametrize(("question", "focus"), [
    ("모델 메시지와 실제 통신 기록의 차이가 무엇인지 알려 주세요.", "모델 메시지와 실제 통신 기록"),
    ("등록값과 관측된 연결이 어떻게 다른지 설명해 주세요.", "등록값과 관측된 연결"),
    ("설비 등록 정보를 보는 법과 어깨 운동 자세를 같이 알려 줘.", "설비 등록 정보를 보는 법"),
])
def test_document_scope_keeps_its_comparison_and_stops_at_peer(question: str, focus: str) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    documents = [item.draft.span.text(question) for item in result.candidates
                 if item.draft.intent in TC.intents and TC.intents[item.draft.intent].document is not None]
    assert any(focus in span and "어깨" not in span for span in documents)
    if "어깨" in question:
        assert any(item.span.text(question).startswith("어깨 운동") for item in result.uncovered)


# TC-0877
@pytest.mark.parametrize(("separator", "edge", "expected"), [
    ("잡히면", "그 뒤 10분 동안", True),
    ("잡히면", "그 시각부터 오전 10시까지", True),
    ("보여 주고", "그 뒤 10분 동안", False),
])
def test_condition_instant_has_its_own_producer(separator: str, edge: str, expected: bool) -> None:
    question = f"어제 DEVICE-R1의 통신 기록에서 첫 시각이 {separator}, {edge} DLQ 항목을 보여 주세요."
    result = analyze(question, workflow("header"), CONTEXT, ADMITTED)
    assert any(item.draft.origin == Origin.PRODUCER and item.draft.intent == "communications"
               for item in result.candidates) == expected


# TC-1047
def test_ungrounded_write_mood_offers_out_of_scope() -> None:
    result = analyze("실내 조명을 끄려면 어디에서 바꿔요?", workflow("header"), CONTEXT, ADMITTED)
    point, = (item.judgement for item in result.candidates if item.judgement.type == DecisionType.WRITE_MOOD)
    assert {"OUT_OF_SCOPE", "UNSUPPORTED"} <= {option.value for option in point.options}


# TC-0850
@pytest.mark.parametrize(("label", "expected"), [("두 칸", {"registration", "connection"}), ("세 칸", set())])
def test_report_fields_refer_to_the_numbered_labels(label: str, expected: set[str]) -> None:
    question = f"점검표에 ‘설정 IP’와 ‘관측된 연결’ 두 칸이 있습니다. EQP-R1의 {label}에 들어갈 값을 보여 주세요."
    result = analyze(question, TC, CONTEXT, ADMITTED)
    assert {item.draft.intent for item in result.candidates} == expected


# TC-0041, TC-0166, TC-0200, TC-0207, TC-0224
@pytest.mark.parametrize(("system", "question", "outputs", "instant"), [
    ("tc", "EQP-R1의 작업 번호가 없으면 빈 목록으로 표시하고, 운영 상태는 따로 적어 줘.",
     {"activeWorks", "operationalState"}, False),
    ("tc", "EQP-R2의 모델 Flow가 조회되지 않은 건가요, 조회는 됐지만 업무 목록이 비어 있는 건가요?",
     {"workflowName"}, False),
    ("header", "어제 DEVICE-R1의 통신 기록이 없으면 따로 표시하고, 있으면 최초 발생 시각을 알려 줘.",
     {"occurredAt"}, True),
    ("header", "어제 DEVICE-R2의 통신 기록이 일부만 보인다면 마지막 통신 시각을 확정할 수 있나요?",
     {"occurredAt"}, True),
    ("header", "어제 DEVICE-R3의 통신 로그를 보고 출처 없는 행을 포함한 통신 건수를 알려 줘.",
     {"count"}, False),
])
def test_shared_observation_keeps_the_requested_outputs(
    system: str, question: str, outputs: set[str], instant: bool,
) -> None:
    registration = workflow(system)
    result = analyze(question, registration, CONTEXT, ADMITTED)
    draft, = (item.draft for item in result.candidates)
    assert not result.uncovered
    anchored_outputs = {name for anchor in draft.anchors
                        if isinstance(term := result.text.mention(anchor).payload, OutputTerm)
                        for intent, name in term.outputs if intent == draft.intent}
    assert anchored_outputs == outputs
    if len(outputs) == 1:
        assert {item.name for item in resolve_outputs(draft, (draft,), result.text, registration, {}).slot} == outputs
    assert not resolve_conditions(draft, (draft,), result.text, registration)
    assert bool(resolve_selectors(draft, result.text, registration)) == instant
    if system == "header":
        assert resolve_period(draft, (draft,), result.text, CONTEXT, registration, {}).slot.start.status == SlotStatus.FIXED


def test_separate_observation_windows_are_retained() -> None:
    question = "어제 DEVICE-R1의 통신 기록을 보여 주고 오늘 DEVICE-R2의 마지막 통신 시각을 알려 줘."
    result = analyze(question, workflow("header"), CONTEXT, ADMITTED)
    assert len(result.candidates) == 2


# TC-0568
@pytest.mark.parametrize(("question", "expected"), [
    ("어제 EQP-A1과 EQP-A2 중 EQP-A2에만 지연이 있었는데, 설비별 기록을 대조해 원인을 확인해 줘.", True),
    ("어제 EQP-B1과 EQP-B2에서 차이가 났는데, 각 장비별 로그를 대조해 영향을 확인해 줘.", True),
    ("어제 EQP-A1과 EQP-A2가 지연됐는데, 새 접수 건의 원인을 조사해 줘.", False),
])
def test_explicit_per_entity_investigation_retains_background_targets(question: str, expected: bool) -> None:
    for registration in (TC, workflow("header")):
        result = analyze(question, registration, CONTEXT, ADMITTED)
        drafts = tuple(item.draft for item in result.candidates if item.draft.intent in registration.intents
                       and registration.intents[item.draft.intent].action == "INVESTIGATE")
        assert len(drafts) == (2 if expected and registration is TC else 0)
        if drafts:
            targets = tuple(resolve_target(draft, drafts, result.text, CONTEXT, registration, {}).slot.value
                            for draft in drafts)
            assert targets[0] != targets[1] and all(targets)


# TC-0843
@pytest.mark.parametrize("question", [
    "EQP-R1의 오늘 통신 로그라고 적었는데 어제가 맞아요. 그 구간의 건수와 지금 작업 번호를 보여 줘.",
    "EQP-R2의 그제 통신 기록이라고 했는데 어제가 맞습니다. 그 기간의 건수와 현재 운영 상태를 알려 줘.",
])
def test_corrected_window_only_binds_to_the_referenced_observation(question: str) -> None:
    result = analyze(question, TC, CONTEXT, ADMITTED)
    lookup, current = (item.draft for item in result.candidates)
    assert (lookup.intent, current.intent) == ("communications", "operational")
    assert not result.uncovered
    assert resolve_period(lookup, (lookup, current), result.text, CONTEXT, TC, {}).slot.start.status == SlotStatus.FIXED
    assert resolve_period(current, (lookup, current), result.text, CONTEXT, TC, {}).slot.start.status == SlotStatus.ABSENT


def test_uncorrected_output_without_an_intent_does_not_open_a_lookup() -> None:
    result = analyze("그 구간의 건수와 지금 작업 번호를 볼 수 있나요?", TC, CONTEXT, ADMITTED)
    assert all(item.draft.intent != "communications" for item in result.candidates)


def test_header_correction_preserves_another_explicit_target_and_window() -> None:
    registration = workflow("header")
    question = ("DEVICE-R1의 오늘 통신 기록이라고 적었는데 어제가 맞아요. "
                "그 구간의 건수와 오늘 DEVICE-R2의 DLQ 항목을 보여 줘.")
    result = analyze(question, registration, CONTEXT, ADMITTED)
    drafts = tuple(item.draft for item in result.candidates)
    assert tuple(draft.intent for draft in drafts) == ("communications", "dlq")
    assert tuple(resolve_target(draft, drafts, result.text, CONTEXT, registration, {}).slot.value
                 for draft in drafts) == ("DEVICE-R1", "DEVICE-R2")
    starts = tuple(resolve_period(draft, drafts, result.text, CONTEXT, registration, {}).slot.start.value
                   for draft in drafts)
    assert all(starts) and starts[0] != starts[1]
