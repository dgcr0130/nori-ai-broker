"""P 언급의 시각 파서입니다(analysis-v5.md 6.5)."""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..wire import EPOCH, ApiProblem, _time, _timezone
from .types import ParseStatus, PeriodEdge, PeriodKind, Span


_ISO = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:\d{2})?"
_ZONE = r"UTC(?:[+-]\d{1,2}(?::\d{2})?)?|Z|[+-]\d{2}:\d{2}|[A-Za-z_]+/[A-Za-z_/]+"
_PREFIX = r"한국\s*시간|UTC(?:[+-]\d{1,2}(?::\d{2})?)?"
_RELATIVE = r"같은[ \t]*날|그날|당시"
_DAY = r"오늘|어제|그제|그저께|\d{4}-\d{2}-\d{2}|(?:\d{4}\s*년\s*)?\d{1,2}\s*월\s*\d{1,2}\s*일"
_ENDING = r"(?=부터|까지|에|의|은|는|이|가|을|를|도|만|과|와|랑|로|엔|동안|내내|중|사이|[^가-힣]|$)"
_WORD_END = r"(?=에|의|은|는|을|를|부터|까지|[^가-힣]|$)"
# 하루 중 때의 시작·끝 시(24를 넘으면 다음 날)입니다. 시각 숫자가 뒤따르면 그 시각을 읽습니다.
_PARTS = {"새벽": (0, 6), "아침": (6, 10), "오전": (0, 12), "낮": (9, 18), "오후": (12, 24), "저녁": (17, 22), "밤": (18, 30)}
_PART = rf"(?:{'|'.join(_PARTS)})(?!\s*\d){_ENDING}"
_WEEKDAYS = "월화수목금토일"
_YEAR_WORDS = {"작년": -1, "지난해": -1, "올해": 0, "금년": 0}
_YEAR = rf"(?:\d{{4}}\s*년|{'|'.join(_YEAR_WORDS)})\s*"
# "20일 동안", "20일 보관"처럼 길이나 횟수를 적은 날수는 날짜가 아닙니다.
_DAY_COUNT = (rf"\s*(?:(?:간|전|후|뒤|치|내|안|째|쯤|분|넘게){_WORD_END}|동안|이내|이상|이하|이나|이\s*지|차|정도|가량|초과|미만|만에|마다|씩|주기"
              r"|단위|연속|보관|보존|소요|걸|남|넘|지나|지난|평균|최대|최소|기준|한도|\d+\s*(?:회|번|건|개))")
# 단위의 일부만 가리키는 말이 붙으면 전체로 읽지 않습니다.
_PARTIAL = rf"\s*(?:(?:초|말일?|초순|중순|하순|상순|주말){_WORD_END}|(?:첫|둘|셋|넷)째|마지막\s*주)"
_CALENDAR = "|".join((
    r"금일|전일|작일|어젯밤|간밤",
    rf"(?:(?:지난|저번|이번)\s*(?:주\s*)?)?[{_WEEKDAYS}]요일",
    rf"(?:(?:지난|저번|이번)\s*달|이달|전월|금월)\s*\d{{1,2}}\s*일(?!{_DAY_COUNT})",
    rf"(?:(?:지난|저번|이번)\s*[주달]|전주|금주|이달|전월|금월)(?!\s*\d+\s*일|{_PARTIAL})",
    rf"(?:{'|'.join(_YEAR_WORDS)})\s*\d{{1,2}}\s*월\s*\d{{1,2}}\s*일",
    rf"(?:{_YEAR})?\d{{1,2}}\s*월(?!\s*\d|{_PARTIAL})",
    # 비율·단계(1/2)와 헷갈리지 않게 두 자리 수가 있거나 경계를 뜻하는 말이 붙은 것만 날짜로 읽습니다.
    r"(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])(?<=\d\d/\d|\d/\d\d)(?![\w/.]|-(?!\d{1,2}/\d)|\s*(?:비율|확률|배|정도|로|단계|페이지|개|건|회|번|대))",
    r"(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])(?=\s*(?:부터|까지|이후|[~～∼]|-\d{1,2}/\d))",
    rf"\d{{1,2}}\s*일(?!{_DAY_COUNT})",
))
# 때마다 붙일 수 있는 (첫 시, 끝 시, 더할 시간)입니다. 없는 조합은 읽지 않습니다. 24시는 다음 날 0시입니다.
_MORNING, _NIGHT = ((1, 11, 0), (12, 12, -12)), ((6, 12, 12), (18, 24, 0))
_CLOCK_HOURS = {"새벽": ((0, 11, 0), (12, 12, -12)), "아침": _MORNING, "오전": _MORNING, "낮": ((10, 18, 0), (1, 6, 12)),
                "오후": ((1, 11, 12), (12, 12, 0)), "저녁": ((4, 11, 12), (16, 23, 0)), "밤": _NIGHT}
_LAST_NIGHT = frozenset({"어젯밤", "간밤"})
_CLOCK = (rf"(?P<special>정오|자정)|(?:(?P<meridiem>{'|'.join(_CLOCK_HOURS)})[ \t]*)?"
          r"(?P<hour>\d{1,2})(?:[ \t]*시(?!간|점|각)(?:[ \t]*(?:(?P<minute>\d{1,2})[ \t]*분|(?P<half>반)(?=부터|까지|에|의|쯤|사이|이후|[^가-힣]|$)))?"
          r"|:(?P<colon_minute>\d{2})(?::(?P<second>\d{2}))?|(?=[ \t]*[~～∼][ \t]*\d{1,2}[ \t]*시))")
# 지금부터 거꾸로 센 길이입니다. 붙여 말한 단위를 다 읽지 못하면 길이로 보지 않습니다.
_DAY_WORDS = {"하루": 1, "이틀": 2, "사흘": 3, "나흘": 4, "닷새": 5, "일주일": 7, "열흘": 10, "보름": 15}
_COUNTS = {"열한": 11, "열두": 12, "열": 10, "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9}
_LENGTH = (rf"(?:{'|'.join(_DAY_WORDS)}|반\s*시간|(?:\d{{1,4}}|{'|'.join(_COUNTS)})\s*"
           r"(?:시간(?:\s*반(?![가-힣])|\s*\d{1,2}\s*분)?|분|일|주일?|개월|달))(?!\s*반(?![가-힣])|\s*\d{1,2}\s*(?:시간|분))")
_LENGTH_PARTS = re.compile(rf"(?P<count>\d+|{'|'.join(_COUNTS)}|반)(?P<unit>시간|분|일|주|개월|달)일?(?:(?P<half>반)|(?P<minutes>\d+)분)?")
_LOCAL = (rf"(?:(?P<prefix>{_PREFIX})[ \t]+)?(?:(?P<day>{_DAY}|{_RELATIVE}"
          rf"|(?:(?<![가-힣./:-])|(?<=\d/\d-)|(?<=\d/\d\d-))(?:{_CALENDAR})(?:(?=\s*(?:{'|'.join(_PARTS)}))|{_ENDING}))"
          rf"(?:[ \t]*(?:{_CLOCK}|(?P<part>{_PART})))?|(?P<standalone>{_CLOCK.replace('P<', 'P<s_')}))"
          rf"(?:[ \t]*(?P<zone>{_ZONE})(?![A-Za-z0-9_:]))?")
# now·ago·alone은 구간의 한쪽 끝으로만 쓰이거나 앞말을 보고 받아들입니다.
_TOKEN = re.compile(rf"(?<![\dA-Za-z_])(?:(?P<iso>{_ISO})|(?<![가-힣.])(?P<ago>{_LENGTH})\s*전(?=부터|까지)|(?P<now>지금|현재)(?=까지)"
                    rf"|{_LOCAL}|(?<![가-힣])(?P<alone>{_PART}))(?![\dT]|:\d|시(?:간|점|각))")
_SPAN = re.compile(rf"(?<![\w.])(?:(?P<recent>최근|지난)\s*(?P<length>{_LENGTH})(?:\s*(?:간|동안|사이|치|이내|내|안(?=에|의)))?"
                   r"(?=에|의|은|는|이|가|을|를|도|만|로|[^가-힣]|$)(?!\s*(?:전(?!부터|체)|\d{1,2}\s*(?:시(?!간)|:)|오전|오후|(?:새벽|아침|낮|저녁|밤)\s*\d))"
                   rf"|(?P<within>{_LENGTH})\s*(?:이?내(?:로|{_WORD_END})|안(?=에|의)))")
# 다른 날을 기준으로 한 날짜, 이어 적은 숫자의 뒷부분, 날짜가 아닌 날수 앞의 말입니다.
_OTHER_DATE = re.compile(r"(?:매주|매월|매달|매년|격주|(?:다음|지지난|저저번)\s*(?:주|달|해)?|내주|내달|내년|재작년|(?:주|달|개월|년)\s*전|\d\s*[~～∼,·-])\s*$")
_COUNTED_DAY = re.compile(r"(?:\d\s*박|최근|지난|약|총|최대|최소|(?:기간|주기|기한|한도)[은는이가]?|보관|보존|만료|유효)\s*$")
_ONLY_DAY = re.compile(r"\d{1,2}\s*일")
_RATIO = re.compile(r"(?:[율률]|단계|페이지|버전|시도)\s*$")
# "배포 5분 전부터"처럼 다른 일에 붙은 길이는 지금부터 센 길이가 아닙니다.
_FREE_LENGTH = re.compile(r"(?:^|[^\w\s]|[A-Za-z]|[가-힣](?:은|는|이|가|을|를|도|만|데|요)|(?:주|이|말|그리)고|지금(?:으로)?부터"
                          r"|(?:^|\s)(?:서버|서비스|설비|장비|라인|로그|기록|이력|내역|목록|건수|메시지|상태|에러|오류|전체|모두|약|한|대략|혹시|그럼|계속|왜))\s*$")
_SELECTED_EVENT = re.compile(r"(?:첫|처음|최초|마지막|최종)[^.,!?\n]*$")
_OTHER_BASIS = re.compile(r"(?<!지금)(?<!현재)\s*(?<!지금 )(?<!현재 )기준(?:으로)?,?\s*$")
_VALUE_END = re.compile(r"\s*(?:그|이|해당|첫|처음|마지막|최초|최종)[^.,!?\n]{0,20}?까지")
_LOOK_BACK = 60  # 앞말을 볼 글자 수
_EARLY = frozenset({"새벽", "아침", "오전"})
_MONTH_DAY = re.compile(r"(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_RELATIVE_DAY = re.compile(_RELATIVE)
_RANGE = re.compile(r"[ \t]*(?P<join>부터|에서|이후|이래로|[~～∼]|-|to)[ \t]*")
_EDGE = re.compile(r"[ \t]*(부터|까지|사이|이후|이래로)")
_SENTENCE_END = re.compile(r"[.!?。;\n]")
_CLAUSE_END = re.compile(r"(?:하고|[았었였했]고|주시?고(?:요)?|[았었였했]는데(?:요)?)\s*,")
_REFERENCED_START = re.compile(r"(?:그때|(?:그|이|해당)\s*(?:시각|시점))"
                               r"(?:[ \t]*\d+\s*분\s*(?:전|후|뒤))?[ \t]*부터[ \t]*$")
_SELECTION = r"(?:고른|지정한|선택한|설정한|선택된)"
_SCREEN_SELECTION = rf"(?:(?:이|현재)[ \t]*)?화면(?:에서|에)[ \t]*{_SELECTION}"
_REFERENCE = re.compile(
    rf"(?<![가-힣A-Za-z0-9])(?:(?P<request>(?:{_SCREEN_SELECTION}|이[ \t]*(?:화면의)?)"
    r"[ \t]*기간)|"
    r"(?P<history>(?:같은|그|이전|아까(?:[ \t]*그)?|직전(?:[ \t]*조회)?)[ \t]*(?:기간|시간|구간)"
    r"|\b(?:same|previous)[ \t]+(?:range|period|time)\b))", re.I,
)
_REFERENCE_EDGE = re.compile(r"(?:[ \t]*의)?[ \t]*(시작(?:[ \t]*시각)?|(?:종료|끝)(?:[ \t]*시각)?)(?:[ \t]*(?:부터|까지))?")
_DAY_OFFSETS = {"오늘": 0, "금일": 0, "어제": 1, "전일": 1, "작일": 1, "어젯밤": 1, "간밤": 1, "그제": 2, "그저께": 2}


@dataclass(frozen=True)
class ParsedPeriod:
    span: Span
    kind: PeriodKind
    edge: PeriodEdge
    status: ParseStatus
    start: datetime | None  # UTC, 포함
    end: datetime | None    # UTC, 제외
    relative_to: int | None  # 같은 결과 안에서 기준이 된 앞 항목의 위치("같은 날")


@dataclass(frozen=True)
class _Boundary:
    day: date
    zone: ZoneInfo | timezone
    meridiem: str | None
    instant: datetime
    next_day: datetime | None  # 시각 없이 말한 날·주·달·하루 중 때의 끝
    whole: str | None = None  # 하루가 아닌 주·달이나 요일을 적은 원문
    early: bool = False  # 구간의 끝이 시작보다 앞이면 다음 날로 읽을 새벽·아침·오전


def _instant(value: str, zone: ZoneInfo | timezone) -> datetime:
    seconds, nanos = _time(value, zone)
    if nanos % 1000:
        raise ValueError("마이크로초 단위로 표현할 수 없는 시각입니다")
    return EPOCH + timedelta(seconds=seconds, microseconds=nanos // 1000)


def _add_months(day: date, months: int) -> date:
    """그 달에 없는 날이면 말일입니다."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def _before(length: str, reference: datetime, zone: ZoneInfo | timezone) -> datetime:
    text = "".join(length.split())
    if text in _DAY_WORDS:
        return reference - timedelta(days=_DAY_WORDS[text])
    match = _LENGTH_PARTS.fullmatch(text)
    assert match is not None
    if match["count"] == "반":
        return reference - timedelta(minutes=30)
    count, unit = _COUNTS.get(match["count"]) or int(match["count"]), match["unit"]
    if unit in {"개월", "달"}:
        local = reference.astimezone(zone)
        return datetime.combine(_add_months(local.date(), -count), local.timetz()).astimezone(UTC)
    minutes = count * {"분": 1, "시간": 60, "일": 1440, "주": 10080}[unit]
    return reference - timedelta(minutes=minutes + (30 if match["half"] else int(match["minutes"] or 0)))


def _dated(year: str | None, month: int, day: int, today: date, start: date | None) -> date:
    """해를 말하지 않은 월·일입니다. `start`는 이 날짜로 끝나는 구간의 시작입니다."""
    if year:
        return date(today.year + _YEAR_WORDS[year] if year in _YEAR_WORDS else int(year), month, day)
    found = date((start or today).year, month, day)
    if start is None:
        return date(found.year - 1, month, day) if found - today > timedelta(days=31) else found
    if found < start:
        # 해를 넘긴 구간입니다. 다음 해가 더 멀면 거꾸로 적은 구간이므로 그대로 둡니다.
        following = date(found.year + 1, month, day)
        return following if following - start < start - found else found
    return found


def _local_days(value: str | None, today: date, base: _Boundary | None, start: date | None) -> tuple[date, date]:
    """적힌 날·주·달의 첫날과 마지막 다음 날입니다. `base`는 같은 문장의 앞 날짜, `start`는 구간의 시작입니다."""
    day_after = timedelta(days=1)
    if value is None or _RELATIVE_DAY.fullmatch(value):
        if value and base is None:
            raise ValueError("같은 날의 기준 날짜가 없습니다")
        if base and base.whole and not base.whole.endswith("일"):
            raise ValueError("기준이 하루가 아닙니다")
        day = base.day if base else today
        return day, day + day_after
    text = "".join(value.split())
    past = text.startswith(("지난", "저번", "전"))
    if text in _DAY_OFFSETS:
        day = today - timedelta(days=_DAY_OFFSETS[text])
    elif text.endswith("요일"):
        weekday = _WEEKDAYS.index(text[-3])
        monday = today - timedelta(days=today.weekday())
        if "주" in text or text.startswith("이번"):
            day = monday + timedelta(days=weekday - (7 if past else 0))
        elif start is not None and not past:
            day = start + timedelta(days=(weekday - start.weekday()) % 7)
        elif base and base.whole and "주" in base.whole:
            day = base.day + timedelta(days=weekday - base.day.weekday())
        else:
            day = today - timedelta(days=(today.weekday() - weekday) % 7)
            if past and day == today:
                day -= timedelta(days=7)
    elif text.endswith("주"):
        monday = today - timedelta(days=today.weekday() + (7 if past else 0))
        return monday, monday + timedelta(days=7)
    elif text.endswith(("달", "전월", "금월")):
        first = _add_months(today.replace(day=1), -1 if past else 0)
        return first, _add_months(first, 1)
    elif re.match(r"(?:지난|저번|이번|이)달|전월|금월", text):
        day = _add_months(today.replace(day=1), -1 if past else 0).replace(day=int(re.findall(r"\d+", text)[0]))
    elif match := re.fullmatch(rf"(?:(\d{{4}})년|({'|'.join(_YEAR_WORDS)}))?(\d{{1,2}})월(?:(\d{{1,2}})일)?", text):
        year, word, month, number = match.groups()
        day = _dated(year or word, int(month), int(number or 1), today, start and (start if number else start.replace(day=1)))
        if number is None:
            return day, _add_months(day, 1)
    elif "/" in text:
        month, number = text.split("/")
        day = _dated(None, int(month), int(number), today, start)
    elif text.endswith("일"):
        near = start or (base.day if base else None)
        day = (near or today).replace(day=int(text[:-1]))
        if start and day < start:
            day = _add_months(start.replace(day=1), 1).replace(day=day.day)
        elif near is None and day > today:
            day = _add_months(today.replace(day=1), -1).replace(day=day.day)
    else:
        day = date.fromisoformat(value)
    return day, day + day_after


def _boundary(match: re.Match[str], zone: ZoneInfo | timezone, reference: datetime,
              base: _Boundary | None, start: date | None = None) -> _Boundary:
    if match["now"] or match["ago"]:
        instant = _before(match["ago"], reference, zone) if match["ago"] else reference
        return _Boundary(reference.astimezone(zone).date(), zone, None, instant, None)
    if iso := match["iso"]:
        instant = _instant(iso, zone)
        local = datetime.fromisoformat(iso)
        local_zone = local.tzinfo if isinstance(local.tzinfo, timezone) else zone
        return _Boundary(local.date(), local_zone, None, instant, None)

    prefix = match["prefix"]
    zone_text = match["zone"] or ("Asia/Seoul" if prefix and prefix.startswith("한국") else prefix)
    day_text = match["day"]
    local_zone = (_timezone(zone_text) if zone_text else base.zone
                  if base and (day_text is None or _RELATIVE_DAY.fullmatch(day_text)) else zone)
    day, after = _local_days(day_text, reference.astimezone(local_zone).date(), base, start)
    whole = day_text if after - day > timedelta(days=1) or day_text and day_text.endswith("요일") else None
    part = match["part"] or match["alone"] or ("밤" if day_text in _LAST_NIGHT else None)
    if after - day > timedelta(days=1) and (part or match["hour"] or match["special"]):
        raise ValueError("시각을 붙일 날을 확인해 주세요")
    if special := match["special"] or match["s_special"]:
        hour_text = "12" if special == "정오" else "00"
        return _Boundary(day, local_zone, None, _instant(f"{day}T{hour_text}:00:00", local_zone), None)

    hour = match["hour"] or match["s_hour"]
    if hour is None:
        first, last = _PARTS[part] if part else (0, 0)
        if part:
            day_after, last = divmod(last, 24)
            after = day + timedelta(days=day_after)
        return _Boundary(day, local_zone, None, _instant(f"{day}T{first:02d}:00:00", local_zone),
                         _instant(f"{after}T{last:02d}:00:00", local_zone), whole, part in _EARLY)

    spoken = match["meridiem"] or match["s_meridiem"]
    hours = int(hour)
    meridiem = spoken or (base.meridiem if base and day_text is None else None)
    if not spoken and hours > 12 and meridiem in {"새벽", "낮", "저녁", "밤"}:
        meridiem = None  # "새벽 5시부터 14시까지"의 14시는 때를 이어받지 않아도 분명합니다.
    if day_text in _LAST_NIGHT:
        if spoken:
            raise ValueError("밤의 날짜와 시각을 확인해 주세요")
        meridiem = "밤"
    # "밤 10시부터 1시까지"의 1시와 "어젯밤 1시"는 자정이 지난 시각입니다.
    after_midnight = meridiem == "밤" and not spoken and 1 <= hours <= 5
    if meridiem and not after_midnight:
        shift = next((shift for low, high, shift in _CLOCK_HOURS[meridiem] if low <= hours <= high), None)
        if shift is None:
            raise ValueError("하루 중 때와 시각을 확인해 주세요")
        hours += shift
    half = match["half"] or match["s_half"]
    minute = "30" if half else match["minute"] or match["s_minute"] or match["colon_minute"] or match["s_colon_minute"]
    second = match["second"] or match["s_second"]
    early = spoken in _EARLY
    if meridiem == "밤" and hours == 24:
        hours, after_midnight = 0, True
    if after_midnight and start is not None and day_text is None:
        early = True
    elif after_midnight or hours == 24 and minute is None and second is None:
        day += timedelta(days=1)
        hours = 0 if hours == 24 else hours
    clock = f"{hours:02d}:{int(minute or '0'):02d}:{int(second or '0'):02d}"
    return _Boundary(day, local_zone, meridiem, _instant(f"{day}T{clock}", local_zone), None, None, early)


def _reference_period(question: str, match: re.Match[str]) -> ParsedPeriod:
    kind = PeriodKind.REQUEST if match["request"] else PeriodKind.HISTORY
    if suffix := _REFERENCE_EDGE.match(question, match.end()):
        edge = PeriodEdge.FROM if suffix[1].startswith("시작") else PeriodEdge.TO
        end = suffix.end()
    else:
        edge, end = PeriodEdge.WINDOW, match.end()
    return ParsedPeriod(Span(match.start(), end), kind, edge, ParseStatus.VALUE, None, None, None)


def _explicit_period(question: str, first: re.Match[str], zone: ZoneInfo | timezone, reference: datetime,
                     previous: tuple[int, _Boundary | None] | None) -> tuple[ParsedPeriod, _Boundary | None]:
    join = _RANGE.match(question, first.end())
    second = _TOKEN.match(question, join.end()) if join else None
    suffix = _EDGE.match(question, (second or first).end())
    if second and join and (join["join"] == "에서" and (suffix is None or suffix[1] != "사이")
                            or join["join"] in {"이후", "이래로"} and (suffix is None or suffix[1] != "까지")):
        second = None
        suffix = _EDGE.match(question, first.end())
    through = suffix[1] if suffix else None
    relative = previous if first["iso"] is None and not first["ago"] and (
        first["day"] is None or _RELATIVE_DAY.fullmatch(first["day"])) else None
    if second:
        edge = PeriodEdge.WINDOW
    elif first["ago"] and through == "부터" and not _VALUE_END.match(question, suffix.end()):
        edge = PeriodEdge.WINDOW
    elif through is not None and through != "사이":
        edge = PeriodEdge.TO if through == "까지" else PeriodEdge.FROM
    else:
        edge = PeriodEdge.WINDOW if first["day"] and not (first["hour"] or first["special"]) else PeriodEdge.POINT
    span = Span(first.start(), suffix.end() if suffix and (second or through != "사이") else (second or first).end())
    relative_to = relative[0] if relative else None
    try:
        base = relative[1] if relative else None
        if relative and base is None:
            raise ValueError("기준 날짜를 해석할 수 없습니다")
        if second and base is None and not any(match[name] for match in (first, second) for name in ("day", "iso", "ago", "now")):
            raise ValueError("시각 구간의 날짜가 필요합니다")
        if not second and join and join["join"] in "~～∼" and question[join.end():join.end() + 1].isdigit():
            raise ValueError("구간의 끝을 읽을 수 없습니다")
        # 생략된 오전·오후는 한 구간 안의 두 시각 사이에서만 계승합니다.
        if base:
            base = replace(base, meridiem=None)
        # 날만 적은 날짜와 요일은 같은 문장의 앞 날짜에서 달이나 주를 이어받습니다.
        boundary = _boundary(first, zone, reference, base or previous and previous[1])
        start, end = boundary.instant, boundary.next_day
        if second:
            last = _boundary(second, zone, reference, boundary, boundary.day)
            if last.early and second["day"] is None and last.instant < start:
                last = _boundary(second, zone, reference, replace(boundary, day=boundary.day + timedelta(days=1)), boundary.day)
            end = (last.next_day if through == "까지" else None) or last.instant
            if start >= end:
                raise ValueError("기간의 끝이 시작보다 늦어야 합니다")
            if second["iso"] or second["day"]:
                boundary = last
        elif first["ago"] and edge == PeriodEdge.WINDOW:
            end = reference
            if start >= end:
                raise ValueError("기간의 길이가 없습니다")
        elif edge == PeriodEdge.TO:
            start, end = None, end or start
        elif edge == PeriodEdge.FROM:
            end = None
    except (ApiProblem, ValueError, OverflowError):
        return ParsedPeriod(span, PeriodKind.EXPLICIT, edge, ParseStatus.UNPARSED, None, None, relative_to), None
    return ParsedPeriod(span, PeriodKind.EXPLICIT, edge, ParseStatus.VALUE, start, end, relative_to), boundary


def _recent_period(question: str, match: re.Match[str], zone: ZoneInfo | timezone, reference: datetime) -> ParsedPeriod:
    span = Span(match.start(), match.end())
    try:
        start = _before(match["length"] or match["within"], reference, zone)
        if start >= reference or _OTHER_BASIS.search(question, max(0, match.start() - _LOOK_BACK), match.start()):
            raise ValueError("지금부터 센 길이가 아닙니다")
    except (ValueError, OverflowError):
        return ParsedPeriod(span, PeriodKind.EXPLICIT, PeriodEdge.WINDOW, ParseStatus.UNPARSED, None, None, None)
    return ParsedPeriod(span, PeriodKind.EXPLICIT, PeriodEdge.WINDOW, ParseStatus.VALUE, start, reference, None)


def _readable(question: str, match: re.Match[str]) -> bool:
    """앞말 때문에 날짜나 지금부터 센 길이가 아닌 표현을 거릅니다."""
    before = question[max(0, match.start() - _LOOK_BACK):match.start()]
    if match.re is _SPAN:
        return match["recent"] is not None or _counts_from_now(before)
    if match["ago"]:
        return _counts_from_now(before)
    if match["now"] or match["alone"]:
        return False
    day = match["day"]
    if day is None or re.fullmatch(_DAY, day) or _RELATIVE_DAY.fullmatch(day):
        return True
    return not (_OTHER_DATE.search(before) or _ONLY_DAY.fullmatch(day) and _COUNTED_DAY.search(before)
                or "/" in day and _RATIO.search(before))


def _counts_from_now(before: str) -> bool:
    return _FREE_LENGTH.search(before) is not None and _SELECTED_EVENT.search(before) is None


def find_periods(question: str, zone: ZoneInfo | timezone, reference: datetime) -> tuple[ParsedPeriod, ...]:
    """질문의 기간·시각 표현을 위치 순서로 돌려줍니다. 어느 요구에 붙는지는 정하지 않습니다."""
    if reference.utcoffset() is None:
        raise ValueError("기준 시각에 시간대가 필요합니다")
    periods: list[ParsedPeriod] = []
    previous: tuple[int, _Boundary | None] | None = None
    same_day: tuple[int, tuple[int, _Boundary | None]] | None = None  # 바로 앞 "같은 날"의 끝 위치와, 기준 항목·날짜
    reference = reference.astimezone(UTC)
    tokens = sorted((match for pattern in (_TOKEN, _REFERENCE, _SPAN) for match in pattern.finditer(question)),
                    key=lambda match: match.start())
    for match in tokens:
        if periods and match.start() < periods[-1].span.end or match.re is not _REFERENCE and not _readable(question, match):
            continue
        if match.re is _SPAN:
            periods.append(_recent_period(question, match, zone, reference))
            continue
        if match.re is _REFERENCE:
            periods.append(_reference_period(question, match))
            continue
        base = previous
        if base and not _RELATIVE_DAY.fullmatch(match["day"] or ""):
            intervening = question[periods[base[0]].span.end:match.start()]
            date_only = base[1] is not None and base[1].next_day is not None
            inherited_start = _REFERENCED_START.search(intervening)
            if not inherited_start and (_SENTENCE_END.search(intervening) or date_only and _CLAUSE_END.search(intervening)):
                base = None
        if (base is None and match["day"] == "당시" and not (match["hour"] or match["special"])
                and not _EDGE.match(question, match.end())):
            continue
        if same_day and match["day"] is None and question[same_day[0]:match.start()].isspace():
            base = same_day[1]  # "같은 날 UTC 04시까지"의 04시는 바로 앞에 적은 날과 시간대의 시각입니다.
        period, boundary = _explicit_period(question, match, zone, reference, base)
        same_day = (period.span.end, (base[0], boundary)) if base and _RELATIVE_DAY.fullmatch(match["day"] or "") else None
        if match["iso"] or (match["day"] and not _RELATIVE_DAY.fullmatch(match["day"])):
            previous = len(periods), boundary
        periods.append(period)
    return tuple(periods)
