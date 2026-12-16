from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from nori_ai_broker.understanding.time_parse import find_periods
from nori_ai_broker.understanding.types import ParseStatus, PeriodEdge, PeriodKind


ZONE = ZoneInfo("Asia/Seoul")
REFERENCE = datetime(2026, 12, 14, 1, tzinfo=UTC)


@pytest.mark.parametrize(("question", "edge", "start", "end"), [
    ("어제", PeriodEdge.WINDOW, "2026-12-12T15:00", "2026-12-13T15:00"),
    ("10시부터", PeriodEdge.FROM, "2026-12-14T01:00", None),
    ("11시까지", PeriodEdge.TO, None, "2026-12-14T02:00"),
    ("07시~08시", PeriodEdge.WINDOW, "2026-12-13T22:00", "2026-12-13T23:00"),
    ("7시 30분", PeriodEdge.POINT, "2026-12-13T22:30", None),
    # NP18A
    ("12월 1일 아침 6시~9시", PeriodEdge.WINDOW, "2026-11-30T21:00", "2026-12-01T00:00"),
    # TC-0779
    ("UTC 2026년 11월 17일 03시에서 04시 사이", PeriodEdge.WINDOW, "2026-11-17T03:00", "2026-11-17T04:00"),
    # TC-1136
    ("오늘 오전 9~10시", PeriodEdge.WINDOW, "2026-12-14T00:00", "2026-12-14T01:00"),
])
def test_explicit_period(question: str, edge: PeriodEdge, start: str | None, end: str | None) -> None:
    period, = find_periods(question, ZONE, REFERENCE)
    assert period.span.text(question) == question
    assert (period.kind, period.edge, period.status) == (PeriodKind.EXPLICIT, edge, ParseStatus.VALUE)
    assert period.start == (datetime.fromisoformat(start).replace(tzinfo=UTC) if start else None)
    assert period.end == (datetime.fromisoformat(end).replace(tzinfo=UTC) if end else None)


def test_bad_period_and_offsets() -> None:
    question = "25시, 13월 2일, 5분 전, 5분 후, 2분 30초 전, 2시간 동안"
    periods = find_periods(question, ZONE, REFERENCE)
    assert [period.span.text(question) for period in periods] == ["25시", "13월 2일"]
    assert all(period.status == ParseStatus.UNPARSED and period.start is None and period.end is None
               for period in periods)


def test_reference_edges() -> None:
    question = "이 화면의 기간, 이 기간 끝, 직전 조회 기간, 같은 기간, 아까 그 기간, 직전 조회 기간의 시작"
    periods = find_periods(question, ZONE, REFERENCE)
    assert [(period.kind, period.edge) for period in periods] == [
        (PeriodKind.REQUEST, PeriodEdge.WINDOW), (PeriodKind.REQUEST, PeriodEdge.TO),
        (PeriodKind.HISTORY, PeriodEdge.WINDOW), (PeriodKind.HISTORY, PeriodEdge.WINDOW),
        (PeriodKind.HISTORY, PeriodEdge.WINDOW), (PeriodKind.HISTORY, PeriodEdge.FROM),
    ]
    assert all(period.start is None and period.end is None for period in periods)


def test_same_day_uses_earlier_explicit_date() -> None:
    # TC-0836
    question = "CLAMP-MYRTLE의 통신 건수를 2026년 11월 14일 07시부터 08시까지 한 번, 같은 날 15시부터 16시까지 한 번 따로 집계해 주시겠어요?"
    first, second = find_periods(question, ZONE, REFERENCE)
    assert second.relative_to == 0
    assert first.start == datetime(2026, 11, 13, 22, tzinfo=UTC)
    assert second.start == datetime(2026, 11, 14, 6, tzinfo=UTC)
    assert second.end == datetime(2026, 11, 14, 7, tzinfo=UTC)


def test_date_only_range_and_zone_transition() -> None:
    zone = ZoneInfo("America/New_York")
    period, = find_periods("2026년 3월 8일부터 3월 8일까지", zone, REFERENCE)
    assert period.start == datetime(2026, 3, 8, 5, tzinfo=UTC)
    assert period.end == datetime(2026, 3, 9, 4, tzinfo=UTC)
    ambiguous, = find_periods("2026년 11월 1일 오전 1시 30분", zone, REFERENCE)
    assert ambiguous.status == ParseStatus.UNPARSED


def test_invalid_antecedent_does_not_reuse_older_date() -> None:
    _, bad, relative = find_periods("2026년 11월 14일, 13월 2일, 같은 날 15시부터", ZONE, REFERENCE)
    assert bad.status == relative.status == ParseStatus.UNPARSED
    assert relative.relative_to == 1


def test_iso_fraction_uses_exact_datetime_precision() -> None:
    first, last = find_periods("2026-12-09T00:00:00.100Z, 2026-12-09T00:00:00.000000001Z", ZONE, REFERENCE)
    assert first.start == datetime(2026, 12, 9, 0, 0, 0, 100000, tzinfo=UTC)
    assert last.status == ParseStatus.UNPARSED


@pytest.mark.parametrize("expression", ["화면에 지정한 기간", "이 화면에서 고른 기간", "화면에서 선택한 기간", "현재 화면에 설정한 기간"])
def test_screen_selected_period(expression: str) -> None:
    # TC-0749와 동일한 화면 선택 문법을 씁니다.
    question = f"{expression}으로 비교해 주세요."
    period, = find_periods(question, ZONE, REFERENCE)
    assert period.span.text(question) == expression
    assert (period.kind, period.edge, period.status) == (PeriodKind.REQUEST, PeriodEdge.WINDOW, ParseStatus.VALUE)
    assert period.start is period.end is None
