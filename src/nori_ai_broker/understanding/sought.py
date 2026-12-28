"""질문이 말한, 로그에서 찾을 낱말과 읽을 코드 파일입니다.

분류가 끝난 뒤 원문에서 말의 꼴로 읽으므로 모델에 보내는 글과 기능 목록은 바뀌지 않습니다. 낱말은 질문에 적힌 글자 그대로입니다.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from ..registration import IntentRule, WorkflowRegistration
from .types import FileText, SearchText, Word, distinct_words


MAX_WORDS = 3  # 낱말 검색 도구가 한 번에 받는 낱말 수
WORD_LENGTH = range(2, 65)
AROUND = 20  # "100줄 근처"의 앞뒤로 읽는 줄 수
ENDING = 40  # "끝부분"처럼 줄 수를 말하지 않았을 때 끝에서 읽는 줄 수
FILE_LENGTH = 256
LAST_LINE = 2**31 - 1  # "100줄부터 끝까지"처럼 끝 줄을 모를 때 보내는 수


def sendable(words: Collection[str]) -> bool:
    """낱말 검색 도구가 받는 형식인지입니다."""
    return 0 < len(words) <= MAX_WORDS and all(
        len(word) in WORD_LENGTH and word == word.strip() and not any(unicodedata.category(char) == "Cc" for char in word) for word in words)


# 찾을 낱말

_QUOTED = r"“[^”\n]+”|\"[^\"\n]+\"|‘[^’\n]+’|'[^'\n]+'|`[^`\n]+`|「[^」\n]+」|『[^』\n]+』"
_TOKEN = r"[A-Za-z0-9_$][A-Za-z0-9_$.:/@#%+=-]*(?<![.:/@#%+=-])"
_ITEM = rf"(?P<item>{_QUOTED}|(?<![A-Za-z0-9_$.:/@#%+=-]){_TOKEN}(?: {_TOKEN})*|(?<![가-힣A-Za-z0-9])[가-힣]{{2,20}}?)"
_NAMED = r"(?P<named>\s*(?:이?라는|이?란)?\s*(?:문구|단어|낱말|말|글자|문자열|키워드|텍스트)(?![가-힣]*(?:고|씀)))?"
_QUANTITY = r"(?P<quantity>(?:\s*(?:둘|셋|두|세|개|중에서|중에|중|가운데|어느|적어도|최소|하나|한|것|다|모두|전부|동시에|함께|같이|이?라도|아무거나))*)"
_HOLD = r"(?:들어가|들어\s*있|포함되|포함하|있|나오|찍히|적혀\s*있|찍혀\s*있)"
_JOIN = re.compile(rf"{_ITEM}{_NAMED}(?P<join>(?:\s*(?:,|및|그리고|또는|혹은|아니면|\bor\b|\band\b)\s*|(?:와|과|하고|이랑|랑|이나|나)\s+"
                   rf"|(?:이|가|도|은|는)?\s*{_HOLD}(?:고|으?면서|으?며|거나)\s+)+)$", re.IGNORECASE)
_EITHER = re.compile(r"이나|나\s|또는|혹은|아니면|\bor\b|거나", re.IGNORECASE)
_ALL = re.compile(r"다|모두|전부|동시에|함께|같이")
_ONE = re.compile(r"하나|라도|어느|아무거나")
_RECORD = r"(?:로그|줄|(?<!실)행(?![가-힣]{2})|라인|기록|메시지|내역|항목|통신|오류|에러|경고|부분|곳(?![가-힣]{2}))"
_OBJECT = rf"\s+(?:[^\s.?!]+\s+){{0,4}}?(?:[^\s.?!]*?{_RECORD}|(?:것|거|건|게)(?![가-힣]{{2}}))(?:들)?(?P<out>(?:은|는|을|를|만)?\s*(?:빼|뺀|제외|말고))?"
_LOG_BEFORE = re.compile(r"(?:로그|기록|통신)(?:들)?\s*(?:에서|에도|에|중에서|중에|중|가운데서|가운데|안에서|안에)\s[^.?!\n]*$")


@dataclass(frozen=True)
class _Cue:
    """낱말 바로 뒤에 오는 말의 꼴입니다."""

    pattern: re.Pattern[str]
    joints: str  # 낱말과 이 말 사이의 조사
    bare: bool = True  # 따옴표나 "라는 문구"가 없는 영문·숫자도 낱말인지
    korean: bool = False  # 따옴표나 "라는 문구"가 없는 한글도 낱말인지
    after_log: bool = False  # 그대로 적은 낱말이면 앞에 "로그에서"가 있어야 하는지
    without: bool = False
    stated: bool = True  # 글자를 찾으라는 말인지. "X 관련 로그"의 X는 이름일 수 있습니다
    logs_only: bool = False  # 낱말 검색이 있는 자료에서만 읽는지
    beside: bool = False  # "REDIS 로그"처럼 기록을 가리키는 말 바로 앞에 놓인 이름인지
    holds: bool = False  # "S6F11이 있는 통신"처럼 칸의 값을 부른 말일 수도 있는지. 낱말 검색이 없는 자료에서는 본문을 말했을 때만 읽습니다


def _cue(pattern: str, joints: str, **options: bool) -> _Cue:
    return _Cue(re.compile(pattern, re.IGNORECASE), joints, **options)


_SUBJECT = r"(?:이|가|을|를|은|는|도)?"
_KIND = r"(?:서버|서비스|최근|마지막|오류|에러|경고|예외|(?<![A-Za-z0-9_])(?:error|warn(?:ing)?|exception)s?(?![A-Za-z0-9_]))"
_CUES = (
    _cue(rf"(?:들어\s*(?:간|갔던|있는(?!지)|있던|가\s*있는(?!지))|포함(?:된|되는(?!지)|되어\s*있는(?!지)|돼\s*있는(?!지)|한|하는(?!지)|하고\s*있는)?(?=\s)|담긴"
         rf"|적힌|찍힌|쓰인|(?:적혀|찍혀|쓰여)\s*있는(?!지)|등장하는(?!지)|언급(?:된|하는|되는)){_OBJECT}", _SUBJECT, korean=True),
    _cue(r"(?:들어가|포함되|포함하)(?:고|면서|며)(?!\s*있)", _SUBJECT, korean=True),
    _cue(rf"(?:있는(?!지)|나오는(?!지)|나온|남은|남아\s*있는(?!지)|보이는(?!지)|뜬|뜨는(?!지)|난|나는|걸린|걸리는(?!지)|매칭되는|일치하는){_OBJECT}", _SUBJECT, holds=True),
    _cue(rf"(?:안\s*(?:들어간|나오는|나온)|(?:들어가|들어\s*있|나오|포함되|포함하)지\s*않(?:은|는)|없는(?!지)){_OBJECT}", _SUBJECT, korean=True, without=True),
    _cue(r"(?:빼고|뺀|빼\s*(?:줘|주)|제외(?:하고|한|해)|말고)", r"(?:은|는|을|를)?", without=True, logs_only=True),
    _cue(r"(?:몇\s*(?:번|건|줄|개)(?:이나)?\s*)?(?:들어\s*(?:있|갔)|포함(?:되|돼|됐)|(?:나온|뜬|난|찍힌|남은)\s*적|있(?:는지|었|어|나|니|습|을까|던가)|나(?:오는지|오나|왔|와)|찍(?:혔|혀|히)|남(?:았|아)|보이(?:는지|나|니)|떴|걸렸|등장)",
         r"(?:이|가|은|는|도)?", after_log=True, holds=True),
    _cue(r"(?:(?:서버\s*)?로그(?:를|에서|만)?\s*)?(?:(?:모두|전부|한번|좀|다)\s*)?검색", r"(?:으로|로)", korean=True),
    _cue(r"(?:(?:서버\s*)?로그(?:를|에서|만)?\s*)?(?:(?:모두|전부|한번|좀|다)\s*)?(?:찾|grep|걸러|거르|필터)", r"(?:으로|로)"),
    _cue(r"(?:(?:서버\s*)?로그(?:에서|만)?\s*)?(?:(?:모두|전부|한번|좀|다)\s*)?(?:검색|찾|grep|걸러|거르|추려|골라|뽑|필터|보여|알려)", r"(?:을|를|만|도)?", after_log=True),
    _cue(r"(?:관련(?:된|한|있는|해서|하여)?|대한|관한)\s+(?:[^\s.?!]+\s+){0,3}?(?:[^\s.?!]*?(?:로그|줄|오류|에러|경고|기록|메시지|내용|부분)|(?:것|거|건|게)(?![가-힣]{2}))", r"(?:와|과|이랑|랑|에|하고)?",
         korean=True, stated=False, logs_only=True),
    _cue(rf"(?:이?라는|이?라고\s*(?:적힌|찍힌|쓰인|나온|나오는|남은|뜬|뜨는|된|하는|(?:적혀|찍혀|쓰여)\s*있는(?!지)))\s+(?:[^\s.?!]+\s+){{0,2}}?[^\s.?!]*?(?:{_RECORD}|내용)", "", korean=True),
    _cue(rf"(?:{_KIND}(?:\s*(?:와|과|및|이나|나|[·,/])\s*|\s*))*(?:(?<!카탈)(?<!블)로그(?!인|아웃)|(?<![해려여아어])(?<![해려여아어] )줄(?![래게까지어여이인])|{_KIND})(?:들)?(?P<out>(?:은|는|을|를)?\s*(?:빼|뺀|제외|말고))?",
         r"(?:의|쪽)?", stated=False, logs_only=True, beside=True),
)
_ENDS = {joints: re.compile(rf"{_ITEM}{_NAMED}(?P<joint>{joints}){_QUANTITY}\s*$") for joints in {cue.joints for cue in _CUES}}
_IN_BODY = re.compile(r"(?:본문|내용|전문|페이로드|payload)(?:에서|에도|에|중에)?\s[^.?!\n]*$", re.IGNORECASE)
_LISTED_APART = re.compile(r"(?:로그|줄|것|거|기록)(?:들)?\s*(?:와|과|이랑|랑|하고|,|및|그리고|또는|이나|나)")
# 무엇을 찾는지가 아니라 어떤 자료의 어느 칸인지 부르는 말입니다.
_GENERIC = re.compile(
    r"(?:TC\s*)?(?:오류|에러|경고|장애|예외|문제|이상|통신|로그|기록|메시지|전문|내용|본문|문구|단어|낱말|키워드|이름|코드|시각|시간|시간대|날짜|기간|수준|레벨|"
    r"설비|장비|대상|라인|서버|서비스|시스템|프로그램|항목|내역|값|번호|식별자|아이디|원인|이유|사유|추적|이벤트|방향|수신|송신|출처|건수|횟수|"
    r"것|데이터|자료|정보|상태|결과|순서|최신순|시간순|기준|단위|조건|이것|그것|여기|거기|관련|부분|전체|일부|이후|이전|직전|직후|당일|전날|새벽|아침|오전|점심|정오|오후|저녁|밤|자정|주말|평일|오늘|어제|그제|그저께|방금|아까|최근|지금|현재|이번|지난|동안|제일|가장|여러|어떤|무슨|어느|해당|다음|처음|마지막|운영|일반|실제|그거|모두|전부|하나|(?:행|줄|값|것|건|수)(?:이|가|을|를|은|는|도)|error|warn(?:ing)?|exception|server|service|logs?|id|utc|kst|json|csv|xml)"
    r"(?:\s*(?:로그|이름|코드|메시지|명|순))?", re.IGNORECASE)


def _own_words(rule: IntentRule) -> frozenset[str]:
    """이 자료의 칸 이름과, 원천이 정한 값의 표기입니다. "경고 로그"의 경고처럼 조건으로 따로 읽습니다."""
    outputs = rule.outputs.values()
    return frozenset(word.casefold() for output in outputs for word in (
        *re.findall(r"[^\s·()]+", output.description), *output.display_values, *output.display_values.values(),
        *(value for value in output.value_aliases if isinstance(value, str))))


def _english(texts: Iterable[str]) -> set[str]:
    return {word.casefold() for text in texts for word in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", re.sub(r"\\[A-Za-z]", " ", text))}


def _quiet_words(registration: WorkflowRegistration, rule: IntentRule) -> set[str]:
    """이름 앞뒤에 놓여도 찾을 낱말이 아닌 말입니다. 등록한 대상을 부르는 말과, 이 자료의 종류·칸·수준을 부르는 말입니다."""
    called = {part.casefold() for names in registration.aliases.values() for value, spoken in names.items() for name in (value, *spoken)
              for part in (name, *name.split())}
    levels = {word for other in registration.intents.values() if other.text_search is not None for word in _own_words(other)}
    return called | levels | _english([rule.description, *rule.matches, *(pattern for output in rule.outputs.values() for pattern in output.matches)])


def _kind_words(registration: WorkflowRegistration) -> set[str]:
    """"DLQ"처럼 다른 자료를 부르는 말입니다. 로그에서 찾을 낱말인지 확실하지 않습니다."""
    return _english(pattern for rule in registration.intents.values() if not rule.document for pattern in rule.matches)


def searchable(rule: IntentRule) -> bool:
    """기간 안의 기록을 행으로 읽는 조회인지입니다. 낱말 검색 도구가 없으면 받은 행에서 거릅니다."""
    return rule.action == "READ" and rule.tool is not None and rule.period_required


# 수·때를 적은 말입니다.
_AMOUNT = re.compile(r"[^A-Za-z가-힣]*|\d+(?:h|hrs?|hours?|m|mins?|s|secs?|ms|d|days?|am|pm)|\d{4}-\d\d.*", re.IGNORECASE)
_NAME = re.compile(rf"(?<![A-Za-z0-9_$.:/@#%+=-]){_TOKEN}")
# "NullPointerException 뜬 적 있어?"처럼 로그에서라고 말하지 않아도 로그에 적히는 글자인 이벤트 코드와 예외의 이름입니다.
_CODE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+){2,}|(?:[A-Z][a-z0-9]+)+(?:Exception|Error)")
_MARKED = re.compile(rf"(?=[A-Za-z0-9.-]*(?:[0-9_]|[a-z][A-Z]|[A-Z]{{2}})){_NAME.pattern}")
# 이름이 아니라 뒤의 말을 꾸미거나 잇는 한글입니다.
_MODIFIER = re.compile(r".*(?:은|는|던|한|된|할|될|진|난|뜬|긴|린|힌|킨|른|간|온|운|의|에|서|부터|까지|별|로|고|(?<!시)도|만|을|를|이|가|와|과|랑|게|히|적|째|면|데|줘|요|네|지|야|니|다|자|들|건)")


def read_search(text: str, names: Collection[str], others: Collection[str], registration: WorkflowRegistration, rule: IntentRule) -> SearchText | None:
    """찾을 낱말입니다. 조회 대상을 부른 이름(`names`)은 낱말이 아니며, `others`는 다른 요구가 조회하는 대상의 이름입니다."""
    if not searchable(rule):
        return None
    own, called = _own_words(rule), {name.casefold() for name in names}
    quiet = called | {name.casefold() for name in others} | _quiet_words(registration, rule) | {"trace"} if rule.text_search is not None else set()
    kinds = _kind_words(registration) if rule.text_search is not None else set()

    def idle(name: str) -> bool:
        """찾을 이름이 아닌 말인지입니다."""
        return name.casefold() in quiet or all(
            part.casefold() in quiet or _AMOUNT.fullmatch(part) or _GENERIC.fullmatch(part) for part in re.split(r"[/,·]", name))

    def named(at: int, raw: str) -> list[Word]:
        """이어 적은 영문 이름에서 앞뒤의 대상·수준 이름을 떼고 남은 것입니다."""
        parts = [Word(part[0], at + part.start(), at + part.end(), False) for part in re.finditer(r"\S+", raw)]
        while parts and idle(parts[0].text):
            del parts[0]
        while parts and idle(parts[-1].text):
            del parts[-1]
        return parts

    def beside(match: re.Match[str], direct: bool) -> list[Word]:
        """기록을 가리키는 말 바로 앞의 이름입니다. 한글이거나 다른 자료를 부르는 말이면 거르지 않은 말로 남깁니다."""
        raw, at = match["item"], match.start("item")
        if raw[0] in "“\"‘'`「『":
            inner = raw[1:-1].strip()
            return [] if not inner or inner.casefold() in quiet else [Word(inner, at + 1, match.end("item") - 1, False)]
        if "가" <= raw[0] <= "힣":
            raw += match["quantity"].split(" ")[0] if "quantity" in match.re.groupindex else ""  # "처리한 로그"의 한
            if direct and not idle(raw) and not _MODIFIER.fullmatch(raw) and not match["named"]:
                ahead = re.search(rf"{_NAME.pattern}(?: {_TOKEN})*(?=\s+$)", text[:at])
                unread.append(" ".join([*(part.text for part in (named(ahead.start(), ahead[0]) if ahead else ())), raw]))
            return []
        parts = named(at, raw)
        if parts and (all(part.text.casefold() in kinds for part in parts) or any(len(part.text) not in WORD_LENGTH for part in parts)):
            unread.append(" ".join(part.text for part in parts))
            return []
        return parts

    def word(match: re.Match[str], cue: _Cue, before: str, joined: bool = True) -> Word | None:
        start, end = match.span("item")
        raw = match["item"]
        quoted = raw[0] in "“\"‘'`「『"
        # "에러 문구"의 에러는 자료의 종류이고 "에러라는 문구"의 에러는 글자입니다.
        named = cue.pattern.pattern.startswith("(?:이?라는") or match["named"] is not None and (
            "라는" in match["named"] or "란" in match["named"] or _GENERIC.fullmatch(raw) is None and raw.casefold() not in own)
        if quoted:
            raw, start, end = raw[1:-1].strip(), start + 1, end - 1
        else:
            parts = raw.split(" ")
            while parts and parts[0].casefold() in called | {"trace"}:
                start += len(parts.pop(0)) + 1
            raw = " ".join(parts)
        if (not raw or raw.casefold() in called or cue.holds and rule.text_search is None and _IN_BODY.search(before) is None):
            return None
        if quoted or named:
            return Word(raw, start, end, cue.stated)
        korean = "가" <= raw[0] <= "힣"
        # "어제 들어간 항목"의 어제처럼 조사 없이 놓인 한글은 꾸미는 말일 수 있습니다.
        if (not (cue.korean and joined if korean else cue.bare) or _GENERIC.fullmatch(raw) or raw.casefold() in own
                or cue.after_log and (raw.isdecimal() or _LOG_BEFORE.search(before) is None and (rule.text_search is None or _CODE.fullmatch(raw) is None))):
            return None
        return Word(raw, start, end, False)

    found: list[Word] = []
    without: list[Word] = []
    unread: list[str] = []  # 이름으로 보이지만 거르지 않은 말
    either = False
    last = None  # 앞 낱말 묶음이 끝난 자리
    for cue_at, cue, cue_match in sorted(((match.start(), cue, match) for cue in _CUES if not cue.logs_only or rule.text_search is not None
                                          for match in cue.pattern.finditer(text)), key=lambda item: item[0]):
        line = text.rfind("\n", 0, cue_at) + 1
        match = _ENDS[cue.joints].search(text, max(line, cue_at - 240), cue_at)
        if match is None:
            continue
        near = [beside(match, True)] if cue.beside else []
        group = [] if cue.beside else [word(match, cue, text[:match.start()], bool(match["joint"]) or not cue.stated)]
        one, whole = _ONE.search(match["quantity"]), _ALL.search(match["quantity"])
        joined = False
        while (more := _JOIN.search(text, max(line, match.start() - 240), match.start("item"))) is not None:
            joined |= _EITHER.search(more["join"]) is not None
            if cue.beside:
                near.append(beside(more, False))
            else:
                group.append(word(more, cue, text[:more.start()]))
            match = more
        if near := [parts for parts in near if parts]:
            # "REDIS timeout 로그"는 두 낱말이 모두 든 것이고, "REDIS와 Kafka 로그"는 하나라도 든 것입니다.
            joined |= len(near) > 1
            group = list(reversed(near[0])) if len(near) == 1 else [
                Word(text[parts[0].start:parts[-1].end], parts[0].start, parts[-1].end, False) for parts in near]
        words = [item for item in reversed(group) if item is not None and not any(
            item.start < other.end and other.start < item.end for other in (*found, *without))]
        if not words:
            continue
        if cue.without or "out" in cue.pattern.groupindex and cue_match["out"]:
            without += words
            continue
        either |= len(words) > 1 and (one is not None or joined and whole is None)
        either |= last is not None and _LISTED_APART.search(text, last, words[0].start) is not None
        found += words
        last = words[-1].end
    if rule.text_search is not None:
        # 어떤 꼴로도 읽지 못한 영문 이름입니다. 무시하고 찾은 결과를 그 이름의 것처럼 보이지 않게 합니다.
        written = _NAME if re.search("[가-힣]", text) else _MARKED  # 영어 문장의 보통 낱말은 이름이 아닙니다
        unread += [match[0] for match in written.finditer(text) if not idle(match[0]) and match[0].casefold() not in kinds and not any(match[0] in name for name in unread)
                   and not any(item.start < match.end() and match.start() < item.end for item in (*found, *without))]
    read = {item.text.casefold() for item in (*found, *without)}
    unread = [name for name in unread if name.casefold() not in read]
    if not found and not without and not unread:
        return None
    found.sort(key=lambda item: item.start)
    return SearchText(tuple(found), either and len(distinct_words(tuple(found))) > 1, tuple(without), tuple(dict.fromkeys(unread)))


# 읽을 파일

_EXTENSION = (r"(?:java|kts?|groovy|gradle|scala|xml|ya?ml|properties|json|sql|sh|bat|ps1|py|jsx?|tsx?|mjs|cjs|vue|s?css|html?|md|txt|conf|cfg|toml|ini|csv|proto|tpl)")
_FILE = re.compile(
    rf"(?<![A-Za-z0-9_.$/:-])(?:(?P<repository>[A-Za-z0-9._-]{{1,100}}):)?(?:\.?/)?"
    rf"(?P<path>(?:[A-Za-z0-9_.$-]+/)*[A-Za-z0-9_.$-]+\.{_EXTENSION}(?![A-Za-z0-9_])(?!\.[A-Za-z0-9])|(?:[A-Za-z0-9_.$-]+/)*(?:Dockerfile|Jenkinsfile|Makefile)(?![A-Za-z0-9_]))"
    rf"(?::(?P<from>\d+)(?:[-~](?P<to>\d+))?|#L(?P<first>\d+)(?:-L?(?P<last>\d+))?)?")
_REPOSITORY = re.compile(r"(?<![A-Za-z0-9._-])([A-Za-z0-9][A-Za-z0-9._-]{0,99})\s*(?:저장소|레포(?:지토리)?|리포(?:지토리)?|repo(?:sitory)?\b)", re.IGNORECASE)
_UNIT = r"(?:줄|라인|행|line)"
_NUMBERED = rf"(?:\bL|\bline\s*)?(\d{{1,9}})\s*(?:번째|번)?\s*{_UNIT}?"
_RANGE = re.compile(rf"{_NUMBERED}\s*(?:~|-|–|∼|에서|부터)\s*{_NUMBERED}(?:\s*까지)?", re.IGNORECASE)
_AROUND = re.compile(rf"(\d{{1,9}})\s*(?:번째|번)?\s*{_UNIT}\s*(?:근처|부근|주변|전후|쯤|앞뒤|언저리|즈음|안팎)(?:로|의|에)?(?:\s*(\d{{1,4}})\s*{_UNIT})?")
_TOP = re.compile(rf"(?:처음|첫|맨\s*위|맨\s*앞|앞|상위)(?:에서|의|부터)?\s*(\d{{1,9}})\s*{_UNIT}")
_ONWARD = re.compile(rf"(\d{{1,9}})\s*(?:번째|번)?\s*{_UNIT}\s*(?:부터|이후|뒤로|아래)")
_LINE = re.compile(rf"(\d{{1,9}})\s*(?:번째|번)?\s*{_UNIT}|\bL(\d{{1,9}})\b|\bline\s*(\d{{1,9}})", re.IGNORECASE)
_LAST = re.compile(rf"(?:마지막|끝|맨\s*(?:아래|끝|뒤)|하위|하단|(?:뒤|아래)(?=에서))(?:에서|부터|의|쪽|부분|\s)*(\d{{1,9}})\s*(?:번째|번)?\s*{_UNIT}")
_LAST_ONE = re.compile(rf"(?:마지막|맨\s*(?:아래|끝|뒤))\s*(?:한\s*)?{_UNIT}(?!들|\s*까지)")
_ENDING = re.compile(r"(?:끝|마지막)\s*(?:부분|쪽|몇)|뒷\s*부분|아랫\s*부분|맨\s*(?:아래|끝|뒤)(?!\s*까지)|하단")
_CLASS = re.compile(r"(?P<path>(?:[a-z0-9_]+\.)*[A-Z][A-Za-z0-9_]*[a-z][A-Za-z0-9_]*)(?:[$.#].*)?")
_USED = re.compile(r"(?:쓰(?:는|이|인|여|고)|쓴|사용(?!자|법|량)|호출|부르는|참조)")
# "어느 저장소", "파일 경로"처럼 내용이 아니라 파일에 관해 묻는 말입니다. "gateway 저장소의 …", "… 경로에 있는 파일"은 어느 파일인지 부르는 말입니다.
_OF_FILE = r"(?!\s*(?:의|에\s*있는(?!지)|에서|아래))"
_ABOUT_FILE = re.compile(
    rf"어디|(?:위치|경로|저장소|레포(?:지토리)?|리포(?:지토리)?|(?<![A-Za-z])repo(?:sitory)?(?![A-Za-z])){_OF_FILE}|파일\s*(?:의\s*)?(?:이름|명(?![가-힣])|크기|용량|길이){_OF_FILE}"
    r"|(?:어느|어떤|무슨)\s*(?:모듈|패키지|프로젝트|폴더|디렉[터토]리|서비스|서버)|몇\s*(?:번째\s*)?(?:줄|라인|행|개)|(?:줄|라인|행)\s*수|커밋(?!\s*(?:의|에|기준))|언제|누가|누구"
    r"|파일(?:이|가|은|는|도)?\s*(?:\S*에\s*)?(?:있(?!는\s)|없(?!는\s)|존재)", re.IGNORECASE)
_FILE_TEXT = re.compile(r"(?:내용|본문|전문(?!가))(?!\s*(?:은|는|을|를)?\s*(?:빼|뺀|말고|제외|없이|필요\s*없))|읽어\s*(?:줘|주|봐|볼|보)"
                        r"|파일(?:을|를|도|만)?\s*(?:(?:좀|다시|한번|전체(?:를)?|통째로|그대로)\s*)*(?:보여|열어|띄워|출력)")


def says_lines(text: str) -> bool:
    """코드에서 읽을 줄을 말했는지입니다."""
    return _LINE.search(text) is not None or _last(text) is not None


def asks_file_text(text: str) -> bool:
    """읽은 파일의 본문을 보여 줄지입니다. 줄을 말했거나, 위치나 줄 수처럼 파일에 관한 것만 묻지 않았으면 보여 줍니다."""
    if any(match["from"] or match["first"] for match in _FILE.finditer(text)):
        return True
    rest = _REPOSITORY.sub(" ", _FILE.sub(" 파일 ", text))
    return says_lines(rest) or _FILE_TEXT.search(rest) is not None or _ABOUT_FILE.search(rest) is None


def _lines(text: str) -> tuple[int, int] | None:
    for match in _RANGE.finditer(text):
        # "3-4시"처럼 줄이 아닌 수는 읽지 않습니다.
        if re.search(rf"{_UNIT}|\bL\d", match[0], re.IGNORECASE):
            first, last = sorted((int(match[1]), int(match[2])))
            return max(first, 1), max(last, 1)
    if match := _AROUND.search(text):
        line, around = int(match[1]), int(match[2] or AROUND)
        return max(line - around, 1), line + around
    if _LAST.search(text):
        return None
    if match := _TOP.search(text):
        return 1, max(int(match[1]), 1)
    if match := _ONWARD.search(text):
        return max(int(match[1]), 1), LAST_LINE
    if match := _LINE.search(text):
        line = max(int(next(filter(None, match.groups()))), 1)
        return line, line
    return None


def _last(text: str) -> int | None:
    """파일의 끝에서 읽을 줄 수입니다."""
    if _lines(text) is not None:
        return None
    if match := _LAST.search(text):
        return max(int(match[1]), 1)
    return 1 if _LAST_ONE.search(text) else ENDING if _ENDING.search(text) else None


def symbol_name(target: str) -> str:
    """앞에서 읽은 파일을 이름으로 찾을 때 쓰는 심볼 이름입니다. 심볼 검색은 경로와 줄 번호를 받지 않습니다."""
    held = _FILE.fullmatch(target)
    return held["path"].rpartition("/")[2].rpartition(".")[0] or target if held and re.search(r"[#/:]", target) else target


def read_file(text: str, target: str | None) -> FileText | None:
    """읽을 파일과 줄입니다. `target`은 분류가 고른 심볼 이름이거나 앞에서 읽은 파일입니다.

    파일 이름 없이 클래스 이름과 줄만 말했으면 그 이름의 자바 파일을 읽습니다. 어디서 쓰는지 물었으면 파일을 읽을 일이 아닙니다.
    """
    if _USED.search(text):
        return None
    files = list(_FILE.finditer(text))
    if target is not None and len(files) > 1:
        files = [match for match in files if target.casefold() in match["path"].casefold()]
    elif target is not None and files and target.casefold() not in files[0][0].casefold() and _FILE.fullmatch(target) is None:
        return None  # "application.yml에서 tc.gateway.hsms 찾아줘"는 그 이름을 찾는 말입니다
    if len({match["path"].casefold() for match in files}) > 1:
        return None
    rest = _FILE.sub(lambda match: " " * len(match[0]), text)
    lines, last = _lines(rest), _last(rest)
    if files:
        match = files[0]
        repository, path = match["repository"], match["path"]
        if lines is None and last is None and (first := match["from"] or match["first"]):
            lines = tuple(sorted((int(first), int(match["to"] or match["last"] or first))))
    elif target is not None and (held := _FILE.fullmatch(target)) and ("#" in target or "/" in target):
        # 앞에서 읽은 파일을 이어서 묻습니다.
        repository, path = held["repository"], held["path"]
        if lines is None and last is None and held["first"]:
            lines = int(held["first"]), int(held["last"] or held["first"])
    elif target is not None and (lines is not None or last is not None) and (named := _CLASS.fullmatch(target)):
        repository, path = None, named["path"].replace(".", "/") + ".java"
    else:
        return None
    if repository is None and (owner := _REPOSITORY.search(rest)):
        repository = owner[1]
    ref = (f"{repository}:" if repository else "") + path + (f"#L{max(lines[0], 1)}" + (f"-L{lines[1]}" if lines[1] > lines[0] else "") if lines else "")
    if len(ref) > FILE_LENGTH or any(part in {"", ".."} for part in path.split("/")):
        return None
    return FileText(ref, lines is None or lines[1] != LAST_LINE, last)
