import csv
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from conftest import workflow
from nori_ai_broker.registration import WorkflowRegistration
from nori_ai_broker.understanding import decide as decision
from nori_ai_broker.understanding.candidates import analyze
from nori_ai_broker.understanding.types import (
    KEEP, NONE_OPTION, NOT_REQUEST, Analysis, Answers, ApprovedContext, Candidate, CandidateVerdict,
    Clause, ClauseMood, ContextRef, CoverageVerdict, DecidedBy, DecisionPoint, DecisionType, Dependency,
    Draft, ExtraVerdict, Mention, MentionType, NeedKind, NonRequestReason, Option, Origin,
    Need, ParseStatus, PeriodEdge, PeriodKind, PeriodSlots, PeriodTerm, PointVerdict,
    ReferenceKind, ReferenceTerm, RefKind, RefTag, Resolution, Selector,
    SlotStatus, SlotValue, Source, Span,
    TargetKind, TargetTerm, TextAnalysis, UncoveredClause, Verdict,
)


CONTEXT = ApprovedContext((), "Asia/Seoul", datetime(2026, 12, 14, 3, tzinfo=UTC))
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


_DOCS = Path(__file__).resolve().parents[3] / "docs/tc-classification-questions"
_HANDOFF = _DOCS.parents[2] / "_ai-broker-handoff/20261211/acceptance"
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
    "TC-0750": "P2/P7: DLQ가 앞 절의 MILL-SORREL을 쓰지 못해 대상이 UNRESOLVED입니다",
    "TC-0775": "P1/P7: 조건절의 연결 선행 후보 대신 상관없이 절의 연결 후보가 나옵니다",
    "TC-0776": "P2/P7: 조건 소비 절의 communications가 CURE-RESIN 대신 대상 UNRESOLVED입니다",
    "TC-0787": "P2/P7: DLQ가 앞 절의 SINTER-SPARK를 쓰지 못해 대상이 UNRESOLVED입니다",
    "TC-0838": "P2/P7: DLQ의 대상 ETCH-RILL이 UNRESOLVED입니다",
    "TC-0879": "P7: 소비 connection 후보와 미대응 절이 모두 빠졌습니다",
    "TC-0880": "P2: 생산자 출력은 occurredAt만 요청했으나 communications도 FIXED입니다",
    "TC-0881": "P4/P7: 시작 좌표가 더 앞인 운영 후보가 DLQ보다 먼저 정렬됩니다",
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
                 _HANDOFF / "tc-staged/sealed-pairs-20261215/questions.tsv"):
        with path.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream, delimiter="\t"):
                identifier = row["id"]
                cases[identifier] = (row.get("question", questions.get(identifier, "")), row["needs"],
                                     row["presentation"])
    return cases


@pytest.fixture(scope="module")
def contexts() -> dict[str, ApprovedContext]:
    path = _HANDOFF / "tc-1200-v5-full/effective_contexts.json"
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
