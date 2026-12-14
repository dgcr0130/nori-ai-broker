import asyncio
import json
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from nori_ai_broker.classification import CLASSIFICATION_SCHEMA, ContractError, classification_schema, classify, validate_classification
from nori_ai_broker.wire import mask_text

from conftest import classification, explicit, need, span, target_ref, workflow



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
                    {"span": {"start": 0, "end": 108}}, {"missingFields": ["unknown"]}, {"outputs": ["guidance", "guidance"]}):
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


def test_generation_without_limits_checks_target_shapes_and_sent_reference_types():
    registration = workflow("tc")
    question = "EQP-01과 그 설비의 연결 상태를 비교해 주세요."
    request = {"id": "r1", "tag": "target", "kind": "REQUEST", "type": "EQP", "value": "EQP-01"}
    history = {"id": "h1", "tag": "target", "kind": "HISTORY", "type": "EQP", "value": "EQP-02"}
    period = {"id": "h2", "tag": "period", "kind": "HISTORY", "value": ["2026-12-01", "2026-12-02"]}
    data, _ = classify(question, registration, [request], [{"references": [history, period]}], lambda _: True)
    document = json.loads(data["text"])
    validator = Draft202012Validator(classification_schema(document))
    legacy = Draft202012Validator(classification_schema(document | {"classificationSchemaVersion": 2}))
    first = explicit(question, "EQP-01")
    prior = target_ref("h1", "HISTORY")
    bad_target = prior | {"span": first["span"]}
    correct = need(question, "connection", ["connectionState"], target=first)
    assert validator.is_valid(classification(correct))
    assert legacy.is_valid(classification(correct | {"target": bad_target}))
    for invalid in (bad_target, target_ref("h2", "HISTORY"), target_ref("h1"), target_ref("h3", "HISTORY"),
                    first | {"ref": "r1"}, first | {"span": None},
                    {"kind": "DEPENDENCY", "span": None, "ref": {"producerNeed": 0, "output": "connectionState",
                                                                "selector": "ONLY", "offsetSpan": first["span"]}},
                    {"kind": "AMBIGUOUS", "span": None, "ref": "r1"}):
        assert not validator.is_valid(classification(correct | {"target": invalid}))

    operand = {"role": "VALUE", "periodSpan": None, "periodRef": None, "output": "connectionState"}
    operation = {"kind": "COMPARE", "operands": [operand | {"target": first}, operand | {"target": prior}]}
    combined = classification(need(question, "connection", ["connectionState"], operation=operation))
    assert validator.is_valid(combined)
    combined["needs"][0]["operation"]["operands"][1]["target"] = bad_target
    assert not validator.is_valid(combined)


def test_limited_and_unlimited_generation_bind_only_the_sent_period():
    from nori_ai_broker.planning import classification_limits

    registration = workflow("tc")
    question = "그 설비의 같은 기간 통신 기록을 보여 주세요."
    target = {"id": "h1", "tag": "target", "kind": "HISTORY", "type": "EQP", "value": "EQP-01"}
    period = {"id": "h2", "tag": "period", "kind": "HISTORY", "value": ["2026-12-01", "2026-12-02"]}
    history = [{"references": [target, period]}]
    data, included = classify(question, registration, [], history, lambda _: True)
    document = json.loads(data["text"])
    limits = classification_limits(question, registration, [], included)
    old_format = {key: limits[key] for key in ("intents", "targets", "spans", "outputs", "explicit")}
    item = need(question, "communications", ["communications"], target=target_ref("h1", "HISTORY"),
                ref={"kind": "HISTORY", "ref": "h2"})
    for restriction in (None, old_format, limits):
        validator = Draft202012Validator(classification_schema(document, restriction))
        assert validator.is_valid(classification(item))
        assert not validator.is_valid(classification(item | {"target": target_ref("h1", "HISTORY") |
                                                               {"span": span(question, "그 설비")}}))
        for bad_ref in ({"kind": "REQUEST", "ref": "h2"}, {"kind": "HISTORY", "ref": "h1"},
                        {"kind": "HISTORY", "ref": "h3"}):
            assert not validator.is_valid(classification(item | {"periodRef": bad_ref}))


@pytest.mark.parametrize(("question", "intent", "output", "action", "period"), [
    ("배포 이력의 상세는 어느 행 메뉴를 눌러 보나요?", "howTo", "guidance", "HOW_TO", None),
    ("그 설비가 12월 14일 오전 9시부터 10시까지 수신한 메시지를 보여 주세요.",
     "communications", "communications", "READ", "12월 14일 오전 9시부터 10시까지"),
])
def test_fixed_single_output_is_required_when_the_model_classifies_a_simple_need(question, intent, output, action, period):
    from nori_ai_broker.planning import classification_limits

    registration = workflow("tc")
    prior = {"id": "h1", "tag": "target", "kind": "HISTORY", "type": "EQP", "value": "EQP-01"}
    history = [{"references": [prior]}] if period else []
    data, included = classify(question, registration, [], history, lambda _: True)
    document = json.loads(data["text"])
    limits = classification_limits(question, registration, [], included)
    validator = Draft202012Validator(classification_schema(document, limits))
    raw = need(question, intent, [output], action=action, period=period,
               target=target_ref("h1", "HISTORY") if period else None)
    assert validator.is_valid(classification(raw))
    missing = classification(raw | {"outputs": []})
    assert not validator.is_valid(missing)
    assert Draft202012Validator(classification_schema(document)).is_valid(missing)
    assert Draft202012Validator(classification_schema(document | {"classificationSchemaVersion": 2}, limits)).is_valid(missing)
    assert validator.is_valid(classification(need(question, "CLARIFY", [], action="CLARIFY")))
    if period:
        widened = classification(raw | {"periodSpan": {"start": raw["periodSpan"]["start"] - 2, "end": len(question)}})
        assert not validator.is_valid(widened)
        assert Draft202012Validator(classification_schema(document | {"classificationSchemaVersion": 2}, limits)).is_valid(widened)


@pytest.mark.parametrize("mutate", [
    lambda result: result.pop("overflowSpan"),
    lambda result: result["needs"][0].pop("resumeNeedId"),
    lambda result: result["needs"][0]["span"].update(start=True),
    lambda result: result["needs"][0].update(outputs=["connectionState", "connectionState"]),
    lambda result: result["needs"][0].update(action="WRITE"),
    lambda result: result["needs"][0].update(extra=None),
    lambda result: result["needs"][0].update(dependsOn=[0]),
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


@pytest.mark.parametrize("budget_includes_history", [True, False])
def test_preparation_keeps_limits_and_plan_references_aligned_with_the_model_input(monkeypatch, budget_includes_history):
    from nori_ai_broker import execution
    from nori_ai_broker.model_contract import ModelInputError

    question = "그 설비의 연결 상태를 알려 주세요."
    ref = target_ref("h1", "HISTORY") | {"id": "h1", "tag": "target", "type": "EQP", "value": "EQP-01", "scopes": []}
    del ref["ref"], ref["span"]
    turn = {"question": "EQP-01 연결 상태", "answer": "연결됨", "references": [ref], "scopes": []}
    db = SimpleNamespace(transaction=nullcontext)
    host = SimpleNamespace(tools={})
    store = SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(db)),
                            access=SimpleNamespace(host=lambda _: host))

    def prepare(input_data):
        if not budget_includes_history and "history" in json.loads(input_data["text"]):
            raise ModelInputError("시험 모델 입력 예산을 넘었습니다")

    profiles = {"profile": SimpleNamespace(prepare=prepare)}
    pinned = SimpleNamespace(profiles=profiles, systems={"tc": SimpleNamespace(routes={"classification": list(profiles)})})
    job = {"owner_system": "tc", "runtime_revision": "test", "id": "test", "request_fields": {},
           "request_message_id": "test", "created_at": None}
    monkeypatch.setattr(execution, "ExecutionIdentity", SimpleNamespace(from_job=lambda _: SimpleNamespace(deadline=None)))
    stubs = {"one": {"content": question}, "runtime": pinned, "_history": [], "_prompt_history": [turn],
             "decide_scopes": {}, "_current": job, "_stage": {"state": "PENDING"}, "_add_stage": None, "_save": None}
    for name, value in stubs.items():
        monkeypatch.setattr(execution, name, AsyncMock(return_value=value))

    assert asyncio.run(execution.prepare_classification(store, job, workflow("tc")))
    data = execution._add_stage.await_args.args[-1]
    prepared = execution._save.await_args.args[-1]
    document = json.loads(data["text"])
    expected = ["h1"] if budget_includes_history else []
    wire = [ref["id"] for turn in document.get("history", []) for ref in turn["references"]]
    assert wire == data["limits"]["refs"] == prepared["referenceOrder"] == list(prepared["references"]) == expected
    output = classification(need(question, "connection", ["connectionState"], target=target_ref("h1", "HISTORY")))
    assert Draft202012Validator(classification_schema(document, data["limits"])).is_valid(output) == budget_includes_history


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


def test_limits_leave_only_choices_the_original_rules_accept():
    from nori_ai_broker.planning import classification_limits

    registration = workflow("tc")
    meaning = "화면에 적힌 권한 코드의 뜻을 알려 주세요."
    data, _ = classify(meaning, registration, [], [], lambda _: True)
    limits = classification_limits(meaning, registration, [], [])
    assert limits == {"intents": ["explain"], "targets": {}, "spans": {"explain": [[7, 12]]}, "outputs": {"explain": ["guidance"]},
                      "explicit": {}, "special": ["CLARIFY"], "refs": [], "presentation": None,
                      "sequence": [{"intent": "explain", "start": [0, 7], "end": 12, "outputs": ["guidance"], "missing": [],
                                    "target": None, "period": None, "dependsOn": [],
                                    "operation": {"kind": None, "count": 0, "roles": None}}]}
    validator = Draft202012Validator(classification_schema(json.loads(data["text"]), limits))
    assert validator.is_valid(classification(need(meaning, "explain", ["guidance"], action="EXPLAIN")))
    assert validator.is_valid(classification(need(meaning, "CLARIFY", [], action="CLARIFY")))
    assert not validator.is_valid(classification(need(meaning, "permissions", ["permissionCodes"])))

    state = "ETC_016 설비의 연결 상태를 알려 주세요."
    request = {"id": "r1", "tag": "target", "kind": "REQUEST", "type": "EQP", "value": "ETC_016"}
    data, _ = classify(state, registration, [request], [], lambda _: True)
    limits = classification_limits(state, registration, [request], [])
    assert limits == {"intents": ["connection"], "targets": {"connection": [[0, 7]]}, "spans": {"connection": [[12, 17]]},
                      "outputs": {"connection": ["connectionState"]}, "explicit": {}, "special": ["CLARIFY"], "refs": ["r1"],
                      "presentation": None,
                      "sequence": [{"intent": "connection", "start": [0, 12], "end": 17, "outputs": ["connectionState"],
                                    "missing": ["target"], "target": {"explicit": [[0, 7]], "others": False, "dependency": False},
                                    "period": None, "dependsOn": [], "operation": {"kind": None, "count": 0, "roles": None}}]}
    validator = Draft202012Validator(classification_schema(json.loads(data["text"]), limits))
    assert validator.is_valid(classification(need(state, "connection", ["connectionState"], target=explicit(state, "ETC_016"))))
    # 요구 구간이 원문 규칙 구간 "연결 상태"(12~17)를 덮지 않으면 계획 단계가 거절하므로 문법에서도 뺍니다.
    assert not validator.is_valid(classification(need(state, "connection", ["connectionState"], text="연결",
                                                      target=explicit(state, "ETC_016"))))
    for target in ({"kind": "NONE", "span": None, "ref": None}, {"kind": "REQUEST", "span": None, "ref": "r1"},
                   {"kind": "EXPLICIT", "span": {"start": 0, "end": 6}, "ref": None}):
        assert not validator.is_valid(classification(need(state, "connection", ["connectionState"], target=target)))
    assert not validator.is_valid(classification(need(state, "operational", ["operationalState"],
                                                      target=explicit(state, "ETC_016"))))

    # 원문이 요청하지 않은 산출물은 계획 단계가 거절하므로 문법에서도 뺍니다(운영 bca275c9).
    flows = "AI_TEST_EQP 설비의 모델 Flow별 워크플로 이름을 모두 알려 주세요."
    data, _ = classify(flows, registration, [], [], lambda _: True)
    limits = classification_limits(flows, registration, [], [])
    assert limits["outputs"] == {"flows": ["workflowName"]}
    validator = Draft202012Validator(classification_schema(json.loads(data["text"]), limits))
    target = explicit(flows, "AI_TEST_EQP")
    assert validator.is_valid(classification(need(flows, "flows", ["workflowName"], target=target)))
    assert not validator.is_valid(classification(need(flows, "flows", ["messageName", "workflowName"], target=target)))
    # 계약이 거절하는 중복 산출물도 문법에서 뺍니다(운영 4775f31d).
    assert not validator.is_valid(classification(need(flows, "flows", ["workflowName", "workflowName"], target=target)))

    # 한 구절의 `A의 X와 B의 Y`는 각 용어를 꾸미는 유일한 명시값으로 대상을 고정합니다(운영 4775f31d).
    mixed = "AI_TEST_EQP 설비의 모델 Flow별 메시지 이름과 ETC_016 설비의 연결 상태를 알려 주세요."
    data, _ = classify(mixed, registration, [], [], lambda _: True)
    limits = classification_limits(mixed, registration, [], [])
    assert limits["targets"] == {"connection": [[33, 40]], "flows": [[0, 11]]}
    validator = Draft202012Validator(classification_schema(json.loads(data["text"]), limits))
    flows_need = need(mixed, "flows", ["messageName"], text="모델 Flow별 메시지", target=explicit(mixed, "AI_TEST_EQP"))
    state_need = need(mixed, "connection", ["connectionState"], text="연결 상태를", target=explicit(mixed, "ETC_016"))
    assert validator.is_valid(classification(flows_need, state_need))
    assert not validator.is_valid(classification(flows_need | {"outputs": ["messageName", "messageName"]}, state_need))
    assert not validator.is_valid(classification(flows_need | {"target": explicit(mixed, "모델 Flow별 메시지")}, state_need))

    # 대상을 고정하지 못한 의도도 명시 대상 범위는 원문 명시값으로만 받습니다.
    both = "EQP-01과 EQP-02의 연결 상태를 알려 주세요"
    data, _ = classify(both, registration, [], [], lambda _: True)
    limits = classification_limits(both, registration, [], [])
    assert (limits["targets"], limits["explicit"]) == ({}, {"connection": [[0, 6], [8, 14]]})
    validator = Draft202012Validator(classification_schema(json.loads(data["text"]), limits))
    for target in (explicit(both, "EQP-01"), explicit(both, "EQP-02"), {"kind": "AMBIGUOUS", "span": None, "ref": None}):
        assert validator.is_valid(classification(need(both, "connection", ["connectionState"], target=target)))
    for target in (explicit(both, "연결 상태"), {"kind": "AMBIGUOUS", "span": {"start": 0, "end": 6}, "ref": None}):
        assert not validator.is_valid(classification(need(both, "connection", ["connectionState"], target=target)))

    # 새 질문은 미해결 참조의 유무와 관계없이 제한합니다. 보충·정정 및 확인 답변은 원문 의도 제한을 적용하지 않습니다.
    compare = "ETC_016과 ETC_017의 연결 상태를 비교해 주세요."
    assert classification_limits(compare, registration, [], [])["targets"] == {}
    resume = {"tag": "resume", "kind": "HISTORY", "id": "n1", "intent": "connection"}
    pending = [{"question": None, "references": [resume]}]
    assert classification_limits(state, registration, [], pending)["intents"] == ["connection"]
    assert classification_limits("직전 요청의 ETC_016 연결 상태를 정정해 주세요.", registration, [], pending) is None
    assert classification_limits("ETC_016이요", registration, [], []) is None



def test_limits_close_special_intents_and_target_references_the_contract_and_plan_reject():
    from nori_ai_broker.planning import classification_limits

    registration = workflow("tc")

    def validator(question, references=()):
        data, _ = classify(question, registration, list(references), [], lambda _: True)
        return Draft202012Validator(classification_schema(
            json.loads(data["text"]), classification_limits(question, registration, list(references), [])))

    # 쓰기 표현이 없는 절차 질문의 지원 밖 요구와 일반 도움말은 계획 단계가 거절하므로 문법에서 뺍니다(운영 b7bcb865).
    how = "TC에서 모델을 새로 등록하는 방법을 알려 주세요."
    check = validator(how)
    assert check.is_valid(classification(need(how, "howTo", ["guidance"], action="HOW_TO")))
    assert check.is_valid(classification(need(how, "CLARIFY", [], action="CLARIFY")))
    for intent, action in (("UNSUPPORTED", "WRITE"), ("GENERAL_HELP", "HELP")):
        assert not check.is_valid(classification(need(how, intent, [], action=action)))
    # 쓰기 표현이 있으면 지원 밖 요구를, 인사만 있으면 일반 도움말을 그대로 받습니다.
    write = "작업 취소를 실행해 주세요."
    assert validator(write).is_valid(classification(need(write, "UNSUPPORTED", [], action="WRITE")))
    greeting = "안녕하세요"
    assert classification_limits(greeting, registration, [], [])["special"] == ["CLARIFY", "GENERAL_HELP"]
    assert validator(greeting).is_valid(classification(need(greeting, "GENERAL_HELP", [], action="HELP")))

    # 참조가 없는 질문의 요청·이전 대화 대상과 참조 없는 REQUEST는 계약이 거절하므로 문법에서 뺍니다(운영 7f0c9787).
    follow = "앞서 확인한 Flow들의 메시지 이름과 워크플로 이름을 다시 정리해 주세요."
    check = validator(follow)
    outputs = ["messageName", "workflowName"]
    assert check.is_valid(classification(need(follow, "flows", outputs)))
    for target in ({"kind": "REQUEST", "span": None, "ref": None}, {"kind": "REQUEST", "span": None, "ref": "r1"},
                   {"kind": "HISTORY", "span": None, "ref": "r1"}, {"kind": "NONE", "span": None, "ref": "r1"},
                   {"kind": "DEPENDENCY", "span": None, "ref": {"producerNeed": 0, "output": "messageName", "selector": "ONLY",
                                                               "offsetSpan": {"start": 0, "end": 2}}}):
        assert not check.is_valid(classification(need(follow, "flows", outputs, target=target)))
    # 보인 참조는 그 ID로만 받습니다.
    state = "그 설비의 연결 상태를 알려 주세요."
    request = {"id": "r1", "tag": "target", "kind": "REQUEST", "type": "EQP", "value": "ETC_016"}
    check = validator(state, [request])
    assert check.is_valid(classification(need(state, "connection", ["connectionState"],
                                              target={"kind": "REQUEST", "span": None, "ref": "r1"})))
    assert not check.is_valid(classification(need(state, "connection", ["connectionState"],
                                                  target={"kind": "REQUEST", "span": None, "ref": "r2"})))


def test_limits_keep_each_need_position_to_what_the_planner_accepts():
    from datetime import UTC, datetime
    from uuid import uuid4

    from nori_ai_broker.classification import classification_limits_valid
    from nori_ai_broker.planning import build_requirements, classification_limits, resolve_references

    registration = workflow("tc")
    _, _, zone, reference = resolve_references({}, registration, datetime(2026, 12, 2, tzinfo=UTC), lambda *_: ())

    def validator(question):
        data, _ = classify(question, registration, [], [], lambda _: True)
        return Draft202012Validator(classification_schema(
            json.loads(data["text"]), classification_limits(question, registration, [], [])))

    def planned(question, raw):
        result = build_requirements(validate_classification(raw, question, registration), question, registration, {}, {},
                                    zone, reference, uuid4(), {})
        return [(item["intent"], [value["error"] for value in item["inputs"]]) for item in result["requirements"]]

    # 설비 두 대의 같은 의도는 앞자리부터 원문 순서대로, 각 용어를 꾸미는 설비만 대상으로 받습니다(운영 9aa0c18e).
    two = "ETC_016 설비의 연결 상태와 ETC_015 설비의 연결 상태를 알려 주세요."
    check = validator(two)
    first = need(two, "connection", ["connectionState"], text="연결 상태와", target=explicit(two, "ETC_016"))
    second = need(two, "connection", ["connectionState"], text="ETC_015 설비의 연결 상태", target=explicit(two, "ETC_015"))
    assert check.is_valid(classification(first, second))
    assert planned(two, classification(first, second)) == [("connection", [None]), ("connection", [None])]
    # 같은 요구의 반복은 기대 요구 뒤 자리에서 그대로 받습니다(계획 단계가 앞 요구 하나로 합침).
    assert check.is_valid(classification(first, second, second | {"span": span(two, "ETC_015 설비의 연결 상태를")}))
    # 둘째 요구가 첫 요구의 구절에서 시작하거나, 대상이 다른 설비이거나, 순서가 뒤바뀌면 순서 검증·계획이 거절하므로 뺍니다.
    assert not check.is_valid(classification(first, second | {"span": {"start": 3, "end": 36}}))
    assert not check.is_valid(classification(first, second | {"target": explicit(two, "ETC_016")}))
    assert not check.is_valid(classification(second, first))
    # 제한이 있는 질문은 초과가 없고 형식 구절이 없으면 답변 형식이 없습니다(운영 463992d3의 초과 범위).
    assert not check.is_valid(classification(first, second, overflow=span(two, "알려 주세요.")))
    assert not check.is_valid(classification(first, second, presentation={"kind": "BRIEF", "answerRef": None}))
    listed = "ETC_016 설비의 연결 상태를 목록으로 알려 주세요."
    state = need(listed, "connection", ["connectionState"], text="연결 상태", target=explicit(listed, "ETC_016"))
    assert validator(listed).is_valid(classification(state, presentation={"kind": "LIST", "answerRef": None}))
    assert not validator(listed).is_valid(classification(state))

    # 다른 의도의 요구도 원문 순서대로만 받습니다(운영 66bf1bbb). 쉼표 뒤 구절에 명시 대상과 연결 표현이 없으면
    # 계획 단계는 그 요구의 명시 대상을 받지 않으므로(대상 미확인) 앞 구절의 설비를 대상으로 쓸 수 없습니다.
    mixed = "ETC_016 설비의 등록 IP와 포트, 연결 상태를 알려 주세요."
    check = validator(mixed)
    registered = need(mixed, "registration", ["ip", "port"], text="등록 IP와 포트", target=explicit(mixed, "ETC_016"))
    state = need(mixed, "connection", ["connectionState"], text="연결 상태를")
    assert check.is_valid(classification(registered, state))
    assert planned(mixed, classification(registered, state)) == [("registration", [None]),
                                                                 ("connection", ["RESOURCE_NOT_FOUND"])]
    assert not check.is_valid(classification(state, registered))
    assert not check.is_valid(classification(registered, state | {"target": explicit(mixed, "ETC_016")}))
    assert not check.is_valid(classification(registered | {"missingFields": ["target"]}, state))

    # 선행값 요구는 계획 단계가 정한 생산 요구만 dependsOn으로 받고, 생산 요구는 결속할 산출물을 내야 합니다(운영 463992d3).
    # 선행값 기간은 계약형으로만 닫습니다(결속 값을 고정하면 .77 vLLM에서 첫 결속 키에서 공백 폭주로 잘림).
    chained = "ETC_016 설비의 어제 마지막 통신 시각 이후 DLQ 항목을 알려 주세요."
    check = validator(chained)
    last = need(chained, "communications", ["occurredAt"], text="마지막 통신", target=explicit(chained, "ETC_016"),
                period="어제")
    bound = {"kind": "DEPENDENCY", "binding": {"producerNeed": 0, "output": "occurredAt", "selector": "LATEST", "offsetSpan": None}}
    after = need(chained, "dlq", ["entries"], text="DLQ", target=explicit(chained, "ETC_016"), dependencies=[0],
                 ref={"kind": "DEPENDENCY", "from": bound, "to": bound})
    assert check.is_valid(classification(last, after))
    assert planned(chained, classification(last, after)) == [("communications", [None]), ("dlq", [None])]
    unbound = {"kind": "DEPENDENCY", "from": {"kind": "EXPLICIT", "span": span(chained, "어제")},
               "to": {"kind": "EXPLICIT", "span": span(chained, "이후")}}
    for broken in (after | {"periodRef": unbound}, after | {"dependsOn": []}, after | {"periodSpan": span(chained, "어제")},
                   after | {"missingFields": ["period"]}):
        assert not check.is_valid(classification(last, broken))
    assert check.is_valid(classification(last, after | {"periodRef": None}))
    for broken in (last | {"outputs": []}, last | {"periodSpan": None}, last | {"periodSpan": span(chained, "마지막")},
                   need(chained, "CLARIFY", [], action="CLARIFY")):
        assert not check.is_valid(classification(broken, after))
    # 뒤 요구를 내지 않으면 계획 단계가 그 요구를 누락으로 보존하므로 받고, 뒤 요구를 앞자리에 낼 수는 없습니다.
    assert check.is_valid(classification(last))
    assert not check.is_valid(classification(after, after))

    # 연산 구절의 요구는 원문이 정한 연산·피연산자 수·차이의 기준량/비교량 순서만 받고 대상·기간은 피연산자에 둡니다.
    lower = "ETC_016 설비의 그제보다 어제 통신 건수가 늘었나요?"
    check = validator(lower)

    def operand(role, period):
        return {"role": role, "output": "count", "target": explicit(lower, "ETC_016"), "periodSpan": span(lower, period),
                "periodRef": None}

    counted = need(lower, "communications", ["count"], text="통신 건수", operation={
        "kind": "DIFFERENCE", "operands": [operand("BASELINE", "그제"), operand("COMPARAND", "어제")]})
    assert check.is_valid(classification(counted))
    assert planned(lower, classification(counted)) == [("communications", [None, None])]
    swapped = counted["operation"] | {"operands": [operand("COMPARAND", "그제"), operand("BASELINE", "어제")]}
    for broken in (counted | {"operation": swapped}, counted | {"operation": None},
                   counted | {"operation": counted["operation"] | {"kind": "SUM"}},
                   counted | {"operation": counted["operation"] | {"operands": [*counted["operation"]["operands"],
                                                                                 operand("COMPARAND", "어제")]}},
                   counted | {"target": explicit(lower, "ETC_016")}):
        assert not check.is_valid(classification(broken))
    # 대상 없는 의도가 같은 구절에서 다른 요구를 사이에 두고 반복되면 앞 요구가 함께 답할 수 있어, 그 반복 요구부터는
    # 자리를 고정하지 않고 나눈 요구와 합친 요구를 모두 받습니다.
    usage = "알람 이력 화면 사용법과 ETC_016 설비의 연결 상태와 레시피 화면 사용법을 알려 주세요."
    check = validator(usage)
    assert [entry["intent"] for entry in classification_limits(usage, registration, [], [])["sequence"]] == [
        "howTo", "connection"]
    alarm = need(usage, "howTo", ["guidance"], text="알람 이력 화면 사용법", action="HOW_TO")
    state = need(usage, "connection", ["connectionState"], text="연결 상태", target=explicit(usage, "ETC_016"))
    recipe = need(usage, "howTo", ["guidance"], text="레시피 화면 사용법", action="HOW_TO")
    both = need(usage, "howTo", ["guidance"], action="HOW_TO")
    for raw in (classification(alarm, state, recipe), classification(both, state)):
        assert check.is_valid(raw)
        assert [intent for intent, _ in planned(usage, raw)] == [intent for intent in ("howTo", "connection", "howTo")][
            :len(raw["needs"])]

    data, _ = classify(chained, registration, [], [], lambda _: True)
    document = json.loads(data["text"])
    limits = classification_limits(chained, registration, [], [])
    operation = {"kind": None, "count": 0, "roles": None}
    assert limits["presentation"] is None and limits["sequence"] == [
        {"intent": "communications", "start": [0, 15], "end": 21, "outputs": ["occurredAt"], "missing": ["period"],
         "target": {"explicit": [[0, 7]], "others": False, "dependency": False}, "period": {"dependency": None, "span": [12, 14]},
         "dependsOn": [], "operation": operation},
        {"intent": "dlq", "start": [15, 28], "end": 31, "outputs": ["entries"], "missing": [],
         "target": {"explicit": [[0, 7]], "others": False, "dependency": False},
         "period": {"dependency": {"producer": 0, "selector": "LATEST", "output": "occurredAt", "offset": None, "explicit": None,
                                   "position": "FROM"}, "span": None}, "dependsOn": [0], "operation": operation}]
    assert classification_limits_valid(limits, document)
    entry, chain = limits["sequence"]
    dependency = chain["period"]["dependency"]
    for broken in (entry | {"intent": "explain"}, entry | {"start": [12, 0]}, entry | {"end": 999}, entry | {"start": [0]},
                   entry | {"outputs": ["entries"]}, entry | {"missing": ["unknown"]}, entry | {"target": {"explicit": []}},
                   entry | {"target": {"explicit": [], "others": False, "dependency": False}},
                   entry | {"target": {"explicit": [[0, 999]], "others": False, "dependency": False}},
                   entry | {"period": {"dependency": None}}, entry | {"period": {"dependency": None, "span": [14, 12]}},
                   chain | {"period": {"dependency": dependency, "span": [12, 14]}},
                   chain | {"period": {"dependency": dependency | {"producer": 1}, "span": None}},
                   chain | {"period": {"dependency": dependency | {"selector": "FIRST"}, "span": None}},
                   chain | {"period": {"dependency": dependency | {"position": "TO"}, "span": None}},
                   entry | {"dependsOn": [0]}, chain | {"dependsOn": [0, 0]}, entry | {"operation": {"kind": "SUM"}},
                   entry | {"operation": {"kind": "SUM", "count": 5, "roles": None}},
                   entry | {"operation": {"kind": "COMPARE", "count": 2, "roles": ["VALUE"]}}, entry | {"extra": None},
                   "communications"):
        assert not classification_limits_valid(limits | {"sequence": [broken, chain]}, document)
    assert not classification_limits_valid(limits | {"sequence": limits["sequence"] * 3}, document)
    assert not classification_limits_valid(limits | {"presentation": "TABLE"}, document)


def test_prepared_classification_body_uses_stored_limits_and_rejects_malformed_limits():
    from nori_ai_broker.model_contract import ModelInputError, ModelProfile
    from nori_ai_broker.planning import classification_limits

    registration = workflow("tc")
    profile = ModelProfile(
        transport="vllm-openai", role="classification", model="chat-model", endpoint="a", quality="validated",
        timeout_seconds=5, tokenizer="test-tokenizer", input_tokens=20_000, output_tokens=128, evidence_tokens=128,
        context_tokens=24_000, template="test-template", template_token_overhead=32, prompt="요청 내용에 맞는 JSON 객체를 작성합니다.",
        output_schema={"type": "object", "properties": {"decision": {"type": "string"}}, "required": ["decision"],
                       "additionalProperties": False},
    )
    question = "ETC_016 설비의 연결 상태를 알려 주세요."
    data, _ = classify(question, registration, [], [], lambda _: True)
    limits = classification_limits(question, registration, [], [])
    _, plain, _ = profile.prepare(data)
    _, limited, _ = profile.prepare(data | {"limits": limits})
    assert limited["messages"] == plain["messages"]
    schema = limited["response_format"]["json_schema"]["schema"]
    assert schema == classification_schema(json.loads(data["text"]), limits)
    # 원문 요구가 있으면 계획 단계가 거절하는 일반 도움말과 쓰기 표현 없는 지원 밖 요구는 문법에서 뺍니다.
    assert {option["properties"]["intent"]["const"] for option in schema["properties"]["needs"]["items"]["anyOf"]} == {
        "connection", "CLARIFY"}
    spans = {"connection": [[12, 17]]}
    for malformed in ({"intents": ["unknown"], "targets": {}, "spans": {"unknown": [[12, 17]]}},
                      {"intents": ["connection"], "targets": {"connection": [[0, 99]]}, "spans": spans},
                      {"intents": ["connection"], "targets": {"explain": [[0, 7]]}, "spans": spans},
                      {"intents": ["connection"], "targets": {}},
                      {"intents": ["connection"], "targets": {"connection": []}, "spans": spans},
                      {"intents": ["connection"], "targets": {}, "spans": {}},
                      {"intents": ["connection"], "targets": {}, "spans": {"connection": [[17, 12]]}},
                      {"intents": ["connection"], "targets": {}, "spans": spans, "outputs": {}},
                      {"intents": ["connection"], "targets": {}, "spans": spans, "outputs": {"connection": []}},
                      {"intents": ["connection"], "targets": {}, "spans": spans, "outputs": {"connection": ["ip"]}},
                      {"intents": ["connection"], "targets": {}, "spans": spans, "outputs": {"connection": [{}]}},
                      {"intents": ["connection"], "targets": {}, "spans": spans, "explicit": {}},
                      *({"intents": ["connection"], "targets": targets, "spans": spans,
                         "outputs": {"connection": ["connectionState"]}, "explicit": explicit}
                        for targets, explicit in (({}, []), ({}, {"explain": []}), ({"connection": [[0, 7]]}, {"connection": []}),
                                                  ({}, {"connection": [[0, 99]]}), ({}, {"connection": [[0]]}))),
                      *({"intents": ["connection"], "targets": {}, "spans": spans, "outputs": {"connection": ["connectionState"]},
                         "explicit": {"connection": []}, "special": special, "refs": refs}
                        for special, refs in ((["HELP"], []), (["CLARIFY", "CLARIFY"], []), ("CLARIFY", []),
                                              (["CLARIFY"], [""]), (["CLARIFY"], ["r1", "r1"]), (["CLARIFY"], [1])))):
        with pytest.raises(ModelInputError):
            profile.prepare(data | {"limits": malformed})
    # 산출물 제한·명시 대상 범위 제한·특수 의도와 참조 제한·요구 자리와 답변 형식 제한 도입 전에 준비를 끝낸 호출의
    # 제한도 그대로 받습니다. 요구 자리와 답변 형식 제한은 함께 도입했으므로 하나만 있는 제한은 받지 않습니다.
    late = {"sequence", "presentation"}
    for omitted in ({"outputs", "explicit", "special", "refs", *late}, {"explicit", "special", "refs", *late},
                    {"special", "refs", *late}, late):
        stored = {key: value for key, value in limits.items() if key not in omitted}
        _, before, _ = profile.prepare(data | {"limits": stored})
        assert before["response_format"]["json_schema"]["schema"] == classification_schema(json.loads(data["text"]), stored)
    for half in late:
        with pytest.raises(ModelInputError):
            profile.prepare(data | {"limits": {key: value for key, value in limits.items() if key != half}})
