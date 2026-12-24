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


def windows(question: str, now: str, zone: ZoneInfo = ZONE) -> list[tuple[str, str, str]]:
    """읽은 표현마다 (원문, 시작/끝, 현지 시각)입니다. 값을 정하지 못한 표현은 "?"입니다."""
    def local(value: datetime | None) -> str:
        return value.astimezone(zone).strftime("%Y-%m-%d %H:%M") if value else ""

    return [(period.span.text(question), period.edge.value,
             "?" if period.status == ParseStatus.UNPARSED else f"{local(period.start)}~{local(period.end)}")
            for period in find_periods(question, zone, datetime.fromisoformat(now).replace(tzinfo=zone))]


THURSDAY = "2026-12-24T10:30"


@pytest.mark.parametrize(("question", "edge", "window"), [
    # 지금부터 거꾸로 센 길이
    ("최근 3시간", "WINDOW", "2026-12-24 07:30~2026-12-24 10:30"),
    ("최근 24시간", "WINDOW", "2026-12-23 10:30~2026-12-24 10:30"),
    ("지난 7일", "WINDOW", "2026-12-17 10:30~2026-12-24 10:30"),
    ("최근 일주일", "WINDOW", "2026-12-17 10:30~2026-12-24 10:30"),
    ("최근 2주간", "WINDOW", "2026-12-10 10:30~2026-12-24 10:30"),
    ("최근 30분 동안", "WINDOW", "2026-12-24 10:00~2026-12-24 10:30"),
    ("지난 3일간", "WINDOW", "2026-12-21 10:30~2026-12-24 10:30"),
    ("최근 이틀", "WINDOW", "2026-12-22 10:30~2026-12-24 10:30"),
    ("지난 하루 사이", "WINDOW", "2026-12-23 10:30~2026-12-24 10:30"),
    ("최근 보름", "WINDOW", "2026-12-09 10:30~2026-12-24 10:30"),
    ("최근 1시간 30분", "WINDOW", "2026-12-24 09:00~2026-12-24 10:30"),
    ("최근 세 달", "WINDOW", "2026-09-24 10:30~2026-12-24 10:30"),
    ("3시간 전부터 지금까지", "WINDOW", "2026-12-24 07:30~2026-12-24 10:30"),
    ("3시간 전부터 현재까지", "WINDOW", "2026-12-24 07:30~2026-12-24 10:30"),
    ("한 시간 전부터", "WINDOW", "2026-12-24 09:30~2026-12-24 10:30"),
    ("열두 시간 전부터", "WINDOW", "2026-12-23 22:30~2026-12-24 10:30"),
    ("반 시간 전부터", "WINDOW", "2026-12-24 10:00~2026-12-24 10:30"),
    ("한 시간 반 전부터", "WINDOW", "2026-12-24 09:00~2026-12-24 10:30"),
    ("2시간 30분 전부터", "WINDOW", "2026-12-24 08:00~2026-12-24 10:30"),
    ("사흘 전부터", "WINDOW", "2026-12-21 10:30~2026-12-24 10:30"),
    ("20일 전부터", "WINDOW", "2026-12-04 10:30~2026-12-24 10:30"),
    ("3시간 전부터 1시간 전까지", "WINDOW", "2026-12-24 07:30~2026-12-24 09:30"),
    ("3일 전부터 어제까지", "WINDOW", "2026-12-21 10:30~2026-12-24 00:00"),
    ("한 시간 전까지", "TO", "~2026-12-24 09:30"),
    ("1시간 이내", "WINDOW", "2026-12-24 09:30~2026-12-24 10:30"),
    ("24시간 내", "WINDOW", "2026-12-23 10:30~2026-12-24 10:30"),
    # 달력 단위
    ("이번 주", "WINDOW", "2026-12-21 00:00~2026-12-28 00:00"),
    ("금주", "WINDOW", "2026-12-21 00:00~2026-12-28 00:00"),
    ("지난주", "WINDOW", "2026-12-14 00:00~2026-12-21 00:00"),
    ("저번 주", "WINDOW", "2026-12-14 00:00~2026-12-21 00:00"),
    ("전주", "WINDOW", "2026-12-14 00:00~2026-12-21 00:00"),
    ("이번 달", "WINDOW", "2026-12-01 00:00~2027-01-01 00:00"),
    ("이달", "WINDOW", "2026-12-01 00:00~2027-01-01 00:00"),
    ("금월", "WINDOW", "2026-12-01 00:00~2027-01-01 00:00"),
    ("지난달", "WINDOW", "2026-11-01 00:00~2026-12-01 00:00"),
    ("저번 달", "WINDOW", "2026-11-01 00:00~2026-12-01 00:00"),
    ("전월", "WINDOW", "2026-11-01 00:00~2026-12-01 00:00"),
    ("전월 3일", "WINDOW", "2026-11-03 00:00~2026-11-04 00:00"),
    ("지난달 20일", "WINDOW", "2026-11-20 00:00~2026-11-21 00:00"),
    ("12월", "WINDOW", "2026-12-01 00:00~2027-01-01 00:00"),
    ("2025년 11월", "WINDOW", "2025-11-01 00:00~2025-12-01 00:00"),
    ("작년 12월", "WINDOW", "2025-12-01 00:00~2026-01-01 00:00"),
    ("오늘", "WINDOW", "2026-12-24 00:00~2026-12-25 00:00"),
    ("금일", "WINDOW", "2026-12-24 00:00~2026-12-25 00:00"),
    ("어제", "WINDOW", "2026-12-23 00:00~2026-12-24 00:00"),
    ("전일", "WINDOW", "2026-12-23 00:00~2026-12-24 00:00"),
    ("작일", "WINDOW", "2026-12-23 00:00~2026-12-24 00:00"),
    ("그저께", "WINDOW", "2026-12-22 00:00~2026-12-23 00:00"),
    ("2026-12-20", "WINDOW", "2026-12-20 00:00~2026-12-21 00:00"),
    ("월요일", "WINDOW", "2026-12-21 00:00~2026-12-22 00:00"),
    ("금요일", "WINDOW", "2026-12-18 00:00~2026-12-19 00:00"),
    ("지난 월요일", "WINDOW", "2026-12-21 00:00~2026-12-22 00:00"),
    ("지난주 월요일", "WINDOW", "2026-12-14 00:00~2026-12-15 00:00"),
    ("이번 주 월요일", "WINDOW", "2026-12-21 00:00~2026-12-22 00:00"),
    ("월요일부터 수요일까지", "WINDOW", "2026-12-21 00:00~2026-12-24 00:00"),
    ("12/20", "WINDOW", "2026-12-20 00:00~2026-12-21 00:00"),
    ("12/20-12/22까지", "WINDOW", "2026-12-20 00:00~2026-12-23 00:00"),
    ("12/1부터 12/5까지", "WINDOW", "2026-12-01 00:00~2026-12-06 00:00"),
    ("20일", "WINDOW", "2026-12-20 00:00~2026-12-21 00:00"),
    ("28일", "WINDOW", "2026-11-28 00:00~2026-11-29 00:00"),
    ("28일부터 3일까지", "WINDOW", "2026-11-28 00:00~2026-12-04 00:00"),
    ("20일 9시부터 11시까지", "WINDOW", "2026-12-20 09:00~2026-12-20 11:00"),
    # 하루 중 때
    ("오늘 새벽", "WINDOW", "2026-12-24 00:00~2026-12-24 06:00"),
    ("오늘 아침", "WINDOW", "2026-12-24 06:00~2026-12-24 10:00"),
    ("오늘 오전", "WINDOW", "2026-12-24 00:00~2026-12-24 12:00"),
    ("어제 낮", "WINDOW", "2026-12-23 09:00~2026-12-23 18:00"),
    ("어제 오후", "WINDOW", "2026-12-23 12:00~2026-12-24 00:00"),
    ("월요일 저녁", "WINDOW", "2026-12-21 17:00~2026-12-21 22:00"),
    ("12월 20일 밤", "WINDOW", "2026-12-20 18:00~2026-12-21 06:00"),
    ("어제 밤", "WINDOW", "2026-12-23 18:00~2026-12-24 06:00"),
    ("어젯밤", "WINDOW", "2026-12-23 18:00~2026-12-24 06:00"),
    ("간밤", "WINDOW", "2026-12-23 18:00~2026-12-24 06:00"),
    ("어제 저녁부터 오늘 아침까지", "WINDOW", "2026-12-23 17:00~2026-12-24 10:00"),
    ("어제 오전부터 오후까지", "WINDOW", "2026-12-23 00:00~2026-12-24 00:00"),
    # 시각이 붙은 것은 그 시각입니다.
    ("어제 오후 3시", "POINT", "2026-12-23 15:00~"),
    ("어제 오후 3시부터", "FROM", "2026-12-23 15:00~"),
    ("어제 9시부터 11시까지", "WINDOW", "2026-12-23 09:00~2026-12-23 11:00"),
    # 시작만 말한 표현
    ("12월 20일 이후", "FROM", "2026-12-20 00:00~"),
    ("오늘 9시 이후", "FROM", "2026-12-24 09:00~"),
    ("월요일 이래로", "FROM", "2026-12-21 00:00~"),
    ("12월 20일부터", "FROM", "2026-12-20 00:00~"),
    ("어젯밤부터", "FROM", "2026-12-23 18:00~"),
    ("어제 9시부터 지금까지", "WINDOW", "2026-12-23 09:00~2026-12-24 10:30"),
    ("어제 9시 이후 11시까지", "WINDOW", "2026-12-23 09:00~2026-12-23 11:00"),
])
def test_spoken_period_is_read_from_now(question: str, edge: str, window: str) -> None:
    assert windows(question, THURSDAY) == [(question, edge, window)]
    # 앞뒤에 다른 말이 있어도 같은 자리를 읽습니다.
    assert windows(f"서버 {question} 에러 로그 보여 줘", THURSDAY) == [(question, edge, window)]


@pytest.mark.parametrize(("now", "question", "window"), [
    ("2026-12-21T09:00", "월요일", "2026-12-21 00:00~2026-12-22 00:00"),
    ("2026-12-21T09:00", "지난 월요일", "2026-12-14 00:00~2026-12-15 00:00"),
    ("2026-12-21T09:00", "이번 주", "2026-12-21 00:00~2026-12-28 00:00"),
    ("2026-12-27T23:59", "이번 주", "2026-12-21 00:00~2026-12-28 00:00"),
    ("2027-01-01T00:30", "지난달", "2026-12-01 00:00~2027-01-01 00:00"),
    ("2027-01-01T00:30", "지난주", "2026-12-21 00:00~2026-12-28 00:00"),
    ("2027-01-01T00:30", "12월 31일", "2026-12-31 00:00~2027-01-01 00:00"),
    ("2027-01-01T00:30", "12/31", "2026-12-31 00:00~2027-01-01 00:00"),
    ("2027-01-01T00:30", "31일", "2026-12-31 00:00~2027-01-01 00:00"),
    ("2027-01-01T00:30", "12월", "2026-12-01 00:00~2027-01-01 00:00"),
    ("2027-01-01T00:30", "어젯밤", "2026-12-31 18:00~2027-01-01 06:00"),
    ("2026-12-24T00:10", "어젯밤", "2026-12-23 18:00~2026-12-24 06:00"),
    # 31일까지는 앞으로 올 날짜로 읽고, 해를 말한 날짜는 그대로 둡니다.
    ("2026-11-30T09:00", "12월 31일", "2026-12-31 00:00~2027-01-01 00:00"),
    ("2026-11-29T09:00", "12월 31일", "2025-12-31 00:00~2026-01-01 00:00"),
    ("2027-01-02T09:00", "2027년 12월 31일", "2027-12-31 00:00~2028-01-01 00:00"),
    ("2026-12-24T09:00", "12월 30일부터 1월 2일까지", "2026-12-30 00:00~2027-01-03 00:00"),
    ("2027-01-05T09:00", "12월 30일부터 1월 2일까지", "2026-12-30 00:00~2027-01-03 00:00"),
    ("2026-12-24T09:00", "12월 5일부터 12월 1일까지", "?"),
    # 그 달에 없는 날은 말일입니다.
    ("2026-12-31T10:00", "한 달 전부터", "2026-11-30 10:00~2026-12-31 10:00"),
    ("2027-03-31T10:00", "한 달 전부터", "2027-02-28 10:00~2027-03-31 10:00"),
    ("2028-03-31T10:00", "최근 1개월", "2028-02-29 10:00~2028-03-31 10:00"),
    ("2026-12-24T10:00", "지난달 31일", "?"),
    ("2026-12-24T10:00", "최근 0시간", "?"),
    ("0002-01-01T10:00", "최근 9999개월", "?"),
])
def test_period_around_a_calendar_edge(now: str, question: str, window: str) -> None:
    (words, _, found), = windows(question, now)
    assert (words, found) == (question, window)


@pytest.mark.parametrize(("now", "question", "start", "hours"), [
    ("2026-03-09T09:00", "어제", datetime(2026, 3, 8, 5, tzinfo=UTC), 23),
    ("2026-11-02T09:00", "어제", datetime(2026, 11, 1, 4, tzinfo=UTC), 25),
    ("2026-03-09T09:00", "하루 전부터", datetime(2026, 3, 8, 13, tzinfo=UTC), 24),
    ("2026-11-02T09:00", "지난주", datetime(2026, 10, 26, 4, tzinfo=UTC), 7 * 24 + 1),
])
def test_period_across_a_zone_transition(now: str, question: str, start: datetime, hours: int) -> None:
    zone = ZoneInfo("America/New_York")
    period, = find_periods(question, zone, datetime.fromisoformat(now).replace(tzinfo=zone))
    assert period.start == start and period.end and (period.end - period.start).total_seconds() == hours * 3600


@pytest.mark.parametrize("question", [
    # 길이가 정해지지 않은 말
    "방금", "조금 전", "아까", "요즘", "며칠", "며칠 전부터", "몇 시간 전부터", "최근 몇 시간", "교대 끝날 즈음", "새벽", "지금까지", "현재까지",
    # 다른 일이나 다른 조회의 시각에 붙은 길이
    "첫 통신 시각의 5분 전부터 5분 후까지", "그때부터 20분 동안", "첫 통신 이후 10분", "마지막 에러가 난 서버 5분 전부터", "배포 5분 전부터",
    "배포하고 10분 이내", "첫 에러 이후 3시간 이내", "최근 10분 전 배포", "10분 전 에러",
    # 기간이 아닌 말
    "버전 1.12.20", "포트 8080", "IP 192.168.12.20", "1/2 비율", "1/2", "12/20 비율", "진행률 10/20", "10/20개", "13/20", "3월호", "3분기", "3/4분기",
    "S1F1", "LINE_12/20", "EQP-20일", "T3 시간", "최근 1.5시간", "2026/12/20", "12/20/2026", "지난 배포", "최근 배포", "최근 에러", "이번 배포",
    "최근 5개", "월요일마다", "매주 월요일", "다음 주 월요일", "다음 달 3일", "지지난주", "2주 전 월요일", "2박 3일", "지난달 말", "지난달 말일", "이번 주말",
    "20일 동안", "20일간", "20일 전", "20일치", "3일마다", "20일 보관", "보관 기간 20일", "7일 지난 로그", "1,2일", "3~5일", "하루 평균", "24시간 내내",
])
def test_words_that_are_not_a_period(question: str) -> None:
    assert windows(question, THURSDAY) == []


@pytest.mark.parametrize(("question", "found"), [
    ("11월 3일과 5일 에러 비교", [("11월 3일", "2026-11-03 00:00~2026-11-04 00:00"), ("5일", "2026-11-05 00:00~2026-11-06 00:00")]),
    ("지난주 월요일과 화요일", [("지난주 월요일", "2026-12-14 00:00~2026-12-15 00:00"), ("화요일", "2026-12-15 00:00~2026-12-16 00:00")]),
    ("금요일과 토요일", [("금요일", "2026-12-18 00:00~2026-12-19 00:00"), ("토요일", "2026-12-19 00:00~2026-12-20 00:00")]),
    ("10분 안에 난 에러", [("10분 안", "2026-12-24 10:20~2026-12-24 10:30")]),
    # 읽을 수 없는 부분이 있으면 나머지만으로 기간을 정하지 않습니다.
    ("12/20~22", [("12/20", "?")]), ("지난주 9시", [("지난주 9시", "?")]), ("어젯밤 새벽 2시부터", [("어젯밤 새벽 2시부터", "?")]),
    ("12월 20일 기준 최근 3일", [("12월 20일", "2026-12-20 00:00~2026-12-21 00:00"), ("최근 3일", "?")]),
    ("지금 기준 최근 3일", [("최근 3일", "2026-12-21 10:30~2026-12-24 10:30")]),
])
def test_period_next_to_another(question: str, found: list[tuple[str, str]]) -> None:
    assert [(words, window) for words, _, window in windows(question, THURSDAY)] == found


# 어제는 2026-12-23입니다. "24 01"은 24일 01시이고 표에 없는 조합은 되묻습니다.
CLOCKS = {
    "새벽": {0: "23 00", 12: "23 00", 1: "23 01", 5: "23 05", 11: "23 11", 13: "?", 24: "?"},
    "낮": {10: "23 10", 11: "23 11", 12: "23 12", 1: "23 13", 6: "23 18", 13: "23 13", 18: "23 18", 0: "?", 7: "?", 9: "?", 19: "?"},
    "저녁": {4: "23 16", 6: "23 18", 11: "23 23", 16: "23 16", 23: "23 23", 2: "?", 3: "?", 12: "?", 15: "?", 24: "?"},
    "밤": {6: "23 18", 11: "23 23", 12: "24 00", 18: "23 18", 23: "23 23", 24: "24 00", 0: "?", 2: "?", 5: "?", 17: "?"},
    "오전": {1: "23 01", 11: "23 11", 12: "23 00", 0: "?", 13: "?"},
    "아침": {6: "23 06", 12: "23 00", 13: "?"},
    "오후": {1: "23 13", 11: "23 23", 12: "23 12", 0: "?", 13: "?"},
}


@pytest.mark.parametrize(("part", "hour", "expected"), [
    (part, hour, expected) for part, hours in CLOCKS.items() for hour, expected in hours.items()])
def test_clock_after_a_part_of_the_day(part: str, hour: int, expected: str) -> None:
    (_, edge, found), = windows(f"어제 {part} {hour}시", THURSDAY)
    assert (edge, found) == ("POINT", "?" if expected == "?" else f"2026-12-{expected}:00~")


@pytest.mark.parametrize(("question", "hour"), [
    ("어젯밤 1시", "24 01:00"), ("간밤 5시", "24 05:00"), ("어젯밤 6시", "23 18:00"), ("어젯밤 11시 30분", "23 23:30"), ("간밤 12시", "24 00:00"),
    ("어젯밤 23시", "23 23:00"), ("어젯밤 0시", None), ("어젯밤 17시", None), ("어젯밤 새벽 2시", None),
    ("어제 밤 12시 30분", "24 00:30"), ("오늘 새벽 5:20", "24 05:20"), ("어제 저녁 8시 반", "23 20:30"), ("어제 9시 반", "23 09:30"),
    ("어제 오후 3시 반", "23 15:30"), ("낮 2시", "24 14:00"), ("저녁 2시", None),
])
def test_clock_of_a_night_and_a_half(question: str, hour: str | None) -> None:
    assert windows(question, THURSDAY) == [(question, "POINT", f"2026-12-{hour}~" if hour else "?")]


@pytest.mark.parametrize(("question", "start", "end"), [
    # 뒤 시각은 앞의 때를 이어받습니다.
    ("어제 저녁 6시부터 9시까지", "23 18:00", "23 21:00"), ("어제 저녁 6~9시", "23 18:00", "23 21:00"), ("어제 낮 11시부터 2시까지", "23 11:00", "23 14:00"),
    ("오늘 새벽 2시부터 4시 사이", "24 02:00", "24 04:00"), ("12월 13일 저녁 8시부터 8시 반까지", "13 20:00", "13 20:30"),
    ("어제 9시~9시 반", "23 09:00", "23 09:30"), ("어제 새벽 5시부터 14시까지", "23 05:00", "23 14:00"),
    ("어제 밤 10시부터 1시까지", "23 22:00", "24 01:00"), ("어제 밤 10시부터 12시까지", "23 22:00", "24 00:00"),
    ("어제 밤 12시부터 1시까지", "24 00:00", "24 01:00"), ("어제 밤 12시부터 12시 반까지", "24 00:00", "24 00:30"),
    ("어젯밤 1시부터 3시까지", "24 01:00", "24 03:00"), ("어젯밤 11시부터 2시까지", "23 23:00", "24 02:00"),
    # 날을 말하지 않은 새벽·아침·오전이 시작보다 앞이면 다음 날입니다.
    ("어제 밤 11시부터 새벽 2시까지", "23 23:00", "24 02:00"), ("어제 저녁 8시부터 아침 7시까지", "23 20:00", "24 07:00"),
    ("어제 오후 11시부터 오전 1시까지", "23 23:00", "24 01:00"), ("어제 저녁부터 아침까지", "23 17:00", "24 10:00"),
    ("12월 20일 밤 11시~새벽 1시", "20 23:00", "21 01:00"), ("어제 저녁 8시부터 밤 12시까지", "23 20:00", "24 00:00"),
    ("어제 새벽 1시부터 아침 7시까지", "23 01:00", "23 07:00"),
    ("어제 오후 11시부터 오늘 새벽 1시까지", "23 23:00", "24 01:00"), ("어제 저녁 8시부터 오늘 7시까지", "23 20:00", "24 07:00"),
    ("어제 저녁 9시부터 지금까지", "23 21:00", "24 10:30"),
    # 앞뒤가 뒤집힌 구간과 표에 없는 조합, 날 없는 구간은 되묻습니다.
    ("어제 저녁 9시부터 6시까지", None, None), ("어제 밤 11시부터 밤 10시까지", None, None), ("어제 오전 9시부터 8시까지", None, None),
    ("어제 저녁 2시부터 9시까지", None, None), ("어제 저녁 6시부터 2시까지", None, None), ("밤 11시부터 새벽 2시까지", None, None),
])
def test_window_between_parts_of_the_day(question: str, start: str | None, end: str | None) -> None:
    assert windows(question, THURSDAY) == [(question, "WINDOW", f"2026-12-{start}~2026-12-{end}" if start else "?")]


def test_night_beside_its_day() -> None:
    assert windows("어제 PRESS-1의 밤 12시부터 1시까지", THURSDAY)[-1] == (
        "밤 12시부터 1시까지", "WINDOW", "2026-12-24 00:00~2026-12-24 01:00")
    assert windows("9시 반도체 라인", THURSDAY) == [("9시", "POINT", "2026-12-24 09:00~")]
    assert windows("낮 2시간 동안", THURSDAY) == windows("최근 3일 새벽 2시", THURSDAY) == []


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


@pytest.mark.parametrize(("question", "edge", "utc"), [
    ("어제 기록을 보고 그날 UTC 04시까지", PeriodEdge.TO, datetime(2026, 12, 23, 4, tzinfo=UTC)),
    ("어제 기록을 확인하고, 같은 날 UTC 03시부터", PeriodEdge.FROM, datetime(2026, 12, 23, 3, tzinfo=UTC)),
    ("어제 기록을 확인하고, 같은 날 한국 시간 오후 1시까지", PeriodEdge.TO, datetime(2026, 12, 23, 4, tzinfo=UTC)),
    ("UTC 12월 23일 03시 기록과 같은 날 한국 시간 오후 1시까지", PeriodEdge.TO, datetime(2026, 12, 23, 4, tzinfo=UTC)),
])
def test_clock_written_apart_from_its_day_keeps_the_zone(question: str, edge: PeriodEdge, utc: datetime) -> None:
    found = find_periods(question, ZONE, datetime(2026, 12, 24, 1, 30, tzinfo=UTC))
    assert (found[-1].edge, found[-1].start or found[-1].end, found[-1].relative_to) == (edge, utc, 0)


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
