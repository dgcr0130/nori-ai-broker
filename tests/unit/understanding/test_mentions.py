import csv
import re
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from conftest import workflow
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.types import (
    ClauseMood, ConditionTerm, DistributiveKind, DistributiveTerm, FormatKind, FormatTerm, IntentTerm,
    MentionType, NonRequestReason, OffsetStatus, OperationKind, OperationTerm, OutputState, OutputTerm,
    ParseStatus, PeriodEdge, PeriodKind, PeriodTerm, ReferenceKind, ReferenceTerm, Selector, TargetKind,
    TargetTerm, TextAnalysis, ValueEdge, ValueTerm, WriteMood, WriteTerm,
)


ROOT = Path(__file__).resolve().parents[3]
QUESTIONS = ROOT / "docs/tc-classification-questions"
SEALED = (ROOT.parent / "_ai-broker-handoff/20261211/acceptance/tc-staged"
          / "sealed-pairs-20261215/questions.tsv")
ZONE = ZoneInfo("Asia/Seoul")
REFERENCE = datetime(2026, 12, 14, 1, tzinfo=UTC)
REGISTRATION = workflow("tc")


def _tsv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source, delimiter="\t", quoting=csv.QUOTE_NONE))


@pytest.fixture(scope="module")
def corpora() -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    questions = {key: question for path in sorted(QUESTIONS.glob("0*.md"))
                 for key, question in re.findall(r"^- \*\*(TC-\d+)\*\* (.+)$",
                                                 path.read_text(encoding="utf-8"), re.M)}
    legacy = [(row["id"], questions[row["id"]], row["needs"])
              for path in sorted((QUESTIONS / "expected").glob("0*.tsv")) for row in _tsv(path)]
    sealed = [(row["id"], row["question"], row["needs"]) for row in _tsv(SEALED)]
    assert len(legacy) == len(questions) == 1200 and len(sealed) == 60
    return legacy, sealed


@pytest.fixture(scope="module")
def cases(corpora: tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]) -> dict[str, str]:
    return {key: question for rows in corpora for key, question, _ in rows}


def _analyze(question: str) -> TextAnalysis:
    return analyze_text(question, REGISTRATION, ZONE, REFERENCE)


# TC-0022, TC-0387, TC-0416, TC-0894, TC-1054, TC-0899, TC-1198, TC-0882, TC-0644, NP02A/B, NP29A, NP28B
@pytest.mark.parametrize(("key", "mood"), [
    ("TC-0022", WriteMood.ABOUT_ACTION), ("TC-0387", WriteMood.ABOUT_ACTION),
    ("TC-0416", WriteMood.ABOUT_ACTION), ("TC-0894", WriteMood.AMBIGUOUS),
    ("TC-1054", WriteMood.AMBIGUOUS), ("TC-0899", WriteMood.NEGATED),
    ("TC-1198", WriteMood.QUOTED), ("TC-0882", WriteMood.PARAMETER),
    ("TC-0644", WriteMood.PRESENTATION), ("NP02A", WriteMood.COMPLETED),
    ("NP02B", WriteMood.COMPLETED), ("NP29A", WriteMood.QUOTED), ("NP28B", WriteMood.AMBIGUOUS),
])
def test_write_mood(cases: dict[str, str], key: str, mood: WriteMood) -> None:
    result = _analyze(cases[key])
    hits = [item for item in result.of_type(MentionType.WRITE) if item.payload == WriteTerm(mood)]
    assert hits
    if mood.value in NonRequestReason:
        assert any(record.reason == mood.value and item.id in record.mentions
                   for record in result.non_requests for item in hits)
    if key in {"TC-0899", "NP29A"}:
        reason = NonRequestReason.QUOTED if key == "TC-0899" else NonRequestReason.CANCELLED
        assert any(record.reason == reason for record in result.non_requests)
    if key == "TC-1198":
        assert not result.of_type(MentionType.TARGET)


# TC-0048, TC-0065, TC-0037, NP27A/B
@pytest.mark.parametrize(("key", "name", "state"), [
    ("TC-0048", "lotStatus", OutputState.CONCESSIVE), ("TC-0065", "ip", OutputState.CONCESSIVE),
    ("TC-0037", "operationalState", OutputState.CONCESSIVE),
    ("NP27A", "ip", OutputState.EXCLUDED), ("NP27A", "port", OutputState.POSITIVE),
    ("NP27B", "port", OutputState.EXCLUDED), ("NP27B", "ip", OutputState.POSITIVE),
])
def test_output_states(cases: dict[str, str], key: str, name: str, state: OutputState) -> None:
    result = _analyze(cases[key])
    assert any(isinstance(item.payload, OutputTerm) and item.payload.state == state
               and any(output == name for _, output in item.payload.outputs)
               for item in result.of_type(MentionType.OUTPUT))
    if key == "TC-0048":
        assert any(isinstance(item.payload, ConditionTerm) and item.payload.self_condition
                   and item.payload.output == ("operational", "activeWorks")
                   for item in result.of_type(MentionType.CONDITION))
    if key == "TC-0037":
        assert any(item.payload == DistributiveTerm(DistributiveKind.EACH)
                   for item in result.of_type(MentionType.DISTRIBUTIVE))


def test_output_gaps(cases: dict[str, str]) -> None:
    # TC-0148, NP30B
    result = _analyze(cases["TC-0148"])
    assert any(item.payload == OutputTerm((), OutputState.UNMATCHED_COORDINATE)
               and item.span.text(result.question) == "워크플로" for item in result.of_type(MentionType.OUTPUT))
    assert not _analyze(cases["NP30B"]).of_type(MentionType.OUTPUT)


def test_two_registered_outputs_with_modifier_are_not_unmatched() -> None:
    # TC-0067
    result = _analyze("🏭 “조립 A-3” 장비의 저장된 IP와 등록 포트 알려주실래요?")
    assert [item.payload for item in result.of_type(MentionType.OUTPUT)] == [
        OutputTerm((("registration", "ip"),), OutputState.POSITIVE),
        OutputTerm((("registration", "port"),), OutputState.POSITIVE),
    ]
    target, = result.of_type(MentionType.TARGET)
    assert target.payload == TargetTerm(TargetKind.EXPLICIT, "EQP", "조립 A-3", None)
    assert all(target.id not in item.mentions for item in result.non_requests)


def test_write_with_wrapped_text_has_one_clause() -> None:
    result = _analyze("EQP-C101 포트를 변경\n해 주세요.")
    write, = result.of_type(MentionType.WRITE)
    assert write.payload == WriteTerm(WriteMood.IMPERATIVE)
    assert result.clause(write.clause).span.covers(write.span)


def test_value_edges_and_selectors(cases: dict[str, str]) -> None:
    # TC-0753
    result = _analyze(cases["TC-0753"])
    values = [item.payload for item in result.of_type(MentionType.VALUE)]
    assert [value.selector for value in values if isinstance(value, ValueTerm)] == [
        Selector.EARLIEST, Selector.LATEST, None,
    ]
    assert isinstance(values[-1], ValueTerm) and values[-1].edge == ValueEdge.BETWEEN
    # TC-0764
    result = _analyze(cases["TC-0764"])
    assert any(isinstance(item.payload, ValueTerm) and item.payload.anaphor and item.payload.edge == ValueEdge.FROM
               for item in result.of_type(MentionType.VALUE))
    ending = next(item.payload for item in result.of_type(MentionType.PERIOD)
                  if item.span.text(result.question) == "15시까지")
    assert isinstance(ending, PeriodTerm) and ending.edge == PeriodEdge.TO
    assert ending.end == datetime(2026, 11, 27, 6, tzinfo=UTC)


def test_dependent_duration_and_named_edge(cases: dict[str, str]) -> None:
    # NP17A, NP17B, TC-0882
    for key in ("NP17A", "NP17B"):
        assert any(isinstance(item.payload, ValueTerm) and item.payload.anaphor
                   and (item.payload.edge, item.payload.offset_minutes) == (ValueEdge.BETWEEN, 20)
                   for item in _analyze(cases[key]).of_type(MentionType.VALUE))
    assert any(isinstance(item.payload, ValueTerm) and item.payload.anaphor and item.payload.edge == ValueEdge.TO
               for item in _analyze(cases["TC-0882"]).of_type(MentionType.VALUE))


def test_value_offsets(cases: dict[str, str]) -> None:
    # TC-0838, TC-0880
    values = _analyze(cases["TC-0838"]).of_type(MentionType.VALUE)
    assert [(item.payload.offset_minutes, item.payload.edge) for item in values
            if isinstance(item.payload, ValueTerm) and item.payload.offset_status == OffsetStatus.MINUTES] == [
        (-5, ValueEdge.FROM), (5, ValueEdge.TO),
    ]
    values = _analyze(cases["TC-0880"]).of_type(MentionType.VALUE)
    assert any(isinstance(item.payload, ValueTerm) and item.payload.offset_status == OffsetStatus.NOT_INTEGER
               for item in values)


def test_value_target_modifiers(cases: dict[str, str]) -> None:
    # TC-0763
    result = _analyze(cases["TC-0763"])
    assert [(item.payload.edge, result.mention(item.payload.target_modifier).span.text(result.question))
            for item in result.of_type(MentionType.VALUE)
            if isinstance(item.payload, ValueTerm) and item.payload.target_modifier] == [
        (ValueEdge.FROM, "PACK-ORANGE"), (ValueEdge.TO, "PACK-PEACH"),
    ]


def test_period_mentions(cases: dict[str, str]) -> None:
    # TC-0750, TC-0787, TC-0836
    for key, kind in [("TC-0750", PeriodKind.REQUEST), ("TC-0787", PeriodKind.HISTORY)]:
        assert any(isinstance(item.payload, PeriodTerm) and (item.payload.kind, item.payload.edge)
                   == (kind, PeriodEdge.FROM) for item in _analyze(cases[key]).of_type(MentionType.PERIOD))
    result = _analyze(cases["TC-0836"])
    first, second = result.of_type(MentionType.PERIOD)
    assert isinstance(second.payload, PeriodTerm) and second.payload.relative_to == first.id
    assert any(item.payload == DistributiveTerm(DistributiveKind.ENUMERATION)
               for item in result.of_type(MentionType.DISTRIBUTIVE))


# TC-0696, TC-0697, TC-0698, TC-0646, TC-0644
@pytest.mark.parametrize(("key", "kind", "ordinal"), [
    ("TC-0696", ReferenceKind.RESUME, 2), ("TC-0697", ReferenceKind.RESUME, None),
    ("TC-0698", ReferenceKind.SKIP_RESUME, None), ("TC-0646", ReferenceKind.ANSWER, None),
    ("TC-0644", ReferenceKind.ANSWER, 1),
])
def test_dialogue_reference(cases: dict[str, str], key: str, kind: ReferenceKind, ordinal: int | None) -> None:
    result = _analyze(cases[key])
    matched = [item.payload for item in result.of_type(MentionType.REFERENCE)
               if isinstance(item.payload, ReferenceTerm) and item.payload.kind == kind]
    assert any(term.ordinal == ordinal for term in matched)
    if key == "TC-0696":
        targets = [item.payload.value for item in result.of_type(MentionType.TARGET)
                   if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT]
        assert targets == ["BAKE-CINNAMON"]
    if key == "TC-0698":
        assert all(isinstance(item.payload, ReferenceTerm) and item.payload.kind != ReferenceKind.RESUME
                   for item in result.of_type(MentionType.REFERENCE))
    if key == "TC-0646":
        assert any(term.topic and term.topic.text(result.question) == "DLQ 조회 방법" for term in matched)
        assert any(record.reason == NonRequestReason.SELECTOR for record in result.non_requests)
        assert any(item.payload == FormatTerm(FormatKind.BRIEF) for item in result.of_type(MentionType.FORMAT))


def test_clause_and_registered_candidates() -> None:
    question = "🔌 앞에서 조회했습니다. 선택한 설비가 연결됨으로 확인되면, 해당 설비 기준으로 비교해 주세요?"
    result = _analyze(question)
    assert [clause.mood for clause in result.clauses] == [ClauseMood.BACKGROUND, ClauseMood.CONDITION, ClauseMood.REQUEST]
    assert [item.payload.kind for item in result.of_type(MentionType.TARGET) if isinstance(item.payload, TargetTerm)] == [
        TargetKind.REQUEST, TargetKind.ANAPHOR,
    ]
    assert any(item.payload == ConditionTerm(False, ("connection", "connectionState"), "ONLINE")
               for item in result.of_type(MentionType.CONDITION))
    operation = result.of_type(MentionType.OPERATION)[0].payload
    assert isinstance(operation, OperationTerm) and operation.kind == OperationKind.COMPARE
    assert operation.role_marker and operation.role_marker.text(question) == "기준으로"
    result = _analyze("설비 EQP-C112의 접속 중인지 확인하고, EQP-C112 연결 상태도 알려 주세요.")
    assert any(isinstance(item.payload, IntentTerm) and "connection" in item.payload.intents
               for item in result.of_type(MentionType.INTENT))
    targets = result.of_type(MentionType.TARGET)
    assert len(targets) == 2 and targets[0].id != targets[1].id
    assert all(item.span.text(result.question) == "EQP-C112" for item in targets)


def test_write_imperative_regression(corpora: tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]) -> None:
    actual = [0, 0, 0]
    for _, question, needs in corpora[0]:
        truth = any(need.startswith("UNSUPPORTED(") for need in needs.split(" || "))
        predicted = any(item.payload == WriteTerm(WriteMood.IMPERATIVE)
                        for item in _analyze(question).of_type(MentionType.WRITE))
        actual[0] += truth and predicted
        actual[1] += not truth and predicted
        actual[2] += truth and not predicted
    assert actual[0] >= 36 and actual[1] <= 2 and actual[2] <= 20, actual


def test_explicit_period_regression(corpora: tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]) -> None:
    missed: list[tuple[str, str]] = []
    count = 0
    for rows in corpora:
        for key, question, needs in rows:
            edges = re.findall(r"\([^;]*;EXPLICIT:([^;]+);", needs)
            operands = re.findall(r"(?:VALUE\d*|BASELINE|COMPARAND)\(대상 [^,]+, 기간 EXPLICIT:([^,]+), 산출물", needs)
            excerpts = [excerpt for excerpt in (*edges, *operands) if excerpt in question]
            if not excerpts:
                continue
            periods = {item.span.text(question) for item in _analyze(question).of_type(MentionType.PERIOD)
                       if isinstance(item.payload, PeriodTerm) and item.payload.status == ParseStatus.VALUE}
            count += len(excerpts)
            missed.extend((key, excerpt) for excerpt in excerpts if excerpt not in periods)
    assert count == 426
    assert not missed, missed
