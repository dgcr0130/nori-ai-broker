"""v5 분류의 내부 계약입니다(설계: analysis-v5.md 4~6장).

좌표는 모델에 보낸 마스킹 후 현재 질문의 유니코드 코드포인트이며 시작 포함·끝 제외입니다(SPEC 4.3.2와 같은 좌표계).
모든 타입은 불변이며, understanding 패키지의 모듈 사이에는 이 파일의 타입만 주고받습니다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from zoneinfo import ZoneInfo

type JsonValue = str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]

SPECIAL_INTENTS = ("GENERAL_HELP", "UNSUPPORTED", "CLARIFY", "OUT_OF_SCOPE")
KEEP = "KEEP"
NOT_REQUEST = "NOT_REQUEST"
NONE_OPTION = "NONE"


@dataclass(frozen=True, order=True)
class Span:
    start: int
    end: int

    def __post_init__(self) -> None:
        if not 0 <= self.start < self.end:
            raise ValueError(f"잘못된 구간입니다: {self.start}..{self.end}")

    def text(self, question: str) -> str:
        return question[self.start:self.end]

    def covers(self, other: Span) -> bool:
        return self.start <= other.start and other.end <= self.end

    def overlaps(self, other: Span) -> bool:
        return self.start < other.end and other.start < self.end


# 4.1 절과 비요청 기록

class ClauseMood(StrEnum):
    REQUEST = "REQUEST"        # 요청 어미나 물음으로 끝나는 절
    BACKGROUND = "BACKGROUND"  # 배경 서술
    CONDITION = "CONDITION"    # 조건·양보 선행절("~면", "~더라도")


@dataclass(frozen=True)
class Clause:
    id: str  # "c1"부터 등장 순
    span: Span
    mood: ClauseMood


class NonRequestReason(StrEnum):
    BACKGROUND = "BACKGROUND"
    CONCESSIVE = "CONCESSIVE"
    EXCLUDED = "EXCLUDED"
    QUOTED = "QUOTED"
    NEGATED = "NEGATED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    PARAMETER = "PARAMETER"
    PRESENTATION = "PRESENTATION"
    SELECTOR = "SELECTOR"
    SELF_CONDITION = "SELF_CONDITION"


@dataclass(frozen=True)
class NonRequest:
    span: Span
    reason: NonRequestReason
    clause: str
    mentions: tuple[str, ...]  # 이 기록이 덮는 언급 ID


# 4.1 원문 언급

class MentionType(StrEnum):
    INTENT = "I"        # 등록 의도의 matches·evidence 용어
    TARGET = "T"
    PERIOD = "P"
    VALUE = "V"         # 선행값
    OUTPUT = "O"
    OPERATION = "X"
    DISTRIBUTIVE = "A"  # 분배·독립·열거
    CONDITION = "K"
    WRITE = "W"
    DOC = "Q"
    REFERENCE = "R"     # 대화 참조
    FORMAT = "F"


@dataclass(frozen=True)
class IntentTerm:
    intents: tuple[str, ...]  # 이 구절에서 matches 또는 evidence 짝이 맞은 등록 의도


class TargetKind(StrEnum):
    EXPLICIT = "EXPLICIT"  # 등록 식별자 원문
    REQUEST = "REQUEST"    # "이 화면에서 고른 설비"
    HISTORY = "HISTORY"    # "직전에 조회한 설비"
    ANAPHOR = "ANAPHOR"    # "그 설비", "같은 두 장비"


@dataclass(frozen=True)
class TargetTerm:
    kind: TargetKind
    target_type: str     # 등록 대상 유형(예: EQP)
    value: str | None    # EXPLICIT이면 식별자 원문, 그 밖에는 None
    count: int | None    # 지시어가 가리키는 개수("같은 두 장비"=2), 없으면 None


class PeriodKind(StrEnum):
    EXPLICIT = "EXPLICIT"
    REQUEST = "REQUEST"  # "이 기간", "이 기간 시작"
    HISTORY = "HISTORY"  # "직전 조회 기간", "같은 기간"


class PeriodEdge(StrEnum):
    WINDOW = "WINDOW"  # 시작과 끝을 모두 가진 표현("어제", "7시부터 8시까지")
    FROM = "FROM"      # 시작 경계만("10시부터")
    TO = "TO"          # 끝 경계만("11시까지")
    POINT = "POINT"    # 한 시점("7시 30분")


class ParseStatus(StrEnum):
    VALUE = "VALUE"
    UNPARSED = "UNPARSED"  # 시각처럼 보이나 해석하지 못했습니다


@dataclass(frozen=True)
class PeriodTerm:
    kind: PeriodKind
    edge: PeriodEdge
    status: ParseStatus
    start: datetime | None  # UTC, 포함. REQUEST·HISTORY·UNPARSED이면 None
    end: datetime | None    # UTC, 제외. FROM·POINT·REQUEST·HISTORY·UNPARSED이면 None
    relative_to: str | None  # "같은 날"처럼 기준이 된 앞 P 언급 ID


class Selector(StrEnum):
    EARLIEST = "EARLIEST"
    LATEST = "LATEST"
    ONLY = "ONLY"


class ValueEdge(StrEnum):
    FROM = "FROM"        # "마지막 통신 시각부터"
    TO = "TO"            # "마지막 통신 시각까지"
    POINT = "POINT"      # "그때", "그 시각"
    BETWEEN = "BETWEEN"  # "두 시각 사이"
    NONE = "NONE"        # 경계로 쓰이지 않습니다


class OffsetStatus(StrEnum):
    NONE = "NONE"
    MINUTES = "MINUTES"
    NOT_INTEGER = "NOT_INTEGER"  # "2분 30초 전"


@dataclass(frozen=True)
class ValueTerm:
    outputs: tuple[tuple[str, str], ...]  # (의도, 산출물) 후보. 등록 산출물 용어로 찾습니다
    selector: Selector | None
    offset_status: OffsetStatus
    offset_minutes: int | None  # "5분 전"=-5, "5분 후·뒤·동안"=+5. MINUTES일 때만 값이 있습니다
    edge: ValueEdge
    anaphor: bool               # "그때", "그 시각", "두 시각 사이"처럼 앞의 값을 가리킵니다
    target_modifier: str | None  # "PACK-ORANGE의 첫 시각"에서 수식하는 T 언급 ID


class OutputState(StrEnum):
    POSITIVE = "POSITIVE"
    EXCLUDED = "EXCLUDED"                          # "말고·빼고·제외하고" 바로 앞
    CONCESSIVE = "CONCESSIVE"                      # "~더라도·있어도·없어도·비어도" 절 안
    UNMATCHED_COORDINATE = "UNMATCHED_COORDINATE"  # 긍정 용어와 등위로 묶였지만 용어가 맞지 않는 명사


@dataclass(frozen=True)
class OutputTerm:
    outputs: tuple[tuple[str, str], ...]  # (의도, 산출물). UNMATCHED_COORDINATE이면 빈 튜플
    state: OutputState


class OperationKind(StrEnum):
    COMPARE = "COMPARE"
    SUM = "SUM"
    DIFFERENCE = "DIFFERENCE"


@dataclass(frozen=True)
class OperationTerm:
    kind: OperationKind
    role_marker: Span | None  # "기준으로·보다·에 비해·대비"의 위치. 바로 앞 피연산자가 기준량입니다


class DistributiveKind(StrEnum):
    EACH = "EACH"                # "각각"
    SEPARATE = "SEPARATE"        # "따로", "별도로"
    REGARDLESS = "REGARDLESS"    # "상관없이"
    ENUMERATION = "ENUMERATION"  # "한 번 … 한 번"


@dataclass(frozen=True)
class DistributiveTerm:
    kind: DistributiveKind


@dataclass(frozen=True)
class ConditionTerm:
    self_condition: bool              # "작업 ID가 있다면"처럼 자기 존재 조건
    output: tuple[str, str] | None    # 술어가 가리키는 (의도, 산출물)
    value: str | None                 # 술어 값(등록 displayValues의 키, 예: ONLINE)


class WriteMood(StrEnum):
    COMPLETED = "COMPLETED"
    NEGATED = "NEGATED"
    QUOTED = "QUOTED"
    CANCELLED = "CANCELLED"
    PARAMETER = "PARAMETER"
    PRESENTATION = "PRESENTATION"
    IMPERATIVE = "IMPERATIVE"
    ABOUT_ACTION = "ABOUT_ACTION"  # 가능 여부·필요·방법
    AMBIGUOUS = "AMBIGUOUS"        # 연결형·반말


@dataclass(frozen=True)
class WriteTerm:
    mood: WriteMood


class DocMarker(StrEnum):
    HOW = "HOW"              # "방법", "어떻게"
    EXPLAIN = "EXPLAIN"      # "설명", "무엇인가요"
    PROCEDURE = "PROCEDURE"  # "절차"


@dataclass(frozen=True)
class DocTerm:
    marker: DocMarker


class ReferenceKind(StrEnum):
    RESUME = "RESUME"            # "앞에서 못 끝낸 두 가지 중 두 번째"
    ANSWER = "ANSWER"            # "앞선 답변 두 개 중 첫 번째"
    SKIP_RESUME = "SKIP_RESUME"  # "넘어가고", "건너뛰고"


@dataclass(frozen=True)
class ReferenceTerm:
    kind: ReferenceKind
    ordinal: int | None  # "두 번째"=2
    topic: Span | None   # "DLQ 조회 방법을 설명한 답만"의 주제 구절


class FormatKind(StrEnum):
    BRIEF = "BRIEF"
    LIST = "LIST"
    RESTYLE = "RESTYLE"


@dataclass(frozen=True)
class FormatTerm:
    kind: FormatKind


type Payload = (IntentTerm | TargetTerm | PeriodTerm | ValueTerm | OutputTerm | OperationTerm | DistributiveTerm
                | ConditionTerm | WriteTerm | DocTerm | ReferenceTerm | FormatTerm)

_PAYLOAD_TYPES: dict[MentionType, type] = {
    MentionType.INTENT: IntentTerm, MentionType.TARGET: TargetTerm, MentionType.PERIOD: PeriodTerm,
    MentionType.VALUE: ValueTerm, MentionType.OUTPUT: OutputTerm, MentionType.OPERATION: OperationTerm,
    MentionType.DISTRIBUTIVE: DistributiveTerm, MentionType.CONDITION: ConditionTerm, MentionType.WRITE: WriteTerm,
    MentionType.DOC: DocTerm, MentionType.REFERENCE: ReferenceTerm, MentionType.FORMAT: FormatTerm,
}


@dataclass(frozen=True)
class Mention:
    id: str  # "m1"부터 등장 순. 같은 문구가 두 번 나와도 ID가 다릅니다
    type: MentionType
    span: Span
    clause: str
    payload: Payload

    def __post_init__(self) -> None:
        if not isinstance(self.payload, _PAYLOAD_TYPES[self.type]):
            raise TypeError(f"{self.type} 언급에 {type(self.payload).__name__} 값을 넣을 수 없습니다")


@dataclass(frozen=True)
class TextAnalysis:
    question: str
    clauses: tuple[Clause, ...]
    mentions: tuple[Mention, ...]
    non_requests: tuple[NonRequest, ...]

    def mention(self, mention_id: str) -> Mention:
        for item in self.mentions:
            if item.id == mention_id:
                return item
        raise KeyError(mention_id)

    def clause(self, clause_id: str) -> Clause:
        for item in self.clauses:
            if item.id == clause_id:
                return item
        raise KeyError(clause_id)

    def of_type(self, kind: MentionType, clause_id: str | None = None) -> tuple[Mention, ...]:
        return tuple(item for item in self.mentions
                     if item.type == kind and (clause_id is None or item.clause == clause_id))


# 승인 문맥(이번 요청·이력·미해결 요구·이전 답변). 서버가 권한을 확인한 참조만 들어옵니다.

class RefTag(StrEnum):
    TARGET = "target"
    PERIOD = "period"
    RESUME = "resume"
    ANSWER = "answer"


class RefKind(StrEnum):
    REQUEST = "REQUEST"
    HISTORY = "HISTORY"


@dataclass(frozen=True)
class ContextRef:
    id: str  # r1·t1(이번 요청), h1(이력 값), a1(답변), 미해결 요구는 원래 요구 ID
    kind: RefKind
    tag: RefTag
    target_type: str | None
    target: str | None                         # TARGET 값, RESUME의 확정 대상
    period: tuple[datetime, datetime] | None   # PERIOD 값, RESUME의 확정 기간(UTC, 시작 포함·끝 제외)
    intent: str | None                         # RESUME의 의도
    outputs: tuple[str, ...]                   # RESUME이 요청했던 산출물
    missing: tuple[str, ...]                   # RESUME의 누락 칸("target", "period", "outputs")
    answer_intents: tuple[str, ...]            # ANSWER가 답한 요구들의 의도
    order: int                                 # 1이 직전 턴


@dataclass(frozen=True)
class ApprovedContext:
    refs: tuple[ContextRef, ...]
    zone: ZoneInfo | timezone  # 요청에서 승인된 시간대 또는 등록 시간대
    reference_time: datetime  # Job 접수 시각(UTC)


# 5.1 요구 후보와 판단 지점

class Origin(StrEnum):
    TERM = "TERM"            # 절 안의 등록 의도 용어
    PRODUCER = "PRODUCER"    # 생산 요구가 없는 V 언급
    OPERATION = "OPERATION"  # X 언급
    UNCOVERED = "UNCOVERED"  # 미대응 절에 대한 모델 답
    EXTRA = "EXTRA"          # 모델이 추가한 요청


@dataclass(frozen=True)
class Draft:
    id: str  # 후보 S#, 미대응 U#, 추가 E#
    intent: str  # 등록 의도 또는 SPECIAL_INTENTS
    anchors: tuple[str, ...]  # 근거 언급 ID
    clause: str
    span: Span
    origin: Origin


class DecisionType(StrEnum):
    """6.11의 판단 종류 일곱 가지입니다. 프로필 승인은 이 단위로 합니다."""

    CANDIDATE = "CANDIDATE"
    UNCOVERED = "UNCOVERED"
    WRITE_MOOD = "WRITE_MOOD"
    OUTPUTS = "OUTPUTS"
    DISTRIBUTION = "DISTRIBUTION"
    PERIOD_ATTACHMENT = "PERIOD_ATTACHMENT"
    REFERENCE = "REFERENCE"


@dataclass(frozen=True)
class Option:
    value: str  # 의도 이름, 산출물 이름, 참조 ID, 후보 ID, "SPLIT"·"OPERAND", KEEP, NOT_REQUEST, NONE_OPTION
    label: str  # 모델에게 보일 한국어 풀이


@dataclass(frozen=True)
class DecisionPoint:
    key: str  # 호출 전후에 같은 판단을 가리키는 결정적 키(예: "S2/outputs")
    type: DecisionType
    subject: str  # 판단 대상 후보 ID나 언급 ID
    question: str  # 모델에게 보일 질문
    options: tuple[Option, ...]  # 마지막은 항상 NONE_OPTION
    multiple: bool  # True면 여러 값을 고를 수 있습니다(OUTPUTS)

    def __post_init__(self) -> None:
        if not self.options or self.options[-1].value != NONE_OPTION:
            raise ValueError(f"{self.key}의 마지막 선택지는 {NONE_OPTION}이어야 합니다")
        values = [option.value for option in self.options]
        if len(values) != len(set(values)):
            raise ValueError(f"{self.key}의 선택지 값이 중복됩니다")


type Answers = dict[str, tuple[str, ...]]  # DecisionPoint.key → 모델이 고른 Option.value들


@dataclass(frozen=True)
class Candidate:
    draft: Draft
    judgement: DecisionPoint  # type CANDIDATE. KEEP·NOT_REQUEST·다른 종류·다른 등록 의도·NONE_OPTION
    facts: tuple[str, ...]    # 선택지에 붙일 등록 제약 사실 문장


@dataclass(frozen=True)
class UncoveredClause:
    id: str  # "U1"
    clause: str
    span: Span
    judgement: DecisionPoint  # type UNCOVERED. 의도들·NOT_REQUEST·NONE_OPTION
    outputs: tuple[tuple[str, tuple[str, ...]], ...]  # 의도별로 고를 수 있는 등록 산출물


@dataclass(frozen=True)
class Analysis:
    text: TextAnalysis
    context: ApprovedContext
    candidates: tuple[Candidate, ...]
    uncovered: tuple[UncoveredClause, ...]
    points: tuple[DecisionPoint, ...]  # 칸 판단 지점. 모델에게 보이는 ID는 위치 순서의 "D1", "D2", ...
    extra_limit: int                   # d_extra 최대 개수(요구 상한 + 1), 호출 전에 고정합니다
    local_clarify: tuple[str, ...]     # 미승인 판단 종류라 묻지 않고 확인으로 보낸 DecisionPoint.key


@dataclass(frozen=True)
class Resolution[T]:
    """칸 해석 결과입니다. answers 없이 부르면 물어야 할 판단 지점을, answers를 주면 확정한 칸을 돌려줍니다."""

    slot: T
    points: tuple[DecisionPoint, ...]


# 5.2 모델 판정

@dataclass(frozen=True)
class CandidateVerdict:
    ref: str     # S#
    choice: str  # Option.value


@dataclass(frozen=True)
class CoverageVerdict:
    ref: str                  # U#
    choice: str               # Option.value
    outputs: tuple[str, ...]  # 고른 의도의 등록 산출물


@dataclass(frozen=True)
class PointVerdict:
    ref: str                  # D#
    choices: tuple[str, ...]  # Option.value. multiple이 아니면 정확히 하나


@dataclass(frozen=True)
class ExtraVerdict:
    anchor: str  # 아직 어느 요구도 쓰지 않은 언급 ID 또는 절 ID
    kind: str    # NeedKind 값
    intent: str  # 등록 의도 또는 SPECIAL_INTENTS


@dataclass(frozen=True)
class Verdict:
    candidates: tuple[CandidateVerdict, ...]
    coverage: tuple[CoverageVerdict, ...]
    points: tuple[PointVerdict, ...]
    extra: tuple[ExtraVerdict, ...]


@dataclass(frozen=True)
class ModelRequest:
    document: dict[str, JsonValue]  # 모델에 보낼 분류 입력(정렬 직렬화됩니다)
    schema: dict[str, JsonValue]    # 구조화 출력 JSON Schema(배열 길이·선택지를 enum·minItems·maxItems로 고정)


# 4.2 요구 그래프

class NeedKind(StrEnum):
    READ = "READ"
    OPERATION = "OPERATION"
    DOC = "DOC"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    UNSUPPORTED = "UNSUPPORTED"
    CLARIFY = "CLARIFY"
    GENERAL_HELP = "GENERAL_HELP"


class Independence(StrEnum):
    INDEPENDENT = "INDEPENDENT"
    CONSUMER = "CONSUMER"
    CONDITIONAL = "CONDITIONAL"
    OPERAND_ONLY = "OPERAND_ONLY"


class Source(StrEnum):
    EXPLICIT = "EXPLICIT"
    REQUEST = "REQUEST"
    HISTORY = "HISTORY"
    DEPENDENCY = "DEPENDENCY"
    NONE = "NONE"


class SlotStatus(StrEnum):
    FIXED = "FIXED"
    CHOSEN = "CHOSEN"
    ABSENT = "ABSENT"          # 의도가 그 칸을 받지 않습니다
    UNRESOLVED = "UNRESOLVED"  # 후보가 여럿인데 가르는 근거가 없거나 모델이 NONE을 골랐습니다
    UNPARSED = "UNPARSED"
    INVALID = "INVALID"        # 등록·계약 제약 위반
    HELD = "HELD"              # 실행 조건 불성립·연산 역할 미정


class DecidedBy(StrEnum):
    SERVER_UNIQUE = "SERVER_UNIQUE"
    MODEL_CHOICE = "MODEL_CHOICE"
    USER = "USER"


@dataclass(frozen=True)
class Dependency:
    producer: str  # 생산 요구 ID(호출 전에는 Draft.id, 그래프에서는 Need.id)
    output: str    # 생산 의도의 등록 산출물
    selector: Selector
    offset_minutes: int  # 이동 없음은 0


@dataclass(frozen=True)
class SlotValue[T]:
    value: T | None
    source: Source
    status: SlotStatus
    decided_by: DecidedBy | None
    evidence: tuple[str, ...]      # 근거 언급 ID·참조 ID·판단 키
    ref: str | None                # REQUEST·HISTORY 출처의 ContextRef.id
    dependency: Dependency | None  # DEPENDENCY 출처의 결속


@dataclass(frozen=True)
class PeriodSlots:
    start: SlotValue[datetime]
    end: SlotValue[datetime]


@dataclass(frozen=True)
class OutputSlot:
    name: str
    status: SlotStatus  # FIXED·CHOSEN·UNRESOLVED
    decided_by: DecidedBy | None


class OperandRole(StrEnum):
    VALUE = "VALUE"
    BASELINE = "BASELINE"
    COMPARAND = "COMPARAND"


@dataclass(frozen=True)
class Operand:
    role: OperandRole | None  # 역할 표지 없는 DIFFERENCE면 None이고 연산 status는 HELD입니다(TC-0872)
    target: SlotValue[str]
    period: PeriodSlots
    output: SlotValue[str]  # 정할 수 없으면 UNRESOLVED입니다


@dataclass(frozen=True)
class Operation:
    kind: OperationKind
    operands: tuple[Operand, ...]
    status: SlotStatus  # FIXED, 역할 표지가 없는 DIFFERENCE면 HELD


@dataclass(frozen=True)
class Condition:
    producer: str | None  # 선행 요구 ID. 정할 수 없으면 None이고 status는 UNRESOLVED입니다
    output: str | None
    equals: str | int | bool | None
    registered: bool  # 등록된 조건인지. 등록되지 않았으면 소비 분기는 HELD입니다
    status: SlotStatus
    evidence: tuple[str, ...]  # 근거 K 언급 ID


@dataclass(frozen=True)
class Need:
    id: str  # "n1"부터 원문 순서
    kind: NeedKind
    intent: str  # 등록 의도 또는 SPECIAL_INTENTS
    decided_by: DecidedBy  # 종류·의도를 정한 쪽
    anchors: tuple[str, ...]
    clause: str | None
    span: Span  # 근거 언급을 덮는 원문 구간
    independence: Independence
    target: SlotValue[str]
    period: PeriodSlots
    outputs: tuple[OutputSlot, ...]
    selectors: tuple[SlotValue[Selector], ...]  # 표시용 극값 선택. "맨 처음과 맨 마지막 통신"이면 둘입니다(NP18B)
    operation: Operation | None
    conditions: tuple[Condition, ...]
    resume: SlotValue[str]  # 이어받는 미해결 요구의 ContextRef.id


@dataclass(frozen=True)
class Presentation:
    kind: FormatKind | None
    answer: SlotValue[str]  # 형식만 바꿀 이전 답변의 ContextRef.id
    pure: bool              # 형식 변경만 요청한 발화인지(요구는 비고 업무·문서 호출 0건)


@dataclass(frozen=True)
class RequirementGraph:
    needs: tuple[Need, ...]
    non_requests: tuple[NonRequest, ...]
    presentation: Presentation
    overflow: Span | None              # 합친 뒤 독립 요구가 상한을 넘을 때 첫 초과 요구의 위치
    cancelled_resumes: tuple[str, ...]  # "넘어가고"로 취소한 미해결 요구 ContextRef.id
    unanswered: tuple[str, ...]        # 호출 뒤에도 남은 불변식 위반으로 확인으로 보낸 절·언급 ID
