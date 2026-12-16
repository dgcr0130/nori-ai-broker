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


@pytest.mark.parametrize(("query", "end"), [
    # TC-0756
    ("BOND-DAWN에서 2026년 11월 16일 오후 1시부터 2시까지 처음 통신한 시각을 찾아 주세요. "
     "그 시각 5분 뒤부터 오후 2시까지 통신 건수를 보고, TC 화면에서 통신 기록 조회를 여는 방법도 같이 알려 주시겠어요?",
     datetime(2026, 11, 16, 5, tzinfo=UTC)),
    ("11월 17일 09시부터 10시까지 첫 발생 시각을 찾아 주세요. 그때부터 10시까지 기록을 보여 주세요.",
     datetime(2026, 11, 17, 1, tzinfo=UTC)),
    ("11월 17일 09시부터 10시까지 첫 발생 시각을 찾아 주세요. 오늘 10시까지 기록을 보여 주세요.",
     datetime(2026, 12, 14, 1, tzinfo=UTC)),
])
def test_anaphoric_boundary_keeps_explicit_date(query: str, end: datetime) -> None:
    assert find_periods(query, ZONE, REFERENCE)[-1].end == end


# TC-0143
def test_non_temporal_adnominal_does_not_supply_a_period() -> None:
    assert not find_periods("당시 버전이 없으면 현재 버전과 구분해 주세요.", ZONE, REFERENCE)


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


@pytest.mark.parametrize(("question", "day"), [
    ("어제 HATCH-2와의 오전 8시부터 9시까지", 13),
    ("그제 BOX-6의 오전 10시~11시", 12),
    # NP16B
    ("12월 8일 오전 9시부터 11시까지 자료를 확인하고, 오전 11시부터 오후 1시까지 기록도 보여 주세요.", 8),
])
def test_separated_day_respects_clause_boundary(question: str, day: int) -> None:
    # TC-1147의 날짜와 시각 사이 수식 관계를 검증합니다.
    _, window = find_periods(question, ZONE, REFERENCE)
    assert window.start and window.start.astimezone(ZONE).day == day


def test_dependent_start_preserves_date_of_explicit_end() -> None:
    # TC-0760
    question = "2026년 11월 21일 07시부터 08시까지의 최초 시각을 찾아 주시고, 그때부터 08시까지 기록도 알려 주세요."
    _, ending = find_periods(question, ZONE, REFERENCE)
    assert ending.edge == PeriodEdge.TO and ending.end == datetime(2026, 11, 20, 23, tzinfo=UTC)


# TC-1122, TC-1133, TC-1114
@pytest.mark.parametrize("phrase", ["오전 10~11시", "오전 6~7시", "07시~08시", "어제 자료를 확인하고, 오전 10시~11시"])
def test_clock_range_without_inheritable_date_has_no_boundaries(phrase: str) -> None:
    window = find_periods(phrase, ZONE, REFERENCE)[-1]
    assert window.edge == PeriodEdge.WINDOW
    assert window.status == ParseStatus.UNPARSED and window.start is window.end is None


# TC-0761
def test_dependent_end_preserves_date_of_explicit_start() -> None:
    question = "2026년 11월 23일 오후 2시부터 3시까지의 마지막 시각을 확인하고, 오후 2시부터 그 시각까지 알려 주세요."
    _, beginning = find_periods(question, ZONE, REFERENCE)
    assert beginning.edge == PeriodEdge.FROM and beginning.start == datetime(2026, 11, 23, 5, tzinfo=UTC)
