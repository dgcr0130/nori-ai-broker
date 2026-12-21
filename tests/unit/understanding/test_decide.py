import csv
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from conftest import workflow
from nori_ai_broker.registration import ConditionRule, WorkflowRegistration
from nori_ai_broker.understanding import decide as decision
from nori_ai_broker.understanding.candidates import analyze
from nori_ai_broker.understanding.convert import to_plan
from nori_ai_broker.understanding.types import (
    KEEP, NONE_OPTION, NOT_REQUEST, Analysis, Answers, ApprovedContext, Candidate, CandidateVerdict,
    Clause, ClauseMood, ContextRef, CoverageVerdict, DecidedBy, DecisionPoint, DecisionType, Dependency,
    Draft, ExtraVerdict, FormatKind, FormatTerm, IntentTerm, JsonValue, Mention, MentionType, NeedKind, NonRequest, NonRequestReason, Option, Origin,
    OutputSlot, OutputState, OutputTerm,
    Need, ParseStatus, PeriodEdge, PeriodKind, PeriodSlots, PeriodTerm, PointVerdict,
    ReferenceKind, ReferenceTerm, RefKind, RefTag, Resolution, Selector,
    SlotStatus, SlotValue, Source, Span,
    TargetKind, TargetTerm, TextAnalysis, UncoveredClause, Verdict,
)


CONTEXT = ApprovedContext((), ZoneInfo("Asia/Seoul"), datetime(2026, 12, 14, 3, tzinfo=UTC))
EMPTY_VERDICT = Verdict((), (), (), ())


def _candidate(draft: Draft) -> Candidate:
    point = DecisionPoint(f"{draft.id}/judgement", DecisionType.CANDIDATE, draft.id, "",
                          tuple(Option(name, name) for name in (KEEP, NOT_REQUEST, NONE_OPTION)), False)
    return Candidate(draft, point, ())


def _analysis(count: int = 1) -> Analysis:
    question = " ".join(f"ANVIL-{index:02} 연결 확인" for index in range(1, count + 1))
    clauses = tuple(Clause(f"c{index}", Span(start, start + 14), ClauseMood.REQUEST)
                    for index, start in enumerate(range(0, len(question), 15), 1))
    targets = tuple(Mention(f"m{index}", MentionType.TARGET, Span(clause.span.start, clause.span.start + 8),
                            clause.id, TargetTerm(TargetKind.EXPLICIT, "EQP", f"ANVIL-{index:02}", None))
                    for index, clause in enumerate(clauses, 1))
    candidates = tuple(_candidate(Draft(f"S{index}", "connection", (target.id,), clause.id,
                                        clause.span, Origin.TERM))
                       for index, (target, clause) in enumerate(zip(targets, clauses, strict=True), 1))
    return Analysis(TextAnalysis(question, clauses, targets, ()), CONTEXT, candidates, (), (), count + 1, ())


def _keep(analysis: Analysis) -> Verdict:
    return replace(EMPTY_VERDICT, candidates=tuple(CandidateVerdict(item.draft.id, KEEP)
                                                  for item in analysis.candidates))


def test_conditional_empty_output_is_still_requested() -> None:
    # TC-0041
    registration = workflow("tc")
    question = "장비 EQP-O217의 운영 스냅샷에서 작업 번호가 없으면 빈 목록으로 표시하고, 운영 상태는 따로 적어 주실래요?"
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    graph = decision.decide(analysis, _keep(analysis), registration)
    need, = graph.needs
    assert {output.name for output in need.outputs if output.status == SlotStatus.FIXED} == {
        "activeWorks", "operationalState",
    }


def test_header_approved_target_carries_through_same_sentence() -> None:
    # TC-0773의 등록 교체 변형
    registration = workflow("header")
    context = replace(CONTEXT, refs=(
        ContextRef("request-target", RefKind.REQUEST, RefTag.TARGET, "resource", "LINE-4", None, None, (), (), (), 0),
    ))
    question = "그 설비에서 어제 통신 건수를 보여 주고, 그제 DLQ도 확인해 주세요."
    analysis = analyze(question, registration, context, frozenset(DecisionType))
    graph = decision.decide(analysis, _keep(analysis), registration)
    assert [(need.intent, need.target.source, need.target.value) for need in graph.needs] == [
        ("communications", Source.REQUEST, "LINE-4"), ("dlq", Source.REQUEST, "LINE-4"),
    ]
    assert [tuple(output.name for output in need.outputs) for need in graph.needs] == [("count",), ("entries",)]


def test_compound_output_qualifier_does_not_create_missing_field() -> None:
    # TC-0839
    registration = workflow("tc")
    question = "ROLL-CHIVE의 등록 IP와 모델 Flow 작업명을 각각 확인해서 보고서 첫 줄에는 등록 IP를, 둘째 줄에는 Flow 작업명을 적어 주시겠어요?"
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    assert tuple(candidate.draft.intent for candidate in analysis.candidates) == ("registration", "flows")
    graph = decision.decide(analysis, _keep(analysis), registration)
    flow, = (need for need in graph.needs if need.intent == "flows")
    assert [(output.name, output.status) for output in flow.outputs] == [("workflowName", SlotStatus.FIXED)]


def test_list_cardinality_describes_the_same_read() -> None:
    # TC-0029
    registration = workflow("tc")
    question = "설비 EQP-O205에서 진행 중인 작업이 여러 개라면 작업 ID를 빠짐없이 확인할 수 있나요?"
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    verdict = Verdict(tuple(CandidateVerdict(candidate.draft.id,
                                             KEEP if candidate.draft.clause == "c2" else NOT_REQUEST)
                            for candidate in analysis.candidates), (), (), ())
    need, = decision.decide(analysis, verdict, registration).needs
    assert need.conditions == ()
    assert need.target.value == "EQP-O205"


def test_available_timestamp_does_not_require_an_extra_execution_condition() -> None:
    # TC-0877
    registration = workflow("tc")
    question = ("2026년 11월 27일 07시부터 08시까지 RINSE-WREN의 통신 기록에 첫 시각이 잡히면 "
                "그 뒤 20분 동안 DLQ에 들어간 항목을 알려 주고, 첫 시각과 상관없이 지금 등록 IP도 볼 수 있나요?")
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    graph = decision.decide(analysis, _keep(analysis), registration)
    producer, consumer, independent = graph.needs
    assert consumer.conditions == independent.conditions == ()
    assert consumer.period.start.dependency is not None
    assert consumer.period.start.dependency.producer == producer.id


def test_two_timestamps_bind_to_chronological_windows() -> None:
    # TC-0788
    registration = workflow("tc")
    question = ("2026년 11월 7일 14시부터 15시까지 DUST-MIRROR의 마지막 통신을 확인하고, "
                "15시부터 16시까지 나온 마지막 통신도 확인해서 두 시각 사이의 통신 이름을 보여 주시겠어요?")
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    early, late, consumer = decision.decide(analysis, _keep(analysis), registration).needs
    first = consumer.period.start.dependency
    last = consumer.period.end.dependency
    assert first is not None and last is not None
    assert (first.producer, last.producer) == (early.id, late.id)
    assert first.selector == last.selector == Selector.LATEST


def test_comparison_uses_derived_window_and_independent_window() -> None:
    # TC-0778
    registration = workflow("tc")
    question = ("2026년 11월 23일 06시부터 07시까지 CHILL-MIST의 첫 통신 이후 10분 구간과 "
                "그날 오전 08시부터 08시 10분까지의 통신 건수를 비교하고, 처음 잡힌 시각도 같이 알려 주시겠어요?")
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    producer, consumer = decision.decide(analysis, _keep(analysis), registration).needs
    assert consumer.operation is not None
    derived, explicit = consumer.operation.operands
    assert derived.output.value == explicit.output.value == "count"
    assert derived.period.start.dependency is not None
    assert derived.period.start.dependency.producer == producer.id
    assert explicit.period.start.value == datetime(2026, 11, 22, 23, tzinfo=UTC)


def test_derived_difference_has_no_duplicate_read() -> None:
    # TC-0837
    registration = workflow("tc")
    question = ("2026년 11월 18일 오전 9시부터 10시까지 SEAL-PUMICE의 첫 통신 시각을 찾아 알려 주시고, "
                "그 시각부터 오전 10시까지의 통신 건수가 같은 날 오전 8시부터 9시까지를 기준으로 몇 건 늘거나 줄었는지 계산해 주시겠어요?")
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    producer, consumer = decision.decide(analysis, _keep(analysis), registration).needs
    assert consumer.operation is not None
    base, compared = consumer.operation.operands
    assert base.period.start.value == datetime(2026, 11, 17, 23, tzinfo=UTC)
    assert compared.period.start.dependency is not None
    assert compared.period.start.dependency.producer == producer.id


@pytest.mark.parametrize("verdict", [None, replace(EMPTY_VERDICT, candidates=(CandidateVerdict("S1", NONE_OPTION),))])
def test_unanswered_candidate_keeps_server_fixed_slots(verdict: Verdict | None) -> None:
    graph = decision.decide(_analysis(), verdict, workflow("tc"))
    need, = graph.needs
    assert (need.kind, need.intent, need.decided_by) == (NeedKind.CLARIFY, "CLARIFY", DecidedBy.SERVER_UNIQUE)
    assert need.target.value == "ANVIL-01"
    assert need.outputs[0].name == "connectionState"


def test_local_clarify_does_not_accept_unasked_verdict() -> None:
    analysis = replace(_analysis(2), local_clarify=("S1/judgement",))
    graph = decision.decide(analysis, _keep(analysis), workflow("tc"))
    assert [need.kind for need in graph.needs] == [NeedKind.CLARIFY, NeedKind.READ]


def test_not_request_records_clause_and_target() -> None:
    analysis = _analysis()
    verdict = replace(EMPTY_VERDICT, candidates=(CandidateVerdict("S1", NOT_REQUEST),))
    graph = decision.decide(analysis, verdict, workflow("tc"))
    assert graph.needs == ()
    assert graph.unanswered == ()
    assert graph.non_requests[0].mentions == ("m1",)
    assert graph.non_requests[0].reason == NonRequestReason.BACKGROUND


def test_requested_clause_and_unused_target_are_accounted_for() -> None:
    # NP06A의 빠진 두 번째 설비와 별도의 미대응 요청 절입니다.
    analysis = _analysis(2)
    missing = Mention("m3", MentionType.TARGET, Span(9, 14), "c1",
                      TargetTerm(TargetKind.EXPLICIT, "EQP", "ANVIL-03", None))
    first = analysis.candidates[0]
    candidate = replace(first, draft=replace(first.draft, span=Span(0, 8)))
    analysis = replace(analysis, text=replace(analysis.text, mentions=(*analysis.text.mentions, missing)),
                       candidates=(candidate,))
    graph = decision.decide(analysis, _keep(analysis), workflow("tc"))
    assert graph.unanswered == ("m3", "c2")
    assert graph.needs[0].kind == NeedKind.READ


@pytest.mark.parametrize("producer", ["missing", "S1"])
def test_missing_producer_holds_only_consumer(monkeypatch: pytest.MonkeyPatch, producer: str) -> None:
    # NP18A의 생산자가 누락된 경우입니다.
    analysis = _analysis(2)
    contract = workflow("tc")
    resolve_period = decision.resolve_period

    def period(draft: Draft, drafts: tuple[Draft, ...], text: TextAnalysis, context: ApprovedContext,
               registration: WorkflowRegistration, answers: Answers) -> Resolution[PeriodSlots]:
        original = resolve_period(draft, drafts, text, context, registration, answers)
        if draft.id != "S2":
            return original
        missing = SlotValue(None, Source.DEPENDENCY, SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE,
                            (), None, Dependency(producer, "occurredAt", Selector.LATEST, 0))
        return Resolution(PeriodSlots(missing, original.slot.end), ())

    monkeypatch.setattr(decision, "resolve_period", period)
    graph = decision.decide(analysis, _keep(analysis), contract)
    assert graph.needs[0].period.start.status == SlotStatus.ABSENT
    assert graph.needs[1].period.start.status == SlotStatus.INVALID
    assert graph.unanswered == ("c2",)


def test_existing_anchor_rejects_extra() -> None:
    # NP18A의 중복 investigate를 버립니다.
    analysis = _analysis()
    verdict = replace(_keep(analysis), extra=(ExtraVerdict("m1", "READ", "investigate"),
                                             ExtraVerdict("c1", "READ", "investigate")))
    graph = decision.decide(analysis, verdict, workflow("tc"))
    assert [need.intent for need in graph.needs] == ["connection"]


@pytest.mark.parametrize("names, intent", [(('connection', 'connection'), 'connection'),
                                           (('connection', 'registration'), 'CLARIFY')])
def test_extra_duplicates_and_conflicts(names: tuple[str, ...], intent: str) -> None:
    analysis = replace(_analysis(), candidates=())
    verdict = replace(EMPTY_VERDICT, extra=tuple(ExtraVerdict("m1", "READ", name) for name in names))
    graph = decision.decide(analysis, verdict, workflow("tc"))
    assert [need.intent for need in graph.needs] == [intent]


def test_overflow_starts_at_fifth_independent_need() -> None:
    # TC-0791의 독립 요구 상한입니다.
    analysis = _analysis(5)
    graph = decision.decide(analysis, _keep(analysis), workflow("tc"))
    assert graph.needs == ()
    assert graph.overflow == analysis.text.clauses[4].span


def test_coverage_validates_outputs_against_chosen_intent() -> None:
    # TC-0148에서 미대응 절의 산출물은 의도별로 검증합니다.
    analysis = _analysis()
    point = DecisionPoint("U1/judgement", DecisionType.UNCOVERED, "U1", "",
                          (Option("connection", ""), Option(NONE_OPTION, "")), False)
    uncovered = UncoveredClause("U1", "c1", analysis.text.clauses[0].span, point,
                                (("connection", ("connectionState",)),))
    analysis = replace(analysis, candidates=(), uncovered=(uncovered,))
    for outputs, intent in [(('connectionState',), 'connection'), (('port',), 'CLARIFY'),
                            (('connectionState', 'connectionState'), 'CLARIFY')]:
        verdict = replace(EMPTY_VERDICT, coverage=(CoverageVerdict("U1", "connection", outputs),))
        graph = decision.decide(analysis, verdict, workflow("tc"))
        assert [need.intent for need in graph.needs] == [intent]


def test_registered_intent_cannot_accept_attached_unsupported_period() -> None:
    # TC-0110의 등록 제약을 실제로 어기는 판정만 확인으로 보냅니다.
    question = "지난달 당시 제 권한을 확인해 주세요"
    span = Span(0, len(question))
    dates = (datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC))
    period = Mention("m1", MentionType.PERIOD, Span(0, 3), "c1",
                     PeriodTerm(PeriodKind.EXPLICIT, PeriodEdge.WINDOW, ParseStatus.VALUE, *dates, None))
    draft = Draft("S1", "permissions", ("m1",), "c1", span, Origin.TERM)
    analysis = Analysis(TextAnalysis(question, (Clause("c1", span, ClauseMood.REQUEST),), (period,), ()),
                        CONTEXT, (_candidate(draft),), (), (), 5, ())
    need, = decision.decide(analysis, _keep(analysis), workflow("tc")).needs
    assert (need.kind, need.decided_by) == (NeedKind.CLARIFY, DecidedBy.SERVER_UNIQUE)
    assert need.period.start.status == need.period.end.status == SlotStatus.INVALID


@pytest.mark.parametrize("choices,multiple", [(('ip', 'ip'), True), (('ip', NONE_OPTION), True),
                                               (('ip', 'port'), False)])
def test_invalid_point_leaves_other_need_intact(choices: tuple[str, ...], multiple: bool) -> None:
    analysis = _analysis(2)
    first, second = analysis.candidates
    first = replace(first, draft=replace(first.draft, intent="registration"))
    point = DecisionPoint("S1/outputs", DecisionType.OUTPUTS, "S1", "",
                          tuple(Option(name, name) for name in ("ip", "port", NONE_OPTION)), multiple)
    analysis = replace(analysis, candidates=(first, second), points=(point,))
    graph = decision.decide(analysis, replace(_keep(analysis), points=(PointVerdict("D01", choices),)),
                            workflow("tc"))
    assert all(output.status == SlotStatus.UNRESOLVED for output in graph.needs[0].outputs)
    assert graph.needs[1].outputs[0].status == SlotStatus.FIXED


def test_resume_inherits_approved_target_and_period() -> None:
    # TC-0693의 이어받기 규칙을 이미 확정된 대상·기간에도 적용합니다.
    contract = workflow("tc")
    question = "앞의 조회를 계속 확인해 주세요"
    span = Span(0, len(question))
    term = Mention("m1", MentionType.REFERENCE, span, "c1", ReferenceTerm(ReferenceKind.RESUME, None, None))
    window = (datetime(2026, 12, 14, 0, tzinfo=UTC), datetime(2026, 12, 14, 1, tzinfo=UTC))
    resume = ContextRef("r1", RefKind.HISTORY, RefTag.RESUME, "EQP", "ETCH-BIRCH", window,
                        "communications", ("count",), ("outputs",), (), 1)
    draft = Draft("S1", "communications", ("m1",), "c1", span, Origin.TERM)
    analysis = Analysis(TextAnalysis(question, (Clause("c1", span, ClauseMood.REQUEST),), (term,), ()),
                        replace(CONTEXT, refs=(resume,)), (_candidate(draft),), (), (), 5, ())
    need, = decision.decide(analysis, _keep(analysis), contract).needs
    assert need.resume.ref == "r1"
    assert (need.target.value, need.target.source, need.target.ref) == ("ETCH-BIRCH", Source.HISTORY, "r1")
    assert tuple((slot.value, slot.source, slot.ref) for slot in (need.period.start, need.period.end)) == tuple(
        (value, Source.HISTORY, "r1") for value in window
    )


def _coverage(clause: Clause, identifier: str = "U1") -> UncoveredClause:
    point = DecisionPoint(f"{identifier}/judgement", DecisionType.UNCOVERED, identifier, "",
                          tuple(Option(name, name) for name in ("connection", NOT_REQUEST, NONE_OPTION)), False)
    return UncoveredClause(identifier, clause.id, clause.span, point, (("connection", ("connectionState",)),))


@pytest.mark.parametrize("overlap", [True, False])
def test_extra_respects_span_owned_by_another_clause(overlap: bool) -> None:
    analysis = _analysis(2)
    first = analysis.candidates[0].draft
    if overlap:
        first = replace(first, span=Span(first.span.start, analysis.text.clauses[1].span.end))
    analysis = replace(analysis, candidates=(_candidate(first),))
    verdict = replace(_keep(analysis), extra=(ExtraVerdict("m2", "READ", "connection"),))
    graph = decision.decide(analysis, verdict, workflow("tc"))
    assert len(graph.needs) == (1 if overlap else 2)


@pytest.mark.parametrize("missing,outputs,explicit,inherits", [
    ((), ("count",), False, True),
    (("outputs",), ("count",), False, False),
    ((), ("unknown",), False, False),
    ((), ("count",), True, False),
])
def test_resume_inherits_only_approved_unchanged_outputs(missing, outputs, explicit, inherits) -> None:
    question = "첫 번째 조회의 통신 시각을 확인해 주세요" if explicit else "앞의 조회를 계속 확인해 주세요"
    span = Span(0, len(question))
    term = Mention("m1", MentionType.REFERENCE, Span(0, 4), "c1",
                   ReferenceTerm(ReferenceKind.RESUME, 1 if explicit else None, None))
    mentions = (term,)
    if explicit:
        start = question.index("통신 시각")
        mentions += (Mention("m2", MentionType.OUTPUT, Span(start, start + len("통신 시각")), "c1",
                             OutputTerm((("communications", "occurredAt"),), OutputState.POSITIVE)),)
    ref = ContextRef("r1", RefKind.HISTORY, RefTag.RESUME, "EQP", "ETCH-BIRCH", None,
                     "communications", outputs, missing, (), 1)
    draft = Draft("S1", "communications", tuple(m.id for m in mentions), "c1", span, Origin.TERM)
    analysis = Analysis(TextAnalysis(question, (Clause("c1", span, ClauseMood.REQUEST),), mentions, ()),
                        replace(CONTEXT, refs=(ref,)), (_candidate(draft),), (), (), 5, ())
    need, = decision.decide(analysis, _keep(analysis), workflow("tc")).needs
    assert need.resume.ref == "r1"
    assert (need.outputs == (OutputSlot("count", SlotStatus.FIXED, DecidedBy.SERVER_UNIQUE),)) == inherits
    if explicit:
        assert [output.name for output in need.outputs] == ["occurredAt"]


@pytest.mark.parametrize("outputs,choice,contained,duplicate,expected", [
    (("connectionState",), KEEP, True, False, ("connection",)),
    (("port",), KEEP, True, False, ("connection", "CLARIFY")),
    (("connectionState",), KEEP, False, False, ("connection", "CLARIFY")),
    (("connectionState",), NOT_REQUEST, True, False, ("CLARIFY",)),
    (("connectionState",), KEEP, True, True, ("connection", "CLARIFY")),
])
def test_not_request_repeated_outputs_require_unique_contained_keep(outputs, choice, contained, duplicate, expected) -> None:
    analysis = _analysis()
    clause = analysis.text.clauses[0]
    uncovered = _coverage(clause if contained else replace(clause, span=Span(0, 8)))
    candidates = analysis.candidates
    if duplicate:
        candidates += (_candidate(replace(candidates[0].draft, id="S2")),)
    analysis = replace(analysis, candidates=candidates, uncovered=(uncovered,))
    verdict = Verdict(tuple(CandidateVerdict(c.draft.id, choice) for c in candidates),
                      (CoverageVerdict(uncovered.id, NOT_REQUEST, outputs),), (), ())
    assert tuple(n.intent for n in decision.decide(analysis, verdict, workflow("tc")).needs) == expected


@pytest.mark.parametrize("approved,independent,expected_pure", [(True, False, True), (False, False, False),
                                                                (True, True, False)])
def test_presentation_across_clauses_requires_fixed_answer_and_no_other_request(approved, independent, expected_pure) -> None:
    question = "이전 답변을, 목록으로 보여 주세요"
    clauses = (Clause("c1", Span(0, 6), ClauseMood.REQUEST),
               Clause("c2", Span(8, len(question)), ClauseMood.REQUEST))
    mentions = (Mention("m1", MentionType.REFERENCE, Span(0, 5), "c1", ReferenceTerm(ReferenceKind.ANSWER, None, None)),
                Mention("m2", MentionType.FORMAT, Span(8, 10), "c2", FormatTerm(FormatKind.LIST)))
    if independent:
        question += ", 등록 IP도"
        start = question.index("등록")
        clauses += (Clause("c3", Span(start, len(question)), ClauseMood.REQUEST),)
        mentions += (Mention("m3", MentionType.OUTPUT, Span(start, start + 5), "c3",
                             OutputTerm((("registration", "ip"),), OutputState.POSITIVE)),)
    refs = (ContextRef("a1", RefKind.HISTORY, RefTag.ANSWER, None, None, None, None, (), (), ("connection",), 1),)
    uncovered = tuple(_coverage(clause, f"U{i}") for i, clause in enumerate(clauses, 1))
    analysis = Analysis(TextAnalysis(question, clauses, mentions, ()), replace(CONTEXT, refs=refs if approved else ()),
                        (), uncovered, (), 5, ())
    verdict = replace(EMPTY_VERDICT, coverage=tuple(CoverageVerdict(u.id, NONE_OPTION, ()) for u in uncovered))
    graph = decision.decide(analysis, verdict, workflow("tc"))
    assert graph.presentation.pure == expected_pure
    assert (not graph.needs) == expected_pure


@pytest.mark.parametrize("prefix,tail,choice,expected", [
    ("연결 상태가 궁금한데", "같이 알려 주세요", KEEP, ("connection",)),
    ("연결 상태가 궁금한데", "같이 알려 주세요", NOT_REQUEST, ("CLARIFY",)),
    ("연결 상태를 보고", "같이 알려 주세요", KEEP, ("connection", "CLARIFY")),
    ("연결 상태가 궁금한데", "등록 IP도 알려 주세요", KEEP, ("connection", "CLARIFY")),
])
def test_object_free_followup_requires_selected_assume_clause(prefix, tail, choice, expected) -> None:
    question = f"{prefix}, {tail}"
    clauses = (Clause("c1", Span(0, len(prefix)), ClauseMood.REQUEST),
               Clause("c2", Span(len(prefix) + 2, len(question)), ClauseMood.REQUEST))
    draft = Draft("S1", "connection", (), "c1", clauses[0].span, Origin.TERM)
    uncovered = _coverage(clauses[1])
    analysis = Analysis(TextAnalysis(question, clauses, (), ()), CONTEXT, (_candidate(draft),), (uncovered,), (), 5, ())
    verdict = Verdict((CandidateVerdict(draft.id, choice),), (CoverageVerdict(uncovered.id, NONE_OPTION, ()),), (), ())
    assert tuple(n.intent for n in decision.decide(analysis, verdict, workflow("tc")).needs) == expected


_DOCS = Path(__file__).resolve().parents[3] / "docs/tc-classification-questions"
_FIXTURES = _DOCS.parents[1] / "tests/fixtures/understanding"
# 7장 반례와 추가 지정 문항입니다. pytest 사례 ID에 원문 번호를 표시합니다.
_CASES = (
    *tuple(f"TC-{number}" for number in (
        "0110 0305 0313 0048 0065 0037 0148 0387 0416 0899 0022 0240 0244 0767 0769 0784 0872 "
        "0836 0764 0753 0760 0763 0838 0880 0881 0882 0749 0750 0787 0878 0879 0775 0776 "
        "0693 0696 0697 0698 0644 0646 0791"
    ).split()),
    *"NP02A NP02B NP29A NP06A NP07A NP08A NP09B NP06B NP07B NP18A NP18B NP20A NP20B NP27A NP27B NP26A NP28A NP30B".split(),
)

_UPSTREAM = {
    "TC-0775": "P1/P7: 조건절의 연결 선행 후보 대신 상관없이 절의 연결 후보가 나옵니다",
    "TC-0879": "P7: 소비 connection 후보와 미대응 절이 모두 빠졌습니다",
    "TC-0880": "P2: 생산자 출력은 occurredAt만 요청했으나 communications도 FIXED입니다",
}

# 정답의 현지 시각을 고정해 서버 파서의 값을 독립적으로 대조합니다.
_WINDOWS = {
    "TC-0240": "12-13T00:00/12-14T00:00 12-13T00:00/12-14T00:00",
    "TC-0244": "12-13T00:00/12-14T00:00 12-13T00:00/12-14T00:00",
    "TC-0753": "11-09T06:00/11-09T08:00",
    "TC-0760": "11-21T07:00/11-21T08:00",
    "TC-0763": "11-25T09:00/11-25T10:00 11-25T09:00/11-25T10:00",
    "TC-0764": "11-27T14:00/11-27T15:00",
    "TC-0767": "11-12T07:00/11-12T08:00 11-12T07:00/11-12T08:00",
    "TC-0769": "11-20T08:00/11-20T09:00 11-20T08:00/11-20T09:00",
    "TC-0776": "11-18T08:00/11-18T09:00",
    "TC-0784": "11-20T14:00/11-20T15:00 11-20T13:00/11-20T13:10",
    "TC-0787": "11-11T08:00/11-11T09:00",
    "TC-0836": "11-14T07:00/11-14T08:00 11-14T15:00/11-14T16:00",
    "TC-0838": "11-20T09:00/11-20T10:00 11-20T11:00/11-20T12:00",
    "TC-0872": "11-19T09:00/11-19T10:00 11-19T09:00/11-19T10:00",
    "TC-0879": "11-20T10:00/11-20T11:00",
    "TC-0880": "11-05T09:00/11-05T10:00",
    "TC-0881": "11-05T10:00/11-05T11:00",
    "TC-0882": "11-07T09:00/11-07T10:00",
    "NP07A": "12-09T13:00/12-09T15:00 12-09T13:00/12-09T15:00",
    "NP07B": "12-09T13:00/12-09T15:00 12-09T13:00/12-09T15:00",
    "NP08A": "12-13T08:00/12-13T10:00 12-14T08:00/12-14T10:00",
    "NP09B": "11-28T00:00/11-29T00:00 11-28T00:00/11-29T00:00",
    "NP18A": "12-01T06:00/12-01T09:00",
    "NP18B": "12-01T06:00/12-01T09:00",
    "NP20A": "12-13T00:00/12-14T00:00",
    "NP20B": "12-13T00:00/12-14T00:00",
}

_ENDINGS = {"TC-0760": "11-21T08:00", "TC-0764": "11-27T15:00", "NP18B": "12-01T09:00",
            "NP20A": "12-14T10:00", "NP20B": "12-14T10:00"}


@pytest.fixture(scope="module")
def original_cases() -> dict[str, tuple[str, str, str]]:
    questions = {match[1]: match[2] for path in _DOCS.glob("0*.md") for match in
                 re.finditer(r"^- \*\*(TC-\d+)\*\* (.*)$", path.read_text(encoding="utf-8"), re.MULTILINE)}
    cases: dict[str, tuple[str, str, str]] = {}
    for path in (*(_DOCS / "expected").glob("0*.tsv"),
                 _FIXTURES / "sealed_questions.tsv"):
        with path.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream, delimiter="\t"):
                identifier = row["id"]
                cases[identifier] = (row.get("question", questions.get(identifier, "")), row["needs"],
                                     row["presentation"])
    return cases


@pytest.fixture(scope="module")
def contexts() -> dict[str, ApprovedContext]:
    path = _FIXTURES / "effective_contexts.json"
    entries = json.loads(path.read_text(encoding="utf-8"))
    # TC-0644/0646의 ANSWER 주제는 refs 행에 없으며, 같은 fixture의 history에서 옮깁니다.
    topics = {"TC-0644": {"a1": ("communications",), "a2": ("registration",)},
              "TC-0646": {"a1": ("connection",), "a2": ("dlq", "howTo")}}
    result: dict[str, ApprovedContext] = {}
    for identifier in _CASES:
        refs: list[ContextRef] = []
        entry = entries.get(identifier, {})
        rows = entry.get("refs", {})
        ordered_answers = {row["id"]: rows[row["id"]] for turn in entry.get("history", ())
                           for row in turn["references"] if row["tag"] == "answer"}
        for row in {**ordered_answers, **rows}.values():
            tag = RefTag(row["tag"])
            value = row.get("value")
            window = value if tag == RefTag.PERIOD else row.get("period")
            period = (datetime.fromisoformat(window[0]), datetime.fromisoformat(window[1])) if window else None
            target = value if tag == RefTag.TARGET else row.get("target")
            refs.append(ContextRef(row["id"], RefKind(row["kind"]), tag, row.get("type"), target, period,
                                   row.get("intent"), tuple(row.get("outputs", ())), tuple(row.get("missing", ())),
                                   topics.get(identifier, {}).get(row["id"], ()), 1))
        if refs:
            result[identifier] = replace(CONTEXT, refs=tuple(refs))
    return result


def _oracle(needs: str) -> list[tuple[str, str, str, tuple[str, ...], str]]:
    result: list[tuple[str, str, str, tuple[str, ...], str]] = []
    for item in () if needs == "-" else needs.split(" || "):
        intent, rest = item.split("(", 1)
        target, period, outputs, detail = rest[:-1].split(";", 3)
        result.append((intent, target, period, () if outputs == "-" else tuple(outputs.split(",")), detail))
    return result


def _model_answer(analysis: Analysis, expected: list[tuple[str, str, str, tuple[str, ...], str]],
                  choice: str) -> Verdict:
    candidates: list[CandidateVerdict] = []
    coverage: list[CoverageVerdict] = []
    assignments: dict[str, tuple[str, ...]] = {}
    pending = list(expected)
    for candidate in analysis.candidates:
        draft = candidate.draft
        match = next((need for need in pending if need[0] == draft.intent), None)
        if match is not None:
            pending.remove(match)
            assignments[draft.id] = match[3]
        chosen = NONE_OPTION if choice == NONE_OPTION else NOT_REQUEST
        if choice != NONE_OPTION and match is not None:
            chosen = KEEP if KEEP in {option.value for option in candidate.judgement.options} else match[0]
        candidates.append(CandidateVerdict(draft.id, chosen))
    for item in analysis.uncovered:
        match = pending.pop(0) if pending else None
        intent = NONE_OPTION if choice == NONE_OPTION else match[0] if match else NOT_REQUEST
        coverage.append(CoverageVerdict(item.id, intent, match[3] if match and choice != NONE_OPTION else ()))
    for match in pending:
        alternate = next((index for index, item in enumerate(analysis.candidates)
                          if candidates[index].choice == NOT_REQUEST and
                          match[0] in {option.value for option in item.judgement.options}), None)
        if alternate is not None:
            draft = analysis.candidates[alternate].draft
            candidates[alternate] = CandidateVerdict(draft.id, match[0])
            assignments[draft.id] = match[3]
    points = tuple(PointVerdict(f"D{index}", assignments.get(point.subject, (NONE_OPTION,))
                                if choice != NONE_OPTION and point.type == DecisionType.OUTPUTS else (NONE_OPTION,))
                   for index, point in enumerate(analysis.points, 1))
    extra = ()
    if choice != NONE_OPTION and analysis.text.question.startswith("RIVET-2"):
        # NP18A/B에서 이미 사용된 절을 재사용하는 조사 요구를 의도적으로 넣습니다.
        extra = (ExtraVerdict(analysis.candidates[0].draft.clause, "READ", "investigate"),)
    return Verdict(tuple(candidates), tuple(coverage), points, extra)


def _assert_target(slot: SlotValue[str], expected: str) -> None:
    if expected == "-":
        assert slot.status == SlotStatus.ABSENT
        return
    source, _, target = expected.partition(":")
    assert slot.source == source
    if target:
        assert slot.value == target


def _assert_period(period: PeriodSlots, expected: str) -> None:
    source = expected.split(":", 1)[0]
    if source == "-":
        assert (period.start.status, period.end.status) == (SlotStatus.ABSENT, SlotStatus.ABSENT)
    elif source == "DEPENDENCY":
        assert Source.DEPENDENCY in (period.start.source, period.end.source)
    else:
        assert (period.start.source, period.end.source) == (source, source)
        assert period.start.value is not None and period.end.value is not None
        assert period.start.value < period.end.value


def _assert_dependencies(period: PeriodSlots, detail: str) -> None:
    for label, slot in (("시작", period.start), ("끝", period.end)):
        match = re.search(rf"{label} #(\d+)(?:\([^)]*\))?\.(\w+)\.(EARLIEST|LATEST|ONLY)(?: ([+-]\d+)분)?",
                          detail)
        if match is None:
            continue
        if (label == "시작" and "정수 분" in detail) or (label == "끝" and "초과" in detail):
            assert slot.status == SlotStatus.INVALID
        else:
            assert slot.dependency == Dependency(f"n{match[1]}", match[2], Selector(match[3]),
                                                  int(match[4] or 0))
    if "끝 같은 값" in detail and "초과" not in detail:
        start = period.start.dependency
        if start is not None:
            offset = re.search(r"끝 같은 값 \+(\d+)분", detail)
            assert period.end.dependency == replace(start, offset_minutes=int(offset[1]) if offset else 0)


def _assert_need(need: Need, expected: tuple[str, str, str, tuple[str, ...], str]) -> None:
    intent, target, period, outputs, detail = expected
    assert need.intent == intent
    assert {item.name for item in need.outputs if item.status != SlotStatus.UNRESOLVED} == set(outputs)
    _assert_target(need.target, target)
    _assert_period(need.period, period)
    if period == "DEPENDENCY":
        _assert_dependencies(need.period, detail)
    operation = re.search(r"\b(COMPARE|SUM|DIFFERENCE)\b", detail)
    if not operation:
        assert need.operation is None
    else:
        assert need.operation is not None and need.operation.kind == operation[1]
        operands = need.operation.operands
        assert len(operands) == 2
        explicit = re.findall(r"(?:대상 |VALUE )(EXPLICIT:[A-Z0-9_-]+|REQUEST)", detail)
        if not explicit and "역할 미정" in detail:
            explicit = [f"EXPLICIT:{value}" for value in re.findall(r"FAN-[A-Z]+", detail)]
        if explicit:
            assert len(explicit) == len(operands)
        for index, operand in enumerate(operands):
            if explicit:
                _assert_target(operand.target, explicit[index])
            assert operand.output.value in outputs
            if operation[1] == "DIFFERENCE":
                if "역할 미정" in detail:
                    assert operand.role is None and need.operation.status == SlotStatus.HELD
                else:
                    assert operand.role == ("BASELINE", "COMPARAND")[index]
            else:
                assert operand.role == "VALUE"
            edge = re.findall(r"기간 (EXPLICIT|REQUEST|DEPENDENCY|-)", detail)
            if edge:
                _assert_period(operand.period, edge[index])
                if edge[index] == "DEPENDENCY":
                    _assert_dependencies(operand.period, detail)
            elif "EXPLICIT:" in detail and intent == "communications":
                _assert_period(operand.period, "EXPLICIT")
    selector_detail = detail if period != "DEPENDENCY" or operation else ""
    selectors = (() if intent != "communications" or "occurredAt" not in outputs else
                 tuple(dict.fromkeys(re.findall(r"(?<![A-Z])(EARLIEST|LATEST|ONLY)(?![A-Z])", selector_detail))))
    assert tuple(item.value for item in need.selectors) == selectors


@pytest.mark.parametrize("identifier,choice", [
    pytest.param(identifier, choice, id=f"{choice}-{identifier}", marks=(
        pytest.mark.xfail(reason=_UPSTREAM[identifier], strict=True, raises=AssertionError)
        if choice == KEEP and identifier in _UPSTREAM else ()
    )) for choice in (KEEP, NONE_OPTION) for identifier in _CASES
])
def test_original_question(identifier: str, choice: str, original_cases: dict[str, tuple[str, str, str]],
                           contexts: dict[str, ApprovedContext]) -> None:
    question, annotated, presentation = original_cases[identifier]
    expected = _oracle(annotated)
    registration = workflow("tc")
    analysis = analyze(question, registration, contexts.get(identifier, CONTEXT), frozenset(DecisionType))
    graph = decision.decide(analysis, _model_answer(analysis, expected, choice), registration)
    if choice == NONE_OPTION:
        assert all(need.kind == NeedKind.CLARIFY for need in graph.needs)
        assert graph.overflow is None
    elif identifier == "TC-0791":
        assert not graph.needs and graph.overflow is not None
        assert "데모" in graph.overflow.text(question)
    else:
        assert [need.intent for need in graph.needs] == [need[0] for need in expected]
        for need, annotation in zip(graph.needs, expected, strict=True):
            _assert_need(need, annotation)
        assert graph.unanswered == ()
        windows = tuple((period.start.value, period.end.value) for need in graph.needs
                        for period in ((need.period,) if need.operation is None else
                                       tuple(operand.period for operand in need.operation.operands))
                        if period.start.source == period.end.source == Source.EXPLICIT)
        assert windows == tuple(tuple(datetime.fromisoformat(f"2026-{edge}+09:00") for edge in window.split("/"))
                                for window in _WINDOWS.get(identifier, "").split())
        if identifier in _ENDINGS:
            consumer, = (need for need in graph.needs if need.independence == "CONSUMER")
            assert consumer.period.end.value == datetime.fromisoformat(f"2026-{_ENDINGS[identifier]}+09:00")
    if presentation != "NONE":
        assert graph.presentation.pure and graph.presentation.kind == presentation
        assert graph.presentation.answer.ref == {"TC-0644": "a1", "TC-0646": "a2"}[identifier]
    if identifier in {"TC-0693", "TC-0696"} and choice == KEEP:
        assert graph.needs[0].resume.ref == contexts[identifier].refs[-1].id
    if identifier == "TC-0698":
        assert graph.cancelled_resumes == (contexts[identifier].refs[0].id,)
    if identifier == "TC-0749" and choice == KEEP:
        comparison = graph.needs[0].operation
        assert comparison is not None
        approved_target, approved_period = contexts[identifier].refs
        assert (comparison.operands[0].target.ref, comparison.operands[0].target.value) == (
            approved_target.id, approved_target.target,
        )
        assert all((operand.period.start.value, operand.period.end.value) == approved_period.period
                   and operand.period.start.ref == operand.period.end.ref == approved_period.id
                   for operand in comparison.operands)
        unapproved = analyze(question, registration, CONTEXT, frozenset(DecisionType))
        result = decision.decide(unapproved, _model_answer(unapproved, expected, KEEP), registration)
        compare_need, port_need = result.needs
        assert compare_need.operation is not None
        assert compare_need.operation.operands[0].target.status == SlotStatus.UNRESOLVED
        assert all(operand.period.start.status == operand.period.end.status == SlotStatus.UNRESOLVED
                   for operand in compare_need.operation.operands)
        assert port_need.target.value == "STAMP-POLAR" and port_need.outputs[0].name == "port"


def test_duplicate_consumer_merge_keeps_producer_binding(original_cases: dict[str, tuple[str, str, str]]) -> None:
    # TC-0753에서 중복 소비자를 합쳐도 두 경계는 같은 생산자를 참조합니다.
    question, _, _ = original_cases["TC-0753"]
    contract = workflow("tc")
    analysis = analyze(question, contract, CONTEXT, frozenset(DecisionType))
    consumer = next(item.draft for item in analysis.candidates if item.draft.intent == "dlq")
    analysis = replace(analysis, candidates=(*analysis.candidates, _candidate(replace(consumer, id="S99"))))
    graph = decision.decide(analysis, _keep(analysis), contract)
    producer, merged = graph.needs
    assert merged.period.start.dependency == Dependency(producer.id, "occurredAt", Selector.EARLIEST, 0)
    assert merged.period.end.dependency == Dependency(producer.id, "occurredAt", Selector.LATEST, 0)


def test_condition_branch_holds_without_changing_neighbors(original_cases: dict[str, tuple[str, str, str]]) -> None:
    # TC-0776에서 선행 조회와 별도 권한 조회를 조건 분기와 분리합니다.
    question, annotated, _ = original_cases["TC-0776"]
    contract = workflow("tc")
    analysis = analyze(question, contract, CONTEXT, frozenset(DecisionType))
    graph = decision.decide(analysis, _model_answer(analysis, _oracle(annotated), KEEP), contract)
    producer, conditional, independent = graph.needs
    assert producer.independence == independent.independence == "INDEPENDENT"
    assert conditional.independence == "CONDITIONAL"
    condition, = conditional.conditions
    assert (condition.producer, condition.output, condition.equals) == (producer.id, "connectionState", "OFFLINE")
    assert (condition.registered, condition.status) == (False, SlotStatus.HELD)


def _plan(analysis: Analysis, verdict: Verdict, registration: WorkflowRegistration) -> dict[str, JsonValue]:
    return to_plan(decision.decide(analysis, verdict, registration), analysis.text, registration,
                   {}, {}, {}, UUID(int=0), {})


@pytest.mark.parametrize(("question", "intents", "same_period"), [
    ("ETC_001 연결 상태, ETC_002 운영 상태", ("connection", "operational"), None),
    ("ETC_001 운영 상태, ETC_002 연결 상태", ("operational", "connection"), None),
    ("ETC_001 연결 상태, ETC_002 연결 상태", ("connection", "connection"), None),
    ("어제 ETC_001 통신 건수, ETC_002 통신 건수", ("communications", "communications"), True),
    ("어제 ETC_001 통신 건수, 오늘 ETC_002 통신 건수", ("communications", "communications"), False),
])
def test_nominal_request_list_keeps_each_argument(question, intents, same_period):
    registration = workflow("tc")
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    assert not analysis.uncovered
    plan = _plan(analysis, _keep(analysis), registration)
    assert [item["intent"] for item in plan["requirements"]] == list(intents)
    inputs = [item["inputs"][0] for item in plan["requirements"]]
    assert [item["target"] for item in inputs] == ["ETC_001", "ETC_002"]
    assert all(item["error"] is None for item in inputs)
    if same_period is not None:
        assert all(item["period"] for item in inputs)
        assert (inputs[0]["period"] == inputs[1]["period"]) == same_period


@pytest.mark.parametrize("question", [
    "ETC_001 연결 상태 정상, ETC_002 운영 상태 정지",
    "ETC_001 연결 상태, 참고로 ETC_002는 정상",
    "ETC_001, ETC_002 연결 상태",
])
def test_nominal_list_requires_distinct_request_evidence(question):
    analysis = analyze(question, workflow("tc"), CONTEXT, frozenset(DecisionType))
    assert not analysis.candidates


def _document_chain_registration(unit="EQP"):
    registration = workflow("tc")
    doc = registration.intents["howTo"]
    connection = registration.intents["connection"]
    intents = {name: rule for name, rule in registration.intents.items() if name != "howTo"}
    intents["documentA"] = replace(doc, matches=("설비 문서 선택",), outputs={
        "targetId": replace(doc.outputs["guidance"], path="설비 ID", unit=unit,
                            cardinality="single", selectors=frozenset({"ONLY"})),
    })
    intents["documentB"] = replace(doc, matches=("운영 문서 설명",), conditions=(
        ConditionRule("connection", ("연결 확인 이후",), "connectionState", "ONLINE"),
    ))
    intents["connection"] = replace(connection, outputs={"connectionState": replace(
        connection.outputs["connectionState"], cardinality="single", selectors=frozenset({"ONLY"}))})
    return replace(registration, intents=intents, contrast_enabled=False, contrast_pairs={})


def test_document_target_and_registered_condition_bind_in_order():
    registration = _document_chain_registration()
    question = "설비 문서 선택; 그 설비 연결 상태 문서 기준 이후; 운영 문서 설명 연결 확인 이후"
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    assert not analysis.uncovered
    first, read, last = _plan(analysis, _keep(analysis), registration)["requirements"]
    assert [item["intent"] for item in (first, read, last)] == ["documentA", "connection", "documentB"]
    assert first["outputs"] == ["targetId"] and first["dependsOn"] == []
    assert read["inputs"][0]["target"] == {"kind": "DEPENDENCY", "span": None, "ref": {
        "producerNeed": 0, "output": "targetId", "selector": "ONLY", "offsetMinutes": 0}}
    assert read["dependsOn"] == [0] and read["inputs"][0]["error"] is None
    assert last["dependsOn"] == [1] and last["conditions"] == [{
        "producerNeed": 1, "output": "connectionState", "selector": "ONLY", "offsetMinutes": 0, "equals": "ONLINE"}]


@pytest.mark.parametrize(("question", "unit"), [
    ("설비 문서 선택; 그 설비 연결 상태 문서 기준 이후", "string"),
    ("그 설비 연결 상태 문서 기준 이후; 설비 문서 선택", "EQP"),
    ("설비 문서 선택; 그 설비 연결 상태", "EQP"),
    ("설비 문서 선택; 설비 문서 선택; 그 설비 연결 상태 문서 기준 이후", "EQP"),
])
def test_document_dependency_requires_type_order_and_reference(question, unit):
    registration = _document_chain_registration(unit)
    analysis = analyze(question, registration, CONTEXT, frozenset(DecisionType))
    read = next(item for item in _plan(analysis, _keep(analysis), registration)["requirements"]
                if item["intent"] == "connection")
    assert read["dependsOn"] == []
    assert read["inputs"][0]["target"] is None
    assert read.get("error") == "PLAN_INVALID" or read["inputs"][0]["error"] == "RESOURCE_NOT_FOUND"


@pytest.mark.parametrize(("question", "kind", "ref"), [
    ("이전 답변을 목록으로", "LIST", None),
    ("이전 답변을 짧게", "BRIEF", None),
    ("두 답 중 첫 번째를 목록으로", "LIST", "a2"),
    ("직전 답변을 목록으로", "LIST", "a1"),
    ("두 답 중 세 번째를 짧게", "BRIEF", None),
])
def test_elliptical_restyle_uses_only_approved_answer(question, kind, ref):
    from nori_ai_broker.understanding.context import approved_context

    registration = workflow("tc")
    references = {key: {"id": key, "kind": "HISTORY", "tag": "answer", "order": order,
                        "verified": {"requirements": [{"intent": "connection"}]}}
                  for key, order in (("a1", 1), ("a2", 2))}
    for approved in (references, {}):
        context = approved_context(approved, CONTEXT.zone, CONTEXT.reference_time)
        analysis = analyze(question, registration, context, frozenset(DecisionType))
        assert not analysis.candidates and not analysis.uncovered
        plan = to_plan(decision.decide(analysis, EMPTY_VERDICT, registration), analysis.text, registration,
                       approved, {}, {}, UUID(int=0), {})
        assert plan["presentation"] == kind and not plan["requirements"]
        assert plan["answer"] == approved.get(ref)
        assert plan["error"] == (None if ref in approved else "PLAN_INVALID")


def test_restyle_does_not_replace_independent_current_request():
    registration = workflow("tc")
    context = replace(CONTEXT, refs=(ContextRef("a1", RefKind.HISTORY, RefTag.ANSWER, None, None, None,
                                                None, (), (), ("connection",), 1),))
    analysis = analyze("이전 답변을 목록으로; ETC_001 연결 상태를 알려 주세요", registration, context,
                       frozenset(DecisionType))
    graph = decision.decide(analysis, _keep(analysis), registration)
    assert not graph.presentation.pure
    assert [need.target.value for need in graph.needs] == ["ETC_001"]


@pytest.mark.parametrize("intent,argument", [("connection", "지난달 당시"), ("registration", "어제 오후")])
def test_accepted_request_with_invalid_slot_still_counts_for_overflow(intent: str, argument: str) -> None:
    # TC-0792/0794와 같은 초과를 다른 서술과 명시 입력으로 재현합니다.
    analysis = _analysis(5)
    offset = len(argument) + 1

    def shifted(span: Span) -> Span:
        return Span(span.start + offset, span.end + offset)

    drafts = tuple(replace(item.draft, span=shifted(item.draft.span)) for item in analysis.candidates)
    first, *others = drafts
    local_span = Span(0, first.span.end)
    clauses = (replace(analysis.text.clauses[0], span=local_span), *(
        replace(clause, span=shifted(clause.span)) for clause in analysis.text.clauses[1:]
    ))
    dates = (datetime(2026, 12, 12, tzinfo=UTC), datetime(2026, 12, 13, tzinfo=UTC))
    period = Mention("m6", MentionType.PERIOD, Span(0, len(argument)), first.clause,
                     PeriodTerm(PeriodKind.EXPLICIT, PeriodEdge.WINDOW, ParseStatus.VALUE, *dates, None))
    targets = tuple(replace(item, span=shifted(item.span)) for item in analysis.text.mentions)
    analysis = replace(analysis, text=TextAnalysis(f"{argument} {analysis.text.question}", clauses, (*targets, period), ()),
                       candidates=(_candidate(replace(first, intent=intent, span=local_span,
                                                      anchors=(*first.anchors, period.id))),
                                   *map(_candidate, others)))
    contract = workflow("tc")
    assert _plan(analysis, _keep(analysis), contract)["overflow"] is True
    four = replace(analysis, candidates=analysis.candidates[:4],
                   text=replace(analysis.text, clauses=analysis.text.clauses[:4],
                                mentions=(*analysis.text.mentions[:4], period)))
    graph = decision.decide(four, _keep(four), contract)
    assert graph.overflow is None and [need.intent for need in graph.needs] == ["CLARIFY", *["connection"] * 3]
    verdict = replace(_keep(analysis), candidates=(CandidateVerdict("S1", NONE_OPTION),
                                                    *_keep(analysis).candidates[1:]))
    assert decision.decide(analysis, verdict, contract).overflow is None


@pytest.mark.parametrize("question,topic", [
    ("알림 설정에서 오래된 항목을 삭제해 주세요.", "알림 설정에서 오래된 항목을 삭제해 주세요"),
    ("이메일 수신 방식을 매일 발송으로 바꿔 주세요.", "이메일 수신 방식을 매일 발송으로 바꿔 주세요"),
])
def test_extra_write_anchor_retains_local_argument(question: str, topic: str) -> None:
    # TC-1076/1072와 같이 동사 언급만 추가 판정의 근거로 받습니다.
    contract = workflow("tc")
    analysis = analyze(question, contract, CONTEXT, frozenset(DecisionType))
    write = next(item for item in analysis.text.mentions if item.type == MentionType.WRITE)
    missed = replace(analysis, candidates=(), uncovered=(), points=())
    verdict = replace(EMPTY_VERDICT, extra=(ExtraVerdict(write.id, "UNSUPPORTED", "UNSUPPORTED"),))
    need, = decision.decide(missed, verdict, contract).needs
    assert need.span.text(question).rstrip(".") == topic


def test_extra_scope_stops_at_neighbor_and_nonrequest() -> None:
    # TC-0889의 별개 요청과 인접 인용을 추가 근거에 합치지 않습니다.
    contract = workflow("tc")
    question = "ANVIL-01 연결 확인, ‘외부 주소 변경’, 알림 설정을 바꿔 주세요"
    span = Span(0, len(question))
    peer = Span(0, question.index(","))
    quote = Span(question.index("‘"), question.index("’") + 1)
    start = question.index("바꿔")
    target = Mention("m1", MentionType.TARGET, Span(0, 8), "c1",
                     TargetTerm(TargetKind.EXPLICIT, "EQP", "ANVIL-01", None))
    anchor = Mention("m2", MentionType.INTENT, Span(start, start + 2), "c1", IntentTerm(()))
    record = NonRequest(quote, NonRequestReason.QUOTED, "c1", ())
    text = TextAnalysis(question, (Clause("c1", span, ClauseMood.REQUEST),), (target, anchor), (record,))
    candidate = _candidate(Draft("S1", "connection", (target.id,), "c1", peer, Origin.TERM))
    analysis = Analysis(text, CONTEXT, (candidate,), (), (), 5, ())
    verdict = replace(_keep(analysis), extra=(ExtraVerdict(anchor.id, "UNSUPPORTED", "UNSUPPORTED"),))
    read, extra = decision.decide(analysis, verdict, contract).needs
    assert read.span == peer and extra.span.text(question) == "알림 설정을 바꿔 주세요"


@pytest.mark.parametrize("names", [("registration", "connection"), ("permissions", "registration")])
def test_same_start_different_arguments_follow_own_anchors(names: tuple[str, str]) -> None:
    # TC-0628/0657의 범위가 겹치는 두 후보를 역순으로 제공합니다.
    question = "첫 항목과 두번째 항목을 봐 주세요"
    span = Span(0, len(question))
    mentions = (Mention("m1", MentionType.INTENT, Span(0, 4), "c1", IntentTerm((names[0],))),
                Mention("m2", MentionType.INTENT, Span(6, 12), "c1", IntentTerm((names[1],))))
    drafts = tuple(Draft(f"S{index}", name, (mention.id,), "c1", span, Origin.TERM)
                   for index, (name, mention) in enumerate(zip(names, mentions, strict=True), 1))
    analysis = Analysis(TextAnalysis(question, (Clause("c1", span, ClauseMood.REQUEST),), mentions, ()),
                        CONTEXT, tuple(map(_candidate, reversed(drafts))), (), (), 5, ())
    graph = decision.decide(analysis, _keep(analysis), workflow("tc"))
    assert tuple(need.intent for need in graph.needs) == names
    shared = replace(mentions[0], payload=IntentTerm(names))
    same_predicate = replace(analysis, text=replace(analysis.text, mentions=(shared,)), candidates=(
        _candidate(replace(drafts[1], anchors=(shared.id,))), _candidate(drafts[0]),
    ))
    assert tuple(need.intent for need in decision.decide(same_predicate, _keep(same_predicate), workflow("tc")).needs
                 ) == tuple(reversed(names))


@pytest.mark.parametrize("question", ["ETCH-TIGER의 등록 포트와 제 계정 권한을 보여 주시겠어요?",
                                      "제 로그인 권한과 PRESS-BIRCH의 등록 IP를 확인해 주세요."])
def test_targetless_request_does_not_use_peer_argument(question: str) -> None:
    # TC-0865/0614와 같이 대상이 있는 요구를 앞뒤로 바꿉니다.
    contract = workflow("tc")
    analysis = analyze(question, contract, CONTEXT, frozenset(DecisionType))
    graph = decision.decide(analysis, _keep(analysis), contract)
    read, = (need for need in graph.needs if need.intent == "permissions")
    assert read.target.status == SlotStatus.ABSENT
    assert any(need.intent == "registration" and need.target.status == SlotStatus.FIXED for need in graph.needs)


def test_explicit_target_on_targetless_request_is_invalid() -> None:
    # TC-0865의 반대 사례로 대상이 해당 요구의 유일한 명시 논항입니다.
    analysis = _analysis()
    item = analysis.candidates[0]
    analysis = replace(analysis, candidates=(_candidate(replace(item.draft, intent="permissions")),))
    need, = decision.decide(analysis, _keep(analysis), workflow("tc")).needs
    assert need.kind == NeedKind.CLARIFY and need.target.status == SlotStatus.INVALID


def test_header_registration_drives_graph_and_plan() -> None:
    # TC-0792와 같은 조회 형식을 다른 시스템의 등록 정보로 해석합니다.
    contract = workflow("header")
    question = "어제 DEVICE-17의 통신 건수를 알려 주실래요?"
    analysis = analyze(question, contract, CONTEXT, frozenset(DecisionType))
    expected = [("communications", "EXPLICIT:DEVICE-17", "EXPLICIT:어제", ("count",), "-")]
    verdict = _model_answer(analysis, expected, KEEP)
    graph = decision.decide(analysis, verdict, contract)
    need, = graph.needs
    assert need.intent in contract.intents
    assert {slot.name for slot in need.outputs} == {"count"} <= set(contract.intents[need.intent].outputs)
    assert need.target.value == "DEVICE-17" and _plan(analysis, verdict, contract)["error"] is None
