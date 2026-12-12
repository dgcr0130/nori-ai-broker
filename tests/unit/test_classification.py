import json
from copy import deepcopy

import pytest
from jsonschema import Draft202012Validator

from nori_ai_broker.classification import CLASSIFICATION_SCHEMA, ContractError, classification_schema, classify, validate_classification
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


def test_generation_schema_uses_current_intent_catalog_and_question_offsets():
    question = "작업 취소 화면 사용법"
    data, _ = classify(question, workflow("tc"), [], [], lambda _: True)
    document = json.loads(data["text"])
    assert document["questionLength"] == 12
    assert document["questionParts"][-1] == [9, 12, "사용법"]
    validator = Draft202012Validator(classification_schema(document))
    raw = classification(need(question, "howTo", ["guidance"], action="HOW_TO"))
    assert validator.is_valid(raw)
    for changes in ({"intent": question}, {"outputs": ["guidance", "화면 이용 방법"]},
                    {"intent": "UNSUPPORTED"}, {"intent": "explain"}, {"outputs": ["connectionState"]},
                    {"span": {"start": 0, "end": 108}}, {"missingFields": ["unknown"]}):
        assert not validator.is_valid({"needs": [raw["needs"][0] | changes], "overflowSpan": None, "presentation": None})
    assert validator.is_valid(classification(need(question, "UNSUPPORTED", [], action="WRITE")))


def test_targetless_intents_may_omit_target_only_as_none():
    registration = workflow("tc")
    question = "내 권한 목록"
    data, _ = classify(question, registration, [], [], lambda _: True)
    validator = Draft202012Validator(classification_schema(json.loads(data["text"])))
    raw = classification(need(question, "permissions", ["permissionCodes"]))
    omitted = deepcopy(raw)
    del omitted["needs"][0]["target"]
    special = classification(need(question, "UNSUPPORTED", [], action="WRITE"))
    del special["needs"][0]["target"]
    assert validator.is_valid(raw) and validator.is_valid(omitted) and validator.is_valid(special)
    assert not validator.is_valid(classification(need(question, "permissions", ["permissionCodes"],
                                                      target=explicit(question, "권한"))))
    targeted = classification(need(question, "connection", ["connectionState"], target=explicit(question, "권한")))
    assert validator.is_valid(targeted)
    del targeted["needs"][0]["target"]
    assert not validator.is_valid(targeted)

    assert validate_classification(omitted, question, registration).needs[0].target.kind == "NONE"
    assert validate_classification(special, question, registration).needs[0].target.kind == "NONE"
    assert "target" not in omitted["needs"][0]
    with pytest.raises(ContractError):
        validate_classification(targeted, question, registration)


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


def test_pending_pair_can_fit_without_other_references_from_its_turn():
    resume = {"tag": "resume", "id": "need-id"}
    pending = {"question": None, "answer": "어느 설비인가요?", "references": [resume]}
    mixed = pending | {"references": [resume, {"tag": "answer", "id": "a2"}]}
    general = {"question": "안녕하세요", "answer": "안녕하세요", "references": []}

    def fits(data):
        history = json.loads(data["text"]).get("history", [])
        return len(history) <= 1 and all(len(turn["references"]) <= 1 for turn in history)

    data, selected = classify("설비를 알려 줍니다", workflow("header"), [], [general, mixed], fits)
    assert json.loads(data["text"])["history"] == [pending]
    assert selected == [pending]


def test_classification_masks_unknown_strings_and_preserves_only_typed_resume_uuid():
    import json
    from uuid import NAMESPACE_URL, uuid5

    from nori_ai_broker.classification import CLASSIFICATION_SCHEMA
    from nori_ai_broker.model_adapter import StrictChatOutputParser
    from nori_ai_broker.model_contract import StructuredResponseError

    from conftest import classification, need

    identifier = str(uuid5(NAMESPACE_URL, "phase5-testing/238/need/0"))
    parser = StrictChatOutputParser(response_schema=CLASSIFICATION_SCHEMA, classification=True)
    request = classification(need("대상 확인", "connection", ["connectionState"], resume=identifier))
    assert parser.parse(json.dumps(request))["structured"]["needs"][0]["resumeNeedId"] == identifier
    request["needs"][0]["intent"] = identifier
    with pytest.raises(StructuredResponseError) as failure:
        parser.parse(json.dumps(request))
    assert failure.value.structured["needs"][0]["intent"] != identifier
    request["needs"][0]["resumeNeedId"] = "01011112222"
    with pytest.raises(StructuredResponseError) as failure:
        parser.parse(json.dumps(request))
    assert failure.value.structured["needs"][0]["resumeNeedId"] == "[마스킹]"
