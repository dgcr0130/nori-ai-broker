"""이어서 조사하는 시험에 쓰는 가짜 등록과 가짜 호스트입니다. 업무가 다른 이름을 써서 등록 형식만으로 도는지 봅니다."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid5

from nori_ai_broker import execution
from nori_ai_broker.answers import answer_draft, build_result
from nori_ai_broker.authorization import Scope
from nori_ai_broker.host import QueryResult
from nori_ai_broker.registration import HostRegistration, ToolContract, _workflow

JOB = {"id": UUID(int=11), "revision": "rev"}
FROM, TO = "2026-12-01T00:00:00Z", "2026-12-01T01:00:00Z"
PERIOD = ",from:instant,to:instant"
TOOLS = {
    "lab.talk": ToolContract(f"box:string{PERIOD}", "name:string,at:instant,code:string,trace:string", frozenset({"READ"})),
    "lab.logs": ToolContract(f"box:string{PERIOD}", "service:string,level:string,event:string,fault:string,text:string,at:instant,trace:string,"
                             "total.count:integer,total.firstAt:instant,total.lastAt:instant", frozenset({"READ"})),
    "lab.trace": ToolContract("trace:string", "service:string,step:string,status:string,error:string,at:instant", frozenset({"READ"})),
    "lab.code": ToolContract("symbol:string", "repository:string,path:string,line:integer,body:string", frozenset({"READ"})),
    "lab.deploys": ToolContract(f"scope:string{PERIOD}", "name:string,status:string,at:instant", frozenset({"READ"})),
}
FRAME = r"\bat (com\.nori\.[A-Za-z0-9_.$]+)\("


def trace(number):
    return f"{number:016x}"


def output(path, label, kind="string", unit=None, display=None):
    return {"path": path, "kind": kind, "unit": unit or kind, "cardinality": "multiple", "selectors": [], "evidence": "row",
            "description": label, "matches": [], **({"displayValues": display} if display else {})}


def follow_ups():
    return [
        {"id": "logs", "tool": "lab.logs", "source": "lab.logs", "resourceArgument": "box", "description": "서버 로그", "limit": 1,
         "input": [{"value": "target"}], "window": {"mode": "request"}, "problem": {"level": ["ERROR"], "fault": []},
         "summary": {"count": "total.count", "first": "total.firstAt", "last": "total.lastAt"},
         "outputs": {"service": output("service", "서비스"), "loggedAt": output("at", "기록 시각", "instant"),
                     "level": output("level", "수준", display={"ERROR": "오류", "INFO": "정보"}), "event": output("event", "이벤트 코드"),
                     "fault": output("fault", "예외"), "text": output("text", "로그 본문"), "traceId": output("trace", "추적 ID")}},
        {"id": "trace", "tool": "lab.trace", "source": "lab.trace", "resourceArgument": "trace", "description": "처리 추적", "limit": 2,
         "input": [{"step": "logs", "output": "traceId", "pattern": "^([0-9a-f]{16})$"}], "problem": {"status": ["ERROR"], "error": []},
         "outputs": {"service": output("service", "서비스"), "startedAt": output("at", "시작 시각", "instant"), "step": output("step", "처리 구간"),
                     "status": output("status", "결과", display={"ERROR": "오류", "OK": "정상"}), "error": output("error", "오류 내용")}},
        {"id": "code", "tool": "lab.code", "source": "lab.code", "resourceArgument": "symbol", "description": "관련 코드", "limit": 2,
         "input": [{"step": "logs", "output": "text", "pattern": FRAME}, {"step": "logs", "output": "event"}],
         "outputs": {"repository": output("repository", "저장소"), "path": output("path", "파일"),
                     "line": output("line", "줄 번호", "integer", "줄"), "body": output("body", "코드")}},
        {"id": "deploys", "tool": "lab.deploys", "source": "lab.deploys", "resourceArgument": "scope", "description": "배포", "limit": 1,
         "input": [{"value": "target"}], "window": {"mode": "request", "beforeMinutes": 1440},
         "outputs": {"name": output("name", "배포 이름"), "at": output("at", "배포 시각", "instant"),
                     "status": output("status", "배포 상태", display={"DONE": "완료", "FAILED": "실패"})}},
    ]


def intent(action, description, word, tool, argument, outputs, **extra):
    return {"action": action, "description": description, "matches": [word], "targetType": "BOX", "periodRequired": True, "fields": ["target", "period"],
            "operations": [], "tool": tool, "document": None, "source": tool, "resourceArgument": argument, "maxMinutes": 44640, "maxOffset": 1440,
            "outputs": outputs, **extra}


def raw(steps=None, *, tools=12, per_tool=8, comparison="parallel", **extra):
    talk = {"names": output("name", "통신 기록")}
    steps = follow_ups() if steps is None else steps
    return {"timezone": "Asia/Seoul", "limits": {"needs": 4, "tools": tools, "perTool": per_tool, "supplements": 0, "searchRounds": 0},
            "comparison": comparison, "identifiers": {"BOX": {"explicit": r"B-\d+", "reference": r"\S{1,64}"}}, "contrasts": {"enabled": False, "pairs": []},
            "intents": {"probe": intent("INVESTIGATE", "장애를 조사합니다.", "장애", "lab.talk", "box", talk, **({"followUps": steps} if steps else {}), **extra),
                        "talks": intent("READ", "통신 기록을 읽습니다.", "통신", "lab.talk", "box", talk),
                        "history": intent("READ", "배포 이력을 읽습니다.", "배포", "lab.deploys", "scope", {"name": output("name", "배포 이름")})}}


def load(value=None):
    return _workflow(json.dumps(value or raw(), ensure_ascii=False).encode(), HostRegistration("", "", "", "", "", 8, "", TOOLS))[0]


def reply(tool, resource, items=(), status=None, *, total=None, **extra):
    """값이 None인 필드는 호스트가 보내지 않습니다."""
    found = [{"ref": f"row:{index}", "values": {name: value for name, value in item.items() if value is not None}} for index, item in enumerate(items)]
    paths = [(item["ref"], name) for item in found for name in item["values"]]
    if total is not None:
        found.append({"ref": "summary", "values": {"total": {"count": total, "firstAt": FROM, "lastAt": TO}}})
        paths += [("summary", f"total.{name}") for name in ("count", "firstAt", "lastAt")]
    scopes = [Scope.for_resource(tool, resource, TOOLS[tool], ref, path) for ref, path in paths] or [Scope.for_resource(tool, resource, TOOLS[tool])]
    return QueryResult(status or ("SUCCESS" if found else "EMPTY"), tuple(found), tuple(scopes) if status not in {"DENIED", "TIMEOUT"} else (), **extra)


STACK = ("java.lang.IllegalStateException: 연결 풀이 비었습니다\n\tat com.nori.lab.Pool.take(Pool.java:42)\n\tat com.nori.lab.Sender.send(Sender.java:9)\n"
         "Caused by: java.net.SocketTimeoutException: 응답이 없습니다")
BODY = "\n".join(f"line{number}();" for number in range(30, 60))
TALK = [{"name": "HELLO", "at": "2026-12-01T00:10:00Z"}]
LOGS = [
    {"service": "lab-gate", "level": "INFO", "event": "STARTED", "text": "정상 시작", "at": "2026-12-01T00:50:00Z", "trace": trace(9)},
    {"service": "lab-gate", "level": "ERROR", "event": "POOL_EMPTY", "fault": "IllegalStateException", "text": STACK, "at": "2026-12-01T00:30:00Z", "trace": trace(1)},
    {"service": "lab-gate", "level": "ERROR", "event": "POOL_EMPTY", "fault": "IllegalStateException", "text": STACK, "at": "2026-12-01T00:20:00Z", "trace": trace(2)},
]
SPANS = [{"service": "lab-gate", "step": "보내기", "status": "ERROR", "error": "응답이 없습니다", "at": "2026-12-01T00:30:00Z"},
         {"service": "lab-gate", "step": "받기", "status": "OK", "at": "2026-12-01T00:29:00Z"}]
CODE = [{"repository": "lab-gate", "path": "src/com/nori/lab/Pool.java", "line": 30, "body": BODY}]
DEPLOYS = [{"name": "R-2", "status": "DONE", "at": "2026-11-30T20:00:00Z"}, {"name": "R-1", "status": "DONE", "at": "2026-11-30T10:00:00Z"}]


class Host:
    """도구와 첫 인자로 응답을 고르고, 조회 자리와 확정된 결과를 원장처럼 기억하는 가짜 호스트입니다."""

    def __init__(self, rules, **answers):
        self.rules, self.answers = rules, {"lab.talk": TALK, "lab.logs": LOGS, "lab.trace": SPANS, "lab.code": CODE, "lab.deploys": DEPLOYS} | {
            f"lab.{name}": value for name, value in answers.items()}
        self.held, self.done, self.sent, self.refusals, self.stop_after = {}, {}, [], {}, None

    async def reserve(self, _store, _job, rules, requirement, position, request, waiting):
        place = f"{execution.CALL_PREFIX}{requirement['index']}/{position}"
        if place in self.held:
            return None
        tools = [*self.held.values(), *(tool for stage, tool in waiting if stage not in self.held)]
        if reason := self.refusals.get(request["tool"]):
            return reason
        if len(tools) >= rules.max_tools or tools.count(request["tool"]) >= rules.max_per_tool:
            return "CALL_LIMIT"
        self.held[place] = request["tool"]
        return None

    async def call(self, _store, _job, _rules, requirement, position, request):
        place = f"{execution.CALL_PREFIX}{requirement['index']}/{position}"
        self.held.setdefault(place, request["tool"])
        if place in self.done:
            before, result = self.done[place]
            assert before == request
            return result
        if self.stop_after is not None and len(self.sent) >= self.stop_after:
            raise ConnectionError("작업자가 멈췄습니다")
        found = self.answers[request["tool"]]
        resource = next(iter(request["arguments"].values()))
        found = found.get(resource, []) if isinstance(found, dict) else found
        result = (found if isinstance(found, QueryResult) else reply(request["tool"], resource, found)).stored()
        self.sent.append((request["tool"], resource, request["period"]))
        self.done[place] = (request, result)
        return result


def need_item(rules, *, index=1, target="B-1", intent="probe", others=()):
    item = {"id": str(uuid5(JOB["id"], str(index))), "index": index, "intent": intent, "outputs": ["names"], "missingOutputs": [], "dependsOn": [], "operation": None,
            "planTargets": [target], "error": None,
            "inputs": [{"target": target, "period": [FROM, TO], "output": None, "error": None, "refScopes": [], "refDocuments": [], "role": None}]}
    return item | {"requirements": [item, *others]}


def investigate(monkeypatch, host, item=None, completed=None):
    monkeypatch.setattr(execution, "_execute_call", host.call)
    monkeypatch.setattr(execution, "_reserve_call", host.reserve)
    return asyncio.run(execution._execute_need(None, JOB, host.rules, item or need_item(host.rules), completed or {}, "B-1 장애 원인을 조사해 줘"))


def recheck(monkeypatch, need, denied):
    """`denied`가 고른 범위의 권한이 사라진 뒤 다시 본 결과입니다."""
    async def decide(*_, scopes, **__):
        return {scope: "DENY" if denied(scope) else "ALLOW" for scope in scopes}

    monkeypatch.setattr(execution, "decide_scopes", decide)
    monkeypatch.setattr(execution.ExecutionIdentity, "from_job", classmethod(lambda *_: SimpleNamespace(permissions=frozenset(), deadline=None)))
    gathered = {"error": None, "requirements": [need], "hasFacts": True}
    current, = asyncio.run(execution._current_results(SimpleNamespace(access=None), JOB, gathered))["requirements"]
    return current


def with_guide(rules):
    """문서를 묻는 의도(`guide`)를 더한 등록입니다."""
    return replace(rules, intents={**rules.intents, "guide": SimpleNamespace(outputs={}, target_type=None, document=True, mixed_rows=False, companions=())})


def answer(rules, *needs, question="B-1 장애 원인을 조사해 줘"):
    needs = [need | {"investigation": True} for need in needs]
    gathered = {"error": None, "requirements": needs, "hasFacts": any(need["facts"] for need in needs)}
    draft = answer_draft(JOB, gathered, rules, question)
    return draft, build_result(gathered, draft, [])


def status(need):
    return {entry["id"]: entry["status"] for entry in need["steps"]}
