from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from nori_ai_broker.classification import ContractError, validate_classification
from nori_ai_broker.model_contract import fingerprint
from nori_ai_broker.planning import build_requirements, expectations, resolve_references
from nori_ai_broker.registration import ConditionRule

from conftest import classification, explicit, need, span, target_ref, workflow

REFERENCE = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)


def request_target(key, value, kind="EQP"):
    return {"id": key, "tag": "target", "type": kind, "kind": "REQUEST", "value": value, "scopes": []}


def build(question, raw, name="tc", refs=None, fields=None, blocked=()):
    registration = workflow(name)
    _, _, zone, reference = resolve_references(fields or {}, registration, REFERENCE, lambda *_: ())
    structure = validate_classification(raw, question, registration)
    return build_requirements(structure, question, registration, refs or {}, blocked, zone, reference, uuid4(),
                              (fields or {}).get("options", {}))


@pytest.mark.parametrize(("question", "intent", "outputs", "action", "target", "period"), [
    ("마지막 관측에서 EQP-01이 접속 중이었나요?", "connection", ["connectionState"], "READ", "EQP-01", None),
    ("어제 EQP-01이 주고받은 메시지는 몇 건인가요?", "communications", ["count"], "READ", "EQP-01", "어제"),
    ("어제 EQP-01이 주고받은 메시지를 보여 주세요.", "communications", ["communications"], "READ", "EQP-01", "어제"),
    ("결과 창에서 확인·닫기를 누르는 것과 작업 취소를 실행하는 것의 차이를 출처와 함께 설명해 주세요.",
     "explain", ["guidance"], "EXPLAIN", None, None),
    ("어느 메뉴에서 작업을 취소하나요?", "howTo", ["guidance"], "HOW_TO", None, None),
    # 일반 절차 명사(방법·절차)도 사용법 요청입니다(운영 8aaf5364).
    ("TC에서 모델을 새로 등록하는 방법을 알려 주세요.", "howTo", ["guidance"], "HOW_TO", None, None),
    # 관리자 구획 주제의 절차는 관리자 문서 요청입니다(운영 f715c8c4).
    ("TC 백업과 복구 절차를 알려 주세요.", "adminHowTo", ["guidance"], "HOW_TO", None, None),
    ("작업 취소를 실행해 주세요.", "UNSUPPORTED", [], "WRITE", None, None),
])
def test_grounds_intent_in_the_requested_action_and_result(question, intent, outputs, action, target, period):
    raw = classification(need(question, intent, outputs, action=action, period=period,
                              target=explicit(question, target) if target else None))
    result = build(question, raw)
    assert result["error"] is None
    assert [item["intent"] for item in result["requirements"]] == [intent]
    assert result["requirements"][0].get("error") == ("UNSUPPORTED" if action == "WRITE" else None)
    assert all(not entry["error"] for entry in result["requirements"][0]["inputs"])


def test_business_term_that_is_the_object_of_a_how_to_clause_is_not_a_separate_read():
    from nori_ai_broker.planning import classification_limits

    # 사용법만 묻는 구절의 업무 용어는 사용법의 대상이며 업무 조회 요구를 만들지 않습니다.
    question = "통신 로그는 어디에서 조회하나요?"
    registration = workflow("tc")
    assert [item["intent"] for item in expectations(question, registration)] == ["howTo"]
    assert classification_limits(question, registration, [], []) == {
        "intents": ["howTo"], "targets": {}, "spans": {"howTo": [[7, 14]]}, "outputs": {"howTo": ["guidance"]},
        "explicit": {}, "special": ["CLARIFY"], "refs": [], "presentation": None,
        "sequence": [{"intent": "howTo", "start": [0, 7], "end": 14, "outputs": ["guidance"], "missing": [], "target": None,
                      "period": None, "dependsOn": [], "operation": {"kind": None, "count": 0, "roles": None}}]}
    planned = build(question, classification(need(question, "howTo", ["guidance"], text=question[:-1], action="HOW_TO")))
    assert planned["error"] is None and [item["intent"] for item in planned["requirements"]] == ["howTo"]
    # 업무 용어를 따로 요청하는 표현이 사이에 있으면 업무 조회도 기대합니다.
    both = "통신 로그와 어디에서 조회하는지 알려 주세요."
    assert [item["intent"] for item in expectations(both, registration)] == ["communications", "howTo"]


def test_every_registered_contrast_example_is_grounded_as_its_labeled_intent_and_outputs():
    import json
    from pathlib import Path

    # 대조 예는 모델에게 보이는 승인 대표 예이므로, 계획 단계가 그 원문을 표시와 다른 요구로 대조하면 안 됩니다.
    registration = workflow("tc")
    rules = json.loads((Path(__file__).parents[2] / "config/systems/tc.yaml").read_text(encoding="utf-8"))
    for name, pair in rules["contrasts"]["pairs"].items():
        for example in pair:
            expected = [(entry["intent"], entry["outputs"]) for entry in expectations(example["text"], registration)]
            assert expected == [(example["intent"], sorted(example["outputs"]))], (name, example["text"])


def test_admin_topic_needs_a_request_and_keeps_business_reads():
    registration = workflow("tc")
    # 관리자 구획 주제와 뒤따르는 방법·절차·뜻은 관리자 문서 요구 하나이며 사용법 요구를 따로 만들지 않습니다.
    for question in ["Secret 설정 방법을 알려 주세요.", "Kafka 토픽이 무슨 뜻인가요?", "업그레이드 후 롤백 순서를 알려 주세요."]:
        assert [entry["intent"] for entry in expectations(question, registration)] == ["adminHowTo"], question
    # 요청 표현 없이 주제어만 있는 문장은 관리자 문서 요구가 아니며 업무 조회 기대를 지우지 않습니다.
    assert [entry["intent"] for entry in expectations("등록 URL은 명시 포트가 있는 HTTPS 주소여야 합니다", registration)] == [
        "registration"]
    assert [entry["intent"] for entry in expectations("알람 이력 화면 사용법을 알려 주세요.", registration)] == ["howTo"]

def test_one_how_to_need_answers_every_how_to_term_its_span_covers_in_the_clause():
    registration = workflow("tc")
    # 업무 조사 용어 바로 뒤의 절차는 조사의 사용법이며 실제 장애 조사를 기대하지 않습니다.
    assert [item["intent"] for item in expectations("통신 장애 조사 절차를 알려 주세요.", registration)] == ["howTo"]
    question = "설비 사용법과 작동 방법을 알려 주세요"
    assert [item["intent"] for item in expectations(question, registration)] == ["howTo", "howTo"]
    # 대상이 없는 의도는 구절 전체를 덮는 요구 하나가 두 용어 모두에 답하고, 누락 요구를 남기지 않습니다.
    whole = build(question, classification(need(question, "howTo", ["guidance"], action="HOW_TO")))
    assert whole["error"] is None
    assert [(item["intent"], item.get("error"), item["missingOutputs"]) for item in whole["requirements"]] == [
        ("howTo", None, [])]
    # 주제별로 나눈 요구는 각자의 구간만 덮어 그대로 두 요구입니다.
    parts = ["설비 사용법", "작동 방법을"]
    split = build(question, classification(*(need(question, "howTo", ["guidance"], text=part, action="HOW_TO")
                                             for part in parts)))
    assert [question[item["span"]["start"]:item["span"]["end"]] for item in split["requirements"]] == parts


def test_compound_clause_does_not_attach_communications_period_to_connection():
    first = "어제 EQP-01이 주고받은 메시지 건수를 알려"
    second = "EQP-01이 마지막 관측에서 접속 중이었는지도 알려 주세요"
    question = f"{first} 주고 {second}."
    communication = need(question, "communications", ["count"], text=first, period="어제",
                         target=explicit(question, "EQP-01"))
    connection = need(question, "connection", ["connectionState"], text=second,
                      target={"kind": "EXPLICIT", "span": span(question, "EQP-01", len(first)), "ref": None})
    independently = expectations(question, workflow("tc"))
    assert [item["intent"] for item in independently] == ["communications", "connection"]
    result = build(question, classification(communication, connection))
    inputs = [item["inputs"][0] for item in result["requirements"]]
    assert [entry["error"] for entry in inputs] == [None, None]
    assert inputs[0]["period"] and inputs[1]["period"] is None
    omitted = build(question, classification(communication))
    assert omitted["requirements"][1]["missingOutputs"] == ["connectionState"]


def test_known_wrong_reference_id_and_request_conflict():
    question = "그 설비 연결 상태 알려줘"
    one = request_target("r1", "ETCH_002")
    prior = request_target("h1", "PHOTO_001") | {"kind": "HISTORY"}
    refs = {"r1": one, "h1": prior}
    output = classification(need(question, "connection", ["connectionState"], target=target_ref("r1")))
    assert build(question, output, refs=refs)["requirements"][0]["inputs"][0]["target"] == "ETCH_002"
    output = classification(need(question, "connection", ["connectionState"], target=target_ref("h1", "HISTORY")))
    with pytest.raises(ContractError):
        build(question, output, refs=refs)
    blocked = build(question, output, refs={"h1": prior}, blocked=("EQP",))
    assert blocked["requirements"][0]["inputs"][0]["error"] == "DENIED"
    question = "PHOTO_001 연결 상태 알려줘"
    output = classification(need(question, "connection", ["connectionState"], target=explicit(question, "PHOTO_001")))
    assert build(question, output, refs=refs)["requirements"][0]["inputs"][0]["error"] == "RESOURCE_NOT_FOUND"


def test_selection_supports_existing_eqp_and_unicode_boundaries():
    registration = workflow("tc")
    names = ["PHOTO_001", "EQP_001", "ETCH_002", "설" * 64, "설" * 65]
    fields = {"resourceRefs": [{"type": "EQP", "ref": item} for item in names]}
    candidates, period, _, _ = resolve_references(fields, registration, REFERENCE, lambda *_: ())
    assert [value for (_, value), scope in candidates.items() if scope is not None] == names[:-1] and period is None
    assert candidates[("EQP", names[-1])] is None
    question = "설" * 64 + " 설비 연결 상태"
    result = classification(need(question, "connection", ["connectionState"], target=explicit(question, "설" * 64)))
    assert build(question, result)["requirements"][0]["inputs"][0]["target"] == "설" * 64


def test_request_time_offsets_preserve_actual_instants_and_null():
    registration = workflow("tc")
    fields = {"resourceRefs": None, "context": {"timezone": "America/New_York",
              "referenceTime": "2026-12-02T00:00:00Z",
              "timeWindow": {"from": "2026-12-01T09:00:00.123456789+09:00", "to": "2026-12-01T10:00:00+09:00"}}}
    targets, period, _, _ = resolve_references(fields, registration, REFERENCE, lambda *_: ())
    assert not targets
    assert period == ("2026-12-01T00:00:00.123456789Z", "2026-12-01T01:00:00Z")
    fields["context"]["timeWindow"] = None
    assert resolve_references(fields, registration, REFERENCE, lambda *_: ())[1] is None


def test_rejected_request_blocks_history_only_at_its_applicable_target():
    refs = {"h1": request_target("h1", "PHOTO_001") | {"kind": "HISTORY"}}
    question = "그 설비 연결 상태; ETC_001 연결 상태"
    raw = classification(
        need(question, "connection", ["connectionState"], text="그 설비 연결 상태", target=target_ref("h1", "HISTORY")),
        need(question, "connection", ["connectionState"], text="ETC_001 연결 상태", target=explicit(question, "ETC_001")),
    )
    blocked = {"EQP": [fingerprint("설" * 65)]}
    first, second = build(question, raw, refs=refs, blocked=blocked)["requirements"]
    assert first["inputs"][0]["error"] == "DENIED"
    assert second["inputs"][0]["error"] is None and second["inputs"][0]["target"] == "ETC_001"


def test_same_clause_missing_outputs_and_independent_overflow():
    question = "EQP-01 등록 IP와 포트 알려줘"
    raw = classification(need(question, "registration", ["ip"], target=explicit(question, "EQP-01")))
    item = build(question, raw)["requirements"][0]
    assert item["missingOutputs"] == ["port"]
    question = "; ".join(f"EQP-{i:02} 연결 상태" for i in range(5))
    raw = classification(*(need(question, "connection", ["connectionState"], text=f"EQP-{i:02} 연결 상태",
                                target=explicit(question, f"EQP-{i:02}")) for i in range(4)))
    assert build(question, raw)["overflow"] is True
    raw["overflowSpan"] = span(question, "EQP-00")
    with pytest.raises(ContractError):
        build(question, raw)


def test_answer_reference_must_match_the_requested_answer():
    refs = {f"a{i}": {"id": f"a{i}", "tag": "answer", "kind": "HISTORY"} for i in (1, 2)}
    question = "두 답 중 첫 번째를 목록으로"
    raw = classification(presentation={"kind": "LIST", "answerRef": "a1"})
    assert build(question, raw, refs=refs)["answer"]["id"] == "a1"
    raw["presentation"]["answerRef"] = "a2"
    with pytest.raises(ContractError):
        build(question, raw, refs=refs)
    raw["presentation"] = {"kind": "BRIEF", "answerRef": "a1"}
    with pytest.raises(ContractError):
        build("내일 날씨 짧게 알려줘", raw, refs={"a1": refs["a1"]})


def test_options_do_not_suppress_structure_validation_and_general_help():
    question = "EQP-01 연결 상태"
    raw = classification(need(question, "connection", ["connectionState"], target=explicit(question, "EQP-01")))
    assert build(question, raw, fields={"options": {"allowTools": False}})["requirements"][0]["error"] == "PLAN_INVALID"
    raw["needs"][0]["target"] = target_ref("falsified")
    with pytest.raises(ContractError):
        build(question, raw, fields={"options": {"allowTools": False}})
    raw = classification(need("도움말", "GENERAL_HELP", [], action="HELP"))
    assert build("도움말", raw, fields={"options": {"allowTools": False, "allowKnowledge": False}})["requirements"][0]["error"] is None


def test_required_option_blocks_mixed_job_but_optional_knowledge_leaves_investigation():
    question = "EQP-01 연결 상태; 권한 코드 뜻 알려줘"
    raw = classification(need(question, "connection", ["connectionState"], text="EQP-01 연결 상태",
                              target=explicit(question, "EQP-01")),
                         need(question, "explain", ["guidance"], text="권한 코드 뜻 알려줘", action="EXPLAIN"))
    for disabled in ("allowTools", "allowKnowledge"):
        assert build(question, raw, fields={"options": {disabled: False}})["error"] == "PLAN_INVALID"
    question = "EQP-01 어제 통신 장애 조사"
    raw = classification(need(question, "investigate", ["observations"], action="INVESTIGATE",
                              target=explicit(question, "EQP-01"), period="어제"))
    enabled = build(question, raw)["requirements"][0]
    assert enabled["optionalDocument"] == "document.user"
    disabled = build(question, raw, fields={"options": {"allowKnowledge": False}})
    assert disabled["error"] is None and "optionalDocument" not in disabled["requirements"][0]


def test_forward_dependency_keeps_original_need_order_and_exact_explicit_end():
    question = "LINE_1 DLQ를 보여 줘. 시작은 어제 마지막 통신 시각 기준이고 끝은 오늘 오전 9시야"
    target = explicit(question, "LINE_1")
    edges = {
        "kind": "DEPENDENCY",
        "from": {"kind": "DEPENDENCY", "binding": {"producerNeed": 1, "output": "occurredAt",
                                                     "selector": "LATEST", "offsetSpan": None}},
        "to": {"kind": "EXPLICIT", "span": span(question, "오늘 오전 9시")},
    }
    raw = classification(need(question, "dlq", ["entries"], text="LINE_1 DLQ를 보여 줘", target=target,
                              ref=edges, dependencies=[1]),
                         need(question, "communications", ["occurredAt"], text="어제 마지막 통신 시각",
                              target=target, period="어제"))
    result = build(question, raw, "header", refs={"r1": request_target("r1", "LINE_1", "resource")})
    assert [item["intent"] for item in result["requirements"]] == ["dlq", "communications"]
    assert result["requirements"][0]["dependsOn"] == [1]
    assert result["requirements"][0]["inputs"][0]["period"]["to"] == "2026-12-02T00:00:00Z"
    raw["needs"][0]["periodRef"]["to"]["span"] = span(question, "어제")
    with pytest.raises(ContractError):
        build(question, raw, "header")
    raw["needs"][1]["dependsOn"] = [0]
    with pytest.raises(ContractError):
        build(question, raw, "header")


def test_registered_status_condition_binds_only_the_requested_producer():
    registration = workflow("tc")
    condition = ConditionRule("connection", (r"온라인이면",), "connectionState", "ONLINE")
    modified = replace(registration.intents["registration"], conditions=(condition,))
    registration = replace(registration, intents=dict(registration.intents) | {"registration": modified})
    question = "ETC_001 연결 상태가 온라인이면 등록 IP를 보여 줘"
    target = explicit(question, "ETC_001")
    raw = classification(need(question, "connection", ["connectionState"], text="연결 상태", target=target),
                         need(question, "registration", ["ip"], text="등록 IP를 보여 줘", target=target, dependencies=[0]))
    result = validate_classification(raw, question, registration)
    _, _, zone, reference = resolve_references({}, registration, REFERENCE, lambda *_: ())
    planned = build_requirements(result, question, registration, {}, {}, zone, reference, uuid4(), {})
    assert planned["requirements"][1]["conditions"] == [
        {"producerNeed": 0, "output": "connectionState", "selector": "ONLY", "offsetSpan": None, "equals": "ONLINE"},
    ]


def test_need_repeated_over_the_same_clause_with_another_span_is_planned_once():
    # 모델이 같은 원문 요구를 구간만 달리해 두 번 내면 앞 요구 하나로 계획합니다(운영 a848b3e8).
    question = "ETC_016 설비의 연결 상태를 알려 주세요."
    target = explicit(question, "ETC_016")
    first = need(question, "connection", ["connectionState"], text="연결 상태를", target=target)
    again = need(question, "connection", ["connectionState"], text="연결 상태를 알려 주세요.", target=target)
    planned = build(question, classification(first, again))
    assert planned["error"] is None
    assert [(item["intent"], item["index"]) for item in planned["requirements"]] == [("connection", 0)]
    # 구간 외 값이 다르면 같은 요구가 아니므로 원문에 없는 요구로 거절합니다.
    with pytest.raises(ContractError, match="원문에 없는 행위나 의도"):
        build(question, classification(first, again | {"target": {"kind": "NONE", "span": None, "ref": None}}))

    # 뒤 요구가 앞 요구를 선행으로 참조해도 원래 순번과 실행 위치가 같습니다.
    registration = workflow("tc")
    condition = ConditionRule("connection", (r"온라인이면",), "connectionState", "ONLINE")
    modified = replace(registration.intents["registration"], conditions=(condition,))
    registration = replace(registration, intents=dict(registration.intents) | {"registration": modified})
    question = "ETC_001 연결 상태가 온라인이면 등록 IP를 보여 줘"
    target = explicit(question, "ETC_001")
    needs = [need(question, "connection", ["connectionState"], text="연결 상태", target=target),
             need(question, "connection", ["connectionState"], text="연결 상태가 온라인이면", target=target),
             need(question, "registration", ["ip"], text="등록 IP를 보여 줘", target=target, dependencies=[0])]
    _, _, zone, reference = resolve_references({}, registration, REFERENCE, lambda *_: ())
    planned = build_requirements(validate_classification(classification(*needs), question, registration), question,
                                 registration, {}, {}, zone, reference, uuid4(), {})
    assert [(item["intent"], item["index"], item["dependsOn"]) for item in planned["requirements"]] == [
        ("connection", 0, []), ("registration", 2, [0])]
    assert planned["requirements"][1]["conditions"][0]["producerNeed"] == 0
    # 뺄 요구 이후 순번을 참조하는 요구가 있으면 합치지 않고 그대로 거절합니다.
    needs[2] = needs[2] | {"dependsOn": [1]}
    with pytest.raises(ContractError, match="원문에 없는 행위나 의도"):
        build_requirements(validate_classification(classification(*needs), question, registration), question,
                           registration, {}, {}, zone, reference, uuid4(), {})


def test_need_repeated_with_a_wider_earlier_span_is_not_out_of_order():
    # 같은 요구를 앞 요구 구간을 덮는 더 앞선 구간으로 다시 내도 등장 순서 위반이 아니며 앞 요구 하나로 계획합니다(운영 025c8c35).
    question = "AI_TEST_EQP 설비의 모델 Flow별 메시지 이름과 워크플로 이름을 모두 알려 주세요."
    target = explicit(question, "AI_TEST_EQP")
    first = need(question, "flows", ["messageName", "workflowName"], text=question[16:44], target=target)
    again = need(question, "flows", ["messageName", "workflowName"], text=question[3:44], target=target)
    planned = build(question, classification(first, again))
    assert planned["error"] is None
    assert [(item["intent"], item["index"], item["missingOutputs"]) for item in planned["requirements"]] == [
        ("flows", 0, [])]
    # 앞 요구 구간을 덮지 않는 더 앞선 요구는 여전히 순서 위반입니다.
    narrow = need(question, "flows", ["messageName", "workflowName"], text=question[3:20], target=target)
    with pytest.raises(ContractError, match="등장 순서"):
        build(question, classification(first, narrow))


def test_identical_repeated_need_is_planned_once_and_unmerged_identical_need_is_rejected():
    # 모델이 요구를 구간까지 똑같이 반복해도 새 원문 요구가 아니므로 앞 요구 하나로 계획합니다(운영 4775f31d .77 재현).
    question = "AI_TEST_EQP 설비의 모델 Flow별 메시지 이름과 ETC_016 설비의 연결 상태를 알려 주세요."
    flows = need(question, "flows", ["messageName"], text="모델 Flow별 메시지", target=explicit(question, "AI_TEST_EQP"))
    connection = need(question, "connection", ["connectionState"], text="연결 상태를",
                      target=explicit(question, "ETC_016"))
    planned = build(question, classification(flows, connection, flows, connection))
    assert planned["error"] is None
    assert [(item["intent"], item["index"], item["inputs"][0]["target"]) for item in planned["requirements"]] == [
        ("flows", 0, "AI_TEST_EQP"), ("connection", 1, "ETC_016")]
    # 원문 요구에 대응하지 않아 합칠 수 없는 같은 요구는 중복으로 거절합니다.
    clarify = need(question, "CLARIFY", [], text="알려 주세요", action="CLARIFY")
    with pytest.raises(ContractError, match="중복 요구"):
        build(question, classification(flows, connection, clarify, clarify))


def test_each_need_takes_the_only_explicit_target_that_modifies_its_term():
    # 한 구절의 `A의 X와 B의 Y`는 요구 구간이 대상을 덮지 않아도 각 용어 앞 꾸밈 구간의 대상으로 계획합니다(운영 4775f31d).
    question = "AI_TEST_EQP 설비의 모델 Flow별 메시지 이름과 ETC_016 설비의 연결 상태를 알려 주세요."
    flows = need(question, "flows", ["messageName"], text="모델 Flow별 메시지", target=explicit(question, "AI_TEST_EQP"))
    connection = need(question, "connection", ["connectionState"], text="연결 상태를",
                      target=explicit(question, "ETC_016"))
    planned = build(question, classification(flows, connection))
    assert [(item["inputs"][0]["target"], item["inputs"][0]["error"]) for item in planned["requirements"]] == [
        ("AI_TEST_EQP", None), ("ETC_016", None)]
    swapped = need(question, "flows", ["messageName"], text="모델 Flow별 메시지", target=explicit(question, "ETC_016"))
    with pytest.raises(ContractError, match="원문 대상"):
        build(question, classification(swapped, connection))
    # 꾸밈 구간에 같은 유형 명시값이 둘이면 대상을 추측하지 않습니다.
    both = "EQP-01과 EQP-02의 연결 상태를 알려 주세요"
    ambiguous = need(both, "connection", ["connectionState"], text="연결 상태를", target=explicit(both, "EQP-01"))
    assert build(both, classification(ambiguous))["requirements"][0]["inputs"][0]["error"] == "RESOURCE_NOT_FOUND"


@pytest.mark.parametrize(("question", "intent", "outputs"), [
    ("AI_TEST_EQP 설비의 모델 Flow별 메시지 이름을 모두 알려 주세요.", "flows", ["messageName"]),
    ("AI_TEST_EQP 설비의 모델 Flow별 워크플로 이름을 모두 알려 주세요.", "flows", ["workflowName"]),
    ("AI_TEST_EQP 설비의 모델 Flow별 메시지 이름과 워크플로 이름을 모두 알려 주세요.", "flows", ["messageName", "workflowName"]),
    ("설비 ETC_001 모델 Flow 목록을 보여 주세요", "flows", ["messageName", "workflowName"]),
    ("ETC_001 설비의 SECS 메시지 정의를 알려 주세요.", "modelDefinition", ["secsMessage"]),
    ("EQP-01 등록 정보 알려줘", "registration", ["ip", "port"]),
    ("EQP-01 등록 IP 알려줘", "registration", ["ip"]),
    # `Flow`와 산출물 용어가 함께 있으면 의도 용어가 없어도 flows 요구입니다(운영 f5ccbab2).
    ("앞서 확인한 Flow들의 메시지 이름과 워크플로 이름을 다시 정리해 주세요.", "flows", ["messageName", "workflowName"]),
])
def test_terms_shared_by_every_output_do_not_select_an_output(question, intent, outputs):
    # 모든 산출물에 공통인 용어는 의도의 주제어이므로, 특정 산출물 용어가 있으면 그 산출물만 기대합니다(운영 3edb7f2b·bca275c9).
    entries = [entry for entry in expectations(question, workflow("tc")) if entry["intent"] == intent]
    assert [entry["outputs"] for entry in entries] == [outputs]


def test_single_need_clause_widens_the_requested_span_to_the_whole_clause():
    question = "알람 이력 화면 사용법을 알려 주세요."
    raw = classification(need(question, "howTo", ["guidance"], text="사용법을", action="HOW_TO"))
    item = build(question, raw)["requirements"][0]
    assert question[item["span"]["start"]:item["span"]["end"]] == "알람 이력 화면 사용법을 알려 주세요"

    compound = "알람 이력 화면 사용법과 레시피 화면 사용법을 알려 주세요."
    parts = ["알람 이력 화면 사용법", "레시피 화면 사용법을"]
    raw = classification(*(need(compound, "howTo", ["guidance"], text=part, action="HOW_TO") for part in parts))
    planned = build(compound, raw)["requirements"]
    assert [compound[item["span"]["start"]:item["span"]["end"]] for item in planned] == parts
