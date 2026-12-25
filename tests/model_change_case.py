"""모델 변경 시험이 함께 쓰는 가짜 TC와 가짜 저장소입니다. 모델·이름·값은 모두 지어낸 것입니다."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid5

from jsonschema import Draft202012Validator

from conftest import TC_TOOLS, workflow
from nori_ai_broker import execution, model_change, runtime, scheduler
from nori_ai_broker.authorization import utc_text
from nori_ai_broker.host import QueryResult, _response, _validate_query
from nori_ai_broker.model_contract import ModelProfile

REGISTRATION = workflow("tc")
RULES = REGISTRATION.model_change
CONTEXT, PROPOSE = RULES.context_tool, RULES.propose_tool
JOB = {"id": UUID("00000000-0000-4000-8000-0000000000c1"), "owner_system": "TC", "worker_id": UUID(int=1), "ownership": 1, "runtime_revision": 1,
       "permission_codes": ["MODEL_READ", "MODEL_WRITE", "EQP_READ"], "revision": "test"}
PROPOSAL = "3f0c1f4e-6d0b-4c57-9f0e-0f5c0b7f9a11"
NODES = {"SOCKET": ("model-parameter", "socket-message", "mes-message", "workflow"), "SECS": ("model-parameter", "secs-message", "mes-message", "workflow"),
         "PLC": ("model-parameter", "mes-message", "workflow")}


def profile(**changed):
    """운영 27B와 같은 크기의 작성 설정입니다."""
    return ModelProfile.model_validate({
        "transport": "vllm-openai", "role": "writing", "endpoint": "qwen", "quality": "validated", "model": "chat-model",
        "tokenizer": "test-tokenizer", "template": "test-template", "timeout_seconds": 180, "input_tokens": 11_264, "output_tokens": 1024,
        "context_tokens": 12_288, "evidence_tokens": 10_500, "template_token_overhead": 128, "prompt": "입력 자료와 요청의 JSON 응답 계약을 따릅니다.",
        "output_schema": {"type": "object", "properties": {"decision": {"type": "string"}}, "required": ["decision"],
                          "additionalProperties": False}} | changed)


def filled(values):
    """원천은 빈 칸을 빼고 줍니다."""
    return {key: filled(value) if isinstance(value, dict) else value for key, value in values.items() if value is not None}


class Tc:
    """두 도구의 계약(contract3.md 4절)대로 답하는 TC입니다. 바꾼 것은 원장에만 남습니다."""

    def __init__(self, comm="SOCKET", state="NONE", rows=None, flows=(), owner=None, name="ASH_MODEL_T01_kim", known=("ASH_MODEL_T01_kim", "ASH_12"), limit=100):
        self.comm, self.state, self.flows, self.owner, self.name, self.known, self.limit = comm, state, flows, owner, name, known, limit
        self.rows = rows if rows is not None else {
            "model-parameter": {"LOAD_WAIT": ("30", "투입 대기"), "RETRY_MAX": ("3", None), "CHAMBER_NO": ("2", None)},
            NODES[comm][1]: {"HB_CHECK": (None, "연결 확인")}, "mes-message": {"LOT_START": (None, None), "LOT_END": (None, "종료 보고")}}
        self.calls, self.proposed, self.warnings, self.status = [], [], [], {}

    def respond(self, tool, arguments):
        if tool in self.status:
            return self.status[tool], []
        if arguments["model"] not in self.known:
            return "DENIED", []
        return self.context(arguments["focus"]) if tool == CONTEXT else self.answer(json.loads(arguments["changes"]))

    def context(self, focus):
        items = [{"ref": "model:1", "values": {"model": {
            "name": self.name, "parent": "ASH_MODEL", "version": "26.07.09.0000", "status": "DEVELOP", "commInterface": self.comm,
            "matchedBy": "MODEL_NAME", "editState": self.state, "editOwner": self.owner, "equipmentCount": 1}}}]
        items += [{"ref": f"model:1:count:{node}", "values": {"count": {"node": node, "rows": len(self.rows.get(node, ()))}}} for node in NODES[self.comm]]
        asked = [name.casefold() for name in focus.split(",")]
        rows = [{"ref": f"model:1:{node}:{index}", "values": {"row": {"node": node, "name": name, "type": None, "value": value, "enabled": None,
                                                                    "description": text}}}
                for node, held in self.rows.items() for index, (name, (value, text)) in enumerate(held.items())]
        rows.sort(key=lambda item: (item["values"]["row"]["name"].casefold() not in asked, item["values"]["row"]["name"]))
        rows += [{"ref": f"model:1:workflow:{index}", "values": {"flow": {
            "workflowName": "WORK", "messageName": name, "eventId": None, "transactionId": None, "actionName": "LOG_ONLY", "workflowFilter": None,
            "actionDataIndex": None}}} for index, name in enumerate(self.flows)]
        room = self.limit - len(items)
        return ("SUCCESS" if len(rows) <= room else "PARTIAL"), items + rows[:room]

    def answer(self, changes):
        problems = []
        for change in changes:
            assert change.keys() == {"op", "node", "name", "workflowName", "type", "like", "cells"}
            assert (change["workflowName"], change["type"], change["like"]) == (None, None, None) and change["node"] in NODES[self.comm]
            assert change["op"] in {"ADD", "SET", "REMOVE"} and (change["op"] != "REMOVE" or change["cells"] == {})
            assert change["cells"].keys() <= set(RULES.kinds[change["node"]].columns)
            held = change["name"] in self.rows.get(change["node"], {})
            if held == (change["op"] == "ADD"):
                problems.append(f"{change['node']}에 '{change['name']}' 이름이 {'이미 있습니다.' if held else '없습니다.'}")
        if problems:
            return "SUCCESS", [{"ref": "proposal:rejected", "values": {"status": "REJECTED", "problems": problems}}]
        self.proposed.append(changes)
        return "SUCCESS", [{"ref": f"proposal:{PROPOSAL}", "values": {
            "status": "CREATED", "proposalId": PROPOSAL, "expiresAt": "2026-12-26T09:00:00Z", "changeCount": len(changes), "problems": [],
            "warnings": self.warnings}}]


class Store:
    """단계 원장입니다. 작업자가 다시 시작해도 남습니다."""

    def __init__(self, tc=None, reply=None, *, config=None, budget=True, output_error=None):
        self.tc, self.reply, self.budget, self.output_error = tc or Tc(), reply, budget, output_error
        self.stages, self.sent, self.live = {}, [], True
        self.config = config or profile()
        self.pool = SimpleNamespace(connection=self.connection)
        self.access = SimpleNamespace(host=lambda _system: SimpleNamespace(tools=TC_TOOLS))

    @asynccontextmanager
    async def connection(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield

    def patch(self, monkeypatch):
        async def current(*_):
            return JOB if self.live else None

        async def stage(_db, _job, name):
            return self.stages.get(name)

        async def save(_db, _job, name, result, **_):
            self.stages[name] = {"state": "CONFIRMED", "input": {}, "result": result}

        async def queue(_store, _job, _worker, _ownership, name, role, data):
            if name in self.stages:
                return self.stages[name]["input"] == data
            assert role == "writing" and name in scheduler.ANSWER_WAITS
            if not self.budget:
                return False
            self.stages[name] = {"state": "PENDING", "input": data, "result": None}
            return True

        async def configured(*_):
            return SimpleNamespace(profiles={"w": self.config}, systems={"TC": SimpleNamespace(routes={"writing": ["w"]})})

        for module, name, function in ((execution, "_current", current), (execution, "_stage", stage), (execution, "_save", save),
                                       (execution, "_execute_call", self.call), (scheduler, "queue_stage", queue), (runtime, "runtime", configured)):
            monkeypatch.setattr(module, name, function)

    async def call(self, _store, job, _registration, requirement, position, request):
        name = f"{execution.CALL_PREFIX}{requirement['index']}/{position}"
        if name in self.stages:
            assert self.stages[name]["input"] == request
            return self.stages[name]["result"]
        tool = request["tool"]
        resource = _validate_query(TC_TOOLS[tool].input_schema, request["arguments"], request["targets"])
        assert len({json.dumps(scope, sort_keys=True) for scope in request["scopes"]}) + 1 <= 256
        self.tc.calls.append((tool, request["arguments"]))
        status, items = self.tc.respond(tool, request["arguments"])
        if status in {"SUCCESS", "PARTIAL", "EMPTY"}:
            envelope = {"version": "1", "systemId": "TC", "jobId": str(job["id"]), "toolId": tool, "status": status, "errorCode": None,
                        "warnings": [], "missingFields": ["itemLimit"] if status == "PARTIAL" else [], "observedAt": utc_text(datetime.now(UTC)),
                        "retentionMeta": {"missingRanges": [], "unverifiedRanges": []},
                        "data": {"items": [{"ref": item["ref"], "values": filled(item["values"]), "text": "자료"} for item in items]}}
            result = _response((200, envelope), SimpleNamespace(system_id="TC", job_id=job["id"]), tool, TC_TOOLS[tool], resource,
                               datetime.now(UTC) + timedelta(minutes=1)).stored()
        else:
            result = QueryResult(status).stored()
        self.stages[name] = {"state": "CONFIRMED", "input": request, "result": result}
        return result

    async def drive(self, _state, _job, name, scopes, documents, sources, data):
        """27B입니다. 실제 설정으로 요청 본문을 만들 수 있고, 답이 보낸 스키마에 맞아야 합니다."""
        if self.stages[name]["state"] != "PENDING":
            return
        assert scopes and not documents and not sources
        _, body, bound = self.config.prepare(data)
        self.sent.append(SimpleNamespace(document=json.loads(data["text"]), body=body, bound=bound))
        if self.output_error:
            self.stages[name] |= {"state": "FAILED", "result": {"error": self.output_error}}
            return
        output = self.reply(json.loads(data["text"])) if callable(self.reply) else self.reply
        Draft202012Validator(body["response_format"]["json_schema"]["schema"]).validate(output)
        self.stages[name] |= {"state": "CONFIRMED", "result": {"structured": output}}


def refused(question, *parts, others=()):
    """분류가 `parts`를 실행 요구(UNSUPPORTED)로, `others`를 다른 의도로 읽은 계획입니다. 말하지 않으면 질문 전체가 실행 요구입니다."""
    needs = []
    for index, (part, intent) in enumerate([(part, "UNSUPPORTED") for part in parts or (() if others else (question,))] + list(others)):
        start = question.index(part)
        error = {"UNSUPPORTED": "UNSUPPORTED", "CLARIFY": "PLAN_INVALID", "OUT_OF_SCOPE": "OUT_OF_SCOPE"}.get(intent)
        special = intent in {"UNSUPPORTED", "CLARIFY", "OUT_OF_SCOPE", "GENERAL_HELP"}
        needs.append({"id": str(uuid5(JOB["id"], str(index))), "index": index, "intent": intent, "span": {"start": start, "end": start + len(part)},
                      "resumeNeedId": None, "inputs": [] if special else [{"target": "ASH_12"}], "outputs": [] if special else ["port"],
                      "missingOutputs": [], "conditions": [], "dependsOn": [], "operation": None, **({"error": error} if special else {})})
    return {"requirements": needs, "presentation": {}, "answer": None, "error": None, "searchRounds": 2}


def output(*changes, action=None, missing=(), others=()):
    """27B의 답입니다. 변경은 (동작, 종류, 이름, {칸: 값})입니다."""
    return {"action": action or ("CHANGE" if not missing else "ASK"), "missing": [dict(zip(("kind", "name", "what"), item, strict=True)) for item in missing],
            "others": list(others), "changes": [{"action": op, "kind": kind, "name": name,
                                                 "values": [{"column": column, "value": value} for column, value in cells.items()]}
                                                for op, kind, name, cells in changes]}


def ask(monkeypatch, question, store, *, planned=None, prior=None, recent=None, job=JOB):
    """질문 하나의 변경 결과입니다. 변경 단계로 가지 않으면 None입니다."""
    store.patch(monkeypatch)
    plan = model_change.planned_changes(planned or refused(question), question, RULES, job["id"], prior, recent)
    if "modelChange" not in plan:
        return None
    return asyncio.run(model_change.propose(store, job, REGISTRATION, plan, {}, store.drive))
