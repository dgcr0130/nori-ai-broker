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


def test_writing_schema_allows_only_exact_copies_of_the_proposed_facts():
    from jsonschema import Draft202012Validator

    from nori_ai_broker.answers import writing_input, writing_schema
    from nori_ai_broker.model_adapter import _writing_facts
    from nori_ai_broker.model_contract import ModelInputError

    evidence = [_field(11, "실패 횟수", 1), _field(19, "성공 횟수", 2), _event(3, "관측 A", "00"), _event(4, "관측 B", "10", "관측 A")]
    facts = _proposals(evidence)
    validator = Draft202012Validator(writing_schema(_writing_facts(writing_input(evidence)["text"])))
    exact = [_wire(fact) for fact in facts]
    assert validator.is_valid({"sentences": exact}) and verify_answer({"sentences": exact}, evidence)[1] == []
    # 복사 중 띄어쓰기 하나만 달라도 검증이 거절하므로 문법에서도 고를 수 없습니다.
    spaced = _wire(facts[0]) | {"text": facts[0]["text"].replace("A의", "A 의")}
    assert verify_answer({"sentences": [spaced]}, evidence)[1][0]["reason"] == "SENTENCE_MISMATCH"
    for changed in (spaced, _wire(facts[0]) | {"citations": [2]}, _wire(facts[0]) | {"requirement": "r2"}):
        assert not validator.is_valid({"sentences": [changed]})
    assert not validator.is_valid({"sentences": []})
    for malformed in ("", "[]", '{"facts": []}', '{"facts": [{"text": "a"}]}'):
        with pytest.raises(ModelInputError):
            _writing_facts(malformed)
