import csv
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from conftest import workflow
from nori_ai_broker.understanding.mentions import analyze_text, subject_names
from nori_ai_broker.understanding.types import (
    ClauseMood, ConditionTerm, DistributiveKind, DistributiveTerm, FormatKind, FormatTerm, IntentTerm,
    Mention, MentionType, NonRequestReason, OffsetStatus, OperationKind, OperationTerm, OutputState, OutputTerm,
    ParseStatus, PeriodEdge, PeriodKind, PeriodTerm, ReferenceKind, ReferenceTerm, Selector, TargetKind,
    TargetTerm, TextAnalysis, ValueEdge, ValueTerm, WriteMood, WriteTerm,
)


ROOT = Path(__file__).resolve().parents[3]
QUESTIONS = ROOT / "docs/tc-classification-questions"
SEALED = ROOT / "tests/fixtures/understanding/sealed_questions.tsv"
ZONE = ZoneInfo("Asia/Seoul")
REFERENCE = datetime(2026, 12, 14, 1, tzinfo=UTC)
REGISTRATION = workflow("tc")


def _tsv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source, delimiter="\t", quoting=csv.QUOTE_NONE))


@pytest.fixture(scope="module")
def corpora() -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    questions = {key: question for path in sorted(QUESTIONS.glob("0[1-4]*.md"))
                 for key, question in re.findall(r"^- \*\*(TC-\d+)\*\* (.+)$",
                                                 path.read_text(encoding="utf-8"), re.M)}
    legacy = [(row["id"], questions[row["id"]], row["needs"])
              for path in sorted((QUESTIONS / "expected").glob("0[1-4]*.tsv")) for row in _tsv(path)]
    sealed = [(row["id"], row["question"], row["needs"]) for row in _tsv(SEALED)]
    assert len(legacy) == len(questions) == 1200 and len(sealed) == 60
    return legacy, sealed


@pytest.fixture(scope="module")
def cases(corpora: tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]) -> dict[str, str]:
    return {key: question for rows in corpora for key, question, _ in rows}


def _analyze(question: str) -> TextAnalysis:
    return analyze_text(question, REGISTRATION, ZONE, REFERENCE)


def _equipment(result: TextAnalysis) -> list[Mention]:
    """설비로 읽은 언급입니다. 같은 자리를 설비 범위나 코드 이름으로도 읽은 언급은 뺍니다."""
    return [item for item in result.of_type(MentionType.TARGET)
            if isinstance(item.payload, TargetTerm) and item.payload.target_type == "EQP"]


# TC-0106, TC-0712
@pytest.mark.parametrize(("key", "expected"), [
    ("TC-0106", ["내 계정"]), ("TC-0712", ["제 현재 권한 코드"]),
    ("제 계정과 다른 직원의 권한을 각각 읽어 주세요.", ["제 계정"]),
    ("본인의 현재 권한을 확인해 주세요.", ["본인의 현재 권한"]),
    ("팀장의 현재 권한 코드만 보여 주세요.", []),
    ("제 계정과 동료의 화면 색상을 각각 읽어 주세요.", []),
])
def test_personal_entitlement_vocabulary_is_scoped(cases: dict[str, str], key: str, expected: list[str]) -> None:
    question = cases.get(key, key)
    assert [m.span.text(question) for m in _analyze(question).of_type(MentionType.INTENT)
            if isinstance(m.payload, IntentTerm) and "permissions" in m.payload.intents] == expected


# TC-0668, TC-0732, TC-1125
@pytest.mark.parametrize(("key", "requested"), [
    ("TC-0668", {"workflowName"}), ("TC-0732", {"workflowName"}), ("TC-1125", {"workflowName"}),
    ("RACK-761의 등록 Flow 이름을 확인해 주세요.", {"workflowName"}),
    ("RACK-762의 모델 Flow의 명칭을 읽어 주세요.", {"workflowName"}),
    ("RACK-763의 모델 Flow를 조회해 주세요.", {"workflowName", "messageName"}),
    ("RACK-764의 모델 Flow 이름과 메시지명을 각각 알려 주세요.", {"workflowName", "messageName"}),
])
def test_specific_flow_name_does_not_include_the_message_field(cases: dict[str, str], key: str,
                                                                requested: set[str]) -> None:
    result = _analyze(cases.get(key, key))
    assert {output for m in result.of_type(MentionType.OUTPUT) if isinstance(m.payload, OutputTerm)
            for name, output in m.payload.outputs if name == "flows"} == requested


# TC-0596
@pytest.mark.parametrize(("key", "expected"), [
    ("TC-0596", {"EQP-AL11", "EQP-AL12"}),
    ("DEVICE-41이 멈췄어요. 정상 장비와 대조해 주세요.", {"DEVICE-41"}),
    ("DEVICE-42의 건수를 확인한 뒤 비정상 장비와 비교해 주세요.", {"DEVICE-42"}),
    ("DEVICE-43과 “정상” 설비를 비교해 주세요.", {"DEVICE-43", "정상"}),
    ("은하 장비와 DEVICE-44를 비교해 주세요.", {"은하", "DEVICE-44"}),
])
def test_comparison_property_is_not_an_identifier(cases: dict[str, str], key: str, expected: set[str]) -> None:
    result = _analyze(cases.get(key, key))
    assert {m.payload.value for m in result.of_type(MentionType.TARGET)
            if isinstance(m.payload, TargetTerm) and m.payload.kind == TargetKind.EXPLICIT} == expected


# TC-0778
@pytest.mark.parametrize(("key", "offset"), [
    ("TC-0778", 10),
    ("DEVICE-77의 첫 통신 이후 7분 동안의 건수를 알려 주세요.", 7),
    ("DEVICE-78의 마지막 통신 뒤 4분 구간의 건수를 알려 주세요.", 4),
    ("DEVICE-79의 첫 통신과 별도로 오늘 7분 구간의 건수를 알려 주세요.", None),
])
def test_selected_time_and_its_following_interval_are_distinct(cases: dict[str, str], key: str,
                                                               offset: int | None) -> None:
    question = cases.get(key, key)
    registration = REGISTRATION if key in cases else workflow("header")
    result = analyze_text(question, registration, ZONE, REFERENCE)
    values = [m.payload for m in result.of_type(MentionType.VALUE) if isinstance(m.payload, ValueTerm)]
    assert any(v.selector is not None and v.edge == ValueEdge.NONE and not v.anaphor for v in values)
    assert [v.offset_minutes for v in values if v.edge == ValueEdge.BETWEEN and v.anaphor] == (
        [offset] if offset is not None else []
    )


# TC-0788
@pytest.mark.parametrize("key", [
    "TC-0788",
    "DEVICE-77의 11월 7일 14시부터 15시까지 첫 통신도 확인해서 두 시각 사이의 통신 이름을 보여 주세요.",
    "DEVICE-78의 11월 7일 15시부터 16시까지 마지막 통신도 확인해서 두 시각 사이의 통신 명칭을 보여 주세요.",
])
def test_selected_time_survives_additive_particle_and_following_named_rows(cases: dict[str, str], key: str) -> None:
    question = cases.get(key, key)
    result = _analyze(question)
    names = [(m.span.text(question), m.payload) for m in result.of_type(MentionType.INTENT)
             if isinstance(m.payload, IntentTerm) and "communications" in m.payload.intents]
    assert any(name in {"통신 이름", "통신 명칭"} for name, _ in names)
    assert any(isinstance(m.payload, ValueTerm) and m.payload.selector is not None and m.payload.edge == ValueEdge.NONE
               and m.span.text(question).endswith("통신") and question[m.span.end:].startswith("도")
               for m in result.of_type(MentionType.VALUE))
    assert not _analyze("새 화면의 이름과 두 시각을 각각 표시해 주세요.").of_type(MentionType.INTENT)


def test_header_retains_time_but_does_not_invent_a_named_output() -> None:
    question = "DEVICE-18의 마지막 통신도 확인해서 두 시각 사이의 통신 이름을 보여 주세요."
    result = analyze_text(question, workflow("header"), ZONE, REFERENCE)
    assert any(isinstance(m.payload, ValueTerm) and m.payload.selector == Selector.LATEST
               for m in result.of_type(MentionType.VALUE))
    assert not any(m.span.text(question) == "통신 이름" for m in result.of_type(MentionType.OUTPUT))


def test_header_keeps_registered_targets_and_omits_unavailable_read_intents() -> None:
    question = "DEVICE-31의 기록을 정상 장비와 비교하고, 제 현재 권한 목록도 알려 주세요."
    registration = workflow("header")
    result = analyze_text(question, registration, ZONE, REFERENCE)
    assert [m.payload.value for m in result.of_type(MentionType.TARGET)
            if isinstance(m.payload, TargetTerm)] == ["DEVICE-31"]
    assert all(set(m.payload.intents) <= registration.intents.keys() for m in result.of_type(MentionType.INTENT)
               if isinstance(m.payload, IntentTerm))
    assert not result.of_type(MentionType.INTENT)


# TC-0141, TC-0248, TC-0264, TC-0790
@pytest.mark.parametrize(("key", "expected"), [
    ("TC-0141", ("demoScenario", "runId")),
    ("TC-0248", ("communications", "occurredAt")),
    ("TC-0264", ("communications", "occurredAt")),
    ("TC-0790", ("communications", "count")),
])
def test_registered_query_paraphrases(cases: dict[str, str], key: str, expected: tuple[str, str]) -> None:
    assert any(isinstance(m.payload, OutputTerm) and expected in m.payload.outputs
               for m in _analyze(cases[key]).of_type(MentionType.OUTPUT))


# TC-1131
def test_connection_status_paraphrase_anchors_its_intent(cases: dict[str, str]) -> None:
    result = _analyze(cases["TC-1131"])
    assert any(isinstance(m.payload, IntentTerm) and m.payload.intents == ("connection",)
               for m in result.of_type(MentionType.INTENT))


@pytest.mark.parametrize(("question", "expected"), [
    ("장비 RACK-31의 실제 통신 수를 알려 주세요.", ("communications", "count")),
    ("장비 RACK-31이 나온 데모에서 어떤 실행의 식별 번호인지 알려 주세요.", ("demoScenario", "runId")),
    ("장비 RACK-31에 저장된 접속 주소를 확인해 주세요.", None),
])
def test_new_registered_query_paraphrases(question: str, expected: tuple[str, str] | None) -> None:
    result = _analyze(question)
    outputs = {pair for m in result.of_type(MentionType.OUTPUT) if isinstance(m.payload, OutputTerm)
               for pair in m.payload.outputs}
    if expected:
        assert expected in outputs
    else:
        assert ("connection", "connectionState") not in outputs


# TC-0163, TC-0580
@pytest.mark.parametrize(("key", "value"), [
    ("TC-0163", "EQP-F617"), ("TC-0580", "EQP-OP94"),
    ("RACK-71의 Grid-View가 목록을 표시했지만 화면이 멈췄습니다.", "RACK-71"),
    ("RACK-72의 MES 메시지 정의에 EVT_RESET이 들어 있나요?", "RACK-72"),
])
def test_output_value_and_display_subject_are_not_targets(cases: dict[str, str], key: str, value: str) -> None:
    assert [m.payload.value for m in _equipment(_analyze(cases.get(key, key)))
            if isinstance(m.payload, TargetTerm) and m.payload.kind == TargetKind.EXPLICIT] == [value]


# TC-0649, TC-0699, TC-0856, TC-0860
@pytest.mark.parametrize(("key", "kind", "ordinal"), [
    ("TC-0649", ReferenceKind.ANSWER, None), ("TC-0699", ReferenceKind.RESUME, None),
    ("TC-0856", ReferenceKind.RESUME, 2), ("TC-0860", ReferenceKind.RESUME, None),
    ("아까 받은 장비 상태 답변만 다듬어 주세요.", ReferenceKind.ANSWER, None),
    ("세 번째 요청의 기간을 어제로 변경해 주세요.", ReferenceKind.RESUME, 3),
])
def test_prior_reference_with_topic_or_slot_edit(cases: dict[str, str], key: str, kind: ReferenceKind,
                                                 ordinal: int | None) -> None:
    assert any(isinstance(m.payload, ReferenceTerm) and (m.payload.kind, m.payload.ordinal) == (kind, ordinal)
               for m in _analyze(cases.get(key, key)).of_type(MentionType.REFERENCE))


# TC-0652, TC-0691
@pytest.mark.parametrize(("key", "kind"), [
    ("TC-0652", None), ("TC-0691", FormatKind.RESTYLE),
    ("장비 UNIT-11의 등록 IP와 연결 상태를 두 줄로 정리해 주세요.", None),
    ("장비 UNIT-11의 등록 IP와 연결 상태를 두 줄 이내로 정리해 주세요.", FormatKind.BRIEF),
    ("지금 결과를 회의록에 옮길 수 있도록 정리해 주세요.", FormatKind.RESTYLE),
    ("내일 회의에서 참고할 수 있도록 결과를 보여 주세요.", None),
])
def test_output_layout_and_document_purpose(cases: dict[str, str], key: str, kind: FormatKind | None) -> None:
    assert {m.payload.kind for m in _analyze(cases.get(key, key)).of_type(MentionType.FORMAT)
            if isinstance(m.payload, FormatTerm)} == ({kind} if kind else set())


# TC-0234, TC-1129, TC-0773
@pytest.mark.parametrize("key", ["TC-0234", "TC-1129", "TC-0773",
                                  "어제 기록을 비교하는데, 비어 있으면 그대로 표시해 주세요.",
                                  "표의 구조를 설명하면서 오류 항목도 적어 주세요."])
def test_requested_connective_predicate_stays_requested(cases: dict[str, str], key: str) -> None:
    assert _analyze(cases.get(key, key)).clauses[0].mood == ClauseMood.REQUEST


# TC-0860
@pytest.mark.parametrize("key", [
    "TC-0860",
    "아까 읽어 달라고 요청하던 건 어제로 정할게요. 그 건만 확인해 주세요.",
    "메시지를 묻던 건 지난주 금요일 오후 2시부터 3시까지로 정할게요. 이어서 확인해 주세요.",
])
def test_slot_commitment_keeps_resume_active(cases: dict[str, str], key: str) -> None:
    result = _analyze(cases.get(key, key))
    assert result.clauses[0].mood == ClauseMood.REQUEST
    assert any(isinstance(m.payload, ReferenceTerm) and m.payload.kind == ReferenceKind.RESUME
               for m in result.of_type(MentionType.REFERENCE))


def test_past_report_does_not_resume_a_request() -> None:
    result = _analyze("아까 요청하던 건 어제 이미 확인했어요. 오늘 기록을 보여 주세요.")
    assert result.clauses[0].mood == ClauseMood.BACKGROUND
    assert not result.of_type(MentionType.REFERENCE)


# NP29B
@pytest.mark.parametrize("question", [
    "BLEND-7 포트 변경은 하지 말고 BLEND-7에 등록된 포트 번호만 알려줘.",
    "DEVICE-76 갱신은 하지 말고 DEVICE-76에 저장된 통신 기록을 확인해 주세요.",
])
def test_repeated_target_stays_available_after_cancelled_action(question: str) -> None:
    result = analyze_text(question, workflow("header"), ZONE, REFERENCE) if "DEVICE" in question else _analyze(question)
    assert any(m.clause == result.clauses[-1].id for m in result.of_type(MentionType.TARGET))


# TC-0843
@pytest.mark.parametrize(("question", "linked"), [
    ("오늘 기록이라고 적었는데 11월 7일 10시부터 11시까지가 맞아요. 그 구간의 건수를 알려 주세요.", True),
    ("11월 7일 10시부터 11시까지로 정정합니다. 이 구간의 건수를 알려 주세요.", True),
    ("11월 7일 10시부터 11시까지는 이미 확인했어요. 그 구간의 값을 비교해 주세요.", False),
])
def test_window_link_across_explicit_correction(question: str, linked: bool) -> None:
    assert any(isinstance(m.payload, PeriodTerm) and m.payload.relative_to
               for m in _analyze(question).of_type(MentionType.PERIOD)) == linked


# TC-0781
def test_demonstrative_offset_role_requires_a_time_antecedent(cases: dict[str, str]) -> None:
    for question in (
        cases["TC-0781"],
        "첫 통신 시각과 그 8분 전을 시작으로 이후 기록을 확인해 주세요.",
        "마지막 통신 시각과 그 4분 뒤를 종료로 삼아 건수를 알려 주세요.",
    ):
        assert any(isinstance(m.payload, ValueTerm) and m.payload.anaphor and m.payload.offset_minutes
                   and m.payload.edge in {ValueEdge.FROM, ValueEdge.TO}
                   for m in _analyze(question).of_type(MentionType.VALUE))
    assert not _analyze("그 10분 전에 맡긴 물건을 찾아 주세요.").of_type(MentionType.VALUE)


# TC-0773
def test_side_by_side_comparison_requires_two_operands(cases: dict[str, str]) -> None:
    registration = workflow("header")
    assert _analyze(cases["TC-0773"]).of_type(MentionType.OPERATION)
    for question in (
        "DEVICE-301과 DEVICE-302의 통신 건수를 나란히 보여 주세요.",
        "오늘 오전 3시부터 4시까지 통신 건수와 4시부터 5시까지 건수를 나란히 놓아 주세요.",
    ):
        assert any(isinstance(m.payload, OperationTerm) and m.payload.kind == OperationKind.COMPARE
                   for m in analyze_text(question, registration, ZONE, REFERENCE).of_type(MentionType.OPERATION))
    assert not analyze_text("DEVICE-301의 통신 건수를 등록 IP와 나란히 적어 주세요.", registration,
                            ZONE, REFERENCE).of_type(MentionType.OPERATION)


# TC-0082, TC-0117, TC-0125, TC-0170, TC-0243, TC-0620, TC-0684, TC-0747, TC-0833
@pytest.mark.parametrize(("key", "expected"), [
    ("TC-0082", {"EQP-M410"}), ("TC-0117", {"EQP-D501"}), ("TC-0125", {"EQP-D509"}),
    ("TC-0170", {"EQP-L701"}), ("TC-0243", {"EQP-L781", "EQP-L782"}),
    ("TC-0620", {"ALIG-N42"}), ("TC-0684", {"SCAN-HERON"}), ("TC-0747", {"SHEAR-FALCON"}),
    ("TC-0833", {"ETCH-JUNIPER"}),
])
def test_registered_targets_survive_adjacent_filter_cues(cases: dict[str, str], key: str, expected: set[str]) -> None:
    assert {item.payload.value for item in _analyze(cases[key]).of_type(MentionType.TARGET)
            if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT} == expected


@pytest.mark.parametrize(("question", "expected"), [
    ("장비 AB-501이 실제 대상에 포함된 시뮬레이터 실행 기록을 보여 주세요.", {"AB-501"}),
    ("어제 ZZ-020의 통신기록에서 실제로 오간 메시지이름을 찾아 주세요.", {"ZZ-020"}),
    ("제 권한 목록에 ACCESS_38이 있나요?", set()),
    ("이름이 `SCAN-HERON`인 설비에서 어제 통신한 시각을 찾아 주세요.", {"SCAN-HERON"}),
    ("제 계정의 권한 코드가 `ACCESS_38`로 시작하나요?", set()),
    ("새벽별 장비와 달무리 장비의 시각을 설비별로 비교해 주세요.", {"새벽별", "달무리"}),
])
def test_registered_targets_distinguish_subject_from_filter(question: str, expected: set[str]) -> None:
    assert {item.payload.value for item in _equipment(_analyze(question))
            if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT} == expected


# TC-0114
def test_inline_field_value_is_not_a_target(cases: dict[str, str]) -> None:
    assert not _equipment(_analyze(cases["TC-0114"]))


# TC-0858, NP04B, TC-0184, TC-0603, NP12A
@pytest.mark.parametrize(("key", "expected"), [
    ("TC-0858", None), ("NP04B", FormatKind.BRIEF), ("TC-0184", FormatKind.LIST),
    ("TC-0603", FormatKind.BRIEF), ("NP12A", FormatKind.LIST),
])
def test_format_is_grammatical_and_not_a_retry(cases: dict[str, str], key: str, expected: FormatKind | None) -> None:
    assert {item.payload.kind for item in _analyze(cases[key]).of_type(MentionType.FORMAT)
            if isinstance(item.payload, FormatTerm)} == ({expected} if expected else set())


@pytest.mark.parametrize(("question", "expected"), [
    ("DEVICE-01의 통신 기록을 표로 받아 볼래요.", FormatKind.LIST),
    ("DEVICE-01의 통신 기록을 짧게 읊어 줄래요?", FormatKind.BRIEF),
    ("DEVICE-01의 통신 기록을 한 줄씩 나눠 볼까요?", FormatKind.BRIEF),
    ("DEVICE-01의 통신 목록을 다시 봐 주세요.", None),
    ("DEVICE-01의 통신 목록을 더 짧게 맞춰 저장해 주세요.", None),
])
def test_format_predicate_open_vocabulary_with_header(question: str, expected: FormatKind | None) -> None:
    result = analyze_text(question, workflow("header"), ZONE, REFERENCE)
    assert {item.payload.kind for item in result.of_type(MentionType.FORMAT)
            if isinstance(item.payload, FormatTerm)} == ({expected} if expected else set())


# TC-0082, TC-0223, TC-0255, TC-0833, TC-1099
def test_period_topics_and_restatements_do_not_create_new_requests(cases: dict[str, str]) -> None:
    assert len(_analyze(cases["TC-0082"]).clauses) == 1
    assert len(_analyze(cases["TC-0833"]).clauses) == 1
    assert [clause.mood for clause in _analyze(cases["TC-0223"]).clauses] == [
        ClauseMood.REQUEST, ClauseMood.CONDITION, ClauseMood.REQUEST,
    ]
    long_window = _analyze(cases["TC-0255"])
    assert len(long_window.clauses) == 1
    periods = _analyze(cases["TC-1099"]).of_type(MentionType.PERIOD)
    assert len(periods) == 1 and isinstance(periods[0].payload, PeriodTerm) and periods[0].payload.status == ParseStatus.VALUE


@pytest.mark.parametrize(("question", "count"), [
    ("어제 기록이 남았나요? 다시 말해서 기록이 있는지만 알려 주세요.", 1),
    ("어제 기록이 남았나요? 그리고 지금도 기록이 남나요?", 2),
])
def test_restatement_scope(question: str, count: int) -> None:
    assert len(_analyze(question).clauses) == count


# TC-0127
def test_line_layout_span_includes_its_instrumental_particle(cases: dict[str, str]) -> None:
    for question in (cases["TC-0127"], "한 줄에 하나의 항목으로 나눠 주세요."):
        term, = _analyze(question).of_type(MentionType.FORMAT)
        assert term.span.text(question).endswith("으로")


# TC-0642, TC-0643
def test_qualified_value_and_answer_length_are_distinct(cases: dict[str, str]) -> None:
    assert not _analyze(cases["TC-0642"]).of_type(MentionType.FORMAT)
    for question in (cases["TC-0643"], "아까 받은 답을 두 문장으로 줄여 주세요."):
        result = _analyze(question)
        term, = result.of_type(MentionType.FORMAT)
        assert term.payload == FormatTerm(FormatKind.BRIEF)
        ref, = result.of_type(MentionType.REFERENCE)
        assert isinstance(ref.payload, ReferenceTerm) and ref.payload.kind == ReferenceKind.ANSWER


# TC-0783, TC-0864
@pytest.mark.parametrize(("key", "expected"), [
    ("TC-0783", {"PLATE-RIDGE", "PLATE-MESA"}), ("TC-0864", {"LENS-HALO"}),
])
def test_target_keeps_its_coordinated_or_query_scope(cases: dict[str, str], key: str, expected: set[str]) -> None:
    assert {item.payload.value for item in _analyze(cases[key]).of_type(MentionType.TARGET)
            if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT} == expected


# TC-1069, TC-1075, TC-0954, TC-0017, TC-0127, TC-0859
@pytest.mark.parametrize(("key", "expected"), [
    ("TC-1069", None), ("TC-1075", None), ("TC-0954", None),
    ("TC-0017", FormatKind.BRIEF), ("TC-0127", FormatKind.LIST), ("TC-0859", FormatKind.RESTYLE),
])
def test_format_comes_from_a_rendering_instruction(cases: dict[str, str], key: str, expected: FormatKind | None) -> None:
    terms = _analyze(cases[key]).of_type(MentionType.FORMAT)
    assert next((item.payload.kind for item in terms if isinstance(item.payload, FormatTerm)), None) == expected


@pytest.mark.parametrize(("question", "expected"), [
    ("편지의 내용을 세 줄로 정리해 주세요", FormatKind.BRIEF),
    ("그림 하나를 한 줄에 하나씩 보여 주세요", FormatKind.LIST),
    ("표로 보여 주세요", FormatKind.LIST),
    ("지금 편지의 목록에서 두 줄만 찾아 주세요", None),
    ("줄 간격을 더 짧게 설정해 주세요", None),
    ("값만 알려 주세요", FormatKind.BRIEF),
    ("그 답변을 정중한 문장으로 고쳐 주세요", FormatKind.RESTYLE),
])
def test_format_instruction_distinguishes_lookup_and_editing(question: str, expected: FormatKind | None) -> None:
    terms = _analyze(question).of_type(MentionType.FORMAT)
    assert next((item.payload.kind for item in terms if isinstance(item.payload, FormatTerm)), None) == expected


# TC-0038, TC-0066, TC-0099, TC-0611
@pytest.mark.parametrize(("key", "expected"), [
    ("TC-0038", {"EQP-O214"}), ("TC-0066", set()), ("TC-0099", set()), ("TC-0611", {"TEST-V3"}),
])
def test_registered_filter_values_are_not_targets(cases: dict[str, str], key: str, expected: set[str]) -> None:
    assert {item.payload.value for item in _equipment(_analyze(cases[key]))
            if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT} == expected


@pytest.mark.parametrize(("question", "expected"), [
    ("진행 작업 번호 WO-290이 장비 ZX-310에 있나요?", {"ZX-310"}),
    ("제 권한 목록에 GRANT_71이 있나요?", set()),
    ("“은빛 냉각기” 장비와 ZX-310의 연결 상태를 봐 주세요.", {"은빛 냉각기", "ZX-310"}),
])
def test_filter_position_preserves_actual_targets(question: str, expected: set[str]) -> None:
    assert {item.payload.value for item in _equipment(_analyze(question))
            if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT} == expected


# TC-0065, TC-0156, TC-0168, TC-0330, TC-0338
@pytest.mark.parametrize("key", ["TC-0065", "TC-0156", "TC-0168", "TC-0330", "TC-0338"])
def test_qualifications_and_explanations_do_not_create_conditions(cases: dict[str, str], key: str) -> None:
    assert not _analyze(cases[key]).of_type(MentionType.CONDITION)


@pytest.mark.parametrize(("question", "expected"), [
    ("관측값이 비어 있으면 그렇게 표시해 주세요.", False),
    ("종이 봉투를 열면 내부 구조를 어떻게 설명할 수 있나요?", False),
    ("연결됨으로 확인되면 오늘 메시지 기록을 조회해 주세요.", True),
])
def test_rendering_condition_keeps_real_execution_conditions(question: str, expected: bool) -> None:
    assert bool(_analyze(question).of_type(MentionType.CONDITION)) == expected


# TC-0775, TC-0776, TC-0857
@pytest.mark.parametrize(("phrase", "value"), [
    ("연결됨으로 확인되면", "ONLINE"), ("연결이 끊겨 있으면", "OFFLINE"), ("연결이 끊긴 것으로 확인되면", "OFFLINE"),
])
def test_condition_reads_a_registered_value(phrase: str, value: str) -> None:
    condition, = _analyze(f"EQP-A1이 마지막 관측에서 {phrase} 통신 기록을 보여 주세요.").of_type(MentionType.CONDITION)
    assert condition.payload == ConditionTerm(False, ("connection", "connectionState"), value)


# TC-0011, TC-0014, NP09A
@pytest.mark.parametrize(("key", "expected"), [("TC-0011", OperationKind.COMPARE), ("TC-0014", OperationKind.COMPARE),
                                               ("NP09A", OperationKind.SUM)])
def test_operation_predicates_in_actual_questions(cases: dict[str, str], key: str, expected: OperationKind) -> None:
    assert any(isinstance(item.payload, OperationTerm) and item.payload.kind == expected
               for item in _analyze(cases[key]).of_type(MentionType.OPERATION))


@pytest.mark.parametrize(("question", "expected"), [
    ("EQP-C410와 EQP-C411 중 어느 쪽이 연결됐나요?", OperationKind.COMPARE),
    ("오늘 EQP-C410과 EQP-C411의 통신 건수를 합해서 알려 주세요.", OperationKind.SUM),
    ("EQP-C410의 연결 상태가 있나요?", None),
])
def test_implied_operations_need_multiple_operands(question: str, expected: OperationKind | None) -> None:
    kinds = {item.payload.kind for item in _analyze(question).of_type(MentionType.OPERATION)
             if isinstance(item.payload, OperationTerm)}
    assert kinds == ({expected} if expected else set())


# TC-0642, NP29B
def test_coordinated_request_and_declined_prefix(cases: dict[str, str]) -> None:
    assert all(clause.mood == ClauseMood.REQUEST for clause in _analyze(cases["TC-0642"]).clauses)
    cancelled = _analyze(cases["NP29B"])
    assert any(item.reason == NonRequestReason.CANCELLED and "하지 말고" in item.span.text(cancelled.question)
               for item in cancelled.non_requests)
    target, = _equipment(cancelled)
    assert target.clause == cancelled.clauses[-1].id != cancelled.clauses[0].id


# TC-1058, TC-1080
@pytest.mark.parametrize("key", ["TC-1058", "TC-1080"])
def test_cancelled_prefix_keeps_scope_of_replacement_write(cases: dict[str, str], key: str) -> None:
    result = _analyze(cases[key])
    assert len(result.clauses) == 1
    assert any(mark.reason == NonRequestReason.CANCELLED for mark in result.non_requests)
    assert any(isinstance(item.payload, WriteTerm) and item.payload.mood == WriteMood.IMPERATIVE
               for item in result.of_type(MentionType.WRITE))


def test_shared_requests_and_cancellation_use_distinct_spans() -> None:
    result = _analyze("종이의 무늬가 궁금한데 이어서 두께도 알려 주세요.")
    assert [clause.mood for clause in result.clauses] == [ClauseMood.REQUEST, ClauseMood.REQUEST]
    result = _analyze("봉투 변경은 하지 말고 편지를 접어 주세요.")
    assert any(mark.reason == NonRequestReason.CANCELLED and mark.span.text(result.question) == "봉투 변경은 하지 말고"
               for mark in result.non_requests)
    result = _analyze("어제 폭우가 왔는데 관측 결과를 보여 주세요.")
    assert [clause.mood for clause in result.clauses] == [ClauseMood.BACKGROUND, ClauseMood.REQUEST]


# TC-0754, TC-0757, TC-0780, TC-0196
@pytest.mark.parametrize(("key", "edge", "offset", "selector"), [
    ("TC-0754", ValueEdge.BETWEEN, 15, None), ("TC-0757", ValueEdge.BETWEEN, 20, None),
    ("TC-0780", ValueEdge.FROM, None, None), ("TC-0196", ValueEdge.NONE, None, Selector.LATEST),
])
def test_value_boundary_and_display_selector(cases: dict[str, str], key: str, edge: ValueEdge,
                                             offset: int | None, selector: Selector | None) -> None:
    assert any(isinstance(item.payload, ValueTerm)
               and (item.payload.edge, item.payload.offset_minutes, item.payload.selector) == (edge, offset, selector)
               and (selector is None or item.payload.outputs)
               for item in _analyze(cases[key]).of_type(MentionType.VALUE))


@pytest.mark.parametrize(("question", "edge", "offset"), [
    ("처음 통신한 시각을 구하고 그 뒤 9분 구간의 자료를 보여 주세요.", ValueEdge.BETWEEN, 9),
    ("마지막 통신 시각을 구하고 해당 시각부터 7분 후까지 확인해 주세요.", ValueEdge.BETWEEN, 7),
    ("이 시각부터 오전 11시까지 알려 주세요.", ValueEdge.FROM, None),
    ("오늘 오전 10시부터 11시까지 확인해 주세요.", None, None),
])
def test_dependent_ranges_distinguish_explicit_clocks(question: str, edge: ValueEdge | None, offset: int | None) -> None:
    terms = [item.payload for item in _analyze(question).of_type(MentionType.VALUE)
             if isinstance(item.payload, ValueTerm) and item.payload.anaphor]
    assert (edge, offset) in {(term.edge, term.offset_minutes) for term in terms} if edge else not terms


# TC-0196와 같은 시각 행 선택을 header 등록에서 검증합니다.
@pytest.mark.parametrize(("question", "expected"), [
    ("DEVICE-A8의 마지막으로 통신한 기록 이름과 시각을 알려 주세요.", Selector.LATEST),
    ("DEVICE-A8의 최초로 발생한 이벤트의 시각과 이름을 함께 보여 주세요.", Selector.EARLIEST),
    ("DEVICE-A8의 기록에 나온 행을 순서대로 보여 주세요.", None),
])
def test_display_selector_keeps_registered_instant_scope(question: str, expected: Selector | None) -> None:
    result = analyze_text(question, workflow("header"), ZONE, REFERENCE)
    terms = {item.payload.selector for item in result.of_type(MentionType.VALUE)
             if isinstance(item.payload, ValueTerm) and item.payload.edge == ValueEdge.NONE
             and item.payload.outputs == (("communications", "occurredAt"),)}
    assert terms == ({expected} if expected else set())


# TC-0762, TC-0786
def test_two_dependent_edges_and_selector_pair(cases: dict[str, str]) -> None:
    shifts = {(_value.edge, _value.offset_minutes)
              for item in _analyze(cases["TC-0762"]).of_type(MentionType.VALUE)
              if isinstance(_value := item.payload, ValueTerm) and _value.anaphor}
    assert {(ValueEdge.FROM, -5), (ValueEdge.TO, 10)} <= shifts
    assert any(item.payload == ValueTerm((), None, OffsetStatus.NONE, None, ValueEdge.BETWEEN, True, None)
               and item.span.text(cases["TC-0786"]).endswith("사이")
               for item in _analyze(cases["TC-0786"]).of_type(MentionType.VALUE))


# TC-0634, TC-0871
@pytest.mark.parametrize(("key", "cue"), [("TC-0634", "이 시간"), ("TC-0871", "그때")])
def test_deictic_period_links_to_complete_original_window(cases: dict[str, str], key: str, cue: str) -> None:
    result = _analyze(cases[key])
    assert any(item.span.text(result.question) == cue and isinstance(item.payload, PeriodTerm)
               and item.payload.kind == PeriodKind.EXPLICIT and item.payload.relative_to
               and result.mention(item.payload.relative_to).payload == replace(item.payload, relative_to=None)
               for item in result.of_type(MentionType.PERIOD))


# TC-0634와 TC-0871의 지시어를 새 문장으로 검증합니다.
@pytest.mark.parametrize(("question", "linked"), [
    ("어제 7시부터 8시까지의 기록과 이 시간의 건수를 알려 주세요.", True),
    ("오늘 9시부터 11시까지의 기록과 그때 집계된 값도 보여 주세요.", True),
    ("기록이 끝난 시점을 찾아 그때의 기록을 보여 주세요.", False),
    ("같은 기간의 기록도 보여 주세요.", False),
])
def test_whole_window_reference_needs_local_prior_window(question: str, linked: bool) -> None:
    assert any(isinstance(item.payload, PeriodTerm) and item.payload.relative_to
               for item in _analyze(question).of_type(MentionType.PERIOD)) == linked


# TC-0033, TC-0158, TC-0222
@pytest.mark.parametrize(("key", "owner", "output"), [
    ("TC-0033", "operational", "activeWorks"), ("TC-0158", "flows", "workflowName"),
    ("TC-0222", "communications", "count"),
])
def test_registered_output_synonyms(cases: dict[str, str], key: str, owner: str, output: str) -> None:
    assert any(isinstance(item.payload, OutputTerm) and (owner, output) in item.payload.outputs
               for item in _analyze(cases[key]).of_type(MentionType.OUTPUT))


@pytest.mark.parametrize(("question", "owner", "output"), [
    ("EQP-C781의 진행 작업이랑 작업 목록을 보여 주세요.", "operational", "activeWorks"),
    ("EQP-L771에서 어제 통신이 72건을 넘었는지 확인해 주세요.", "communications", "count"),
    ("EQP-F771의 현재 모델 업무 흐름 이름을 알려 주세요.", "flows", "workflowName"),
])
def test_registry_phrasings_apply_to_new_questions(question: str, owner: str, output: str) -> None:
    assert any(isinstance(item.payload, OutputTerm) and (owner, output) in item.payload.outputs
               for item in _analyze(question).of_type(MentionType.OUTPUT))


def test_registry_output_synonym_does_not_create_an_intent_for_a_foreign_listing() -> None:
    result = _analyze("동호회의 청소 작업 목록을 찾는 방법을 알려 주세요.")
    assert all(not isinstance(item.payload, IntentTerm) or "operational" not in item.payload.intents
               for item in result.of_type(MentionType.INTENT))


# TC-0767
def test_operand_display_and_its_total_share_one_clause(cases: dict[str, str]) -> None:
    result = _analyze(cases["TC-0767"])
    total = next(item for item in result.of_type(MentionType.OPERATION) if item.span.text(result.question) == "합계")
    assert "통신 건수를 각각 보고" in result.clause(total.clause).span.text(result.question)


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
    assert any(item.payload == OutputTerm((("flows", "workflowName"),), OutputState.POSITIVE)
               and item.span.text(result.question) == "워크플로" for item in result.of_type(MentionType.OUTPUT))
    result = _analyze(cases["NP30B"])
    assert [item.payload for item in result.of_type(MentionType.OUTPUT)] == [
        OutputTerm((("operational", "operationalState"),), OutputState.POSITIVE),
    ]
    # 등록되지 않은 값은 추측하지 않고 맞는 산출물이 없다고 남깁니다.
    result = _analyze("EQP-C1의 등록 IP와 서브넷을 보여 주세요")
    assert [(item.span.text(result.question), item.payload.state) for item in result.of_type(MentionType.OUTPUT)
            if isinstance(item.payload, OutputTerm)] == [
        ("IP", OutputState.POSITIVE), ("서브넷을", OutputState.UNMATCHED_COORDINATE),
    ]


def test_two_registered_outputs_with_modifier_are_not_unmatched() -> None:
    # TC-0067
    result = _analyze("🏭 “조립 A-3” 장비의 저장된 IP와 등록 포트 알려주실래요?")
    assert [item.payload for item in result.of_type(MentionType.OUTPUT)] == [
        OutputTerm((("registration", "ip"),), OutputState.POSITIVE),
        OutputTerm((("registration", "port"),), OutputState.POSITIVE),
    ]
    target, = _equipment(result)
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
        targets = [item.payload.value for item in _equipment(result)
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
    assert [item.payload.kind for item in _equipment(result) if isinstance(item.payload, TargetTerm)] == [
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
    targets = _equipment(result)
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
    assert [item.payload.value for item in _equipment(_analyze(cases[key]))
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


@pytest.mark.parametrize(("question", "names"), [
    ("ETCH-07 재시작 방법을 알려 주세요", ("ETCH-07",)),
    ("ETCH-07과 CMP_001, 그리고 ETCH-07의 통신이 끊겼을 때 조치", ("ETCH-07", "CMP_001")),
    ("통신이 끊겼을 때 조치", ()),
    # 문서에 적히는 이름은 조회 대상이 아닙니다.
    ("HEARTBEAT_TIMEOUT 오류의 뜻", ()), ("S6F11 메시지의 뜻", ()), ("DLQ_READ 권한의 뜻", ()), ("/api/eqps/list 경로의 뜻", ()),
    ("com.nori.tc.Sender 클래스의 뜻", ()),
])
def test_subject_names_are_the_targets_the_question_calls(question: str, names: tuple[str, ...]) -> None:
    assert subject_names(_analyze(question), workflow("tc")) == names


def test_existence_predicate_uses_registered_instant(cases: dict[str, str]) -> None:
    # TC-0880
    tc = _analyze(cases["TC-0880"])
    assert any(isinstance(item.payload, ConditionTerm) and item.payload.self_condition
               and item.span.text(tc.question) == "통신이 있었다면" for item in tc.of_type(MentionType.CONDITION))
    assert any(isinstance(item.payload, ValueTerm) and item.payload.selector == Selector.LATEST
               and ("communications", "occurredAt") in item.payload.outputs for item in tc.of_type(MentionType.VALUE))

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
