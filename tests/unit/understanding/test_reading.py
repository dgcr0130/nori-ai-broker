"""분류 호출의 지시문·입력·응답 형식을 확인합니다."""

import json

import pytest
from classified import context
from conftest import workflow

from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.reading import (
    MAX_ROWS, REQUEST_LENGTH, ReadingError, ReadingRequest, build_reading, choices, instructions, parse_reading,
)
from nori_ai_broker.understanding.types import (
    SPECIAL_INTENTS, ApprovedContext, ContextRef, JsonValue, OperationKind, RefKind, RefTag,
)


TC = workflow("tc")


def reading(question: str, approved: ApprovedContext | None = None, system: str = "tc", examples: int = 0) -> ReadingRequest:
    registration = workflow(system)
    approved = approved or context()
    text = analyze_text(question, registration, approved.zone, approved.reference_time)
    nearest = registration.precedents.examples[:examples] if examples else ()
    return build_reading(text, approved, registration, nearest)


def fields(request: ReadingRequest) -> dict[str, JsonValue]:
    item = request.schema["properties"]["needs"]["items"]
    assert item["required"] == list(item["properties"])
    return item["properties"]


@pytest.mark.parametrize("system", ["tc", "header"])
def test_instructions_are_the_same_for_every_question(system: str) -> None:
    registration = workflow(system)
    first = reading("EQP-A1의 어제 통신 건수와 오늘 통신 건수를 비교해 줘", system=system)
    second = reading("안녕하세요", system=system)
    assert first.instructions == second.instructions == instructions(registration)
    listed = [line for line in first.instructions.splitlines() if line.startswith("- ")]
    assert [line[2:].split(" ")[0].rstrip(":") for line in listed] == [
        *sorted(registration.intents), "OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY", "GENERAL_HELP",
    ]


def test_features_show_registered_outputs_and_each_document_once() -> None:
    text = instructions(TC)
    for rule in TC.intents.values():
        if rule.action in {"READ", "INVESTIGATE"}:
            assert all(value in text for value in ([rule.returns] if rule.returns else [output.description for output in rule.outputs.values()]))
    assert text.count("문서 주제: 위 explain 줄과 같음") == 1
    for topics in TC.documents.values():
        assert text.count(", ".join(topics)) == 1


def test_question_specific_values_stay_out_of_the_instructions() -> None:
    request = reading("EQP-Z9의 12월 3일 통신 건수", examples=2)
    body = json.loads(request.text)
    assert list(body) == ["now", "examples", "subjectCandidates", "question"]
    assert body["now"] == "2026-12-14T12:00:00+09:00"
    assert body["subjectCandidates"] == ["EQP-Z9"]
    assert body["question"] == "EQP-Z9의 12월 3일 통신 건수"
    assert [set(row) for row in body["examples"]] == [{"question", "needs"}] * 2
    assert not any(value in request.instructions for value in ("EQP-Z9", "2026-12-14"))


def test_periods_are_asked_only_when_there_is_a_choice() -> None:
    assert "times" not in fields(reading("EQP-A1의 12월 3일 통신 건수"))
    request = reading("EQP-A1의 12월 3일과 12월 4일 통신 건수를 각각 보여 줘")
    assert json.loads(request.text)["timeCandidates"] == {"T1": "12월 3일", "T2": "12월 4일"}
    assert fields(request)["times"]["items"] == {"enum": ["T1", "T2"]}
    request = reading("EQP-A1의 12월 3일 마지막 통신 시각을 찾고 그때부터 10분 동안 DLQ를 보여 줘")
    assert list(json.loads(request.text)["timeCandidates"]) == ["T1", "앞결과"]


def test_a_day_that_only_dates_a_narrower_period_is_not_a_choice() -> None:
    text = analyze_text("어제 EQP-A1의 오전 9시부터 10시까지 통신 건수", TC, context().zone, context().reference_time)
    assert len(choices(text, context()).times) == 1


def test_calculation_is_asked_only_when_the_question_mentions_one() -> None:
    assert "calc" not in fields(reading("EQP-A1의 12월 3일 통신 건수"))
    request = reading("EQP-A1과 EQP-A2의 12월 3일 통신 건수 차이")
    assert json.loads(request.text)["calcCandidates"] == fields(request)["calc"]["enum"] == ["없음", "비교", "합계", "차이"]


def test_schema_only_allows_registered_features_and_found_targets() -> None:
    request = reading("EQP-A1과 EQP-A2의 등록 IP")
    assert fields(request)["intent"]["enum"] == sorted((*TC.intents, *SPECIAL_INTENTS))
    assert fields(request)["subjects"] == {"type": "array", "maxItems": 2, "items": {"enum": ["EQP-A1", "EQP-A2"]}}
    assert fields(reading("안녕하세요"))["subjects"]["maxItems"] == 0
    assert fields(request)["request"]["maxLength"] == REQUEST_LENGTH
    assert request.schema["properties"]["needs"]["maxItems"] == MAX_ROWS


def test_approved_references_are_candidates() -> None:
    ref = ContextRef("r1", RefKind.HISTORY, RefTag.TARGET, "EQP", "EQP-PREV", None, None, (), (), (), 1)
    request = reading("그 설비의 등록 IP", context(ref))
    body = json.loads(request.text)
    assert body["context"] == [{"kind": "HISTORY", "tag": "target", "value": "EQP-PREV"}]
    assert body["subjectCandidates"] == ["EQP-PREV"]


def answer(**changes: JsonValue) -> dict[str, JsonValue]:
    return {"needs": [{"request": "EQP-A1과 EQ", "intent": "communications", "subjects": ["EQP-A1", "EQP-A2"],
                       "calc": "차이"} | changes]}


def test_answer_becomes_read_needs() -> None:
    request = reading("EQP-A1과 EQP-A2의 12월 3일 통신 건수 차이")
    need, = parse_reading(answer(subjects=["EQP-A2", "EQP-A2"]), request)
    assert (need.intent, need.subjects, need.calculation) == ("communications", ("EQP-A2",), OperationKind.DIFFERENCE)
    assert parse_reading({"needs": []}, request) == ()


@pytest.mark.parametrize("broken", [
    None, [], {}, {"needs": [{}]}, answer(intent="weather"), answer(subjects=["EQP-OTHER"]), answer(calc="평균"),
    answer(times=["T1"]), answer(request=""), answer(request="가" * (REQUEST_LENGTH + 1)), answer(reason="설명"),
    {"needs": answer()["needs"] * (MAX_ROWS + 1)},
])
def test_answer_outside_the_schema_is_rejected(broken: JsonValue) -> None:
    with pytest.raises(ReadingError):
        parse_reading(broken, reading("EQP-A1과 EQP-A2의 12월 3일 통신 건수 차이"))
