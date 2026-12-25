"""답을 채점할 때 조회 도구 대신 답하는 가상 공장입니다.

설비 이름과 고정 씨앗만으로 값을 만들어, 같은 물음에는 언제나 같은 자료를 돌려줍니다. 값은 모두 가짜입니다.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from functools import lru_cache
from types import MappingProxyType

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 14, 3, tzinfo=UTC)
ITEM_LIMIT = 100
SUMMARY = "summary"
SERVICES = ("tc-gateway", "tc-business", "tc-ui-backend", "tc-ui-front", "tc-simulator")
ALL = "ALL"

# 도구 계약의 출력 필드와 자료형입니다. 표를 고치면 도구 계약과 다른 응답이 시험에서 드러납니다.
_LOG = ("eventCode:string exceptionType:string level:string logger:string message:string occurredAt:instant service:string "
        "traceId:string")
_TOTAL = " total.count:integer total.firstAt:instant total.lastAt:instant"
_GROUPS = " ".join(f"{group}.count:integer {group}.eqpIds:strings {group}.state:string"
                   for group in ("byConnection", "byEqpState", "byInterface", "byUse"))
TOOLS = MappingProxyType({name: (tuple(inputs.split()), dict(entry.split(":") for entry in fields.split()))
                          for name, inputs, fields in (
    ("tc.eqp.getConnectionState", "eqp", "eqpId:string observationStatus:string runtimeState.connectionState:string"),
    ("tc.eqp.getOperationalSnapshot", "eqp", "activeWorks:strings currentLot.carrierId:string currentLot.lotId:string "
     "lotStatus:string runtimeState.connectionState:string runtimeState.controlState:string "
     "runtimeState.desiredState:string runtimeState.eqpState:string"),
    ("tc.eqp.readRegistration", "eqp", "appliedParamVersion:string businessJar.jarFileName:string commInterface:string "
     "commMode:string enabled:boolean eqpIp:string eqpPort:integer gatewayJar.jarFileName:string hsms.deviceId:integer "
     "hsms.linkTestEnabled:boolean hsms.linkTestInterval:integer hsms.maxMsgBytes:integer hsms.t3Timeout:integer "
     "hsms.t5Timeout:integer hsms.t6Timeout:integer hsms.t7Timeout:integer hsms.t8Timeout:integer isDev:boolean "
     "line.lineCode:string line.lineName:string logPolicy.logLevel:string logPolicy.logPath:string "
     "logPolicy.logRetentionDays:integer model.modelName:string model.modelVersion:string model.status:string "
     "plc.enabledPollGroups:strings plc.plcProtocol:string plc.pollTimeoutMs:integer plc.reconnectMaxRetries:integer "
     "plc.transport:string plc.unitId:integer routePartition:integer socket.charset:string "
     "socket.heartbeatEnabled:boolean socket.heartbeatInterval:integer socket.keepAliveEnabled:boolean "
     "socket.maxFrameSizeBytes:integer socket.readTimeout:integer socket.socketProtocolType:string "
     "socket.writeTimeout:integer"),
    ("tc.model.read", "eqp", "maker:string modelName:string modelVersion:string row.mesMsgName:string row.paramName:string "
     "row.paramValue:string row.secsMsgName:string row.socketMsgName:string status:string"),
    ("tc.commLogs.search", "eqp from to", "direction:string messageName:string occurredAt:instant payload:string "
     "source:string" + _TOTAL),
    ("tc.dlq.list", "eqp from to", "entry.messageName:string entry.occurredAt:instant entry.reasonCode:string "
     "entry.reasonMessage:string entry.stage:string entry.traceId:string source:string" + _TOTAL),
    ("tc.auth.myPermissions", "", "observedAt:instant permissionCodes:strings"),
    ("tc.model.flows", "eqp", "identity.messageName:string identity.workflowName:string"),
    ("tc.demo.scenarios", "eqp", "association:string catalogCount:integer completedCycleCount:integer createdAt:string "
     "eqpId:string erroredCycleCount:integer mode:string observation:string runId:string runState:string scenarioId:string "
     "targetState:string"),
    ("tc.eqp.readParameters", "eqp", "currentlyApplied:boolean description:string paramName:string paramValue:string "
     "paramVersion:string updatedAt:instant"),
    ("tc.eqp.readPorts", "eqp", "carrierId:string carrierState:string carrierType:string portId:string portState:string "
     "portType:string updatedAt:instant"),
    ("tc.eqp.overview", "scope", _GROUPS + " total.count:integer total.lineCodes:strings"),
    ("tc.deploys.history", "scope from to", "businessJarName:string createdAt:instant deployKey:integer deployName:string "
     "deployStatus:string finishedAt:instant modelName:string modelVersion:string startedAt:instant target.eqpId:string "
     "target.errorCode:string target.errorMessage:string target.status:string targets.completed:integer "
     "targets.failed:integer targets.total:integer"),
    ("tc.eqp.quarantine", "scope", "eqpId:string quarantinedAt:instant reasonCode:string reasonMessage:string"),
    ("tc.eqp.repairTasks", "scope", "commandType:string createdAt:instant eqpId:string errorCode:string "
     "errorMessage:string repairAction:string taskId:string"),
    ("tc.logs.errors", "service from to", _LOG + _TOTAL),
    ("tc.logs.service", "service from to", _LOG),
    ("tc.logs.equipment", "eqp from to", _LOG),
    ("tc.logs.searchErrors", "service text from to", _LOG + _TOTAL),
    ("tc.logs.searchService", "service text from to", _LOG + _TOTAL),
    ("tc.logs.searchEquipment", "eqp text from to", _LOG + _TOTAL),
    ("tc.traces.read", "trace", "durationMs:integer errorMessage:string operation:string parentSpanId:string "
     "service:string spanId:string startedAt:instant status:string"),
    ("tc.traces.search", "service from to", "durationMs:integer operation:string service:string startedAt:instant "
     "status:string traceId:string"),
    ("tc.code.search", "symbol", "commit:string endLine:integer path:string repository:string snippet:string "
     "startLine:integer"),
    ("tc.code.read", "file", "commit:string endLine:integer path:string repository:string snippet:string "
     "startLine:integer totalLines:integer"),
)})
SUMMARIZED = frozenset(name for name, (_, fields) in TOOLS.items() if "total.firstAt" in fields)
# 응답 상태를 바꾸는 선택값입니다. 기본은 보관 기간 안의 완전한 자료입니다.
STATES = frozenset({"PARTIAL", "OUT_OF_RETENTION", "SOURCE_UNAVAILABLE", "TIMEOUT", "DENIED", "NOT_REGISTERED", "EMPTY",
                    "BLANK"})
MOODS = frozenset({"idle", "sparse", "steady", "burst"})


@dataclass(frozen=True)
class Item:
    ref: str
    values: MappingProxyType  # {"entry.reasonCode": 값}처럼 필드 경로로 폅니다


@dataclass(frozen=True)
class Response:
    status: str
    items: tuple[Item, ...] = ()
    missing: tuple[str, ...] = ()
    missing_ranges: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class World:
    """`planted`는 문항이 이름을 대고 묻는 값입니다. 절반쯤은 자료에 심어 '있음'과 '없음'이 모두 나오게 합니다."""

    now: datetime = NOW
    seed: str = "nori"
    fleet: tuple[str, ...] = ()  # 기본 설비에 더하는, 문항이 말한 설비
    lines: tuple[str, ...] = ()
    planted: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))  # {종류: (이름, …)}
    interfaces: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))  # {설비: 통신 방식}
    states: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))  # {(도구, 대상 또는 *): (상태, 필드)}
    moods: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))  # {(도구, 설비): 분위기}
    rows: tuple[tuple[str, str, MappingProxyType], ...] = ()  # (도구, 설비, 값) 문항이 요구한 행

    def __post_init__(self):
        if unknown := {state for state, _ in self.states.values()} - STATES | set(self.moods.values()) - MOODS:
            raise ValueError(f"모르는 자료 상태입니다: {sorted(unknown)}")

    def respond(self, tool: str, arguments: dict[str, str]) -> Response:
        inputs, _ = TOOLS[tool]
        if set(arguments) != set(inputs):
            raise ValueError(f"{tool}의 입력이 계약과 다릅니다: {sorted(arguments)}")
        target = arguments.get(inputs[0]) if inputs else "self"
        state, name = self.states.get((tool, target)) or self.states.get((tool, "*")) or ("SUCCESS", None)
        if state == "NOT_REGISTERED":  # 호스트는 없는 설비와 권한 없는 설비를 구별해 알려 주지 않습니다
            return Response("DENIED")
        if state in {"OUT_OF_RETENTION", "SOURCE_UNAVAILABLE", "TIMEOUT", "DENIED"}:
            ranges = (((arguments["from"], arguments["to"]),) if state == "OUT_OF_RETENTION" else ())
            return Response(state, missing_ranges=ranges)
        rows = () if state == "EMPTY" else self.complete(tool, arguments)
        missing, ranges = [], []
        if state == "BLANK":  # 원천에 값이 없는 행이 섞인 완전한 자료입니다
            rows = tuple(_without(item, name) if index % 3 == 0 else item for index, item in enumerate(rows))
        elif state == "PARTIAL" and "from" in arguments:
            start = _instant(arguments["from"])
            end = max(start, min(_instant(arguments["to"]), self.now))  # 아직 오지 않은 시간은 자료가 있는 구간이 아닙니다
            cut = _text(start + (end - start) / 3)
            when = _time_field(tool)
            rows = tuple(item for item in rows if item.values[when] >= cut)
            missing, ranges = ["retention"], [(arguments["from"], cut)]
        elif state == "PARTIAL":
            rows = tuple(_without(item, name) for item in rows)
            missing = [_PARTIAL_REASONS.get(tool, "sourcePartial")]
        summary = ()
        if tool in SUMMARIZED and rows and not missing:
            times = sorted(item.values[_time_field(tool)] for item in rows)
            summary = (Item(SUMMARY, MappingProxyType({"total.count": len(rows), "total.firstAt": times[0],
                                                       "total.lastAt": times[-1]})),)
        items = summary + rows
        if len(items) > ITEM_LIMIT:
            items = items[:ITEM_LIMIT]
            missing.append("truncatedItems")
            if "from" in arguments:
                ranges.append((arguments["from"], items[-1].values[_time_field(tool)]))
        if missing:
            return Response("PARTIAL", items, tuple(missing), tuple(ranges))
        return Response("SUCCESS" if items else "EMPTY", items)

    def complete(self, tool: str, arguments: dict[str, str]) -> tuple[Item, ...]:
        """기간 안의 원천 행 전부입니다. 시각이 있는 자료는 늦은 것부터입니다."""
        return _complete(self._key(), tool, tuple(sorted(arguments.items())))

    def equipment(self, eqp: str) -> MappingProxyType:
        return _equipment(self._key(), eqp)

    def everyone(self) -> tuple[str, ...]:
        return _everyone(self._key())

    def _key(self):
        """행 만들기에 쓰는 조건입니다. 해시할 수 있는 값으로 바꿔 같은 물음의 결과를 다시 씁니다."""
        return _Key(self.now, self.seed, self.fleet, self.lines, _pairs(self.planted), _pairs(self.interfaces),
                    _pairs(self.moods), tuple((tool, eqp, _pairs(values)) for tool, eqp, values in self.rows))


@dataclass(frozen=True)
class _Key:
    now: datetime
    seed: str
    fleet: tuple
    lines: tuple
    planted: tuple
    interfaces: tuple
    moods: tuple
    rows: tuple

    def names(self, kind):
        return dict(self.planted).get(kind, ())


def _pairs(values):
    return tuple(sorted(values.items(), key=repr))


def _hash(*parts):
    return int.from_bytes(hashlib.sha256("\x1f".join(map(str, parts)).encode()).digest()[:8], "big")


def _pick(choices, *parts):
    return choices[_hash(*parts) % len(choices)]


def _weighted(choices, *parts):
    """`choices`는 (값, 비중)입니다."""
    place = _hash(*parts) % sum(weight for _, weight in choices)
    for value, weight in choices:
        if place < weight:
            return value
        place -= weight
    raise AssertionError("비중의 합과 자리가 맞지 않습니다")


def _instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _text(value):
    shown = value.astimezone(UTC)
    fraction = f".{shown.microsecond // 1000:03d}" if shown.microsecond else ""
    return shown.strftime("%Y-%m-%dT%H:%M:%S") + fraction + "Z"


# 기간 없이 읽는 도구가 일부만 읽었을 때 보내는 사유입니다. 여기 없는 도구는 TC가 원천의 사유를 sourcePartial 하나로 바꿔 보냅니다.
_PARTIAL_REASONS = {"tc.eqp.overview": "byConnection", "tc.eqp.quarantine": "malformedRows", "tc.eqp.repairTasks": "malformedRows",
                    "tc.traces.read": "foreignServices", "tc.code.search": "lineLimit", "tc.model.flows": "flows.itemLimit"}


def _without(item, name):
    return Item(item.ref, MappingProxyType({key: value for key, value in item.values.items() if key != name}))


def _time_field(tool):
    return {"tc.dlq.list": "entry.occurredAt", "tc.deploys.history": "createdAt",
            "tc.traces.search": "startedAt"}.get(tool, "occurredAt")


def _item(ref, **values):
    return Item(ref, MappingProxyType({key.replace("__", "."): value for key, value in values.items() if value is not None}))


# ---------------------------------------------------------------- 설비

_SECS = ("S1F1", "S1F3", "S1F13", "S2F17", "S2F33", "S2F41", "S5F1", "S6F11", "S6F12", "S7F19", "S9F7", "S10F3")
_SOCKET = ("HEARTBEAT", "STATUS_REPORT", "START_CMD", "STOP_CMD", "ALARM_NOTI", "RECIPE_REQ", "DATA_COLLECT", "LINK_CHECK")
_PLC = ("READ_BLOCK_A", "READ_BLOCK_B", "WRITE_BIT", "TRIGGER_ON", "WORD_SCAN")
_MES = ("LOT_REPORT", "MSG_START", "JOB_READY", "TRACK_IN", "TRACK_OUT", "CARRIER_MOVED", "RECIPE_CHECK", "HOLD_REQ")
_FLOWS = ("LOT 접수", "투입 확인", "완료 보고", "검수 이관", "레시피 점검", "캐리어 반출", "자재 투입", "계측 수집")
_PARAMETERS = ("TEMP_LIMIT", "PRESSURE_MAX", "GAS_FLOW", "WAFER_SIZE", "RECIPE_LIMIT", "SPIN_SPEED", "CHAMBER_TEMP", "SOAK_TIME")
PERMISSIONS = ("AI_CODE_READ", "AI_DOC_READ", "AI_LOG_READ", "AI_TRACE_READ", "COMM_LOG_READ", "DEPLOY_READ", "DLQ_READ",
               "EQP_READ", "EQP_WRITE", "LIVE_MAP_DEMO_RUN_READ", "MODEL_READ")


def _wanted_mood(key, tool, eqp):
    return dict(key.moods).get((tool, eqp))


def _chosen(names, count, *parts):
    return tuple(sorted(names, key=lambda name: _hash(*parts, name))[:count])


def _with_planted(key, kind, names, *parts):
    """문항이 물은 이름은 설비마다 절반쯤만 있게 합니다. 원래 고른 이름과 겹치면 없는 쪽에서는 뺍니다."""
    asked = key.names(kind)
    present = tuple(name for name in asked if _hash(key.seed, "planted", kind, name, *parts) % 2)
    return present + tuple(name for name in names if name not in asked)


@lru_cache(maxsize=None)
def _everyone(key):
    base = tuple(f"{kind}-{number}" for number, kind in enumerate(
        ("CVDX", "ETCX", "PHOX", "CLNX", "IMPX", "DIFX", "METX", "SPTX", "CMPX", "ASHX", "WETX", "OXDX",
         "ANLX", "LITX", "DEPX", "RTPX", "INSX", "BONX", "GRDX", "SAWX"), 701))
    return tuple(sorted({*base, *key.fleet}))


def _model_group(key, eqp):
    """같은 모델을 쓰는 설비의 묶음입니다. 문항이 말한 설비는 자기 모델을 씁니다."""
    return eqp if eqp in key.fleet else f"shared-{_hash(key.seed, eqp, 'group') % 6}"


@lru_cache(maxsize=None)
def _equipment(key, eqp):
    seed, group = (key.seed, eqp), _model_group(key, eqp)
    shared = (key.seed, group)  # 모델에 딸린 값은 같은 모델의 설비끼리 같습니다
    interface = dict(key.interfaces).get(eqp) or _weighted((("SECS", 5), ("SOCKET", 3), ("PLC", 2)), *shared, "interface")
    connection = _weighted((("ONLINE", 2), ("OFFLINE", 1)), *seed, "connection")
    if connection == "ONLINE":
        state = _weighted((("RUN", 5), ("IDLE", 3), ("PAUSE", 1), ("MAINTENANCE", 1)), *seed, "state")
        control = _pick(("REMOTE", "REMOTE", "LOCAL"), *seed, "control")
    else:
        state = _pick(("DOWN", "SERVICE_UNAVAILABLE", "RUN"), *seed, "state")
        control = "DISCONNECTED"
    mood = _wanted_mood(key, "tc.eqp.getOperationalSnapshot", eqp)
    connection, state, control = {"steady": ("ONLINE", "RUN", "REMOTE"), "idle": ("ONLINE", "IDLE", "REMOTE")}.get(
        mood, (connection, state, control))
    works = tuple(f"WO-{_hash(*seed, 'work', index) % 900_000 + 100_000}"
                  for index in range({"steady": 3, "idle": 0}[mood] if mood in {"steady", "idle"} else _pick((1, 1, 2, 3), *seed, "works") if state in {"RUN", "PAUSE"} else 0))
    works = tuple(name for name in key.names("work") if works and _hash(key.seed, name, eqp) % 2) + works
    lot = "MULTI" if len(works) > 2 else "ACTIVE" if works else _pick(("ENDED", "UNKNOWN"), *seed, "lot")
    lines = tuple(dict.fromkeys((*key.lines, "NORTH_LINE", "SOUTH_LINE")))
    line = _pick(lines, *seed, "line")
    number = _hash(*shared, "model") % 90 + 10
    secs = _chosen(_SECS, 4 + _hash(*shared, "secs") % 3, *shared, "secs") if interface == "SECS" else ()
    socket = _chosen(_SOCKET, 3 + _hash(*shared, "socket") % 3, *shared, "socket") if interface == "SOCKET" else ()
    plc = _chosen(_PLC, 3, *shared, "plc") if interface == "PLC" else ()
    mes = _chosen(_MES, 2 + _hash(*shared, "mes") % 3, *shared, "mes")
    if interface == "SECS":
        secs = _with_planted(key, "secs", secs, group)
    if interface == "SOCKET":
        socket = _with_planted(key, "socket", socket, group)
    mes = _with_planted(key, "mes", mes, group)
    address = f"{_pick(('192.0.2', '198.51.100', '203.0.113'), *seed, 'net')}.{_hash(*seed, 'host') % 253 + 1}"
    port = 5000 + _hash(*seed, "port") % 4900
    for asked in key.names("ip"):
        address = asked if _hash(key.seed, asked, eqp) % 2 else address
    for asked in key.names("port"):
        port = int(asked) if _hash(key.seed, asked, eqp) % 2 else port
    return MappingProxyType({
        "interface": interface, "connection": connection, "state": state, "control": control, "works": works, "lot": lot,
        "desired": "STARTED" if state in {"RUN", "IDLE", "PAUSE"} else _pick(("STARTED", "ENDED"), *seed, "desired"),
        "lotId": f"LOT{_hash(*seed, 'lotId') % 90_000 + 10_000}" if lot in {"ACTIVE", "ENDED"} else None,
        "carrierId": f"CST{_hash(*seed, 'carrier') % 9_000 + 1_000}" if lot == "ACTIVE" else None,
        "line": line, "model": f"MDL_{_hash(*shared, 'modelName') % 9000 + 1000}",
        "version": f"26.{number % 12 + 1:02d}.{number % 27 + 1:02d}.{_hash(*shared, 'version') % 9000 + 1000}",
        "modelStatus": _pick(("DEVELOP", "OPERATE", "OPERATE", "DEPRECATED"), *shared, "modelStatus"),
        "secs": secs, "socket": socket, "plc": plc, "mes": mes, "ip": address, "port": port,
        "enabled": _hash(*seed, "enabled") % 5 > 0, "isDev": _hash(*seed, "dev") % 4 == 0,
    })


def _connection(key, eqp):
    return (_item(eqp, eqpId=eqp, observationStatus="관측됨", runtimeState__connectionState=_equipment(key, eqp)["connection"]),)


def _operational(key, eqp):
    known = _equipment(key, eqp)
    return (_item(eqp, activeWorks=list(known["works"]), lotStatus=known["lot"], currentLot__lotId=known["lotId"],
                  currentLot__carrierId=known["carrierId"], runtimeState__connectionState=known["connection"],
                  runtimeState__controlState=known["control"], runtimeState__desiredState=known["desired"],
                  runtimeState__eqpState=known["state"]),)


def _registration(key, eqp):
    known, seed = _equipment(key, eqp), (key.seed, eqp)

    def number(name, low, high):
        return low + _hash(*seed, name) % (high - low + 1)

    values = {
        "eqpIp": known["ip"], "eqpPort": known["port"], "commInterface": known["interface"],
        "commMode": _pick(("ACTIVE", "PASSIVE"), *seed, "mode"), "enabled": known["enabled"], "isDev": known["isDev"],
        "line__lineCode": known["line"], "line__lineName": known["line"].replace("_", " ") + " 구역",
        "model__modelName": known["model"], "model__modelVersion": known["version"], "model__status": known["modelStatus"],
        "appliedParamVersion": _versions(key, eqp)[0], "routePartition": number("partition", 0, 63),
        "gatewayJar__jarFileName": f"gateway-{known['model'].lower()}-{number('gwJar', 101, 989)}.jar",
        "businessJar__jarFileName": f"business-{known['model'].lower()}-{number('bzJar', 101, 989)}.jar",
        "logPolicy__logLevel": _pick(("INFO", "DEBUG", "WARN"), *seed, "level"),
        "logPolicy__logPath": f"/logs/tc/{eqp}", "logPolicy__logRetentionDays": number("days", 11, 89)}
    if known["interface"] == "SECS":
        values |= {f"hsms__{name}": value for name, value in {
            "deviceId": number("device", 1, 320), "linkTestEnabled": _hash(*seed, "link") % 2 == 0,
            "linkTestInterval": number("linkEvery", 31, 119), "maxMsgBytes": number("bytes", 100_001, 999_999),
            "t3Timeout": number("t3", 41, 59), "t5Timeout": number("t5", 11, 19), "t6Timeout": number("t6", 21, 29),
            "t7Timeout": number("t7", 31, 39), "t8Timeout": number("t8", 5, 9)}.items()}
    if known["interface"] == "SOCKET":
        values |= {f"socket__{name}": value for name, value in {
            "socketProtocolType": _pick(("STX_ETX", "LENGTH_PREFIX", "DELIMITER"), *seed, "type"),
            "charset": _pick(("UTF-8", "EUC-KR", "US-ASCII"), *seed, "charset"),
            "heartbeatEnabled": _hash(*seed, "beat") % 2 == 0, "heartbeatInterval": number("beatEvery", 11, 58),
            "keepAliveEnabled": _hash(*seed, "alive") % 2 == 0, "maxFrameSizeBytes": number("frame", 10_001, 99_999),
            "readTimeout": number("read", 1_001, 4_999), "writeTimeout": number("write", 5_001, 9_999)}.items()}
    if known["interface"] == "PLC":
        values |= {f"plc__{name}": value for name, value in {
            "plcProtocol": _pick(("MODBUS", "MELSEC", "FENET"), *seed, "protocol"),
            "transport": _pick(("TCP", "UDP"), *seed, "transport"), "unitId": number("unit", 1, 247),
            "pollTimeoutMs": number("poll", 1_001, 4_999), "reconnectMaxRetries": number("retry", 3, 29),
            "enabledPollGroups": [f"GROUP_{letter}" for letter in _chosen("ABCDEF", 2, *seed, "groups")]}.items()}
    return (_item(eqp, **values),)


def _model(key, eqp):
    known, group = _equipment(key, eqp), _model_group(key, eqp)
    head = _item(known["model"], modelName=known["model"], modelVersion=known["version"], status=known["modelStatus"],
                 maker=_pick(("NORITECH", "HANBIT", "SAEBYEOK"), key.seed, group, "maker"))
    rows = [_item(f"{known['model']}:{kind}:{index}", **{f"row__{name}": value})
            for kind, name in (("secs", "secsMsgName"), ("socket", "socketMsgName"), ("mes", "mesMsgName"))
            for index, value in enumerate(known[kind])]
    names = _with_planted(key, "modelParameter", _chosen(_PARAMETERS, 4, key.seed, group, "modelParameters"), group)
    rows += [_item(f"{known['model']}:parameter:{index}", row__paramName=name,
                   row__paramValue=str(2_000 + _hash(key.seed, group, "modelValue", name) % 7_000))
             for index, name in enumerate(names)]
    return (head, *rows)


def _flow_rows(key, eqp):
    known, group = _equipment(key, eqp), _model_group(key, eqp)
    seed = (key.seed, group, "flow")
    crowded = _wanted_mood(key, "tc.model.flows", eqp) == "steady"
    names = _with_planted(key, "workflow", _chosen(_FLOWS, 4 if crowded else _pick((0, 2, 3, 4, 4), *seed), *seed), group)
    pool = tuple(dict.fromkeys((*known["mes"], *_chosen(_MES, 4, *seed, "messages"))))
    rows = [(name, pool[index % len(pool)]) for index, name in enumerate(names)]
    if len(rows) > 1 and (crowded or _hash(*seed, "repeat") % 2):  # 같은 작업에 다른 메시지가 붙은 행과 같은 메시지를 쓰는 다른 작업입니다
        rows += [(rows[0][0], next(name for name in pool if name != rows[0][1]))]
    asked = key.names("flowMessage")
    rows += [(_pick(_FLOWS, *seed, name), name) for name in asked if _hash(key.seed, name, group) % 2]
    return tuple(_item(f"{known['model']}:flow:{index}", identity__workflowName=name, identity__messageName=message)
                 for index, (name, message) in enumerate(dict.fromkeys(rows)))


def _permissions(key):
    held = _with_planted(key, "permission", _chosen(PERMISSIONS, 6, key.seed, "permissions"), "self")
    return (_item("self", observedAt=_text(key.now), permissionCodes=sorted(held)),)


def _demo(key, eqp):
    seed = (key.seed, eqp, "demo")
    rows = []
    count = {"idle": 0, "steady": 4}.get(_wanted_mood(key, "tc.demo.scenarios", eqp), _pick((0, 1, 2, 3, 4), *seed))
    for index in range(count):
        when = key.now - timedelta(seconds=3_600 + _hash(*seed, index) % (20 * 86_400))
        state = _pick(("TERMINAL", "RUNNING", "TERMINAL", "REQUESTED"), *seed, index, "state")
        rows.append((when, _item(
            f"RUN-{_hash(*seed, index, 'run') % 9_000_000 + 1_000_000}", eqpId=eqp,
            runId=f"RUN-{_hash(*seed, index, 'run') % 9_000_000 + 1_000_000}", scenarioId=f"SCN-{_hash(*seed, index // 2, 's') % 900 + 100}",
            mode=_pick(("LOOP", "ONCE", "STEP"), *seed, index, "mode"), runState=state,
            targetState="COMPLETED" if state == "TERMINAL" else "ACTIVE", createdAt=_text(when.replace(microsecond=0)))))
    return _newest(rows)


def _versions(key, eqp):
    base = _hash(key.seed, eqp, "paramVersion")
    return tuple(f"26.{month:02d}.{base % 27 + 1:02d}.{base % 7 + 1:04d}" for month in (11, 12))


def _parameters(key, eqp):
    seed = (key.seed, eqp, "parameter")
    names = _with_planted(key, "parameter", _chosen(_PARAMETERS, 5, *seed), eqp)
    applied, latest = _versions(key, eqp)
    rows = []
    for index, (version, name) in enumerate((version, name) for version in (applied, latest) for name in names
                                            if version == applied or _hash(*seed, "changed", name) % 3 == 0):
        when = key.now - timedelta(days=(40 if version == applied else 9), seconds=_hash(*seed, version, name) % 500_000)
        rows.append(_item(f"{eqp}:parameter:{index}", paramName=name, paramVersion=version, currentlyApplied=version == applied,
                          paramValue=str(10_000 + _hash(*seed, version, name, "value") % 80_000),
                          description=f"{name} 설정 기준", updatedAt=_text(when.replace(microsecond=0))))
    return tuple(rows)


def _ports(key, eqp):
    seed = (key.seed, eqp, "port")
    rows = []
    for index in range(1, _pick((2, 3, 4), *seed) + 1):
        loaded = _hash(*seed, index, "loaded") % 3 > 0
        when = key.now - timedelta(seconds=300 + _hash(*seed, index) % 90_000)
        rows.append(_item(
            f"{eqp}:port:{index}", portId=str(index), portState=_pick(("READY", "DOWN", "LOADED"), *seed, index, "state"),
            portType="LOAD_PORT" if index % 2 else "UNLOAD_PORT", updatedAt=_text(when.replace(microsecond=0)),
            carrierId=f"FOUP{_hash(*seed, index, 'carrier') % 9_000 + 1_000}" if loaded else None,
            carrierState=_pick(("CLAMPED", "UNCLAMPED", "OPENED"), *seed, index, "clamp") if loaded else None,
            carrierType=_pick(("FOUP", "CASSETTE"), *seed, index, "kind") if loaded else None))
    return tuple(rows)


def _overview(key, scope):
    members = [eqp for eqp in _everyone(key) if scope in {ALL, _equipment(key, eqp)["line"]}]
    if not members:
        return ()
    rows = [_item(f"fleet:{scope}:total", total__count=len(members),
                  total__lineCodes=sorted({_equipment(key, eqp)["line"] for eqp in members}))]
    for group, read in (("byConnection", lambda known: known["connection"]), ("byEqpState", lambda known: known["state"]),
                        ("byInterface", lambda known: known["interface"]),
                        ("byUse", lambda known: "ENABLED" if known["enabled"] else "DISABLED")):
        held = {}
        for eqp in members:
            held.setdefault(read(_equipment(key, eqp)), []).append(eqp)
        rows += [_item(f"fleet:{scope}:{group}:{state}:1", **{f"{group}__state": state, f"{group}__count": len(names),
                                                              f"{group}__eqpIds": names})
                 for state, names in sorted(held.items())]
    return tuple(rows)


# ---------------------------------------------------------------- 시각이 있는 자료

def _newest(rows):
    return tuple(item for _, item in sorted(rows, key=lambda row: (row[0], row[1].ref), reverse=True))


def _hours(start, end):
    hour = start.replace(minute=0, second=0, microsecond=0)
    while hour < end:
        yield hour
        hour += timedelta(hours=1)


def _mood(key, tool, eqp, hour):
    """하루의 성격입니다. 조회 기간마다 0건, 몇 건, 100건 넘음이 고루 나오게 섞습니다."""
    fixed = _wanted_mood(key, tool, eqp)
    day = hour.astimezone(KST).date()
    return fixed or _weighted((("idle", 14), ("sparse", 22), ("steady", 44), ("burst", 20)), key.seed, tool, eqp, day)


def _moments(key, tool, eqp, start, end, scale=1.0):
    """기간 안의 발생 시각입니다. 시간마다 따로 만들어 겹치는 기간끼리 같은 행이 나옵니다."""
    for hour in _hours(start, end):
        mood, seed = _mood(key, tool, eqp, hour), (key.seed, tool, eqp, hour.isoformat())
        count = {"idle": 0, "sparse": int(_hash(*seed) % 5 == 0), "steady": 1 + _hash(*seed) % 8,
                 "burst": 110 + _hash(*seed) % 60 if _hash(*seed, "burst") % 3 == 0 else 2 + _hash(*seed) % 9}[mood]
        if tool != "tc.commLogs.search":  # 실패·로그는 통신보다 드물고, 한 시간에 몰리는 일도 적습니다
            count = min(count, 9) if mood != "burst" or _hash(*seed, "storm") % 2 else count
        count = round(count * scale)
        taken = set()
        for index in range(count):
            second = _hash(*seed, index, "second") % 3_600
            while second in taken:
                second = (second + 1) % 3_600
            taken.add(second)
            when = hour + timedelta(seconds=second)
            if start <= when < end:
                yield when, (*seed, index)


def _comm_logs(key, eqp, start, end):
    known = _equipment(key, eqp)
    device = known["secs"] + known["socket"] + known["plc"]
    rows = []
    for when, seed in _moments(key, "tc.commLogs.search", eqp, start, end):
        business = _hash(*seed, "source") % 4 == 0 or not device
        name = _pick(known["mes"] or _MES, *seed, "name") if business else _pick(device, *seed, "name")
        rows.append((when, _item(
            f"comm:{_hash(*seed, 'ref'):016x}", direction=_pick(("RECV", "RECV", "SEND"), *seed, "direction"),
            messageName=name, occurredAt=_text(when), source="business" if business else "gateway",
            payload=f"<{name} seq={_hash(*seed, 'seq') % 900_000 + 100_000}>")))
    return _newest(rows + _demanded(key, "tc.commLogs.search", eqp, start, end))


def _demanded(key, tool, eqp, start, end):
    """문항이 꼭 있어야 한다고 적은 행입니다."""
    found = []
    for index, (name, owner, pairs) in enumerate(key.rows):
        values = dict(pairs)
        if (name, owner) == (tool, eqp) and start <= _instant(values[_time_field(tool)]) < end:
            found.append((_instant(values[_time_field(tool)]), Item(f"asked:{index}", MappingProxyType(values))))
    return found


_FAILURES = (("DECODE", "gateway", "BASE64_DECODE_FAIL", "본문을 풀지 못했습니다"), ("INBOUND", "gateway", "INBOUND_QUEUE_OVERFLOW", "수신 대기열이 가득 찼습니다"),
             ("INBOUND", "gateway", "PAYLOAD_TOO_LARGE", "본문이 허용 크기를 넘었습니다"), ("PUBLISH", "gateway", "PUBLISH_FAILED", "메시지를 내보내지 못했습니다"),
             ("MAPPING", "business", "MAPPING_NOT_FOUND", "이어진 작업이 없습니다"), ("EXECUTE", "business", "INVALID_INPUT", "입력값이 올바르지 않습니다"))


def _dlq(key, eqp, start, end):
    known = _equipment(key, eqp)
    names = known["secs"] + known["socket"] + known["plc"] + known["mes"]
    asked = tuple(name for name in key.names("reason") if _hash(key.seed, name, eqp) % 2)
    rows = []
    for when, seed in _moments(key, "tc.dlq.list", eqp, start, end, 0.5):
        stage, source, code, why = _pick(_FAILURES, *seed, "failure")
        code = asked[0] if asked and _hash(*seed, "asked") % 2 else code
        rows.append((when, _item(
            f"dlq:{_hash(*seed, 'ref'):016x}", source=source, entry__messageName=_pick(names, *seed, "name"),
            entry__occurredAt=_text(when), entry__reasonCode=code, entry__stage=stage,
            entry__reasonMessage=f"{why} (순번 {_hash(*seed, 'seq') % 900_000 + 100_000})",
            entry__traceId=_trace_id(when, "tc-gateway" if source == "gateway" else "tc-business", seed))))
    return _newest(rows + _demanded(key, "tc.dlq.list", eqp, start, end))


_EXCEPTIONS = (("SocketTimeoutException", "GW_READ_TIMEOUT"), ("IllegalStateException", "GW_STATE_INVALID"),
               ("RedisCommandTimeoutException", "BZ_REDIS_TIMEOUT"), ("DataAccessException", "BZ_DB_WRITE_FAIL"),
               ("NumberFormatException", "BZ_VALUE_INVALID"))
_LOGGERS = {"tc-gateway": "HsmsSessionHandler", "tc-business": "FlowExecutor", "tc-ui-backend": "DeployController",
            "tc-ui-front": "accessLog", "tc-simulator": "ScenarioRunner"}


def _log_row(key, when, seed, service, eqp=None):
    level = _weighted((("INFO", 6), ("DEBUG", 1), ("WARN", 2), ("ERROR", 2)), *seed, "level")
    error, code = _pick(_EXCEPTIONS, *seed, "exception")
    asked = tuple(name for name in key.names("exception") if _hash(key.seed, name) % 2)
    error = asked[0] if asked and _hash(*seed, "asked") % 3 == 0 else error
    codes = tuple(name for name in key.names("event") if _hash(key.seed, name) % 2)
    code = codes[0] if codes and _hash(*seed, "askedCode") % 3 == 0 else code
    subject = f"{eqp} " if eqp else ""
    mark = _hash(*seed, "seq") % 900_000 + 100_000
    if service == "tc-ui-front":
        message = f"GET /api/eqps/{mark} {'500' if level == 'ERROR' else '404' if level == 'WARN' else '200'}"
    else:
        message = {"INFO": f"{subject}처리 완료 seq={mark}", "DEBUG": f"{subject}상태 점검 seq={mark}",
                   "WARN": f"{subject}응답 지연 seq={mark}", "ERROR": f"{subject}처리 실패 seq={mark}"}[level]
    return (when, _item(
        f"log:{_hash(*seed, 'ref'):016x}", service=service, level=level, logger=_LOGGERS[service], message=message,
        occurredAt=_text(when), exceptionType=error if level == "ERROR" else None, eventCode=code if level in {"WARN", "ERROR"} else None,
        traceId=_trace_id(when, service, seed) if level == "ERROR" else None))


def _equipment_logs(key, eqp, start, end):
    return _newest([_log_row(key, when, seed, _pick(("tc-gateway", "tc-business"), *seed, "service"), eqp)
                    for when, seed in _moments(key, "tc.logs.equipment", eqp, start, end, 0.4)])


def _service_logs(key, service, start, end):
    chosen = SERVICES if service == ALL else (service,)
    rows = [_log_row(key, when, seed, name) for name in chosen
            for when, seed in _moments(key, "tc.logs.service", name, start, end, 0.5)]
    if {"tc-gateway", "tc-business"} & set(chosen):  # 설비 이름이 찍힌 로그도 서비스가 남긴 로그입니다
        rows += [(_instant(item.values["occurredAt"]), item) for eqp in key.fleet for item in _equipment_logs(key, eqp, start, end)
                 if item.values["service"] in chosen]
    return _newest(rows)


def _error_logs(key, service, start, end):
    return tuple(item for item in _service_logs(key, service, start, end) if item.values["level"] in {"WARN", "ERROR"})


def _trace_id(when, service, seed):
    """추적 ID에 시각과 서비스를 담아, 검색에서 나온 ID를 다시 물어도 같은 추적이 나오게 합니다."""
    return f"{int(when.timestamp()):08x}{SERVICES.index(service):x}{_hash(*seed, 'trace'):016x}{_hash(*seed, 'tail') % 16**7:07x}"


def _trace_origin(key, trace):
    if len(trace) == 32:
        when = datetime.fromtimestamp(int(trace[:8], 16), UTC)
        if key.now - timedelta(days=400) < when < key.now and int(trace[8], 16) < len(SERVICES):
            return when, SERVICES[int(trace[8], 16)]
    return key.now - timedelta(seconds=600 + _hash(key.seed, trace) % 500_000), "tc-gateway"


_OPERATIONS = {"tc-gateway": ("receive message", "send command"), "tc-business": ("execute flow", "publish result"),
               "tc-ui-backend": ("POST /api/deploys", "GET /api/eqps"), "tc-ui-front": ("GET /eqp", "GET /dlq"),
               "tc-simulator": ("run scenario", "stop scenario")}


def _spans(key, trace):
    """앞이 가장 이른 구간입니다. 전체 상태는 구간 가운데 오류가 있는지로 정합니다."""
    begun, service = _trace_origin(key, trace)
    failed = _hash(trace, "failed") % 3 == 0
    count = 2 + _hash(trace, "count") % 3
    total = _pick((180, 640, 1_350, 2_700), trace, "total") + _hash(trace, "ms") % 97
    rows, parent = [], None
    for index in range(count):
        owner = service if index == 0 else _pick(("tc-gateway", "tc-business"), trace, index, "service")
        when = begun + timedelta(milliseconds=index * (7 + _hash(trace, index, "gap") % 23))
        if when > key.now:
            break
        wrong = failed and index == count - 1
        span = f"{_hash(trace, index, 'span'):016x}"
        rows.append(_item(
            span, spanId=span, parentSpanId=parent, service=owner, operation=_pick(_OPERATIONS[owner], trace, index, "operation"),
            startedAt=_text(when), durationMs=total - index * (31 + _hash(trace, index, "less") % 13),
            status="ERROR" if wrong else "OK",
            errorMessage=f"응답을 받지 못했습니다 (순번 {_hash(trace, 'error') % 900_000 + 100_000})" if wrong else None))
        parent = span
    return tuple(rows)


def _trace(key, trace):
    planted = trace in key.names("trace")
    return _spans(key, trace) if not planted or _hash(key.seed, trace) % 5 else ()


def _trace_search(key, service, start, end):
    rows = []
    for name in (SERVICES if service == ALL else (service,)):
        for when, seed in _moments(key, "tc.traces.search", name, start, end, 0.6):
            trace = _trace_id(when, name, seed)
            spans = _spans(key, trace)
            rows.append((when, _item(trace, traceId=trace, service=name, operation=spans[0].values["operation"],
                                     startedAt=_text(when), durationMs=spans[0].values["durationMs"],
                                     status="ERROR" if any(span.values["status"] == "ERROR" for span in spans) else "OK")))
    return _newest(rows)


def _deploys(key, scope, start, end):
    rows = []
    for hour in _hours(start.replace(hour=0), end):
        if hour.hour % 8:
            continue
        seed = (key.seed, "deploy", hour.isoformat())
        if _hash(*seed) % 5 > 1:
            continue
        begun = hour + timedelta(seconds=_hash(*seed, "second") % 20_000)
        if not start <= begun < end or begun + timedelta(seconds=80) > key.now:  # 만들자마자 시작하지 못한 배포는 두지 않습니다
            continue
        rows += _deploy(key, scope, begun, seed)
    return tuple(rows[::-1])


def _deploy(key, scope, created, seed):
    """배포 요약 항목 하나와 대상 항목들입니다. 뒤집어 담으므로 요약이 대상보다 뒤에 옵니다."""
    everyone = _everyone(key)
    group = _pick(tuple(sorted({_model_group(key, eqp) for eqp in everyone})), *seed, "model")  # 배포 하나는 모델 하나입니다
    members = tuple(eqp for eqp in everyone if _model_group(key, eqp) == group)
    if scope != ALL and scope not in members:
        return []
    number = _hash(*seed, "key") % 90_000 + 10_000
    status = _weighted((("COMPLETED", 5), ("PARTIAL_FAILED", 2), ("FAILED", 2), ("RUNNING", 1)), *seed, "status")
    started = created + timedelta(seconds=20 + _hash(*seed, "wait") % 60)
    finished = started + timedelta(seconds=100 + _hash(*seed, "run") % 900)
    status = "RUNNING" if finished > key.now else status
    results = {eqp: {"COMPLETED": "COMPLETED", "FAILED": "FAILED", "RUNNING": "RUNNING"}.get(
        status, "FAILED" if index % 2 == 0 else "COMPLETED") for index, eqp in enumerate(members)}
    if status == "PARTIAL_FAILED" and len(members) == 1:
        status = "FAILED"
    known = _equipment(key, members[0])
    common = {"deployKey": number, "deployName": f"DP{number}-{known['model']}", "createdAt": _text(created)}
    targets = [_item(f"deploy:{number}:{eqp}", **common, target__eqpId=eqp, target__status=result,
                     target__errorCode="DEPLOY_APPLY_FAILED" if result == "FAILED" else None,
                     target__errorMessage=f"적용 응답이 없습니다 (순번 {_hash(*seed, eqp, 'error') % 900_000 + 100_000})"
                     if result == "FAILED" else None)
               for eqp, result in results.items() if scope in {ALL, eqp}]
    counted = list(results.values())
    return targets[::-1] + [_item(
        f"deploy:{number}", **common, deployStatus=status, modelName=known["model"], modelVersion=known["version"],
        businessJarName=f"business-{known['model'].lower()}-{number}.jar", startedAt=_text(started),
        finishedAt=None if status == "RUNNING" else _text(finished), targets__total=len(counted),
        targets__completed=counted.count("COMPLETED"), targets__failed=counted.count("FAILED"))]


def _quarantine(key, scope):
    rows = []
    asked = tuple(name for name in key.names("quarantineReason") if _hash(key.seed, name) % 2)
    for eqp in (_everyone(key) if scope == ALL else (scope,)):
        seed = (key.seed, eqp, "quarantine")
        if _hash(*seed) % 3:
            continue
        _, _, code, why = _pick(_FAILURES, *seed, "failure")
        code = asked[0] if asked and _hash(*seed, "asked") % 2 else code if code not in key.names("quarantineReason") else "INVALID_INPUT"
        when = (key.now - timedelta(seconds=900 + _hash(*seed, "when") % 1_000_000)).replace(microsecond=0)
        rows.append((when, _item(f"quarantine:{eqp}", eqpId=eqp, quarantinedAt=_text(when), reasonCode=code,
                                 reasonMessage=f"{why} (순번 {_hash(*seed, 'seq') % 900_000 + 100_000})")))
    return _newest(rows)


def _repair_tasks(key, scope):
    rows, asked = [], tuple(name for name in key.names("task") if _hash(key.seed, name) % 2)
    for eqp in (_everyone(key) if scope == ALL else (scope,)):
        seed = (key.seed, eqp, "repair")
        for index in range(_pick((0, 0, 1, 2), *seed)):
            when = (key.now - timedelta(seconds=900 + _hash(*seed, index) % 1_500_000)).replace(microsecond=0)
            task = f"rt-{when.astimezone(KST):%Y%m%d}-{_hash(*seed, index, 'task') % 900 + 100}"
            rows.append((when, _item(
                task, taskId=task, eqpId=eqp, createdAt=_text(when), commandType=_pick(("EQP_START", "EQP_END"), *seed, index, "c"),
                repairAction=_pick(("DB_RESTORE", "RUNTIME_CREATE", "RUNTIME_DELETE", "JAR_RELOAD"), *seed, index, "action"),
                errorCode="RUNTIME_APPLY_FAILED", errorMessage=f"적용 결과를 받지 못했습니다 (순번 {_hash(*seed, index, 'e') % 900_000 + 100_000})")))
    for name in asked:
        eqp = _pick(_everyone(key), key.seed, name)
        when = (key.now - timedelta(days=4)).replace(microsecond=0)
        if scope in {ALL, eqp}:
            rows.append((when, _item(name, taskId=name, eqpId=eqp, createdAt=_text(when), commandType="EQP_START",
                                     repairAction="RUNTIME_UPDATE", errorCode="RUNTIME_APPLY_FAILED",
                                     errorMessage="적용 결과를 받지 못했습니다")))
    return _newest(rows)


def _code(key, symbol):
    if _hash(key.seed, "code", symbol) % 6 == 0:
        return ()
    rows = []
    owner = symbol if symbol[:1].isupper() and not symbol.isupper() else f"Source{_hash(key.seed, symbol) % 9_000 + 1_000}"
    for index in range(1 + _hash(key.seed, symbol, "files") % 3):
        repository = _pick(("nori-tc-gateway", "nori-tc-business", "nori-tc-ui-backend"), key.seed, symbol, index)
        path = f"src/main/java/com/nori/tc/{owner if index == 0 else f'{owner}Part{index}'}.java"
        line = 11 + _hash(key.seed, symbol, index, "line") % 800
        rows.append(_item(f"{repository}:{path}:{line}", repository=repository, path=path, startLine=line, endLine=line + 2,
                          commit=f"{_hash(key.seed, repository):016x}"[:12],
                          snippet=f"// {owner}\nvoid use{index}() {{\n    handle(\"{symbol}\");\n}}"))
    return tuple(rows)


def _code_file(key, file):
    """파일 하나를 40줄씩 나눈 조각입니다. 줄 범위를 말했으면 그 줄만 줍니다."""
    path, _, lines = file.partition("#L")
    repository, _, path = path.rpartition(":")
    if _hash(key.seed, "file", path) % 6 == 0:
        return ()
    repository = repository or _pick(("nori-tc-gateway", "nori-tc-business", "nori-tc-ui-backend"), key.seed, path)
    total = 60 + _hash(key.seed, path, "total") % 200
    first, last = (int(part) for part in lines.split("-L")) if "-L" in lines else (int(lines), int(lines)) if lines else (1, total)
    return tuple(_item(f"{repository}:{path}:{start}", repository=repository, path=path, startLine=start, endLine=end, totalLines=total,
                       commit=f"{_hash(key.seed, repository):016x}"[:12], snippet="\n".join(f"call{line}();" for line in range(start, end + 1)))
                 for start in range(first, min(last, total) + 1, 40) for end in [min(start + 39, last, total)])


def _searched(rows, text):
    """낱말이 모두 든 로그입니다. 수준과 서비스는 찾는 곳이 아닙니다."""
    words = [word.casefold() for word in text.split("\n")]
    fields = ("message", "eventCode", "exceptionType", "logger", "traceId")
    return tuple(item for item in rows if all(any(word in (item.values.get(field) or "").casefold() for field in fields) for word in words))


_ENTITY = {"tc.eqp.getConnectionState": _connection, "tc.eqp.getOperationalSnapshot": _operational,
           "tc.eqp.readRegistration": _registration, "tc.model.read": _model, "tc.model.flows": _flow_rows,
           "tc.demo.scenarios": _demo, "tc.eqp.readParameters": _parameters, "tc.eqp.readPorts": _ports,
           "tc.eqp.overview": _overview, "tc.eqp.quarantine": _quarantine, "tc.eqp.repairTasks": _repair_tasks,
           "tc.traces.read": _trace, "tc.code.search": _code, "tc.code.read": _code_file}
_TIMED = {"tc.commLogs.search": _comm_logs, "tc.dlq.list": _dlq, "tc.deploys.history": _deploys, "tc.logs.errors": _error_logs,
          "tc.logs.service": _service_logs, "tc.logs.equipment": _equipment_logs, "tc.traces.search": _trace_search}
_SEARCHED = {"tc.logs.searchErrors": "tc.logs.errors", "tc.logs.searchService": "tc.logs.service", "tc.logs.searchEquipment": "tc.logs.equipment"}


@lru_cache(maxsize=4_096)
def _complete(key, tool, arguments):
    given = dict(arguments)
    if tool == "tc.auth.myPermissions":
        return _permissions(key)
    target = given[TOOLS[tool][0][0]]
    if tool in _ENTITY:
        return _ENTITY[tool](key, target)
    if tool in _SEARCHED:
        return _searched(_complete(key, _SEARCHED[tool], tuple((name, value) for name, value in arguments if name != "text")), given["text"])
    # 기준 시각보다 나중에 일어난 기록은 없습니다
    return _TIMED[tool](key, target, _instant(given["from"]), min(_instant(given["to"]), key.now))
