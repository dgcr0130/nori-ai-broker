"""대상 유형이 여럿인 시험용 등록입니다. 운영 등록과 상관없이 등록 형식만으로 기능이 도는지 확인합니다."""

import json

from nori_ai_broker.registration import HostRegistration, ToolContract, WorkflowRegistration, _workflow


PERIOD = ",from:instant,to:instant"
LOG = "eventCode:string,message:string,occurredAt:instant"
TOOLS = {
    "wide.connection": ToolContract("eqp:string", "state:string", frozenset({"EQP_READ"})),
    "wide.model": ToolContract("eqp:string", "mesName:string,secsName:string,socketName:string", frozenset({"EQP_READ"})),
    "wide.quarantine": ToolContract("scope:string", "eqpId:string,reasonCode:string", frozenset({"DLQ_READ"})),
    "wide.errors": ToolContract(f"service:string{PERIOD}", LOG, frozenset({"LOG_READ"})),
    "wide.failures": ToolContract(f"service:string{PERIOD}", "name:string,occurredAt:instant,total.count:integer,"
                                  "total.firstAt:instant,total.lastAt:instant", frozenset({"LOG_READ"})),
    "wide.serviceLogs": ToolContract("service:string", LOG, frozenset({"LOG_READ"})),
    "wide.overview": ToolContract("scope:string", "eqpIds:strings,lineCodes:strings", frozenset({"EQP_READ"})),
    "wide.trace": ToolContract("trace:string", "operation:string,traceId:string", frozenset({"TRACE_READ"})),
    "wide.code": ToolContract("symbol:string", "path:string", frozenset({"CODE_READ"})),
}
IDENTIFIERS = {
    "EQP": {
        "explicit": r"(?<![a-zA-Z0-9_-])(?:[A-Z][A-Z0-9]*[_-][A-Z0-9][A-Z0-9_-]{0,62}|(?<=[\"“])[^\n\"”]{1,64}(?=[\"”])"
                    r"|[가-힣]{2,64}(?=\s+(?:설비|장비)))",
        "reference": r"(?=.*\S)[^\x00-\x1f\x7f]{1,64}",
    },
    "SERVICE": {
        "explicit": r"(?<![\w-])tc-(?:gateway|business|ui-backend)(?![\w-])",
        "reference": r"tc-(?:gateway|business|ui-backend)",
        "aliases": {
            "tc-gateway": ["게이트웨이", "gateway", "TC Gateway"],
            "tc-business": ["비즈니스", "business"],
            "tc-ui-backend": ["백엔드", "화면 서버"],
        },
    },
    "LINE": {
        "explicit": r"(?<![\w-])LINE-[A-Z0-9]+(?![\w-])",
        "reference": r"ALL|LINE-[A-Z0-9]+",
        "aliases": {"ALL": ["전체 라인", "모든 라인"]},
    },
    "TRACE": r"(?<![0-9a-zA-Z])[0-9a-f]{16,32}(?![0-9a-zA-Z])",
    # 등록 정규식은 대소문자를 가리지 않고 쓰이므로 낱말 모양을 볼 때는 그 자리에서 끕니다.
    "SYMBOL": r"(?<![\w.-])(?-i:[A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+)(?![\w-])",
}


def output(path: str, description: str, *matches: str, kind: str = "string", evidence: str = "row") -> dict[str, object]:
    return {"path": None if evidence == "count" else path, "kind": kind, "unit": "건" if evidence == "count" else kind,
            "cardinality": "single" if evidence == "count" else "multiple", "selectors": [], "evidence": evidence,
            "description": description, "matches": list(matches)}


def intent(tool: str, target: str, description: str, matches: str, outputs: dict[str, object], *, period: bool = False,
           operations: tuple[str, ...] = (), **extra: object) -> dict[str, object]:
    return {"action": "READ", "description": description, "targetType": target, "periodRequired": period,
            "fields": ["target", "period"] if period else ["target"], "operations": list(operations), "matches": [matches],
            "tool": tool, "document": None, "source": tool, "resourceArgument": TOOLS[tool].input_schema.split(":")[0],
            "maxMinutes": 44640, "maxOffset": 1440, "outputs": outputs, **extra}


def raw() -> dict[str, object]:
    return {
        "timezone": "Asia/Seoul",
        "limits": {"needs": 4, "tools": 12, "perTool": 3, "supplements": 0, "searchRounds": 0},
        "comparison": "serial",
        "identifiers": json.loads(json.dumps(IDENTIFIERS)),
        "intents": {
            "connection": intent("wide.connection", "EQP", "설비의 연결 상태를 읽습니다.", r"연결\s*상태|상태",
                                 {"state": output("state", "연결 상태")}),
            "model": intent("wide.model", "EQP", "모델에 정의된 메시지를 읽습니다.", r"(?:SECS|SOCKET|MES)\s*메시지", {
                "secs": output("secsName", "SECS 메시지", "SECS"), "socket": output("socketName", "SOCKET 메시지", "SOCKET"),
                "mes": output("mesName", "MES 메시지", "MES")}, mixedRows=True),
            "quarantine": intent("wide.quarantine", "EQP", "격리된 설비를 읽습니다.", r"격리",
                                 {"reason": output("reasonCode", "격리 사유")}, defaultTarget="ALL"),
            "errors": intent("wide.errors", "SERVICE", "서비스의 에러 로그를 읽습니다.", r"에러\s*(?:로그|건수)|에러", {
                "event": output("eventCode", "에러 이벤트", "에러\\s*로그"),
                "count": output("", "에러 건수", "건수", kind="integer", evidence="count")},
                period=True, operations=("COMPARE", "SUM", "DIFFERENCE"), defaultTarget="tc-business"),
            "serviceLogs": intent("wide.serviceLogs", "SERVICE", "서비스의 실행 로그를 읽습니다.", r"실행\s*로그",
                                  {"event": output("eventCode", "실행 이벤트")}),
            "overview": intent("wide.overview", "LINE", "라인별 설비 현황을 읽습니다.", r"현황",
                               {"eqps": output("eqpIds", "설비 목록", kind="strings")}, defaultTarget="ALL"),
            "trace": intent("wide.trace", "TRACE", "추적 하나의 처리 흐름을 읽습니다.", r"처리\s*흐름",
                            {"operation": output("operation", "처리 단계"), "traceId": output("traceId", "추적 ID", r"추적\s*ID")}),
            "code": intent("wide.code", "SYMBOL", "소스 코드의 위치를 찾습니다.", r"소스\s*위치|소스",
                           {"path": output("path", "소스 위치")}),
        },
        "contrasts": {"enabled": False, "pairs": {}},
    }


WIDE_DAY = "2026-12-01T00:00:00Z부터 2026-12-02T00:00:00Z까지"
SUMMARY = {"count": "total.count", "first": "total.firstAt", "last": "total.lastAt"}


def failures(**extra: object) -> dict[str, object]:
    """구간 전체를 센 요약 항목을 주는 도구의 의도입니다."""
    return intent("wide.failures", "SERVICE", "서비스의 장애 기록을 읽습니다.", r"장애\s*(?:기록|건수)|장애", {
        "name": output("name", "장애 이름", r"장애\s*기록"),
        "at": output("occurredAt", "장애 발생 시각", r"발생\s*시각", kind="instant", evidence="complete")
        | {"selectors": ["ONLY", "EARLIEST", "LATEST"]},
        "count": output("", "장애 건수", "건수", kind="integer", evidence="count"),
    }, period=True, operations=("COMPARE", "SUM", "DIFFERENCE"), defaultTarget="tc-gateway", **{"summary": SUMMARY, **extra})


def with_failures(**extra: object) -> WorkflowRegistration:
    value = raw()
    value["intents"]["failures"] = failures(**extra)
    return load(value)


def load(value: dict[str, object]) -> WorkflowRegistration:
    data = json.dumps(value, ensure_ascii=False).encode()
    return _workflow(data, HostRegistration("", "", "", "", "", 8, "", TOOLS))[0]
