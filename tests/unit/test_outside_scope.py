import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from conftest import TC_TOOLS, classification, explicit, need, target_ref, workflow
from nori_ai_broker import execution
from nori_ai_broker.answers import build_result, chosen_sentences, verify_answer, writing_evidence
from nori_ai_broker.authorization import Scope
from nori_ai_broker.classification import (
    ContractError, classification_limits_valid, classification_schema, classify,
)
from nori_ai_broker.host import QueryResult
from nori_ai_broker.planning import classification_limits, expectations

WEATHER = "이번 주말 서울에 비가 오나요?"  # TC-0901
STOCK = "WM에서 LOT-021의 가용 재고와 보류 재고를 확인해 주세요."  # TC-0951
MES_ORDER = "MES에서 LOT-071의 생산 오더 납기와 현재 대기 공정을 알려 줘."  # TC-1000
CONNECTION = "ETC_083의 마지막 연결 상태"
WEATHER_REQUEST = "서울 날씨도 알려 줘."
MIXED = f"{CONNECTION} 알려주고 {WEATHER_REQUEST}"  # TC-1101


def outside(question, text=None):
    return need(question, "OUT_OF_SCOPE", [], text=text, action="OUT_OF_SCOPE")


def check_schema(question, registration, raw):
    data, _ = classify(question, registration, [], [], lambda _: True)
    document = json.loads(data["text"])
    limits = classification_limits(question, registration, [], [])
    if limits is not None:
        assert classification_limits_valid(limits, document)
    return Draft202012Validator(classification_schema(document, limits)).is_valid(raw)


def plan(store, job, question, registration, raw):
    return asyncio.run(execution.plan_requirements(store, job, registration,
                                                    {"question": question, "blocked": {}, "references": {}}, raw))


@pytest.fixture
def execution_doubles(monkeypatch):
    calls = []

    async def host_call(store, job, registration, requirement, position, request):
        tool, arguments = request["tool"], request["arguments"]
        calls.append((tool, arguments))
        scope = Scope.for_resource(tool, arguments["eqp"], TC_TOOLS[tool], "connection-row", "runtimeState.connectionState")
        return QueryResult("SUCCESS", ({"ref": "connection-row", "values": {"runtimeState": {"connectionState": "ONLINE"}}},),
                           (scope,)).stored()

    async def documents(*args):
        pytest.fail("범위 밖과 연결 조회 요구는 문서 검색에 진입하면 안 됩니다")

    monkeypatch.setattr(execution, "_execute_call", host_call)
    monkeypatch.setattr(execution, "gather_documents", documents)
    store = SimpleNamespace(access=SimpleNamespace(document_sources=lambda _: (SimpleNamespace(tool="document.user"),)))
    created = datetime(2026, 12, 14, tzinfo=UTC)
    job = {"id": uuid4(), "owner_system": "tc", "owner_subject": "reader", "revision": "test", "attempt": 1,
           "ownership": 1, "worker_id": uuid4(), "request_fields": {}, "created_at": created,
           "expires_at": created + timedelta(seconds=60), "delegation": "test", "permission_digest": "test",
           "permission_codes": ["EQP_READ"]}
    return store, job, calls


@pytest.mark.parametrize("question", [WEATHER, STOCK, MES_ORDER, "게임에서 방장이 나간 뒤 서버 연결 상태가 빨간색이면 무슨 뜻인가요?"])
def test_outside_scope_validates_raw_and_calls_no_data_source(question, execution_doubles):
    store, job, calls = execution_doubles
    registration = workflow("tc")
    for text in (question, question[:-1]):
        raw = classification(outside(question, text))
        assert check_schema(question, registration, raw)
        assert not expectations(question, registration)
        prepared = plan(store, job, question, registration, raw)
        requirement, = prepared["requirements"]
        assert requirement["intent"] == requirement["error"] == "OUT_OF_SCOPE"
        assert requirement["inputs"] == []
        collected = asyncio.run(execution.gather_requirements(store, job, registration, prepared, question))
        assert not collected["hasFacts"] and collected["requirements"][0]["clarification"] == []
        result = build_result(collected, [], [])
        assert (result.job_status, result.result_status, result.clarification) == ("SUCCEEDED", "UNSUPPORTED", None)
        assert result.payload["answer"]["text"] == execution.OUT_OF_SCOPE_TEXT
        assert result.payload["answer"]["citations"] == []
        assert [(item["intent"], item["status"]) for item in result.payload["requirements"]] == [("OUT_OF_SCOPE", "UNSUPPORTED")]
        assert calls == []


@pytest.mark.parametrize("question, outside_text", [
    (MIXED, WEATHER_REQUEST),
    (f"{WEATHER_REQUEST} {CONNECTION} 알려 줘.", WEATHER_REQUEST),
    (f"{CONNECTION}와 {WEATHER_REQUEST}", WEATHER_REQUEST),
    (f"서울 날씨와 {CONNECTION}를 알려 줘.", "서울 날씨"),
    (f"서울 날씨를 알려주고 {CONNECTION}도 알려 줘.", "서울 날씨를 알려주고"),
    (f"WM에서 재고 조회하고 {CONNECTION}도 알려 줘.", "WM에서 재고 조회하고"),
])
def test_only_registered_need_calls_host_and_verified_answer_keeps_scope_notice(question, outside_text, execution_doubles):
    store, job, calls = execution_doubles
    registration = workflow("tc")
    read = need(question, "connection", ["connectionState"], text=CONNECTION, target=explicit(question, "ETC_083"))
    raw = classification(*sorted([read, outside(question, outside_text)], key=lambda item: item["span"]["start"]))
    assert check_schema(question, registration, raw)
    prepared = plan(store, job, question, registration, raw)
    assert [item["intent"] for item in prepared["requirements"]] == [item["intent"] for item in raw["needs"]]
    collected = asyncio.run(execution.gather_requirements(store, job, registration, prepared, question))
    assert calls == [("tc.eqp.getConnectionState", {"eqp": "ETC_083"})]
    evidence = writing_evidence(job, collected)
    verified, errors = verify_answer(chosen_sentences({"choices": [1]}, evidence), evidence)
    assert errors == [] and len(verified) == 1
    result = build_result(collected, evidence, verified)
    assert (result.job_status, result.result_status, result.clarification) == ("PARTIAL", "PARTIAL", None)
    answer = result.payload["answer"]
    assert "ETC_083" in answer["text"] and "연결됨" in answer["text"] and "[1]" in answer["text"]
    assert answer["text"].endswith(execution.OUT_OF_SCOPE_TEXT)
    assert answer["citations"][0]["location"]["toolId"] == "tc.eqp.getConnectionState"
    assert {item["intent"]: item["status"] for item in result.payload["requirements"]} == {
        "connection": "SUCCESS", "OUT_OF_SCOPE": "UNSUPPORTED",
    }


def test_outside_scope_neither_relabels_tc_nor_uses_references(execution_doubles):
    store, job, _ = execution_doubles
    registration = workflow("tc")
    for bad in (outside(MIXED), outside(MIXED, CONNECTION), outside(MIXED, "알려 줘")):
        with pytest.raises(ContractError):
            plan(store, job, MIXED, registration, classification(bad))
    for injected in ({"target": target_ref("r1")}, {"periodRef": {"kind": "REQUEST", "ref": "t1"}},
                     {"resumeNeedId": "old"}, {"outputs": ["connectionState"]}, {"dependsOn": [0]}):
        raw = classification(outside(WEATHER) | injected)
        assert not check_schema(WEATHER, registration, raw)
        with pytest.raises(ContractError):
            plan(store, job, WEATHER, registration, raw)
    only_weather = plan(store, job, MIXED, registration, classification(outside(MIXED, WEATHER_REQUEST)))
    assert [(item["intent"], item["error"]) for item in only_weather["requirements"]] == [
        ("OUT_OF_SCOPE", "OUT_OF_SCOPE"), ("connection", "PLAN_INVALID"),
    ]
    falsely_registered = need(STOCK, "operational", ["lotStatus"], target=explicit(STOCK, "LOT-021"))
    assert not check_schema(STOCK, registration, classification(falsely_registered))
    with pytest.raises(ContractError):
        plan(store, job, STOCK, registration, classification(falsely_registered))


@pytest.mark.parametrize("question", [MIXED, f"{WEATHER_REQUEST} {CONNECTION}를 알려 줘."])
def test_confirmed_mixed_scope_requires_both_sides_in_the_spoken_order(question, execution_doubles):
    store, job, calls = execution_doubles
    registration = workflow("tc")
    read = need(question, "connection", ["connectionState"], text=CONNECTION, target=explicit(question, "ETC_083"))
    weather = outside(question, WEATHER_REQUEST)
    ordered = sorted([read, weather], key=lambda item: item["span"]["start"])
    assert check_schema(question, registration, classification(*ordered))
    assert not check_schema(question, registration, classification(*reversed(ordered)))
    assert not check_schema(question, registration, classification(read))
    assert not check_schema(question, registration, classification(weather))
    clarify = need(question, "CLARIFY", [], text=WEATHER_REQUEST, action="CLARIFY")
    assert not check_schema(question, registration, classification(*sorted([read, clarify], key=lambda item: item["span"]["start"])))
    assert not check_schema(question, registration, classification(*ordered, weather))

    # 저장된 분류나 이전 클라이언트가 외부 요구를 누락한 경우에도 확인된 업무 조회를 계속합니다.
    prepared = plan(store, job, question, registration, classification(read))
    assert [item["intent"] for item in prepared["requirements"]] == [item["intent"] for item in ordered]
    collected = asyncio.run(execution.gather_requirements(store, job, registration, prepared, question))
    assert calls == [("tc.eqp.getConnectionState", {"eqp": "ETC_083"})]
    evidence = writing_evidence(job, collected)
    verified, errors = verify_answer(chosen_sentences({"choices": [1]}, evidence), evidence)
    assert not errors
    output = build_result(collected, evidence, verified)
    assert (output.job_status, output.result_status) == ("PARTIAL", "PARTIAL")
    assert output.payload["answer"]["text"].endswith(execution.OUT_OF_SCOPE_TEXT)


def test_unclear_and_multi_read_mixed_clauses_keep_unfixed_slots():
    registration = workflow("tc")
    for question in (
        f"{CONNECTION} 알려주고 그건 어때요?",
        f"연결 상태 알려주고 {WEATHER_REQUEST}",
        f"{CONNECTION}와 ETC_078의 등록 IP를 알려 주세요. {WEATHER_REQUEST}",
    ):
        limits = classification_limits(question, registration, [], [])
        assert not limits or "requiredMixedScope" not in limits


def test_scope_split_preserves_real_tc_clause_and_controls(execution_doubles):
    store, job, _ = execution_doubles
    registration = workflow("tc")
    for question, intent, action, outputs, target, error in [
        ("ETC_083의 마지막 연결 상태 결과 알려 주세요.", "connection", "READ", ["connectionState"], "ETC_083", None),
        ("ETC_083 모델에 어떤 MES 메시지가 정의되어 있나요?", "modelDefinition", "READ", ["mesMessage"], "ETC_083", None),
        ("안녕하세요.", "GENERAL_HELP", "HELP", [], None, None),
        ("EQP-01에 시작 명령을 바로 전송해 주세요.", "UNSUPPORTED", "WRITE", [], None, "UNSUPPORTED"),
        ("그거 좀요.", "CLARIFY", "CLARIFY", [], None, "PLAN_INVALID"),
    ]:
        raw = classification(need(question, intent, outputs, action=action, target=explicit(question, target) if target else None))
        assert check_schema(question, registration, raw)
        assert plan(store, job, question, registration, raw)["requirements"][0].get("error") == error
    normal = "ETC_083의 연결 상태 결과 알려 주세요."
    assert not check_schema(normal, registration, classification(outside(normal, "알려 주세요.")))
    with pytest.raises(ContractError):
        plan(store, job, normal, registration, classification(outside(normal, "알려 주세요.")))

    doc_topic = "TC의 권한 코드"
    question = f"{doc_topic}와 {WEATHER_REQUEST}"
    raw = classification(need(question, "explain", ["guidance"], text=doc_topic, action="EXPLAIN"),
                         outside(question, WEATHER_REQUEST))
    assert check_schema(question, registration, raw)
    prepared = plan(store, job, question, registration, raw)
    doc_span = prepared["requirements"][0]["span"]
    assert WEATHER_REQUEST not in question[doc_span["start"]:doc_span["end"]]
    with pytest.raises(ContractError):
        plan(store, job, question, registration, classification(
            raw["needs"][0] | {"span": {"start": 0, "end": len(question)}}, raw["needs"][1]))
