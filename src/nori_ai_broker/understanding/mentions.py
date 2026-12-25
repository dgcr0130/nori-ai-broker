"""원문 언급·절·비요청 기록을 만듭니다(analysis-v5.md 4.1, 5.1-1, 6.2, 6.3)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..registration import IntentRule, OutputRule, WorkflowRegistration
from .time_parse import _SCREEN_SELECTION, _SELECTION, find_periods
from .types import (
    Clause, ClauseMood, ConditionTerm, DistributiveKind, DistributiveTerm, DocMarker, DocTerm, FormatKind,
    FormatTerm, IntentTerm, Mention, MentionType, NonRequest, NonRequestReason, OffsetStatus,
    OperationKind, OperationTerm, OutputState, OutputTerm, ParseStatus, Payload, PeriodEdge, PeriodKind, PeriodTerm, ReferenceKind,
    ReferenceTerm, Selector, Span, TargetKind, TargetTerm, TextAnalysis, ValueEdge, ValueTerm, WriteMood,
    WriteTerm,
)


_CLAUSE_PUNCTUATION = re.compile(r"[;?!？！。\n]+|\.+(?=\s|$)|,")
_CLAUSE_LINK = re.compile(r"(?<![\w-])(?:그리고|또한|그런데|이어서|그\s*다음(?:에(?:는)?)?|"
                          r"그(?:거|것)(?:이?랑|과|와)\s*별개로|별도로)(?![\w-])")
_RESTATEMENT = re.compile(r"[ \t]*(?:그러니까|즉|다시\s+말해(?:서)?)(?=[\s,]|$)")
_SENTENCE_END = re.compile(r"[?!？！。;\n]|\.+(?=\s|$)")
_CONNECTIVE_END = re.compile(
    r"(?<![\w-])(?P<stem>[가-힣]+?)(?P<ending>고[ \t]+나서|다는데(?:요)?|는데(?:요)?|"
    r"은데(?:요)?|데(?:요)?|지만|으?면서|으?며|으?니까|고(?:요)?|[ \t]+다음)(?=\s|[,.?!？！。;]|$)"
)
_GO_AUXILIARY = re.compile(r"[ \t]+(?:싶|있|없|나면|나니|난\s|보니|보면|말았)")
_BEFORE_PREDICATE = re.compile(r"[가-힣\d]+(?:을|를|이|가|은|는|도|에(?:서)?|으로|부터|는지|은지|인지)[ \t]+$")
_BEFORE_VOLITION = re.compile(r"[가-힣\d]+(?:을|를|는지|은지|인지)[ \t]+$")
_LOCATIVE_TOPIC = re.compile(r"[가-힣\d]+(?:을|를|은|는)[ \t]+[\w-]+(?:에|에서)[ \t]+$")
_DEPENDENT_NOUN = re.compile(r"(?:가운데|군데|그런데|근데)")
_COORDINATED_DESIRE = re.compile(r"고[ \t]+싶고(?:요)?$")
_REQUEST_ASSUME = re.compile(r"(?:싶은데|궁금한데|필요한데|려는데)(?:요)?$|필요하지만$")
_ADDED_REQUEST = re.compile(r"(?:도|까지)\s*(?:같이|함께)|(?:^|[,;]\s*)(?:그리고|또한|별도로)\s+")
_ADDITIVE_OBJECT = re.compile(r"[가-힣]+(?:도|까지)(?=\s)")
_INDIRECT_QUESTION = re.compile(r"(?:는지|은지|인지|무엇인지|뭔지)(?:만|도)?[ \t]+$")
_CLAUSE_CONTINUES = re.compile(r"[ \t]*,?[ \t]*[^,.;?!？！。\s]")
_DECLARATIVE_END = re.compile(r"(?:[아어]요|다)$")
_REQUEST_END = re.compile(
    r"(?:주(?:세요|십시오|시겠어요|시겠습니까|실래요|실\s*수\s*있나요|(?:시)?고(?:요)?|라|어(?:요)?)|줘(?:요|라)?|"
    r"부탁(?:해|드려|합니다|드립니다)(?:요)?|고\s*싶(?:어요|습니다|은데요)|(?:궁금|필요)(?:해요|합니다)|"
    r"나요|까요|[는은인]가요|습니까|[았었였겠]죠|죠|[는은인]지요|니|였지|인지|인가|이야|"
    r"(?:묻는|요청하는)\s*거(?:예요|입니다)|세요|십시오|[라해놔둬봐써펴쳐려여])$"
)
_CONDITION = re.compile(r"[가-힣]*(?:다면|라면|으면|[가나두되보오이키하켜히으]면|더라도|(?:있|없)어도|비어도|비었어도)(?=\s|[,;.!?]|$)")
_VALUE_CONDITION = re.compile(r"(?:\s*(?:인|한|된|는)?\s*(?:것|상태))?(?:으로|로|이|가)?\s*")
_CONCESSIVE = re.compile(r"[^,.?!]*?(?:더라도|(?:있|없)어도|비어도|비었어도)")
_EXCLUDED = re.compile(r"(?:\S+\s+){0,2}\S+?\s*(?:말고|빼고|제외하고)|(?:\S+\s+){0,2}\S+?(?:은|는)\s*(?:제외|빼(?:\s*(?:주|줘)|고))")

_WRITE = re.compile(
    r"(?:변경|수정|등록|삭제|실행|재시작|초기화|시작|중지|정지|저장|설정|재처리|재전송|"
    r"제거|발급|확정\s*처리|종료\s*처리|정상\s*처리로\s*표시)\s*(?:좀\s*)?"
    r"(?:해|하여|하라|해라|하세요)|바꿔(?:\s*(?:줘|주세요))?|늘려\s*(?:줘|주(?:시)?세(?:요)?|주십시오)|바꾸세요"
    r"|(?:직접|실제로|새로)\s*(?:직접\s*|실제로\s*|새로\s*)*접속\s*해\s*(?:볼|봐|줘|주)"
    r"|\b(?:delete|restart|update|execute|write|change)\b"
    r"|명령(?:을|를)?\s*(?:(?:지금|즉시|바로|좀|실제로)\s*)*(?:(?:보내|(?:전송|송신|발송)\s*해)"
    r"\s*(?:줘|주(?:시)?세(?:요)?|주십시오)|(?:전송|송신|발송)\s*(?:하라|하세요))", re.I,
)
_COMPLETED = re.compile(r"^\s*(?:둔|뒀|두었|두신|놓은|놨|놓았)")
_ABOUT = re.compile(r"^(?:도\s*(?:되|돼|괜찮|좋)|야\s*(?:하|해|되|돼|할)|\s*(?:볼\s*)?수\s*(?:있|없)|서는\s*안|선\s*안|려면)")
_NEGATED = re.compile(r"^\s*(?:달라|주라|줘라)\S*\s*(?:뜻|말|건|게|의미|요청)\S*\s*(?:아니|아냐)|^\s*(?:주지|달라고\s*하지)\s*말")
_PARAMETER = re.compile(r"(?:시작|종료|끝|기준|조건|범위)\s*(?:으로|로)\s*$")
_PRESENT = re.compile(r"(?:목록|표|글머리표|요약|문장|줄|형식|형태)\S*\s*(?:으로|로)\s*$")
_IMPERATIVE_TAIL = re.compile(r"^\s*(?:좀\s*)?(?:주|줘|줄|달라|드|봐)|^\s*[.!?]|^\s*$")
_IMPERATIVE_WORD = re.compile(r"(?:하라|해라|하세요|바꾸세요|줘|주세요|주십시오)$")

_QUOTE_PAIR = re.compile(r"‘[^’\n]*’|“[^”\n]*”|\"[^\"\n]*\"|(?<!\w)'[^'\n]*'(?!\w)|「[^」\n]*」|『[^』\n]*』")
_QUOTED_HEADER = re.compile(
    r"(?:\A|(?<=[.;?!\n]))\s*(?:(?:다음|아래|이)\s*[^:：;\n.?!]*?"
    r"(?:예시|예문|견본|인용문|받아\s*적|옮겨\s*적|그대로\s*(?:적|써|읽|복사)|번역|전사)"
    r"[^:：;\n.?!]*|(?:예시(?:\s*(?:구절|문구|문장))?|예문|인용문))\s*[:：]\s*(?=\S)"
)
_CANCELLED = re.compile(
    r"(?:조회|확인|검색|조사|점검|실행|변경)(?:\s*(?:은|는|을|를)\s*(?:취소|생략|제외)(?:해|하)?"
    r"|\s*(?:하지\s*(?:말|마|않아도)|안\s*해도))|(?:그\s*)?(?:요청|조회|확인)\s*(?:은|는)?\s*취소(?:해|할)?"
)
_CANCELLED_REFERENCE = re.compile(
    r"(?:방금\s*(?:한|요청한)?|앞(?:의|서\s*한)|위의|해당|이|그)\s*(?:업무\s*)?"
    r"(?:요청|조회|확인|조사)(?:은|는|을|를)?\s*(?:지금\s*)?(?:철회|취소)(?:합니|하겠|할게|하세|해)"
)
_RESULT_FILTER = re.compile(r"(?:^|\s)(?:다른|나머지)\s+[^,.;?!\n]+?(?:은|는|을|를)\s*제외(?:해|하)")
_DECLINED = re.compile(r"하지\s+말고(?=\s|[,;.!?]|$)")
_TARGET_SUBSTITUTION = re.compile(r"\s*대신\s+")
_DIRECT_REQUEST = re.compile(r"(?:알려|보여|확인해|조회해|설명해|안내해|조사해)\s*(?:줘|주[시세실]|주십시오)|"
                             r"(?:조회|확인|검색|조사|설명|실행)(?:해|하)(?:\s|[?!.]|$)")
_QUOTED_TASK = re.compile(r"\s*(?:(?:같은\s*말|라는\s*(?:말|문장|요청)|라고\s*(?:적혀|쓰여|표시|기재))"
                          r"|(?:은|는)?\s*(?:하지\s*말|요청은\s*취소))")
_QUOTE_MARKS = "‘’“”\"'「」『』"
# 시키거나 묻는 말로 끝나는 글입니다. "재시작해", "상태 보여 줘", "왜 멈췄어?"
_ORDER = re.compile(rf"(?:{_WRITE.pattern}|{_REQUEST_END.pattern}|\?$)", re.I)
_SHOWN_TEXT = re.compile(r"[^,.;?!？！。\n]{0,12}?(?:표시|표기|적혀|쓰여|기재|나오|나온|나와|나타|떴|뜨|뜬|떠|보이|보여)")
_IDENTIFIER_WORD = re.compile(r"(?<![a-zA-Z0-9_-])[A-Za-z][A-Za-z0-9]+[_-][A-Za-z0-9][A-Za-z0-9_-]*")
_ADNOMINAL = r"[가-힣]+(?:한|할|된|될|는|던|힌|른|진|긴|난|린|킨|[어아나라려]간)"
_TARGET_MODIFIER = re.compile(rf"{_ADNOMINAL}|[가-힣]+(?:의|고|는데|지만|까지|부터|으로|과|와|해)|"
                              r"해당|현재|같은|어느|어떤|이전|최근|직전|모든|당시|오늘|어제|그제|"
                              r"일부|여러|상대|전에|하루")
_TARGET_NOUN = r"(?:설비|장비|대상)"
_COMPARISON_PROPERTY = re.compile(r"(?:비)?정상")
_COMPARISON_CONTEXT = re.compile(r"[^.!?。;\n]*(?:대조|비교)")
_NUMBER = r"[1-9]\d*|첫(?:째)?|한|두|둘째|둘|세|셋째|셋|네|넷째|넷"
_NUMBERS = {"첫": 1, "첫째": 1, "한": 1, "두": 2, "둘째": 2, "둘": 2,
            "세": 3, "셋째": 3, "셋": 3, "네": 4, "넷째": 4, "넷": 4}
# 대상 유형마다 부르는 명사입니다. 여기에 없는 유형은 설비로 읽습니다.
_TYPE_NOUNS = {"SERVICE": r"(?:서비스|서버)", "LINE": r"(?:라인)", "TRACE": r"(?:추적|트레이스|trace)",
               "SYMBOL": r"(?:코드|클래스|함수|메서드)"}


def called_as(target_type: str) -> str:
    """이 유형의 대상을 부르는 명사입니다. 설비 하나와 설비 하나나 전체처럼 명사가 같은 유형은 같은 이름을 함께 읽습니다."""
    return _TYPE_NOUNS.get(target_type, _TARGET_NOUN)


# 이벤트 코드는 대문자로 시작하는 토막을 밑줄로 이은 이름입니다. "GW_READ_TIMEOUT"은 설비 이름의 모양에도 맞습니다.
CODE_TYPE = "SYMBOL"
_UNLISTED_TYPES = {"TRACE", CODE_TYPE}
_CODE_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z][A-Z0-9]*)+")


def may_be_code(question: str, mention: Mention | _Hit) -> bool:
    """설비로 읽은 이름이 이벤트 코드일 수도 있는지 봅니다. "ETCH_A 설비"처럼 바로 뒤에 설비라고 적었으면 아닙니다."""
    term = mention.payload
    return (isinstance(term, TargetTerm) and term.target_type not in _TYPE_NOUNS and _CODE_NAME.fullmatch(mention.span.text(question)) is not None
            and _TARGET_LABEL.match(question, mention.span.end) is None)


def subject_names(text: TextAnalysis, registration: WorkflowRegistration) -> tuple[str, ...]:
    """질문이 조회 대상으로 부른 이름입니다. 코드 이름과, 이벤트 코드일 수도 있는 이름은 뺍니다.

    `"ETCH_A1 재시작해" 같은 말`처럼 따옴표 안에서 시킨 말의 이름은 실행할 대상이 아니어서 언급에 없지만, 문서에 적히지 않는 이름인 것은 같습니다.
    """
    return tuple(dict.fromkeys(
        item.span.text(text.question) for item in (*text.of_type(MentionType.TARGET), *_quoted_targets(text.question, registration))
        if isinstance(term := item.payload, TargetTerm) and term.kind == TargetKind.EXPLICIT and term.target_type != CODE_TYPE
        and not may_be_code(text.question, item)))


def called_otherwise(question: str, mention: Mention, targets: tuple[Mention, ...]) -> bool:
    """"DIFF_A 라인"처럼 바로 뒤에 적은 명사가 같은 자리를 다른 유형으로 읽은 쪽의 것인지 봅니다. 설비 이름의 모양이어도 라인입니다."""
    own = mention.payload
    return isinstance(own, TargetTerm) and any(
        isinstance(other.payload, TargetTerm) and other.span == mention.span and other.payload.target_type is not None
        and not _called_alike(own.target_type, other.payload.target_type)
        and re.match(rf"\s*{called_as(other.payload.target_type)}", question[mention.span.end:]) is not None for other in targets)


def may_be_unregistered(target_type: str | None, value: str | None, registration: WorkflowRegistration) -> bool:
    """이 대상이 시스템에 없는 이름일 수도 있는지 봅니다. 등록 파일에 적힌 서버와 전체는 있는 이름이고, 추적 ID와 코드 이름은 시스템에 등록하는 대상이 아닙니다."""
    return (target_type is not None and value is not None and target_type not in _UNLISTED_TYPES
            and value not in registration.aliases.get(target_type, {}))


def _called_alike(first: str | None, second: str | None) -> bool:
    return first == second or first is not None and second is not None and called_as(first) == called_as(second)


def fits_target_type(target_type: str | None, value: str | None, wanted: str, registration: WorkflowRegistration) -> bool:
    """이 유형으로 확정한 대상이 다른 유형의 대상도 되는지 봅니다.

    설비 하나를 받는 유형과 설비 하나나 전체를 받는 유형처럼 부르는 명사가 같으면 같은 대상입니다. 전체를 뜻하는 값은 하나를 받는 유형의 형식에 맞지 않습니다.
    """
    if target_type == wanted:
        return True
    return (target_type in registration.reference_patterns and _called_alike(target_type, wanted)
            and (value is None or re.fullmatch(registration.reference_patterns[wanted], value, re.I) is not None))


def _target_references(noun: str, start: str) -> tuple[tuple[TargetKind, re.Pattern[str]], ...]:
    return (
        (TargetKind.REQUEST, re.compile(rf"{start}(?:{_SCREEN_SELECTION}|{_SELECTION})[ \t]*{noun}")),
        (TargetKind.HISTORY, re.compile(rf"{start}(?:직전(?:에)?|앞서|아까|이전(?:에)?)\s*(?:조회한|확인한|조회했던)\s*{noun}")),
        (TargetKind.ANAPHOR, re.compile(rf"{start}(?:그|해당|같은)\s*(?:(?P<count>{_NUMBER})\s*)?(?:상대\s*)?{noun}")),
    )


_TARGETS = _target_references(_TARGET_NOUN, "")
# "로그 서비스"의 "그 서비스"는 가리키는 말이 아닙니다.
_TYPED_TARGETS = {name: _target_references(noun, r"(?<![가-힣])") for name, noun in _TYPE_NOUNS.items()}

# 등록한 이름은 다른 낱말의 일부가 아니어야 합니다. 뒤에는 조사와 서술격 어미가 붙을 수 있습니다.
_NAME_START = r"(?<![\w$])(?<!\w-)(?<![A-Za-z0-9_]\.)"
_NAME_TAIL = (r"(?:들|쪽|측)?별?(?:(?:에서|에게|한테|에|으로|로|부터|까지|보다|처럼|마다|하고|이랑|랑|와|과|이나|나|이든|든|밖에|만"
              r"|도|의|은|는|이|가|을|를|요){0,3}|이?(?:라는|란|라고|고|며|지만|야|에요)|예요|입니다|인데(?:요)?|인가(?:요)?|인지"
              r"|말고|빼고|제외하고)")
_NAME_END = rf"(?!-\w|\.[A-Za-z0-9_])(?={_NAME_TAIL}(?![\w$]))"

_SELECTORS = (
    (Selector.EARLIEST, r"처음(?:으로)?|첫(?:\s*번째)?|최초(?:로)?|(?:가장|제일)\s*(?:먼저|이르\w*)"),
    (Selector.LATEST, r"마지막(?:으로)?|최종|(?:가장|제일)\s*늦게"),
    (Selector.ONLY, r"유일(?:하게|한)"),
)
_SELECTOR = "|".join(f"(?P<{kind.name}>{pattern})" for kind, pattern in _SELECTORS)
_VALUE_SELECTOR_PRE = re.compile(rf"(?:맨\s*)?(?:{_SELECTOR})\s*$")
_TIME_NOUN = r"시각|시점|시간|언제"
_TEMPORAL_OUTPUT_CUE = re.compile(
    r"(?:정오|자정|시각|시점)\s*(?:전후|앞뒤)(?:가|를)?\s*(?:드러나|구분되|보이)|"
    r"(?:같은|동일한|일치하는)\s*(?:시각|시점)(?=의|\s|$)"
)
_ANAPHOR_VALUE = re.compile(r"(?:그\s*)?두\s*시각\s*사이|그때|(?:그|이|해당)\s*(?:시각|시점|뒤|이후)")
_BETWEEN_NAMED_OUTPUT = re.compile(
    r"(?:그\s*)?두\s*시각\s*사이(?:의)?\s+(?P<term>(?P<domain>[가-힣]+?)(?:의)?\s+(?:이름|명칭))"
    r"(?=[이가은는을를도와과]|[\s,.?!]|$)"
)
_OFFSET_DEMONSTRATIVE = re.compile(r"(?<!\w)(?:그|이|해당)[ \t]+(?=\d)")
_VALUE_OFFSET = re.compile(r"(?:\s*(?:에서|의|으로|로|부터|기준으로))?\s*(?:정확히\s*)?"
                           r"(?=(?P<length>\d+)\s*(?:시간|분))(?:(?P<hours>\d+)\s*시간\s*)?(?:(?P<minutes>\d+)\s*분\s*)?(?:(?P<seconds>\d+)\s*초\s*)?"
                           r"(?P<direction>동안|전|후|뒤|간|구간)")
_VALUE_OFFSET_FRONT = re.compile(r"(?P<hours>(?!))?(?P<minutes>\d+)\s*분\s*(?:(?P<seconds>\d+)\s*초\s*)?(?P<direction>동안|전|후|뒤|간)\s*(?:의\s*)?$")
_VALUE_EDGE = re.compile(r"\s*(?:에서)?\s*(부터|까지)")
_VALUE_ROLE = re.compile(r"\s*(?:을|를)?\s*(시작|종료|끝)(?:\s*(?:시각|시점))?\s*(?:으로|로)")
_FOLLOWING_DURATION = re.compile(r"[ \t]*(?P<anchor>이후|뒤)(?=\s+\d)")
_IMPLICIT_SHIFT = re.compile(r"(?:뒤|다음)\s+(?P<left>(?P<left_minutes>\d+)\s*분\s*전부터)\s*"
                             r"(?P<right>(?P<right_minutes>\d+)\s*분\s*(?:후|뒤)까지)")
_BETWEEN_SUFFIX = re.compile(r"\s*(?P<cue>사이)")
_LOCAL_WINDOW_POINTER = re.compile(r"(?<![\w-])(?:그때|(?:이|그|해당)\s*(?:시간|기간|구간))"
                                    r"(?![가-힣]*(?:부터|까지))(?=에|의|[ \t,.;?!]|$)")
_WINDOW_SCOPE_END = re.compile(r"[;?!？！。\n]|\.(?=\s|$)")
_WINDOW_CORRECTION = re.compile(
    r"\s*(?:(?:이|가)?\s*맞(?:아(?:요)?|습니다)|(?:(?:으)?로)?\s*정정(?:해요|합니다))\s*\.\s*$"
)
_COORDINATE = re.compile(r"(?:이랑|와|과|랑)\s+|\s+및\s+")
_NOUN = re.compile(r"[가-힣A-Za-z][가-힣A-Za-z0-9_-]*")
_ADJACENT_NOUN = re.compile(r"[ \t]+(?P<noun>[가-힣A-Za-z][가-힣A-Za-z0-9_-]*)")
_POSTPOSITION = r"(?:[이가은는을를의]|으로|로)?"
_TARGET_LABEL = re.compile(rf"\s*{_TARGET_NOUN}(?=\s|[이가은는을를에도의와과랑]|$)")
_DISTRIBUTED_TARGET = re.compile(rf"\s*{_TARGET_NOUN}별(?:로)?(?=[\s,.?!]|$)")
_FIELD_SUFFIX = re.compile(r"(?:번호|ID|식별자|코드|이름|명칭)$", re.I)
_FIELD_GAP = re.compile(r"\s*(?:(?:[이가은는을를]|에|에서|의)\s*)?(?:(?:목록|집합)(?:에|에서|중)?\s*)?(?:중\s*)?$")
_QUERY_SCOPE = re.compile(r"(?:으)?로\s+(?:묻|질문하)[가-힣]*(?=\s|[.?!]|$)")
_GENITIVE_SCOPE = re.compile(r"의\s+$")
_DISPLAY_PREDICATE = re.compile(r"(?:은|는|이|가)\s+[^,.;?!\n]{1,28}(?:표시|표기)(?:했|하|한|합|해)")
_CONTAINED_VALUE = re.compile(r"(?:이|가|은|는)\s+(?:있|없|들어\s*있|등록(?:돼|되어|된))")
_COLLECTION_LOCATIVE = re.compile(r"\s*(?:정의|목록|집합|항목)?(?:에|에서|중에)\s*$")
_VALUE_ATTRIBUTE = re.compile(r"[가-힣]+(?:한|된|난|힌)\s*$")
_VALUE_ATTRIBUTE_AFTER = re.compile(r"^(?:[이가은는]|에|의|으로|로)\s+[가-힣]+(?:한|된|난|힌)\s+")
_COMPOUND_ATTRIBUTIVE = re.compile(r"(?<=[가-힣)])된(?=\\s[+*])")
_OUTPUT_PREFIX = re.compile(r"(?:\s*(?:현재|등록(?:된)?|저장된|진행\s*중인|생성|실행|전체|총|실제|개별|"
                            r"관측된|마지막|최초|첫|오늘|어제|그제|서로\s*다른))+\s*")
_OUTPUT_SUFFIX = re.compile(r"(?:\s*(?:ID|번호|항목|값|상태|이름|명칭))+\s*", re.I)
_NON_NOMINAL = re.compile(r"(?:함께|같이|각각|따로|별도로|상관없이|정확히|서로|동일하게|다르게|설비|장비|대상|"
                           r"현재|등록|생성|전체|총|오늘|어제|그제|한편|그리고|기준으로)")
_ROLE = re.compile(r"기준으로|보다|에\s*비해|대비")
_OPERATIONS = (
    (OperationKind.COMPARE, re.compile(r"비교|더\s*많은(?:지)?|앞섰는지|같은지|\bcompare\b", re.I)),
    (OperationKind.SUM, re.compile(r"합계|합산|합쳐|합치(?:면|고|는)|합(?:해|하[고면])|"
                                  r"더(?:해|하[고면])|의\s*합(?=\s|[이가은는을를도]|$)|\bsum\b", re.I)),
    (OperationKind.DIFFERENCE, re.compile(r"차이|늘었|줄었|많았|적었|빼(?:면|서|고)|"
                                         r"얼마나\s*다른지|\bdifference\b", re.I)),
)
_CHOOSE_OPERAND = re.compile(r"(?:중|가운데)[^,;?!。]*?(?:어느\s*(?:쪽|것)|쪽이\s*어디|[가-힣]+\s*있나요)")
_SIDE_BY_SIDE = re.compile(r"나란히(?=\s+(?:놓|보|살펴|늘어놓|확인|대조|비교|표시|나열))")
_ENUMERATION = re.compile(r"한\s*번(?=\s|[,;.!?]|$)[^;?!。\n]*?한\s*번(?=\s|[,;.!?]|$)")
_DISTRIBUTIVES = (
    (DistributiveKind.EACH, re.compile(r"각각")),
    (DistributiveKind.SEPARATE, re.compile(r"따로|별도로")),
    (DistributiveKind.REGARDLESS, re.compile(r"상관없이")),
    (DistributiveKind.ENUMERATION, _ENUMERATION),
)
_SELF = re.compile(r"(?:있(?:었다면|다면|으면)|없(?:었다면|다면|으면))$")
_EXISTENCE_GAP = re.compile(r"\s*(?:(?:항목|번호|ID)\s*)?(?:[이가은는]\s*)?$", re.I)
_RESULT_ABSENCE = re.compile(r"(?:없으면|없다면|비어\s*있으면|비었다면|알\s*수\s*없으면|(?:않|못하)으면)$")
_ANSWER_MODE = re.compile(r"(?:그렇게|그대로|그\s*점(?:도|을)?|없다고|비었다고|구분해|표시해|알려)")
_RESULT_THRESHOLD = re.compile(r"(?:이상|이하|초과|미만)(?:이)?면$")
_ANSWER_CONTINUATION = re.compile(r"^\W*(?:그대로|(?:그|이|해당)\s+\S+(?:을|를)\s*(?:같이\s*)?(?:보여|볼\s*수))")
_EXPLANATORY_ANSWER = re.compile(r"어떻게|무엇|어떤\s*(?:단위|정보|처리|절차|방법)|(?:하|되)(?:면|어도)\s*되나요|되나요|설명해")
_DOC_MARKERS = (
    (DocMarker.HOW, re.compile(r"방법|어떻게")), (DocMarker.EXPLAIN, re.compile(r"설명|무엇인가요|뜻")),
    (DocMarker.PROCEDURE, re.compile(r"절차|순서")),
)
_ORDINAL = rf"(?P<ordinal>{_NUMBER})\s*번째|(?P<alternate>첫째|둘째|셋째|넷째)\s*(?:건|요구|답|것)"
_ANSWER = re.compile(rf"(?:(?:앞선|앞의|앞서|앞에서|이전|직전|아까|그|방금|마지막)\s*(?:받은\s+)?"
                     rf"|(?:{_NUMBER})\s*(?=(?:답변|답들|답)\s*중))"
                     rf"(?:답변|답들|답)(?:\s*(?:{_NUMBER})\s*개)?"
                     rf"(?:\s*중\s*(?:{_ORDINAL}))?")
_ANSWER_TOPIC = re.compile(r"(?P<topic>[^,;?!。\n]+?)\s*(?:을|를)\s*(?:설명한|안내한|다룬)\s*답(?:변)?만")
_RECEIVED_ANSWER = re.compile(r"(?:앞서|앞에서|이전(?:에)?|직전(?:에)?|아까|방금)\s*받은\s+"
                              r"(?P<topic>[^,;?!。\n]+?)\s+답(?:변)?만(?=\s|$)")
_ANSWER_GROUP = re.compile(r"\s*중\s+")
_RESUME = re.compile(rf"(?:앞에서\s*못\s*끝낸(?:\s*(?:{_NUMBER})\s*가지\s*중)?\s*(?:{_ORDINAL})?"
                     r"|(?:앞서|앞의|직전|방금)\s*(?:문의한|요청한|미해결인)\s*(?P<topic>[^,;?!。\n ]+)\s*(?:건|요구)"
                     r"|(?:마저|이어서|계속)\s*(?:확인|조회|조사|진행|처리))")
_RESUME_ORDINAL = re.compile(rf"(?:{_ORDINAL})(?:만|을|를)?\s*(?:마저|이어서|계속)\s*(?:확인|조회|조사|진행|처리)")
_EDIT_RESUME = re.compile(
    rf"(?:(?:{_ORDINAL})\s*(?:조회|요청|확인)(?:의)?(?=\s+(?:기간|시간|범위|대상)(?:을|를))"
    r"|(?:조금\s*전에|아까|앞서|앞에서|직전에)\s*(?:보류한|남겨\s*둔|미룬)\s+"
    r"(?P<topic>[^,;?!。\n]+?)\s*(?:조회의|요청의|확인의)(?=\s*(?:기간|시간|범위|대상)(?:을|를))"
    r"|(?P<earlier>[^,;?!。\n]+?(?:을|를)|(?:아까|앞서|방금)\s+[^,;?!。\n]+?)\s+"
    r"(?:묻던|요청하던|확인하던)\s*(?:건|것)(?=\s))"
)
_SLOT_EDIT = re.compile(r"정정|바로잡|고치|변경|바꾸|정할게|정해|지정|보충")
_SLOT_COMMITMENT = re.compile(r"(?:정할|고칠|바꿀|바로잡을|지정할|정정할)게요$")
_SKIP = re.compile(r"넘어가고|건너뛰고")
_LAYOUT = r"(?:글머리표(?:\s*목록)?|목록|표|리스트)(?:으로|로)"
_LINE_LAYOUT = (rf"(?:{_NUMBER})\s*줄(?:마다|당|에)\s*(?:{_NUMBER}|하나)"
                r"(?:\s*의\s+[가-힣]+(?:으)?로|(?:\s*개)?(?:씩|(?:으)?로)?)")
_LINE_LIMIT = rf"(?:{_NUMBER})\s*(?:줄|문장)(?:\s*이내(?:로)?|(?:으)?로|씩)"
_EXACT_LINES = re.compile(rf"(?P<count>{_NUMBER})\s*줄로$")
_DOCUMENT_PURPOSE = re.compile(r"(?<!\w)(?:[가-힣]+\s+)?(?:메모|문서|보고서|회의록|기록|노트)에\s+"
                               r"(?:(?:붙이|옮기|넣|담)도록|(?:붙일|옮길|넣을|담을)\s*수\s*있도록)")
_FORMAT_TAIL = re.compile(r"\s*[가-힣]")
_EDITED_SETTING = re.compile(r"(?:설정|간격|크기|길이|수량)(?:을|를)\s*(?:더\s*)?$")
_BRIEF_ADVERB = re.compile(r"짧게|간단히|간략히")
_RESPONSE_OBJECT = re.compile(r"(?:답변|답|문장|설명)(?:을|를)?\s*(?:더\s*)?$")
_DOCUMENT_TARGET_BASIS = re.compile(r"(?:문서|자료|결과)\s*(?:를\s*)?(?:기준(?:으로)?|참조)(?:\s*이후|\s*후)?\s*$")
_NOMINAL_LIST_END = re.compile(r"\s*(?:(?:만|도|을|를|각각|따로|별도로)\s*)?$")
_FORMAT_MARKERS = (
    (FormatKind.LIST, re.compile(rf"(?<![가-힣])(?:{_LAYOUT}|글머리표|{_LINE_LAYOUT})|\bas a (?:list|table)\b", re.I)),
    (FormatKind.BRIEF, re.compile(rf"(?<![가-힣])(?:{_LINE_LIMIT}|짧게|간단히|간략히|값만)"
                                  r"|(?<![가-힣])요약해(?:\s*(?:줘|주))|\b(?:brief|summarize)\b", re.I)),
    (FormatKind.RESTYLE, re.compile(r"(?<![가-힣])(?:문장으로|(?:문체|말투|형식)(?:으로|로))"
                                    r"|\b(?:rephrase|restyle)\b", re.I)),
)


@dataclass(frozen=True)
class _Hit:
    type: MentionType
    span: Span
    payload: Payload


type _Mark = tuple[Span, NonRequestReason]
type _Output = tuple[str, str]


def _span(match: re.Match[str]) -> Span:
    return Span(*match.span())


def _mask(question: str, spans: tuple[Span, ...], cover: str) -> str:
    chars = list(question)
    for span in spans:
        chars[span.start:span.end] = cover * (span.end - span.start)
    return "".join(chars)


def _number(text: str | None) -> int | None:
    if text is None:
        return None
    return _NUMBERS[text] if text in _NUMBERS else int(text)


def _request_ending(phrase: str) -> bool:
    phrase = phrase.rstrip(" \t\r\n.!?。？！")
    return (bool(_REQUEST_END.search(phrase))
            or phrase.endswith(("가요", "지요")) and len(phrase) > 2 and _has_final(phrase[-3], 4)
            or phrase.endswith("래요") and len(phrase) > 2 and _has_final(phrase[-3], 8)
            or phrase.endswith("니까") and len(phrase) > 2 and _has_final(phrase[-3], 17))


def _has_final(syllable: str, final: int) -> bool:
    return "가" <= syllable <= "힣" and (ord(syllable) - ord("가")) % 28 == final


def _registered_words(registration: WorkflowRegistration) -> set[str]:
    return {word for rule in registration.intents.values()
            for text in (rule.description, *(output.description for output in rule.outputs.values()))
            for word in _NOUN.findall(text)}


def _go_mood(question: str, masked: str, match: re.Match[str], nominal_words: set[str]) -> ClauseMood | None:
    stem = match["stem"]
    previous = question[:match.start()]
    following = masked[match.end():]
    has_object = bool(_BEFORE_VOLITION.search(previous) or _LOCATIVE_TOPIC.search(previous))
    has_comma = following.lstrip().startswith(",")
    # 목적어와 문장 부호는 명사 접속 조사 '하고'와 서술어 '하고'를 가릅니다.
    if (stem.endswith(("다", "라", "냐", "자")) or _GO_AUXILIARY.match(masked, match.end())
            or stem == "하" and match.start() > 0 and masked[match.start() - 1] == "·"
            or stem.endswith("하") and stem[:-1] in nominal_words and not (has_object or has_comma)):
        return None
    if (_request_ending(match.group()) or _request_ending(stem)
            or _COORDINATED_DESIRE.search(masked, 0, match.end())
            or re.fullmatch(r"(?:무엇|누구|어디)이?", stem)):
        return ClauseMood.REQUEST
    if any(kind == OperationKind.SUM and pattern.match(following.lstrip()) for kind, pattern in _OPERATIONS):
        return None
    past = _has_final(stem[-1], 20)
    if past or stem.endswith("않"):
        return ClauseMood.BACKGROUND
    raw_following = question[match.end():]
    if (stem.endswith("하") or has_object or stem == "보" or _INDIRECT_QUESTION.search(previous)
            or _SIDE_BY_SIDE.search(previous + match.group())) and (
        _request_ending(raw_following) or following.rstrip().endswith(("?", "？"))
    ):
        return ClauseMood.REQUEST
    if _BEFORE_PREDICATE.search(previous) or has_comma or _CLAUSE_LINK.match(following.lstrip()):
        return ClauseMood.BACKGROUND
    return None


def _connective_breaks(question: str, masked: str, nominal_words: set[str]) -> dict[int, ClauseMood]:
    excluded = {match.end() for match in _EXCLUDED.finditer(masked)}
    links = {match.span() for match in _CLAUSE_LINK.finditer(masked)}
    endings: dict[int, ClauseMood] = {}
    for match in _CONNECTIVE_END.finditer(masked):
        if (match.span() in links or match.end() in excluded or _RESTATEMENT.fullmatch(match.group())
                or _DEPENDENT_NOUN.fullmatch(match.group())
                or not _CLAUSE_CONTINUES.match(masked, match.end())):
            continue
        stem, ending = match["stem"], match["ending"]
        if ending in {"데", "데요"} and not _has_final(stem[-1], 4):
            continue
        if ending == "지만" and stem + "지" in nominal_words:
            continue
        if ending in {"고", "고요"}:
            if (mood := _go_mood(question, masked, match, nominal_words)) is not None:
                endings[match.end()] = mood
            continue
        if stem.endswith("려") and ending in {"는데", "는데요"}:
            sentence_end = _SENTENCE_END.search(masked, match.end())
            limit = sentence_end.start() if sentence_end else len(masked)
            # 별도 요청이나 조건이 없으면 목적절과 뒤 요청을 함께 읽습니다.
            if not (_ADDED_REQUEST.search(masked, match.end(), limit)
                    or _CONDITION.search(masked, match.end(), limit)):
                continue
        if _REQUEST_ASSUME.search(match.group()) and (
            _request_ending(question[match.end():]) or masked.rstrip().endswith(("?", "？"))
        ):
            endings[match.end()] = ClauseMood.REQUEST
            continue
        if ending.strip() == "다음":
            if _has_final(stem[-1], 4) and _INDIRECT_QUESTION.search(masked[:match.start()]):
                endings[match.end()] = ClauseMood.REQUEST
            continue
        if ending == "지만" and stem.endswith("는") and match.group().endswith("는지만"):
            continue
        following = question[match.end():]
        if _request_ending(following) and not _has_final(stem[-1], 20):
            if ending.endswith("면서") and _BEFORE_VOLITION.search(question[:match.start()]) and _ADDITIVE_OBJECT.search(following):
                endings[match.end()] = ClauseMood.REQUEST
                continue
            condition = _CONDITION.search(following)
            if (ending in {"는데", "는데요"} and stem.endswith("하")
                    and condition and _ANSWER_CONTINUATION.match(following[condition.end():])):
                endings[match.end()] = ClauseMood.REQUEST
                continue
        is_request = (_request_ending(match.group()) or (
            ending not in {"다는데", "다는데요", "는데", "는데요", "은데", "은데요", "데", "데요"}
            and _request_ending(stem)
        ))
        endings[match.end()] = ClauseMood.REQUEST if is_request else ClauseMood.BACKGROUND
    return endings


def _clauses(question: str, protected: tuple[Span, ...], registration: WorkflowRegistration) -> tuple[Clause, ...]:
    chars = list(question)
    for span in protected:
        chars[span.start:span.end] = "·" * (span.end - span.start)
    masked = "".join(chars)
    condition_ends = {match.end() for match in _CONDITION.finditer(masked)}
    endings = _connective_breaks(question, masked, _registered_words(registration))
    endings.update((end, ClauseMood.CONDITION) for end in condition_ends)
    for declined in _DECLINED.finditer(masked):
        end = declined.end()
        sentence_end = _SENTENCE_END.search(masked, end)
        limit = sentence_end.start() if sentence_end else len(question)
        if _CLAUSE_CONTINUES.match(masked, end) and not _WRITE.search(question, end, limit):
            endings[end] = ClauseMood.BACKGROUND
    breaks: list[tuple[int, int, ClauseMood | None]] = [(end, end, mood) for end, mood in endings.items()]
    for match in _CLAUSE_PUNCTUATION.finditer(masked):
        word = match.group()
        if _RESTATEMENT.match(masked, match.end()):
            continue
        left = question[:match.start()].rstrip()
        if word == "," and len(left) not in endings and not (_request_ending(left) or _DECLARATIVE_END.search(left)):
            continue
        breaks.append((match.start(), match.end(), ClauseMood.REQUEST if set(word) & {"?", "？"} else None))
    for match in _CLAUSE_LINK.finditer(masked):
        left = question[:match.start()].rstrip(" \t,")
        if len(left) in endings or _request_ending(left) or _DECLARATIVE_END.search(left):
            breaks.append((match.start(), match.start(), None))
    breaks.append((len(question), len(question), None))
    clauses: list[Clause] = []
    start = 0
    for end, following, mood in sorted(breaks, key=lambda entry: entry[:2]):
        if end < start:
            continue
        phrase = question[start:end]
        trimmed = phrase.strip()
        if trimmed:
            left = start + len(phrase) - len(phrase.lstrip())
            span = Span(left, left + len(trimmed))
            if mood is None:
                slot_commitment = _EDIT_RESUME.search(trimmed) and _SLOT_COMMITMENT.search(trimmed)
                mood = ClauseMood.REQUEST if slot_commitment or _request_ending(trimmed) else ClauseMood.BACKGROUND
            clauses.append(Clause(f"c{len(clauses) + 1}", span, mood))
        start = following
    if question and not clauses:
        mood = ClauseMood.REQUEST if "?" in masked or "？" in masked else ClauseMood.BACKGROUND
        clauses.append(Clause("c1", Span(0, len(question)), mood))
    elif len(clauses) == 1 and clauses[0].mood == ClauseMood.BACKGROUND:
        phrase = clauses[0].span.text(question)
        if not _DECLARATIVE_END.search(phrase) and not endings:
            clauses[0] = replace(clauses[0], span=Span(0, len(question)))
    return tuple(clauses)


def _nominal_requests(question: str, clauses: tuple[Clause, ...], registration: WorkflowRegistration,
                      targets: list[_Hit]) -> tuple[Clause, ...]:
    # 서술어를 생략한 조회 목록은 등록 의도와 각 대상의 근거로 판단합니다.
    # 명시적인 전제·서술·조건절이 있는 문장에는 이 규칙을 적용하지 않습니다.
    if not clauses or any(clause.mood != ClauseMood.BACKGROUND for clause in clauses):
        return clauses
    if any(_DECLARATIVE_END.search(clause.span.text(question)) for clause in clauses):
        return clauses
    if _CONDITION.search(question) or _EXCLUDED.search(question) or _CANCELLED.search(question):
        return clauses
    semantic = _mask(question, tuple(_span(match) for match in _IDENTIFIER_WORD.finditer(question)), " ")

    def nominal(span: Span) -> bool:
        owners = [rule for rule in registration.intents.values() if _term_matches(rule.matches, semantic, span)]
        if not owners:
            return False
        # 등록 용어 이후 설명·상태 서술이 이어지면 단순 명사구로 확정하지 않습니다.
        ends = [term.end for rule in owners for term in _term_matches(
            (*rule.matches, *(pattern for output in rule.outputs.values() for pattern in output.matches),
             *(pattern for condition in rule.conditions for pattern in condition.matches)), semantic, span)]
        tail = question[max(ends):span.end]
        return bool(_NOMINAL_LIST_END.fullmatch(tail) or _DOCUMENT_TARGET_BASIS.fullmatch(tail.strip()))

    if len(clauses) > 1 and all(nominal(clause.span) for clause in clauses) and all(";" in question[left.span.end:right.span.start]
              for left, right in zip(clauses, clauses[1:])):
        return tuple(replace(clause, mood=ClauseMood.REQUEST) for clause in clauses)
    if len(clauses) == 1 and len(targets) > 1 and "," in question:
        clause = clauses[0]
        separators = [match.start() for match in re.compile(",").finditer(question, clause.span.start, clause.span.end)
                      if not any(item.span.start <= match.start() < item.span.end for item in targets)]
        starts = [clause.span.start, *(index + 1 for index in separators)]
        ends = [*separators, clause.span.end]
        if all(nominal(Span(start, end)) and any(Span(start, end).covers(item.span) for item in targets)
               for start, end in zip(starts, ends, strict=True)):
            return (replace(clause, mood=ClauseMood.REQUEST),)
    return clauses


def _answer_format_request(question: str, clause: Clause) -> bool:
    # 답변을 지시하고 형식 표현으로 끝나는 생략형도 변환 요청입니다.
    span = clause.span
    references, _ = _references(question, span)
    return any(isinstance(item.payload, ReferenceTerm) and item.payload.kind == ReferenceKind.ANSWER
               for item in references) and any(
        not question[match.end():span.end].strip()
        for _, pattern in _FORMAT_MARKERS for match in pattern.finditer(question, span.start, span.end)
    )


def _quoted(question: str) -> tuple[tuple[Span, ...], tuple[Span, ...]]:
    pairs = tuple(_QUOTE_PAIR.finditer(question))
    commands = [_span(match) for match in pairs
                if _WRITE.search(match.group()[1:-1]) or _DIRECT_REQUEST.search(match.group()[1:-1])
                or _QUOTED_TASK.match(question, match.end())]
    for header in _QUOTED_HEADER.finditer(question):
        payload = _QUOTE_PAIR.match(question, header.end())
        commands.append(Span(header.end(), payload.end() if payload else len(question)))
    quoted = {*commands, *(_span(match) for match in pairs
                          if not re.fullmatch(r"[\w–-]+", match.group()[1:-1]))}
    return tuple(sorted(quoted)), tuple(sorted(set(commands)))


def _quoted_targets(question: str, registration: WorkflowRegistration) -> list[_Hit]:
    """따옴표 안에서 시킨 말이 부른 대상입니다. 화면에 나온 문구를 옮긴 따옴표는, 바로 뒤에 설비나 라인이라고 적은 이름만 봅니다."""
    quotes = _quoted(question)[1]
    if not quotes:
        return []
    asked = {span for span in quotes if _ORDER.search(span.text(question).strip(_QUOTE_MARKS)) and not _SHOWN_TEXT.match(question, span.end)}
    # 따옴표가 없을 때와 똑같이 읽도록 따옴표를 빈칸으로 바꿉니다. 글자의 자리는 그대로입니다.
    plain = "".join(" " if letter in _QUOTE_MARKS else letter for letter in question)
    return [item for item in _targets(plain, registration, ()) if isinstance(item.payload, TargetTerm)
            and any(span.covers(item.span) and (span in asked or re.match(rf"\s*{called_as(item.payload.target_type)}", question[item.span.end:]))
                    for span in quotes)]


def _cancelled(question: str, clauses: tuple[Clause, ...], quoted: tuple[Span, ...],
               targets: list[_Hit]) -> tuple[Span, ...]:
    active = _mask(question, quoted, " ")
    spans: set[Span] = set()
    for index, clause in enumerate(clauses):
        left, right = clause.span.start, clause.span.end
        filters = tuple(_span(match) for match in _RESULT_FILTER.finditer(active, left, right))
        spans.update(Span(left, match.end()) for match in _DECLINED.finditer(active, left, right))
        local = sorted(item.span for item in targets if clause.span.covers(item.span)
                       and isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT)
        for first, second in zip(local, local[1:]):
            if _TARGET_SUBSTITUTION.fullmatch(active[first.end:second.start]):
                spans.add(Span(first.start, second.start))
        spans.update(Span(left, match.end()) for match in _CANCELLED.finditer(active, left, right)
                     if not any(span.covers(_span(match)) for span in filters))
        if _CANCELLED_REFERENCE.search(active, left, right):
            previous = next((item.span for item in reversed(clauses[:index])
                             if item.span not in spans and _DIRECT_REQUEST.search(item.span.text(active))), None)
            if previous:
                spans.update((previous, clause.span))
    return tuple(sorted(spans))


def _named_targets(question: str, registration: WorkflowRegistration,
                   explicit: dict[str, tuple[re.Match[str], ...]]) -> dict[str, tuple[tuple[Span, str], ...]]:
    """등록한 표현이나 정식 값으로 적은 대상을 정식 값과 함께 찾습니다. 같은 유형끼리 겹치면 긴 표현을 씁니다."""
    result: dict[str, tuple[tuple[Span, str], ...]] = {}
    for target_type, aliases in registration.aliases.items():
        written = {(_span(match), value) for value, expressions in aliases.items() for expression in expressions
                   for match in re.finditer(_NAME_START + re.escape(expression) + _NAME_END, question, re.I)}
        found = written | {(_span(match), registration.canonical(target_type, match.group())) for match in explicit[target_type]
                           if not any(_same_name(question, _span(match), span) for span, _ in written)}
        kept: list[tuple[Span, str]] = []
        for span, value in sorted(found, key=lambda item: (item[0].start - item[0].end, item[0])):
            if not any(span.overlaps(other) for other, _ in kept):
                kept.append((span, value))
        result[target_type] = tuple(item for item in kept if item in written or item[1] in aliases)
    return result


def _same_name(question: str, span: Span, name: Span) -> bool:
    """식별자 정규식이 이름 뒤의 조사까지 함께 읽었어도 같은 이름입니다."""
    return span.start == name.start and span.end >= name.end and bool(
        re.fullmatch(_NAME_TAIL, question[name.end:span.end]))


def _names_other(question: str, span: Span, target_type: str, named: dict[str, tuple[tuple[Span, str], ...]]) -> bool:
    """정규식이 읽은 자리가 등록된 이름의 자리인지 봅니다. "게이트웨이 설비"처럼 바로 뒤에 자기 유형을 적었으면 아닙니다."""
    labelled = re.compile(rf"\s*{_TYPE_NOUNS.get(target_type, _TARGET_NOUN)}").match(question, span.end)
    return any(
        span.overlaps(name) and (_same_name(question, span, name) or not span.covers(name))
        and not (owner != target_type and span == name and labelled)
        for owner, names in named.items() for name, _ in names
    )


def _targets(question: str, registration: WorkflowRegistration, commands: tuple[Span, ...]) -> list[_Hit]:
    targets: list[_Hit] = []
    explicit = {target_type: tuple(re.finditer(pattern, question, re.I))
                for target_type, pattern in registration.identifier_patterns.items()}
    named = _named_targets(question, registration, explicit)
    places = {target_type: {_span(match) for match in found} for target_type, found in explicit.items()}
    for target_type, found in explicit.items():
        references = [_Hit(MentionType.TARGET, _span(match), TargetTerm(kind, target_type, None,
                           _number(match.groupdict().get("count"))))
                      for kind, regex in _TYPED_TARGETS.get(target_type, _TARGETS) for match in regex.finditer(question)]
        targets.extend(references)
        matches = tuple(match for match in found
                        if (match.start() > 0 and question[match.start() - 1] in '"“'
                            or not _TARGET_MODIFIER.fullmatch(match.group()))
                        and not any(span.overlaps(_span(match)) for span in commands)
                        and not any(item.span.overlaps(_span(match)) for item in references)
                        and not _names_other(question, _span(match), target_type, named))
        targets.extend(_Hit(MentionType.TARGET, _span(match), TargetTerm(TargetKind.EXPLICIT, target_type, match.group(), None))
                       for match in matches
                       # 추적 ID나 코드 이름은 글자 모양으로 알아보므로, 앞뒤 말로 설비 이름과 가르는 규칙을 쓰지 않습니다.
                       if (match.start() > 0 and question[match.start() - 1] in '"“' or target_type in _TYPE_NOUNS
                           or not _different_target_type(question, _span(match), target_type, places, registration)
                           and not _is_field_value(question, match, matches, target_type, registration)))
        targets.extend(_Hit(MentionType.TARGET, span, TargetTerm(TargetKind.EXPLICIT, target_type, value, None))
                       for span, value in named.get(target_type, ())
                       if not any(command.overlaps(span) for command in commands))
    return targets


def _is_term(question: str, span: Span, registration: WorkflowRegistration) -> bool:
    return any(span in _term_matches(output.matches, question, span) for rule in registration.intents.values() for output in rule.outputs.values())


def _is_field_value(question: str, match: re.Match[str], candidates: tuple[re.Match[str], ...],
                    target_type: str, registration: WorkflowRegistration) -> bool:
    own_noun = re.compile(_TYPE_NOUNS.get(target_type, _TARGET_NOUN), re.I)
    suffix = question[match.end():]
    prefix = question[:match.start()]
    if re.fullmatch(r"[가-힣]+", match.group()) and _DISTRIBUTED_TARGET.match(suffix):
        return True
    if any(match.group() in output.display_values for rule in registration.intents.values() for output in rule.outputs.values()):
        return True  # "PARTIAL_FAILED"처럼 등록된 상태값입니다
    if _is_term(question, _span(match), registration):
        return True  # "keep-alive"처럼 항목을 부르는 말입니다
    if (_COMPARISON_PROPERTY.fullmatch(match.group()) and _TARGET_LABEL.match(suffix)
            and _COMPARISON_CONTEXT.match(suffix)
            and any(other.end() <= match.start() and _IDENTIFIER_WORD.fullmatch(other.group())
                    for other in candidates)):
        return True
    if prefix.endswith("\x60") and suffix.startswith("\x60"):
        prefix, suffix = prefix[:-1], suffix[1:]
    if _TARGET_LABEL.match(suffix):
        following_label = _TARGET_LABEL.match(suffix)
        assert following_label is not None
        # "격리 설비"나 "대상 설비"처럼 뒤 명사까지 묶어 등록한 말의 앞부분은 이름이 아닙니다.
        whole = Span(match.start(), match.end() + following_label.end())
        if re.fullmatch(r"[가-힣]+", match.group()) and any(
                whole in _term_matches(patterns, question, whole) for rule in registration.intents.values()
                for patterns in (rule.matches, *(output.matches for output in rule.outputs.values()))):
            return True
        return (bool(re.fullmatch(r"[가-힣]+", match.group()))
                and any(other.start() > match.end() and not question[match.end() + following_label.end():other.start()].strip()
                        and not re.fullmatch(r"[가-힣]+", other.group()) for other in candidates))
    if _QUERY_SCOPE.match(suffix):
        return False
    before = re.split(r"[.!?。;\n]", prefix)[-1]
    coordinated = any(other.end() <= match.start() and _COORDINATE.fullmatch(question[other.end():match.start()])
                      for other in candidates)
    if any(other.end() <= match.start() and _GENITIVE_SCOPE.fullmatch(question[other.end():match.start()])
           for other in candidates) and _DISPLAY_PREDICATE.match(suffix):
        return True
    distinct_candidate = any(other.group().casefold() != match.group().casefold() for other in candidates)
    if distinct_candidate and not coordinated and (_VALUE_ATTRIBUTE.search(before) or _VALUE_ATTRIBUTE_AFTER.match(suffix)):
        return True
    for rule in registration.intents.values():
        if rule.target_type is None and rule.action == "READ":
            lexemes = {word for pattern in rule.matches for word in _NOUN.findall(pattern)}
            fields = {word for output in rule.outputs.values() for word in _NOUN.findall(output.description)} & lexemes
            # 등록된 출력 명사에 인접하거나 그 명사로 시작하는 값 나열에 속해야 합니다.
            left = re.sub(r"(?:[A-Za-z][A-Za-z0-9_-]*)(?:이랑|와|과|랑|나|이나)\s+", "", before)
            if any(re.search(rf"(?<!\w){re.escape(word)}(?:에|의)?\s*(?:목록|중|코드)?(?:에|에서|이|가)?\s*$", left, re.I)
                   or re.match(rf"{_POSTPOSITION}[ \t]+(?:[가-힣]+[ \t]+)?{re.escape(word)}"
                               r"(?=$|[\s,.?!]|은|는|이|가|으?로|을|를)", suffix, re.I)
                   for word in fields):
                return True
            if (any(re.search(rf"(?<!\w){re.escape(word)}(?:에|에서)\s*$", left, re.I) for word in lexemes)
                    and any(re.match(rf"[이가]\s+(?:[가-힣]+로\s+)?{re.escape(word)}(?:돼|되어|된)",
                                     suffix, re.I) for word in lexemes)):
                return True
        for output in rule.outputs.values():
            if (any(other.end() <= match.start() for other in candidates) and _CONTAINED_VALUE.match(suffix)
                    and output.kind == "string" and any(
                        _COLLECTION_LOCATIVE.fullmatch(before[term.end:]) for term in
                        _term_matches(output.matches, before, Span(0, len(before)))
                    )):
                return True
            # "추적 ID 4bf9…"처럼 자기 유형의 이름표 뒤에 적은 값은 다른 항목의 값이 아니라 대상입니다.
            if before and any(_FIELD_SUFFIX.search(label := term.text(before)) and not own_noun.search(label)
                              and _FIELD_GAP.fullmatch(before[term.end:])
                              for term in _term_matches(output.matches, before, Span(0, len(before)))):
                return True
            if suffix.startswith(("라는 ", "이라는 ")) and any(
                re.match(pattern, re.sub(r"^(?:이)?라는\s+", "", suffix), re.I) for pattern in output.matches
            ):
                return True
    return False


def _different_target_type(question: str, span: Span, target_type: str, places: dict[str, set[Span]],
                           registration: WorkflowRegistration) -> bool:
    if not (following := _ADJACENT_NOUN.match(question, span.end)):
        return False

    def taken(owners: set[str | None]) -> bool:
        # 뒤 명사의 유형이 이 식별자를 자기 대상으로 읽지 못하면 두 유형을 함께 적은 것입니다.
        return any(owner is None or span in places[owner] for owner in owners)

    start = following.start("noun")
    matches: dict[str | None, int] = {}
    for rule in registration.intents.values():
        patterns = (*rule.matches, *(pattern for output in rule.outputs.values() for pattern in output.matches))
        length = max((term.end() - start for pattern in patterns
                      if (term := re.compile(pattern, re.I).match(question, start))), default=0)
        if length:
            matches[rule.target_type] = max(matches.get(rule.target_type, 0), length)
    if matches:
        nearest = {owner for owner, length in matches.items() if length == max(matches.values())}
        return not any(_called_alike(target_type, owner) for owner in nearest) and taken(nearest)
    # 문맥 전체가 필요한 정규식의 명사도 등록 설명과 어휘가 일치하면 유형을 가릅니다.
    types: set[str | None] = set()
    for rule in registration.intents.values():
        patterns = (*rule.matches, *(pattern for group in rule.evidence for pattern in group),
                    *(pattern for output in rule.outputs.values() for pattern in output.matches))
        lexemes = {word for pattern in patterns for word in _NOUN.findall(pattern)}
        descriptions = {word for description in (rule.description, *(output.description for output in rule.outputs.values()))
                        for word in _NOUN.findall(description)}
        if any(re.fullmatch(re.escape(word) + _POSTPOSITION, following["noun"], re.I)
               for word in lexemes & descriptions):
            types.add(rule.target_type)
    return not any(_called_alike(target_type, owner) for owner in types) and taken(types)


def _matches(patterns: tuple[str, ...], question: str, span: Span) -> set[Span]:
    return {_span(match) for pattern in patterns for match in re.compile(pattern, re.I).finditer(question, span.start, span.end)}


def _term_matches(patterns: tuple[str, ...], question: str, span: Span) -> set[Span]:
    hits: set[Span] = set()
    for pattern in patterns:
        regex = re.compile(pattern, re.I)
        start = span.start
        while (match := regex.search(question, start, span.end)) and match.start() < span.end:
            if match.start() < match.end():
                hits.add(_span(match))
            start = match.start() + 1
    return hits


def _evidence(patterns: tuple[str, ...], question: str, clause: Span) -> set[Span]:
    groups = [_matches((pattern,), question, clause) for pattern in patterns]
    if not groups or not all(groups):
        return set()
    # 각 용어에서 가장 가까운 나머지 근거를 묶어 같은 절의 구절을 만듭니다.
    spans: set[Span] = set()
    for index, group in enumerate(groups):
        for anchor in group:
            terms = [min(other, key=lambda term: (max(0, term.start - anchor.end, anchor.start - term.end), term))
                     for other_index, other in enumerate(groups) if other_index != index]
            spans.add(Span(min(term.start for term in (*terms, anchor)), max(term.end for term in (*terms, anchor))))
    return spans


def _output_status(span: Span, excluded: tuple[Span, ...], concessions: tuple[Span, ...]) -> OutputState:
    if any(mark.covers(span) for mark in excluded):
        return OutputState.EXCLUDED
    if any(mark.covers(span) for mark in concessions):
        return OutputState.CONCESSIVE
    return OutputState.POSITIVE


def _unmatched_outputs(question: str, clause: Span, outputs: list[_Hit], targets: list[_Hit]) -> list[_Hit]:
    occupied = [item.span for item in (*outputs, *targets)]
    positive = [item.span for item in outputs if isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE]
    unmatched: set[Span] = set()
    for join in _COORDINATE.finditer(question, clause.start, clause.end):
        left = any(term.end <= join.start() and (not (gap := question[term.end:join.start()].strip())
                                                or _OUTPUT_SUFFIX.fullmatch(gap)) for term in positive)
        right = any(term.start >= join.end() and (not (gap := question[join.end():term.start].strip())
                                                 or _OUTPUT_PREFIX.fullmatch(gap)) for term in positive)
        if right and not left:
            noun = re.search(r"[가-힣A-Za-z][가-힣A-Za-z0-9_-]*$", question[clause.start:join.start()])
            if noun:
                unmatched.add(Span(clause.start + noun.start(), clause.start + noun.end()))
        if left and not right and (noun := _NOUN.match(question, join.end(), clause.end)):
            unmatched.add(_span(noun))
    return [_Hit(MentionType.OUTPUT, span, OutputTerm((), OutputState.UNMATCHED_COORDINATE))
            for span in sorted(unmatched) if not any(other.overlaps(span) for other in occupied)
            and not _NON_NOMINAL.fullmatch(span.text(question))
            and not span.text(question).endswith(("해서", "하고", "되면", "이면"))]


def _interval_output(question: str, clause: Span, active: set[str], registration: WorkflowRegistration
                     ) -> Iterator[tuple[Span, _Output]]:
    for match in _BETWEEN_NAMED_OUTPUT.finditer(question, clause.start, clause.end):
        for name in sorted(active):
            outputs = registration.intents[name].outputs
            if not any(output.kind == "instant" and output.selectors for output in outputs.values()):
                continue
            fields = [key for key, output in outputs.items() if output.kind == "string"
                      and {match["domain"], "이름"} <= set(_NOUN.findall(output.description))]
            if len(fields) == 1:
                yield Span(*match.span("term")), (name, fields[0])


def _named_intents(question: str, semantic: str, clauses: tuple[Clause, ...], registration: WorkflowRegistration) -> frozenset[str]:
    """질문이 기능을 부르는 말로 부른 의도입니다. 다른 의도를 부르는 더 긴 말에 든 낱말은 부른 것이 아닙니다."""
    named: set[str] = set()
    for clause in clauses:
        terms: dict[Span, set[str]] = defaultdict(set)
        for name, rule in registration.intents.items():
            for span in _term_matches(rule.matches, semantic, clause.span):
                terms[span].add(name)
            if any(_evidence(patterns, question, clause.span) for patterns in rule.evidence):
                named.add(name)
        named.update(*_longest_owners(terms, frozenset(registration.intents)).values())
    return frozenset(named)


def _registered_mentions(question: str, semantic: str, registration: WorkflowRegistration, clause: Clause, named: frozenset[str],
                         excluded: tuple[Span, ...], concessions: tuple[Span, ...], targets: list[_Hit]) -> list[_Hit]:
    intents: dict[Span, list[str]] = defaultdict(list)
    evidence: dict[Span, list[str]] = defaultdict(list)
    outputs: dict[Span, list[_Output]] = defaultdict(list)
    for name, rule in registration.intents.items():
        for span in _term_matches(rule.matches, semantic, clause.span):
            intents[span].append(name)
        for patterns in rule.evidence:
            for span in _evidence(patterns, question, clause.span):
                evidence[span].append(name)
        for output_name, output in rule.outputs.items():
            # 관형형과 어간 명사가 같은 복합 명사를 이루는 경우를 함께 찾습니다.
            patterns = tuple(_COMPOUND_ATTRIBUTIVE.sub("(?:된)?", pattern) for pattern in output.matches)
            for span in _term_matches(patterns, semantic, clause.span):
                outputs[span].append((name, output_name))
    active = {name for names in intents.values() for name in names}
    if clause.mood == ClauseMood.REQUEST and active:
        for span, pair in _interval_output(question, clause.span, active, registration):
            intents[span].append(pair[0])
            outputs[span].append(pair)
        for match in _TEMPORAL_OUTPUT_CUE.finditer(question, clause.span.start, clause.span.end):
            for name in sorted(active):
                moments = [(name, key) for key, rule in registration.intents[name].outputs.items()
                           if rule.kind == "instant"]
                if len(moments) == 1:
                    outputs[_span(match)].extend(moments)
    owner_names = {span: set(intents.get(span, ())) | {name for name, _ in outputs.get(span, ())}
                   for span in intents.keys() | outputs.keys()}
    owners = _longest_owners(owner_names, named)
    terms = []
    for span, names in outputs.items():
        pairs = tuple(pair for pair in names if pair[0] in owners[span])
        if pairs:
            terms.append(_Hit(MentionType.OUTPUT, span, OutputTerm(pairs, _output_status(span, excluded, concessions))))
    intent_hits = []
    for span in sorted(intents.keys() | evidence.keys()):
        names = tuple(dict.fromkeys([*(name for name in intents.get(span, ()) if name in owners[span]),
                                     *evidence.get(span, ())]))
        if names:
            intent_hits.append(_Hit(MentionType.INTENT, span, IntentTerm(names)))
    return [*intent_hits,
            *terms, *_unmatched_outputs(question, clause.span, [item for item in terms if not named or any(
                name in named for name, _ in item.payload.outputs)], targets)]


def _longest_owners(terms: dict[Span, set[str]], named: frozenset[str]) -> dict[Span, set[str]]:
    """낱말마다 그 말을 쓸 수 있는 의도입니다. 질문이 부른 의도의 더 긴 말에 든 낱말은 그 의도의 것입니다.

    질문이 부르지 않은 의도는 낱말을 스스로 쓸 수는 있어도 다른 의도의 것을 가져가지 못합니다.
    """
    owners: dict[Span, set[str]] = {}
    for span, names in terms.items():
        covering = [(other.end - other.start, held) for other, held in terms.items() if other.covers(span)]
        longest = max((length for length, held in covering if held & named), default=0)
        owners[span] = {name for name in names if max(length for length, held in covering if name in held) >= longest}
    return owners


def _write_mood(question: str, match: re.Match[str], quoted: tuple[Span, ...],
                cancelled: tuple[Span, ...]) -> tuple[WriteMood, Span]:
    span = _span(match)
    if any(mark.covers(span) for mark in quoted):
        return WriteMood.QUOTED, span
    if any(mark.covers(span) for mark in cancelled):
        return WriteMood.CANCELLED, span
    head = question[max(0, span.start - 16):span.start]
    tail = question[span.end:span.end + 24]
    for pattern, mood in ((_COMPLETED, WriteMood.COMPLETED), (_NEGATED, WriteMood.NEGATED),
                          (_ABOUT, WriteMood.ABOUT_ACTION)):
        if ending := pattern.match(tail):
            return mood, Span(span.start, span.end + ending.end())
    if prefix := _PARAMETER.search(head):
        return WriteMood.PARAMETER, Span(span.start - len(prefix.group()), span.end)
    if match.group().startswith("바꿔") and (prefix := _PRESENT.search(head)):
        return WriteMood.PRESENTATION, Span(span.start - len(prefix.group()), span.end)
    if _IMPERATIVE_WORD.search(match.group()) or _IMPERATIVE_TAIL.match(tail):
        return WriteMood.IMPERATIVE, span
    return WriteMood.AMBIGUOUS, span


def _writes(question: str, matches: tuple[re.Match[str], ...], quoted: tuple[Span, ...],
            cancelled: tuple[Span, ...]) -> tuple[list[_Hit], list[_Mark]]:
    hits: list[_Hit] = []
    marks: list[_Mark] = []
    for match in matches:
        mood, scope = _write_mood(question, match, quoted, cancelled)
        hits.append(_Hit(MentionType.WRITE, _span(match), WriteTerm(mood)))
        if mood in {WriteMood.COMPLETED, WriteMood.NEGATED, WriteMood.PARAMETER, WriteMood.PRESENTATION}:
            marks.append((scope, NonRequestReason(mood.value)))
    return hits, marks


def _offset_minutes(offset: re.Match[str]) -> tuple[OffsetStatus, int | None]:
    extra_minutes, remainder = divmod(int(offset["seconds"] or "0"), 60)
    if remainder:
        return OffsetStatus.NOT_INTEGER, None
    sign = -1 if offset["direction"] == "전" else 1
    return OffsetStatus.MINUTES, (int(offset["hours"] or 0) * 60 + int(offset["minutes"] or 0) + extra_minutes) * sign


def _value_at(question: str, clause: Span, anchor: Span, outputs: tuple[_Output, ...],
              selector: Selector | None, anaphor: bool) -> _Hit | None:
    edge = ValueEdge.POINT if anaphor else ValueEdge.NONE
    start, end = anchor.start, anchor.end
    if anchor.text(question).endswith("사이"):
        edge = ValueEdge.BETWEEN
    offset = _VALUE_OFFSET.match(question, end, clause.end)
    if offset is None:
        offset = _VALUE_OFFSET_FRONT.search(question, clause.start, start)
    offset_status, minutes = OffsetStatus.NONE, None
    if offset:
        start, end = min(start, offset.start()), max(end, offset.end())
        offset_status, minutes = _offset_minutes(offset)
    starts_at_anchor = bool(offset and re.search(r"부터|(?:그|이|해당)\s*(?:뒤|이후)",
                                                question[anchor.start:offset.start("length")]))
    if suffix := _VALUE_EDGE.match(question, end, clause.end):
        edge = (ValueEdge.BETWEEN if suffix[1] == "까지" and starts_at_anchor
                else ValueEdge.FROM if suffix[1] == "부터" else ValueEdge.TO)
        end = suffix.end()
    elif offset and offset["direction"] in {"동안", "간", "구간"} and starts_at_anchor:
        # 시작값과 그 값에서 이동한 끝값을 한 구절이 함께 지정합니다.
        edge = ValueEdge.BETWEEN
    elif role := _VALUE_ROLE.match(question, end, clause.end):
        edge = ValueEdge.FROM if role[1] == "시작" else ValueEdge.TO
        end = role.end()
    if not anaphor and selector is None and offset_status == OffsetStatus.NONE and edge == ValueEdge.NONE:
        return None
    return _Hit(MentionType.VALUE, Span(start, end), ValueTerm(outputs, selector, offset_status, minutes, edge, anaphor, None))


def _instant_words(output: OutputRule) -> set[str]:
    return {word for word in _NOUN.findall(output.description) if not re.fullmatch(_TIME_NOUN, word)}


_REGARDLESS = re.compile(r"\s*(?:과|와|에|이랑|하고)?\s*(?:(?:상관|관계)\s*없|무관)")


def _selected_value_pattern(instants: dict[_Output, OutputRule]) -> re.Pattern[str]:
    words = sorted({word for output in instants.values() for word in _instant_words(output)}, key=lambda word: (-len(word), word))
    noun = "|".join(map(re.escape, words))
    topic = rf"(?:{noun})" if noun else r"(?!)"
    return re.compile(
        rf"(?:(?P<demonstrative>그)[ \t]+)?(?:맨[ \t]*)?(?:{topic}(?:의)?[ \t]+)?(?:{_SELECTOR})[ \t]*"
        rf"(?:(?:(?:{topic}(?:한|된|의)?|{_ADNOMINAL})[ \t]+){{0,3}}(?:{_TIME_NOUN})"
        rf"|{topic}(?:한|된)(?=[ \t])|{topic}(?=[ \t.,?!]|[이가은는와과랑의를을도만]|$))",
        re.I,
    )


def _values(question: str, clause: Span, registered: list[_Hit], instants: dict[_Output, OutputRule],
            selected_value: re.Pattern[str], named: frozenset[str]) -> list[_Hit]:
    terms = [(item.span, item.payload.outputs) for item in registered if isinstance(item.payload, OutputTerm)]
    # 질문이 부른 의도의 산출물을 말한 자리에서는 부르지 않은 의도의 시각을 고르지 않습니다.
    claimed = [span for span, outputs in terms if any(name in named for name, _ in outputs)]
    # "에러 시각"처럼 더 길게 부른 말은 그 안의 "시각"만 가진 의도에 뺏기지 않습니다.
    instant_terms = [(span, tuple(pair for pair in outputs if pair in instants and (
        pair[0] in named or not any(span.overlaps(other) and not (span.covers(other) and span != other) for other in claimed)))) for span, outputs in terms]
    instant_terms = [(span, outputs) for span, outputs in instant_terms if outputs]
    local = {name for item in registered if isinstance(item.payload, IntentTerm) for name in item.payload.intents}
    hits: list[_Hit] = []
    anchors: list[Span] = []
    for match in selected_value.finditer(question, clause.start, clause.end):
        anchor = _span(match)
        if _REGARDLESS.match(question, anchor.end, clause.end):
            continue
        selector = next(kind for kind, _ in _SELECTORS if match[kind.name] is not None)
        eligible = {pair for pair, output in instants.items() if selector.value in output.selectors}
        direct = {pair for span, names in instant_terms if span.overlaps(anchor) for pair in names} & eligible
        words = {word.casefold() for word in _NOUN.findall(match.group())}
        worded = {pair for pair in eligible if any(
            word.casefold() + ending in words for word in _instant_words(instants[pair]) for ending in ("", "의", "한", "된")
        )}

        def chosen(called: set[str] | frozenset[str]) -> tuple[_Output, ...]:
            # 부른 의도끼리는 더 맞는 시각을 고르고, 부르지 않은 의도는 저마다 자기 시각에서 고릅니다.
            groups = [{pair for pair in eligible if pair[0] in called},
                      *({pair for pair in eligible if pair[0] == name} for name in {name for name, _ in eligible} - named)]
            return tuple(sorted(pair for group in groups for pair in (direct & worded & group or worded & group or direct & group or group)))

        outputs = chosen(local & {name for name, _ in eligible} or named)
        anaphor = bool(match["demonstrative"])
        if outputs or anaphor:
            hit = _value_at(question, clause, anchor, outputs, selector, anaphor)
            if hit and isinstance(hit.payload, ValueTerm) and hit.payload.edge != ValueEdge.NONE:
                # "첫 시각부터 DLQ를"의 시각은 이 절이 부른 조회가 아니라 앞 조회의 것일 수 있습니다.
                hit = replace(hit, payload=replace(hit.payload, outputs=chosen(named)))
            if hit:
                hits.append(hit)
                anchors.append(anchor)
    for match in _ANAPHOR_VALUE.finditer(question, clause.start, clause.end):
        anchor = _span(match)
        if not any(span.overlaps(anchor) for span in anchors):
            hit = _value_at(question, clause, anchor, (), None, True)
            if hit:
                hits.append(hit)
                anchors.append(anchor)
    for anchor, outputs in instant_terms:
        if not any(span.overlaps(anchor) for span in anchors):
            selector = None
            if prefix := _VALUE_SELECTOR_PRE.search(question, clause.start, anchor.start):
                selector = next(kind for kind, _ in _SELECTORS if prefix[kind.name] is not None)
                outputs = tuple(pair for pair in outputs if selector.value in instants[pair].selectors)
                if not outputs:
                    continue
                anchor = Span(prefix.start(), anchor.end)
            hit = _value_at(question, clause, anchor, outputs, selector, False)
            if hit:
                hits.append(hit)
    producers = [item for item in hits if isinstance(item.payload, ValueTerm)
                 and item.payload.selector is not None and not item.payload.anaphor and item.payload.edge == ValueEdge.NONE]
    for producer in producers:
        following = _FOLLOWING_DURATION.match(question, producer.span.end, clause.end)
        if following and (offset := _VALUE_OFFSET.match(question, following.end(), clause.end)):
            if offset["direction"] in {"간", "구간", "동안"}:
                status, minutes = _offset_minutes(offset)
                hits.append(_Hit(MentionType.VALUE, Span(following.start("anchor"), offset.end()),
                                 ValueTerm((), None, status, minutes, ValueEdge.BETWEEN, True, None)))
    for match in _OFFSET_DEMONSTRATIVE.finditer(question, clause.start, clause.end):
        if any(item.span.end <= match.start() for item in producers):
            hit = _value_at(question, clause, _span(match), (), None, True)
            if hit and isinstance(hit.payload, ValueTerm) and hit.payload.edge in {ValueEdge.FROM, ValueEdge.TO}:
                hits.append(hit)
    for range_match in _IMPLICIT_SHIFT.finditer(question, clause.start, clause.end):
        if any(item.span.end <= range_match.start() for item in producers):
            for group, edge, sign in (("left", ValueEdge.FROM, -1), ("right", ValueEdge.TO, 1)):
                hits.append(_Hit(MentionType.VALUE, Span(*range_match.span(group)), ValueTerm(
                    (), None, OffsetStatus.MINUTES, sign * int(range_match[f"{group}_minutes"]), edge, True, None,
                )))
    for first, last in zip(producers, producers[1:]):
        if (isinstance(first.payload, ValueTerm) and isinstance(last.payload, ValueTerm)
                and (first.payload.selector, last.payload.selector) == (Selector.EARLIEST, Selector.LATEST)
                and _COORDINATE.fullmatch(question[first.span.end:last.span.start])
                and (suffix := _BETWEEN_SUFFIX.match(question, last.span.end, clause.end))):
            hits.append(_Hit(MentionType.VALUE, Span(*suffix.span("cue")),
                             ValueTerm((), None, OffsetStatus.NONE, None, ValueEdge.BETWEEN, True, None)))
    return hits


def _local_window_mentions(question: str, hits: list[_Hit]) -> tuple[list[_Hit], dict[Span, Span]]:
    windows = [item for item in hits if isinstance(item.payload, PeriodTerm) and item.payload.kind == PeriodKind.EXPLICIT
               and item.payload.edge == PeriodEdge.WINDOW and item.payload.status == ParseStatus.VALUE]
    replacements: dict[Span, _Hit] = {}
    links: dict[Span, Span] = {}
    quoted = [_span(match) for match in _QUOTE_PAIR.finditer(question)]
    for match in _LOCAL_WINDOW_POINTER.finditer(question):
        span = _span(match)
        if any(item.overlaps(span) for item in quoted):
            continue
        if match.group() == "그때" and question[span.end:].startswith("의"):
            continue
        preceding = [item for item in windows if item.span.end <= span.start
                     and (not _WINDOW_SCOPE_END.search(question, item.span.end, span.start)
                          or _WINDOW_CORRECTION.fullmatch(question[item.span.end:span.start]))]
        if len(preceding) != 1:
            continue
        base, = preceding
        if any(isinstance(item.payload, ValueTerm) and base.span.end <= item.span.start < span.start
               and (item.payload.selector is not None or item.payload.edge != ValueEdge.POINT)
               for item in hits):
            continue
        links[span] = base.span
        replacements[span] = _Hit(MentionType.PERIOD, span, base.payload)
    return ([*(item for item in hits if item.span not in replacements or item.type not in {MentionType.PERIOD, MentionType.VALUE}),
             *replacements.values()], links)


def _role_distance(role: Span, operation: Span) -> tuple[int, Span]:
    return max(operation.start - role.end, role.start - operation.end, 0), role


def _operations(question: str, clause: Span, registered: list[_Hit], targets: list[_Hit],
                registration: WorkflowRegistration, periods: tuple[Span, ...]) -> list[_Hit]:
    markers = [_span(match) for match in _ROLE.finditer(question, clause.start, clause.end)]
    hits: list[_Hit] = []
    for kind, pattern in _OPERATIONS:
        for match in pattern.finditer(question, clause.start, clause.end):
            span = _span(match)
            marker = min(markers, key=lambda role: _role_distance(role, span), default=None)
            hits.append(_Hit(MentionType.OPERATION, span, OperationTerm(kind, marker)))
    local_targets = {item.payload.value for item in targets if clause.covers(item.span)
                     and isinstance(item.payload, TargetTerm) and item.payload.value is not None}
    comparable = any(OperationKind.COMPARE in registration.intents[name].operations
                     for item in registered if isinstance(item.payload, IntentTerm) for name in item.payload.intents)
    comparable = comparable or any(
        _display_pattern(label).search(question, clause.start, clause.end)
        for rule in registration.intents.values() if OperationKind.COMPARE in rule.operations
        for output in rule.outputs.values() for label in output.display_values.values()
    )
    if not hits and len(local_targets) > 1 and comparable:
        if match := _CHOOSE_OPERAND.search(question, clause.start, clause.end):
            hits.append(_Hit(MentionType.OPERATION, _span(match), OperationTerm(OperationKind.COMPARE, None)))
    if not hits and (match := _SIDE_BY_SIDE.search(question, clause.start, clause.end)):
        comparable_outputs = [pair for hit in registered if isinstance(hit.payload, OutputTerm)
                              and hit.payload.state == OutputState.POSITIVE and hit.span.end <= match.start()
                              for pair in hit.payload.outputs
                              if OperationKind.COMPARE in registration.intents[pair[0]].operations]
        shared_output = len(comparable_outputs) > len(set(comparable_outputs))
        multiple_periods = sum(clause.covers(period) and period.end <= match.start() for period in periods) > 1
        if comparable and len(local_targets) > 1 or (comparable or shared_output) and multiple_periods:
            hits.append(_Hit(MentionType.OPERATION, _span(match), OperationTerm(OperationKind.COMPARE, None)))
    return hits


def _display_pattern(label: str) -> re.Pattern[str]:
    literal = r"\s*".join(map(re.escape, label.split()))
    syllable = ord(label[-1]) - ord("가") if label else -1
    if not 0 <= syllable < 11172 or syllable % 28 != 16:
        return re.compile(literal, re.I)

    # 명사형의 받침 ㅁ에서 관형형 ㄴ과 연결형 어/아를 복원합니다.
    head, _, word = label.rpartition(" ")
    base = word[:-1]
    open_syllable = ord(label[-1]) - 16
    stem = chr(open_syllable)
    vowel = (syllable // 28) % 21
    contractions = {11: 10, 20: 6}  # ㅚ → ㅙ, ㅣ → ㅕ
    adnominal = base + chr(open_syllable + 4)
    connective = base + stem + ("아" if vowel in (0, 8) else "어")
    forms = [adnominal, connective]
    if vowel in contractions:
        forms.append(base + chr(open_syllable + 28 * (contractions[vowel] - vowel)))
    if not head and base:
        # 붙여 쓴 명사와 보조 용언은 분리형도 허용합니다.
        head = base
        forms = [form[len(head):] for form in forms]
    subject = r"\s+".join(map(re.escape, head.split()))
    subject = rf"{subject}(?:[이가은는])?\s*" if subject else ""
    attributive, *connectives = map(re.escape, forms)
    verbal = "|".join(connectives)
    return re.compile(rf"(?:{literal})|{subject}(?:(?:{verbal})\s*있|"
                      rf"{attributive}(?=\s*(?:있|상태|것으로|(?:이)?라면|다면|면|$)))", re.I)


def _instant_subject(question: str, clause: Span, end: int, registered: list[_Hit],
                     instants: dict[_Output, OutputRule]) -> Span | None:
    names = {intent for intent, _ in instants}
    starts = [item.span.start for item in registered if isinstance(item.payload, IntentTerm)
              and names.intersection(item.payload.intents) and item.span.end <= end
              and _EXISTENCE_GAP.fullmatch(question[item.span.end:end])]
    words = {word.casefold() for output in instants.values() for word in _instant_words(output)}
    if noun := re.search(r"[가-힣A-Za-z][가-힣A-Za-z0-9_-]*\s*$", question[clause.start:end]):
        if any(re.fullmatch(re.escape(word) + _POSTPOSITION, noun.group().strip(), re.I) for word in words):
            starts.append(clause.start + noun.start())
    return Span(min(starts), end) if starts else None


_COLUMN_KINDS = frozenset({"상태", "결과", "여부", "수준", "유형", "종류", "방식", "모드", "마지막", "관측", "정의", "희망", "설비별"})


def _grouped(rule: IntentRule, output: OutputRule) -> bool:
    """설비 현황의 "가동 10대"처럼 여러 대상을 묶은 값인지입니다. 한 설비나 한 배포의 조건이 될 수 없습니다."""
    group = (output.path or "").rpartition(".")[0]
    return rule.mixed_rows and bool(group) and any(other.kind == "strings" and (other.path or "").rpartition(".")[0] == group for other in rule.outputs.values())


def _owner_rank(output: OutputRule, label: str, subject: str, said: str) -> int:
    """값을 말한 조건이 이 칸의 것이라고 볼 근거입니다. 칸을 그대로 부르면 2, 칸이 말하는 것을 부르거나 값이 칸 이름을 품으면 1, 없으면 0입니다.

    "배선 꺾임"을 "배선이 꺾여 있으면"처럼 값의 앞말을 주어로 말한 것도 1입니다.
    """
    if re.search(r"\s*".join(map(re.escape, output.description.split())) + _POSTPOSITION + r"(?![가-힣])", subject):
        return 2
    words = [word for word in output.description.split() if len(word) > 1 and word not in _COLUMN_KINDS]
    if any(re.search(rf"(?<![가-힣]){re.escape(word)}{_POSTPOSITION}(?![가-힣])", subject) for word in words):
        return 1
    head = label.rpartition(" ")[0] or label[:-1]
    return int(any(label.startswith(word) and label != word for word in words) or len(head) > 1 and re.match(rf"{re.escape(head)}[이가은는]", said) is not None)


def _value_predicates(question: str, clause: Span, condition: re.Match[str], registration: WorkflowRegistration, named: frozenset[str]
                      ) -> list[tuple[Span, _Output, str]]:
    """조건절이 말한 등록 값입니다.

    질문이 부른 의도의 값을 먼저 찾습니다. 없으면 "배포가 아직 대기 중이면"이나 "연결됨으로 확인되면"처럼 어느 칸의 값인지 정해지는 것만 읽고,
    정해지지 않으면 어느 조회의 조건으로도 보지 않습니다.
    """
    found: dict[tuple[Span, str], list[tuple[int, _Output, str]]] = defaultdict(list)
    ranked: dict[int, list[tuple[Span, _Output, str]]] = defaultdict(list)
    for name, rule in registration.intents.items():
        rows = {output.description.removesuffix(" 건수") for output in rule.outputs.values() if output.description.endswith(" 건수")}
        for output_name, output in rule.outputs.items():
            if _grouped(rule, output):
                continue
            # 표기가 같은 원래 값은 하나로 봅니다. 앞 조회의 값과는 표기로 견줍니다.
            labels = {label: value for value, label in reversed(output.display_values.items())}
            spoken = [(match, label, value) for label, value in labels.items() for match in _display_pattern(label).finditer(question, clause.start, condition.end())]
            if name not in named:
                spoken += [(match, "", value) for value, patterns in output.value_aliases.items() if isinstance(value, str) for pattern in patterns if "{target}" not in pattern
                           for match in re.compile(pattern, re.IGNORECASE).finditer(question, clause.start, condition.end())]
            for match, label, value in spoken:
                rank = _owner_rank(output, label, question[clause.start:match.start()], match[0])
                predicate = (Span(match.start(), condition.end()), (name, output_name), value)
                if name in named:
                    if label not in rows or rank == 2:  # "오류가 나면"의 오류는 오류 수준이 아니라 기록 자체입니다
                        found[predicate[0], name].append((rank, *predicate[1:]))
                elif rank and _VALUE_CONDITION.fullmatch(question[match.end():condition.start()]):
                    ranked[rank].append(predicate)
    if found:
        # 한 기능의 여러 칸이 같은 말을 값으로 쓰면 앞에서 부른 칸의 것입니다. "배포가 실패이면"은 배포 상태이지 설비별 결과가 아닙니다.
        return [(span, output, value) for (span, _), held in found.items() for rank, output, value in held if rank == max(item[0] for item in held)]
    if not ranked:
        return []
    best = ranked[max(ranked)]
    return best if len({name for _, (name, _), _ in best}) == 1 else []


def _conditions(question: str, clause: Span, registration: WorkflowRegistration, named: frozenset[str], registered: list[_Hit],
                instants: dict[_Output, OutputRule]) -> tuple[list[_Hit], list[_Mark]]:
    hits: list[_Hit] = []
    marks: list[_Mark] = []
    for condition in _CONDITION.finditer(question, clause.start, clause.end):
        if _CONCESSIVE.fullmatch(condition.group()):
            continue
        predicates = _value_predicates(question, clause, condition, registration, named)
        if predicates:
            hits.extend(_Hit(MentionType.CONDITION, span, ConditionTerm(False, output, value))
                        for span, output, value in predicates)
            continue

        following = question[condition.end():].split(".", 1)[0]
        if (_RESULT_ABSENCE.search(question[clause.start:condition.end()]) and _ANSWER_MODE.search(following)
                or _RESULT_THRESHOLD.search(condition.group()) and _ANSWER_CONTINUATION.search(following)
                or _ANSWER_CONTINUATION.match(following.lstrip()) and following.lstrip().startswith("그대로")
                or _EXPLANATORY_ANSWER.search(following)):
            continue

        existence = _SELF.search(condition.group())
        if existence:
            start = condition.start() + existence.start()
            candidates = [item for item in registered if isinstance(item.payload, OutputTerm)
                          and item.span.end <= start and _EXISTENCE_GAP.fullmatch(question[item.span.end:start])]
            if candidates:
                term = min(candidates, key=lambda item: (start - item.span.end, item.span.start))
                assert isinstance(term.payload, OutputTerm)
                span = Span(term.span.start, condition.end())
                outputs = tuple(output for output in term.payload.outputs if output[0] in named) or term.payload.outputs
                hits.append(_Hit(MentionType.CONDITION, span, ConditionTerm(True, outputs[0] if len(outputs) == 1 else None, None)))
                marks.append((span, NonRequestReason.SELF_CONDITION))
                continue
            if subject := _instant_subject(question, clause, start, registered, instants):
                span = Span(subject.start, condition.end())
                hits.append(_Hit(MentionType.CONDITION, span, ConditionTerm(True, None, None)))
                marks.append((span, NonRequestReason.SELF_CONDITION))
                continue
        hits.append(_Hit(MentionType.CONDITION, _span(condition), ConditionTerm(False, None, None)))
    # 등록된 술어는 문법상 조건 어미가 없어도 정확한 산출물과 비교값을 갖습니다.
    owners = {name for item in registered if isinstance(item.payload, IntentTerm) for name in item.payload.intents}
    for name in sorted(owners):
        for rule in registration.intents[name].conditions:
            for span in _matches(rule.matches, question, clause):
                term = ConditionTerm(False, (rule.intent, rule.output), rule.equals)
                if any(item.span.overlaps(span) and item.payload == term for item in hits):
                    continue
                hits = [item for item in hits if not (span.covers(item.span) and item.payload == ConditionTerm(False, None, None))]
                hits.append(_Hit(MentionType.CONDITION, span, term))
    return hits, marks


def _references(question: str, clause: Span) -> tuple[list[_Hit], list[_Mark]]:
    hits: list[_Hit] = []
    marks: list[_Mark] = []
    left, right = clause.start, clause.end
    skips = tuple(_SKIP.finditer(question, left, right))
    topic_start = left
    for match in _ANSWER.finditer(question, left, right):
        ordinal = _number(match["ordinal"] or match["alternate"])
        if after := _ANSWER_GROUP.match(question, match.end(), right):
            topic_start = after.end()
        else:
            hits.append(_Hit(MentionType.REFERENCE, _span(match), ReferenceTerm(ReferenceKind.ANSWER, ordinal, None)))
    for match in (*_ANSWER_TOPIC.finditer(question, topic_start, right), *_RECEIVED_ANSWER.finditer(question, left, right)):
        topic = Span(*match.span("topic"))
        hits.append(_Hit(MentionType.REFERENCE, _span(match), ReferenceTerm(ReferenceKind.ANSWER, None, topic)))
        marks.append((topic, NonRequestReason.SELECTOR))

    if not hits:
        ordinal_matches = tuple(_RESUME_ORDINAL.finditer(question, left, right))
        edits = tuple(match for match in _EDIT_RESUME.finditer(question, left, right)
                      if _SLOT_EDIT.search(question, match.end(), right)
                      or _SLOT_COMMITMENT.search(question, match.end(), right))
        for match in (*ordinal_matches, *edits, *_RESUME.finditer(question, left, right)):
            if skips and match.end() <= skips[-1].end():
                continue
            if match.re is _RESUME and any(_span(item).covers(_span(match)) for item in ordinal_matches):
                continue
            ordinal = _number(match["ordinal"] or match["alternate"])
            topic_group = next((group for group in ("topic", "earlier") if match.groupdict().get(group)), None)
            topic = Span(*match.span(topic_group)) if topic_group else None
            hits.append(_Hit(MentionType.REFERENCE, _span(match), ReferenceTerm(ReferenceKind.RESUME, ordinal, topic)))
    cancelled_start = left
    for skip in skips:
        hits.append(_Hit(MentionType.REFERENCE, _span(skip), ReferenceTerm(ReferenceKind.SKIP_RESUME, None, None)))
        marks.append((Span(cancelled_start, skip.end()), NonRequestReason.CANCELLED))
        cancelled_start = skip.end()
    return hits, marks


def _clause_hits(question: str, clause: Clause, writes: list[_Hit], registered: list[_Hit]) -> list[_Hit]:
    left, right = clause.span.start, clause.span.end
    return [
        *(_Hit(MentionType.DISTRIBUTIVE, _span(match), DistributiveTerm(kind))
          for kind, pattern in _DISTRIBUTIVES for match in pattern.finditer(question, left, right)),
        *(_Hit(MentionType.DOC, _span(match), DocTerm(kind))
          for kind, pattern in _DOC_MARKERS for match in pattern.finditer(question, left, right)),
        *_formats(question, clause, writes, registered),
    ]


def _formats(question: str, clause: Clause, writes: list[_Hit], registered: list[_Hit]) -> list[_Hit]:
    if clause.mood != ClauseMood.REQUEST:
        return []
    left, right = clause.span.start, clause.span.end
    hits: list[_Hit] = []
    for kind, pattern in _FORMAT_MARKERS:
        for match in pattern.finditer(question, left, right):
            span = _span(match)
            if kind == FormatKind.BRIEF and (lines := _EXACT_LINES.fullmatch(match.group())):
                intents = {name for hit in registered if hit.span.end <= span.start and isinstance(hit.payload, IntentTerm)
                           for name in hit.payload.intents}
                if len(intents) > 1 and _number(lines["count"]) == len(intents):
                    continue
            if (_EDITED_SETTING.search(question, left, span.start)
                    or kind == FormatKind.LIST and re.search(r"(?:빈|비어\s+있는)\s+$", question[left:span.start])
                    or match.group() == "값만" and question[left:span.start].strip()
                    or kind == FormatKind.RESTYLE and any(item.span.covers(span) for item in hits)):
                continue
            if (_BRIEF_ADVERB.fullmatch(match.group()) and not _RESPONSE_OBJECT.search(question, left, span.start)
                    and any(span.end <= item.span.start and clause.span.covers(item.span)
                            and isinstance(item.payload, WriteTerm)
                            and item.payload.mood in {WriteMood.IMPERATIVE, WriteMood.AMBIGUOUS} for item in writes)):
                continue
            if (_FORMAT_TAIL.match(question, span.end, right) or match.group().isascii()
                    or _request_ending(match.group()) or _answer_format_request(question, clause)):
                hits.append(_Hit(MentionType.FORMAT, span, FormatTerm(kind)))
    for match in _DOCUMENT_PURPOSE.finditer(question, left, right):
        if _FORMAT_TAIL.match(question, match.end(), right):
            hits.append(_Hit(MentionType.FORMAT, _span(match), FormatTerm(FormatKind.RESTYLE)))
    return hits


def _target_modifier(question: str, value: Mention, targets: tuple[Mention, ...]) -> str | None:
    matching = [item for item in targets if item.clause == value.clause and item.span.end <= value.span.start
                and re.fullmatch(r"\s*의\s*", question[item.span.end:value.span.start])]
    return matching[0].id if len({_said(item) for item in matching}) == 1 else None


def _said(mention: Mention) -> tuple[str, str | None]:
    """한 자리의 같은 이름을 유형마다 읽었어도 같은 대상입니다."""
    term = mention.payload
    assert isinstance(term, TargetTerm)
    return called_as(term.target_type), term.value


def _bind_mentions(question: str, hits: list[_Hit], clauses: tuple[Clause, ...],
                   period_links: dict[Span, Span]) -> tuple[Mention, ...]:
    ordered = sorted(dict.fromkeys(hits), key=lambda item: (item.span, item.type))
    mentions = tuple(Mention(f"m{index}", item.type, item.span,
                             next(clause.id for clause in clauses if clause.span.covers(item.span)), item.payload)
                     for index, item in enumerate(ordered, 1))
    period_ids = {item.span: item.id for item in mentions if item.type == MentionType.PERIOD}
    targets = tuple(item for item in mentions if item.type == MentionType.TARGET)
    bound: list[Mention] = []
    for item in mentions:
        payload = item.payload
        if isinstance(payload, PeriodTerm) and item.span in period_links:
            item = replace(item, payload=replace(payload, relative_to=period_ids[period_links[item.span]]))
        if isinstance(payload, ValueTerm):
            item = replace(item, payload=replace(payload, target_modifier=_target_modifier(question, item, targets)))
        bound.append(item)
    return tuple(bound)


def analyze_text(question: str, registration: WorkflowRegistration, zone: ZoneInfo | timezone,
                 reference: datetime) -> TextAnalysis:
    """마스킹한 현재 질문에서 절, 모든 유형의 언급, 문법상 확실한 비요청 기록을 결정적으로 만듭니다."""
    quoted, commands = _quoted(question)
    targets = _targets(question, registration, commands)
    names = tuple(item.span for item in targets
                  if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT)
    # 이름에 든 글자를 기간으로 읽지 않습니다.
    periods = find_periods(_mask(question, names, "x"), zone, reference)
    quoted_identifiers = {Span(span.start - 1, span.end + 1) for span in names if 0 < span.start and span.end < len(question)}
    quoted = tuple(span for span in quoted if span not in quoted_identifiers)
    write_matches = tuple(_WRITE.finditer(question))
    clauses = _clauses(question, (*quoted, *(period.span for period in periods), *(item.span for item in targets),
                                  *(_span(match) for match in write_matches)), registration)
    clauses = _nominal_requests(question, clauses, registration, targets)
    clauses = tuple(replace(clause, mood=ClauseMood.REQUEST)
                    if clause.mood == ClauseMood.BACKGROUND and _answer_format_request(question, clause)
                    else clause for clause in clauses)
    cancelled = _cancelled(question, clauses, quoted, targets)
    semantic = _mask(question, tuple(
        _span(match) for match in _IDENTIFIER_WORD.finditer(question) if not _is_term(question, _span(match), registration)), " ")
    excluded = tuple(_span(match) for match in _EXCLUDED.finditer(question))
    instants = {(name, output_name): output for name, rule in registration.intents.items()
                for output_name, output in rule.outputs.items() if output.kind == "instant" and output.selectors}
    selected_value = _selected_value_pattern(instants)
    named = _named_intents(question, semantic, clauses, registration)

    writes, write_marks = _writes(question, write_matches, quoted, cancelled)
    hits = [*targets, *writes]
    marks: list[_Mark] = [*write_marks, *((span, NonRequestReason.QUOTED) for span in quoted),
                         *((span, NonRequestReason.CANCELLED) for span in cancelled)]
    period_links = {period.span: periods[period.relative_to].span for period in periods if period.relative_to is not None}
    hits.extend(_Hit(MentionType.PERIOD, period.span,
                     PeriodTerm(period.kind, period.edge, period.status, period.start, period.end, None)) for period in periods)
    for clause in clauses:
        concessions = tuple(_span(match) for match in _CONCESSIVE.finditer(question, clause.span.start, clause.span.end))
        registered = _registered_mentions(question, semantic, registration, clause, named, excluded, concessions, targets)
        conditions, condition_marks = _conditions(question, clause.span, registration, named, registered, instants)
        references, reference_marks = _references(question, clause.span)
        hits.extend((*registered, *conditions, *references, *_values(question, clause.span, registered, instants, selected_value, named),
                     *_operations(question, clause.span, registered, targets, registration,
                                  tuple(period.span for period in periods if period.edge == PeriodEdge.WINDOW)),
                     *_clause_hits(question, clause, writes, registered)))
        marks.extend((*condition_marks, *reference_marks))
        marks.extend((span, NonRequestReason.CONCESSIVE) for span in concessions)
        # 제외 표현은 앞쪽의 일치한 산출물과 나머지 요청을 구분합니다.
        marks.extend((item.span, NonRequestReason.EXCLUDED) for item in registered
                     if isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.EXCLUDED)
        if clause.mood == ClauseMood.BACKGROUND:
            marks.append((clause.span, NonRequestReason.BACKGROUND))

    hits, window_links = _local_window_mentions(question, hits)
    mentions = _bind_mentions(question, hits, clauses, period_links | window_links)
    non_requests = tuple(NonRequest(span, reason, clause.id,
                                    tuple(item.id for item in mentions if item.clause == clause.id and span.covers(item.span)))
                         for span, reason in sorted(set(marks)) for clause in clauses if clause.span.overlaps(span))
    return TextAnalysis(question, clauses, mentions, non_requests)
