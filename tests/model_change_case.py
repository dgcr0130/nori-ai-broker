"""모델 변경 시험이 함께 쓰는 가짜 TC와 가짜 저장소입니다. 모델·이름·값은 모두 지어낸 것입니다."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid5

from jsonschema import Draft202012Validator

from conftest import TC_TOOLS, workflow
from nori_ai_broker import execution, model_change, model_change_request, runtime, scheduler
from nori_ai_broker.authorization import utc_text
from nori_ai_broker.host import QueryResult, _response, _validate_query
from nori_ai_broker.model_contract import ModelProfile

REGISTRATION = workflow("tc")
RULES = REGISTRATION.model_change
CONTEXT, PROPOSE, PROPOSE_NEW = RULES.context_tool, RULES.propose_tool, RULES.new_tool
JOB = {"id": UUID("00000000-0000-4000-8000-0000000000c1"), "owner_system": "TC", "worker_id": UUID(int=1), "ownership": 1, "runtime_revision": 1,
       "permission_codes": ["MODEL_READ", "MODEL_WRITE", "EQP_READ"], "revision": "test"}
PROPOSAL = "3f0c1f4e-6d0b-4c57-9f0e-0f5c0b7f9a11"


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


# ---------------------------------------------------------------- 가짜 모델

@dataclass(frozen=True)
class Made:
    """모델의 행 하나입니다. 칸은 변경안에 적는 이름과 글자입니다."""

    node: str
    name: str
    cells: dict = field(default_factory=dict)
    owner: str | None = None
    type: str | None = None

    @property
    def key(self):
        return self.node, self.owner, self.type, self.name


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def flow(name, action, *, owner="WORK", when=None, fields=None, template=None, dcop=(), **cells):
    index = ({"mdfTemplateName": template} if template else {}) | {"fields": fields or {}} if fields or template else None
    return Made("workflow", name, {"actionName": action, "workflowFilter": compact(when) if when else None, "actionDataIndex": compact(index) if index else None,
                                   "dcopItems": compact(sorted(dcop)) if dcop else None} | cells, owner)


def when(path, comparison, expected, source="data", **more):
    return {"from": source, "path": path, "comparison": comparison, "expected": expected} | more


def mdf(name, target, fields, template=None, output=None):
    rows = [{"name": field_name, "var": variable, "required": required} for field_name, variable, required in fields]
    return Made("mdf", name, {"target": target, "output": output or ("RAW_MESSAGE" if target == "EQP" else "KAFKA"), "template": template, "fields": compact(rows) if rows else None})


def _many(node, *names, **cells):
    return [Made(node, name, {"description": cells.get(name)}) for name in names]


MODELS = {
    "SOCKET": [
        Made("model-parameter", "LOAD_WAIT", {"value": "30", "description": "투입 대기"}), Made("model-parameter", "RETRY_MAX", {"value": "3", "description": None}),
        Made("model-parameter", "CHAMBER_NO", {"value": "2", "description": None}), Made("model-parameter", "REPLY_WAIT", {"value": "4000", "description": "응답 대기(ms)"}),
        *_many("socket-message", "HB_CHECK", "JOB_START", "TRAY_IN", "TRAY_OUT", "STATE_REP", HB_CHECK="연결 확인", TRAY_IN="트레이 투입"),
        *_many("mes-message", "LOT_START", "LOT_END", LOT_END="종료 보고"),
        flow("JOB_START", "REPORT_START", when={"and": [when("jobType", "equals", "MASS"), when("sheetCount", "greater_than", 0)]}, template="START_MES",
             fields={"jobId": "jobId", "recipe": {"from": "data", "path": "recipeName", "transforms": ["trim"]}, "tool": {"from": "metadata", "path": "toolId"}}, dcop=["OVEN_TEMP"]),
        flow("TRAY_IN", "READ_TRAY", when={"or": [{"and": [when("slotNo", "equals", "S1"), when("trayType", "equals", "A")]}, when("manualYn", "equals", "Y")]}, fields={"trayId": "trayId"}),
        flow("TRAY_OUT", "FREE_SLOT", when={"and": [when("slotNo", "in", ["S1", "S2", "S3"])]}),
        flow("STATE_REP", "SAVE_STATE", when={"and": [when("eventName", "equals", "CHANGED", "metadata")]}, fields={"state": "state"}),
        flow("STATE_REP", "WATCH_STATE", owner="ALERT"),
        mdf("START_MES", "MES", [("jobId", "jobId", True), ("recipe", "recipe", False)]),
        mdf("REPLY_EQP", "EQP", [("JOBID", "jobId", True), ("ACK", "ackCode", False)], "CMD=REPLY\nJOBID={JOBID}\nACK={ACK}"),
        Made("dcop-itemes", "OVEN_TEMP", {"variableId": "ovenTemp", "collectionRule": "AVERAGE", "calculationRule": None, "orderRule": "1"}),
        Made("dcop-itemes", "GAS_RATE", {"variableId": "gasRate", "collectionRule": "LAST", "calculationRule": "toint", "orderRule": "2"})],
    "SECS": [
        Made("model-parameter", "DEVICE_NO", {"value": "0", "description": None}), *_many("secs-message", "S1F1", "S6F11", S6F11="이벤트 보고"), *_many("mes-message", "LOT_START", "LOT_END"),
        Made("variableides", "1101", {"description": "오븐 온도"}, type="SVID"), Made("variableides", "1102", {"description": "압력"}, type="SVID"),
        Made("variableides", "1102", {"description": "압력 상한"}, type="ECID"), Made("variableides", "2101", {"description": None}, type="DVID"),
        Made("reportides", "10", {"variableId": "1101, 1102", "enabled": "true", "description": "공정"}), Made("reportides", "20", {"variableId": "2101", "enabled": "false", "description": None}),
        Made("eventides", "7001", {"reportId": "10", "enabled": "true", "description": "시작"}), Made("eventides", "7002", {"reportId": "10,20", "enabled": "false", "description": None}),
        flow("S6F11", "COLLECT", owner="EVENT", fields={"lot": "lotId"}, eventId="7001", transactionId=None),
        mdf("EVENT_MES", "MES", [("lot", "lot", True)]),
        Made("dcop-itemes", "TEMP_AVG", {"eventId": "7001", "variableId": "1101", "collectionRule": "AVERAGE", "calculationRule": None, "orderRule": "1"})],
    "PLC": [
        Made("model-parameter", "SCAN_BASE", {"value": "100", "description": None}), *_many("mes-message", "COUNT_REP"), mdf("COUNT_MES", "MES", [("qty", "qty", True)]),
        Made("plc-group", "BATH_STATUS", {"area": "HOLDING_REGISTER", "startAddress": "100", "readCount": "20", "pollPeriodMs": "1000", "addressQualifier": None, "description": "도금조"}),
        Made("plc-register", "bathTemp", {"wordOffset": "0", "dataType": "INT16", "scale": "0.1", "description": "온도"}, "BATH_STATUS"),
        Made("plc-register", "runFlag", {"wordOffset": "3", "dataType": "BOOL", "bitIndex": "0"}, "BATH_STATUS"),
        Made("dcop-itemes", "BATH_AVG", {"eventId": None, "variableId": "bathTemp", "collectionRule": "AVERAGE", "calculationRule": None, "orderRule": "1"})]}
_NAMED = {"workflow": ("flow", "messageName", "workflowName"), "dcop-itemes": ("dcop", "name", None), "mdf": ("mdf", "name", None), "plc-group": ("plcGroup", "name", None),
          "plc-register": ("plcRegister", "name", "groupName")}
_INTEGERS = {"orderRule", "startAddress", "readCount", "pollPeriodMs", "wordOffset", "length", "bitIndex", "byteIndex"}
_VALUE = {"model-parameter": "value", "reportides": "variableId", "eventides": "reportId"}


def item_of(row: Made, index: int) -> dict:
    """행 하나를 `tc.model.changeContext`의 항목으로 적습니다."""
    if row.node in _NAMED:
        group, name, owner = _NAMED[row.node]
        cells = {column: json.loads(value) if value and column == "dcopItems" else int(value) if value and column in _INTEGERS else value == "true" if value and column == "bcdSigned"
                 else [] if column == "dcopItems" else value for column, value in row.cells.items()}
        values = {group: {name: row.name} | ({owner: row.owner} if owner else {}) | cells}
    else:
        enabled = row.cells.get("enabled")
        values = {"row": {"node": row.node, "name": row.name, "type": row.type, "value": row.cells.get(_VALUE.get(row.node)), "enabled": enabled and enabled == "true",
                          "description": row.cells.get("description")}}
    return {"ref": f"model:1:{row.node}:{index}", "values": values}


def row_of(values: dict) -> Made | None:
    """항목 하나를 행으로 읽습니다. 행이 아니면 None입니다."""
    if "row" in values:
        row = values["row"]
        cells = ({_VALUE[row["node"]]: row["value"]} if row["node"] in _VALUE else {}) | (
            {"enabled": str(row["enabled"]).lower()} if row["node"] in {"reportides", "eventides"} else {}) | {"description": row["description"]}
        return Made(row["node"], row["name"], cells, type=row["type"])
    for node, (group, name, owner) in _NAMED.items():
        if group in values:
            cells = {column: (compact(value) if value else None) if isinstance(value, list) else str(value).lower() if isinstance(value, bool) else None if value is None else str(value)
                     for column, value in values[group].items() if column not in {name, owner}}
            return Made(node, values[group][name], cells, values[group][owner] if owner else None)
    return None


class Tc:
    """세 도구의 계약(contract3.md 4·5절)대로 답하는 TC입니다. 바꾼 것은 원장에만 남습니다."""

    def __init__(self, comm="SOCKET", state="NONE", rows=None, owner=None, name="ASH_MODEL_T01_kim", known=None, limit=100, others=()):
        self.comm, self.state, self.owner, self.name, self.limit = comm, state, owner, name, limit
        self.rows = list(MODELS[comm] if rows is None else rows)
        self.equipment = tuple(known if known is not None else ("ASH_12",))
        self.root = name.rsplit("_", 2)[0]
        self.others = {other.name: other for other in others}  # 이름으로 찾을 수 있는 다른 모델
        self.calls, self.proposed, self.created, self.warnings, self.status = [], [], [], [], {}

    @classmethod
    def of(cls, model: dict, **options):
        """예제 파일의 모델입니다."""
        rows = [row for item in model["items"] if (row := row_of(item["values"])) is not None]
        found = cls(model["comm"], rows=rows, name=model["name"], known=[name for name in model["known"] if name != model["name"]], **options)
        found.root = next(item["values"]["model"]["parent"] for item in model["items"] if "model" in item["values"])
        return found

    def find(self, name):
        """(모델, 루트인지, 무엇으로 찾았는지)입니다."""
        for tc in (self, *self.others.values()):
            if name in {tc.name, tc.root}:
                return tc, name == tc.root, "MODEL_NAME"
        return next(((tc, False, "EQUIPMENT") for tc in (self, *self.others.values()) if name in tc.equipment), None)

    def respond(self, tool, arguments):
        if tool in self.status:
            return self.status[tool], []
        if tool == PROPOSE_NEW:
            return self.new(arguments["model"], json.loads(arguments["spec"]))
        found = self.find(arguments["model"])
        if found is None:
            return "DENIED", []
        tc, root, matched = found
        return tc.context(arguments["focus"], root, matched) if tool == CONTEXT else self.answer(json.loads(arguments["changes"]), tc)

    def context(self, focus, root=False, matched="MODEL_NAME"):
        nodes = RULES.nodes[self.comm]
        items = [{"ref": "model:1", "values": {"model": {
            "name": self.root if root else self.name, "parent": None if root else self.root, "version": "26.07.09.0000", "status": "DEVELOP", "commInterface": self.comm,
            "matchedBy": matched, "editState": "ROOT_ONLY" if root else self.state, "editOwner": self.owner, "equipmentCount": 1}}}]
        items += [{"ref": f"model:1:count:{node}", "values": {"count": {"node": node, "rows": sum(row.node == node for row in self.rows)}}} for node in nodes]
        asked = [name.strip().casefold() for name in focus.split(",") if name.strip()]
        prefixes = [name.split("_")[0] + ("_" if "_" in name else "") for name in asked]
        names = {row.key: [row.name.casefold()] + ([row.owner.casefold()] if row.owner else []) for row in self.rows}
        same = {row.key for row in self.rows if set(names[row.key]) & set(asked)}
        pointed = {point for row in self.rows if row.key in same for point in _points(row)}

        def place(row):
            return 0 if row.key in same else 1 if (row.node, row.name) in pointed else 2 if any(name.startswith(prefix) for name in names[row.key] for prefix in prefixes) else 3

        rows = [item_of(row, index) for index, row in sorted(enumerate(self.rows), key=lambda item: (place(item[1]), item[1].name))]
        room = self.limit - len(items)
        return ("SUCCESS" if len(rows) <= room else "PARTIAL"), items + rows[:room]

    def answer(self, changes, tc=None):
        problems = (tc or self).problems(changes)
        if problems:
            return "SUCCESS", [{"ref": "proposal:rejected", "values": {"status": "REJECTED", "problems": problems}}]
        self.proposed.append(changes)
        return "SUCCESS", [self.created_item(len(changes))]

    def created_item(self, count, **more):
        return {"ref": f"proposal:{PROPOSAL}", "values": {"status": "CREATED", "proposalId": PROPOSAL, "expiresAt": "2026-12-26T09:00:00Z", "changeCount": count,
                                                          "problems": [], "warnings": self.warnings} | more}

    def new(self, name, spec):
        assert spec.keys() == {"commInterface", "maker", "suffix", "copyFrom", "copyVersion", "changes"}
        found, source = self.find(name), self.find(spec["copyFrom"]) if spec["copyFrom"] else None
        found = None if found and found[2] == "EQUIPMENT" else found
        problem, comm = None, (found[0].comm if found else None) or spec["commInterface"] or (source[0].comm if source else None)
        if found and not found[1]:
            problem = f"'{name}'은(는) 브랜치입니다. 브랜치 아래에는 만들 수 없습니다. 루트 이름으로 요청해 주세요."
        elif spec["copyFrom"] and source is None:
            problem = f"본뜰 모델 '{spec['copyFrom']}'을(를) 찾을 수 없습니다."
        elif comm is None:
            problem = "새 모델의 통신 방식(commInterface)을 SECS, SOCKET, PLC 가운데 하나로 적어 주세요."
        elif spec["commInterface"] not in {None, comm} or source and source[0].comm != comm:
            problem = "통신 방식이 다른 모델은 본뜰 수 없습니다."
        base = source or found
        problems = [problem] if problem else (base[0] if base else Tc(comm, rows=(), name=f"{name}_T01_kim")).problems(spec["changes"])
        if problems:
            return "SUCCESS", [{"ref": "proposal:rejected", "values": {"status": "REJECTED", "problems": problems}}]
        self.created.append({"model": name, "spec": spec})
        return "SUCCESS", [self.created_item(len(spec["changes"]), modelName=f"{name}_{spec['suffix'] or 'T01'}_kim")]

    def problems(self, changes) -> list[str]:
        """변경을 모두 합친 뒤의 모델에서 할 수 없는 것입니다. TC가 거절하는 이유 가운데 이름과 필수 칸, 바뀌는 것이 없음을 흉내 냅니다."""
        rows, problems = {row.key: row for row in self.rows}, []
        assert 0 < len(changes) <= 8 or not changes and self.rows is not None
        assert len({(change["node"], change["workflowName"], change["type"], change["name"]) for change in changes}) == len(changes)
        for change in changes:
            assert change.keys() == {"op", "node", "name", "workflowName", "type", "like", "cells"} and change["node"] in RULES.nodes[self.comm]
            columns, kind = RULES.columns(change["node"], self.comm), RULES.kinds[change["node"]]
            assert change["op"] in {"ADD", "SET", "REMOVE"} and (change["op"] != "REMOVE" or change["cells"] == {}) and (change["like"] is None or change["op"] == "ADD")
            assert (change["workflowName"] is not None) == (kind.owner is not None) and (change["type"] is not None) == (kind.types is not None)
            assert change["cells"].keys() <= columns.keys() - {"mdfTemplateName"} and all(value is None or isinstance(value, str) for value in change["cells"].values())
            assert all(value is None or not columns[column].values or value in columns[column].values for column, value in change["cells"].items())
            for column in {"workflowFilter", "actionDataIndex", "dcopItems", "fields"} & change["cells"].keys():
                _valid_json(column, change["cells"][column])
            key = (change["node"], change["workflowName"], change["type"], change["name"])
            shown = f"{change['node']} '{change['name']}'"
            if (key in rows) == (change["op"] == "ADD"):
                problems.append(f"{change['node']}에 '{change['name']}' 이름이 {'이미 있습니다.' if key in rows else '없습니다.'}")
                continue
            if change["op"] == "REMOVE":
                del rows[key]
                continue
            cells = dict(rows[key].cells) if key in rows else {}
            if like := change["like"]:
                source = next((row for row in self.rows if row.key == (change["node"], like["workflowName"], like["type"], like["name"])), None)
                if source is None:
                    problems.append(f"본뜰 {change['node']} '{like['name']}' 행이 없습니다.")
                    continue
                cells = dict(source.cells)
            if change["op"] == "SET" and all(cells.get(column) == value for column, value in change["cells"].items()):
                problems.append(f"{shown} 값은 바뀌는 것이 없습니다.")
            cells |= change["cells"]
            problems += [f"{shown}의 {column} 값은 비울 수 없습니다." for column, spec in columns.items() if spec.required and change["node"] != "model-parameter" and cells.get(column) is None]
            rows[key] = Made(change["node"], change["name"], cells, change["workflowName"], change["type"])
        names = {node: {row.name for row in rows.values() if row.node == node} for node in RULES.kinds}
        messages = set().union(*(names[node] for node, kind in RULES.kinds.items() if kind.message))
        for change in changes:
            row = rows.get((change["node"], change["workflowName"], change["type"], change["name"]))
            if row is None or change["op"] == "REMOVE":
                continue
            wanted = []
            if row.node == "workflow":
                wanted += [("메시지", row.name, messages)] * (change["op"] == "ADD") + [("eventId", row.cells.get("eventId"), names["eventides"])]
                wanted += [("dcopItems", item, names["dcop-itemes"]) for item in json.loads(row.cells.get("dcopItems") or "[]")]
                wanted.append(("mdfTemplateName", json.loads(row.cells.get("actionDataIndex") or "{}").get("mdfTemplateName"), names["mdf"]))
            elif row.node == "dcop-itemes":
                wanted.append(("eventId", row.cells.get("eventId"), names["eventides"]))
            elif row.node == "plc-register":
                wanted.append(("그룹", row.owner, names["plc-group"]))
            problems += [f"{row.node} '{row.name}'에 적은 {column} '{name}'이 없습니다." for column, name, known in wanted if name is not None and name not in known]
        return problems


def _valid_json(column, text):
    """화면이 저장하는 모양인지입니다."""
    held = json.loads(text) if text is not None else None
    if held is None:
        return
    if column == "dcopItems":
        assert held and held == sorted(set(held)) and all(isinstance(name, str) for name in held)
    elif column == "fields":
        assert held and all(field.keys() == {"name", "var", "required"} and type(field["required"]) is bool for field in held)
    elif column == "actionDataIndex":
        assert held.keys() <= {"mdfTemplateName", "fields"} and isinstance(held["fields"], dict)
        assert all(isinstance(value, str) or {"from", "path"} <= value.keys() <= {"from", "path", "transforms"} for value in held["fields"].values())
    else:
        def valid(node, root=False):
            group = next((name for name in ("and", "or") if name in node), None)
            if group:
                assert len(node) == 1 and node[group]
                return all(valid(child) for child in node[group])
            assert not root and {"from", "path", "comparison", "expected"} <= node.keys() <= {"from", "path", "comparison", "expected", "transforms"}
            assert node["from"] in {"data", "metadata", "param"} and not node["path"].startswith(("data.", "metadata.", "param."))
            assert node["comparison"] in {*RULES.comparisons, "equals"} and isinstance(node["expected"], list) == (node["comparison"] == "in")
            return True
        valid(held, True)


def _points(row: Made) -> list[tuple[str, str]]:
    """이 행이 가리키는 행입니다."""
    if row.node == "workflow":
        index = json.loads(row.cells.get("actionDataIndex") or "{}")
        return ([(node, row.name) for node, kind in RULES.kinds.items() if kind.message] + [("eventides", row.cells.get("eventId")), ("mdf", index.get("mdfTemplateName"))]
                + [("dcop-itemes", name) for name in json.loads(row.cells.get("dcopItems") or "[]")])
    if row.node == "dcop-itemes":
        return [("eventides", row.cells.get("eventId")), ("variableides", row.cells.get("variableId"))]
    if row.node in {"reportides", "eventides"}:
        node, column = ("variableides", "variableId") if row.node == "reportides" else ("reportides", "reportId")
        return [(node, name.strip()) for name in (row.cells.get(column) or "").split(",")]
    return [("plc-group", row.owner)] if row.node == "plc-register" else []


def applied(tc: Tc) -> None:
    """사용자가 마지막 카드를 적용한 것입니다. 새 모델은 그 이름의 브랜치가 생깁니다."""
    changes = tc.proposed[-1] if tc.proposed else tc.created[-1]["spec"]["changes"]
    target = tc
    if not tc.proposed:
        name, spec = tc.created[-1]["model"], tc.created[-1]["spec"]
        source = next((found[0] for found in [tc.find(spec["copyFrom"] or name)] if found), None)
        target = Tc(spec["commInterface"] or source.comm, "MINE", source.rows if source else (), name=f"{name}_{spec['suffix'] or 'T01'}_kim", known=())
        tc.others[target.name] = target
    rows = {row.key: row for row in target.rows}
    for change in changes:
        key = change["node"], change["workflowName"], change["type"], change["name"]
        if change["op"] == "REMOVE":
            del rows[key]
            continue
        like = change["like"]
        held = rows[(change["node"], like["workflowName"], like["type"], like["name"])] if like else rows.get(key)
        started = {"enabled": "true"} if change["node"] in {"reportides", "eventides"} and held is None else {}
        rows[key] = Made(change["node"], change["name"], started | (held.cells if held else {}) | change["cells"], change["workflowName"], change["type"])
    target.rows = list(rows.values())


class Store:
    """단계 원장입니다. 작업자가 다시 시작해도 남습니다."""

    def __init__(self, tc=None, reply=None, *, kind=None, config=None, budget=True, output_error=None):
        self.tc, self.reply, self.budget, self.output_error = tc or Tc(), reply, budget, output_error
        self.stages, self.sent, self.live = {}, [], True
        self.kind, self.kinds = kind, []  # 부탁한 일의 종류를 묻는 단계의 답과, 그때 보낸 요청입니다. 답이 None이면 응답을 받지 못한 것입니다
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
        if name == scheduler.KIND_STAGE:
            _, body, bound = self.config.prepare(data)
            self.kinds.append(SimpleNamespace(document=json.loads(data["text"]), body=body, bound=bound, scopes=scopes))
            kind = self.kind(self.kinds[-1]) if callable(self.kind) else self.kind
            if kind is None:
                self.stages[name] |= {"state": "FAILED", "result": {"error": "LLM_UNAVAILABLE"}}
                return
            Draft202012Validator(body["response_format"]["json_schema"]["schema"]).validate({"what": kind})
            self.stages[name] |= {"state": "CONFIRMED", "result": {"structured": {"what": kind}}}
            return
        assert (scopes or name == scheduler.NEW_MODEL_STAGE or not json.loads(data["text"])["rows"]) and not documents and not sources
        _, body, bound = self.config.prepare(data)
        self.sent.append(SimpleNamespace(document=json.loads(data["text"]), body=body, bound=bound, scopes=scopes))
        if self.output_error:
            self.stages[name] |= {"state": "FAILED", "result": {"error": self.output_error}}
            return
        output = self.reply(json.loads(data["text"])) if callable(self.reply) else self.reply.pop(0) if isinstance(self.reply, list) else self.reply
        assert output is not None, "모델 답이 없습니다"
        output = filled_in(output)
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


def new_model(name=None, *, base=None, version=None, branch=False, comm=None, maker=None, suffix=None, more=False):
    """27B가 새 모델 요청을 읽은 답입니다."""
    return {"base": base, "base_version": version, "branch": branch, "comm": comm, "maker": maker, "name": name, "suffix": suffix, "with_changes": more}


def item(op, kind, name=None, *parts, owner=None, type=None, same_as=None, **values):
    """27B가 적은 변경 하나입니다. 종류마다 있는 칸만 적습니다."""
    if kind == "not-in-model" or kind not in RULES.kinds:
        return {"action": op, "kind": kind, "name": name}
    rules, form = RULES.kinds[kind], model_change_request.FORMS.get(kind)
    assert form or not parts
    return ({"action": op, "kind": kind, "name": name} | ({"owner": owner} if rules.owner else {}) | ({"parts": list(parts)} if form else {}) | {"same_as": same_as}
            | ({"type": type} if rules.types else {}) | {"values": [{"column": column, "value": value} for column, value in values.items()]})


def cond(edit, name, *values, test=None, old=None, by="AND", via=None):
    return {"edit": edit, "kind": "condition", "name": name, "old": old, "test": test, "values": list(values), **({"via": via} if via is not None else {}), "with": by}


def put(edit, name, source=None, required="flow", via=None):
    """Flow의 필드이고, `required`를 주면 MDF의 필드입니다."""
    return {"edit": edit, "kind": "field", "name": name, "source": source} | ({} if required == "flow" else {"required": required}) | ({"via": via} if via is not None else {})


def link(edit, name, kind="dcop"):
    return {"edit": edit, "kind": kind, "name": name}


def filled_in(reply):
    """시험이 줄여 적은 27B의 답에, 답 형식에 늘 있는 칸(본뜰 행, 다듬는 방법 등)을 빈 값으로 채웁니다."""
    changes = []
    for change in reply.get("changes", ()):
        kind = RULES.kinds.get(change["kind"])
        if kind is not None:
            form = model_change_request.FORMS.get(change["kind"])
            change = {"same_as": None, "values": []} | ({"owner": None} if kind.owner else {}) | ({"type": None} if kind.types else {}) | ({"parts": []} if form else {}) | change
            if form == "flow":
                change["parts"] = [part if part["kind"] == "dcop" else {"via": []} | part for part in change["parts"]]
        changes.append(change)
    return reply | ({"changes": changes} if "changes" in reply else {})


def output(*changes):
    """27B의 답입니다."""
    return {"changes": list(changes)}


def ask(monkeypatch, question, store, *, planned=None, prior=None, recent=None, job=JOB):
    """질문 하나의 변경 결과입니다. 변경 단계로 가지 않으면 None입니다. `planned`는 분류가 읽은 계획입니다."""
    store.patch(monkeypatch)
    plan = planned or refused(question)
    before = prior if model_change.follows(question, prior, RULES) else None
    kind = asyncio.run(model_change.read_kind(store, job, question, {}, store.drive, before)) if model_change.asks_kind(plan, question, RULES, prior) else None
    plan = model_change.planned_changes(plan, question, RULES, job["id"], prior, recent, kind)
    if "modelChange" not in plan:
        return None
    return asyncio.run(model_change.propose(store, job, REGISTRATION, plan, {}, store.drive))
