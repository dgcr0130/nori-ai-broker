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
    value: str | None    # EXPLICIT이면 식별자 원문이나 등록된 정식 값, 그 밖에는 None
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
    value: str | int | bool | None    # 등록된 비교값 또는 displayValues의 키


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


# 요구를 원문에 결속한 초안

class Origin(StrEnum):
    TERM = "TERM"            # 값을 그대로 답하는 요구
    PRODUCER = "PRODUCER"    # 뒤 요구가 이 요구의 시각을 기간 경계로 씁니다
    OPERATION = "OPERATION"  # 두 대상이나 두 기간의 값을 계산합니다


@dataclass(frozen=True)
class Draft:
    id: str  # "n1"부터 요구 순서. 그래프의 Need.id와 같습니다
    intent: str  # 등록 의도 또는 SPECIAL_INTENTS
    anchors: tuple[str, ...]  # 근거 언급 ID
    clause: str
    span: Span
    origin: Origin


# 4.2 요구 그래프

class NeedKind(StrEnum):
    READ = "READ"
    OPERATION = "OPERATION"
    DOC = "DOC"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    UNSUPPORTED = "UNSUPPORTED"
    CLARIFY = "CLARIFY"
    GENERAL_HELP = "GENERAL_HELP"


class Source(StrEnum):
    EXPLICIT = "EXPLICIT"
    REQUEST = "REQUEST"
    HISTORY = "HISTORY"
    DEPENDENCY = "DEPENDENCY"
    DEFAULT = "DEFAULT"  # 질문이 말하지 않아 등록된 기본 대상이나 기본 기간을 썼습니다
    NONE = "NONE"


class SlotStatus(StrEnum):
    FIXED = "FIXED"
    CHOSEN = "CHOSEN"
    ABSENT = "ABSENT"          # 의도가 그 칸을 받지 않습니다
    UNRESOLVED = "UNRESOLVED"  # 후보가 없거나 여럿인데 가르는 근거가 없습니다
    UNPARSED = "UNPARSED"
    INVALID = "INVALID"        # 등록·계약 제약 위반
    HELD = "HELD"              # 연산 역할 미정


class DecidedBy(StrEnum):
    SERVER_UNIQUE = "SERVER_UNIQUE"
    MODEL_CHOICE = "MODEL_CHOICE"
    USER = "USER"


@dataclass(frozen=True)
class Dependency:
    producer: str  # 생산 요구 ID
    output: str    # 생산 의도의 등록 산출물
    selector: Selector
    offset_minutes: int  # 이동 없음은 0


@dataclass(frozen=True)
class SlotValue[T]:
    value: T | None
    source: Source
    status: SlotStatus
    decided_by: DecidedBy | None
    evidence: tuple[str, ...]      # 근거 언급 ID·참조 ID
    ref: str | None                # REQUEST·HISTORY 출처의 ContextRef.id
    dependency: Dependency | None  # DEPENDENCY 출처의 결속


@dataclass(frozen=True)
class PeriodSlots:
    start: SlotValue[datetime]
    end: SlotValue[datetime]
    around: bool = False  # "4시쯤"처럼 말한 시각 하나를 앞뒤로 넓힌 기간인지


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
    producer: str  # 선행 요구 ID
    output: str
    equals: str | int | bool
    evidence: tuple[str, ...]  # 근거 K 언급 ID


@dataclass(frozen=True)
class Word:
    text: str
    start: int
    end: int
    stated: bool  # 따옴표로 묶었거나 "X라는 문구"처럼 글자를 말한 것인지. 이름이 아니라 찾을 글자입니다


def distinct_words(words: tuple[Word, ...]) -> tuple[str, ...]:
    """대소문자만 다른 낱말을 하나로 합친 글자입니다. 처음 적은 표기를 씁니다."""
    found: dict[str, str] = {}
    for word in words:
        found.setdefault(word.text.casefold(), word.text)
    return tuple(found.values())


@dataclass(frozen=True)
class SearchText:
    words: tuple[Word, ...]
    either: bool  # 낱말 가운데 하나라도 든 것을 찾는지
    without: tuple[Word, ...]  # 들어 있지 않아야 할 낱말
    unread: tuple[str, ...]  # 찾을 낱말인지 확실하지 않아 거르지 않은 이름

    @property
    def texts(self) -> tuple[str, ...]:
        return distinct_words(self.words)

    @property
    def excluded(self) -> tuple[str, ...]:
        return distinct_words(self.without)


@dataclass(frozen=True)
class FileText:
    """읽을 파일 `[저장소:]파일[#L시작[-L끝]]`입니다. `ended`는 질문이 끝 줄을 말했거나 줄을 말하지 않았는지입니다."""

    ref: str
    ended: bool
    last: int | None  # "마지막 50줄"처럼 파일의 끝에서 세어 읽을 줄 수


@dataclass(frozen=True)
class Need:
    id: str  # "n1"부터 원문 순서
    kind: NeedKind
    intent: str  # 등록 의도 또는 SPECIAL_INTENTS
    anchors: tuple[str, ...]
    clause: str
    span: Span  # 요구가 시작된 곳부터 다음 요구 앞까지의 원문 구간
    target: SlotValue[str]
    period: PeriodSlots
    outputs: tuple[OutputSlot, ...]
    selectors: tuple[SlotValue[Selector], ...]  # 표시용 극값 선택. "맨 처음과 맨 마지막 통신"이면 둘입니다(NP18B)
    operation: Operation | None
    conditions: tuple[Condition, ...]
    resume: SlotValue[str]  # 이어받는 미해결 요구의 ContextRef.id
    search: SearchText | None = None  # 기록에서 찾을 낱말
    file: FileText | None = None  # 이름이나 경로로 부른 코드 파일


@dataclass(frozen=True)
class Presentation:
    kind: FormatKind | None
    answer: SlotValue[str]  # 형식만 바꿀 이전 답변의 ContextRef.id
    pure: bool              # 형식 변경만 요청한 발화인지(요구는 비고 업무·문서 호출 0건)


@dataclass(frozen=True)
class RequirementGraph:
    needs: tuple[Need, ...]
    presentation: Presentation
    overflow: Span | None  # 요구가 상한을 넘을 때 첫 초과 요구의 위치
