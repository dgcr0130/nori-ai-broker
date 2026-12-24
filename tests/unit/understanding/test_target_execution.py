"""기본 대상의 출처를 원장까지 남기는지, 종류가 섞인 결과를 어떻게 판정하는지 확인합니다."""

import asyncio
from types import SimpleNamespace
from uuid import UUID

import pytest
from classified import graph, row
from wide import TOOLS, load, raw

from nori_ai_broker import execution
from nori_ai_broker.authorization import Scope
from nori_ai_broker.host import QueryResult
from nori_ai_broker.registration import WorkflowRegistration
from nori_ai_broker.understanding.convert import to_plan


JOB = {"id": UUID(int=7), "revision": "rev"}


def result(tool: str, resource: str, rows: list[dict[str, str]], status: str = "SUCCESS", **extra: object) -> QueryResult:
    items = tuple({"ref": f"row:{index}", "values": values} for index, values in enumerate(rows))
    scopes = tuple(Scope.for_resource(tool, resource, TOOLS[tool], item["ref"], name) for item in items for name in item["values"])
    return QueryResult(status, items, scopes, **extra)


def execute(monkeypatch: pytest.MonkeyPatch, registration: WorkflowRegistration, question: str, intent: str,
            answer: QueryResult, *subjects: str) -> tuple[dict, list[dict]]:
    planned = to_plan(graph(question, registration, row(question, intent, *subjects)), registration, {}, {}, {}, JOB["id"], {})
    item, = planned["requirements"]
    for values in item["inputs"]:
        values.update(refScopes=[], refDocuments=[])
    sent: list[dict] = []

    async def call(_store, _job, _registration, _item, _position, request):
        sent.append(request)
        return answer.stored()

    monkeypatch.setattr(execution, "_execute_call", call)
    return asyncio.run(execution._execute_need(None, JOB, registration, item, {}, question)), sent


def test_default_target_is_sent_and_recorded_like_any_other(monkeypatch: pytest.MonkeyPatch) -> None:
    need, (request,) = execute(monkeypatch, load(raw()), "격리 사유 보여 줘", "quarantine",
                               result("wide.quarantine", "ALL", [{"reasonCode": "POISON"}]))
    assert request["arguments"] == {"scope": "ALL"} and request["targets"] == [{"type": "EQP", "ref": "ALL"}]
    assert request["targetSource"] == need["inputs"][0]["targetSource"] == "DEFAULT"
    assert need["error"] is None and need["facts"]["reason"]["target"] == "ALL"


def test_named_target_is_sent_by_its_registered_name(monkeypatch: pytest.MonkeyPatch) -> None:
    need, (request,) = execute(monkeypatch, load(raw()), "게이트웨이 실행 로그 보여 줘", "serviceLogs",
                               result("wide.serviceLogs", "tc-gateway", [{"eventCode": "E1"}]), "tc-gateway")
    assert request["arguments"] == {"service": "tc-gateway"} and request["targets"] == [{"type": "SERVICE", "ref": "tc-gateway"}]
    assert "targetSource" not in request and "targetSource" not in need["inputs"][0]
    assert need["facts"]["event"]["target"] == "tc-gateway"


def test_denied_default_target_stays_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    need, _ = execute(monkeypatch, load(raw()), "격리 사유 보여 줘", "quarantine", QueryResult("DENIED"))
    assert (need["error"], need["facts"], need["clarification"]) == ("DENIED", {}, [])


SOCKET = "ETC_004의 SOCKET 메시지를 보여 줘"
MIXED = [{"socketName": "START"}, {"secsName": "S1F1"}, {"socketName": "STOP"}, {"mesName": "TRACK_IN"}]


def model(mixed: bool) -> WorkflowRegistration:
    value = raw()
    value["intents"]["model"]["mixedRows"] = mixed
    return load(value)


@pytest.mark.parametrize("mixed", [True, False])
def test_rows_of_other_kinds_do_not_make_the_fact_partial(monkeypatch: pytest.MonkeyPatch, mixed: bool) -> None:
    need, _ = execute(monkeypatch, model(mixed), SOCKET, "model", result("wide.model", "ETC_004", MIXED), "ETC_004")
    fact = need["facts"]["socket"]
    assert [value["value"] for value in fact["values"]] == ["START", "STOP"]
    assert fact["complete"] is mixed and need["error"] is None


@pytest.mark.parametrize("extra", [
    {"status": "PARTIAL", "missing_fields": ("socketName",)}, {"warnings": ("RETENTION_UNVERIFIED",)},
    {"status": "PARTIAL", "retention": {"missingRanges": [{"from": "a", "to": "b"}], "unverifiedRanges": []}},
])
def test_incomplete_result_stays_partial(monkeypatch: pytest.MonkeyPatch, extra: dict[str, object]) -> None:
    need, _ = execute(monkeypatch, model(True), SOCKET, "model", result("wide.model", "ETC_004", MIXED, **extra), "ETC_004")
    assert not need["facts"]["socket"]["complete"]
    need, _ = execute(monkeypatch, model(True), SOCKET, "model", result("wide.model", "ETC_004", MIXED[1:2], **extra), "ETC_004")
    assert need["facts"] == {} and need["error"] == "PARTIAL"


@pytest.mark.parametrize(("mixed", "error", "status"), [(True, None, "EMPTY"), (False, "PARTIAL", "PARTIAL")])
def test_no_row_of_the_kind_is_a_confirmed_absence(monkeypatch: pytest.MonkeyPatch, mixed: bool, error: str | None,
                                                   status: str) -> None:
    need, _ = execute(monkeypatch, model(mixed), SOCKET, "model", result("wide.model", "ETC_004", MIXED[1:2]), "ETC_004")
    assert need["facts"] == {} and need["error"] == error
    outcome = execution.public_outcome({"error": None, "requirements": [need], "hasFacts": False})
    assert outcome.result_status == status


@pytest.mark.parametrize(("source", "kinds"), [({}, ["target"]), ({"targetSource": "DEFAULT"}, [])])
def test_next_question_cannot_point_at_an_unspoken_default(source: dict[str, str], kinds: list[str]) -> None:
    scope = Scope.for_resource("wide.quarantine", "ALL", TOOLS["wide.quarantine"], "row:0", "reasonCode")
    operand = {"status": "SUCCESS", "target": "ALL", "period": None} | source
    record = {"id": "n1", "intent": "quarantine", "revision": "rev", "scopes": [scope.stored()], "facts": {"reason": {}},
              "error": None, "clarification": [], "inputs": [operand], "requested": ["reason"]}
    history = [{"id": UUID(int=1), "revision": "rev", "status": "SUCCEEDED", "position": 1, "snapshot": None, "question": "질문",
                "answer": "답", "result": {"status": "SUCCESS"}, "result_dependencies": {"hostScopes": [scope.stored()]},
                "gathered": {"requirements": [record], "error": None, "hasFacts": True},
                "plan": {"requirements": [{"id": "n1", "intent": "quarantine", "error": None}], "error": None}}]
    job = {"revision": "rev", "permission_codes": ["DLQ_READ"]}
    turns = asyncio.run(execution._prompt_history(SimpleNamespace(), job, load(raw()), history, {scope: "ALLOW"}))
    turn, = turns
    assert [item["tag"] for item in turn["references"]] == kinds and turn["answer"] == "답"
