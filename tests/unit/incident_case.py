"""운영에서 실제로 난 모양의 로그로 원인 조사를 끝까지 돌리는 가짜 TC입니다. 등록은 운영 파일(tc.yaml)을 그대로 씁니다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

from conftest import TC_TOOLS, workflow

from nori_ai_broker import execution
from nori_ai_broker.answers import answer_draft, build_result
from nori_ai_broker.authorization import Scope
from nori_ai_broker.host import QueryResult

TC = workflow("tc")
JOB = {"id": UUID(int=21), "revision": "rev", "owner_system": "TC"}
DAY = ["2026-12-24T15:00:00Z", "2026-12-25T15:00:00Z"]
SERVICES = ("tc-gateway", "tc-business", "tc-ui-backend")
SEARCHES = ("tc.logs.errors", "tc.logs.service", "tc.logs.equipment")
LIMIT = 100  # 응답 한 건에 담는 항목의 수입니다. 요약 항목도 하나로 셉니다


def at(clock, milliseconds=0):
    """한국 시각 12월 25일의 시각입니다."""
    hour, minute, second = map(int, clock.split(":"))
    moment = datetime(2026, 12, 24, 15, tzinfo=UTC) + timedelta(hours=hour, minutes=minute, seconds=second, milliseconds=milliseconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def log(service, when, level, message, *, code=None, fault=None, trace=None, logger=None, eqp=None):
    return {"service": service, "occurredAt": when, "level": level, "message": message, "eventCode": code, "exceptionType": fault, "traceId": trace,
            "logger": logger, "eqp": eqp}


TIMED_OUT = "io.lettuce.core.RedisCommandTimeoutException: Command timed out after 1 second(s)"
EXECUTOR = "com.nori.tc.common.coordination.script.CoordinationScriptExecutor.execute"


def unanswered(first, *path):
    """Redis가 제한 시간 안에 답하지 않아 난 예외의 기록입니다. 공통 함수가 잡아 다시 던집니다."""
    frames = "".join(f"\n\tat {place}" for place in path)
    return (f"{first}\ncom.nori.common.delivery.error.CoordinationUnavailableException: Redis coordination script execution failed"
            f"\n\tat {EXECUTOR}(CoordinationScriptExecutor.java:64){frames}\nCaused by: {TIMED_OUT}\n\tat {EXECUTOR}(CoordinationScriptExecutor.java:62)")


def redis_incident(clock, number):
    """Redis 응답이 늦어 세 서비스가 스스로 멈춘 사건 하나입니다. 세션 번호와 걸린 시간은 사건마다 다릅니다."""
    def session(service):
        return f"{service}:14f508b4-193c-4561-9173-a6c1f253971{number}:203b1b44-8adf-4bd9-a0ff-c1e8cd6b3b2{number}"

    gateway, reason = session("tc-gateway"), "reason=HEARTBEAT_REDIS_UNCERTAIN"
    return [
        log("tc-gateway", at(clock, 100), "ERROR", unanswered(
            f"GW_COORDINATION_SELF_FENCE. sessionId={gateway}, {reason}",
            "com.nori.tc.common.coordination.store.MembershipRedisStore.renewHeartbeat(MembershipRedisStore.java:114)",
            "com.nori.tc.gateway.core.coordination.GatewayCoordinationRuntime.heartbeatOnce(GatewayCoordinationRuntime.java:129)"),
            code="GW_COORDINATION_SELF_FENCE", fault="io.lettuce.core.RedisCommandTimeoutException", logger="c.n.t.g.c.c.GatewayCoordinationRuntime"),
        log("tc-gateway", at(clock, 101), "ERROR", f"GW_SESSION_FENCED. sessionId={gateway}, previousState=ACTIVE_SYNCED, {reason}", code="GW_SESSION_FENCED"),
        log("tc-gateway", at(clock, 105), "ERROR", f"GW_SELF_FENCE_QUIESCED. {reason}, closedChannels={number}, elapsedMs={number}, budgetMs=2000", code="GW_SELF_FENCE_QUIESCED"),
        log("tc-gateway", at(clock, 106), "ERROR", f"Triggering process exit for self-restart. {reason}"),
        log("tc-gateway", at(clock, 3000), "WARN",
            f"GW_COORDINATION_DEREGISTER_FAILED. sessionId={gateway}\ncom.nori.common.delivery.error.CoordinationUnavailableException: Redis ZREM failed: tc:coord:v1:members:tc-gateway"
            "\n\tat com.nori.tc.common.coordination.script.CoordinationScriptExecutor.removeFromSortedSet(CoordinationScriptExecutor.java:152)"
            "\nCaused by: java.lang.IllegalStateException: LettuceConnectionFactory has been STOPPED. Use start() to initialize it",
            code="GW_COORDINATION_DEREGISTER_FAILED", fault="java.lang.IllegalStateException"),
        log("tc-business", at(clock, 400), "ERROR", unanswered(
            f"BIZ_COORDINATION_HEARTBEAT_FAILED. sessionId={session('tc-business')}",
            "com.nori.tc.business.core.coordination.BusinessCoordinationRuntime.heartbeat(BusinessCoordinationRuntime.java:148)"),
            code="BIZ_COORDINATION_HEARTBEAT_FAILED", fault="io.lettuce.core.RedisCommandTimeoutException"),
        log("tc-ui-backend", at(clock, 700), "ERROR", unanswered(
            f"UI_COORDINATION_SELF_FENCED. sessionId={session('tc-ui-backend')}, reason=HEARTBEAT_UNCERTAIN",
            "com.nori.tc.ui.core.coordination.UiCoordinationRuntime.heartbeatOnce(UiCoordinationRuntime.java:158)"),
            code="UI_COORDINATION_SELF_FENCED", fault="io.lettuce.core.RedisCommandTimeoutException"),
    ]


HEARTBEAT = """    void heartbeatOnce() {
        final boolean renewed;
        try {
            renewed = membershipPort.renew(
                    session, properties.getProtocolVersion(), properties.getHeartbeatTtlMs(),
                    System.currentTimeMillis());
        } catch (final RuntimeException ex) {
            /*
             * §9.3 — Redis 응답이 timeout/unknown 이면 성공으로 추정하지 않고 즉시 self-fence 한다.
             * 누적 임계 유예는 lease 만료 뒤에도 처리를 계속하게 만드는 정확한 원인이다.
             */
            fenceNow("HEARTBEAT_REDIS_UNCERTAIN", ex);
            return;
        }"""
BUSINESS_HEARTBEAT = """        } catch (RuntimeException ex) {
            // Redis 불확실성은 처리 권한 상실로 취급한다 — 첫 불확실성에서 fence 한다(§9.3).
            session.fence("HEARTBEAT_REDIS_UNCERTAIN");"""
RENEW = """    public boolean renewHeartbeat(final String key) {
        return scripts.execute(RENEW, List.of(key));
    }"""


def piece(repository, path, line, snippet):
    return {"repository": repository, "path": path, "startLine": line, "snippet": snippet}


CODE = {
    "HEARTBEAT_REDIS_UNCERTAIN": [
        piece("nori-tc-business", "core/coordination/BusinessCoordinationRuntime.java", 168, BUSINESS_HEARTBEAT),
        piece("nori-tc-gateway", "core/coordination/GatewayCoordinationRuntime.java", 126, HEARTBEAT)],
    "com.nori.tc.common.coordination.store.MembershipRedisStore.renewHeartbeat": [piece("nori-tc-common", "store/MembershipRedisStore.java", 113, RENEW)],
}
REDIS = [row for number, clock in enumerate(("02:09:17", "03:46:08", "15:22:21"), 1) for row in redis_incident(clock, number)]


def nested(values):
    found = {}
    for path, value in values.items():
        if value is not None:
            *parents, name = path.split(".")
            place = found
            for parent in parents:
                place = place.setdefault(parent, {})
            place[name] = value
    return found


class Tc:
    """로그·코드·추적·DLQ를 도구의 계약대로 돌려줍니다. `refused`는 {도구: 상태}이고 `cut`은 뒤쪽만 읽힌 도구입니다."""

    def __init__(self, logs=(), *, code=CODE, spans=(), dlq=(), refused=None, places=12):
        self.logs, self.code, self.spans, self.dlq, self.refused, self.places = list(logs), code, list(spans), list(dlq), refused or {}, places
        self.sent, self.held = [], []

    def _rows(self, tool, resource, period):
        def inside(row, name):
            return period[0] <= row[name] < period[1] if len(row[name]) == len(period[0]) else at_least(period[0], row[name]) and not at_least(period[1], row[name])

        if tool in SEARCHES:
            found = [row for row in self.logs if inside(row, "occurredAt") and (row["eqp"] == resource if tool == "tc.logs.equipment" else resource in {"ALL", row["service"]})
                     and (tool != "tc.logs.errors" or row["level"] in {"WARN", "ERROR", "FATAL"})]
            return [{name: value for name, value in row.items() if name != "eqp"} for row in sorted(found, key=lambda row: row["occurredAt"], reverse=True)]
        if tool == "tc.dlq.list":
            return sorted((row for row in self.dlq if inside(row, "entry.occurredAt")), key=lambda row: row["entry.occurredAt"], reverse=True)
        return {"tc.code.search": self.code.get(resource, []), "tc.traces.read": [row for row in self.spans if row["trace"] == resource]}.get(tool, [])

    def respond(self, tool, resource, period):
        if status := self.refused.get(tool):
            return QueryResult(status, (), ())
        rows, contract = self._rows(tool, resource, period), TC_TOOLS[tool]
        summed, kept = tool in {"tc.logs.errors", "tc.dlq.list"} and bool(rows), rows[:LIMIT - 1]
        items = [{"ref": f"{tool}:{resource}:{index}", "values": {name: value for name, value in row.items() if value is not None and name != "trace"}} for index, row in enumerate(kept)]
        if summed:
            clock = "entry.occurredAt" if tool == "tc.dlq.list" else "occurredAt"
            items.append({"ref": "summary", "values": {"total.count": len(rows), "total.firstAt": rows[-1][clock], "total.lastAt": rows[0][clock]}})
        scopes = [Scope.for_resource(tool, resource, contract, item["ref"], path) for item in items for path in item["values"]] or [Scope.for_resource(tool, resource, contract)]
        cut = len(kept) < len(rows)
        return QueryResult("PARTIAL" if cut else "SUCCESS" if items else "EMPTY", tuple({"ref": item["ref"], "values": nested(item["values"])} for item in items),
                           tuple(scopes), missing_fields=("truncatedItems",) if cut else ())

    async def reserve(self, _store, _job, _rules, _need, position, request, _waiting):
        if len(self.held) >= self.places:
            return "CALL_LIMIT"
        self.held.append(position)
        return None

    async def call(self, _store, _job, _rules, _need, _position, request):
        resource = next(iter(request["arguments"].values()))
        self.sent.append((request["tool"], resource, request["period"]))
        return self.respond(request["tool"], resource, request["period"]).stored()

    def ask(self, monkeypatch, intent, target, period=DAY):
        """조사 하나를 끝까지 돌린 (요구, 답)입니다."""
        rule = TC.intents[intent]
        item = {"id": "00000000-0000-5000-8000-000000000001", "index": 1, "intent": intent, "outputs": [next(iter(rule.outputs))], "missingOutputs": [], "dependsOn": [],
                "operation": None, "planTargets": [target], "error": None,
                "inputs": [{"target": target, "period": list(period), "output": None, "error": None, "refScopes": [], "refDocuments": [], "role": None}]}
        monkeypatch.setattr(execution, "_execute_call", self.call)
        monkeypatch.setattr(execution, "_reserve_call", self.reserve)
        question = f"오늘 {target}에서 난 오류의 원인을 조사해 주세요."
        need = asyncio.run(execution._execute_need(None, JOB, TC, item | {"requirements": [item]}, {}, question))
        gathered = {"error": None, "requirements": [need], "hasFacts": bool(need["facts"])}
        return need, build_result(gathered, answer_draft(JOB, gathered, TC, question), [])


def at_least(edge, value):
    return datetime.fromisoformat(value) >= datetime.fromisoformat(edge[:26].rstrip("Z") + "+00:00")


# 흐름의 모양이 다른 자료

RESET = "java.net.SocketException: Connection reset"


def channel_error(clock, port):
    """연결이 끊길 때마다 되풀이되는 한 종류의 오류입니다. 채널 번호와 주소는 매번 다릅니다."""
    return log("tc-gateway", at(clock), "WARN", f"[EQP-CH] Channel error. channel=[id: 0x{port:08x}, L:/10.0.0.5:9000 - R:/10.0.0.9:{port}]\n{RESET}\n\tat java.base/sun.nio.ch.SocketChannelImpl.read(SocketChannelImpl.java:434)",
               fault="java.net.SocketException")


CHANNELS = [channel_error(f"{hour:02d}:05:00", 50000 + hour) for hour in range(6)]
RESOLVED = [log("tc-ui-backend", at(f"{hour:02d}:10:00"), "WARN",
                "Resolved [org.springframework.web.HttpRequestMethodNotSupportedException: Request method 'GET' is not supported]") for hour in range(4)]
# 순서는 있으나 서로 이어진다는 값이 없는 기록입니다
UNLINKED = [
    log("tc-business", at("09:00:00"), "ERROR", "Rule cache refresh failed\njava.lang.IllegalStateException: cache is closed\n\tat com.nori.tc.business.rule.RuleCache.refresh(RuleCache.java:41)",
        code="BIZ_RULE_CACHE_FAILED", fault="java.lang.IllegalStateException"),
    log("tc-business", at("09:00:04"), "ERROR", "Message handling failed\njava.lang.NullPointerException: rule is null\n\tat com.nori.tc.business.flow.Handler.handle(Handler.java:77)",
        code="BIZ_HANDLE_FAILED", fault="java.lang.NullPointerException"),
]
# 첫 오류 바로 앞에 관련된 기록과 관련 없는 기록이 있는 때입니다
LEADING = [
    log("tc-gateway", at("15:22:19"), "INFO", "Lease refreshed. sessionId=tc-gateway:14f508b4-193c-4561-9173-a6c1f2539713:203b1b44-8adf-4bd9-a0ff-c1e8cd6b3b23, leaseMs=15000", logger="c.n.t.g.c.LeaseKeeper"),
    log("tc-gateway", at("15:22:20"), "INFO", "Metrics exported. count=42", logger="c.n.t.g.m.MetricsExporter"),
]

TRACE = "5b8aa5a2d2c872e8321cf37308d69df2"
STORE_FAILED = "org.postgresql.util.PSQLException: ERROR: deadlock detected"
EQUIPMENT_LOGS = [
    log("tc-business", at("10:00:00", 200), "ERROR", f"RULE_STORE_FAILED. eqp=TEST001\norg.springframework.dao.CannotAcquireLockException: could not execute statement"
        f"\n\tat com.nori.tc.business.store.RuleStore.save(RuleStore.java:88)\nCaused by: {STORE_FAILED}\n\tat com.nori.tc.business.store.RuleStore.save(RuleStore.java:80)",
        code="RULE_STORE_FAILED", fault="org.postgresql.util.PSQLException", trace=TRACE, eqp="TEST001"),
]
EQUIPMENT_DLQ = [{"entry.occurredAt": at("10:00:01"), "entry.messageName": "S6F11", "entry.stage": "RULE", "entry.reasonCode": "RULE_STORE_FAILED",
                  "entry.reasonMessage": "could not execute statement", "entry.traceId": TRACE}]
EQUIPMENT_SPANS = [{"trace": TRACE, "service": "tc-business", "startedAt": at("10:00:00", 100), "operation": "rule.store", "durationMs": 95, "status": "ERROR", "errorMessage": STORE_FAILED}]
STORE_CODE = {"RULE_STORE_FAILED": [piece("nori-tc-business", "store/StoreErrors.java", 12, """    /** 규칙 결과를 저장하지 못했다. 같은 LOT을 두 작업이 함께 고치면 난다. */
    public static final String RULE_STORE_FAILED = "RULE_STORE_FAILED";""")]}
