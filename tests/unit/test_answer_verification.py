import json
from copy import deepcopy
from uuid import uuid4

import pytest

from nori_ai_broker.answers import _evidence_id, _proposals, verify_answer, writing_evidence
from nori_ai_broker.jobs import Outcome
from nori_ai_broker.wire import mask_text


def _wire(fact):
    return {"text": fact["text"], "requirement": fact["requirement"], "claims": [fact["claim"]],
            "citations": fact.get("citations", [fact["number"]])}


def _field(value, field, number):
    return {"kind": "integer", "sourceType": "SYSTEM", "requirement": "r1", "number": number, "field": field,
            "source": value, "label": field, "target": "설비 A", "period": None, "unit": "건", "location": {"field": field},
            "text": f"설비 A의 {field} 값은 {value} 건입니다.", "claim": {"field": field, "value": value, "unit": "건"}}


def _event(number, observation, time, cause=None):
    return {"kind": "event", "number": number, "sourceType": "SYSTEM", "requirement": "r1",
            "location": {"toolId": "observations", "rowId": str(number)}, "source": {"observation": observation,
                "target": "설비 A", "incident": "I-A", "time": f"2026-12-01T09:{time}:00Z", "causeObservation": cause}}


@pytest.mark.parametrize("fault", ["fabricated_clause", "wrong_field", "wrong_unit", "uncited_value", "extra_claim"])
def test_sentence_rejects_unproved_content_even_if_citation_number_is_valid(fault):
    first = _field(11, "실패 횟수", 1)
    second = _field(19, "성공 횟수", 2)
    sentence = _wire(first)
    if fault == "fabricated_clause":
        sentence["text"] += " 직전에 장치 전체가 중단되었습니다."
    elif fault == "wrong_field":
        sentence["claims"][0] = {**sentence["claims"][0], "field": second["field"]}
    elif fault == "wrong_unit":
        sentence["claims"][0] = {**sentence["claims"][0], "unit": "초"}
    elif fault == "uncited_value":
        sentence = _wire(second) | {"citations": [1]}
    else:
        sentence["claims"].append(second["claim"])
    verified, rejected = verify_answer({"sentences": [_wire(first), sentence]}, [first, second])
    assert [entry["text"] for entry in verified] == [first["text"]]
    assert len(rejected) == 1 and rejected[0]["locations"] == [first["location"]]


def test_event_order_and_explicit_cause_use_distinct_bound_observations():
    first = _event(1, "관측 A", "00")
    second = _event(2, "관측 B", "10", "관측 A")
    cause = _proposals([first, second])[0]
    assert cause["claim"]["field"] == "CAUSED" and cause["citations"] == [1, 2]
    assert verify_answer({"sentences": [_wire(cause)]}, [first, second])[1] == []

    unproven = deepcopy(second)
    unproven["source"]["causeObservation"] = None
    order = _proposals([first, unproven])[0]
    assert order["claim"]["field"] == "BEFORE"
    assert verify_answer({"sentences": [_wire(order)]}, [first, unproven])[1] == []
    for changed in (unproven,
                    second | {"source": second["source"] | {"incident": "I-B"}},
                    second | {"source": second["source"] | {"target": "설비 B"}},
                    second | {"source": second["source"] | {"time": first["source"]["time"]}}):
        verified, rejected = verify_answer({"sentences": [_wire(cause)]}, [first, changed])
        assert not verified and rejected[0]["reason"] == "RELATION_UNVERIFIED"
    verified, rejected = verify_answer({"sentences": [_wire(cause) | {"citations": [1]}]}, [first, second])
    assert not verified and rejected[0]["reason"] == "CITATION_SCOPE"


def test_field_and_document_values_are_normalized_against_selected_source():
    owner = {"id": uuid4()}
    fact = {"kind": "integer", "unit": "건", "target": None, "period": None, "complete": True, "source": "register",
            "values": [{"value": 21, "row": "row-a", "field": "count", "sourceValue": 20, "scopes": []}]}
    need = {"id": "r1", "inputs": [{"facts": {"count": fact}}]}
    assert writing_evidence(owner, {"requirements": [need]}) == []
    fact["values"][0]["sourceValue"] = 21
    saved = writing_evidence(owner, {"requirements": [need]})[0]
    assert saved["sourceType"] == "SYSTEM" and saved["body"] == "count: 21"
    assert saved["evidenceId"] != _evidence_id(uuid4(), 1)
    for _ in range(100):
        identifier = _evidence_id(uuid4(), 1)
        assert mask_text(identifier) == identifier and len(identifier) == 32


def test_canonical_row_digest_is_only_preserved_in_its_approved_tool_and_field():
    row_id = "comm:gateway:" + "a" * 26 + "01012345678" + "b" * 27
    assert mask_text(row_id) != row_id
    instant = "2026-12-08T13:37:33.180591667Z"
    assert mask_text(instant) != instant
    citation = {"sourceType": "SYSTEM", "location": {"toolId": "notice.read", "ref": row_id,
                                                       "field": "observation", "observedAt": instant}}
    payload = {"answer": {"kind": "ANSWER", "text": "조회 자료를 확인했습니다.", "citations": [citation], "sentences": []}}
    scope = {"toolId": "notice.read", "resourceId": "allowed", "rowId": row_id, "fieldId": "observation",
             "requiredPermissions": ["READ"], "contractDigest": "a" * 64}
    assert Outcome("SUCCEEDED", "SUCCESS", payload=payload, source_dependencies={"hostScopes": [scope]})
    for unavailable in ([], [scope | {"fieldId": "unrelated"}], [scope | {"toolId": "unrelated"}]):
        with pytest.raises(ValueError):
            Outcome("SUCCEEDED", "SUCCESS", payload=payload, source_dependencies={"hostScopes": unavailable})


def test_latest_instant_uses_complete_time_window_and_retains_nanos_without_misreading_phone():
    earlier, later = "2026-12-08T13:37:31Z", "2026-12-08T13:37:33.180591667Z"
    fact = {"kind": "instant", "unit": "instant", "target": "대상 설비", "period": [earlier, "2026-12-08T13:38:00Z"],
            "displaySelector": "LATEST", "complete": True, "completeScopes": [], "source": "event.read",
            "label": "통신 시각", "values": [{"value": value, "row": f"row-{index}", "field": "time",
                                           "sourceValue": value, "scopes": []} for index, value in enumerate([earlier, later])]}
    outcome = {"requirements": [{"id": "r1", "inputs": [{"facts": {"time": fact}}]}]}
    latest, = writing_evidence({"id": uuid4()}, outcome)
    assert latest["claim"]["value"].replace("\u202f", "") == later
    assert latest["location"]["ref"] == "row-1"
    assert "마지막 통신 시각" in latest["text"] and mask_text(latest["text"]) == latest["text"]
    assert not verify_answer({"sentences": [_wire(latest)]}, [latest])[1]
    fact["complete"] = False
    incomplete = writing_evidence({"id": uuid4()}, outcome)
    assert len(incomplete) == 2 and all("마지막" not in item["text"] for item in incomplete)


def test_writing_request_is_greedy_so_the_same_facts_get_the_same_choices():
    from nori_ai_broker.answers import writing_input
    from nori_ai_broker.model_contract import ModelProfile

    # 운영 df848eef: 같은 근거 11개에서 표본 추출한 작성이 8개만 골라 부분 답이 됐습니다.
    profile = ModelProfile.model_validate({
        "transport": "vllm-openai", "role": "writing", "endpoint": "qwen", "quality": "validated", "model": "chat-model",
        "tokenizer": "test-tokenizer", "template": "test-template", "timeout_seconds": 5, "input_tokens": 8192,
        "output_tokens": 128, "context_tokens": 8320, "evidence_tokens": 7000, "template_token_overhead": 32,
        "prompt": "요청 내용에 맞는 JSON 객체를 작성합니다.",
        "output_schema": {"type": "object", "properties": {"decision": {"type": "string"}},
                          "required": ["decision"], "additionalProperties": False}})
    evidence = [_field(11, "실패 횟수", 1), _field(19, "성공 횟수", 2)]
    _, body, _ = profile.prepare(writing_input(evidence))
    assert body["temperature"] == 0
    choices = body["response_format"]["json_schema"]["schema"]["properties"]["choices"]
    assert choices["items"]["enum"] == [1, 2] and choices["minItems"] == 2


def test_writing_choices_expand_to_exact_copies_of_the_sent_facts():
    from jsonschema import Draft202012Validator

    from nori_ai_broker.answers import chosen_sentences, writing_input, writing_schema
    from nori_ai_broker.model_adapter import _writing_facts
    from nori_ai_broker.model_contract import ModelInputError

    evidence = [_field(11, "실패 횟수", 1), _field(19, "성공 횟수", 2), _event(3, "관측 A", "00"), _event(4, "관측 B", "10", "관측 A")]
    facts = _proposals(evidence)
    sent = _writing_facts(writing_input(evidence)["text"])
    assert [fact["choice"] for fact in sent] == [1, 2, 3] and len(facts) == 3
    validator = Draft202012Validator(writing_schema(sent))
    # 모델은 보낸 사실 모두의 제시 순서만 정하고 문장은 보낸 사실 그대로 펼쳐 기존 검증을 모두 통과합니다.
    assert validator.is_valid({"choices": [3, 1, 2]})
    # 보낸 사실을 빼면 부분 답이 되므로 스키마는 보낸 사실 수보다 적은 순번을 받지 않습니다(운영 3edb7f2b).
    assert not validator.is_valid({"choices": [3, 1]})
    expanded = chosen_sentences({"choices": [3, 1]}, evidence)
    assert expanded == {"sentences": [_wire(facts[2]), _wire(facts[0])]}
    assert verify_answer(expanded, evidence)[1] == [] and len(verify_answer(expanded, evidence)[0]) == 2
    for invalid in ({"choices": []}, {"choices": [4]}, {"choices": [1], "sentences": []}, {"choices": ["1"]}):
        assert not validator.is_valid(invalid)
    for invalid in ({"choices": []}, {"choices": [4]}, {"choices": [0]}, {"choices": [1], "extra": 1}, None):
        assert chosen_sentences(invalid, evidence) is None
    assert verify_answer(None, evidence)[1] == [{"reason": "OUTPUT_SCHEMA"}]
    for malformed in ("", "[]", '{"facts": []}', '{"facts": [{"text": "a"}]}',
                      json.dumps({"facts": [dict(fact, choice=2) for fact in sent]})):
        with pytest.raises(ModelInputError):
            _writing_facts(malformed)


@pytest.mark.parametrize(("facts", "status", "text"), [
    (True, "PARTIAL", "일부 자료를 확인할 수 없습니다."),
    (False, "PARTIAL", "현재 확인된 관측만으로 요청하신 내용을 알 수 없습니다."),
])
def test_requested_output_missing_from_read_is_partial_not_retention(facts, status, text):
    # 읽은 자료에 요청 산출물이 없으면(값 없음·필드 차단) 확인 불가로 안내하고 보존 범위·자료 장애로 말하지 않습니다(운영 9dd17841).
    from nori_ai_broker.execution import public_outcome

    values = {"workflowName": {"kind": "string", "values": [{"value": "ALARM", "scopes": []}], "complete": True}} if facts else {}
    need = {"id": "00000000-0000-5000-8000-000000000001", "intent": "flows", "error": "PARTIAL", "clarification": [],
            "scopes": [], "facts": values, "inputs": [{"status": "SUCCESS", "facts": values, "scopes": [], "warnings": []}]}
    outcome = public_outcome({"error": None, "requirements": [need], "hasFacts": facts})
    assert (outcome.job_status, outcome.result_status, outcome.assistant_text) == (status, "PARTIAL", text)
