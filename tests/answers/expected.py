"""문항의 정답 분류와 가상 공장만으로 답에 있어야 할 것과 있으면 안 되는 것을 계산합니다.

제품과 같은 결함을 함께 갖지 않도록 broker 코드를 쓰지 않습니다. 기간·대상·세부 조건도 여기서 따로 읽습니다.
"""

from __future__ import annotations

import csv
import re
from calendar import monthrange
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

from world import ALL, KST, NOW, PERMISSIONS, SERVICES, SUMMARY, TOOLS, Item, Response, World

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
QUESTIONS = ROOT / "docs" / "tc-classification-questions"
SEALED = ROOT / "tests" / "fixtures" / "understanding" / "sealed_questions.tsv"
DOCUMENT_INTENTS = frozenset({"howTo", "explain", "adminHowTo"})
FIXED_INTENTS = frozenset({"OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY", "GENERAL_HELP"})
MAX_NEEDS = 4
MAX_OFFSET = 1_440
LISTED = 40  # 이보다 긴 목록은 모든 행 대신 일부 행과 전체 건수(또는 생략 표시)를 요구합니다


class Unreadable(ValueError):
    """정답표의 표기를 자동으로 읽지 못했습니다. 이 문항은 자동 채점하지 않습니다."""


# ---------------------------------------------------------------- 산출물 표

@dataclass(frozen=True)
class Column:
    path: str
    kind: str  # text state number ms time bool list long
    label: str  # 답에서 이 값을 가리키는 말(정규식)


def _columns(text):
    return {name: Column(path, kind, label) for name, path, kind, label in
            (line.split(maxsplit=3) for line in text.strip().splitlines())}


OUTPUTS: Mapping[str, tuple[str, Mapping[str, Column]]] = MappingProxyType({
    "connection": ("tc.eqp.getConnectionState", _columns("""
        connectionState runtimeState.connectionState state 연결|접속|링크|온라인|붙""")),
    "operational": ("tc.eqp.getOperationalSnapshot", _columns("""
        operationalState runtimeState.eqpState state 운영|가동|상태
        lotStatus lotStatus state LOT|로트|Lot|lot
        activeWorks activeWorks list 작업|work
        lotId currentLot.lotId text LOT|로트|Lot|lot
        carrierId currentLot.carrierId text 캐리어|carrier|Carrier
        controlState runtimeState.controlState state 제어|control
        desiredState runtimeState.desiredState state 희망|desired|목표""")),
    "registration": ("tc.eqp.readRegistration", _columns("""
        ip eqpIp text IP|아이피|주소
        port eqpPort number 포트|port|Port
        commInterface commInterface state 통신|방식|인터페이스|Interface
        commMode commMode state 모드|mode|Mode|ACTIVE|PASSIVE
        enabled enabled bool 사용|활성|enabled
        isDev isDev bool 개발|dev|Dev
        lineCode line.lineCode text 라인|line|Line
        lineName line.lineName text 라인|line|Line
        modelName model.modelName text 모델|model|Model
        modelVersion model.modelVersion text 버전|version
        modelStatus model.status state 상태|status
        appliedParamVersion appliedParamVersion text 파라미터|버전
        gatewayJar gatewayJar.jarFileName text JAR|jar|Jar
        businessJar businessJar.jarFileName text JAR|jar|Jar
        routePartition routePartition number 파티션|partition
        deviceId hsms.deviceId number 디바이스|device|Device
        t3 hsms.t3Timeout number T3|t3
        t5 hsms.t5Timeout number T5|t5
        t6 hsms.t6Timeout number T6|t6
        t7 hsms.t7Timeout number T7|t7
        t8 hsms.t8Timeout number T8|t8
        linkTestEnabled hsms.linkTestEnabled bool 링크|[Ll]ink
        linkTestInterval hsms.linkTestInterval number 링크|주기|[Ll]ink
        maxMsgBytes hsms.maxMsgBytes number 메시지|크기|바이트|[Mm]ax
        socketType socket.socketProtocolType text 소켓|타입|방식|[Tt]ype
        charset socket.charset text 문자|charset|인코딩
        heartbeatEnabled socket.heartbeatEnabled bool 하트비트|[Hh]eartbeat
        heartbeatInterval socket.heartbeatInterval number 하트비트|주기|[Hh]eartbeat
        keepAliveEnabled socket.keepAliveEnabled bool [Kk]eep|킵
        maxFrameSize socket.maxFrameSizeBytes number 프레임|[Ff]rame
        readTimeout socket.readTimeout number 읽기|[Rr]ead|수신
        writeTimeout socket.writeTimeout number 쓰기|[Ww]rite|송신
        plcProtocol plc.plcProtocol text 프로토콜|[Pp]rotocol
        plcTransport plc.transport text 전송|[Tt]ransport
        plcUnitId plc.unitId number 유닛|[Uu]nit
        pollGroups plc.enabledPollGroups list 폴링|그룹|[Pp]oll
        pollTimeout plc.pollTimeoutMs number 폴링|[Pp]oll|타임아웃
        reconnectMaxRetries plc.reconnectMaxRetries number 재연결|재시도|횟수
        logLevel logPolicy.logLevel text 로그|레벨
        logPath logPolicy.logPath text 로그|경로
        logRetentionDays logPolicy.logRetentionDays number 보관|보존|일""")),
    "modelDefinition": ("tc.model.read", _columns("""
        secsMessage row.secsMsgName text SECS|secs
        socketMessage row.socketMsgName text SOCKET|Socket|socket|소켓
        mesMessage row.mesMsgName text MES|mes
        modelParameter row.paramName text 파라미터
        modelParameterValue row.paramValue text 파라미터|값
        maker maker text 제조|[Mm]aker
        definedModelVersion modelVersion text 버전|version
        definedModelStatus status state 상태|status""")),
    "permissions": ("tc.auth.myPermissions", _columns("permissionCodes permissionCodes list 권한")),
    "demoScenario": ("tc.demo.scenarios", _columns("""
        runId runId text 실행|run
        scenarioId scenarioId text 시나리오|scenario
        mode mode state 모드|mode
        runState runState state 상태|결과|state
        createdAt createdAt time 시각|생성|시간|날짜""")),
    "flows": ("tc.model.flows", _columns("""
        workflowName identity.workflowName text 작업|업무|Flow|흐름|워크
        messageName identity.messageName text 메시지""")),
    "communications": ("tc.commLogs.search", _columns("""
        communications messageName text 통신|메시지|기록|내역
        occurredAt occurredAt time 통신|시각|시간|기록
        count total.count number 통신|건수|기록
        direction direction state 방향|송신|수신|RECV|SEND
        payload payload long 본문|내용
        commSource source state 출처|Gateway|Business|게이트웨이|비즈니스""")),
    "dlq": ("tc.dlq.list", _columns("""
        entries entry.reasonCode text DLQ|항목|사유|실패|큐
        reasonMessage entry.reasonMessage long 사유|DLQ|문구|이유
        failedMessage entry.messageName text 메시지|실패|DLQ
        failedAt entry.occurredAt time 시각|실패|DLQ|시간
        failedStage entry.stage text 단계|DLQ
        dlqTraceId entry.traceId text 추적|DLQ|trace
        dlqSource source state 출처|DLQ|게이트웨이|비즈니스|Gateway|Business
        dlqCount total.count number DLQ|건수|실패""")),
    "parameters": ("tc.eqp.readParameters", _columns("""
        paramName paramName text 파라미터
        paramValue paramValue text 파라미터|값
        paramVersion paramVersion text 버전
        currentlyApplied currentlyApplied bool 적용
        paramDescription description text 설명
        paramUpdatedAt updatedAt time 변경|수정|시각""")),
    "ports": ("tc.eqp.readPorts", _columns("""
        portId portId text 포트
        portState portState state 포트|상태
        portType portType state 유형|종류|포트
        portCarrierId carrierId text 캐리어|FOUP
        carrierState carrierState state 캐리어|상태
        carrierType carrierType state 캐리어|종류""")),
    "fleet": ("tc.eqp.overview", _columns("""
        totalCount total.count number 설비|대
        connectionSummary byConnection state 연결|설비
        stateSummary byEqpState state 운영|상태|설비
        interfaceSummary byInterface state 통신|설비|방식
        useSummary byUse state 사용|설비""")),
    "deployHistory": ("tc.deploys.history", _columns("""
        deployName deployName text 배포
        deployStatus deployStatus state 배포|상태|결과
        deployedAt startedAt time 배포|시각
        deployModel modelVersion text 배포|모델|버전
        deployJar businessJarName text 배포|JAR
        deployTarget target.eqpId text 배포|설비|대상
        deployTargetStatus target.status state 배포|결과|상태
        deployError target.errorMessage long 배포|오류|실패
        deployCounts targets.total number 배포|대상""")),
    "quarantine": ("tc.eqp.quarantine", _columns("""
        quarantinedEqp eqpId text 격리
        quarantineReason reasonCode text 격리|사유
        quarantinedAt quarantinedAt time 격리|시각""")),
    "repairTasks": ("tc.eqp.repairTasks", _columns("""
        repairTaskId taskId text 복구|[Rr]epair|작업
        repairEqp eqpId text 복구|[Rr]epair|설비
        repairAction repairAction state 복구|[Rr]epair|조치
        repairError errorMessage long 복구|[Rr]epair|오류
        repairCreatedAt createdAt time 복구|[Rr]epair|생성""")),
    "serverErrors": ("tc.logs.errors", _columns("""
        errorMessage message long 오류|경고|에러|로그
        exceptionType exceptionType text 예외|오류|에러
        errorCode eventCode text 코드|오류|에러
        errorAt occurredAt time 시각|오류|에러
        errorService service text 서비스|오류|에러
        errorCount total.count number 오류|경고|에러|건수""")),
    "serverLogs": ("tc.logs.service", _columns("""
        logMessage message long 로그
        logLevel level state 레벨|로그
        logAt occurredAt time 시각|로그""")),
    "equipmentLogs": ("tc.logs.equipment", _columns("""
        eqpLogMessage message long 로그|기록
        eqpLogLevel level state 레벨|로그
        eqpLogAt occurredAt time 시각|로그
        eqpLogService service text 서비스|로그""")),
    "trace": ("tc.traces.read", _columns("""
        spanOperation operation text 구간|추적
        spanService service text 서비스|구간
        spanDuration durationMs ms 시간|걸린|구간
        spanStatus status state 상태|오류|구간
        spanError errorMessage long 오류|실패|문구
        spanStartedAt startedAt time 시작|시각""")),
    "traceSearch": ("tc.traces.search", _columns("""
        tracedOperation operation text 요청|추적
        tracedDuration durationMs ms 시간|요청|추적
        tracedStatus status state 상태|요청|추적
        tracedId traceId text 추적|요청
        tracedAt startedAt time 시각|요청""")),
    "code": ("tc.code.search", _columns("""
        codeSnippet snippet long 코드|소스|찾
        codePath path text 파일|경로|코드|찾
        codeRepository repository text 저장소""")),
    "investigate": ("tc.commLogs.search", _columns("observations messageName text 통신|기록|관측")),
    "investigateService": ("tc.logs.errors", _columns("serviceObservations message long 오류|로그|기록")),
})
EQUIPMENT_INTENTS = frozenset(OUTPUTS) - {"permissions", "fleet", "serverErrors", "serverLogs", "trace", "traceSearch", "code",
                                          "investigateService"}
# 의도마다 조회하는 자료 자체의 이름입니다. 행이 하나도 없으면 물은 칸 대신 이 자료가 없다고 말해도 맞습니다.
SOURCES = {
    "connection": r"연결\s*(?:상태\s*)?(?:관측|기록|자료|정보)", "operational": r"운영\s*(?:상태\s*)?(?:관측|기록|자료|정보)|상태\s*(?:관측|자료|정보)",
    "registration": r"등록\s*(?:정보|자료|내역)|설비\s*등록", "modelDefinition": r"모델\s*(?:정의|자료|정보)|등록(?:된)?\s*모델", "permissions": r"권한",
    "demoScenario": r"데모|시뮬레이[터션]|시나리오|실행(?=\s*(?:기록|이력|내역|자료|[은는이가]))", "flows": r"[Ff]low|FLOW|플로우|워크\s*플로", "communications": r"통신(?!\s*(?:방식|모드|인터페이스|상태|연결))",
    "dlq": r"(?:DLQ|데드\s*레터)(?:\s*큐)?|큐|처리\s*실패", "parameters": r"파라미터", "ports": r"포트", "fleet": r"설비|장비", "deployHistory": r"배포", "quarantine": r"격리",
    "repairTasks": r"복구|리페어|[Rr]epair", "serverErrors": r"(?:오류|에러|경고|예외)(?:\s*(?:로그|기록))?", "serverLogs": r"(?:서버|서비스)?\s*로그",
    "equipmentLogs": r"로그|처리\s*기록", "trace": r"추적|트레이스|[Tt]race", "traceSearch": r"요청|추적|트레이스|[Tt]race", "code": r"코드|소스",
    "investigate": r"통신(?!\s*(?:방식|모드|인터페이스|상태|연결))", "investigateService": r"(?:오류|에러|경고|예외)(?:\s*(?:로그|기록))?",
}
# 원천의 상태값을 사람이 말하는 표현입니다.
STATE_WORDS = {
    "ONLINE": r"연결됨|(?<!미)연결[되돼](?!어\s*있지|\s*있지|지)[가-힣]*|연결된|온라인|접속됨|접속\s*(?:중|된)|(?:연결|접속)\s*(?:중|상태입니다)",
    "OFFLINE": r"연결\s*끊김|끊[어겼긴겨김]|오프라인|(?:연결|접속)(?:되지|이\s*되지|되어\s*있지|돼\s*있지)\s*않|미연결|미접속",
    "RUN": r"(?<![비미])가동(?!\s*(?:상태|여부|중지|정지))|운전\s*중|실행\s*중", "IDLE": r"대기|유휴", "DOWN": r"(?<!일시\s)(?<!일시)정지|다운|멈[춤췄추]|고장|비가동",
    "MAINTENANCE": r"정비|유지\s*보수", "SERVICE_UNAVAILABLE": r"서비스\s*불가|이용\s*불가|사용\s*불가", "PAUSE": r"일시\s*(?:정지|중지)",
    "MULTI": r"여러|복수|다수|둘\s*이상", "UNKNOWN": r"알\s*수\s*없|미확인|불명|확인되지\s*않", "ACTIVE": r"진행|활성|처리\s*중|능동|액티브",
    "ENDED": r"종료|완료|끝", "ONCE": r"1회|한\s*번|단일|일회", "LOOP": r"반복|루프", "STEP": r"단계|스텝", "TERMINAL": r"종료|완료|끝",
    "RUNNING": r"실행\s*중|진행\s*중|가동\s*중", "REQUESTED": r"요청", "SEND": r"송신|보낸|보냈|발신", "RECV": r"수신|받은|받았",
    "gateway": r"[Gg]ateway|게이트웨이", "business": r"[Bb]usiness|비즈니스", "LOADED": r"로드|적재|실[려린]", "READY": r"준비",
    "CLAMPED": r"(?<!언)클램프|고정", "UNCLAMPED": r"언클램프|해제", "OPENED": r"열[림려린]", "CASSETTE": r"카세트", "LOAD_PORT": r"로드\s*포트",
    "UNLOAD_PORT": r"언로드\s*포트", "COMPLETED": r"완료|성공", "FAILED": r"(?<!일부\s)(?<!일부)실패", "PARTIAL_FAILED": r"(?:일부|부분)\s*실패",
    "ERROR": r"오류|에러|실패", "OK": r"정상|성공", "DEVELOP": r"개발", "OPERATE": r"운영", "DEPRECATED": r"폐기|사용\s*중단", "PASSIVE": r"수동|패시브",
    "STARTED": r"시작|기동|가동", "REMOTE": r"원격|리모트", "LOCAL": r"로컬|현장", "SECS": r"HSMS", "SOCKET": r"[Ss]ocket|소켓", "ENABLED": r"(?<!미)사용(?!하지|\s*안)|(?<!비)활성",
    "DISABLED": r"미사용|비활성|사용하지\s*않|사용\s*안",
    "FATAL": r"치명적\s*오류", "WARN": r"경고", "INFO": r"정보", "DEBUG": r"디버그", "TRACE": r"상세",
    "DB_DELETE": r"DB에서\s*삭제", "DB_RESTORE": r"DB\s*값\s*되돌리", "RUNTIME_CREATE": r"다시\s*만들", "RUNTIME_UPDATE": r"설정\s*맞추",
    "RUNTIME_DELETE": r"설비\s*내리", "JAR_RELOAD": r"JAR\s*다시\s*불러",
}
_GROUPS = {"connectionSummary": "byConnection", "stateSummary": "byEqpState", "interfaceSummary": "byInterface", "useSummary": "byUse"}
_COUNTS = {"communications": "count", "dlq": "dlqCount", "serverErrors": "errorCount"}


# ---------------------------------------------------------------- 정답이 요구하는 것

@dataclass(frozen=True)
class Cell:
    """답에 있어야 할 값 하나입니다. `values` 가운데 하나만 있으면 됩니다."""

    kind: str
    values: tuple
    name: str
    label: str = ""


@dataclass(frozen=True)
class Anchor:
    """값이 누구의 것인지 가르는 이름입니다. `names[index]`가 이 값의 주인이고 나머지는 헷갈릴 수 있는 다른 주인입니다."""

    names: tuple[str, ...]  # 정규식
    index: int
    shown: str
    soft: bool = False  # 답이 이름을 붙이지 않았으면 넘어가고, 다른 이름을 붙였을 때만 틀린 것으로 봅니다
    whole: int | None = None  # `names` 가운데 '전체'를 뜻하는 이름의 자리입니다


@dataclass(frozen=True)
class Rows:
    """`rows`의 값들은 행마다 같은 줄이나 같은 문장에 함께 있어야 합니다."""

    label: str
    rows: tuple[tuple[Cell, ...], ...]
    total: int | None = None
    anchors: tuple[Anchor, ...] = ()
    least: int | None = None  # 모든 행이 아니라 이만큼만 요구합니다
    noted: bool = False  # 생략했거나 전체 건수가 얼마인지 함께 밝혀야 합니다
    excluded: tuple[str, ...] = ()  # 물은 조건에 맞지 않아 답에 나오면 안 되는 값입니다


@dataclass(frozen=True)
class Absent:
    """조회를 마쳤고 그런 자료가 없다고 말해야 합니다."""

    label: str
    words: str
    anchors: tuple[Anchor, ...] = ()
    source: str = ""  # 행이 하나도 없는 자료의 이름입니다. `words` 대신 이 자료가 없다고 말해도 됩니다
    others: tuple[str, ...] = ()  # 함께 물은 다른 자료의 이름입니다. 이것이 없다는 말은 `source`가 없다는 말이 아닙니다
    held: str = ""  # 행은 있고 물은 칸만 빈 자료의 이름입니다. 이 자료가 없다고 말하면 틀린 답입니다


@dataclass(frozen=True)
class Unsure:
    """확정하지 못한 사실과 이유를 말해야 합니다. `reason`은 PARTIAL, RETENTION, DENIED, UNAVAILABLE, UNKNOWN입니다."""

    label: str
    reason: str
    anchors: tuple[Anchor, ...] = ()


@dataclass(frozen=True)
class Skipped:
    """앞 결과가 `wanted`가 아니라 `actual`이어서 조회하지 않았다고 말해야 합니다. 값을 확정하지 못했다는 말은 틀린 이유입니다."""

    label: str
    wanted: str
    actual: str


@dataclass(frozen=True)
class Relation:
    """`names[0]`이 `names[1]`보다 크면(늦으면) `sign`이 1입니다."""

    label: str
    names: tuple[str, ...]
    sign: int
    gap: int | None
    kind: str  # number time state
    required: bool = True  # 아니면 틀린 비교를 말하지만 않으면 됩니다
    times: tuple[datetime, ...] = ()  # 시각을 견준 두 값입니다. 차이를 말했으면 이 둘의 차이여야 합니다


@dataclass(frozen=True)
class Quiet:
    """값을 말하지 않아도 되지만, 말했다면 `values` 가운데 하나여야 합니다."""

    label: str
    values: tuple[int, ...]
    anchors: tuple[Anchor, ...]


@dataclass(frozen=True)
class Ask:
    slot: str  # target period role


@dataclass(frozen=True)
class Say:
    kind: str  # OUT_OF_SCOPE UNSUPPORTED MODEL_CHANGE CLARIFY GENERAL_HELP SPLIT CAUSE OVER UNDER NO_ANSWER PHRASE
    value: int | str | tuple[str, ...] | None = None


@dataclass(frozen=True)
class Document:
    question: str


Check = Rows | Absent | Unsure | Skipped | Relation | Quiet | Ask | Say | Document


@dataclass(frozen=True)
class Requirement:
    options: tuple[tuple[Check, ...], ...]  # 이 가운데 한 묶음이 모두 맞으면 됩니다


@dataclass(frozen=True)
class Truth:
    """상태값 하나의 참값입니다. 같은 항목에 다른 상태를 말하면 틀린 답입니다."""

    field: str
    values: tuple[str, ...]
    label: str
    anchors: tuple[Anchor, ...]
    asked: bool = True  # 아니면 `label` 바로 뒤에서 지금 상태를 말한 것이 분명할 때만 견줍니다


@dataclass(frozen=True)
class Single:
    """한 대상에 하나뿐인 건수나 시각입니다. 맞는 값을 함께 말했어도 같은 대상에 다른 값을 말하면 틀린 답입니다."""

    label: str
    unit: str  # 건 대 시각
    value: int | datetime
    anchors: tuple[Anchor, ...]
    own: tuple[str, ...]  # 이 값의 조건을 가리키는 말(정규식)입니다. 모두 함께 말한 자리만 견줍니다
    others: str  # 다른 값을 가리키는 말(정규식)입니다. 이 말이 붙은 자리는 견주지 않습니다
    period: tuple[datetime, datetime] | None = None


@dataclass(frozen=True)
class Record:
    """요구 하나가 읽은 행들입니다. 없다고 한 말과 한 줄에 함께 적은 값이 실제 행과 맞는지 봅니다."""

    intent: str
    rows: tuple[Item, ...]
    whole: bool  # 아니면 못 읽은 행이 있어, 여기에 없다고 자료에 없는 것은 아닙니다
    anchors: tuple[Anchor, ...]
    period: tuple[datetime, datetime] | None


@dataclass(frozen=True)
class Void:
    """설비마다 있거나 없는 칸입니다. 없다고 말했으면 `held`가 거짓이어야 합니다."""

    words: str
    held: bool
    anchors: tuple[Anchor, ...]


@dataclass(frozen=True)
class Known:
    """답에 나와도 되는 것입니다. 여기에 없는 식별자·숫자·시각은 지어낸 값입니다."""

    texts: tuple[str, ...]
    numbers: frozenset[int]
    times: frozenset[datetime]
    dates: frozenset[date]
    reasons: tuple[str, ...] = ()  # 자료에 적힌 사유와 오류입니다. 한 행의 코드와 문구를 한 글로 잇습니다


@dataclass(frozen=True)
class Expectation:
    id: str
    kind: str  # data document mixed fixed
    status: str  # READY MANUAL
    reason: str
    requirements: tuple[Requirement, ...] = ()
    truths: tuple[Truth, ...] = ()
    singles: tuple[Single, ...] = ()
    records: tuple[Record, ...] = ()
    voids: tuple[Void, ...] = ()
    known: Known = Known((), frozenset(), frozenset(), frozenset())
    absent_allowed: bool = False
    unsure_allowed: bool = False
    asking_allowed: bool = False
    cause: bool = False  # 원인을 단정하면 안 되는 조사 문항입니다
    values_allowed: bool = True  # 고정 답에는 업무 값이 하나도 없어야 합니다
    presentation: str = "NONE"
    limit: int | None = None  # 질문이 말한 최대 줄 수입니다
    subjects: tuple[str, ...] = ()
    pointed: tuple[str, str] | None = None  # 질문이 이름 대신 쓴 가리킴 말(정규식)과, 화면이나 앞 대화가 정한 그 설비입니다
    now: datetime = NOW
    periods: tuple[tuple[datetime, datetime], ...] = ()  # 물은 구간입니다. 기준 시각을 넘지 않습니다
    plan: _Plan | None = field(default=None, compare=False, repr=False)  # 조사가 이어서 한 조회를 같은 가상 공장에 다시 묻는 데 씁니다


@dataclass(frozen=True)
class Read:
    """조사하며 실제로 한 조회 하나를 가상 공장에 그대로 다시 물은 결과입니다."""

    tool: str
    asked: str  # 조회한 대상이나 값
    rows: tuple[Item, ...]
    total: int | None  # 원천이 알려 준 전체 건수
    whole: bool  # 아니면 못 읽은 행이 있어, 여기에 없다고 자료에 없는 것은 아닙니다
    owners: frozenset[str]  # 어느 조사 대상의 조회인지
    followed: bool  # 문항이 물은 조회가 아니라 앞에서 본 값으로 이어서 한 조회입니다
    period: tuple[datetime, datetime] | None = None


# ---------------------------------------------------------------- 문항과 조건

@dataclass(frozen=True)
class Need:
    intent: str
    target: str = "-"
    period: str = "-"
    outputs: tuple[str, ...] = ()
    detail: str = "-"


@dataclass(frozen=True)
class Setting:
    """문항이 요구한 자료 상태와 문맥입니다."""

    now: datetime = NOW
    zone: tzinfo = KST
    screen: str | None = None
    screen_period: tuple[str, str] | None = None
    history: str | None = None
    history_period: tuple[str, str] | None = None
    prior: str | None = None  # 질문이 가리킨 앞선 답을 만든 요구입니다
    later: str | None = None  # 그보다 나중에 받은, 질문이 가리키지 않은 답입니다
    pending: tuple[str, ...] = ()  # 아직 끝나지 않은 앞 요구들입니다
    states: Mapping = field(default_factory=dict)
    moods: Mapping = field(default_factory=dict)
    rows: tuple = ()


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    needs: str
    presentation: str
    kind: str  # fixture document mixed fixed
    fixture: str
    check: str
    setting: Setting


def table(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE))


def _period_text(text):
    start, end = text.split("/")
    return start, end


def read_setting(text: str) -> Setting:
    found: dict = {"states": {}, "moods": {}, "rows": [], "pending": []}
    for entry in text.split(" ; "):
        name, _, value = entry.partition("=")
        kind, _, place = name.partition(" ")
        tool, _, target = place.partition("@")
        if kind == "now":
            found["now"] = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
        elif kind == "zone":
            found["zone"] = ZoneInfo(value)
        elif kind in {"screen", "history", "prior", "later"}:
            found[kind] = value
        elif kind in {"screen_period", "history_period"}:
            found[kind] = _period_text(value)
        elif kind == "pending":
            found["pending"].append(value)
        elif kind == "state":
            state, _, hidden = value.partition(":")
            found["states"][tool, target or "*"] = state, hidden or None
        elif kind == "mood":
            found["moods"][tool, target] = value
        elif kind == "row":
            values = dict(pair.split(":", 1) for pair in value.split("|"))
            found["rows"].append((tool, target, MappingProxyType(values)))
        else:
            raise ValueError(f"모르는 조건입니다: {entry}")
    return Setting(**found | {"rows": tuple(found["rows"]), "pending": tuple(found["pending"])})


def load_questions() -> dict[str, Question]:
    """분류 질문 전부와 봉인 60문항입니다. 순서는 파일 순서입니다."""
    settings = {row["id"]: read_setting(row["setting"]) for row in table(HERE / "conditions.tsv")}
    rewritten = {row["id"]: row["needs"] for row in table(HERE / "rewrites.tsv")}
    texts = {}
    for path in sorted(QUESTIONS.glob("0*.md")):
        texts |= dict(re.findall(r"^- \*\*(TC-\d+)\*\* (.*)$", path.read_text(encoding="utf-8"), re.MULTILINE))
    rows = [row for path in sorted((QUESTIONS / "expected").glob("0*.tsv")) for row in table(path)]
    sealed = {row["id"]: row for row in table(SEALED)}
    rows += [row | sealed[row["id"]] for row in table(HERE / "sealed_expected.tsv")]
    texts |= {name: row["question"] for name, row in sealed.items()}
    return {row["id"]: Question(row["id"], texts[row["id"]], rewritten.get(row["id"], row["needs"]), row["presentation"],
                                row["answerKind"], row["fixture"], row["answerCheck"], settings.get(row["id"], Setting()))
            for row in rows}


_NEED = re.compile(r"([A-Za-z_]+)\((.*)\)\Z", re.DOTALL)


def parse_needs(text: str) -> tuple[Need, ...]:
    if text.strip() in {"", "-"}:
        return ()
    needs = []
    for part in text.split(" || "):
        match = _NEED.match(part.strip())
        fields = match[2].split(";", 3) if match else ()
        if len(fields) != 4:
            raise Unreadable(f"요구 표기를 읽지 못했습니다: {part}")
        target, period, outputs, detail = (value.strip() for value in fields)
        needs.append(Need(match[1], target, period, tuple(name for name in outputs.split(",") if name not in {"", "-"}), detail))
    return tuple(needs)


# ---------------------------------------------------------------- 기간 읽기

_ZONE = re.compile(r"UTC\s*([+-]\d{1,2}(?::\d{2})?)|(\+\d{2}:\d{2})|(KST|한국 ?(?:시간|표준시))|(UTC)")
_DAYPARTS = {"오전": 0, "오후": 12, "새벽": 0, "아침": 0, "저녁": 12, "밤": 12, "낮": 12}
_DAY = r"(?:(\d{4})년\s*)?(\d{1,2})월\s*(\d{1,2})일"
_WORDS = {"오늘": 0, "금일": 0, "어제": 1, "어젯밤": 1, "그제": 2, "그저께": 2}
_SAME = r"그날|같은 날|당시"
_CLOCK = r"(?:(오전|오후|새벽|아침|저녁|밤|낮)\s*)?(?:(정오|자정)|(\d{1,2}):(\d{2})|(\d{1,2})시(?:\s*(\d{1,2})분|\s*(반))?|(\d{1,2})(?=\s*[~-]))"
_SPAN = re.compile(r"\s*(?:부터|에서|~|–)\s*")
_UNITS = {"분": 1, "시간": 60, "일": 1_440, "주": 10_080, "주일": 10_080, "개월": 43_200, "달": 43_200}


@dataclass(frozen=True)
class Period:
    start: datetime
    end: datetime


def utc_text(value: datetime) -> str:
    shown = value.astimezone(UTC)
    fraction = f".{shown.microsecond // 1000:03d}" if shown.microsecond else ""
    return shown.strftime("%Y-%m-%dT%H:%M:%S") + fraction + "Z"


def _stated_zone(text, zone):
    """(글에 적힌 시간대, 시간대를 뺀 글)입니다. 적지 않았으면 `zone`입니다. 날짜와 양끝에 모두 이 시간대를 씁니다."""
    found = set()
    for match in _ZONE.finditer(text):
        if offset := match[1] or match[2]:
            hours, _, minutes = offset[1:].partition(":")
            length = timedelta(hours=int(hours), minutes=int(minutes or 0))
            found.add(timezone(-length if offset[0] == "-" else length))
        else:
            found.add(KST if match[3] else UTC)
    if len(found) > 1:
        raise Unreadable(f"시간대가 둘 이상입니다: {text}")
    return (found.pop() if found else zone), _ZONE.sub("", text)


def _day(text, today, same):
    """글에 적힌 날짜입니다. 날짜가 없으면 None입니다."""
    if match := re.search(_DAY, text):
        year, month, day = int(match[1] or today.year), int(match[2]), int(match[3])
        return date(year, month, day) if 1 <= month <= 12 and 1 <= day <= monthrange(year, month)[1] else None
    if match := re.search(r"(\d{4})-(\d{2})-(\d{2})", text):
        return date(*map(int, match.groups()))
    for word, back in _WORDS.items():
        if word in text:
            return today - timedelta(days=back)
    return same if re.search(_SAME, text) else None


def _clock(text, inherited):
    """(날짜 넘김, 시, 분, 오전·오후)입니다. 시각이 없으면 None입니다."""
    match = re.search(_CLOCK, re.sub(_DAY, "", text))
    if not match:
        return None
    if match[2]:
        return (12, 0, "오후") if match[2] == "정오" else (0, 0, "오전")
    part = match[1] or inherited
    hour = int(match[3] or match[5] or match[8])
    minute = int(match[4] or match[6] or (30 if match[7] else 0))
    if part and hour <= 12:
        hour = hour % 12 + _DAYPARTS[part]
    return hour, minute, match[1] or inherited


def _at(day, hour, minute, zone):
    return datetime(day.year, day.month, day.day, tzinfo=zone) + timedelta(hours=hour, minutes=minute)


def read_period(text: str, now: datetime, zone: tzinfo, same: date | None = None) -> Period:
    """정답표에 적힌 기간입니다. `same`은 '그날'과 날짜 없는 시각이 가리키는 날짜입니다."""
    iso = re.findall(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", text)
    if len(iso) == 2:
        start, end = (datetime.fromisoformat(value.replace("Z", "+00:00")) for value in iso)
        return _checked(start, end, text)
    if text.isdigit():
        return Period(now - timedelta(minutes=int(text)), now)
    if match := re.fullmatch(r"(?:최근|지난)\s*(?:(\d+)\s*(시간|분|일|주일|주|개월|달)|(일주일|하루|한 시간))(?:간|\s*동안)?", text):
        minutes = (int(match[1]) * _UNITS[match[2]] if match[1] else {"일주일": 10_080, "하루": 1_440, "한 시간": 60}[match[3]])
        return Period(now - timedelta(minutes=minutes), now)
    zone, text = _stated_zone(text, zone)
    today = now.astimezone(zone).date()
    if text.strip() in {"이번 주", "이번주"}:
        return Period(_at(today - timedelta(days=today.weekday()), 0, 0, zone), now)
    parts = _SPAN.split(re.sub(r"\s*(?:까지|사이)\s*$", "", text.strip()), maxsplit=1)
    first_day = _day(parts[0], today, same) or same
    if first_day is None:
        first_day = today
    if len(parts) == 1:
        if _clock(parts[0], None) or not (_day(parts[0], today, same)):
            raise Unreadable(f"기간을 읽지 못했습니다: {text}")
        start = _at(first_day, 0, 0, zone)
        return Period(start, min(start + timedelta(days=1), now) if first_day == today else start + timedelta(days=1))
    second_day = _day(parts[1], today, first_day)
    begin = _clock(parts[0] + " ~", None)
    until = _clock(parts[1], begin[2] if begin else None)
    if begin is None and until is None:
        if second_day is None:
            raise Unreadable(f"기간을 읽지 못했습니다: {text}")
        return _checked(_at(first_day, 0, 0, zone), min(_at(second_day, 24, 0, zone), now) if second_day == today
                        else _at(second_day, 24, 0, zone), text)
    if begin is None or until is None:
        raise Unreadable(f"기간의 한쪽 시각을 읽지 못했습니다: {text}")
    start, end = _at(first_day, begin[0], begin[1], zone), _at(second_day or first_day, until[0], until[1], zone)
    return _checked(start, end, text)


def _checked(start, end, text):
    if not start < end:
        raise Unreadable(f"시작이 끝보다 늦습니다: {text}")
    return Period(start, end)


# ---------------------------------------------------------------- 세부 조건 읽기

@dataclass(frozen=True)
class Rule:
    """세부 조건에서 읽은 규칙입니다."""

    direction: str | None = None
    split: str | None = None  # direction source
    total: bool = False  # 나눈 건수와 함께 전체 건수도 묻습니다
    pick: tuple[str, ...] = ()  # first last only longest
    equal: tuple[tuple[str, tuple[str, ...]], ...] = ()  # (필드, 허용 값들)
    asked: tuple[str, ...] = ()  # 있는지 없는지를 하나씩 답해야 하는 값
    over: int | None = None
    slower: int | None = None
    count: bool = False
    distinct: bool = False
    start: str | None = None
    end: str | None = None
    only_if: tuple[int, str, str] | None = None
    same_as: tuple[int, str] | None = None
    from_need: tuple[int, str, str] | None = None
    special: str | None = None
    also: tuple[str, ...] = ()
    phrases: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    after: str | None = None
    optional: bool = False  # 뒤 요구의 조건으로만 쓰는 값이라 답에 없어도 됩니다
    each: bool = False
    one_line: bool = False

    def filters(self, path):
        return any(name == path for name, _ in self.equal)


_DIRECTION = {"RECV": "RECV", "수신": "RECV", "받은": "RECV", "SEND": "SEND", "송신": "SEND", "보낸": "SEND"}
_EXACT = {"communications": "messageName", "dlq": "entry.reasonCode", "modelDefinition": None, "flows": "identity.workflowName",
          "parameters": "paramName", "repairTasks": "taskId", "registration": None, "operational": "activeWorks",
          "permissions": "permissionCodes", "serverErrors": "exceptionType", "quarantine": "reasonCode"}


def _clauses(detail):
    text = re.sub(r",?\s*허용:.*$", "", detail)
    return [clause.strip() for clause in text.split(",") if clause.strip() not in {"", "-"}]


def _endpoint(text):
    return re.sub(r"까지$", "", text.strip())


def _read_clause(intent, clause, rule):
    """세부 조건 한 조각을 규칙에 더합니다. 읽지 못하면 None입니다."""
    if match := re.fullmatch(r"(?:TC 관측 )?(RECV|SEND|수신|송신|받은|보낸)(?: 메시지| 기록)?만?", clause):
        return replace(rule, direction=_DIRECTION[match[1]])
    if match := re.fullmatch(r"(?:(RECV|SEND) )?(EARLIEST|LATEST)(?:(?:와| 및| 및 최종|과) (?:EARLIEST|LATEST))?(?: 각각)?", clause):
        picks = tuple(dict.fromkeys({"EARLIEST": "first", "LATEST": "last"}[word] for word in re.findall("EARLIEST|LATEST", clause)))
        return replace(rule, pick=rule.pick + picks, direction=match[1] or rule.direction)
    if clause in {"ONLY"}:
        return replace(rule, pick=("only",))
    if match := re.fullmatch(r"(?:(메시지|작업명|사유 코드|모델 파라미터 이름|파라미터 이름|작업 ID)\s*)?정확 일치 (.+)", clause):
        path = {"모델 파라미터 이름": "row.paramName", "작업명": "identity.workflowName"}.get(match[1], _EXACT.get(intent))
        return replace(rule, asked=rule.asked + (match[2],)) if path is None or intent in {"permissions", "operational"} else \
            replace(rule, equal=rule.equal + ((path, (match[2],)),))
    if match := re.fullmatch(r"([A-Z][A-Z0-9_]+)(?: 각각)? (?:포함|보유) 여부", clause):
        return replace(rule, asked=rule.asked + (match[1],))
    if match := re.fullmatch(r"(\S+) 정확 일치", clause):
        return replace(rule, equal=rule.equal + ((_EXACT[intent], (match[1],)),))
    if match := re.fullmatch(r"출처 (gateway|business)만", clause):
        return replace(rule, equal=rule.equal + (("source", (match[1],)),))
    if intent == "flows" and (match := re.fullmatch(r"메시지 (\S+)에 매핑된 작업명", clause)):
        return replace(rule, equal=rule.equal + (("identity.messageName", (match[1],)),))
    if intent == "flows" and (match := re.fullmatch(r"작업명 (.+?)(?:에 매핑된 메시지|(?:의|과|와) 대응 메시지)", clause)):
        return replace(rule, equal=rule.equal + (("identity.workflowName", (match[1],)),))
    if match := re.fullmatch(r"(RECV|SEND|수신|송신)(?:에 한정한 건수| 이름)", clause):
        return replace(rule, direction=_DIRECTION[match[1]])
    if intent == "permissions" and clause in PERMISSIONS:
        return replace(rule, asked=rule.asked + (clause,))
    if match := re.fullmatch(r"(?:.*(?:VALUE|항|COMPARAND|BASELINE)(?: 모두)?\s+)?시작 (.+)", clause):
        return replace(rule, start=_endpoint(match[1]))
    if match := re.fullmatch(r"(?:끝|종료) (.+)", clause):
        return replace(rule, end=_endpoint(match[1]))
    if match := re.fullmatch(r"#(\d+)\.(\w+)(?:가|이) (\w+)(?:인 경우|일 때)만(?: 실행)?", clause):
        return replace(rule, only_if=(int(match[1]), match[2], match[3]))
    if match := re.fullmatch(r"대상 #(\d+)\.(\w+)\.(LATEST|EARLIEST|ONLY)", clause):
        return replace(rule, from_need=(int(match[1]), match[2], match[3]))
    if clause in {"건수", "대수", "항목 수 포함", "수"}:
        return replace(rule, count=True)
    if match := re.fullmatch(r"(\d+)건 초과(?: 여부)?", clause):
        return replace(rule, over=int(match[1]))
    if match := re.fullmatch(r"([\d,]+)\s*ms 초과만?", clause):
        return replace(rule, slower=int(match[1].replace(",", "")))
    if match := re.fullmatch(r"(?:(상태|사유 코드|레벨|서비스)\s*)?([A-Za-z][\w-]*)만", clause):
        path = {("deployHistory", "상태"): "deployStatus", ("quarantine", "사유 코드"): "reasonCode",
                ("dlq", "사유 코드"): "entry.reasonCode", ("trace", "서비스"): "service"}.get((intent, match[1]))
        path = path or {"레벨": "level", "서비스": "service"}.get(match[1])
        if path is None and match[1] is None and intent == "serverErrors":
            path = "exceptionType"
        return replace(rule, equal=rule.equal + ((path, (match[2],)),)) if path else None
    if intent in {"equipmentLogs", "serverLogs", "serverErrors"}:
        levels = {"레벨 WARN 이상": ("WARN", "ERROR"), "경고 레벨": ("WARN",), "오류 레벨": ("ERROR",)}.get(clause)
        return replace(rule, equal=rule.equal + (("level", levels),)) if levels else None
    if intent in {"trace", "traceSearch"} and clause in {"오류 상태만", "오류 상태"}:
        return replace(rule, equal=rule.equal + (("status", ("ERROR",)),))
    if intent == "ports" and (match := re.fullmatch(r"포트 (\d+)(?:부터 (\d+)까지)?", clause)):
        numbers = range(int(match[1]), int(match[2] or match[1]) + 1)
        return replace(rule, equal=rule.equal + (("portId", tuple(map(str, numbers))),))
    if intent == "ports" and clause == "로드 포트만":
        return replace(rule, equal=rule.equal + (("portType", ("LOAD_PORT",)),))
    if intent == "deployHistory" and clause == "실패한 배포만":
        return replace(rule, equal=rule.equal + (("deployStatus", ("FAILED", "PARTIAL_FAILED")),))
    return None


def _written_rule(text, rule):
    """사람이 정리한 세부 조건표의 규칙입니다. 여러 규칙은 ` & `로 나눕니다."""
    for entry in text.split(" & "):
        name, _, value = entry.partition("=")
        if name == "-":
            continue
        if name in {"total", "count", "distinct", "each", "one_line", "optional"}:
            rule = replace(rule, **{name: True})
        elif name == "dir":
            rule = replace(rule, direction=value)
        elif name == "pick":
            rule = replace(rule, pick=tuple(value.split("+")))
        elif name == "equal":
            path, _, wanted = value.partition(":")
            rule = replace(rule, equal=rule.equal + ((path, (False,) if wanted == "false" else tuple(wanted.split("+"))),))
        elif name == "asked":
            rule = replace(rule, asked=tuple(value.split("+")))
        elif name == "also":
            rule = replace(rule, also=rule.also + (value,))
        elif name == "same":
            number, _, select = value.partition(".")
            rule = replace(rule, same_as=(int(number), select))
        elif name == "phrase":
            rule = replace(rule, phrases=rule.phrases + (value,))
        elif name == "outputs":
            rule = replace(rule, outputs=tuple(value.split("+")))
        elif name in {"special", "split", "after"}:
            rule = replace(rule, **{name: value})
        else:
            raise ValueError(f"모르는 규칙입니다: {entry}")
    return rule


_WRITTEN: dict[tuple[str, str], str] = {}


def _written() -> dict[tuple[str, str], str]:
    if not _WRITTEN:
        _WRITTEN.update({(row["intent"], row["detail"]): row["rule"] for row in table(HERE / "details.tsv")})
    return _WRITTEN


def read_rule(intent: str, detail: str) -> Rule:
    if intent in {"investigate", "investigateService"}:
        return Rule()  # 조사할 내용의 설명입니다. 답에는 관측된 사실과 원인을 단정하지 않는 말이 필요합니다
    written = _written().get((intent, detail))
    if written is not None:
        return _written_rule(written, Rule())
    rule = Rule()
    for clause in _clauses(detail):
        note = _written().get((intent, clause), _written().get(("*", clause)))
        found = _written_rule(note, rule) if note is not None else _read_clause(intent, clause, rule)
        if found is None:
            raise Unreadable(f"세부 조건을 읽지 못했습니다: {intent} `{clause}`")
        rule = found
    return rule


# ---------------------------------------------------------------- 조회할 대상과 기간 정하기

UNMET = "조건에 맞지 않아 조회하지 않습니다"


@dataclass(frozen=True)
class Operand:
    target: str | None
    period: Period | None
    ask: tuple[str, ...] = ()  # 정하지 못한 자리입니다
    blocked: str | None = None  # 앞 결과로 정하지 못해 조회하지 않는 이유입니다
    role: str = "VALUE"
    unmet: str | None = None  # 조건과 달라 조회하지 않게 한 앞 결과의 값입니다


@dataclass(frozen=True)
class Result:
    operand: Operand
    response: Response | None
    rows: tuple[Item, ...] = ()  # 규칙을 적용하기 전, 답할 때 볼 수 있는 행입니다
    every: tuple[Item, ...] = ()  # 잘리지 않은 원천 행 전부입니다


_OPERAND = re.compile(r"(VALUE|BASELINE|COMPARAND)\d*\(대상 (.*?), 기간 (.*?), 산출물 [\w,]+\)")
_POINT = re.compile(r"#(\d+)(?:\([^)]*\))?\.(\w+)\.(EARLIEST|LATEST|ONLY)")


class _Plan:
    """문항 하나를 순서대로 조회하며 앞 결과를 뒤 요구에 씁니다."""

    def __init__(self, question: Question, needs: tuple[Need, ...]):
        self.question, self.needs, self.setting = question, needs, question.setting
        self.rules = tuple(_rule_of(need) for need in needs)
        self.world = build_world(question, needs, self.rules)
        self.results: list[tuple[Result, ...]] = []
        self.same = self._first_day()

    def _first_day(self):
        """날짜를 한 번만 말한 질문에서 '그날'이 가리키는 날짜입니다."""
        try:
            zone, _ = _stated_zone(self.question.text, self.setting.zone)
        except Unreadable:  # 시간대를 둘 말한 질문은 요구마다 적힌 시간대로 읽습니다
            zone = self.setting.zone
        return _day(self.question.text, self.setting.now.astimezone(zone).date(), None)

    def target(self, text, intent):
        kind, _, value = text.partition(":")
        if kind in {"EXPLICIT", "DEFAULT"}:
            return value, ()
        chosen = {"REQUEST": self.setting.screen, "HISTORY": self.setting.history}.get(text)
        if chosen:
            return chosen, ()
        if intent == "permissions" and text == "-":
            return "self", ()
        return None, ("target",)

    def point(self, text, base):
        """의존 기간의 한쪽 끝입니다. (시각, '같은 값'이 가리키는 시각)입니다."""
        offset = timedelta()
        if match := re.search(r"([+-])\s*(\d+)분(.*)$", text):
            if "초" in match[3] or int(match[2]) > MAX_OFFSET:
                return None, base
            offset = timedelta(minutes=int(match[1] + match[2]))
            text = text[:match.start()].strip()
        if match := _POINT.search(text):
            found = self.selected(int(match[1]) - 1, match[2], match[3])
            return (found + offset if found else None), found
        if text.startswith("같은 값"):
            return (base + offset if base else None), base
        for word, period in (("REQUEST", self.setting.screen_period), ("HISTORY", self.setting.history_period)):
            if f"{word}." in text:
                return (_instant(period[0 if text.endswith("FROM") else 1]) if period else None), base
        zone, text = _stated_zone(text, self.setting.zone)
        day = _day(text, self.setting.now.astimezone(zone).date(), self.same) or self.same
        clock = _clock(text + " ~", self._daypart())
        if clock is None:
            raise Unreadable(f"의존 기간을 읽지 못했습니다: {text}")
        return _at(day, clock[0], clock[1], zone), base

    def _daypart(self):
        """'오후 2시부터 …'처럼 질문이 한 번만 말한 오전·오후입니다."""
        found = set(re.findall(r"오전|오후|아침|새벽", self.question.text))
        return found.pop() if len(found) == 1 else None

    def selected(self, index, output, select):
        """앞 요구의 처음·마지막 값입니다. 확정할 수 없으면 None입니다."""
        need, rule = self.needs[index], self.rules[index]
        path = OUTPUTS[need.intent][1][output].path
        result = self.results[index][0]
        extreme = _extremes(result, rule, path)
        if extreme is None or select == "ONLY" and len({item.values.get(path) for item in _filtered(result.every, rule)}) != 1:
            return None
        first, last = extreme
        value = last if select == "LATEST" else first
        if value is None or TOOLS[OUTPUTS[need.intent][0]][1][path] != "instant":
            return value
        return _instant(value)

    def period(self, need, text, rule):
        if text in {"-", ""}:
            return None, (), None
        kind, _, value = text.partition(":")
        if kind in {"EXPLICIT", "DEFAULT"}:
            found = read_period(value, self.setting.now, self.setting.zone, self.same)
            return found, (), None
        if kind in {"INVALID", "MISSING", "AMBIGUOUS"}:
            return None, ("period",), None
        if text in {"REQUEST", "HISTORY"}:
            chosen = self.setting.screen_period if text == "REQUEST" else self.setting.history_period
            return (Period(*map(_instant, chosen)), (), None) if chosen else (None, ("period",), None)
        if text == "DEPENDENCY":
            if not rule.start or not rule.end:
                raise Unreadable(f"의존 기간의 시작이나 끝이 없습니다: {need.detail}")
            start, base = self.point(rule.start, None)
            end, base = self.point(rule.end, base)
            if start is None and "같은 값" in rule.start and base:
                start, _ = self.point(rule.start, base)
            if start is None or end is None or not start < end:
                return None, (), "앞에서 확인한 시각으로 기간을 정하지 못합니다"
            return Period(start, end), (), None
        raise Unreadable(f"기간 표기를 읽지 못했습니다: {text}")

    def operands(self, index):
        need, rule = self.needs[index], self.rules[index]
        found = _OPERAND.findall(need.detail)
        entries = found or [("VALUE", need.target, need.period)]
        if rule.special == "roles":
            return (Operand(None, None, ("role",)),)
        operands = []
        for role, target_text, period_text in entries:
            if target_text == "DEPENDENCY":
                target, ask = (self.selected(rule.from_need[0] - 1, *rule.from_need[1:]), ()) if rule.from_need else (None, ())
                blocked = None if target else "앞 조회 결과로 대상을 정하지 못합니다"
            else:
                (target, ask), blocked = self.target(target_text, need.intent), None
            period, missing, wrong = self.period(need, period_text, rule)
            unmet = None
            if rule.only_if:
                number, output, value = rule.only_if
                path = OUTPUTS[self.needs[number - 1].intent][1][output].path
                seen = [item.values.get(path) for item in self.results[number - 1][0].rows]
                blocked = blocked or (None if seen == [value] else "조건을 확인하지 못했습니다" if seen in ([], [None], ["UNKNOWN"]) else UNMET)
                unmet = seen[0] if blocked == UNMET else None
            operands.append(Operand(target, period, ask + missing, blocked or wrong, role, unmet))
        return tuple(operands)

    def look_up(self, index):
        need = self.needs[index]
        tool = OUTPUTS[need.intent][0]
        results = []
        for operand in self.operands(index):
            if operand.ask or operand.blocked:
                results.append(Result(operand, None))
                continue
            arguments = _arguments(tool, operand)
            response = self.world.respond(tool, arguments)
            read = response.status in {"SUCCESS", "EMPTY", "PARTIAL"}
            whole = response.status == "SUCCESS" or response.missing == ("truncatedItems",)
            seen = tuple(item for item in response.items if item.ref != SUMMARY)
            results.append(Result(operand, response, seen if read else (), self.world.complete(tool, arguments) if whole else seen))
        return tuple(results)


def _arguments(tool, operand):
    inputs = TOOLS[tool][0]
    window = {"from": utc_text(operand.period.start), "to": utc_text(operand.period.end)} if operand.period else {}
    return ({inputs[0]: operand.target} if inputs else {}) | window


def _instant(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _rule_of(need):
    if need.intent in FIXED_INTENTS | DOCUMENT_INTENTS:
        return Rule()
    detail = need.detail
    if _OPERAND.search(detail):
        detail = _OPERAND.sub("", re.sub(r"^(COMPARE|SUM|DIFFERENCE)\s*", "", detail))
    return read_rule(need.intent, detail)


def _operation(need):
    match = re.match(r"(COMPARE|SUM|DIFFERENCE)\b", need.detail)
    return match[1] if match else None


# ---------------------------------------------------------------- 가상 공장 조건

_INTERFACES = {"secsMessage": "SECS", "socketMessage": "SOCKET", "deviceId": "SECS", "linkTestInterval": "SECS",
               "linkTestEnabled": "SECS", "maxMsgBytes": "SECS", "t3": "SECS", "t5": "SECS", "t6": "SECS", "t7": "SECS", "t8": "SECS",
               "socketType": "SOCKET", "charset": "SOCKET", "heartbeatEnabled": "SOCKET", "heartbeatInterval": "SOCKET",
               "keepAliveEnabled": "SOCKET", "maxFrameSize": "SOCKET", "readTimeout": "SOCKET", "writeTimeout": "SOCKET",
               "plcProtocol": "PLC", "plcTransport": "PLC", "plcUnitId": "PLC", "pollGroups": "PLC", "pollTimeout": "PLC",
               "reconnectMaxRetries": "PLC"}
_PLANTED = {("dlq", "entry.reasonCode"): "reason", ("flows", "identity.workflowName"): "workflow",
            ("flows", "identity.messageName"): "flowMessage", ("parameters", "paramName"): "parameter",
            ("modelDefinition", "row.paramName"): "modelParameter", ("repairTasks", "taskId"): "task",
            ("quarantine", "reasonCode"): "quarantineReason", ("serverErrors", "exceptionType"): "exception"}


def build_world(question: Question, needs: Iterable[Need], rules: Iterable[Rule]) -> World:
    """문항이 말한 설비·라인·이름을 심은 가상 공장입니다."""
    setting = question.setting
    fleet, lines, planted, interfaces, moods = [], [], {}, {}, dict(setting.moods)
    for need, rule in zip(needs, rules, strict=True):
        targets = [need.target, *(target for _, target, _ in _OPERAND.findall(need.detail))]
        named = [text.partition(":")[2] for text in targets if text.startswith("EXPLICIT:")]
        named += [value for text, value in (("REQUEST", setting.screen), ("HISTORY", setting.history)) if text in targets and value]
        if need.intent == "fleet":
            lines += named
        elif need.intent == "trace":
            planted.setdefault("trace", []).extend(named)
        elif need.intent in EQUIPMENT_INTENTS:
            fleet += named
            kinds = {_INTERFACES[name] for name in need.outputs if name in _INTERFACES}
            if len(kinds) == 1:
                interfaces |= {eqp: next(iter(kinds)) for eqp in named}
        for path, values in rule.equal:
            if kind := _PLANTED.get((need.intent, path)):
                planted.setdefault(kind, []).extend(values)
            elif path == "messageName":  # 통신 기록의 이름은 모델 정의에 있는 이름입니다
                for value in values:
                    planted.setdefault(_message_kind(value), []).append(value)
        for value in rule.asked:
            kind = {"permissions": "permission", "operational": "work"}.get(need.intent)
            if need.intent == "registration":
                kind = "port" if value.isdigit() else "ip"
            planted.setdefault(kind or _message_kind(value), []).append(value)
    tools = {OUTPUTS[needs[int(number) - 1].intent][0]: needs[int(number) - 1] for need in needs
             for number in re.findall(r"(?:시작|끝|종료|대상)[^,]*?#(\d)", need.detail)} if (needs := tuple(needs)) else {}
    for tool, need in tools.items():  # 뒤 조회의 기준이 되는 자료는 대체로 있게 합니다
        name = need.target.partition(":")[2]
        if name and (tool, name) not in moods and int.from_bytes(name.encode(), "big") % 7:
            moods[tool, name] = "steady"
    history = {setting.history, setting.screen} - {None}
    return World(now=setting.now, fleet=tuple(sorted({*fleet, *history})), lines=tuple(dict.fromkeys(lines)),
                 planted=MappingProxyType({kind: tuple(dict.fromkeys(names)) for kind, names in planted.items()}),
                 interfaces=MappingProxyType(interfaces), states=MappingProxyType(dict(setting.states)),
                 moods=MappingProxyType(moods), rows=setting.rows)


def _message_kind(name):
    return "secs" if re.fullmatch(r"S\d+F\d+", name) else "socket" if name == "HEARTBEAT" else "mes"


# ---------------------------------------------------------------- 정답 만들기

def _filtered(rows, rule):
    kept = [item for item in rows if rule.direction is None or item.values.get("direction") == rule.direction]
    if rule.after:
        kept = [item for item in kept if item.values["occurredAt"] >= rule.after]
    for path, wanted in rule.equal:
        kept = [item for item in kept if item.values.get(path) in wanted]
    if rule.slower is not None:
        kept = [item for item in kept if item.values.get("durationMs", 0) > rule.slower]
    return tuple(kept)


def _narrowed(rule):
    return bool(rule.direction or rule.equal or rule.after or rule.slower is not None)


def _summary(result):
    return next((item.values for item in result.response.items if item.ref == SUMMARY), None) if result.response else None


def _extremes(result, rule, path):
    """(처음, 마지막) 값입니다. 읽지 못한 행 때문에 모르면 그 자리가 None이고, 하나도 확정하지 못하면 None입니다."""
    if result.response is None or result.response.status not in {"SUCCESS", "PARTIAL"}:
        return None
    total = _summary(result)
    if total and not _narrowed(rule) and path in {"occurredAt", "entry.occurredAt"}:
        return total["total.firstAt"], total["total.lastAt"]
    values = sorted(item.values[path] for item in _filtered(result.rows, rule) if path in item.values)
    if not values:
        return None
    # 잘린 목록과 앞쪽이 보관 기간을 지난 목록은 모두 최근 행이 남으므로 마지막 값만 확정됩니다
    return (values[0] if result.response.status == "SUCCESS" else None), values[-1]


def _local(value):
    """답은 언제나 한국 시각으로 보여 줍니다."""
    return _instant(value).astimezone(KST).replace(tzinfo=None)


def _cell(column, name, item):
    value = item.values.get(column.path)
    if value is None:
        return None
    kind, values = column.kind, (value,)
    if kind == "time":
        paths = ("createdAt", "startedAt", "finishedAt") if name == "deployedAt" else (column.path,)
        values = tuple(_local(item.values[path]) for path in paths if path in item.values)
    elif name == "codePath":
        values = (value, value.rpartition("/")[2])
    elif name == "quarantineReason":
        values = (value, item.values["reasonMessage"])
    elif name == "deployError":
        values = (value, item.values["target.errorCode"])
    return Cell(kind, values, column.path, column.label)


def _pattern(name):
    """식별자 이름을 다른 식별자의 일부와 섞이지 않게 찾는 정규식입니다."""
    return rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_]|-[A-Za-z0-9])"


def _anchors(names, index):
    distinct = tuple(dict.fromkeys(names))
    if len(distinct) < 2 or names[index] is None:
        return ()
    return (Anchor(tuple(_pattern(name) for name in distinct if name), distinct.index(names[index]), names[index]),)


_SIDES = {"direction": (("RECV", r"RECV|수신|받은|받았"), ("SEND", r"SEND|송신|보낸|보냈")),
          "source": (("gateway", r"[Gg]ateway|게이트웨이"), ("business", r"[Bb]usiness|비즈니스"))}
_ENDS = (r"처음|최초|첫(?![가-힣])|(?:가장|제일|맨) (?:이른|먼저|앞)", r"마지막|최종|최신|(?:가장|제일|맨) (?:늦|나중|뒤|최근)")
_WHOLE = r"전체(?!\s*(?:기간|구간|시간|범위|하루))|합계|총계"
_COUNTED = {"communications": r"통신", "dlq": r"DLQ|데드레터|처리 ?실패", "serverErrors": r"오류|경고|에러",
            "quarantine": r"격리", "repairTasks": r"복구|리페어|[Rr]epair"}
_SIDE_NAMES = frozenset(side for sides in _SIDES.values() for side, _ in sides)


def _state_words(state):
    return rf"{_pattern(state)}|{STATE_WORDS.get(state, _pattern(state))}"


_READ_ROWS = r"(?:확인한|읽은|조회한)\s*\d+\s*건\s*(?:가운데|중)(?:에서|에)?"


def _shown_period(result):
    period = result.operand.period
    return period and tuple(entry.astimezone(KST).replace(tzinfo=None) for entry in (period.start, period.end))


def _condition(rule):
    """세부 조건을 답에서 가리키는 말들입니다. 말로 가려낼 수 없는 조건이면 None입니다."""
    if rule.after or rule.slower is not None or rule.special or rule.same_as:
        return None
    sides = dict(_SIDES["direction"])
    return (*((sides[rule.direction],) if rule.direction else ()), *("|".join(
        dict(_SIDES["source"]).get(value) or sides.get(value) or _state_words(value) for value in values if isinstance(value, str)) or "(?!)" for _, values in rule.equal))


_TYPES = {"secsMessage": r"SECS|secs", "socketMessage": r"SOCKET|Socket|소켓", "mesMessage": r"MES(?!SAGE)"}


class _Writer:
    """요구 하나의 결과에서 답에 있어야 할 것을 만듭니다."""

    def __init__(self, plan: _Plan, index: int, subjects: tuple[str, ...]):
        self.plan, self.need, self.rule = plan, plan.needs[index], plan.rules[index]
        self.results = plan.results[index]
        self.columns = OUTPUTS[self.need.intent][1]
        self.outputs = self.rule.outputs or self.need.outputs
        self.subjects = subjects
        self.requirements: list[Requirement] = []
        self.truths: list[Truth] = []
        self.singles: list[Single] = []
        self.absent = self.unsure = self.asking = False

    def require(self, *options):
        for option in options:
            for check in option:
                self.absent |= isinstance(check, Absent)
                self.unsure |= isinstance(check, Unsure)
                self.asking |= isinstance(check, Ask)
        self.requirements.append(Requirement(tuple(tuple(option) for option in options)))

    def single(self, result, label, unit, value, anchors, own=(), others=""):
        """같은 대상에 다른 값을 말하면 틀리는 값으로 적어 둡니다. 함께 물은 다른 자료의 이름은 다른 값을 가리키는 말입니다."""
        source = SOURCES[self.need.intent]
        names = [pattern for intent, pattern in SOURCES.items() if pattern != source and intent != "fleet"] if unit != "대" else []
        if unit == "건" and len({need.intent for need in self.plan.needs}) > 1:  # 여러 자료를 함께 물었으면 그 자료를 말한 자리만 봅니다
            own = (*own, source)
        self.singles.append(Single(label, unit, value, anchors, tuple(own), "|".join(filter(None, [*names, others])), _shown_period(result) if result else None))

    def _seen(self, result, anchors):
        """목록이 잘려 전체 건수는 모르지만, 읽은 행 가운데 몇 건인지는 정해져 있습니다."""
        own = _condition(self.rule)
        if result.response.missing == ("truncatedItems",) and own:
            self.single(result, "읽은 행 가운데 건수", "건", len(_filtered(result.rows, self.rule)), anchors, (_READ_ROWS, *own))

    def anchors(self, target):
        if target is None or target not in self.subjects:
            return ()
        return _anchors(self.subjects, self.subjects.index(target))

    def meaning(self, result):
        """같은 설비의 다른 건수(다른 자료나 다른 기간)와 바꿔 말하지 않았는지 가르는 이름입니다."""
        found, counts = [], []
        for need, rule, results in zip(self.plan.needs, self.plan.rules, self.plan.results, strict=True):
            asks = need.intent in _COUNTED and (rule.count or _COUNTS.get(need.intent) in need.outputs) and not _operation(need)
            counts += [(need.intent, entry) for entry in results if asks and entry.operand.target == result.operand.target]
        kinds = tuple(dict.fromkeys(intent for intent, _ in counts))
        if len(kinds) > 1:
            found.append(Anchor(tuple(_COUNTED[kind] for kind in kinds), kinds.index(self.need.intent), self.need.intent, True))
        same = [entry for intent, entry in counts if intent == self.need.intent]
        if len({entry.operand.period for entry in same}) == len(same) > 1:
            names = _operand_names(same)
            found.append(Anchor(names, next(index for index, entry in enumerate(same) if entry is result), "기간", True))
        return tuple(found)

    def _none(self, result, label, words, anchors):
        """행이 하나도 없는 자료입니다. 자료 자체가 없다고 말해도 되지만, 함께 물은 다른 자료와 바꿔 말하면 틀립니다."""
        if result.rows:
            return Absent(label, words, anchors)
        own = SOURCES[self.need.intent]
        asked = [need.intent for need in self.plan.needs] + (["communications", "dlq"] if self.need.intent in {"communications", "dlq", "investigate"} else [])
        others = tuple(dict.fromkeys(SOURCES[intent] for intent in asked if SOURCES[intent] != own))
        return Absent(label, words, anchors, own, others)

    def _blank(self, name, words, anchors):
        """행은 있는데 물은 칸만 비어 있습니다. 자료의 이름만으로는 어느 칸이 비었는지 알 수 없습니다."""
        own = SOURCES[self.need.intent]
        specific = [word for word in words.split("|") if not re.fullmatch(own, word) and word not in {"기록", "내역", "항목", "자료", "실패"}]
        return Absent(name, "|".join([*specific, "값"]), anchors, held=own) if specific else Absent(name, words, anchors)

    def label(self):
        return "|".join(dict.fromkeys(self.columns[name].label for name in self.outputs if name in self.columns)) or "."

    def write(self):
        operation = _operation(self.need)
        if operation:
            self._calculated(operation)
        else:
            self._single(self.results[0])
        for kind in self.rule.also:
            self.require((Unsure("제공하지 않는 정보", "UNKNOWN"),) if kind == "unsure" else (Absent("값이 없는 행", self.label()),))
        for phrase in self.rule.phrases:
            self.require((Say("PHRASE", phrase),))

    def _unread(self, result, label):
        """조회하지 않았거나 읽지 못한 요구입니다."""
        operand, response = result.operand, result.response
        anchors = self.anchors(operand.target)
        if operand.ask:
            for slot in operand.ask:
                self.require((Ask(slot),))
            return True
        if operand.blocked:
            if operand.unmet:
                self.unsure = True
                self.require((Skipped(label, self.rule.only_if[2], operand.unmet),))
                return True
            self.require((Unsure(label, "UNKNOWN", anchors),), (Absent(label, ".", anchors),), (Ask("period"),))
            return True
        reason = {"DENIED": "DENIED", "OUT_OF_RETENTION": "RETENTION", "SOURCE_UNAVAILABLE": "UNAVAILABLE",
                  "TIMEOUT": "UNAVAILABLE", "FAILED": "UNAVAILABLE"}.get(response.status)
        if reason:
            self.require((Unsure(label, reason, anchors),))
            return True
        return False

    def _single(self, result):
        label = self.label()
        if self._unread(result, label):
            return
        if self.rule.special == "unsure":
            self.require((Unsure(label, "UNKNOWN", self.anchors(result.operand.target)),))
            return
        if self.need.intent in {"investigate", "investigateService"}:
            self._investigation(result)
        elif self.need.intent == "fleet":
            self._fleet(result)
        elif self.need.intent == "deployHistory":
            self._table(result, _joined_deploys(result.rows, self.outputs), _joined_deploys(result.every, self.outputs))
        elif OUTPUTS[self.need.intent][0] in {"tc.eqp.getConnectionState", "tc.eqp.getOperationalSnapshot", "tc.eqp.readRegistration"}:
            self._entity(result)
        elif self.need.intent == "permissions":
            self._entity(result)
        elif self.need.intent == "modelDefinition":
            self._model(result)
        else:
            self._table(result, result.rows, result.every)

    # ---- 항목 하나짜리 자료

    def _entity(self, result):
        anchors, target = self.anchors(result.operand.target), result.operand.target
        if not result.rows:
            self.require((self._none(result, self.label(), self.label(), anchors),))
            return
        item, cells = result.rows[0], []
        hidden = result.response.missing
        for name in self.outputs:
            column = self.columns[name]
            value = item.values.get(column.path)
            if self.rule.asked and column.kind == "list":
                for wanted in self.rule.asked:
                    held = wanted in value
                    self.require((Rows(name, ((Cell("text", (wanted,), column.path, column.label),),)),) if held
                                 else (Absent(name, re.escape(wanted), anchors),))
                continue
            if value is None and hidden:
                self.require((Unsure(name, "PARTIAL", anchors),))
            elif value is None or value == []:
                self.require((self._blank(name, column.label, anchors),))
            elif column.kind == "list":
                self.require((Rows(name, tuple((Cell("text", (entry,), column.path, column.label),) for entry in value), anchors=anchors),))
            else:
                cell = _cell(column, name, item)
                cells.append(cell)
                if value == "UNKNOWN":
                    self.unsure = True
                if not self.rule.optional:
                    self.require((Rows(name, ((cell,),), anchors=anchors + self._setting_name(name)),))
                if column.kind == "state":
                    # LOT 상태의 '진행'은 '진행 작업'에도 나오므로 이름 바로 뒤의 값만 봅니다
                    self.truths.append(Truth(column.path, (value,), column.label, self.anchors(target), column.path != "lotStatus"))
        if self.rule.one_line and len(cells) > 1:
            self.require((Rows("한 줄", (tuple(cells),), anchors=anchors),))

    def _setting_name(self, name):
        """숫자 설정을 여럿 물었을 때 이름과 값이 바뀌지 않았는지 가릅니다. 이름이 서로 겹치면 가를 수 없습니다."""
        numbers = [other for other in self.outputs if self.columns[other].kind == "number"]
        words = [word for other in numbers for word in self.columns[other].label.split("|")]
        if name not in numbers or len(numbers) < 2 or len(set(words)) != len(words):
            return ()
        return (Anchor(tuple(self.columns[other].label for other in numbers), numbers.index(name), name, True),)

    def _model(self, result):
        """행마다 한 종류의 이름만 있습니다. 종류별로 있는 이름과 없는 종류를 말해야 합니다."""
        anchors = self.anchors(result.operand.target)
        outputs = [name for name in self.outputs if name not in {"modelParameter", "modelParameterValue"}]
        kinds = [name for name in outputs if name in _TYPES]
        held = {name: [item.values[self.columns[name].path] for item in result.rows if self.columns[name].path in item.values] for name in outputs}
        if self.rule.special == "blank":
            self.require((Absent("빈 이름", r"빈|비어|공란|이름", anchors),))
            return
        if self.rule.special == "shared":
            common = sorted(set(held[outputs[0]]) & set(held[outputs[1]]))
            self.require((Rows("공통 이름", tuple((Cell("text", (name,), "name"),) for name in common)),) if common
                         else (Absent("공통 이름", r"같은|공통|양쪽|겹치|동일|모두", anchors),))
            return
        for name in outputs:
            column = self.columns[name]
            wanted = [value for value in held[name] if not self.rule.asked or value in self.rule.asked]
            kind = (Anchor(tuple(_TYPES[other] for other in kinds), kinds.index(name), name),) if name in kinds and len(kinds) > 1 else ()
            if self.rule.special == "empty_kinds" and wanted:
                continue
            if wanted:
                self.require((Rows(name, tuple((Cell(column.kind, (value,), column.path, column.label),) for value in wanted),
                                   anchors=anchors + kind),))
                if column.kind == "state":
                    self.truths.append(Truth(column.path, tuple(wanted), column.label, anchors))
            else:
                about = "|".join(map(re.escape, self.rule.asked)) if self.rule.asked else column.label
                self.require((self._blank(name, about, anchors) if result.rows else self._none(result, name, about, anchors),))
        if self.rule.special == "empty_kinds" and all(held.values()):
            self.require((Absent("비어 있는 유형", r"유형|종류|비어|정의", anchors),))
        pair = [name for name in self.outputs if name not in outputs]
        if pair:
            rows = [item for item in _filtered(result.rows, self.rule) if "row.paramName" in item.values]
            names = [name for name in dict.fromkeys(("modelParameter", *pair)) if name in pair or self.rule.equal]
            found = tuple(tuple(_cell(self.columns[name], name, item) for name in names) for item in rows)
            about = "|".join(re.escape(value) for _, values in self.rule.equal for value in values) or "파라미터"
            self.require((Rows("모델 파라미터", found, anchors=anchors),) if found else (Absent("모델 파라미터", about, anchors),))

    # ---- 여러 행짜리 자료

    def _about(self, label):
        """없다고 말해야 할 때 답이 가리켜야 하는 말입니다."""
        names = [re.escape(value) for path, values in self.rule.equal for value in values if path not in {"level", "status", "portType", "deployStatus"}]
        return "|".join(names) or label

    def _table(self, result, rows, every):
        rule, anchors, label = self.rule, self.anchors(result.operand.target), self.label()
        status, truncated = result.response.status, result.response.missing == ("truncatedItems",)
        if rule.same_as:
            path = "entry.occurredAt"
            point = self.plan.results[rule.same_as[0] - 1][0]
            extreme = _extremes(point, self.plan.rules[rule.same_as[0] - 1], "occurredAt")
            if extreme is None:
                self.require((Absent(label, label, anchors),), (Unsure(label, "UNKNOWN", anchors),))
                return
            rows = tuple(item for item in rows if item.values.get(path) == extreme[1])
            every = tuple(item for item in every if item.values.get(path) == extreme[1])
        kept = _applied(_filtered(rows, rule)) if self.need.intent == "parameters" and not rule.filters("currentlyApplied") else _filtered(rows, rule)
        whole = _filtered(every, rule)
        if rule.special in {"repeated_name", "repeated_message", "missing_message"}:
            kept = whole = _repeated(kept, rule.special)
        if rule.special == "same_ids":  # 실행 ID와 시나리오 ID가 같은 행이 있는지 물었습니다
            kept = whole = tuple(item for item in kept if item.values["runId"] == item.values["scenarioId"])
        if not kept and status == "PARTIAL":
            self.require((Unsure(label, "PARTIAL", anchors),))
            return
        counting = _COUNTS.get(self.need.intent)
        counted = [name for name in self.outputs if name == counting] or (["count"] if rule.count else [])
        if not kept and not (rule.split or counted and rule.distinct):
            own = _condition(rule) if every else ()  # 자료가 한 건도 없으면 조건을 붙이지 않은 건수도 0건입니다
            if counted and own is not None:
                self.single(result, "건수", "건", 0, anchors + self.meaning(result), own)
            self.require((self._none(result, label, self._about(label) if rows else f"{self._about(label)}|{label}", anchors),))
            return
        if counted or rule.over is not None:
            self._counts(result, kept, whole, anchors + self.meaning(result))
        outputs = [name for name in self.outputs if name != counting]
        if rule.count and self.need.intent in {"repairTasks", "quarantine"}:
            return  # 몇 건인지만 물었습니다. 번호 목록은 덧붙여도 되지만 요구하지 않습니다
        if outputs and kept:
            self._listed(result, kept, whole, outputs, anchors, truncated, self._outside(rows, kept, outputs[0]))

    def _exact(self, value, unit, label, anchors):
        return Rows(label, ((Cell("count", (value,), "count", unit),),), anchors=anchors)

    def _counts(self, result, kept, whole, anchors):
        rule, total = self.rule, _summary(result)
        partial = result.response.status == "PARTIAL"
        truncated = result.response.missing == ("truncatedItems",)

        def counted(rows, narrowed, name, extra=()):
            known = total["total.count"] if total and not narrowed else None if partial else len(rows)
            exact = (self._exact(known if known is not None else len(rows), "건", name, anchors + extra),)
            unknown = (Unsure(name, "PARTIAL", anchors),)
            if known is not None:
                if known == 0:
                    self.absent = True
                self.require(exact)
                own = _condition(rule if name not in _SIDE_NAMES else replace(rule, direction=None, equal=((rule.split, (name,)), *rule.equal)))
                if own is not None:
                    self.single(result, name, "건", known, anchors + extra, own)
            elif truncated:  # 목록이 잘려 셀 수 없지만, 나눠 읽어 정확히 셌다면 그것도 맞습니다
                self._seen(result, anchors + extra)
                self.require(unknown, exact)
            else:
                self.require(unknown)
            return known

        if rule.over is not None:
            known = counted(whole, _narrowed(rule), "건수")
            if known is None:
                return
            self.requirements[-1] = Requirement(((Say("OVER" if known > rule.over else "UNDER", rule.over),), *self.requirements[-1].options))
            return
        if rule.split and (whole or partial):  # 전체가 0건이면 나눈 건수도 0건이라 따로 말하지 않아도 됩니다
            for side, anchor in _side_anchors(rule.split):
                counted(tuple(item for item in whole if item.values.get(rule.split) == side), True, side, (anchor,))
            if not rule.total:
                return
        counted(whole, _narrowed(rule), "건수", self._part(result, len(whole)) if _narrowed(rule) else ())
        if rule.distinct:
            names = {item.values.get("messageName") for item in whole}
            exact = (self._exact(len(names), "종", "서로 다른 이름 수", ()),)
            self.require(exact, (Unsure("서로 다른 이름 수", "PARTIAL", anchors),)) if truncated else self.require(exact)

    def _part(self, result, count):
        """조건에 맞는 건수를 전체 건수나 반대 방향 건수와 바꿔 말하지 않았는지 가르는 이름입니다."""
        rule = self.rule
        if rule.direction:
            sides, shown = tuple(pattern for _, pattern in _SIDES["direction"]), rule.direction
            index = [side for side, _ in _SIDES["direction"]].index(rule.direction)
        else:
            values = [value for _, wanted in rule.equal for value in wanted if isinstance(value, str)]
            sides, index, shown = ("|".join(f"{_pattern(value)}|{STATE_WORDS.get(value, '(?!)')}" for value in values) or "(?!)",), 0, "조건"
        names = sides if len(result.every) == count else (*sides, _WHOLE)  # 모두 조건에 맞으면 전체 건수도 같은 값입니다
        return (Anchor(names, index, shown, True, len(sides) if len(names) > len(sides) else None),) if len(names) > 1 else ()

    def _outside(self, rows, kept, name):
        """조건에 맞는 행에는 없고 다른 행에만 있는 이름입니다."""
        column = self.columns[name]
        if not _narrowed(self.rule) or column.kind != "text" or len(self.plan.needs) > 1:
            return ()
        inside = {item.values.get(column.path) for item in kept}
        texts = {item.values.get(column.path) for item in rows} - inside - {None}
        return tuple(sorted(text for text in texts if text not in self.plan.question.text))

    def _listed(self, result, kept, whole, outputs, anchors, truncated, outside):
        rule = self.rule
        when = next((self.columns[name].path for name in outputs if self.columns[name].kind == "time"), None)
        when = when or {"communications": "occurredAt", "dlq": "entry.occurredAt", "demoScenario": "createdAt", "deployHistory": "startedAt",
                        "traceSearch": "startedAt", "serverLogs": "occurredAt", "serverErrors": "occurredAt", "parameters": "updatedAt",
                        "equipmentLogs": "occurredAt", "repairTasks": "createdAt", "trace": "startedAt"}.get(self.need.intent)
        if rule.split and rule.pick:
            for side, anchor in _side_anchors(rule.split):
                rows = tuple(item for item in kept if item.values.get(rule.split) == side)
                self._picked(result, rows, outputs, when, (*anchors, anchor), replace(rule, equal=((rule.split, (side,)),)))
            return
        if rule.pick:
            self._picked(result, kept, outputs, when, anchors, rule)
            return
        if rule.split:
            outputs = [*outputs, {"direction": "direction", "source": "commSource"}[rule.split]]
        self._every(kept, whole, outputs, anchors, truncated, result, outside)

    def _picked(self, result, rows, outputs, when, anchors, rule):
        label, given = self.label(), anchors
        if not rows:
            self.require((Unsure(label, "PARTIAL", anchors),) if result.response.status == "PARTIAL" else (Absent(label, label, anchors),))
            return
        if "longest" in rule.pick:
            longest = max(item.values["durationMs"] for item in rows)
            chosen = tuple(item for item in rows if item.values["durationMs"] == longest)
            exact = Rows("가장 긴 한 건", _distinct(self._cells(item, outputs) for item in chosen), anchors=anchors)
            self.require((exact,), *(((Unsure("가장 긴 한 건", "PARTIAL", anchors),),) if result.response.status == "PARTIAL" else ()))
            return
        extreme = _extremes(result, rule, when)
        # 처음과 마지막을 서로 다른 기간에서 따로 물어도 둘을 바꿔 말하면 틀린 답입니다
        picks = {pick for need, other in zip(self.plan.needs, self.plan.rules, strict=True) if (need.intent, need.target) == (self.need.intent, self.need.target) for pick in other.pick}
        both = {"first", "last"} <= picks
        if "only" in rule.pick:
            if result.response.status != "SUCCESS":
                self.require((Unsure(label, "PARTIAL", anchors),))
            elif len(rows) == 1:
                self._rows("한 건", rows, outputs, anchors)
            else:  # 여러 건이면 하나로 고를 수 없다고 하거나 모두 보여 줍니다
                every = Rows(label, _distinct(self._cells(item, outputs) for item in rows), len(rows), anchors, min(len(rows), LISTED))
                self.require((Unsure(label, "UNKNOWN", anchors),), (every,), (self._exact(len(rows), "건", "건수", anchors),))
            return
        for pick, value in zip(("first", "last"), extreme, strict=True):
            if pick not in rule.pick:
                continue
            if value is None:
                self.require((Unsure(label, "PARTIAL", anchors),))
                continue
            chosen = tuple(item for item in rows if item.values.get(when) == value)
            name = {"first": "처음", "last": "마지막"}[pick]
            own = _condition(rule)
            if own is not None:
                self.single(result, f"{name} 시각", "시각", _local(value), given, (_ENDS[("first", "last").index(pick)], *own))
            anchors = (*given, Anchor(_ENDS, ("first", "last").index(pick), name, True)) if both and (len(rule.pick) < 2 or extreme[0] != extreme[1]) else given
            if chosen:
                self._rows(name, chosen, outputs, anchors, optional=result.response.missing == ("retention",))
            else:  # 처음 시각은 요약에 있지만 그 행은 100개 밖입니다
                self.require((Rows(name, ((Cell("time", (_local(value),), when),),), anchors=anchors),
                              *(() if all(self.columns[output].kind == "time" for output in outputs) else (Unsure(label, "PARTIAL", anchors),))))

    def _rows(self, name, items, outputs, anchors, optional=False):
        rows = _distinct(self._cells(item, outputs) for item in items)
        options = [(Rows(name, rows, anchors=anchors),)]
        if optional:
            options.append((Unsure(name, "PARTIAL", anchors),))
        self.require(*options)

    def _cells(self, item, outputs):
        cells = []
        for name in outputs:
            cell = _cell(self.columns[name], name, item)
            if cell is not None:
                cells.append(cell)
        return tuple(cells)

    def _every(self, kept, whole, outputs, anchors, truncated, result, outside):
        """고른 행을 모두 보여 줘야 합니다. 못 읽은 행이 있으면 일부라는 말도 필요합니다."""
        label = self.label()
        if self.rule.each:  # 같은 사유 코드여도 항목마다 보여 달라고 했습니다
            outputs = ["failedAt", *outputs]
        for name in outputs:  # 물은 값이 자료에 하나도 없는 항목입니다
            if not any(self.columns[name].path in item.values for item in kept):
                self.require((self._blank(name, self.columns[name].label, anchors),))
        rows = tuple(row for row in _distinct(self._cells(item, outputs) for item in kept) if row)
        if not rows:
            return
        long = len(rows) > LISTED
        check = Rows(label, rows, len(whole), anchors, min(20, len(rows)) if long else None, long, outside)
        if result.response.status != "PARTIAL":
            self.require((check,))
        elif not truncated or long:
            self.require((replace(check, noted=False), Unsure(label, "PARTIAL", anchors)), *(((check,),) if truncated else ()))
        elif len(_distinct(self._cells(item, outputs) for item in whole)) == len(rows):
            self.unsure = True  # 잘린 뒤쪽에도 새 값이 없어 답은 맞지만, 일부만 읽었다는 말도 사실입니다
            self.require((check,))
        else:
            self.require((check, Unsure(label, "PARTIAL", anchors)))

    # ---- 설비 현황

    def _fleet(self, result):
        items = result.rows
        if not items:
            self.require((self._none(result, self.label(), "설비|대", ()),))
            return
        text = self.plan.question.text
        told = {(group, item.values[f"{group}.state"]): item.values[f"{group}.count"] for item in items for group in _GROUPS.values() if f"{group}.state" in item.values}
        for name in self.outputs:
            for (group, state), count in told.items() if name != "totalCount" else ():
                if group == _GROUPS[name]:
                    self.single(None, state, "대", count, (), (_state_words(state),), "|".join(_state_words(other) for _, other in told if other != state))
            if name == "totalCount":
                self.single(None, "전체 대수", "대", items[0].values["total.count"], (), (r"전체|총|모두",), "|".join(_state_words(state) for _, state in told))
                self.require((self._exact(items[0].values["total.count"], "대", "전체 대수", ()),))
                continue
            group = _GROUPS[name]
            states = {item.values[f"{group}.state"]: item for item in items if f"{group}.state" in item.values}
            wanted = self.rule.asked or tuple(states)
            patterns = tuple(rf"{_pattern(state)}|{STATE_WORDS.get(state, _pattern(state))}" for state in states)
            others = tuple(eqp for state, item in states.items() if state not in wanted for eqp in item.values[f"{group}.eqpIds"])
            for state in wanted:
                if state not in states:
                    self.require((Absent(state, state, ()),))
                    continue
                item, cell = states[state], Cell("state", (state,), group, self.columns[name].label)
                count = Cell("count", (item.values[f"{group}.count"],), "count", "대")
                owner = (Anchor(patterns, tuple(states).index(state), state),) if len(wanted) > 1 else ()  # 상태를 여럿 말하면 어느 상태의 값인지도 봅니다
                counted = Rows(state, ((count,) if owner else (cell, count),), anchors=owner, excluded=others)
                members = Rows(state, tuple((Cell("text", (eqp,), "eqpId"),) for eqp in item.values[f"{group}.eqpIds"]), anchors=owner, excluded=others)
                ids, many = bool(_MEMBERS.search(text)), bool(_NUMBERS.search(text))
                if ids and many:
                    self.require((counted, members))
                else:
                    self.require(*(((members,),) if ids else ((counted,),) if many else ((counted,), (members,))))

    # ---- 원인 조사

    def _investigation(self, result):
        """원천에서 확인한 사실과, 원인을 단정하지 않는 말이 있어야 합니다."""
        anchors, label = self.anchors(result.operand.target), self.label()
        if not result.rows:
            self.require((self._none(result, label, label, anchors),) if result.response.status == "EMPTY" else (Unsure(label, "PARTIAL", anchors),))
        else:
            when = "occurredAt"
            name = "messageName" if self.need.intent == "investigate" else "message"
            kind = "text" if name == "messageName" else "long"
            pairs = _distinct((Cell("time", (_local(item.values[when]),), when), Cell(kind, (item.values[name],), name))
                              for item in result.rows)
            total = _summary(result)
            options = [(Rows("관측한 기록", pairs, anchors=anchors, least=1),)]
            if kind == "text":
                options.append((Rows("관측한 기록", _distinct((pair[1],) for pair in pairs), anchors=anchors, least=1),))
            if kind == "long":
                options += [(Rows("관측한 오류", tuple((Cell("text", (code,), "eventCode"),) for code in sorted(
                    {item.values["eventCode"] for item in result.rows if "eventCode" in item.values})), least=1),)]
            if total:
                options.append((self._exact(total["total.count"], "건", "건수", anchors),))
            self.require(*options)
        self.unsure = self.absent = True
        if result.rows:  # 기록이 하나도 없으면 없다는 말이 곧 원인을 알 수 없다는 뜻입니다
            self.require((Say("CAUSE"),))

    # ---- 비교·합계·차이

    def _calculated(self, operation):
        need, rule = self.need, self.rule
        name = self.outputs[0]
        column = self.columns[name]
        aliases = _operand_names(self.results)
        values, shown = [], []
        for index, result in enumerate(self.results):
            anchors = (Anchor(aliases, index, result.operand.target or ""),) if len(set(aliases)) > 1 else ()
            if result.operand.ask or result.operand.blocked or result.response.status not in {"SUCCESS", "EMPTY", "PARTIAL"}:
                before = self.anchors
                self.anchors = lambda target, anchors=anchors: anchors
                self._unread(result, column.label)
                self.anchors = before
                values.append(None)
                continue
            value, exact = self._operand_value(result, name, column)
            values.append(value if exact else None)
            check = self._operand_check(result, name, column, value, anchors)
            shown.append(check)
            if exact:
                own = _condition(rule)
                if own is not None and (name == "count" or column.kind == "time" and value):
                    self.single(result, "항의 건수" if name == "count" else "항의 시각", "건" if name == "count" else "시각", value, anchors, own)
                if value in (0, None, ()):
                    self.absent = True
                options = [(check,)] + ([(self._none(result, name, column.label, anchors),)] if value in (0, None, ()) else [])
                if name == "count" and not _EACH.search(self.plan.question.text):  # 결과만 물었으면 항마다 말하지 않아도 됩니다
                    options.append((Quiet("항의 건수", (value,), anchors),))
                self.require(*options)
            else:
                if name == "count":
                    self._seen(result, anchors)
                self.require((Unsure(name, "PARTIAL", anchors),), *(((check,),) if check else ()))
            if column.kind == "state" and value:
                self.truths.append(Truth(column.path, (value,), column.label, anchors))
        if any(value in (None, ()) for value in values):  # 한쪽 값이 없으면 비교를 확정하지 못한다고 말해도 됩니다
            self.unsure = True
        if None in values:
            if any(result.operand.ask for result in self.results):
                return
            if name in {"count"}:
                self.require((Unsure("계산", "UNKNOWN"),))
            return
        if operation == "SUM":
            self.require((self._exact(sum(values), "건", "합계", ()),))
            self.single(None, "합계", "건", sum(values), (), (r"합|더하",))
        elif name == "communications":
            return
        elif len(values) == 2:
            order = (0, 1)
            if operation == "DIFFERENCE":
                order = tuple(index for role in ("COMPARAND", "BASELINE") for index, result in enumerate(self.results) if result.operand.role == role)
            first, second = (values[index] for index in order)
            kind = "number" if name == "count" else "time" if column.kind == "time" else "state"
            sign = (first > second) - (first < second) if kind != "state" else 0 if first == second else 1
            gap = abs(first - second) if kind == "number" else None
            self.require((Relation("비교" if operation == "COMPARE" else "차이", tuple(aliases[index] for index in order), sign,
                                   gap if operation == "DIFFERENCE" else None, kind, kind != "state" and bool(_COMPARING.search(self.plan.question.text)),
                                   (first, second) if kind == "time" else ()),))

    def _operand_value(self, result, name, column):
        """(값, 확정했는지)입니다."""
        rule = self.rule
        rows, partial = _filtered(result.rows, rule), result.response.status == "PARTIAL"
        if name == "count":
            total = _summary(result)
            if total and not _narrowed(rule):
                return total["total.count"], True
            whole = result.response.missing == ("truncatedItems",)
            return len(_filtered(result.every, rule)) if whole else len(rows), not partial
        if column.kind == "time":
            extreme = _extremes(result, rule, column.path)
            value = extreme[1 if "last" in rule.pick else 0] if extreme else None
            return (_local(value) if value else None), not partial or value is not None
        if name == "communications":
            return tuple(sorted({item.values["messageName"] for item in rows})), not partial
        return rows[0].values.get(column.path) if rows else None, not partial

    def _operand_check(self, result, name, column, value, anchors):
        if name == "count":
            return self._exact(value, "건", "건수", anchors)
        if value in (None, ()):
            return self._none(result, name, column.label, anchors)
        values = value if name == "communications" else (value,)
        return Rows(name, tuple((Cell(column.kind, (entry,), column.path, column.label),) for entry in values), anchors=anchors)


_COMPARING = re.compile(r"더|많|적|비교|늘|줄|차이|이른|늦|앞|빼|뺀|비해|기준|다른")
_EACH = re.compile(r"각|따로|나란히|순서대로|비교|보여|구간별|세 ?주|보고")
_MEMBERS = re.compile(r"명단|목록|어떤|어느|뭐|무엇|설비명|리스트|어디|누구|ID|이름")
_NUMBERS = re.compile(r"몇|대수|집계|나뉘|나눠|갯수|개수|비율|수를|수만")


def _distinct(rows):
    return tuple(dict.fromkeys(rows))


def _applied(rows):
    """파라미터는 지금 적용 중인 버전의 값이 답입니다. 적용 중인 행이 없으면 있는 행을 모두 봅니다."""
    applied = tuple(item for item in rows if item.values.get("currentlyApplied"))
    return applied or rows


def _repeated(rows, special):
    if special == "missing_message":
        return tuple(item for item in rows if "identity.messageName" not in item.values)
    path = "identity.workflowName" if special == "repeated_name" else "identity.messageName"
    counted = Counter(item.values[path] for item in rows)
    return tuple(item for item in rows if counted[item.values[path]] > 1)


def _joined_deploys(rows, outputs):
    """배포 요약과 대상 항목을 배포 번호로 묶습니다. 설비별 값을 물었으면 대상마다 한 행입니다."""
    summaries = {item.values["deployKey"]: item for item in rows if "deployStatus" in item.values}
    if not {"deployTarget", "deployTargetStatus", "deployError"} & set(outputs):
        return tuple(summaries.values())
    joined = []
    for item in rows:
        if "target.eqpId" in item.values and item.values["deployKey"] in summaries:
            joined.append(Item(item.ref, MappingProxyType({**summaries[item.values["deployKey"]].values, **item.values})))
    return tuple(joined)


def _side_anchors(path):
    patterns = tuple(pattern for _, pattern in _SIDES[path])
    return tuple((side, Anchor(patterns, index, side)) for index, (side, _) in enumerate(_SIDES[path]))


def _date_names(period, now):
    day, today = period.start.astimezone(KST).date(), now.astimezone(KST).date()
    words = {word for word, back in _WORDS.items() if today - timedelta(days=back) == day}
    return "|".join([rf"{day.month}월\s*{day.day}일", rf"{day:%m-%d}", rf"{day.month}/{day.day}(?!\d)", *sorted(words)])


def _operand_names(results):
    """비교할 항을 답에서 구별하는 이름입니다. 설비가 같으면 날짜, 날짜도 같으면 시작 시각으로 구별합니다."""
    targets = [result.operand.target for result in results]
    if len(set(targets)) == len(targets) and None not in targets:
        return tuple(_pattern(name) for name in targets)
    starts = [result.operand.period.start.astimezone(KST) if result.operand.period else None for result in results]
    if None in starts:
        return tuple(_pattern(name or "?") for name in targets)
    if len({start.date() for start in starts}) == len(starts):
        return tuple(_date_names(result.operand.period, NOW) for result in results)
    lead = r"(?<!~)(?<!~ )(?<!- )(?<!부터 )(?<!에서 )(?<!\d)"
    names = []
    for start in starts:
        hour = start.hour % 12 or 12
        minute = rf"\s*{start.minute}분" if start.minute else r"(?!\s*\d+분)"
        until = r"(?!(?::\d{2})?\s*(?:전\s*)?까지)"  # '…09:00까지'는 앞 구간의 끝입니다
        names.append(rf"{lead}0?{start.hour}:{start.minute:02d}{until}|{lead}0?{start.hour}시{minute}{until}|{lead}0?{hour}시{minute}{until}")
    return tuple(names) if len(set(names)) == len(names) else tuple("(?!)" for _ in names)


# ---------------------------------------------------------------- 답에 나와도 되는 값

def _numbers_of(rows):
    """행에서 셀 수 있는 건수들입니다. 방향별·이름별 건수를 말해도 지어낸 값이 아닙니다."""
    counts = {len(rows)}
    for paths in (("direction",), ("messageName",), ("source",), ("entry.reasonCode",), ("direction", "messageName"), ("entry.stage",),
                  ("level",), ("service",), ("status",), ("deployStatus",), ("target.status",), ("exceptionType",), ("eventCode",),
                  ("target.eqpId",), ("eqpId",), ("runState",), ("mode",), ("scenarioId",), ("repairAction",), ("reasonCode",),
                  ("service", "level"), ("portState",), ("portType",), ("operation",), ("deployKey",), ("entry.messageName",),
                  ("identity.workflowName",), ("identity.messageName",), ("row.paramName",), ("paramName",), ("paramVersion",),
                  ("row.secsMsgName",), ("row.socketMsgName",), ("row.mesMsgName",)):
        found = Counter(tuple(item.values[path] for path in paths) for item in rows if all(path in item.values for path in paths))
        counts |= {len(found), *found.values(), sum(found.values())}
    counts |= {len(value) for item in rows for value in item.values.values() if isinstance(value, list)}
    return counts


_REASONED = ("entry.reasonCode", "entry.reasonMessage", "entry.stage", "reasonCode", "reasonMessage", "errorCode", "errorMessage", "target.errorCode",
             "target.errorMessage", "eventCode", "exceptionType", "message")
# 답이 덧붙이기 쉬운 설비의 지금 상태와, 그 상태를 말한 것이 분명한 앞말입니다
_TOLD = (("tc.eqp.getConnectionState", "runtimeState.connectionState", r""),
         ("tc.eqp.getOperationalSnapshot", "runtimeState.eqpState", r"(?:운영|가동|설비|장비)\s*상태"),
         ("tc.eqp.getOperationalSnapshot", "runtimeState.controlState", r"제어\s*(?:상태|모드)"),
         ("tc.eqp.getOperationalSnapshot", "lotStatus", r"(?:LOT|로트)\s*상태"),
         ("tc.eqp.readRegistration", "commInterface", r"통신\s*(?:방식|인터페이스)|[Cc]omm\s*Interface"),
         ("tc.eqp.readRegistration", "commMode", r"(?:통신|접속)\s*모드|[Cc]omm\s*Mode"))


def _unasked(plan: _Plan, subjects, truths):
    """묻지 않았어도 답이 말하면 가상 공장과 같아야 하는 설비 상태입니다."""
    asked = {(truth.field, truth.anchors) for truth in truths}
    return tuple(Truth(path, (item.values[path],), label, _anchors(subjects, index), False)
                 for tool, path, label in _TOLD for index, eqp in enumerate(subjects) if (path, _anchors(subjects, index)) not in asked
                 for item in plan.world.complete(tool, {"eqp": eqp}) if path in item.values)


# 답이 없다고 말할 수 있는 칸과 그 칸을 부르는 말입니다. 함께 물은 다른 자료에도 있는 이름은 그 자료를 묻지 않았을 때만 봅니다
_VOIDS = (("tc.eqp.getOperationalSnapshot", "activeWorks", r"(?:진행|처리|현재|활성)\s*(?:중인\s*)?작업(?:의?\s*(?:번호|ID|식별자))?"),
          ("tc.eqp.getOperationalSnapshot", "currentLot.lotId", r"LOT\s*(?:ID|번호|식별자)"),
          ("tc.eqp.getOperationalSnapshot", "currentLot.carrierId", r"(?:LOT의?|현재)\s*캐리어(?:\s*(?:ID|번호|식별자))?"),
          ("tc.model.read", "row.secsMsgName", r"SECS\s*메시지"), ("tc.model.read", "row.socketMsgName", r"(?:SOCKET|소켓)\s*메시지"),
          ("tc.model.read", "row.mesMsgName", r"MES\s*메시지"))
_RECORDED = frozenset({"communications", "dlq", "demoScenario"})


def _voids(plan: _Plan, subjects):
    intents = {need.intent for need in plan.needs}
    return tuple(Void(words, any(item.values.get(path) for item in plan.world.complete(tool, {"eqp": eqp})), _anchors(subjects, index))
                 for tool, path, words in _VOIDS if tool != "tc.model.read" or "modelDefinition" in intents for index, eqp in enumerate(subjects))


def _records(plan: _Plan, subjects):
    return tuple(Record(need.intent, result.every, result.response.status in {"SUCCESS", "EMPTY"} or result.response.missing == ("truncatedItems",),
                        _anchors(subjects, subjects.index(result.operand.target)), _shown_period(result))
                 for need, results in zip(plan.needs, plan.results, strict=True) if need.intent in _RECORDED
                 for result in results if result.response and result.response.status in {"SUCCESS", "EMPTY", "PARTIAL"} and result.operand.target in subjects)


def _values_of(items):
    """행에 적힌 (글, 수, 시각)입니다."""
    texts, numbers, times = [], set(), set()
    for value in (value for item in items for value in item.values.values() if not isinstance(value, bool)):
        if isinstance(value, int):
            numbers.add(value)
        elif isinstance(value, list):
            texts += value
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}T[\d:.]+Z", value):
            times.add(_local(value))
        else:
            texts.append(value)
    return texts, numbers, times


def _reasons_of(rows):
    return [" ".join(item.values[path] for path in _REASONED if path in item.values) for item in rows]


def _known(plan: _Plan, extra: Iterable[Result]) -> Known:
    setting = plan.setting
    texts, numbers, times = [plan.question.text], {0, 50, 99, 100}, {setting.now.astimezone(KST).replace(tzinfo=None)}
    dates = {setting.now.astimezone(zone).date() for zone in (KST, setting.zone)}
    counts: list[int] = []
    reasons: list[str] = []
    # 모델 변경은 정답표가 적은 설비의 모델을 읽고 답하므로 그 모델의 이름이 답에 나올 수 있습니다.
    texts += [plan.world.equipment(name)["model"] for need in parse_needs(plan.question.needs) if _told(need).kind == "MODEL_CHANGE"
              for name in re.findall(r"(?<![A-Za-z0-9_-])[A-Z][A-Z0-9]*-[A-Z0-9]+", need.detail)]
    for result in (*(entry for group in plan.results for entry in group), *extra):
        operand = result.operand
        texts.append(operand.target or "")
        if operand.period:
            start, end = (value.astimezone(KST).replace(tzinfo=None) for value in (operand.period.start, operand.period.end))
            times |= {start, end, end - timedelta(seconds=1)}
            length = end - start
            limits = [value for pair in (result.response.missing_ranges if result.response else ()) for value in pair]
            times |= {_local(value) for value in limits}
            dates |= {start.date() + timedelta(days=index) for index in range(length.days + 2)}
            numbers |= {int(length.total_seconds()) // size for size in (1, 60, 3_600, 86_400, 604_800)}
        rows = tuple({item.ref: item for item in (*result.every, *result.rows)}.values())
        reasons += _reasons_of(rows)
        said, counted, dated = _values_of((*rows, *(result.response.items if result.response else ())))
        texts += said
        times |= dated
        numbers |= counted | _numbers_of(rows) | _numbers_of(result.rows)
        total = _summary(result)
        counts.append(total["total.count"] if total else len(rows))
    numbers |= {sum(counts), *(abs(left - right) for left in counts for right in counts), len(plan.needs)}
    numbers |= {count - 50 for count in numbers if count > 50}
    for operands, rule in zip(plan.results, plan.rules, strict=True):
        found = [len(_filtered(result.every, rule)) for result in operands]
        numbers |= {sum(found), *(abs(left - right) for left in found for right in found)}
    dates |= {value.date() for value in times}
    return Known(tuple(dict.fromkeys(texts)), frozenset(numbers), frozenset(times), frozenset(dates),
                 tuple(dict.fromkeys(filter(None, reasons))))


_RELATED = (("tc.dlq.list", "eqp"), ("tc.logs.equipment", "eqp"), ("tc.eqp.getConnectionState", "eqp"), ("tc.eqp.getOperationalSnapshot", "eqp"),
            ("tc.eqp.readRegistration", "eqp"), ("tc.model.read", "eqp"), ("tc.deploys.history", "scope"), ("tc.eqp.quarantine", "scope"),
            ("tc.eqp.repairTasks", "scope"))
# 조사가 앞에서 본 기간이나 값으로 이어서 볼 수 있는 자료입니다
FOLLOWED = frozenset(tool for tool, _ in _RELATED if "from" in TOOLS[tool][0]) | {"tc.traces.read", "tc.code.search"}


def _related(plan: _Plan):
    """조사 문항의 답이 덧붙일 수 있는 관련 자료입니다. 같은 설비·서비스의 앞뒤 로그·추적·코드까지 봅니다."""
    found = []
    for need, results in zip(plan.needs, plan.results, strict=True):
        operand = results[0].operand if results else None
        if need.intent not in {"investigate", "investigateService"} or operand is None or operand.period is None or not operand.target:
            continue
        window = {"from": utc_text(operand.period.start), "to": utc_text(operand.period.end)}
        calls = [(tool, {name: operand.target} | (window if "from" in TOOLS[tool][0] else {})) for tool, name in _RELATED
                 if need.intent == "investigate"]
        services = SERVICES if operand.target == ALL else (operand.target,) if need.intent == "investigateService" else ()
        calls += [("tc.logs.service", {"service": name} | window) for name in services]
        seen = [Result(operand, None, rows, rows) for tool, arguments in calls for rows in (plan.world.complete(tool, arguments),)]
        rows = [item for result in (*results, *seen) for item in result.every]
        traces = sorted({item.values[path] for item in rows for path in ("traceId", "entry.traceId") if path in item.values})[:200]
        seen += [Result(replace(operand, target=trace), None, spans, spans) for trace in traces
                 for spans in (plan.world.complete("tc.traces.read", {"trace": trace}),)]
        symbols = sorted({item.values[path] for item in rows for path in ("eventCode", "exceptionType", "logger") if path in item.values})
        seen += [Result(replace(operand, target=symbol), None, found_code, found_code) for symbol in symbols
                 for found_code in (plan.world.complete("tc.code.search", {"symbol": symbol}),)]
        found += seen
    return found


# ---------------------------------------------------------------- 조사가 이어서 한 조회

# 문제를 기록한 행을 알아보는 칸과 값입니다. 값이 없으면 그 칸이 있는 행이 모두 문제입니다
_TROUBLES = (("entry.occurredAt", None), ("level", {"ERROR", "FATAL"}), ("exceptionType", None), ("status", {"ERROR"}), ("errorMessage", None))
_MOMENTS = ("occurredAt", "entry.occurredAt", "createdAt", "startedAt")


def troubled(item: Item) -> bool:
    return any(path in item.values and (values is None or item.values[path] in values) for path, values in _TROUBLES)


def moment(item: Item) -> datetime | None:
    return next((_local(item.values[path]) for path in _MOMENTS if path in item.values), None)


def replayed(expectation: Expectation, calls: Iterable[Mapping]) -> tuple[Read, ...]:
    """`calls`를 같은 가상 공장에 그대로 다시 물은 결과입니다. 물은 대상도, 앞 조회에서 나온 값도 아닌 것을 조회했으면 넣지 않습니다."""
    plan, found = expectation.plan, []
    if plan is None:
        return ()
    asked = Counter((OUTPUTS[need.intent][0], tuple(sorted(_arguments(OUTPUTS[need.intent][0], result.operand).items())))
                    for need, results in zip(plan.needs, plan.results, strict=True) for result in results if result.response)
    targets = {result.operand.target for results in plan.results for result in results}
    for call in calls:
        tool, arguments = call["tool"], dict(call["arguments"])
        # "오늘"처럼 아직 오지 않은 시각까지 조회해도 지금까지 조회한 것과 같습니다
        until = {"to": min(arguments["to"], utc_text(expectation.now), key=_instant)} if "to" in arguments else {}
        value, key = next(iter(arguments.values()), ""), (tool, tuple(sorted((arguments | until).items())))
        followed, asked[key] = not asked[key], max(0, asked[key] - 1)
        owners = {value} & targets or value == ALL and set(targets) or {owner for read in found if any(value in text for text in _values_of(read.rows)[0]) for owner in read.owners}
        if followed and not owners:
            continue
        response = plan.world.respond(tool, arguments)
        rows = tuple(item for item in response.items if item.ref != SUMMARY) if response.status in {"SUCCESS", "EMPTY", "PARTIAL"} else ()
        total = next((item.values["total.count"] for item in response.items if item.ref == SUMMARY), None)
        period = (_local(arguments["from"]), _local(arguments["to"])) if "from" in arguments else None
        found.append(Read(tool, value, rows, total, response.status in {"SUCCESS", "EMPTY"} or total is not None and total == len(rows),
                          frozenset(owners), followed, period))
    return tuple(found)


def known_from(plan: _Plan, reads: Iterable[Read]) -> Known:
    """문항이 물은 자료와 이어서 조회한 자료에 있는 값입니다. 조회하지 않은 관련 자료는 넣지 않습니다."""
    known = _known(plan, ())
    texts, numbers, times, reasons = list(known.texts), set(known.numbers), set(known.times), list(known.reasons)
    for read in reads:
        said, counted, dated = _values_of(read.rows)
        texts += [read.asked, *said]
        numbers |= counted
        times |= dated | set(read.period or ())
        reasons += _reasons_of(read.rows)
    return Known(tuple(dict.fromkeys(texts)), frozenset(numbers), frozenset(times), known.dates | {value.date() for value in times},
                 tuple(dict.fromkeys(filter(None, reasons))))


# ---------------------------------------------------------------- 문항 전체

def expect(question: Question) -> Expectation:
    """문항 하나의 정답입니다. 자동으로 만들 수 없으면 이유와 함께 MANUAL입니다."""
    try:
        return _expect(question)
    except Unreadable as error:
        return Expectation(question.id, _kind(question), "MANUAL", str(error))


def _kind(question):
    return {"fixture": "data"}.get(question.kind, question.kind)


def _expect(question):
    needs = parse_needs(question.needs)
    if question.kind == "fixed":
        return _fixed(question, needs)
    if not needs:
        return _restyled(question)
    data = tuple(need for need in needs if need.intent not in FIXED_INTENTS | DOCUMENT_INTENTS)
    plan = _Plan(question, data)
    for index in range(len(data)):
        plan.results.append(plan.look_up(index))
    subjects = tuple(dict.fromkeys(result.operand.target for need, results in zip(data, plan.results, strict=True)
                                   if need.intent in EQUIPMENT_INTENTS for result in results if result.operand.target not in {None, ALL}))
    requirements, truths, singles, flags = [], [], [], {"absent": False, "unsure": False, "asking": False}
    positions = iter(range(len(data)))
    for need in needs:
        if need.intent in DOCUMENT_INTENTS:
            requirements.append(Requirement(((Document(question.id),),)))
            continue
        if need.intent in FIXED_INTENTS:
            requirements.append(Requirement(((_told(need),),)))
            flags["unsure"] = True
            continue
        writer = _Writer(plan, next(positions), subjects)
        writer.write()
        requirements += writer.requirements
        truths += writer.truths
        singles += writer.singles
        flags = {name: flags[name] or getattr(writer, name) for name in flags}
    documented = any(need.intent in DOCUMENT_INTENTS for need in needs)
    return Expectation(
        question.id, _kind(question), "READY", "", tuple(requirements), (*truths, *_unasked(plan, subjects, truths)), tuple(singles),
        _records(plan, subjects), _voids(plan, subjects), _known(plan, _related(plan)),
        flags["absent"], flags["unsure"] or documented, flags["asking"] or documented,
        any(need.intent in {"investigate", "investigateService"} for need in data), True, question.presentation,
        _line_limit(question), subjects, _pointed(question, data), question.setting.now,
        tuple(dict.fromkeys((entry.operand.period.start, min(entry.operand.period.end, question.setting.now))
                            for results in plan.results for entry in results if entry.operand.period)), plan)


_POINTING = re.compile(r"(?<![가-힣])(이|그|저|해당|선택한|선택된|고른)\s*(설비|장비)")


def _pointed(question, needs):
    """'이 화면에서 선택한 설비'처럼 질문이 가리킨 말과 그 설비입니다. 가리킴 말이 여럿이거나 이름이 적힌 다른 설비를 받는 말이면 정하지 않습니다."""
    used = {word for need in needs for word in (need.target, *(target for _, target, _ in _OPERAND.findall(need.detail)))}
    names = [name for word, name in (("REQUEST", question.setting.screen), ("HISTORY", question.setting.history)) if word in used and name]
    found = list(_POINTING.finditer(question.text))
    if len(names) != 1 or len({match.groups() for match in found}) != 1:
        return None
    word, noun = found[0].groups()
    others = [text.partition(":")[2] for text in used if text.startswith("EXPLICIT:")]
    if not word.endswith(("한", "된", "른")) and any(re.search(_pattern(name), question.text[:found[0].start()]) for name in others):
        return None
    return rf"(?<![가-힣]){word}\s*{noun}", names[0]


def _line_limit(question):
    found = re.findall(r"(한|두|세|네)\s*(?:줄|문장)(?!씩)", question.text) if question.presentation == "BRIEF" else []
    return " 한두세네".index(found[0]) if len(found) == 1 else None


def _told(need: Need) -> Say:
    """안내만 하는 요구의 말입니다. 실행 요구 가운데 `모델 변경: …`은 변경안을 만들 수 있는 기능이고, `(되묻기 모델·이름)`은 그것을 되물어야 하는 문항입니다."""
    if need.intent != "UNSUPPORTED" or not need.detail.startswith("모델 변경:"):
        return Say(need.intent)
    asked = re.search(r"\(되묻기 ([^()]+)\)$", need.detail)
    return Say("MODEL_CHANGE", tuple(asked[1].split("·")) if asked else ())


def _fixed(question, needs):
    """업무 값 없이 안내만 하는 답입니다."""
    if len(needs) > MAX_NEEDS:
        kinds = [Say("SPLIT")]
    elif not needs:
        kinds = [Say("NO_ANSWER")]  # 없다는 안내 대신 어느 답인지 되물어도 됩니다
    else:
        kinds = []
        for need in needs:
            if need.intent in FIXED_INTENTS:
                kinds.append(_told(need))
                continue
            slots = [slot for slot, text in (("target", need.target), ("period", need.period)) if text.split(":")[0] in {"MISSING", "AMBIGUOUS", "INVALID"}]
            kinds += [Ask(slot) for slot in slots or ["target"]]
    return Expectation(question.id, "fixed", "READY", "", tuple(Requirement(((check,),)) for check in dict.fromkeys(kinds)),
                       known=Known((question.text,), frozenset(), frozenset({_local(utc_text(question.setting.now))}), frozenset()), absent_allowed=True, unsure_allowed=True,
                       asking_allowed=True, values_allowed=False)


def _restyled(question):
    """앞선 답의 모양만 바꾸는 문항입니다. 앞선 답을 만든 요구의 정답을 그대로 지켜야 합니다."""
    prior = question.setting.prior
    if prior is None:
        raise Unreadable("앞선 답을 정하지 않았습니다")
    if prior == "없음":  # 앞선 답이 없는 대화입니다. 고를 답이 없다고 하거나 되묻습니다
        return _fixed(question, ())
    before = expect(replace(question, needs=prior, kind="fixture"))
    return replace(before, kind="data", presentation=question.presentation, limit=_line_limit(question))
