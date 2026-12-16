import csv
import re
from dataclasses import replace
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


# NP15A, NP19B, NP28B
@pytest.mark.parametrize(("key", "endings", "moods"), [
    ("NP15A", ("있었다는데", "부탁해요"), (ClauseMood.BACKGROUND, ClauseMood.REQUEST)),
    ("NP19B", ("주시고요", "부탁드려요"), (ClauseMood.REQUEST, ClauseMood.REQUEST)),
    ("NP28B", ("읽어 주고", "바꿔 놔"), (ClauseMood.REQUEST, ClauseMood.REQUEST)),
])
def test_m1_clause_boundaries(cases: dict[str, str], key: str, endings: tuple[str, ...],
                              moods: tuple[ClauseMood, ...]) -> None:
    result = _analyze(cases[key])
    assert tuple(clause.mood for clause in result.clauses) == moods
    for clause, ending in zip(result.clauses, endings, strict=True):
        assert clause.span.text(result.question).endswith(ending)
    if key == "NP28B":
        write, = result.of_type(MentionType.WRITE)
        assert write.clause == result.clauses[1].id
        assert write.payload == WriteTerm(WriteMood.AMBIGUOUS)


# NP15A, NP19B, NP28B의 문법을 다른 동사와 서법으로 검증합니다.
@pytest.mark.parametrize(("question", "left", "moods"), [
    ("받은 편지가 사라졌다는데 이유가 궁금해요", "받은 편지가 사라졌다는데", (ClauseMood.BACKGROUND, ClauseMood.REQUEST)),
    ("찬 바람이 부는데 창문을 닫아 주세요", "찬 바람이 부는데", (ClauseMood.BACKGROUND, ClauseMood.REQUEST)),
    ("그날 사진을 모아 주시고요, 그다음에는 색을 골라 주세요", "그날 사진을 모아 주시고요", (ClauseMood.REQUEST, ClauseMood.REQUEST)),
    ("편지를 접어 주고 그리고 상자에 넣어 줘", "편지를 접어 주고", (ClauseMood.REQUEST, ClauseMood.REQUEST)),
    ("편지를 접어 주고,이어서 상자에 넣어 줘", "편지를 접어 주고", (ClauseMood.REQUEST, ClauseMood.REQUEST)),
    ("벽의 색을 골라 주고, 그거랑 별개로 나무판을 밀어 놔", "벽의 색을 골라 주고", (ClauseMood.REQUEST, ClauseMood.REQUEST)),
    ("바퀴를 굴려 주고 그다음 종이를 책상에 펴 둬", "바퀴를 굴려 주고", (ClauseMood.REQUEST, ClauseMood.REQUEST)),
    ("얼굴이 창백한데 이유를 알고 싶어요", "얼굴이 창백한데", (ClauseMood.BACKGROUND, ClauseMood.REQUEST)),
    ("편지를 접고 나서 봉투를 닫아라", "편지를 접고 나서", (ClauseMood.BACKGROUND, ClauseMood.REQUEST)),
    ("비가 그쳤으니까 나가고 싶어요", "비가 그쳤으니까", (ClauseMood.BACKGROUND, ClauseMood.REQUEST)),
    ("나뭇잎이 흔들리며 새가 노래합니다", "나뭇잎이 흔들리며", (ClauseMood.BACKGROUND, ClauseMood.BACKGROUND)),
    ("문을 열면서 안을 볼 수 있나요", "문을 열면서", (ClauseMood.BACKGROUND, ClauseMood.REQUEST)),
    ("가깝지만 걸어서 얼마나 걸리는지요", "가깝지만", (ClauseMood.BACKGROUND, ClauseMood.REQUEST)),
])
def test_clause_endings_work_with_new_verbs(question: str, left: str, moods: tuple[ClauseMood, ...]) -> None:
    result = _analyze(question)
    assert tuple(clause.mood for clause in result.clauses) == moods
    assert result.clauses[0].span.text(question) == left


@pytest.mark.parametrize("question", [
    "이유를 알고 싶어요", "따뜻한 물이 필요합니다", "그냥 궁금해요", "그림을 선물해 주라",
    "편지가 왔는지요", "깊이가 어느 정도였죠", "그림을 그리는 데 며칠이 걸리니",
])
def test_terminal_request_endings(question: str) -> None:
    clause, = _analyze(question).clauses
    assert clause.mood == ClauseMood.REQUEST


@pytest.mark.parametrize(("question", "mood"), [
    ("??", ClauseMood.REQUEST), ("....", ClauseMood.BACKGROUND), ("🙂", ClauseMood.BACKGROUND),
    ("ㅋㅋ", ClauseMood.BACKGROUND), ("１２３", ClauseMood.BACKGROUND), ("다시.", ClauseMood.BACKGROUND),
])
def test_short_unmatched_input_has_one_whole_clause(question: str, mood: ClauseMood) -> None:
    clause, = _analyze(question).clauses
    assert clause.span.text(question) == question
    assert clause.mood == mood


# NP09A, NP22A/B, TC-0014, TC-0021, TC-0416
@pytest.mark.parametrize("key", ["NP09A", "NP22A", "NP22B", "TC-0014", "TC-0021", "TC-0416"])
def test_nominal_particles_and_indirect_quotes_stay_inside_the_request(cases: dict[str, str], key: str) -> None:
    clause, = _analyze(cases[key]).clauses
    assert clause.mood == ClauseMood.REQUEST


# NP16A/B, NP28A
@pytest.mark.parametrize("key", ["NP16A", "NP16B", "NP28A"])
def test_coordinated_requests_keep_the_first_request(cases: dict[str, str], key: str) -> None:
    result = _analyze(cases[key])
    assert [clause.mood for clause in result.clauses] == [ClauseMood.REQUEST, ClauseMood.REQUEST]


def test_registered_gold_requests_have_a_request_clause(
    corpora: tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]],
) -> None:
    missing = [key for rows in corpora for key, question, needs in rows
               if any(need.partition("(")[0] in REGISTRATION.intents for need in needs.split(" || "))
               and not any(clause.mood == ClauseMood.REQUEST for clause in _analyze(question).clauses)]
    assert not missing, missing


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


# TC-0879, TC-0110
@pytest.mark.parametrize(("key", "expected"), [("TC-0879", ["BOND-MARSH", "BOND-MARSH"]), ("TC-0110", [])])
def test_registered_target_disambiguation(cases: dict[str, str], key: str, expected: list[str]) -> None:
    assert [item.payload.value for item in _analyze(cases[key]).of_type(MentionType.TARGET)
            if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT] == expected


def test_korean_explicit_targets_regression(corpora: tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]) -> None:
    checked = 0
    missing: list[tuple[str, str]] = []
    for key, question, needs in corpora[0]:
        expected = [value for value in re.findall(r"(?:^| \|\| )\w+\(EXPLICIT:([^;]+);", needs)
                    if re.search(r"[가-힣]", value)]
        if expected:
            found = {item.payload.value for item in _analyze(question).of_type(MentionType.TARGET)
                     if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT}
            missing.extend((key, value) for value in expected if value not in found)
            checked += len(expected)
    assert checked == 19
    assert not missing, missing


def test_screen_selection_targets_and_periods(cases: dict[str, str]) -> None:
    # TC-0749, TC-0743, TC-0750
    result = _analyze(cases["TC-0749"])
    assert any(isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.REQUEST
               and item.span.text(result.question) == "이 화면에서 고른 설비" for item in result.of_type(MentionType.TARGET))
    for key, expression in [("TC-0749", "화면에 지정한 기간"), ("TC-0743", "이 기간"), ("TC-0750", "이 기간")]:
        assert any(isinstance(item.payload, PeriodTerm) and (item.payload.kind, item.payload.edge)
                   == (PeriodKind.REQUEST, PeriodEdge.WINDOW) and item.span.text(cases[key]) == expression
                   for item in _analyze(cases[key]).of_type(MentionType.PERIOD))
    result = _analyze("화면에 지정한 장비를 보여 주세요.")
    assert any(isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.REQUEST
               and item.span.text(result.question) == "화면에 지정한 장비" for item in result.of_type(MentionType.TARGET))


def test_nested_output_uses_longest_registered_term(cases: dict[str, str]) -> None:
    # TC-0878
    result = _analyze(cases["TC-0878"])
    assert any(isinstance(item.payload, IntentTerm) and "connection" in item.payload.intents
               and item.span.text(result.question) == "연결 상태" for item in result.of_type(MentionType.INTENT))
    assert all(not isinstance(item.payload, OutputTerm) or ("demoScenario", "runState") not in item.payload.outputs
               for item in result.of_type(MentionType.OUTPUT))
    same_span = _analyze("등록 값을 알려 주세요.")
    assert any(isinstance(item.payload, OutputTerm)
               and set(item.payload.outputs) == {("registration", "ip"), ("registration", "port")}
               for item in same_span.of_type(MentionType.OUTPUT))


def test_missing_permission_lexemes_stay_unmatched(cases: dict[str, str]) -> None:
    # TC-0110, TC-0698
    for key in ("TC-0110", "TC-0698"):
        assert all(not isinstance(item.payload, IntentTerm) or "permissions" not in item.payload.intents
                   for item in _analyze(cases[key]).of_type(MentionType.INTENT))


def test_header_uses_registered_intents_outputs_and_target_type() -> None:
    registration = workflow("header")
    result = analyze_text("DEVICE-01의 첫 통신 시각과 DLQ 항목을 알려 주세요.", registration, ZONE, REFERENCE)
    assert any(item.payload == TargetTerm(TargetKind.EXPLICIT, "resource", "DEVICE-01", None)
               for item in result.of_type(MentionType.TARGET))
    assert {name for item in result.of_type(MentionType.INTENT) if isinstance(item.payload, IntentTerm)
            for name in item.payload.intents} == set(registration.intents)
    available = {(name, output) for name, rule in registration.intents.items() for output in rule.outputs}
    assert any(isinstance(item.payload, ValueTerm) and item.payload.selector == Selector.EARLIEST
               and item.payload.outputs == (("communications", "occurredAt"),)
               for item in result.of_type(MentionType.VALUE))
    assert all(set(item.payload.outputs) <= available for item in result.mentions
               if isinstance(item.payload, (OutputTerm, ValueTerm)))


def test_equal_length_intent_terms_keep_both_owners() -> None:
    registration = workflow("header")
    registration = replace(registration, intents={
        name: replace(rule, matches=("발송 기록",)) for name, rule in registration.intents.items()
    })
    result = analyze_text("DEVICE-01의 발송 기록을 알려 주세요.", registration, ZONE, REFERENCE)
    assert any(isinstance(item.payload, IntentTerm) and set(item.payload.intents) == set(registration.intents)
               and item.span.text(result.question) == "발송 기록" for item in result.of_type(MentionType.INTENT))


def test_inflection_comes_from_display_label() -> None:
    registration = workflow("header")
    rule = registration.intents["communications"]
    key = "occurredAt"
    output = replace(rule.outputs[key], display_values={"READY": "동기화됨", "FAULT": "배선 꺾임"})
    registration = replace(registration, intents={**registration.intents, "communications": replace(
        rule, outputs={**rule.outputs, key: output},
    )})
    for predicate, value in [("동기화가 되어 있으면", "READY"), ("배선이 꺾여 있으면", "FAULT"),
                             ("배선은 꺾인 상태라면", "FAULT")]:
        result = analyze_text(f"{predicate} 알려 주세요.", registration, ZONE, REFERENCE)
        assert any(item.payload == ConditionTerm(False, ("communications", key), value)
                   for item in result.of_type(MentionType.CONDITION))


def test_existence_predicate_uses_registered_instant(cases: dict[str, str]) -> None:
    # TC-0880
    tc = _analyze(cases["TC-0880"])
    assert any(isinstance(item.payload, ConditionTerm) and item.payload.self_condition
               and item.span.text(tc.question) == "통신이 있었다면" for item in tc.of_type(MentionType.CONDITION))
    assert any(isinstance(item.payload, ValueTerm) and item.payload.selector == Selector.LATEST
               and item.payload.outputs == (("communications", "occurredAt"),) for item in tc.of_type(MentionType.VALUE))

    registration = workflow("header")
    rule = registration.intents["communications"]
    key = "occurredAt"
    output = replace(rule.outputs[key], description="발송 시각", matches=("발송 시각",))
    registration = replace(registration, intents={"notifications": replace(
        rule, matches=("발송 기록",), outputs={key: output},
    )})
    result = analyze_text("DEVICE-01에서 발송이 있었다면 마지막 발송 시각을 알려 주세요.", registration, ZONE, REFERENCE)
    assert any(isinstance(item.payload, ConditionTerm) and item.payload.self_condition
               for item in result.of_type(MentionType.CONDITION))
    assert any(isinstance(item.payload, ValueTerm) and item.payload.selector == Selector.LATEST
               and item.payload.outputs == (("notifications", key),) for item in result.of_type(MentionType.VALUE))
