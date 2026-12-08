from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator

from nori_ai_broker.classification import CLASSIFICATION_SCHEMA, ContractError, classify, validate_classification
from nori_ai_broker.wire import mask_text

from conftest import classification, explicit, need, workflow



def test_unicode_offsets_match_the_entire_masked_question():
    registration = workflow("tc")
    question = mask_text("🐱 password=비밀번호 EQP-01 연결 상태 알려줘")
    assert "비밀번호" not in question
    output = classification(need(question, "connection", ["connectionState"], target=explicit(question, "EQP-01")))
    assert Draft202012Validator(CLASSIFICATION_SCHEMA).is_valid(output)
    assert validate_classification(output, question, registration).needs[0].target.span.text(question) == "EQP-01"
    sent, _ = classify(question, registration, [], [], lambda data: data["classification"])
    assert question in sent["text"]
    shifted = deepcopy(output)
    shifted["needs"][0]["span"]["end"] += 1
    with pytest.raises(ContractError):
        validate_classification(shifted, question, registration)


@pytest.mark.parametrize("mutate", [
    lambda result: result.pop("overflowSpan"),
    lambda result: result["needs"][0].pop("resumeNeedId"),
    lambda result: result["needs"][0]["span"].update(start=True),
    lambda result: result["needs"][0].update(outputs=["connectionState", "connectionState"]),
    lambda result: result["needs"][0].update(action="WRITE"),
    lambda result: result["needs"][0].update(extra=None),
    lambda result: result["needs"][0].update(dependsOn=[0]),
    lambda result: result["needs"].append(result["needs"][0]),
    lambda result: result["needs"][0]["target"].update(ref="r1"),
])
def test_closed_structure_and_explicit_null(mutate):
    question = "EQP-01 연결 상태"
    raw = classification(need(question, "connection", ["connectionState"], target=explicit(question, "EQP-01")))
    mutate(raw)
    with pytest.raises(ContractError):
        validate_classification(raw, question, workflow("tc"))


def test_mandatory_prompt_is_never_sliced_to_fit():
    registration = workflow("header")
    with pytest.raises(ValueError, match="INPUT_BUDGET_EXCEEDED"):
        classify("한글 질문 전부", registration, [], [], lambda _: False)
    data, used = classify("한글 질문 전부", registration, [], [{"question": "벗어나는 이력"}],
                          lambda prompt: "벗어나는 이력" not in prompt["text"])
    assert "한글 질문 전부" in data["text"] and used == []
