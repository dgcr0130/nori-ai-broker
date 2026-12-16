"""P 언급의 시각 파서입니다(analysis-v5.md 6.5)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ..wire import EPOCH, ApiProblem, _time, _timezone
from .types import ParseStatus, PeriodEdge, PeriodKind, Span


_ISO = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:\d{2})?"
_ZONE = r"UTC(?:[+-]\d{1,2}(?::\d{2})?)?|Z|[+-]\d{2}:\d{2}|[A-Za-z_]+/[A-Za-z_/]+"
_PREFIX = r"한국\s*시간|UTC(?:[+-]\d{1,2}(?::\d{2})?)?"
_RELATIVE = r"같은[ \t]*날|그날|당시"
_DAY = r"오늘|어제|그제|그저께|\d{4}-\d{2}-\d{2}|(?:\d{4}\s*년\s*)?\d{1,2}\s*월\s*\d{1,2}\s*일"
_CLOCK = (r"(?P<special>정오|자정)|(?:(?P<meridiem>오전|오후|아침)[ \t]*)?"
          r"(?P<hour>\d{1,2})(?:[ \t]*시(?!간|점|각)(?:[ \t]*(?P<minute>\d{1,2})[ \t]*분)?"
          r"|:(?P<colon_minute>\d{2})(?::(?P<second>\d{2}))?|(?=[ \t]*[~～∼][ \t]*\d{1,2}[ \t]*시))")
_LOCAL = (rf"(?:(?P<prefix>{_PREFIX})[ \t]+)?(?:(?P<day>{_DAY}|{_RELATIVE})"
          rf"(?:[ \t]*(?:{_CLOCK}))?|(?P<standalone>{_CLOCK.replace('P<', 'P<s_')}))"
          rf"(?:[ \t]*(?P<zone>{_ZONE})(?![A-Za-z0-9_:]))?")
_TOKEN = re.compile(rf"(?<![\dA-Za-z_])(?:(?P<iso>{_ISO})|{_LOCAL})(?![\dT]|:\d|시(?:간|점|각))")
_MONTH_DAY = re.compile(r"(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_RELATIVE_DAY = re.compile(_RELATIVE)
_RANGE = re.compile(r"[ \t]*(?P<join>부터|에서|[~～∼]|-|to)[ \t]*")
_EDGE = re.compile(r"[ \t]*(부터|까지|사이)")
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
_DAY_OFFSETS = {"오늘": 0, "어제": 1, "그제": 2, "그저께": 2}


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
    next_day: datetime | None


def _instant(value: str, zone: ZoneInfo | timezone) -> datetime:
    seconds, nanos = _time(value, zone)
    if nanos % 1000:
        raise ValueError("마이크로초 단위로 표현할 수 없는 시각입니다")
    return EPOCH + timedelta(seconds=seconds, microseconds=nanos // 1000)


def _local_day(value: str | None, reference: date, base: _Boundary | None) -> date:
    if value and _RELATIVE_DAY.fullmatch(value):
        if base is None:
            raise ValueError("같은 날의 기준 날짜가 없습니다")
        return base.day
    if value is None:
        return base.day if base else reference
    if value in _DAY_OFFSETS:
        return reference - timedelta(days=_DAY_OFFSETS[value])
    if match := _MONTH_DAY.fullmatch(value):
        year, month, day = match.groups()
        return date(int(year) if year else base.day.year if base else reference.year, int(month), int(day))
    return date.fromisoformat(value)


def _boundary(match: re.Match[str], zone: ZoneInfo | timezone, reference: datetime,
              base: _Boundary | None) -> _Boundary:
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
    day = _local_day(day_text, reference.astimezone(local_zone).date(), base)
    if special := match["special"] or match["s_special"]:
        hour_text = "12" if special == "정오" else "00"
        return _Boundary(day, local_zone, None, _instant(f"{day}T{hour_text}:00:00", local_zone), None)

    hour = match["hour"] or match["s_hour"]
    if hour is None:
        return _Boundary(day, local_zone, None, _instant(f"{day}T00:00:00", local_zone),
                         _instant(f"{day + timedelta(days=1)}T00:00:00", local_zone))

    meridiem = match["meridiem"] or match["s_meridiem"]
    if meridiem is None and base and day_text is None:
        meridiem = base.meridiem
    hours = int(hour)
    if meridiem:
        if not 1 <= hours <= 12:
            raise ValueError("오전과 오후 시각을 확인해 주세요")
        hours = hours % 12 + (12 if meridiem == "오후" else 0)
    minute = match["minute"] or match["s_minute"] or match["colon_minute"] or match["s_colon_minute"]
    second = match["second"] or match["s_second"]
    if hours == 24 and minute is None and second is None:
        day += timedelta(days=1)
        hours = 0
    clock = f"{hours:02d}:{int(minute or '0'):02d}:{int(second or '0'):02d}"
    return _Boundary(day, local_zone, meridiem, _instant(f"{day}T{clock}", local_zone), None)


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
    if second and join and join["join"] == "에서" and (suffix is None or suffix[1] != "사이"):
        second = None
        suffix = _EDGE.match(question, first.end())
    through = suffix[1] if suffix else None
    relative = previous if first["iso"] is None and (first["day"] is None or _RELATIVE_DAY.fullmatch(first["day"])) else None
    if second:
        edge = PeriodEdge.WINDOW
    elif through in ("부터", "까지"):
        edge = PeriodEdge.FROM if through == "부터" else PeriodEdge.TO
    else:
        edge = PeriodEdge.WINDOW if first["day"] and not (first["hour"] or first["special"]) else PeriodEdge.POINT
    span = Span(first.start(), suffix.end() if suffix and (second or through != "사이") else (second or first).end())
    relative_to = relative[0] if relative else None
    try:
        base = relative[1] if relative else None
        if relative and base is None:
            raise ValueError("기준 날짜를 해석할 수 없습니다")
        if second and first["day"] is None and first["iso"] is None and second["day"] is None and second["iso"] is None and base is None:
            raise ValueError("시각 구간의 날짜가 필요합니다")
        # 생략된 오전·오후는 한 구간 안의 두 시각 사이에서만 계승합니다.
        if base:
            base = _Boundary(base.day, base.zone, None, base.instant, base.next_day)
        boundary = _boundary(first, zone, reference, base)
        start, end = boundary.instant, boundary.next_day
        if second:
            last = _boundary(second, zone, reference, boundary)
            end = (last.next_day if through == "까지" else None) or last.instant
            if start >= end:
                raise ValueError("기간의 끝이 시작보다 늦어야 합니다")
            if second["iso"] or second["day"]:
                boundary = last
        elif edge == PeriodEdge.TO:
            start, end = None, end or start
        elif edge == PeriodEdge.FROM:
            end = None
    except (ApiProblem, ValueError, OverflowError):
        return ParsedPeriod(span, PeriodKind.EXPLICIT, edge, ParseStatus.UNPARSED, None, None, relative_to), None
    return ParsedPeriod(span, PeriodKind.EXPLICIT, edge, ParseStatus.VALUE, start, end, relative_to), boundary


def find_periods(question: str, zone: ZoneInfo | timezone, reference: datetime) -> tuple[ParsedPeriod, ...]:
    """질문의 기간·시각 표현을 위치 순서로 돌려줍니다. 어느 요구에 붙는지는 정하지 않습니다."""
    if reference.utcoffset() is None:
        raise ValueError("기준 시각에 시간대가 필요합니다")
    periods: list[ParsedPeriod] = []
    previous: tuple[int, _Boundary | None] | None = None
    tokens = sorted((*_TOKEN.finditer(question), *_REFERENCE.finditer(question)), key=lambda match: match.start())
    for match in tokens:
        if periods and match.start() < periods[-1].span.end:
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
        period, boundary = _explicit_period(question, match, zone, reference, base)
        if match["iso"] or (match["day"] and not _RELATIVE_DAY.fullmatch(match["day"])):
            previous = len(periods), boundary
        periods.append(period)
    return tuple(periods)
