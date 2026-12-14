import json

from jsonschema import Draft202012Validator

from conftest import classification, explicit, need, span, workflow
from nori_ai_broker.classification import (
    CLASSIFICATION_SCHEMA_VERSION, OUT_OF_SCOPE_SCHEMA_VERSION, classification_limits_valid, classification_schema,
    classify,
)
from nori_ai_broker.planning import classification_limits


def document(question, *, references=()):
    data, _ = classify(question, workflow("tc"), list(references), [], lambda _: True)
    result = json.loads(data["text"])
    assert result["classificationSchemaVersion"] == CLASSIFICATION_SCHEMA_VERSION
    return result


def validator(input_document, limits=None):
    if limits is not None:
        assert classification_limits_valid(limits, input_document)
    schema = classification_schema(input_document, limits)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def test_period_source_is_exclusive_even_without_question_limits():
    # TC-1093 모델 원응답의 두 요구가 받은 기간 중복을 송신 문법에서 거절합니다.
    period = "2026년 12월 14일 09시부터 10시까지"
    question = f"{period} TC가 ASH-COATER에서 받았다고 기록한 메시지 이름을 알려 주세요."
    target = explicit(question, "ASH-COATER")
    saved_need = need(question, "communications", ["communications", "count", "occurredAt"], target=target, ref={
        "kind": "DEPENDENCY", "from": {"kind": "EXPLICIT", "span": {"start": 14, "end": 19}},
        "to": {"kind": "DEPENDENCY", "binding": {"offsetSpan": {"start": 20, "end": 25}, "output": "occurredAt",
                                                "producerNeed": 0, "selector": "EARLIEST"}},
    }) | {"periodSpan": {"start": 14, "end": 25}, "span": {"start": 0, "end": 66}}
    saved = classification(saved_need, saved_need | {"dependsOn": [0]})
    correct = classification(need(question, "communications", ["communications"], target=target, period=period))
    current = document(question)
    before = current | {"classificationSchemaVersion": OUT_OF_SCOPE_SCHEMA_VERSION}
    assert validator(before).is_valid(saved)
    for limits in (None, {"intents": ["communications"], "targets": {}, "spans": {"communications": [[0, 66]]}}):
        check = validator(current, limits)
        assert check.is_valid(correct)
        assert not check.is_valid(saved)
        assert not check.is_valid(classification(saved_need))


def test_unrestricted_operation_applies_period_source_rule_to_each_operand():
    question = "ETC_016 설비의 그제보다 어제 통신 건수가 늘었나요?"
    period_ref = {"id": "t1", "tag": "period", "kind": "REQUEST"}
    current = document(question, references=[period_ref])
    target = explicit(question, "ETC_016")
    baseline = {"role": "BASELINE", "output": "count", "target": target, "periodSpan": span(question, "그제"),
                "periodRef": None}
    context = {"kind": "REQUEST", "ref": "t1"}
    comparand = baseline | {"role": "COMPARAND", "periodSpan": None, "periodRef": context}

    def comparison(first, second):
        return classification(need(question, "communications", ["count"], operation={
            "kind": "DIFFERENCE", "operands": [first, second],
        }))

    check = validator(current)
    assert check.is_valid(comparison(baseline, comparand))
    assert check.is_valid(comparison(baseline | {"periodSpan": None}, comparand))
    for invalid in (comparison(baseline | {"periodRef": context}, comparand),
                    comparison(baseline, comparand | {"periodSpan": span(question, "어제")})):
        assert not check.is_valid(invalid)
        assert validator(current | {"classificationSchemaVersion": OUT_OF_SCOPE_SCHEMA_VERSION}).is_valid(invalid)


def test_confirmed_single_need_caps_the_array_after_its_first_position():
    # TC-1087의 저장된 후보 제한과 선행값이 붙은 역순 중복을 그대로 대조합니다.
    question = "BRUSH-EMBER의 마지막 연결 상태를 알려 주세요."
    current = document(question)
    output = ["connectionState"]
    limits = {"intents": ["connection"], "targets": {"connection": [[0, 11]]}, "spans": {"connection": [[17, 22]]},
              "outputs": {"connection": output}, "explicit": {}, "special": ["CLARIFY"], "refs": [],
              "sequence": [{"intent": "connection", "start": [0, 17], "end": 22, "outputs": output, "missing": [],
                            "target": {"explicit": [[0, 11]], "others": False, "dependency": False}, "period": None,
                            "dependsOn": [], "operation": {"kind": None, "count": 0, "roles": None}}],
              "presentation": None}
    saved_need = need(question, "connection", output, target=explicit(question, "BRUSH-EMBER")) | {
        "span": {"start": 13, "end": 23},
    }
    saved_duplicate = saved_need | {"dependsOn": [0], "span": {"start": 2, "end": 30}}
    before = current | {"classificationSchemaVersion": OUT_OF_SCOPE_SCHEMA_VERSION}
    assert validator(before, limits).is_valid(classification(saved_need, saved_duplicate))
    assert validator(current, limits).is_valid(classification(saved_need, saved_duplicate))
    single = limits | {"singleNeed": True}
    check = validator(current, single)
    assert check.is_valid(classification(saved_need))
    assert not check.is_valid(classification(saved_need, saved_duplicate))
    assert not classification_limits_valid(single, before)
    assert not classification_limits_valid(single | {"singleNeed": 1}, current)
    assert not classification_limits_valid(single | {"sequence": limits["sequence"] * 2}, current)


def test_only_confirmed_pure_outside_scope_requires_exactly_one_need():
    question = "WM에서 LOT-021의 가용 재고와 보류 재고를 확인해 주세요."
    current = document(question)
    limits = {"intents": [], "targets": {}, "spans": {}, "outputs": {}, "explicit": {}, "refs": [],
              "special": ["OUT_OF_SCOPE"], "outOfScope": [[0, len(question)]]}
    outside = need(question, "OUT_OF_SCOPE", [], action="OUT_OF_SCOPE")
    unclear = need(question, "CLARIFY", [], action="CLARIFY")
    check = validator(current, limits | {"singleNeed": True})
    assert check.is_valid(classification(outside))
    for invalid in (classification(), classification(unclear), classification(outside, outside),
                    classification(outside, overflow=span(question, "보류 재고"))):
        assert not check.is_valid(invalid)

    uncertain = limits | {"special": ["CLARIFY", "OUT_OF_SCOPE"]}
    assert validator(current, uncertain).is_valid(classification(unclear))
    assert not classification_limits_valid(uncertain | {"singleNeed": True}, current)
    intents = ["connection"]
    mixed = limits | {"intents": intents, "spans": {"connection": [[1, 5]]},
                      "outputs": {"connection": ["connectionState"]}}
    assert not classification_limits_valid(mixed | {"singleNeed": True}, current)


def test_confirmed_mixed_scope_rejects_the_saved_missing_clause_and_overlaps():
    # TC-1101의 v5 모델 원응답은 등록 조회 한 자리만 반환했습니다.
    question = "ETC_083의 마지막 연결 상태 알려주고 서울 날씨도 알려 줘."
    current = document(question)
    limits = classification_limits(question, workflow("tc"), [], [])
    assert limits["requiredMixedScope"] is True
    read = need(question, "connection", ["connectionState"], target=explicit(question, "ETC_083")) | {
        "span": {"start": 9, "end": 18},
    }
    outside = need(question, "OUT_OF_SCOPE", [], text="서울 날씨도 알려 줘.", action="OUT_OF_SCOPE")
    before = {key: value for key, value in limits.items() if key != "requiredMixedScope"} | {"sequence": limits["sequence"][:1]}
    assert validator(current, before).is_valid(classification(read))
    check = validator(current, limits)
    assert not check.is_valid(classification(read))
    assert check.is_valid(classification(read, outside))
    overlap = read | {"span": {"start": 9, "end": outside["span"]["start"] + 1}}
    assert not check.is_valid(classification(overlap, outside))
    assert not classification_limits_valid(limits | {"singleNeed": True}, current)
    assert not classification_limits_valid(limits | {"sequence": limits["sequence"][:1]}, current)
    assert not classification_limits_valid(limits, current | {"classificationSchemaVersion": OUT_OF_SCOPE_SCHEMA_VERSION})


def test_confirmed_period_rejects_the_saved_extra_missing_field():
    # TC-1093의 v5 모델 원응답에 나온 자리 범위와 기간 누락 표시입니다.
    period = "2026년 12월 14일 09시부터 10시까지"
    question = f"{period} TC가 ASH-COATER에서 받았다고 기록한 메시지 이름을 알려 주세요."
    current = document(question)
    limits = classification_limits(question, workflow("tc"), [], [])
    entry, = limits["sequence"]
    assert entry["period"]["span"] == [0, 25]
    valid = need(question, "communications", ["communications"], target=explicit(question, "ASH-COATER"),
                 period=period) | {"span": {"start": 0, "end": 67}}
    saved = classification(valid | {"missingFields": ["period"]})
    before = limits | {"sequence": [entry | {"missing": ["period"]}]}
    assert validator(current, before).is_valid(saved)
    check = validator(current, limits)
    assert not check.is_valid(saved)
    assert check.is_valid(classification(valid))
