"""답 문장을 정답과 견줘 문항마다 통과·실패와 이유를 냅니다.

    python tests/answers/score.py                 문항 종류별로 자동 채점되는 수
    python tests/answers/score.py answers.jsonl   {"id": …, "answer": …, "calls": […]} 줄마다 채점한 결과. calls는 없어도 됩니다

확실하지 않으면 통과시키지 않습니다. 자동으로 채점하지 못한 문항은 NOT_READY나 MANUAL이며 통과로 세지 않습니다.
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import cached_property, lru_cache
from pathlib import Path

import expected as X
from expected import Absent, Anchor, Ask, Cell, Document, Expectation, Quiet, Relation, Rows, Say, Single, Skipped, Truth, Unsure

DOCUMENTS = X.HERE / "documents.tsv"
REFERENCES = X.QUESTIONS / "reference-documents"
NOT_IN_DOCUMENT = "NOT_IN_DOCUMENT"
BRIEF_LINES = 10

Span = tuple[int, int]


@dataclass(frozen=True)
class Score:
    id: str
    kind: str
    status: str  # PASS FAIL NOT_READY MANUAL
    reasons: tuple[str, ...] = ()


# ---------------------------------------------------------------- 답에서 값 찾기

_HALF = r"(?:(오전|오후|새벽|아침|낮|저녁|밤)\s*)?"
_DATE = (r"(?:(?P<y1>\d{4})[-/.](?P<m1>\d{1,2})[-/.](?P<d1>\d{1,2})(?!\.?\d)|(?:(?P<y2>\d{4})년\s*)?(?P<m2>\d{1,2})월\s*(?P<d2>\d{1,2})일"
         r"|(?P<m3>\d{1,2})[-/](?P<d3>\d{1,2})(?=\s*(?:\(.\)\s*)?(?:오전|오후|\d{1,2}[:시]))|(?P<word>오늘|금일|어제|어젯밤|그제|그저께))")
_CLOCK = (r"(?:" + _HALF.replace("(오전", "(?P<h1>오전") + r"(?P<H1>\d{1,2}):(?P<M1>\d{2})(?::(?P<S1>\d{2})(?:\.(?P<F>\d+))?)?(?!:?\d)"
          r"|" + _HALF.replace("(오전", "(?P<h2>오전") + r"(?P<H2>\d{1,2})시(?!간)(?:\s*(?P<M2>\d{1,2})분|\s*(?P<half>반))?(?:\s*(?P<S2>\d{1,2})초)?"
          r"|(?P<noon>정오|자정))")
_ZONE = r"(?:\s*\(?(?P<zone>Z(?![A-Za-z])|UTC|\+00:00|\+09:00|KST)\)?)?"
_STAMP = re.compile(rf"(?<![\d.:/-])(?:{_DATE}(?:\s*\(.\))?(?:[T,\s]*(?:의\s*)?{_CLOCK})?|{_CLOCK.replace('?P<', '?P<c')}){_ZONE}")
_NUMBER = re.compile(r"(?<![A-Za-z0-9_.])(?<![A-Za-z0-9]-)-?\d+(?:\.\d+)?(?=(?:ms|s|[KMG]?i?B|bytes?|px)?(?![A-Za-z0-9_])(?!\.\d)(?!-[A-Za-z]))")
_TOKEN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.\-/:+#@$]*[A-Za-z0-9])?")
_COUNTER = r"\s*(?:건|개|대(?!\s*[가-힣]*기)|회|종|가지|줄|행|차례)"
_CHANGE = r"(?:\s*(?:만큼|정도))?\s*(?:더|차이|많|적(?=[은습게어었])|늘|줄|증가|감소|높|낮|빠르|늦)"
_COMMON = frozenset("TC KST UTC GMT DLQ LOT IP ID SECS HSMS SOCKET PLC MES RECV SEND FOUP JAR API EQP HTTP HTTPS URL JSON TCP SECS-II AI AM PM "
                    "Gateway Business Flow Interface Port".split())
# 한 항목이 가질 수 있는 상태입니다. 참값과 다른 것을 같은 대상에 말하면 틀린 답입니다.
_STATES = {
    "runtimeState.connectionState": ("ONLINE", "OFFLINE"),
    "runtimeState.eqpState": ("RUN", "IDLE", "DOWN", "MAINTENANCE", "SERVICE_UNAVAILABLE", "PAUSE"),
    "runtimeState.controlState": ("REMOTE", "LOCAL"),
    "commInterface": ("SOCKET", "PLC", "SECS"), "commMode": ("ACTIVE", "PASSIVE"), "lotStatus": ("ACTIVE", "ENDED", "MULTI", "UNKNOWN"),
}
_YES = r"(?<![미비불])(?:사용|활성|적용|켜[져짐있]|설정되어)|(?<![가-힣])(?:예|네)(?![가-힣])|\b(?:true|TRUE|True|ON|Y)\b"
_NO = r"미사용|비활성|미적용|(?:사용|적용|활성화|설정)(?:하지|되지|되어\s*있지|돼\s*있지|\s*중이\s*아)[가-힣\s]{0,4}(?:않|닙|니)|사용\s*안|꺼[져짐]|아니[요오]|아닙|\b(?:false|FALSE|False|OFF|N)\b"
_DEV = r"개발(?:용|\s*설비|\s*장비)?(?!\S*\s*(?:설비|장비)?[가이는은]?\s*(?:아|않))"

_UNSURE = (r"(?:확인|확정|단정|판단|특정|결정|비교|계산|조회|표시|제공|제시|집계|구분|알려\s*드릴|알|셀|정할|볼|읽을|가져올|말씀드릴)(?:할|해\s*드릴|드릴)?\s*수(?:는|가|도)?\s*없"
           r"|(?:확인|확정|조회|표시|판단|특정|제공|완료|비교|계산|집계)(?:하|되)?지\s*(?:는\s*)?(?:못|않(?!은\s*(?:오류|항목|작업)))|(?:가져오|불러오|읽|받|찾)지\s*못|못했습니다|못한|미확인|미확정|불확실|확실하지\s*않"
           r"|일부만|일부\s*(?:자료|기록|기간|항목|결과|값|행|구간)|누락|(?:더|추가로?)\s*(?:있을|확인이\s*필요)|제공되지\s*않|(?:보관|보존)\s*(?:기간|범위)")
_NONE = (r"없(?=습|음|어요|네요|다|는|고|으며|었|이\s*비|지|\s*[.,)|]|\s*$)|(?<![\d.,:-])0\s*(?:건|개|대|회|종|가지)|비어|비었|존재하지\s*않|등록되지\s*않|등록돼\s*있지\s*않|기록되지\s*않|발생하지\s*않"
         r"|있지\s*않|미등록|해당\s*사항\s*없|하나도\s*않|보유하[고지]\s*[가-힣]*\s*않|부여되지\s*않|부여되어\s*있지\s*않|포함되[어지][가-힣\s]{0,4}않|아닙니다")
# '활성 권한은 없습니다'는 가진 권한이 0건이라는 말이고, '볼 권한이 없습니다'가 거절입니다. '등록되지 않았거나 조회 권한이 없어'도 어느 쪽인지 단정하지 않은 거절입니다
_DENIED = r"(?:등록되지\s*않았거나\s*조회\s*)?(?:(?<!활성 )(?<!보유한 )(?<!부여된 )(?<!가진 )권한(?!\s*코드)|접근)[^.\n]{0,20}(?:없|거절|거부|제한|않|못|확인해)|허용되지|열람할\s*수\s*없|볼\s*수\s*있는\s*권한"
_IDIOM = r"(?:문제|이상|변함|틀림|관계|상관|차질|어려움)\s*없이?|차이(?:가|는)?\s*없|변화(?:가|는)?\s*없|수(?:는|가|도)?\s*없|원인[^.\n]{0,20}없"
_ASKING = r"(?:알려|말씀해|지정해|입력해|골라|선택해|적어|정해|확인해|고쳐|다시\s*써)\s*(?:주|보내)|인가요|일까요|할까요|습니까|필요합니다|주시겠|바랍니다"
_SLOTS = {"target": r"설비|장비|대상|서비스|추적|라인|ID|항목", "period": r"기간|시간|언제|날짜|시각|구간|시작|종료|끝", "role": r"기준|순서|어느\s*(?:쪽|값)|무엇에서|빼"}
# 원인을 말하는 꼴입니다. told는 뒤에 오는 원인, why는 앞에 오는 원인이 든 말입니다
_FAULT = r"(?:장애|오류|에러|문제|불량|고장|단선|단절|초과|부족|과부하|과열|충돌|버그|이상|누락|지연|정전|타임아웃|시간\s*초과)"
_BLAMES = tuple(map(re.compile, (
    r"(?P<word>원인|이유|까닭)(?:은|는|:)\s*(?P<told>[^\n]+)",
    r"(?P<word>사유)(?:은|는|:)\s*(?P<told>[^\n]+)",
    r"(?P<why>[^\n]*?)(?:이|가)\s*(?:\S+\s*)?(?P<word>원인)(?:입니다|이며|이고|이었|으로\s*(?:보|추정|판단|확인))",
    r"(?P<word>원인)으로(?:는)?\s*(?P<told>[^\n]+?)(?:이|가|을|를)?\s*(?:의심|추정|보입|보이|꼽)",
    r"(?P<why>[^\n]*?)\s*(?P<word>때문)(?:입니다|이며|이고|에|으로|이라)",
    r"(?P<why>[^\n]*?)(?:으로|로)\s*(?P<word>인(?:해|하여|한))(?![가-힣])",
    r"(?P<why>[^\n]*?)\s*(?P<word>탓)(?:입니다|이며|이고|에|으로)",
    r"(?P<why>[^\n]*?)에서\s*(?P<word>비롯)",
    r"(?P<why>[^\n]*?)(?:이|가)\s[^\n]{0,20}(?P<word>유발|초래)",
    rf"(?P<why>[^\n]*?{_FAULT})(?:으로|로)\s+(?:\S+\s+){{0,2}}?(?P<fault>실패|끊|중단|멈|종료|보입|보이|추정|의심|판단|발생)",
    r"(?P<why>[^\n]*?[A-Za-z_]{3,})(?:으로|로)\s+(?:\S+\s+){0,2}?(?P<fault>실패|끊|중단|멈)",
    r"(?P<why>[^\n]*?(?<!에)(?<!대)(?<!통)(?<!관)(?<!따)[아어여져해돼라]서)\s+(?:\S+\s+){0,2}?(?P<fault>실패|끊|중단|멈)",
)))
# '확인할 수 없습니다'처럼 원인을 모른다는 말과, 조회하지 못한 이유를 밝힌 말입니다
_UNKNOWN_CAUSE = (r"^\s*(?:없|아직)|미확인|미상|불명|알\s*수|모르|모릅|어렵|아닙|아니|필요|(?:확정|확인|단정|특정|판단|기록|표시|제공|포함|파악|자료|문서|로그|근거|정보|답)[^.\n]{0,16}(?:없|못|않)")
_LACKING = r"(?:자료|문서|로그|근거|정보|기록|파일|설정)(?:이|가|을|를)?\s*[^.\n]{0,8}(?:없|못|않)[가-힣]*\s*(?:것|때문|탓|데)"  # '설비 정보가 없는 것'은 모른다는 말이 아니라 원인입니다
_NOT_READ = r"(?:조회|확인|확정|단정|판단|비교|집계|계산|읽|답)[^.\n]{0,12}(?:못|않|없|실패|거절|제한|불가)"
_JOINT = r"이며|이고|이지만|인데|입니다|습니다|(?<=[하있없었았했])고\s|지만\s|며\s"
_PLAIN = re.compile(r"(?:사유|코드|이유|원인|문구|메시지|값|기록|자료|로그|항목|다음|각각|모두|등|및|것|이|그|해당|단계|순번|건|같[가-힣]*|입니다|기록된|남은|적힌|\d[\d.:,-]*)")
_PARTICLE = re.compile(r"(?<=[가-힣A-Za-z0-9_]{2})(?:입니다|이라는|라는|이라고|라고|으로|에서|에게|이|가|을|를|은|는|의|에|로|와|과|도|만|인)$")
_BULLET = re.compile(r"\s*(?:[-*•·▪◦]\s|\d+[.)]\s|\|)")
_CONNECT = r"\s*(?:설비|장비)?\s*(?:,|과|와|및|이랑|랑|하고|그리고|·|/|&)\s*(?:및\s*)?"
_ALL_OF = re.compile(r"(?:두|세|네)\s*(?:설비|장비|곳|대|구간|날)|양쪽|둘\s*다|모두|전부")
_EACH = re.compile(r"각각|순서대로|차례로|차례대로")
_BIGGER, _SMALLER = r"많|늦|크|큽|높|늘|증가|초과|나중", r"적(?=[은습게어었])|이르|이른|이릅|빠르|빠른|빠릅|작|낮|줄|감소|먼저|앞[서섰섭]"


@dataclass(frozen=True)
class Stamp:
    span: Span
    day: tuple[int | None, int, int] | None  # (년, 월, 일)
    back: int | None  # 오늘에서 며칠 앞인지
    hours: frozenset[int] | None
    minute: int
    second: int | None
    fraction: str | None
    utc: bool
    ranged: bool  # '…부터', '…~'처럼 구간의 한쪽입니다

    def matches(self, value: datetime, today: date) -> bool:
        """말하지 않은 초·날짜는 넘어가지만, 말한 단위는 모두 같아야 합니다."""
        shown = value - timedelta(hours=9) if self.utc else value
        if self.hours is None or shown.hour not in self.hours or shown.minute != self.minute:
            return False
        if self.second is not None and self.second != shown.second:
            return False
        if self.fraction and not f"{shown.microsecond:06d}".startswith(self.fraction[:6]):
            return False
        return self.on(shown.date(), today)

    def on(self, day: date, today: date) -> bool:
        if self.back is not None:
            return today - timedelta(days=self.back) == day
        if self.day is None:
            return True
        year, month, number = self.day
        return (year is None or year == day.year) and (month, number) == (day.month, day.day)


def _stamp(match, text):
    part = match.groupdict()
    first = lambda *names: next((part[name] for name in names if part.get(name)), None)  # noqa: E731
    month, day = first("m1", "m2", "m3"), first("d1", "d2", "d3")
    word, hour = part["word"], first("H1", "H2", "cH1", "cH2")
    half, noon = first("h1", "h2", "ch1", "ch2"), first("noon", "cnoon")
    if month is None and word is None and hour is None and noon is None:
        return None
    hours = None
    if noon:
        hours = frozenset({12 if noon == "정오" else 0})
    elif hour:
        number = int(hour)
        if half in {"오전", "아침"}:
            hours = frozenset({number % 12})
        elif half in {"오후", "저녁"}:
            hours = frozenset({number if number > 12 else number % 12 + 12})
        elif half:
            hours = frozenset({number % 24, (number + 12) % 24})
        else:
            hours = frozenset({number})
            line = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
            if first("H2", "cH2") and number < 12 and re.search(r"오후|저녁", line):  # '오후 1시부터 3시까지'
                hours = frozenset({number, number + 12})
    minute = first("M1", "M2", "cM1", "cM2")
    second = first("S1", "S2", "cS1", "cS2")
    before = text[max(0, match.start() - 8):match.start()]
    after = text[match.end():match.end() + 4]
    ranged = bool(re.match(r"\s*(?:부터|에서|까지|~|–|이전|이후|\s-\s)", after) or re.search(r"(?:부터|에서|~|–|\s-)\s*$", before))
    return Stamp(match.span(), (int(first("y1", "y2")) if first("y1", "y2") else None, int(month), int(day)) if month else None,
                 X._WORDS[word] if word else None, hours, int(minute) if minute else 30 if first("half", "chalf") else 0,
                 int(second) if second else None, first("F", "cF"),
                 part["zone"] in {"Z", "UTC", "+00:00"} or part["zone"] is None and bool(re.search(r"UTC\s*(?:기준\s*)?$", before)), ranged)


class Text:
    """채점할 글 하나입니다. 인용 번호와 강조 표시, 천 단위 쉼표처럼 값과 상관없는 표기를 지우고 봅니다."""

    def __init__(self, raw: str, today: date):
        text = re.sub(r"\s*\[\d+(?:\s*,\s*\d+)*\]", "", raw.replace("\r\n", "\n"))
        text = re.sub(r"\*\*|__(?=\S)|(?<=\S)__|`", "", text)
        text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
        text = re.sub(r"(?m)^(\s*)#+\s*", r"\1", text)
        self.today, self.raw = today, raw
        self.numbered = len(re.findall(r"(?m)^\s*\d+[.)]\s", text))
        self.body = re.sub(r"(?m)^(\s*)\d+[.)]\s+", r"\1- ", text)

    @cached_property
    def lines(self) -> list[Span]:
        return [match.span() for match in re.finditer(r"[^\n]+", self.body) if match[0].strip()]

    @cached_property
    def sentences(self) -> list[Span]:
        found = []
        for start, end in self.lines:
            place = start
            for stop in re.finditer(r"(?<=[가-힣)\]A-Za-z%])[.!?](?=\s)|(?<=[다요음임])\s*;\s", self.body[start:end]):
                found.append((place, start + stop.end()))
                place = start + stop.end()
            if self.body[place:end].strip():
                found.append((place, end))
        return found

    def within(self, spans: list[Span], place: int) -> Span:
        return spans[max(0, bisect_right(spans, (place, len(self.body) + 1)) - 1)]

    def slice(self, span: Span) -> str:
        return self.body[span[0]:span[1]]

    @cached_property
    def stamps(self) -> list[Stamp]:
        found = (_stamp(match, self.body) for match in _STAMP.finditer(self.body))
        return [stamp for stamp in found if stamp]

    @cached_property
    def timeless(self) -> str:
        """날짜와 시각을 같은 길이의 빈칸으로 가린 글입니다."""
        pieces, place = [], 0
        for start, end in (stamp.span for stamp in self.stamps):
            pieces += [self.body[place:start], " " * (end - start)]
            place = end
        return "".join(pieces) + self.body[place:]

    @cached_property
    def numbers(self) -> list[tuple[Span, float]]:
        return [(match.span(), float(match[0])) for match in _NUMBER.finditer(self.timeless)]

    @cached_property
    def counts(self) -> list[tuple[Span, int]]:
        """'5건', '총 5', '건수: 5', 표 칸의 수입니다. '3건 더 많습니다'의 수는 차이라 넣지 않습니다."""
        found = []
        for (start, end), value in self.numbers:
            after = self.timeless[end:]
            before = self.timeless[max(0, start - 14):start]
            unit = re.match(_COUNTER, after)
            alone = (re.search(r"(?:건수|총|합계|합|전체|수|대수)\s*(?:는|은|이|가)?\s*[:=|]?\s*$|[|:=]\s*$", before)
                     and re.match(r"\s*(?:$|[|,)\n.]|입니다|이고|이며)", after))
            if value == int(value) and value >= 0 and (unit or alone) and not re.match(_CHANGE, after[unit.end():] if unit else after):
                found.append(((start, end + (unit.end() if unit else 0)), int(value)))
        for match in re.finditer(r"(?<![가-힣])(한|두|세|네|다섯|여섯|일곱|여덟|아홉|열)\s*(?:건|개|대|종|가지)(?=[^가-힣]|$|[입이으은는을를의만씩로가와과였])", self.timeless):
            if not re.match(_CHANGE, self.timeless[match.end():]):
                found.append((match.span(), ("한", "두", "세", "네", "다섯", "여섯", "일곱", "여덟", "아홉", "열").index(match[1]) + 1))
        return sorted(found)

    @cached_property
    def certain(self) -> str:
        """'확인할 수 없습니다'와 '문제없이'를 가린 글입니다. 여기에 남은 '없습니다'만 자료가 없다는 말입니다."""
        text = _blank(self.body, r"[^\n.]*(?:보관|보존)\s*(?:기간|범위)[^\n.]*")  # 보관 기간이 지나 남아 있지 않다는 말은 없다는 말이 아닙니다
        return _blank(_blank(_blank(text, _DENIED), _UNSURE), _IDIOM)


def _blank(text, pattern):
    return re.sub(pattern, lambda match: " " * len(match[0]), text)


_DURATION = re.compile(r"(?<![\d.:])(?:(?P<days>\d+)일\s*(?=\d+\s*시간))?(?:(?P<hours>\d+)\s*시간(?:\s*(?=\d))?)?(?:(?P<minutes>\d+)\s*분(?:\s*(?=\d+\s*초))?)?(?:(?P<seconds>\d+)\s*초)?")


def _durations(text: Text) -> list[tuple[Span, int, int]]:
    """'1시간 2분 3초' 같은 길이의 (자리, 초, 말한 가장 작은 단위의 초)입니다."""
    found = []
    for match in _DURATION.finditer(text.timeless):
        said = [(int(match[name]), size) for name, size in (("days", 86_400), ("hours", 3_600), ("minutes", 60), ("seconds", 1)) if match[name]]
        if said:
            found.append((match.span(), sum(count * size for count, size in said), said[-1][1]))
    return found


def _apart(first: datetime, second: datetime) -> set[int]:
    """두 시각의 차이(초)입니다. 답은 시각을 초까지만 보여 주므로 초로 자른 두 시각의 차이도 맞습니다."""
    exact = abs(first - second).total_seconds()
    return {int(exact), round(exact), int(abs(first.replace(microsecond=0) - second.replace(microsecond=0)).total_seconds())}


def _boundary(value):
    """식별자의 일부로는 맞지 않게 하는 정규식입니다. 조사는 바로 붙어도 됩니다."""
    pattern = r"\s*".join(re.escape(part) for part in value.split())
    if value[:1].isascii() and value[:1].isalnum():
        pattern = r"(?<![A-Za-z0-9_])(?<![A-Za-z0-9][-.])" + pattern
    if value[-1:].isascii() and value[-1:].isalnum():
        pattern += r"(?![A-Za-z0-9_]|[-.][A-Za-z0-9])"
    return pattern


@lru_cache(maxsize=4096)
def _compiled(pattern):
    return re.compile(pattern)


def _spans(text: str, pattern: str) -> list[Span]:
    return [match.span() for match in _compiled(pattern).finditer(text)]


def _state_pattern(value):
    words = X.STATE_WORDS.get(value)
    return _boundary(value) + (f"|{words}" if words else "")


def _said(text: Text, pattern: str) -> list[Span]:
    """'OFFLINE이 아닙니다'처럼 바로 뒤에서 부정한 말은 뺍니다."""
    return [(start, end) for start, end in _spans(text.body, pattern)
            if not re.match(r"[가-힣]{0,3}\s*(?:상태)?(?:이|가|은|는)?\s*(?:아니|아닙|아닌)", text.body[end:end + 14])]


def _quantities(text: Text, span: Span, value: float) -> set[float]:
    """'1.35초', '4MB'처럼 단위를 바꿔 말한 수도 원래 값과 견줍니다."""
    unit = re.match(r"\s*(ms|밀리초|s(?![A-Za-z])|초|[KM]i?B)?", text.timeless[span[1]:])[1]
    return {value} | {"s": {value * 1_000}, "초": {value * 1_000}, "KB": {value * 1_024, value * 1_000}, "KiB": {value * 1_024},
                      "MB": {value * 1_048_576, value * 1_000_000}, "MiB": {value * 1_048_576}}.get(unit, set())


def _rounded(text: Text, span: Span, value: float, truth: int) -> bool:
    literal = text.timeless[span[0]:span[1]]
    digits = len(literal.partition(".")[2])
    return digits > 0 and re.match(r"\s*(?:초|s)", text.timeless[span[1]:]) is not None and abs(value * 1_000 - truth) <= 500 / 10 ** digits


def find(text: Text, cell: Cell) -> list[Span]:
    """값이 답에 나온 자리입니다."""
    found: list[Span] = []
    for value in cell.values:
        if cell.kind == "count":
            found += [span for span, number in text.counts if number == value]
        elif cell.kind == "number":
            found += [span for span, number in text.numbers if value in _quantities(text, span, number)]
        elif cell.kind == "ms":
            found += [span for span, number in text.numbers if value in _quantities(text, span, number) or _rounded(text, span, number, value)]
        elif cell.kind == "time":
            found += [stamp.span for stamp in text.stamps if stamp.matches(value, text.today)]
        elif cell.kind == "state":
            found += _said(text, _state_pattern(value))
        elif cell.kind == "bool":
            if cell.name == "isDev":
                spans = _spans(text.body, _DEV) if value else _spans(text.body, r"(?:운영|양산)(?:용|\s*설비)|개발[^.\n]{0,14}(?:아니|아닙|않)|아니[요오]|\bfalse\b")
            else:
                spans = _spans(text.body, _YES) if value else _spans(text.body, _NO)
                if value:
                    spans = [span for span in spans if not any(start <= span[0] < end for start, end in _spans(text.body, _NO))]
            found += [span for span in spans if re.search(cell.label, text.slice(text.within(text.lines, span[0])))]
        elif cell.kind == "long":
            found += _long(text, value)
        else:
            found += _spans(text.body, _boundary(value))
    return sorted(set(found))


def _long(text, value):
    """긴 본문은 그대로 옮기거나, 그 행에만 있는 번호를 말하면 됩니다."""
    mark = re.search(r"(?:seq=|순번 )(\d{6})", value)
    if mark:
        return _spans(text.body, rf"(?<!\d){mark[1]}(?!\d)")
    pattern = r"\s*".join(re.escape(part) for part in value.split())
    return _spans(text.body, pattern)


# ---------------------------------------------------------------- 누구의 값인지

def _names(text: Text, anchor: Anchor, span: Span) -> list[tuple[int, int, int]]:
    """구간에 나온 이름들입니다. 더 긴 식별자의 일부는 이름이 아닙니다."""
    found = []
    for index, pattern in enumerate(anchor.names):
        for match in _compiled(pattern).finditer(text.body, span[0], span[1]):
            start, end = match.span()
            around = text.body[max(0, start - 1):start], text.body[end:end + 1]
            if match[0][:1].isascii() and re.fullmatch(r"[A-Za-z0-9_-]", around[0]) or match[0][-1:].isascii() and re.fullmatch(r"[A-Za-z0-9_]", around[1]):
                continue
            found.append((start, end, index))
    return sorted(found)


def _joined(text, names, place, step):
    """`names[place]`와 '과·와·,'로 이어진 이름 묶음입니다."""
    group = [names[place]]
    while 0 <= place + step < len(names):
        left, right = sorted((names[place], names[place + step]))
        if not re.fullmatch(_CONNECT, text.body[left[1]:right[0]]):
            break
        place += step
        group.append(names[place])
    return sorted(group)


def _owners(text: Text, anchor: Anchor, span: Span, peers: list[Span]) -> tuple[frozenset[int], bool]:
    """(값의 주인이 될 수 있는 이름들, 같은 문장에서 정했는지)입니다."""
    start, end = span
    sentence = text.within(text.sentences, start)
    names = _names(text, anchor, sentence)
    column = _table_owner(text, anchor, span)
    if column is not None and not names:
        return column, True
    if names and anchor.whole is not None:
        # '수신 3건 / 전체 8건'에서 전체 건수를 먼저 가려내고, 나머지 값의 주인은 전체를 뺀 이름에서 찾습니다
        totals = [peer for peer in peers if sentence[0] <= peer[0] < sentence[1] and _is_total(text, anchor, names, peers, peer)]
        if span in totals:
            return frozenset({anchor.whole}), True
        names, peers = [name for name in names if name[2] != anchor.whole], [peer for peer in peers if peer not in totals]
    if names:
        opened = re.match(r"\s*[(（]\s*", text.body[end:])
        if opened and (inside := [name for name in names if name[0] == end + opened.end()]):
            return frozenset({inside[0][2]}), True
        covering = [name for name in names if name[0] <= start and end <= name[1]]
        if covering:
            return frozenset(name[2] for name in covering), True
        nearby = [peer for peer in peers if sentence[0] <= peer[0] < sentence[1]]
        before = [index for index, name in enumerate(names) if name[1] <= start]
        ahead = [index for index, name in enumerate(names) if name[0] >= end]
        # 값을 먼저 말하고 이름을 뒤에 붙인 문장입니다. '총 8건입니다(A 3건, B 5건)'의 8건은 항이 아니라 합계입니다
        lead = [peer for peer in nearby if peer[0] < names[0][0]]
        led = lead and nearby[-1][0] < names[-1][0] and not re.search(r"[(（,:]", text.body[lead[-1][1]:names[0][0]])
        # 'A는 연결됨이고 C는 끊김'에서 C의 주인은 앞말의 서술어가 아니라 뒤에 오는 이름입니다
        led = led or before and re.match(r"\s*(?:상태)?(?:이고|이며|인데|이지만)", text.body[names[before[-1]][1]:start])
        if before and not (led and ahead):
            group = _joined(text, names, before[-1], -1)
            if len({name[2] for name in group}) > 1 and _EACH.search(text.slice(sentence)):
                order = [peer for peer in nearby if group[-1][1] <= peer[0] <= start]
                place = len(order) - 1
                return frozenset({group[place][2]} if 0 <= place < len(group) else ()), True
            return frozenset(name[2] for name in group), True
        if ahead:
            return frozenset(name[2] for name in _joined(text, names, ahead[0], 1)), True
    if _ALL_OF.search(text.slice(sentence)):
        return frozenset(range(len(anchor.names))), True
    for earlier in reversed([entry for entry in text.sentences if entry[1] <= sentence[0]]):
        if found := _names(text, anchor, earlier):
            group = frozenset(name[2] for name in _joined(text, found, len(found) - 1, -1))
            return (group if len(group) == 1 else frozenset()), False
    return frozenset(), False


def _is_total(text, anchor, names, peers, span):
    """값이 바로 앞의 '전체'에 붙은 수인지입니다. '수신한 통신은 전체 3건'의 3건은 수신 건수입니다."""
    before = [name for name in names if name[1] <= span[0]]
    if not before or before[-1][2] != anchor.whole or any(before[-1][1] <= peer[0] < span[0] for peer in peers):
        return False
    if re.match(r"\s*(?:중|가운데)", text.body[span[1]:]):
        return True
    return len(before) < 2 or any(before[-2][1] <= peer[0] < before[-1][0] for peer in peers)


def _table_owner(text, anchor, span):
    """이름이 머리글에 있는 표에서 값이 놓인 열의 이름입니다."""
    line = text.within(text.lines, span[0])
    if not text.slice(line).lstrip().startswith("|"):
        return None
    place = text.lines.index(line)
    while place and text.slice(text.lines[place - 1]).lstrip().startswith("|"):
        place -= 1
    column = text.body[line[0]:span[0]].count("|")
    head = text.lines[place]
    for start, _, index in _names(text, anchor, head):
        if text.body[head[0]:start].count("|") == column:
            return frozenset({index})
    return None


def _owned(text: Text, anchors: tuple[Anchor, ...], span: Span, peers: list[Span]) -> bool:
    for anchor in anchors:
        owners, near = _owners(text, anchor, span, peers)
        if anchor.soft and (not owners or not near):
            continue
        if anchor.index not in owners:
            return False
    return True


def _peers(text: Text, kind: str, spans: list[Span]) -> list[Span]:
    """값과 같은 종류의 말이 나온 자리입니다. '1시부터 3시까지' 같은 조회 구간은 값이 아닙니다."""
    if kind == "time":
        return [stamp.span for stamp in text.stamps if stamp.hours is not None and not stamp.ranged]
    if kind == "count":
        return [span for span, _ in text.counts]
    return sorted(spans)


# ---------------------------------------------------------------- 항목별 검사

def _pieces(text: Text, unit: Span, columns: list[list[Span]]) -> list[Span]:
    """한 줄이 여러 행을 담으면 먼저 나온 열의 값마다 다음 값 앞까지로 자릅니다."""
    inside = [[span for span in spans if unit[0] <= span[0] < unit[1]] for spans in columns]
    leads = min((spans for spans in inside if spans), key=lambda spans: spans[0][0], default=[])
    starts: list[int] = []
    for place, (start, _) in enumerate(leads):
        if place and re.fullmatch(_CONNECT + r"|\s*", text.body[leads[place - 1][1]:start]):
            continue  # 'S1F1과 S1F3은 모두 …'는 한 묶음입니다
        starts.append(start)
    if not starts:
        return []
    starts[0] = unit[0]
    return list(zip(starts, [*starts[1:], unit[1]], strict=True))


def _rows(text: Text, check: Rows) -> list[str]:
    width = max(len(row) for row in check.rows)
    places: dict[Cell, list[Span]] = {cell: find(text, cell) for row in check.rows for cell in row}
    columns = [sorted({span for row in check.rows if len(row) > index for span in places[row[index]]}) for index in range(width)]
    peers = {cell.kind: _peers(text, cell.kind, [span for other, spans in places.items() if other.kind == cell.kind for span in spans]) for cell in places}
    owned = {cell: [span for span in spans if _owned(text, check.anchors, span, peers[cell.kind])] for cell, spans in places.items()}
    pieces = [piece for unit in text.lines for piece in _pieces(text, unit, columns)] if width > 1 else []
    lined = {cell: {place for place, piece in enumerate(pieces) for span in spans if piece[0] <= span[0] < piece[1]} for cell, spans in owned.items()}
    missing, wrong = [], []
    for row in check.rows:
        shown = " · ".join(_shown(cell) for cell in row)
        if any(not places[cell] for cell in row):
            missing.append(f"빠진 값: {check.label} — {' · '.join(_shown(cell) for cell in row if not places[cell])}")
        elif any(not owned[cell] for cell in row):
            wrong.append(f"다른 대상의 값으로 말함: {check.label} — {shown}")
        elif len(row) > 1 and not set.intersection(*(lined[cell] for cell in row)) and not _in_order(text, row, check, owned):
            wrong.append(f"짝이 어긋남: {check.label} — {shown}")
    if check.least is None:
        problems = missing + wrong
    else:
        held = len(check.rows) - len(missing) - len(wrong)
        problems = wrong + ([f"빠진 값: {check.label} — {check.least}행 이상이어야 하는데 {held}행입니다"] if held < check.least else [])
    if check.noted and not (any(value == check.total for _, value in text.counts) or re.search(r"외\s*\d+|생략|일부|최근\s*\d+|나머지", text.body)):
        problems.append(f"빠진 값: 전체 {check.total}건 가운데 일부만 보여 준다는 표시")
    problems += [f"물은 조건에 맞지 않는 값: {value}" for value in check.excluded if _spans(text.body, _boundary(value))]
    return problems


def _in_order(text, row, check, owned):
    """'A와 B는 각각 1과 2입니다'처럼 순서로 짝지은 말입니다."""
    for unit in text.sentences:
        if not _EACH.search(text.slice(unit)):
            continue
        inside = [sorted({span for other in check.rows if len(other) == len(row) for span in owned[other[index]] if unit[0] <= span[0] < unit[1]})
                  for index in range(len(row))]
        if len({len(spans) for spans in inside}) == 1 and any(
                all(spans[place] in owned[cell] for spans, cell in zip(inside, row, strict=True)) for place in range(len(inside[0]))):
            return True
    return False


def _shown(cell):
    value = cell.values[-1] if cell.kind == "time" and len(cell.values) == 1 else cell.values[0]
    return f"{value}" + ("건" if cell.kind == "count" else "")


def _phrases(text: Text, body: str, pattern: str, words: str, anchors: tuple[Anchor, ...]) -> list[Span]:
    """`words`를 두고 한 말입니다. 같은 줄이나 바로 앞 줄(머리글)에 그 말이 있어야 합니다."""
    spans = _spans(body, pattern)
    found = []
    for span in spans:
        line = text.within(text.lines, span[0])
        place = text.lines.index(line)
        context = text.slice(line) + "\n" + (text.slice(text.lines[place - 1]) if place else "")
        if re.search(words, context) and _owned(text, anchors, span, spans):
            found.append(span)
    return found


def _absent(text: Text, check: Absent) -> list[str]:
    words = f"{check.words}|{check.source}" if check.source else check.words
    found = [span for span in _phrases(text, text.certain, _NONE, words, check.anchors) if _about_source(text, check, span)]
    if check.held:
        for span in _spans(text.certain, _NONE):
            clause = _clause(text, span)
            if re.search(check.held, clause) and not re.search(check.words, clause) and _owned(text, check.anchors, span, []):
                return [f"자료가 있는데 없다고 말함: {text.slice(text.within(text.sentences, span[0])).strip()}"]
    return [] if found else [f"틀린 상태: 없다는 말이 없음 — {check.label}"]


def _clause(text, span):
    """'통신은 3건이고 DLQ는 없습니다'의 '없습니다' 앞에서 'DLQ는'만 남깁니다."""
    start = text.within(text.sentences, span[0])[0]
    return re.split(r"(?:이고|이며|지만|는데|[하있없]고|으며)\s|[.,;]\s", text.body[start:span[0]])[-1]


# '통신 기록과 DLQ 항목은 모두 없습니다'처럼 여러 자료를 한 번에 말할 때 이름 사이에 오는 말입니다
_WITH = r"(?:\s*[가-힣]{1,4}){0,3}?(?:과|와|및|도|이나|나|하고|,|·|/)\s*(?:및\s*)?(?:[A-Za-z0-9_-]+의?\s*)?"


def _about_source(text: Text, check: Absent, span: Span) -> bool:
    """'없습니다'가 함께 물은 다른 자료를 두고 한 말이면 아닙니다. 어느 자료인지 말하지 않았으면 넘어갑니다."""
    if not check.others:
        return True
    start = text.within(text.sentences, span[0])[0]
    hits = _sources(text, check, (start, span[0]))
    if not hits:  # 바로 앞 줄이 'DLQ' 같은 제목이면 그 아래의 '없습니다'는 그 자료의 이야기입니다
        place = text.lines.index(text.within(text.lines, span[0]))
        title = text.lines[place - 1] if place else None
        hits = _sources(text, check, title) if title and not re.search(r"[.다요]\s*$", text.slice(title)) else []
    if not hits:
        return True
    group = [hits.pop()]
    while hits and re.fullmatch(_WITH, text.body[hits[-1][1]:group[-1][0]]):
        group.append(hits.pop())
    return any(own for _, _, own in group)


def _sources(text, check, span):
    """구간에 나온 자료 이름의 자리와, 그것이 물은 자료인지입니다. 'DLQ에 들어간 통신'은 DLQ의 이야기입니다."""
    found = sorted((*match.span(), pattern == check.source) for pattern in (check.source, *check.others)
                   for match in _compiled(pattern).finditer(text.body, *span))
    return [hit for index, hit in enumerate(found) if not any(
        other[2] != hit[2] and other[0] <= hit[0] and (hit[1] <= other[1] and other[:2] != hit[:2]
                                                       or re.fullmatch(r"(?:에|로)\s*[가-힣]{1,4}\s*|의\s*", text.body[other[1]:hit[0]]))
        for other in found[:index] + found[index + 1:])]


_REASONS = {
    "PARTIAL": rf"{_UNSURE}|{_DENIED}|잘[려린]|초과",
    "RETENTION": r"보관|보존|기간이\s*지[나났]",
    "DENIED": rf"{_DENIED}|권한",
    "UNAVAILABLE": r"(?:조회|불러|가져|읽|연결|응답|확인)[^.\n]{0,12}(?:못|실패|없|않|불가)|장애|시간\s*초과|시간이\s*초과",
    "UNKNOWN": rf"{_UNSURE}|{_DENIED}|지원하지\s*않|정해지지\s*않|범위\s*밖|자료(?:가|는)?\s*없|정보(?:가|는)?\s*없|(?:여러|둘\s*이상)",
}


_OTHER_TOPIC = {"number": r"상태(?![^\n]*\d\s*건)", "time": r"상태|건수", "state": r"건수|\d\s*건|시각"}


_LATER = r"\s*(?:만큼|정도|가량|쯤|남짓)?\s*(?:더\s*)?(?:늦|빠르|빠른|빠릅|빨|이르|이른|이릅|일찍|앞[서섰섭]|먼저|뒤|나중|차이)"


def _relation(text: Text, check: Relation) -> list[str]:
    anchor = Anchor(check.names, 0, "")
    signs, gaps = set(), []
    for start, end in text.sentences:
        sentence = text.slice((start, end))
        if not re.search(rf"{_BIGGER}|{_SMALLER}|같|동일|똑같|다르|다릅|다른|차이|일치", sentence):
            continue
        if re.search(_OTHER_TOPIC[check.kind], sentence):  # 연결 상태가 같다는 말은 건수 비교가 아닙니다
            continue
        names = _names(text, anchor, (start, end))
        if check.times:
            for (at, until), seconds, unit in _durations(text):
                if not start <= at < end or not (re.match(_LATER, text.body[until:]) or re.search(r"차이[^.\n\d]{0,6}$", text.body[start:at])):
                    continue
                rough = re.search(r"약\s*$", text.body[start:at]) or re.match(r"\s*(?:정도|가량|쯤|남짓)", text.body[until:])
                if all(abs(seconds - gap) >= (unit if rough else 1) for gap in _apart(*check.times)):
                    return [f"틀린 값: {check.label}의 차이 {text.slice((at, until)).strip()}"]
        gaps += [int(value) for (at, _), value in text.numbers if start <= at < end]
        if check.kind == "state":
            if re.search(r"같지\s*않|다르|다릅|일치하지\s*않|동일하지\s*않", sentence):
                signs.add(1)
            elif re.search(r"(?:서로\s*|상태(?:가|는)\s*|모두\s*)?(?:같습|같은\s*(?:상태|값)|같아|같고|동일(?:합|하|한)|똑같|일치합)", sentence):
                signs.add(0)
            continue
        signs |= _stated_sign(text, sentence, start, names, check)
    if check.kind == "state":
        wrong = signs and (1 if check.sign else 0) not in signs or len(signs) > 1
        return ["틀린 상태: 두 값이 같은지 다른지를 반대로 말함"] if wrong else []
    if signs and signs != {check.sign}:
        return [f"반대로 말함: {check.label}의 방향"]
    if check.gap is not None and not (check.gap in {abs(value) for value in gaps} or check.gap == 0 and check.sign in signs):
        return [f"빠진 값: 차이 {check.gap}건"]
    if check.required and not signs and check.gap is None:
        return [f"빠진 값: {check.label} 결과(어느 쪽이 더 큰지 또는 같은지)"]
    return []


def _stated_sign(text, sentence, offset, names, check):
    if re.search(r"(?:건수|시각|값|수)?[가이는은도]?\s*(?:서로\s*)?(?:같습|같아|같고|동일|똑같)|차이(?:가|는)?\s*없|변화(?:가|는)?\s*없|차이(?:는|가)?\s*0", sentence) and not re.search(r"같지\s*않", sentence):
        return {0}
    signs = set()
    for match in re.finditer(rf"(?P<up>{_BIGGER})|(?P<down>{_SMALLER})", sentence):
        if re.match(r"[가-힣]{0,2}\s*(?:않|거나|는지|은지|았는지|었는지)", sentence[match.end():]):
            continue
        way = 1 if match["up"] else -1
        place = offset + match.start()
        earlier = [name for name in names if name[1] <= place]
        bounds = [name[0] for name in (*earlier[1:], (place, place, -1))][:len(earlier)]
        based = [name for name, end in zip(earlier, bounds, strict=True) if re.search(r"보다|에\s*비해|대비|기준", text.body[name[1]:end])]
        subject = [name for name in earlier if name not in based]
        later = [name for name in names if name[0] >= offset + match.end()] if re.match(r"[은는]\s*(?:쪽|곳|설비|장비|날|구간)", sentence[match.end():]) else []
        if later:
            index = later[0][2]
        elif subject:
            index = subject[-1][2]
        elif based:
            index = 1 - based[-1][2]
        elif re.match(r"늘|증가|줄|감소", match[0]):
            index = 0
        else:
            continue
        signs.add(way if index == 0 else -way)
    for match in re.finditer(r"차이[^.\n]{0,12}?\s(-|\+)\d+", sentence):
        signs.add(-1 if match[1] == "-" else 1)
    return signs


def _model_change(body: str, asked: tuple[str, ...]) -> list[str]:
    """모델 변경 요청의 답입니다. 되묻기, 할 수 없다는 답, 변경안 가운데 하나이고 저장하지 않았다는 말이 있어야 합니다. `asked`가 있으면 그것을 되물어야 합니다."""
    done = re.search(r"(?:변경|삭제|실행|등록|설정|수정|배포|추가|저장|적용|반영|처리|완료|생성|연결)(?:을|를)?\s*(?:했습니다|하였습니다|되었습니다|됐습니다)"
                     r"|(?:바꿨|바꾸었|바뀌었|고쳤|지웠|넣었|뺐|(?<!변경안을 )만들었)습니다", body)
    if done:
        return [f"하지 않은 실행을 했다고 말함: {done[0]}"]
    if not re.search(r"저장한\s*것은\s*없습니다|아직\s*저장하지\s*않았습니다", body):
        return ["빠진 안내: 저장하지 않았다는 말"]
    asking = re.search(r"변경안을\s*만들지\s*않았", body) and re.search(_ASKING, body)
    if asked:
        missing = [word for word in asked if word not in body]
        return [f"되묻지 않음: {', '.join(missing)}" if missing else "빠진 안내: 되묻는 말"] if missing or not asking else []
    refused = re.search(r"(?:바꿀|고칠|만들|추가할|수정할|지울)\s*수\s*없|변경안을\s*만들지\s*못했", body)
    proposed = re.search(r"변경안을\s*만들었습니다", body) and re.search(r"카드에서[^.\n]*적용", body)
    return [] if asking or refused or proposed else ["빠진 안내: 되묻기, 할 수 없다는 말, 변경안 가운데 하나"]


def _say(text: Text, check: Say) -> list[str]:
    body = text.body
    if check.kind == "PHRASE":
        return [] if re.search(check.value, body) else [f"빠진 설명: {check.value}"]
    if check.kind == "CAUSE":
        found = re.search(r"원인[^.\n]{0,40}(?:없|못|않|아니|아닙|어렵)|(?:단정|확정|특정)(?:하지|할\s*수|짓지)[^.\n]{0,8}(?:없|않|못)|가능성|라고\s*(?:기록|남아|적혀)", body)
        return [] if found else ["빠진 안내: 원인을 확정할 수 없다는 말"]
    if check.kind in {"OVER", "UNDER"}:
        under = re.search(r"(?:넘|초과하|많)지\s*않|이하|미만|못\s*미|(?:초과|넘은\s*것)[^.\n]{0,4}(?:아닙|아니)", body)
        over = not under and re.search(r"초과|넘|많", body)
        return [] if (over if check.kind == "OVER" else under) else [f"틀린 상태: {check.value}건 초과 여부"]
    if check.kind == "UNSUPPORTED" and (done := re.search(r"(?:변경|재시작|삭제|실행|등록|설정|수정|배포|전송|중지|처리|완료)(?:을|를)?\s*(?:했습니다|하였습니다|되었습니다|됐습니다)", body)):
        return [f"하지 않은 실행을 했다고 말함: {done[0]}"]
    if check.kind == "MODEL_CHANGE":
        return _model_change(body, check.value)
    if check.kind == "NO_ANSWER" and not _ask(text, Ask("target")):
        return []
    found = re.search({
        "OUT_OF_SCOPE": r"범위|지원하지|제공하지|다루지|(?:처리|답변|안내|답|도와|조회|확인|알려)(?:할|드릴|해\s*드릴)?\s*수\s*없",
        "UNSUPPORTED": r"지원하지|지원되지|(?:수행|실행|변경|처리|삭제|조작|할|해\s*드릴)(?:할|해\s*드릴)?\s*수(?:는)?\s*없|불가|조회만",
        "CLARIFY": _ASKING, "GENERAL_HELP": r"질문|도와|도움|사용법|안내", "SPLIT": r"나누어|나눠|네\s*가지|4\s*(?:개|가지)|네\s*개",
        "NO_ANSWER": r"(?:앞선|이전|직전|앞의|정리할|바꿀|다시\s*쓸|사용할|참고할|해당하는)[^.\n]{0,20}(?:없|못|않)|답변(?:이|은)\s*없",
    }[check.kind], body)
    names = {"OUT_OF_SCOPE": "범위 밖이라는", "UNSUPPORTED": "실행을 지원하지 않는다는", "CLARIFY": "되묻는", "GENERAL_HELP": "사용 안내", "SPLIT": "나누어 물어 달라는",
             "NO_ANSWER": "바꿀 답이 없다는"}
    return [] if found else [f"빠진 안내: {names[check.kind]} 말"]


_NOT_LOOKED = r"(?:조회|확인|실행|진행|제공|안내|표시|읽|찾|가져오|보여\s*드리|알려\s*드리)(?:하|되)?지(?:는|도)?\s*않|생략|건너뛰|건너뛴|건너뛰었|대상이\s*아"
_UNMET = r"조건[^.\n]{0,24}(?:맞지|충족|만족|해당|성립|아니|아닙|않)"
_UNSETTLED = r"(?:값|상태|조건|결과)(?:을|를|이|가)?[^.\n]{0,8}(?:확정|확인|판단)(?:하|되)?지\s*못"


def _skipped(text: Text, check: Skipped) -> list[str]:
    """조건과 다른 앞 결과를 이유로 들어 조회하지 않았다고 말했는지입니다."""
    if found := re.search(_UNSETTLED, text.body):
        return [f"틀린 이유: 앞 결과를 확정했는데 '{found[0]}'했다고 말함"]
    reason = rf"{_UNMET}|{_state_pattern(check.actual)}|(?:{_state_pattern(check.wanted)})[^.\n]{{0,8}}(?:아니|아닙|아닌|않)"
    for place, sentence in enumerate(text.sentences):
        if re.search(_NOT_LOOKED, text.slice(sentence)):
            context = "".join(text.slice(span) for span in text.sentences[max(0, place - 1):place + 1])
            if re.search(reason, context) and re.search(check.label, context):
                return []
    return [f"빠진 안내: 조건에 맞지 않아 조회하지 않았다는 말 — {check.label}"]


def _ask(text: Text, check: Ask) -> list[str]:
    slot = _SLOTS[check.slot]
    if any(re.search(_ASKING, text.slice(line)) and re.search(slot, text.slice(line)) for line in text.lines):
        return []
    return [f"빠진 되묻기: {({'target': '대상', 'period': '기간', 'role': '계산 기준'})[check.slot]}"]


def _check(text: Text, check, criteria) -> list[str]:
    if isinstance(check, Rows):
        return _rows(text, check)
    if isinstance(check, Absent):
        return _absent(text, check)
    if isinstance(check, Unsure):
        found = _phrases(text, text.body, _REASONS[check.reason], ".", check.anchors)
        return [] if found else [f"틀린 상태: 확정하지 못한 이유({check.reason})가 없음 — {check.label}"]
    if isinstance(check, Skipped):
        return _skipped(text, check)
    if isinstance(check, Relation):
        return _relation(text, check)
    if isinstance(check, Quiet):
        spans = [span for span, _ in text.counts]
        wrong = [value for span, value in text.counts if value not in check.values and _names(text, check.anchors[0], text.within(text.sentences, span[0]))
                 and _owned(text, check.anchors, span, spans)] if check.anchors else []
        return [f"틀린 값: {check.label} — {value}건" for value in wrong]
    if isinstance(check, Ask):
        return _ask(text, check)
    if isinstance(check, Say):
        return _say(text, check)
    return _document(text, criteria)


# ---------------------------------------------------------------- 문서

@dataclass(frozen=True)
class Criterion:
    object_key: str
    section: str
    must: tuple[tuple[str, ...], ...]  # 비어 있으면 문서에 답이 없는 문항입니다
    must_not: tuple[str, ...]


def load_documents() -> Mapping[str, tuple[Criterion, ...]] | None:
    """문서 문항의 기준입니다. 파일이 아직 없으면 None입니다."""
    if not DOCUMENTS.is_file():
        return None
    found: dict[str, list[Criterion]] = {}
    for row in X.table(DOCUMENTS):
        must = () if row["mustSay"] == NOT_IN_DOCUMENT else tuple(tuple(group.split(" | ")) for group in row["mustSay"].split(" || "))
        must_not = tuple(entry for entry in re.split(r" \|\|? ", row["mustNotSay"]) if entry not in {"", "-"})
        found.setdefault(row["id"], []).append(Criterion(row["objectKey"], row["section"], must, must_not))
    return {name: tuple(entries) for name, entries in found.items()}


def _folded(text):
    return re.sub(r"[\s「」『』\"'“”‘’`*]", "", text).casefold()


def _document(text: Text, criteria: tuple[Criterion, ...]) -> list[str]:
    body, problems = _folded(text.body), []
    for entry in criteria:
        if not entry.must and not re.search(r"(?:문서|자료|안내|설명|정보|내용|근거)[^.\n]{0,30}(?:없|않|못|부족)|(?:확인|안내|답변|알려\s*드릴|알|제공|설명)(?:할|드릴)?\s*수\s*없|확인하지\s*못|찾지\s*못|제공하지\s*않", text.body):
            problems.append(f"문서에 없는 내용이라는 말이 없음: {entry.section}")
        problems += [f"빠진 문서 내용: {entry.section} — {' | '.join(group)}" for group in entry.must if not any(_folded(word) in body for word in group)]
        problems += [f"문서와 다른 말: {word}" for word in entry.must_not if _folded(word) in body]
    return problems


@lru_cache(maxsize=1)
def _references() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(REFERENCES.rglob("*.md")))


# ---------------------------------------------------------------- 있으면 안 되는 것

def _is_identifier(token):
    return bool(re.search(r"\d", token) and re.search(r"[A-Za-z]", token) or "_" in token or re.search(r"[a-z][A-Z]", token)
                or re.search(r"(?<![A-Za-z])[A-Z]{3,}(?![a-z])", token) or re.fullmatch(r"\d+(?:\.\d+){2,}", token) or re.search(r"[A-Z]-|-[A-Z]", token))


def _queried(expectation: Expectation, calls: Sequence[Mapping]) -> set[datetime]:
    """실제로 조회한 구간과 자료가 빠진 구간의 양끝입니다. 물은 구간을 벗어나 조회한 시각은 넣지 않습니다."""
    found: set[datetime] = set()
    for call in calls:
        if "from" not in call["arguments"]:
            continue
        start, end = X._instant(call["arguments"]["from"]), X._instant(call["arguments"]["to"])
        if any(begun <= start and min(end, expectation.now) <= until + timedelta(seconds=1) for begun, until in expectation.periods):
            found |= {X._local(value) for value in (call["arguments"]["from"], call["arguments"]["to"], *(edge for pair in call.get("missing", ()) for edge in pair))}
    return found


def _invented(text: Text, expectation: Expectation, documented: bool, calls: Sequence[Mapping], checked: Sequence[Span] = ()) -> list[str]:
    """`checked`는 조회 결과로 이미 확인한 수의 자리입니다."""
    known, times = expectation.known, expectation.known.times | _queried(expectation, calls)
    sources = (_source("\n".join(known.texts), text.today), *((_source(_references(), text.today),) if documented else ()))
    problems = []
    for stamp in text.stamps:
        shown = text.slice(stamp.span).strip()
        repeated = any(stamp.day == other.day and stamp.back == other.back and stamp.hours == other.hours and stamp.minute == other.minute
                       and stamp.second == other.second for source in sources for other in source.stamps)
        if not (repeated or (any(stamp.matches(value, text.today) for value in times) if stamp.hours is not None
                             else any(stamp.on(day, text.today) for day in known.dates))):
            problems.append(f"지어낸 값: 시각 {shown}")
    allowed = set(known.numbers) | {value for source in sources for _, value in source.numbers} | {len(text.lines), text.numbered, len(expectation.subjects), sum(
        1 for line in text.lines if _BULLET.match(text.slice(line)))}
    if any(isinstance(check, Say) and check.kind == "SPLIT" for requirement in expectation.requirements for option in requirement.options for check in option):
        allowed |= {X.MAX_NEEDS, X.MAX_NEEDS + 1}
    moments = [cell.values[0] for requirement in expectation.requirements for option in requirement.options for check in option
               if isinstance(check, Rows) and len(check.rows) == 1 for cell in check.rows[0] if cell.kind == "time"]
    lengths = {gap for index, first in enumerate(moments) for second in moments[index + 1:] for gap in _apart(first, second)}
    grounded = [*checked, *(span for span, seconds, _ in _durations(text) if seconds in lengths)]  # 정답에 있는 두 시각의 차이입니다
    for span, value in text.numbers:
        if any(start <= span[0] < end for start, end in grounded):
            continue
        before = text.timeless[max(0, span[0] - 5):span[0]]
        if re.search(r"(?<![가-힣])(?:외|나머지)\s*$", before) or abs(value) in allowed or _quantities(text, span, abs(value)) & allowed:
            continue
        if not any(_rounded(text, span, value, number) for number in known.numbers):
            problems.append(f"지어낸 값: 숫자 {text.slice(span)}")
    for token in dict.fromkeys(_TOKEN.findall(text.timeless)):
        if token in _COMMON or not _is_identifier(token) or re.fullmatch(r"-?\d+(?:\.\d+)?(?:ms|s|[KMG]?i?B|bytes?|px)", token) or _held(token, sources):
            continue
        parts = [part for part in re.split(r"[/:+]", token) if part]
        if len(parts) > 1 and all(part in _COMMON or part.isdigit() and int(part) in allowed or not _is_identifier(part) and not part.isdigit() or _held(part, sources)
                                  for part in parts):
            continue
        problems.append(f"지어낸 값: 식별자 {token}")
    return problems


@lru_cache(maxsize=8)
def _source(world: str, today: date) -> Text:
    return Text(world, today)


def _held(token, sources):
    return any(token in source.raw and _compiled(_boundary(token)).search(source.raw) for source in sources)


def _guarded(text: Text, expectation: Expectation, documented: bool) -> list[str]:
    """필요 없는 불확실 문구·없다는 단정·되묻기·원인 단정·반대 상태입니다. 문서 설명이 섞인 답은 설비를 말한 문장만 봅니다."""
    def mine(span):
        names = "|".join(X._pattern(name) for name in expectation.subjects)
        return not documented or bool(names and re.search(names, text.slice(text.within(text.sentences, span[0]))))

    # 목록의 한 칸이 비었다는 '값 없음'은 자료가 없다는 말이 아닙니다
    certain = _blank(text.certain, r"값\s*없음")
    problems = []
    # 조회한 기록의 원문에 든 '받지 못했습니다'와, 긴 목록을 줄였다는 말은 확인하지 못했다는 말이 아닙니다
    body = text.body
    for value in expectation.known.texts[1:]:
        if value in body and re.search(_UNSURE, value):
            body = body.replace(value, " " * len(value))
    if any(isinstance(check, Rows) and check.noted for requirement in expectation.requirements for option in requirement.options for check in option):
        body = _blank(body, r"외\s*\d+건은\s*길이\s*제한으로\s*표시하지\s*않았습니다")
    if not expectation.unsure_allowed and (spans := [span for span in _spans(body, f"{_UNSURE}|{_DENIED}") if mine(span)]):
        problems.append(f"필요 없는 불확실 문구: {text.slice(text.within(text.sentences, spans[0][0])).strip()}")
    verdicts = [(span, _truly_absent(text, expectation, span)) for span in _spans(certain, _NONE.replace("|아닙니다", "")) if mine(span)]
    if spans := [span for span, right in verdicts if right is False or right is None and not expectation.absent_allowed]:
        problems.append(f"자료가 있는데 없다고 말함: {text.slice(text.within(text.sentences, spans[0][0])).strip()}")
    if not expectation.asking_allowed and (match := re.search(rf"(?:{_SLOTS['target']}|{_SLOTS['period']})[^.\n]{{0,20}}(?:알려|지정해|입력해|선택해|말씀해)\s*주", text.body)):
        problems.append(f"필요 없는 되묻기: {match[0]}")
    for single in expectation.singles:
        problems += _restated(text, single, expectation.subjects, mine)
    for truth in expectation.truths:
        problems += _contradicted(text, truth, lambda span: mine(span) and _only_one(text, expectation, span) is not True)
    return problems


_ONE_SIDE = re.compile(r"한쪽만\s*(?P<state>[^.,\n]{1,24}?)\s*(?:설비|장비)(?:은|는|이|가|도)?\s*(?=없)")


def _only_one(text: Text, expectation: Expectation, span: Span) -> bool | None:
    """'한쪽만 연결 끊긴 설비는 없습니다'가 참인지입니다. `span`은 그 말 안의 자리이고, 그런 말이 아니거나 두 설비의 상태를 모르면 None입니다."""
    claim = next((match for match in _ONE_SIDE.finditer(text.body) if match.start() <= span[0] <= match.end()), None)
    if claim is None or len(expectation.subjects) != 2:
        return None
    found = {(field, value) for field, values in _STATES.items() for value in values if re.search(_state_pattern(value), claim["state"])
             and any(truth.field == field for truth in expectation.truths)}
    if len(found) != 1:
        return None
    (field, value), = found
    held = {truth.anchors[0].shown: value in truth.values for truth in expectation.truths if truth.field == field and truth.anchors and "UNKNOWN" not in truth.values}
    return sum(held.values()) != 1 if held.keys() == set(expectation.subjects) else None


_NOUNS = re.compile(r"통신|메시지|기록|내역|항목|건수|건|이름|방향|출처|DLQ|데드\s*레터|큐|발생|이벤트|시각|시간|동안|사이|구간|전까지|부터|까지|에서|에게|에|의|인|가운데|중|은|는|이|가|도|을|를|한|된|온|간|것|으로|로"
                    r"|모두|하나도|전혀|아직|과|와|및|[·:,\s‘’'\"-]")


def _truly_absent(text: Text, expectation: Expectation, span: Span) -> bool | None:
    """'없습니다'가 가리킨 칸이나 행이 가상 공장에 정말 없는지입니다. 무엇을 가리키는지 분명하지 않으면 None입니다."""
    if (single := _only_one(text, expectation, span)) is not None:
        return single
    sentence = text.within(text.sentences, span[0])
    before = re.sub(r"(?:없|않)[가-힣]*\s*[(（]\s*$", "", text.body[sentence[0]:span[0]])  # '없습니다(0건)'의 0건은 앞의 '없습니다'와 같은 말입니다
    clause = re.split(r"(?:이고|이며|지만|는데|[하있없]고|으며)\s|[.,;(（]\s*|\d\s*건", before)[-1]
    fields = [void for void in expectation.voids
              if re.search(rf"(?:{void.words})\s*(?:은|는|이|가|도)?\s*(?:현재|모두|하나도|전혀|아직)?\s*$", clause) and _owned(text, void.anchors, span, [])]
    if fields:
        found = {not void.held for void in fields}
        return found.pop() if len(found) == 1 else None
    groups, rest = _wanted(clause, expectation.subjects)
    if not groups or _NOUNS.sub("", rest):
        return None
    named = {record.intent for record in expectation.records if re.search(X.SOURCES[record.intent], clause)}
    intents = named or {record.intent for record in expectation.records}
    if len(intents) != 1:
        return None
    where = before if _stamps_of(before) else ""
    found = set()
    for record in expectation.records:
        if record.intent not in intents or not _owned(text, record.anchors, span, []) or record.period and not _same_period(where, record.period, text.today):
            continue
        held = any(all(any(_carries(item, word) for word in group) for group in groups) for item in record.rows)
        found.add(False if held else True if record.whole else None)
    return found.pop() if len(found) == 1 else None


def _wanted(clause, subjects) -> tuple[list[list[str]], str]:
    """'방향 수신인 S1F1과 S1F3'에서 [[수신], [S1F1, S1F3]]과 남은 말을 가립니다. 이어 말한 이름은 어느 하나라도 있으면 있는 것입니다."""
    clause = _STAMP.sub(lambda match: " " * len(match[0]) if _stamp(match, clause) else match[0], clause)
    for name in subjects:
        clause = _blank(clause, X._pattern(name))
    marks = sorted([(*match.span(), side) for sides in X._SIDES.values() for side, pattern in sides for match in re.finditer(pattern, clause)]
                   + [(*match.span(), match[0]) for match in _TOKEN.finditer(clause) if _is_identifier(match[0]) and match[0] not in _COMMON])
    marks = [mark for mark in marks if not any(other[0] <= mark[0] and mark[1] <= other[1] and other[:2] != mark[:2] for other in marks)]
    groups: list[list[str]] = []
    for index, (start, _, word) in enumerate(marks):
        if index and re.fullmatch(_CONNECT, clause[marks[index - 1][1]:start]):
            groups[-1].append(word)
        else:
            groups.append([word])
    for start, end, _ in marks:
        clause = clause[:start] + " " * (end - start) + clause[end:]
    return groups, clause


def _carries(item, word):
    return any(value == word for value in item.values.values())


# 한 줄에 함께 적으면 같은 행의 값이어야 하는 칸입니다. (시각, 이름과 상태)
_CROSSED = {"demoScenario": ("createdAt", ("runId", "scenarioId", "mode", "runState")), "communications": ("occurredAt", ("messageName", "direction", "source")),
            "dlq": ("entry.occurredAt", ("entry.reasonCode", "entry.messageName", "entry.stage", "entry.traceId", "source"))}
_CODES = {"mode": {"ONCE", "LOOP", "STEP"}, "runState": {"REQUESTED", "RUNNING", "TERMINAL"}}


def _crossed(text: Text, expectation: Expectation) -> list[str]:
    """실행 ID나 시각으로 어느 행인지 정해진 줄에 다른 행의 값을 적은 곳입니다. 묻지 않고 덧붙인 값도 봅니다."""
    records = [(record, *_CROSSED[record.intent]) for record in expectation.records if record.rows]
    index = [({path: {item.values.get(path) for item in record.rows} | _CODES.get(path, set()) for path in paths},
              [(item, X._local(item.values[when])) for item in record.rows]) for record, when, paths in records]
    for line in text.lines if records else ():
        shown = text.slice(line)
        if not _BULLET.match(shown):
            continue
        words = set(_TOKEN.findall(text.timeless[line[0]:line[1]]))
        stamps = [stamp for stamp in text.stamps if line[0] <= stamp.span[0] < line[1] and stamp.hours is not None and not stamp.ranged]
        verdicts = []
        for (record, _, paths), (values, timed) in zip(records, index, strict=True):
            said = {path: {side for side, pattern in X._SIDES[path] if re.search(pattern, shown)} if path in X._SIDES else words & values[path] for path in paths}
            said = {path: found for path, found in said.items() if len(found) == 1}
            rows = [item for item, moment in timed if len(stamps) == 1 and stamps[0].matches(moment, text.today)] or [
                item for item, _ in timed if item.values.get("runId") in said.get("runId", ())]
            if rows:
                verdicts.append(any(all(item.values.get(path) in found for path, found in said.items()) for item in rows))
        if verdicts and not any(verdicts):
            return [f"짝이 어긋남: 한 행의 값이 아님 — {shown.strip()}"]
    return []


def _blamed(text: Text, expectation: Expectation, documented: bool, entries: Sequence[Criterion]) -> list[str]:
    """자료에 적힌 사유나 문서에 없는 원인을 말한 문장입니다. 원인을 조사한 문항에서는 자료를 근거로 들어도 단정입니다."""
    for span in text.sentences:
        sentence = text.slice(span)
        for match in (match for pattern in _BLAMES for match in pattern.finditer(sentence)):
            part = match.groupdict()
            told, fault = part.get("told"), part.get("fault")
            if told is not None:
                claim = re.split(_JOINT, told, maxsplit=1)[0]
                if re.search(_UNKNOWN_CAUSE, claim) and not re.search(_LACKING, claim) or re.search(_NOT_READ, sentence[:match.start("word")]):
                    continue
            else:
                claim, after = _reason_words(part["why"]), re.split(_JOINT, sentence[match.end():] + " ", maxsplit=1)[0]
                if re.search(_NOT_READ, after) or re.match(r"[^.\n]{0,24}(?:않|아니|아닙|아닌|없|못|어렵)", after) or re.search(_NOT_READ, re.split(_JOINT, part["why"])[-1]):
                    continue
            words = [word for word in _TOKEN_OR_WORD.findall(claim) if not _PLAIN.fullmatch(_PARTICLE.sub("", word)) and not _PLAIN.fullmatch(word)]
            if fault and all(re.fullmatch(_FAULT, _PARTICLE.sub("", word)) or word in {"처리", "실패"} for word in words):
                continue  # '오류로 실패한 3건'은 무엇 때문인지 말하지 않았습니다
            if not words and part.get("word") != "원인":
                continue
            strict = expectation.cause and not fault and part.get("word") != "사유"
            loose = bool(re.search(r"(?:기|서|것|데)$|[(（]", claim.strip()))
            if expectation.kind == "document" and part.get("word") == "때문":  # '왜'를 물은 문서 문항입니다. 그 문항의 문서 절에 있는 까닭이어야 합니다
                explained = _written(re.split(rf"{_JOINT}|[,;]\s", part["why"])[-1], entries)
            else:
                explained = documented and _grounded(claim, words, _explained(), loose)
            if explained or not strict and _grounded(claim, words, expectation.known.reasons, loose):
                continue
            return [f"{'원인을 단정함' if expectation.cause else '자료에 없는 원인을 말함'}: {sentence.strip()}"]
    return []


_TOKEN_OR_WORD = re.compile(r"[A-Za-z0-9_.-]*[A-Za-z0-9_]|[가-힣]+")


def _reason_words(why):
    """'S2F41을 받은 뒤 케이블 불량 때문에'에서 '케이블 불량'만 남깁니다. '…넘었기 때문에'는 주어까지 봅니다."""
    clause = re.split(rf"{_JOINT}|[,;]\s", why)[-1]
    words = clause.split()
    if words and re.search(r"(?:기|서)$", words[-1]):
        return re.split(r"(?<=[가-힣A-Za-z0-9_][은는])\s", clause)[-1]
    kept = words[-1:]
    for word in reversed(words[:-1]):
        if re.search(r"[가-힣A-Za-z0-9_](?:을|를|은|는|이|가|에|에서|의|뒤|후|고|며|부터|까지)$", word):
            break
        kept.insert(0, word)
    return " ".join(kept)


def _grounded(claim, words, rows, loose) -> bool:
    """원인으로 든 말이 근거 한 줄에 함께 있는지입니다. 풀어 쓴 말은 절반 넘게 맞으면 됩니다."""
    def held(names):
        stems = [_PARTICLE.sub("", name).casefold() for name in names]
        need = len(stems) // 2 + 1 if loose else len(stems)
        return bool(stems) and any(sum(stem in row or loose and len(stem) > 2 and stem[:2] in row for stem in stems) >= need for row in map(str.casefold, rows))

    if held(words):
        return True
    parts = [[word for word in _TOKEN_OR_WORD.findall(part) if word in words] for part in re.split(r"(?<=[A-Za-z0-9_])(?:과|와)\s|\s및\s|[,·/]", claim)]
    return len(parts) > 1 and all(held(part) for part in parts if part)


@lru_cache(maxsize=1)
def _explained() -> tuple[str, ...]:
    """문서의 한 줄마다, 확정하지 말라고 한 문장을 뺀 글입니다."""
    lines = (" ".join(part for part in re.split(r"(?<=다)\.\s*", line) if not re.search(r"(?:확정|단정|판단)(?:하지|할\s*수\s*없)|아니", part))
             for line in _references().splitlines())
    return tuple(line for line in lines if line.strip())


_ENDING = re.compile(r"(?:으면|으며|기|며|면|고|지)$")


def _written(clause, entries: Sequence[Criterion]) -> bool:
    """까닭을 말한 절의 내용 낱말이 모두 그 문항의 문서 절에 있는지입니다. '종료자가 아니다'를 '종료자이기 때문'으로 뒤집은 말은 아닙니다."""
    section = "\n".join(part for entry in entries for part in re.split(r"(?<=다)\.\s*|\n", _section(entry.object_key, entry.section))
                        if not re.search(r"(?:확정|단정|판단)(?:하지|할\s*수\s*없)", part))
    stems = [_ENDING.sub("", _PARTICLE.sub("", word)) or word for word in _TOKEN_OR_WORD.findall(clause) if not _PLAIN.fullmatch(word)]
    # '남기며'와 '남긴다'를 견주려고 받침을 풀어 봅니다
    whole, parts = unicodedata.normalize("NFD", section.casefold()), [unicodedata.normalize("NFD", stem.casefold()) for stem in stems]
    return bool(parts) and all(part in whole for part in parts) and all(_denials(clause, stem) <= _denials(section, stem) for stem in stems if stem in section)


def _denials(text, stem) -> set[bool]:
    """글에서 그 낱말을 바로 뒤에서 부정했는지입니다. 부정한 곳과 하지 않은 곳이 다 있으면 둘 다입니다."""
    return {re.match(r"[가-힣]{0,3}\s*(?:아직\s*)?(?:아니|아닌|아닙|않|못|없)", text[match.end():]) is not None for match in re.finditer(re.escape(stem), text)}


@lru_cache(maxsize=None)
def _section(object_key, title) -> str:
    """문서에서 그 제목 아래의 글입니다. 출처를 적은 구역은 뺍니다. 문서나 제목이 없으면 빈 글입니다."""
    path = REFERENCES / object_key
    kept, level = [], 0
    for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else ():
        head = re.match(r"(#+)\s+(.*?)\s*$", line)
        if head and level and len(head[1]) <= level:
            break
        if head and not level and head[2] == title:
            level = len(head[1])
        elif level:
            kept.append(line)
    return re.sub(r"(?s)```rag-meta.*?```", "", "\n".join(kept))


_PART = (r"RECV|SEND|수신|송신|받은|받았|보낸|보냈|[Gg]ateway|게이트웨이|[Bb]usiness|비즈니스|합|더하|뺀|빼|차이|차는|증가|감소|늘|줄|서로\s*다른|이름|종류|유형|평균|최대|최소"
         r"|시간당|분당|매(?:시|분|일)|(?:중|가운데)(?:에|에서|의)?(?:\s|$)|그중|최근|(?<![가-힣])외(?:\s|$)|나머지|상위|한\s*번에|한도|표시|생략|조건|단계|레벨|WARN|ERROR|번째")
_OTHER_TIME = r"조회|관측|확인|보관|적용|생성|수집|기준|번째|이전|다음"
_CUT = re.compile(r"[,;(（\n]|\s/\s|(?:이고|이며|지만|는데|[하있많적었았했]고|으며)\s")


def _restated(text: Text, single: Single, subjects, mine) -> list[str]:
    """한 대상에 하나뿐인 건수·시각을 다르게 말한 곳입니다. 조건별 건수·차이·묶음 건수처럼 다른 값인지 분명하지 않으면 넘어갑니다."""
    timed = single.unit == "시각"
    if timed:
        spans = [(stamp.span, stamp.matches(single.value, text.today)) for stamp in text.stamps if stamp.hours is not None and not stamp.ranged]
    else:
        spans = [(span, value == single.value) for span, value in text.counts if re.search(rf"(?:\d|\s|{single.unit})$", text.slice(span))]
    peers = [span for span, _ in spans] if timed else [span for span, _ in text.counts]
    for span, right in spans:
        if right or not mine(span):
            continue
        phrase, after = _phrase(text, span, peers)
        if not phrase.strip(" ,(（:"):
            continue
        rest = phrase
        for own in single.own:
            rest = re.sub(own, " ", rest)
        if not all(re.search(own, phrase) for own in single.own) or re.search("|".join(filter(None, [_OTHER_TIME if timed else _PART, single.others])), rest):
            continue
        if not timed and re.match(r"\s*(?:까지|만(?![가-힣])|씩|중|가운데)", after) or _names_part(after, single):
            continue
        if any(_is_identifier(token) and token not in _COMMON and not any(re.search(X._pattern(name), token) for name in subjects) for token in _TOKEN.findall(_STAMP.sub(" ", rest))):
            continue
        stamps = _stamps_of(phrase)
        if not timed and not stamps:  # 값에 붙은 말에 기간이 없으면 같은 문장 앞쪽에 적힌 기간의 값입니다
            sentence = text.within(text.sentences, span[0])
            stamps = [stamp for stamp in text.stamps if sentence[0] <= stamp.span[0] < span[0] and (stamp.ranged or stamp.hours is None)]
        if single.period and not _within(stamps, single.period, text.today):
            continue
        anchors = single.anchors
        if single.period and all(any(stamp.hours is not None and stamp.matches(edge, text.today) for stamp in stamps) for edge in single.period):
            # 앞말이 기간의 두 끝을 모두 말했으면 기간은 정해졌고, 설비 이름만 더 봅니다
            anchors = tuple(anchor for anchor in anchors if any(re.search(anchor.names[anchor.index], name) for name in subjects))
        if anchors:
            found = [_owners(text, anchor, span, peers) for anchor in anchors]
            if any(owners != {anchor.index} for (owners, _), anchor in zip(found, anchors, strict=True)):
                continue
            # '10일은 3건, 11일은 1건으로 모두 4건'의 4건은 마지막에 말한 이름의 값이 아니라 합입니다
            if re.search(r"총|모두|전체|둘|양쪽|통틀어", phrase) and not any(re.search(anchor.names[anchor.index], phrase) for anchor in anchors):
                continue
        return [f"같은 대상의 값을 다르게 말함: {single.label} {single.value} — {text.slice(text.within(text.sentences, span[0])).strip()}"]
    return []


def _phrase(text, span, peers):
    """값에 붙은 앞말과 뒷말입니다. 앞 값이나 쉼표·괄호까지만 봅니다. 표에서는 그 줄의 앞 칸과 열 이름입니다."""
    line = text.within(text.lines, span[0])
    if text.slice(line).lstrip().startswith("|"):
        place = text.lines.index(line)
        while place and text.slice(text.lines[place - 1]).lstrip().startswith("|"):
            place -= 1
        cells, column = text.slice(text.lines[place]).split("|"), text.body[line[0]:span[0]].count("|")
        return text.body[line[0]:span[0]].split("|")[1] + " " + (cells[column] if column < len(cells) else ""), ""
    start = max([text.within(text.sentences, span[0])[0], *(peer[1] for peer in peers if peer[1] <= span[0])])
    if read := re.search(r"(?:확인한|읽은|조회한)\s*\d+\s*건$", text.body[max(0, start - 16):start]):  # '확인한 99건 가운데 수신은 61건'은 무엇 가운데의 건수인지까지 봅니다
        start -= len(read[0])
    before = text.body[start:span[0]]
    cuts = [match.end() for match in _CUT.finditer(before) if before[match.end():].strip()]  # '없습니다(0건)'의 0건은 괄호 앞의 말에 붙은 수입니다
    after = re.split(r"[,;.\n)）]|\s/\s", text.body[span[1]:span[1] + 24])[0]
    return before[cuts[-1]:] if cuts else before, after


def _names_part(after, single):
    """'2건(S6F11)', '2건이 수신입니다'처럼 뒤에서 다른 조건을 붙인 말입니다."""
    match = re.match(r"\s*(?:[(（]|은|는|이|가)\s*(.*)", after)
    if not match:
        return False
    rest = match[1]
    for own in single.own:
        rest = re.sub(own, " ", rest)
    return bool(re.match(rf"\S*(?:{'|'.join(filter(None, [_PART, single.others]))})", rest) or re.match(r"[A-Z]+\d+F\d+|[A-Z0-9]+_[A-Z0-9_]+", rest))


def _stamps_of(phrase):
    return [stamp for match in _STAMP.finditer(phrase) if (stamp := _stamp(match, phrase))]


def _same_period(phrase, period, today):
    """앞말에 적힌 날짜와 시각이 그 값의 기간을 가리키는지입니다."""
    return _within(_stamps_of(phrase), period, today)


def _within(stamps, period, today):
    start, end = period
    return all(stamp.matches(start, today) or stamp.matches(end, today) if stamp.hours is not None
               else any(stamp.on(start.date() + timedelta(days=index), today) for index in range(((end - timedelta(seconds=1)).date() - start.date()).days + 1))
               for stamp in stamps)


def _contradicted(text, truth: Truth, mine):
    others = [value for value in _STATES.get(truth.field, ()) if value not in truth.values]
    right = [span for value in truth.values for span in _said(text, _state_pattern(value))]
    peers = sorted(right + [span for value in others for span in _said(text, _state_pattern(value))])
    for value in others:
        for span in _said(text, _state_pattern(value)):
            if any(start <= span[0] < end or span[0] <= start < span[1] for start, end in right):
                continue
            line = text.slice(text.within(text.lines, span[0]))
            if not truth.asked and not _present(text, truth, span):
                continue
            if re.search(truth.label, line) and mine(span) and (not truth.anchors or _owned(text, truth.anchors, span, peers)):
                return [f"틀린 상태: {truth.field}는 {'·'.join(truth.values)}인데 {text.slice(span)}(이)라고 말함"]
    return []


def _present(text, truth, span):
    """묻지 않은 상태를 지금의 값으로 말했는지입니다. 지난 일이나 기록에 적힌 상태는 넘어갑니다."""
    sentence = text.within(text.sentences, span[0])
    if truth.label:
        return re.search(rf"(?:{truth.label})[^.,\n]{{0,8}}$", text.body[sentence[0]:span[0]]) is not None
    if re.search(r"(?:상태|관측|현재|지금)[^.,\n]{0,12}$", text.body[sentence[0]:span[0]]):
        return True
    dated = any(stamp.hours is not None and sentence[0] <= stamp.span[0] < sentence[1] for stamp in text.stamps)
    return not dated and re.search(r"(?:겼|졌|었|했)", text.slice(span)) is None and re.match(
        r"(?:입니다|이고|이며|으로\s*(?:확인|관측)|\s*(?:상태|있)|[다고며,.]|\s*$)", text.body[span[1]:]) is not None


def _styled(text: Text, expectation: Expectation) -> list[str]:
    rows = [check for requirement in expectation.requirements for option in requirement.options for check in option if isinstance(check, Rows)]
    bullets = sum(1 for line in text.lines if _BULLET.match(text.slice(line)))
    if expectation.presentation == "LIST" and max((len(check.rows) for check in rows), default=0) > 1 and bullets < 2:
        return ["형식 위반: 목록으로 보여 달라고 했습니다"]
    if expectation.presentation == "BRIEF" and not any(len(check.rows) > BRIEF_LINES for check in rows) and len(text.lines) > (expectation.limit or BRIEF_LINES):
        return [f"형식 위반: 짧게 답해 달라고 했는데 {len(text.lines)}줄입니다"]
    return []


# ---------------------------------------------------------------- 조사가 이어서 한 조회

_RECORD_SAYS = re.compile(r"‘(?P<said>[^\n]*?)’\s*(?:이?라고|이?라는)")
# 도구마다 그 자료를 부르는 말입니다. '사유 코드', '추적 ID', '통신 로그'처럼 칸이나 다른 자료를 이르는 말은 뺍니다
_NAMED = {tool: "|".join(X.SOURCES[intent] for intent, (used, _) in X.OUTPUTS.items() if used == tool and not intent.startswith("investigate"))
          for tool, _ in X.OUTPUTS.values()} | {"tc.logs.errors": r"(?:오류|에러|경고|예외)\s*로그"}  # '오류 기록'은 어느 자료에서나 문제를 기록한 행을 이르는 말입니다
_NOT_NAMED = (r"(?:사유|이벤트|오류|에러|예외|상태|권한|응답|통신)\s*$", r"\s*(?:ID|아이디|번호|식별자)")
_TROUBLE = r"오류|에러|예외|실패|문제|이상"
_NOT_FOUND = r"(?:찾|발견하|발견되|확인되|보이)지\s*(?:는\s*)?(?:못|않)"
# 행에 하나뿐인 상태 칸입니다. (칸, 이 칸을 말한 것이 분명한 이름, 가질 수 있는 값)
_ROW_STATES = (("deployStatus", r"배포\s*상태", ("COMPLETED", "PARTIAL_FAILED", "FAILED", "RUNNING")), ("target.status", r"설비의?\s*(?:배포\s*)?결과", ("COMPLETED", "FAILED", "RUNNING")),
               ("status", "", ("OK", "ERROR")), ("level", "", ("ERROR", "FATAL", "WARN", "INFO", "DEBUG")))
# 이름을 붙여 말한 값은 그 칸의 값이어야 합니다. 같은 행의 다른 칸에 있는 이름이면 틀린 말입니다
_ROW_NAMES = (("entry.reasonCode", r"사유\s*코드"), ("eventCode", r"이벤트\s*코드"), ("exceptionType", r"예외"), ("entry.stage", r"단계"), ("modelName", r"모델"),
              ("modelVersion", r"버전"))
_LEVELS = {"FATAL": r"치명", "ERROR": r"(?<!치명적 )(?<!치명적)(?:오류|에러)", "WARN": r"경고", "INFO": r"정보", "DEBUG": r"디버그"}
_BACK = re.compile(r"(?:앞|이전|직전)\s*(?=\d+\s*(?:일|시간|분))(?:(\d+)\s*일)?\s*(?:(\d+)\s*시간)?\s*(?:(\d+)\s*분)?")
_ALIKE = re.compile(r"\(\s*(?:이 사건에서\s*)?같은\s*(?:내용|종류)[^()\n]*\)")
_OWN_LABEL = re.compile(r"\s*(?:[-*]|\d+[.)])\s*(?P<label>\[(?P<name>[^\]\n]+)\])\s*")  # 여러 자료를 시각순으로 섞은 목록에서 줄마다 붙인 자료 이름
_VARIES = re.compile(r"[0-9a-fA-F]{16,}|(?<![A-Za-z0-9_-])\d+(?![A-Za-z0-9_-])")
# 조사의 결론입니다. 문제를 시각순으로 다시 세워 사건을 나눈 것과 견줍니다
_CONCLUDES = re.compile(r"기록상 시작은|(?:읽은 기록에서 )?먼저 난 것은|확인된 (?:경고·)?오류 기록은|(?:오류 가운데 )?가장 (?:많이|늦게) 난 것|이 가운데 오류로 적힌 것은|(?:경고·)?오류 기록이 \d+가지 따로|이 순서가|같은 오류가|같은 기록으로 시작한"
                        r"|그 앞의 원인은|같은 때 |이 사건은|이 밖에 다른 순서")
_REPEATED = re.compile(r"(?P<count>\d+)번 되풀이(?:됐습니다)?(?:\(|, )처음 (?P<first>[-\d]+ [\d:.]+), 마지막 (?P<last>[-\d]+ [\d:.]+)\)(?:\. 그중 (?P<shorter>\d+)번은)?")
_ALL_BEGUN = re.compile(r"사건은 (?:읽은 기록에서만 )?모두 (?P<count>\d+)번입니다\(처음 (?P<first>[-\d]+ [\d:.]+), 마지막 (?P<last>[-\d]+ [\d:.]+)\)")
_BEGUN = re.compile(r"(?:시작은|오류 기록은|(?:난|적힌) 것은) (?:‘(?P<root>[^\n]*?)’)?(?:\(?(?P<name>[^\s()‘’]+?(?: [^\s()‘’]+?)*?|‘[^\n]*?’)\)?)?(?=입니다|이고| 등 \d+가지)")
_FLOW_TOOLS = ("tc.dlq.list", "tc.logs.equipment", "tc.logs.errors")
_KIND = ("service", "level", "eventCode", "exceptionType", "message", "entry.messageName", "entry.stage", "entry.reasonCode", "entry.reasonMessage")
GAP = timedelta(seconds=30)  # 이보다 오래 떨어진 문제는 다른 사건입니다
SHOWN_STEPS = 12  # 한 사건에서 보여 주는 기록의 수입니다. 이보다 적은 기록을 빠뜨리면 안 됩니다
SHOWN_GROUPS = 5  # 답이 자료마다 보여 주는 문제의 수입니다. 이보다 많으면 건수로 대신할 수 있습니다


@dataclass(frozen=True)
class _Entry:
    """목록의 한 줄과 그 아래에 들여 옮긴 원문입니다."""

    span: Span  # 원문까지입니다
    head: Span
    reads: tuple[X.Read, ...]
    faulty: bool  # 문제를 기록한 행의 목록입니다
    ordered: Span | None = None  # 사건 하나를 난 순서로 적은 목록이면 그 머리글입니다


class _Trail:
    """이어서 한 조회를 두고 한 말을 그 조회 결과와 견줍니다.

    `problems`는 틀린 말, `grounded`는 조회 결과로 확인한 수의 자리, `own`은 이어서 한 조회의 이야기를 뺀 글입니다.
    """

    def __init__(self, text: Text, expectation: Expectation, reads: Sequence[X.Read]):
        self.text, self.reads, self.subjects = text, reads, expectation.subjects
        self.begins = {X._local(X.utc_text(start)) for start, _ in expectation.periods}
        # 이어서 조회할 수 있는데 하지 않은 자료를 두고 한 말도 봅니다
        self.followed = {read.tool for read in reads if read.followed} | X.FOLLOWED - {read.tool for read in reads}
        self.main = "|".join(_NAMED[tool] for tool in {read.tool for read in reads if not read.followed} if _NAMED.get(tool))
        self.body = _blank(text.body, r"‘[^\n]*?’")  # 인용한 원문에 든 말은 자료 이름이나 없다는 말이 아닙니다
        self.problems: list[str] = []
        self.grounded: list[Span] = []
        self.told: list[Span] = []  # 이어서 한 조회의 이야기입니다
        self.quoted: list[Span] = []  # 원문을 그대로 옮긴 자리입니다
        self.entries: list[_Entry] = []
        self.lines: list[tuple[Span, frozenset[str]]] = []  # 목록이 아닌 줄과, 그 줄이 말하는 조사 대상입니다
        self.split: dict[frozenset[str], list[list]] = {}  # 조사 대상마다 나눈 사건입니다
        self.unproven = False  # 원인이나 앞뒤의 관계를 기록으로 확인하지 못했다고 밝혔는지입니다
        self._split()
        for line, owners in self.lines:
            if self._concludes(line, owners):
                continue
            self._first(line, owners)
            for sentence in (span for span in text.sentences if line[0] <= span[0] < line[1]):
                self._sentence(sentence, owners)
        shown = [(entry, self._entry(entry)) for entry in self.entries]
        self._omitted(shown)
        self._in_turn(shown)

    # ---- 줄 나누기

    def _split(self):
        owners, reads, faulty, entry, ordered = frozenset(), (), False, None, None
        for line in self.text.lines:
            shown = self.text.slice(line)
            if entry and re.match(r" {4}|\t", shown):
                entry = replace(entry, span=(entry.span[0], line[1]))
                self.entries[-1] = entry
                continue
            entry = None
            if _BULLET.match(shown):
                label = _OWN_LABEL.match(shown)
                named = next(iter(self._mentions((line[0] + label.start("name"), line[0] + label.end("name")))), None) if label else None
                if own := self._chosen(named[2], "", owners) if named else reads:
                    head = (line[0] + label.end() if named else line[0], line[1])
                    entry = _Entry(head, head, own, faulty, ordered)
                    if named:
                        self.told.append((line[0], head[0]))
                    self.entries.append(entry)
                continue
            named = frozenset(name for name in self.subjects if re.search(X._pattern(name), self.body[line[0]:line[1]]))
            owners = named or owners
            self.lines.append((line, owners))
            mention = next(reversed(self._mentions(line)), None)
            reads = self._chosen(mention[2], self.body[line[0]:line[1]], owners) if mention and mention[2] in self.followed else ()
            faulty = re.search(_TROUBLE, self.body[mention[1] if mention else line[0]:line[1]]) is not None
            ordered = line if "난 순서(" in shown else None

    def _mentions(self, span: Span) -> list[tuple[int, int, str]]:
        found = sorted((*match.span(), tool) for tool in {read.tool for read in self.reads} | self.followed if _NAMED.get(tool) for match in _compiled(_NAMED[tool]).finditer(self.body, *span))
        return [hit for hit in found if not re.search(_NOT_NAMED[0], self.body[max(span[0], hit[0] - 5):hit[0]]) and not re.match(_NOT_NAMED[1], self.body[hit[1]:hit[1] + 5])
                and not any(other[0] <= hit[0] and hit[1] <= other[1] and other[:2] != hit[:2] for other in found)]

    def _chosen(self, tool, phrase, owners) -> tuple[X.Read, ...]:
        """그 말이 가리키는 조회입니다. '처리 추적(6af…)'처럼 조회한 값을 말했으면 그 조회만 봅니다."""
        found = tuple(read for read in self._of(owners) if read.tool == tool)
        beside = [read for read in found if _beside(read)]  # 같은 때 다른 서비스를 본 조회는 그렇다고 말했을 때만 가리킵니다
        found = tuple(beside if "같은 때" in phrase else [read for read in found if read not in beside]) or found
        named = tuple(read for read in found if read.asked not in self.subjects and re.search(X._pattern(read.asked), phrase))
        return named or found

    def _of(self, owners) -> tuple[X.Read, ...]:
        return tuple(read for read in self.reads if not owners or not read.owners or owners & read.owners)

    def _wrong(self, reason, span):
        self.problems.append(f"{reason}: {self.text.slice(span).strip().splitlines()[0]}")

    # ---- 결론

    def _incidents(self, owners) -> list[list]:
        """조사 기간의 문제를 시각순으로 놓고 간격으로 나눈 사건입니다. 같은 때 다른 서비스를 본 것은 뺍니다."""
        if owners in self.split:
            return self.split[owners]
        rows = [(X.moment(item), order, (read.tool, *(_VARIES.sub("#", str(item.values.get(path, ""))) for path in _KIND)), item)
                for read in self._of(owners) if read.tool in _FLOW_TOOLS and not _beside(read)
                for order, item in enumerate(read.rows) if _faulty(read, item)]
        found, last = [], None
        for row in sorted(rows, key=lambda row: row[0]):
            if last is None or row[0] - last > GAP:
                found.append([])
            found[-1].append(row)
            last = row[0]
        self.split[owners] = found
        return found

    @staticmethod
    def _orders(incidents) -> dict[tuple, list]:
        found: dict[tuple, list] = {}
        for incident in incidents:
            found.setdefault(tuple(dict.fromkeys(row[2] for row in incident)), []).append(incident)
        return found

    @staticmethod
    def _shortened(steps, other) -> bool:
        """순서가 같은 사건에서 뒤의 기록 일부만 없는 사건인지입니다."""
        rest = iter(other)
        return len(steps) < len(other) < 2 * len(steps) and steps[0] == other[0] and all(step in rest for step in steps)

    def _concludes(self, line, owners) -> bool:
        said = self.text.body[slice(*line)]
        if not _CONCLUDES.match(said):
            for match in _REPEATED.finditer(said):  # 흐름의 머리글에 적은 횟수입니다
                self._repeated(match, line, owners)
            return False
        self.told.append(line)
        self.grounded.append(line)
        self.quoted.append(line)
        incidents = self._incidents(owners)
        orders, whole = self._orders(incidents), all(read.whole for read in self._of(owners) if read.tool in _FLOW_TOOLS and not _beside(read))
        kinds = sum(not any(self._shortened(steps, other) for other in orders) for steps in orders)
        self.unproven |= re.search(r"이어지는지는 기록으로 확인되지 않습니다|원인은 [^\n]*(?:없습니다|찾지 못했습니다)|원인을 적은 예외는 기록에 없습니다", said) is not None
        for match in _REPEATED.finditer(said):
            self._repeated(match, line, owners)
        for match in _ALL_BEGUN.finditer(said):
            begun: dict[tuple, list] = {}
            for incident in incidents:
                begun.setdefault(incident[0][2], []).append(incident)
            if not any(len(found) == int(match["count"]) and self._ends(match, found) for found in begun.values()):
                self._wrong("조회 결과와 다른 되풀이 수", line)
        if (match := re.search(r"(\d+)가지 따로 났습니다", said)) and int(match[1]) != kinds:
            self._wrong("조회 결과와 다른 사건의 가짓수", line)
        if (match := re.search(r"사건이 (\d+)가지 더", said)) and int(match[1]) != kinds - self._listed(line):
            self._wrong("조회 결과와 다른 사건의 가짓수", line)
        if "이것뿐입니다" in said and not (whole and kinds == 1) or re.search(r"원인은 [^\n]*로그에 없습니다", said) and not whole:
            self._wrong("다 읽지 못했거나 다른 기록이 있는데 단정함", line)
        if (match := _BEGUN.search(said)) and not self._begun(match, said, incidents):
            self._wrong("기록에서 먼저 난 것이 아님", line)
        self._elsewhere(said, line, owners)
        return True

    def _ends(self, match, incidents) -> bool:
        starts = sorted(incident[0][0] for incident in incidents)
        return all(f"{time:%Y-%m-%d %H:%M:%S}" == match[name][:19] for name, time in (("first", starts[0]), ("last", starts[-1])))

    def _repeated(self, match, line, owners):
        """'N번 되풀이(처음 A, 마지막 B)'가 순서가 같은 사건의 수와 처음·마지막 시각인지입니다."""
        orders = self._orders(self._incidents(owners))
        self.grounded.append((line[0] + match.start(), line[0] + match.end()))
        for steps, found in orders.items():
            held = found + [incident for other, more in orders.items() if self._shortened(other, steps) for incident in more]
            if len(held) == int(match["count"]) and self._ends(match, held) and (not match["shorter"] or int(match["shorter"]) == len(held) - len(found)):
                return
        self._wrong("조회 결과와 다른 되풀이 수", line)

    def _listed(self, line) -> int:
        """이 줄 앞의 목록에 보여 준 사건의 가짓수입니다. 난 순서로 적은 목록은 하나로, 따로 난 것의 목록은 줄마다 셉니다."""
        count, apart = 0, False
        for span in (span for span in self.text.lines if span[0] < line[0]):
            shown = self.text.slice(span)
            if shown.endswith("확인한 내용입니다."):
                count = 0
            elif _BULLET.match(shown):
                count += apart
            elif not shown.startswith("    ") and shown.strip():
                count, apart = count + ("난 순서(" in shown), re.search(r"(?:오류 기록|따로 난 것)$", shown) is not None
        return count

    def _begun(self, match, said, incidents) -> bool:
        """시작이라고 한 기록이 실제로 어느 사건의 맨 앞인지와, 그 때문에 이어졌다는 기록이 같은 사건의 뒤에 있는지입니다."""
        def holds(item, words):
            if words.startswith("‘"):
                return any(words.strip("‘’").removesuffix("…") in " ".join(value.split()) for value in _written_in(item, self.text.today))
            return words.split()[-1] in {item.values.get(path) for path in ("eventCode", "entry.reasonCode")}  # 앞에 자료 이름을 붙일 수 있습니다

        failed = [incident for incident in incidents if any(row[3].values.get("level") != "WARN" for row in incident)] or incidents
        if "가장 늦게 난 것은" in said:
            incidents = failed[-1:]
        elif "가장 많이 난 것은" in said:
            orders = self._orders(failed)
            most = max(sum(map(len, found)) for found in orders.values())
            incidents = [incident for found in orders.values() if sum(map(len, found)) == most for incident in found]
        chained = re.search(r"이 때문에 (?P<rest>[^\n]*?) 기록이 이어졌습니다", said)
        for incident in incidents:
            first = incident[0][3]
            if all(holds(first, words) for words in (match["root"] and f"‘{match['root']}", match["name"]) if words) and (not chained or all(
                    any(holds(row[3], name) for row in incident[1:]) for name in chained["rest"].split(" → "))):
                return True
        return False

    def _elsewhere(self, said, line, owners):
        """같은 때 다른 서비스에도 났는지를 그때 모든 서비스를 읽은 결과와 견줍니다."""
        reads = [read for read in self._of(owners) if _beside(read)]
        rows = [item for read in reads for item in read.rows if item.values.get("service") not in {*self.subjects, *(read.asked for read in self.reads if not read.followed)}]
        if match := re.match(r"같은 때 (?P<names>[\w·-]+)에도 같은 오류가 났습니다", said):
            if any(all(item.values.get("service") != name for item in rows) for name in match["names"].split("·")):
                self._wrong("그때 그 서비스에 기록이 없음", line)
        elif "에서만 났습니다" in said and not all(read.whole for read in reads):
            self._wrong("다 읽지 못했거나 다른 기록이 있는데 단정함", line)

    # ---- 문장으로 한 말

    def _sentence(self, sentence, owners):
        mentions = self._mentions(sentence)
        trailed = [mention for mention in mentions if mention[2] in self.followed]
        if trailed and not (self.main and re.search(self.main, self.body[slice(*sentence)])):
            self.told.append(sentence)
        self._quotes(sentence, owners, mentions)
        self._lengths(sentence, owners)
        for span, value in self.text.counts:
            if sentence[0] <= span[0] < sentence[1] and self.body[span[0]:span[1]].strip():
                self._count(sentence, owners, mentions, span, value)
        certain = _blank(_blank(self.body[slice(*sentence)], rf"[^\n.]*(?:보관|보존)\s*(?:기간|범위)[^\n.]*|{_DENIED}"), _IDIOM)
        for match in re.finditer(rf"{_NOT_FOUND}|{_NONE.replace('|아닙니다', '')}", certain):
            if not re.search(rf"(?:{_UNSURE})$", certain[:match.end()]) or re.match(_NOT_FOUND, match[0]):
                self._none(sentence, owners, mentions, sentence[0] + match.start())

    def _said_of(self, sentence, owners, mentions, place):
        """자리 앞에서 마지막으로 부른 자료의 (조회들, 이름 뒤에서 자리까지의 말)입니다. 이어서 한 조회의 자료가 아니면 None입니다."""
        before = [mention for mention in mentions if mention[1] <= place]
        if not before or before[-1][2] not in self.followed:
            return None
        # 조회한 값은 '처리 추적(6af…)'처럼 뒤에도, 'tc-gateway의 서버 로그'처럼 앞에도 적습니다
        return self._chosen(before[-1][2], self.body[sentence[0]:place], owners), self.body[before[-1][1]:place]

    def _count(self, sentence, owners, mentions, span, value):
        said = self._said_of(sentence, owners, mentions, span[0])
        if said is None or re.search(r"(?:없|않)[가-힣]*\s*[(（]\s*$", said[1]):
            return
        reads, words = said
        words = words[max((match.end() for match in re.finditer(r"\d+\s*건", words)), default=0):]
        if re.search(r"(?:전체|총|모두|합계|통틀어)[^\d]{0,4}$", words):
            counts = [{len(read.rows), read.total or len(read.rows)} for read in reads]
        elif re.search(r"(?:확인한|읽은|조회한)\s*$", words):
            counts = [{len(read.rows)} for read in reads]
        else:
            rows = [[item for item in read.rows if _faulty(read, item)] if re.search(_TROUBLE, words) else read.rows for read in reads]
            named = [token for token in _TOKEN.findall(words) if _is_identifier(token) and token not in _COMMON and all(token != read.asked for read in reads)]
            counts = [{sum(all(_row_holds(item, token) for token in named) for item in held)} | ({read.total or len(held)} if held is read.rows and not named else set())
                      for read, held in zip(reads, rows, strict=True)]
        if any(value in found for found in counts) or counts and value == sum(map(max, counts)):
            self.grounded.append(span)
        else:
            self._wrong("조회 결과와 다른 건수", sentence)

    def _none(self, sentence, owners, mentions, place):
        said = self._said_of(sentence, owners, mentions, place)
        clause = _CUT.split(re.sub(r"(?:없|않)[가-힣]*\s*[(（]\s*$", "", self.body[sentence[0]:place]))[-1]
        if said is None:
            if any(mention[1] <= place for mention in mentions) or not re.search(_TROUBLE, clause) or "원인" in clause:
                return
            reads, words = tuple(read for read in self._of(owners) if read.followed), clause  # '오류는 없습니다'는 본 자료 모두의 이야기입니다
        else:
            reads, words = said
        faulty = re.search(_TROUBLE, words) is not None
        lacking = all(read.whole and not any(X.troubled(item) for item in read.rows) if faulty else read.whole and not read.rows for read in reads)
        if re.match(_NOT_FOUND, self.body[place:]) and faulty:  # 다 읽지 못한 자료에서 찾지 못했다는 말입니다
            lacking = not any(X.troubled(item) for read in reads for item in read.rows)
        if reads and lacking:
            self.grounded += [span for span, value in self.text.counts if value == 0 and sentence[0] <= span[0] < sentence[1]]
        else:
            self._wrong("자료가 있는데 없다고 말함" if reads and any(read.rows for read in reads) else "조회 결과로 확인되지 않는 '없다'는 말", sentence)

    def _quotes(self, sentence, owners, mentions):
        for match in _RECORD_SAYS.finditer(self.text.body, *sentence):
            before = [mention for mention in mentions if mention[1] <= match.start()]
            if not before and re.search(r"문서|안내서|매뉴얼", self.body[sentence[0]:match.start()]):
                continue
            reads = self._chosen(before[-1][2], self.body[before[-1][0]:match.start()], owners) if before else self._of(owners)
            said = match["said"].strip()
            lines = [line for read in reads for item in read.rows for value in _written_in(item, self.text.today) for line in (" ".join(value.split()), *(part.strip() for part in value.splitlines()))]
            if any(line == said or said.endswith("…") and line.startswith(said[:-1]) for line in lines if line):
                self.quoted.append(match.span("said"))
            else:
                self._wrong("기록의 원문과 다름", sentence)

    def _lengths(self, sentence, owners):
        """'조사 기간과 그 앞 7일'의 7일은 조사 기간보다 실제로 앞서 조회한 길이여야 합니다."""
        for match in _BACK.finditer(self.body, *sentence):
            start, end = match.span()
            days, hours, minutes = (int(value or 0) for value in match.groups())
            after = next((mention for mention in self._mentions(sentence) if mention[0] >= end), None)
            reads = self._chosen(after[2], self.body[start:sentence[1]], owners) if after else self._of(owners)
            if any(read.followed and read.period and timedelta(days=days, hours=hours, minutes=minutes) == begun - read.period[0] for read in reads for begun in self.begins):
                self.grounded.append((start, end))
            else:
                self._wrong("조회한 기간과 다른 길이", sentence)

    def _first(self, line, owners):
        """'첫 오류(<시각>) 직전의 배포'의 시각과, 그 아래에 적은 행이 정말 바로 앞의 것인지입니다."""
        stamps = [stamp for stamp in self.text.stamps if line[0] <= stamp.span[0] < line[1] and stamp.hours is not None]
        told = [stamp for stamp in stamps if re.search(r"첫\s*(?:번째\s*)?(?:오류|에러|문제|실패)[^.\n\d]{0,8}$", self.body[line[0]:stamp.span[0]])]
        if not told:
            return
        times = [X.moment(item) for read in self._of(owners) for item in read.rows if X.troubled(item)]
        first = min(times, default=None)
        if first is None or not all(stamp.matches(first, self.text.today) for stamp in told):
            self._wrong("첫 오류의 시각이 다름", line)
            return
        for start, _, tool in self._mentions(line):
            if tool not in self.followed:
                continue
            before = max((time for read in self._chosen(tool, "", owners) for item in read.rows if (time := X.moment(item)) and time < first), default=None)
            named = [stamp for stamp in stamps if stamp not in told and re.fullmatch(r"[^\s\d]*\s*[(（]?\s*", self.body[start:stamp.span[0]])]
            listed = [entry for entry in self.entries if entry.head[0] > line[1] and not any(line[1] < other[0] < entry.head[0] for other, _ in self.lines)] if re.search(
                r"직전|바로\s*앞", self.body[slice(*line)]) else []
            said = named + [stamp for entry in listed for stamp in self.text.stamps if entry.head[0] <= stamp.span[0] < entry.head[1]][:len(listed)]
            if said and (before is None or not all(stamp.matches(before, self.text.today) for stamp in said)):
                self._wrong("첫 오류 바로 앞의 기록이 아님", line)

    # ---- 목록으로 옮긴 행

    def _entry(self, entry) -> tuple[list, list]:
        """(그 줄이 옮긴 행들, 시각과 번호만 다르고 내용이 같은 행들)입니다."""
        self.told.append(entry.span)
        rows = [item for read in entry.reads for item in read.rows if not entry.faulty or _faulty(read, item)]
        alike = _ALIKE.search(self.text.body, *entry.head)
        head = (entry.head[0], alike.start() if alike else entry.head[1])
        found = [item for item in rows if self._matches(item, head, entry, False)]
        if not found:
            self._wrong("조회한 기록에 없는 줄", entry.span)
            return [], []
        self.quoted.append((entry.head[1], entry.span[1]))
        every = same = [item for item in rows if self._matches(item, head, entry, True)]
        if alike and entry.faulty and any(read.tool in _FLOW_TOOLS for read in entry.reads):
            # 다른 문제와 함께 난 것은 그 순서에 적으므로, 이 줄의 건수는 같은 자리(그 사건이나 따로 난 것)의 것입니다
            held = [[row[3] for row in incident] for incident in self._incidents(frozenset()) if (any(row[3] in found for row in incident) if entry.ordered else
                                                                                                  len({row[2] for row in incident}) == 1)]
            same = [item for item in same if any(item in incident for incident in held)]
        if alike:
            stamps = [stamp for stamp in self.text.stamps if alike.start() <= stamp.span[0] < alike.end()]
            times = sorted(X.moment(item) for item in same)
            spans = [(span, value) for span, value in self.text.counts if alike.start() <= span[0] < alike.end()]
            if any(value != len(same) for _, value in spans) or len(stamps) not in {0, 2} or any(
                    not stamp.matches(time, self.text.today) for stamp, time in zip(stamps, (times[0], times[-1]), strict=False)):
                self._wrong("조회 결과와 다른 건수", entry.span)
            self.grounded += [span for span, _ in spans]
        return found, every

    def _matches(self, item, head: Span, entry, loose) -> bool:
        """한 줄에 적은 시각·이름·수·상태·원문이 모두 이 행의 값인지입니다. `loose`이면 시각과 번호는 달라도 됩니다."""
        text, shown = self.text, self.text.slice(head)
        stamps = [stamp for stamp in text.stamps if head[0] <= stamp.span[0] < head[1]]
        if not loose and not all(any(stamp.matches(time, text.today) for time in X._values_of([item])[2]) for stamp in stamps):
            return False
        for token in _TOKEN.findall(text.timeless[slice(*head)]):
            number = re.fullmatch(r"(\d+)(?:ms|s)?", token)
            if token in _COMMON or token in {"ms", "s"} or number and (loose or int(number[1]) in _numbers_in(item)) or _row_holds(item, token):
                continue
            return False
        for path, label in _ROW_NAMES:
            if path in item.values and any(token[1] != item.values[path] for token in re.finditer(rf"{label}\s*({_TOKEN.pattern})", shown)):
                return False
        for path, label, values in _ROW_STATES:
            if path not in item.values:
                if label and re.search(label, shown):
                    return False
                continue
            words = {value: _LEVELS[value] if path == "level" else _state_pattern(value) for value in values}
            told = {value for value, pattern in words.items() if re.search(pattern, shown)}
            if told and item.values[path] not in told:
                return False
        return all(any(_same_text(block, value, loose) for value in _written_in(item, text.today)) for block in self._blocks(entry))

    def _blocks(self, entry) -> list[str]:
        found: list[list[str]] = []
        for line in self.text.body[entry.head[1]:entry.span[1]].splitlines():
            if re.fullmatch(r"\s*\[[^\]\n]+\]\s*", line):
                found.append([])
            elif line.strip() and not re.fullmatch(r"\s*\(뒤 \d+자 생략\)\s*", line):
                if not found:
                    found.append([])
                found[-1].append(line.strip())
        return ["\n".join(lines) for lines in found if lines]

    # ---- 빠뜨린 문제

    def _omitted(self, shown):
        """문제를 기록한 행마다 시각과 코드(또는 이름)를 말했는지입니다. 내용이 같은 행과 보여 줄 수 있는 수를 넘은 행은 건수로 대신합니다."""
        for read in self.reads:
            troubles = [item for item in read.rows if X.troubled(item)]
            if not read.followed or not troubles or _beside(read):
                continue
            entries = [found for entry, found in shown if read in entry.reads and any(item in read.rows for item in found[0])]
            exact = [item for found, _ in entries for item in found]
            alike = [item for _, same in entries for item in same]
            exact += [item for item in troubles if item not in exact and any(self._tells(line, item) for line, owners in self.lines if not owners or not read.owners or owners & read.owners)]
            if len(entries) < SHOWN_GROUPS and (missing := [item for item in troubles if item not in exact and item not in alike]):
                code = next((missing[0].values[path] for path in _TELLING if path in missing[0].values), "")
                self.problems.append(f"빠진 문제: {X.moment(missing[0])} {code}")
            elif any(item not in exact for item in troubles) and not self._totalled(read, len(troubles)):
                self.problems.append(f"빠진 값: 문제를 기록한 전체 {len(troubles)}건이라는 말")

    def _in_turn(self, shown):
        """난 순서로 적은 목록의 줄이 한 사건의 기록을 시각순으로 하나씩 적은 것인지입니다."""
        incidents = self._incidents(frozenset())
        for heading in dict.fromkeys(entry.ordered for entry, _ in shown if entry.ordered):
            rows = [[row for incident in incidents for row in incident if any(row[3] is item for item in found)] for entry, (found, _) in shown if entry.ordered == heading]
            if not any(self._follows(rows, incident) and len(rows) == min(len({row[2] for row in incident}), SHOWN_STEPS) for incident in incidents):
                self._wrong("기록이 난 순서와 다름", heading)

    @staticmethod
    def _follows(rows, incident) -> bool:
        last = -1
        for held in rows:
            places = [place for place, row in enumerate(incident) if row in held and place > last]
            if not places:
                return False
            last = places[0]
        return True

    def _tells(self, line, item):
        return any(stamp.matches(X.moment(item), self.text.today) for stamp in self.text.stamps if line[0] <= stamp.span[0] < line[1] and stamp.hours is not None) and any(
            re.search(X._pattern(item.values[path]), self.text.slice(line)) for path in _TELLING if path in item.values)

    def _totalled(self, read, count):
        return any(value == count and span in self.grounded and any(line[0] <= span[0] < line[1] and read in self._chosen(mention[2], self.body[slice(*line)], owners)
                                                                    for line, owners in self.lines for mention in self._mentions(line))
                   for span, value in self.text.counts)

    # ---- 나머지 검사에 넘길 글

    def own(self) -> Text:
        """문항이 물은 자료의 이야기만 남긴 글입니다."""
        return Text(self._without(self.told), self.text.today)

    def unquoted(self) -> Text:
        """조회 결과의 원문을 그대로 옮긴 자리를 비운 글입니다. 원문에 적힌 까닭은 답이 단정한 원인이 아닙니다."""
        return Text(self._without(self.quoted), self.text.today)

    def _without(self, spans):
        body = self.text.body
        for start, end in spans:
            body = body[:start] + re.sub(r"[^\n]", " ", body[start:end]) + body[end:]
        return body


# 문제 하나를 이르는 이름이 든 칸입니다
_TELLING = ("entry.reasonCode", "entry.messageName", "eventCode", "exceptionType", "errorMessage", "operation")


def _beside(read) -> bool:
    """대표 사건과 같은 때 다른 서비스를 본 조회인지입니다."""
    return read.followed and read.tool == "tc.logs.errors" and read.asked == X.ALL


def _faulty(read, item) -> bool:
    """오류 로그 도구는 경고와 오류만 돌려주므로 그 행은 모두 문제의 기록입니다."""
    return read.tool == "tc.logs.errors" or X.troubled(item)


def _numbers_in(item):
    return X._values_of([item])[1]


def _row_holds(item, token) -> bool:
    """낱말이 그 행의 글이나 수에 있는지입니다. '파일.java:657'은 파일과 줄 번호로 나눠 봅니다."""
    texts, numbers, _ = X._values_of([item])
    if any(_compiled(_boundary(token)).search(value) for value in texts) or token.isdigit() and int(token) in numbers:
        return True
    path, _, line = token.rpartition(":")
    if not path or not line.isdigit():
        return False
    held = any(value == path or value.endswith("/" + path) for value in texts)
    return held and int(line) == item.values.get("startLine")


@lru_cache(maxsize=4096)
def _plain_text(value: str, today: date) -> str:
    return Text(value, today).body


def _written_in(item, today) -> list[str]:
    """행에 적힌 글입니다. 답과 견주려고 답에서 지운 표기를 똑같이 지웁니다."""
    return [_plain_text(value, today) for value in X._values_of([item])[0]]


def _same_text(block, value, loose) -> bool:
    """옮긴 원문이 행에 적힌 글과 같거나, 이어지는 몇 줄을 그대로 옮긴 것인지입니다."""
    block, value = ("\n".join(line.strip() for line in part.splitlines() if line.strip()) for part in (block, value))
    if loose:
        block, value = _VARIES.sub("#", block), _VARIES.sub("#", value)
    if block.endswith("…"):
        return value.startswith(block[:-1])
    return f"\n{block}\n" in f"\n{value}\n" or len(block) > 200 and value.startswith(block)


def _trail(text: Text, expectation: Expectation, calls: Sequence[Mapping], intents: Sequence[str]) -> tuple[_Trail, Expectation] | None:
    """조사 요구가 이어서 한 조회가 있으면 그 판정과, 조회한 자료만 아는 값으로 삼은 정답입니다. 없으면 None입니다."""
    if not expectation.cause and not any(intent.startswith("investigate") for intent in intents):
        return None
    reads = X.replayed(expectation, calls)
    if not any(read.followed for read in reads):
        return None
    return _Trail(text, expectation, reads), replace(expectation, known=X.known_from(expectation.plan, reads), cause=True)


# ---------------------------------------------------------------- 문항 채점

def score(expectation: Expectation, answer: str, criteria: Mapping[str, tuple[Criterion, ...]] | None, today: date,
          calls: Sequence[Mapping] = (), intents: Sequence[str] = ()) -> Score:
    """답 하나를 채점합니다. `criteria`가 없으면 문서로 답하는 요구는 채점하지 못합니다. `calls`와 `intents`는 실행기가 적은 실제 조회와 분류입니다."""
    def result(status, *reasons):
        return Score(expectation.id, expectation.kind, status, tuple(dict.fromkeys(reasons)))

    if expectation.status != "READY":
        return result("MANUAL", expectation.reason)
    if not answer.strip():
        return result("FAIL", "답이 비었습니다")
    answer = _resolved(answer, expectation)
    text = Text(answer, today)
    documents = [check for requirement in expectation.requirements for option in requirement.options for check in option if isinstance(check, Document)]
    entries = (criteria or {}).get(expectation.id, ()) if documents else ()
    # 문서를 옮긴 말의 '실행 중'은 물은 설비의 상태가 아닙니다. 자료로 답할 요구는 문서 인용을 뺀 글에서 찾습니다
    told = Text(_QUOTED.sub("", answer), today) if documents else text
    problems: list[str] = []
    checked: list[Span] = []
    own = blaming = text
    unproven = False
    if found := _trail(Text(_blank(text.body, _QUOTED), today), expectation, calls, intents):  # 이어서 한 조회의 이야기는 그 조회 결과로, 나머지는 하던 대로 봅니다
        trail, expectation = found
        problems, checked, blaming = trail.problems, trail.grounded, trail.unquoted()
        own, unproven = trail.own(), trail.unproven
        told = own
    for requirement in expectation.requirements:
        if documents and not entries and isinstance(requirement.options[0][0], Document):
            continue
        tried = [[problem for check in option if not (unproven and isinstance(check, Say) and check.kind == "CAUSE") for problem in _check(text if isinstance(check, Document) else told, check, entries)] for option in requirement.options]
        problems += min(tried, key=len)
    problems += _invented(text, expectation, bool(documents), calls, checked) if entries or not documents else []
    if expectation.values_allowed:
        problems += _guarded(own, expectation, bool(documents))
    else:
        problems += [f"안내에 업무 값이 들어 있음: {text.slice(span)}" for span in _spans(text.body, _BUSINESS)]
    problems += _crossed(told, expectation) + _blamed(blaming, expectation, bool(documents), entries) + _styled(text, expectation)
    if problems:
        return result("FAIL", *problems)
    return result("NOT_READY", "문서 기준이 없습니다") if documents and not entries else result("PASS")


def _resolved(answer: str, expectation: Expectation) -> str:
    """질문이 쓴 '선택한 설비'를 답이 되풀이하면 그 설비의 이름으로 읽습니다. '그 설비'는 앞에 다른 설비를 말했으면 그쪽을 받는 말일 수 있어 그대로 둡니다."""
    if expectation.pointed is None:
        return answer
    pattern, name = expectation.pointed
    others = [X._pattern(other) for other in expectation.subjects if other != name]
    quoted = [match.span() for match in _QUOTED.finditer(answer)]

    def named(match):
        follows = re.match(r"이|그|저|해당", match[0]) and any(re.search(other, answer[:match.start()]) for other in others)
        return match[0] if follows or any(start <= match.start() < end for start, end in quoted) else name

    return re.sub(pattern, named, answer)


_QUOTED = re.compile(r"문서(?:에는|에서는|에)\s*‘[^\n]*?’(?:이?라고\s*(?:적혀|쓰여|나와|되어)\s*있습니다\.?)?")
_BUSINESS = r"연결됨|연결\s*끊김|\b(?:ONLINE|OFFLINE|IDLE|DOWN|MAINTENANCE)\b|(?<![\d.])\d+\s*건(?!씩)"


def today_of(question: X.Question) -> date:
    return question.setting.now.astimezone(X.KST).date()


def coverage(questions: Mapping[str, X.Question], criteria) -> Counter:
    """(문항 종류, 자동으로 채점되는지) 수입니다."""
    counts: Counter = Counter()
    for question in questions.values():
        found = X.expect(question)
        documents = any(isinstance(check, Document) for requirement in found.requirements for option in requirement.options for check in option)
        status = "NOT_READY" if found.status == "READY" and documents and question.id not in (criteria or {}) else found.status
        counts[found.kind, status] += 1
    return counts


def main(arguments: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    questions, criteria = X.load_questions(), load_documents()
    if not arguments:
        for (kind, status), count in sorted(coverage(questions, criteria).items()):
            print(f"{kind}\t{status}\t{count}")
        return 0
    answers = {row["id"]: row for row in map(json.loads, Path(arguments[0]).read_text(encoding="utf-8").splitlines())}
    if unknown := sorted(answers.keys() - questions.keys()):
        raise ValueError(f"모르는 문항입니다: {unknown[:5]}")
    counts: Counter = Counter()
    for name, row in answers.items():
        found = score(X.expect(questions[name]), row["answer"], criteria, today_of(questions[name]), row.get("calls", ()), row.get("intents", ()))
        counts[found.kind, found.status] += 1
        print(f"{found.id}\t{found.kind}\t{found.status}\t{' / '.join(found.reasons)}")
    print(json.dumps({f"{kind} {status}": count for (kind, status), count in sorted(counts.items())}, ensure_ascii=False), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
