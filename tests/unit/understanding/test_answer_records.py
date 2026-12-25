"""시각이 있는 기록의 목록과 건수, 걸린 시간의 순서, 표기가 같은 묶음을 운영 등록 파일(tc.yaml)로 질문부터 답까지 확인합니다."""

import re

import pytest
from classified import row
from conftest import workflow
from searching import unsearched
from test_prior_times import ask as asked
from test_prior_times import reply

from nori_ai_broker.understanding.asked import asked_speed


TC = workflow("tc")
ERRORS, TRACES, DEPLOYS, FLEET, PARAMETERS = "tc.logs.errors", "tc.traces.search", "tc.deploys.history", "tc.eqp.overview", "tc.eqp.readParameters"
CUT = {"status": "PARTIAL", "missing_fields": ("truncatedItems",)}
SHOWN = re.compile(r"^- ", re.MULTILINE)


def logs(count, warns=0, **extra):
    """최신순 오류 로그입니다. 앞의 `warns`건이 경고입니다."""
    return [{"occurredAt": f"2026-12-14T01:{59 - index // 60:02d}:{59 - index % 60:02d}Z", "service": "tc-gateway", "level": "WARN" if index < warns else "ERROR",
             "message": "Netty channel error", **extra} for index in range(count)]


def summed(rows, count=None):
    times = sorted(item["occurredAt"] for item in rows)
    return [{"total": {"count": count or len(rows), "firstAt": times[0], "lastAt": times[-1]}}, *rows]


def ask(monkeypatch, question, intent, tool, rows, subject="ALL", times=("T1",), **extra):
    """(답, 목록의 줄)입니다."""
    text = asked(monkeypatch, question, {tool: reply(tool, subject, *rows, **extra)}, row(question, intent, subject, times=times), registration=TC)[0]
    return text, [line for line in text.split("\n") if line.startswith("- ")]


def errors(monkeypatch, question, rows, **extra):
    return ask(monkeypatch, question, "serverErrors", ERRORS, rows, "tc-gateway", **extra)


# 1. 행이 많은 기록

@pytest.mark.parametrize("count", [8, 30, 31, 34])
def test_a_record_with_a_time_shows_the_same_columns_however_many_rows(monkeypatch, count):
    text, lines = errors(monkeypatch, "오늘 tc-gateway 오류 로그 보여 줘", summed(logs(count, 5)))
    assert len(lines) == count
    assert lines[0].startswith("- 2026-12-14 10:59:59") and all("오류 수준" in line and "tc-gateway" in line for line in lines), text
    levels = text.split("\n")[1]
    assert levels.startswith("오류 수준별: ") and set(levels.removeprefix("오류 수준별: ").split(", ")) == {f"오류 {count - 5}건", "경고 5건"}, text


def test_a_long_list_is_cut_by_its_length_and_says_so(monkeypatch):
    rows = [item | {"message": f"설비 {index} 처리 중 {'가' * 90}"} for index, item in enumerate(logs(99, 40))]
    text, lines = errors(monkeypatch, "오늘 tc-gateway 오류 로그 보여 줘", summed(rows))
    assert 0 < len(lines) < 99 and f"(외 {99 - len(lines)}건은 길이 제한으로 표시하지 않았습니다)" in text
    assert "오류 수준별: 오류 59건, 경고 40건" in text and "읽은" not in text


def test_many_deploys_show_when_they_started(monkeypatch):
    question = "오늘 배포 이력 보여 줘"
    rows = [{"deployKey": key, "deployName": f"배포-{key}", "deployStatus": "FAILED" if key < 3 else "COMPLETED", "startedAt": f"2026-12-14T01:{59 - key:02d}:00Z",
             "createdAt": f"2026-12-14T01:{59 - key:02d}:00Z", "targets": {"total": 0, "completed": 0, "failed": 0}} for key in range(31)]
    text, lines = ask(monkeypatch, question, "deployHistory", DEPLOYS, rows)
    assert len(lines) == 31 and lines[0].startswith("- 2026-12-14 10:59:00") and "배포-0" in lines[0], text
    assert "실패 3건" in text and "28건" in text


def test_a_big_table_without_a_time_is_still_grouped(monkeypatch):
    rows = [{"paramName": f"P_{index}", "paramValue": str(index)} for index in range(40)]
    text, lines = ask(monkeypatch, "PVD-3 파라미터 이름 알려 줘", "parameters", PARAMETERS, rows, "PVD-3", times=())
    assert not lines and "P_0, P_1" in text and "별:" not in text


@pytest.mark.parametrize(("question", "absent"), [("오늘 tc-gateway 오류 로그를 수준은 빼고 보여 줘", ("경고", "수준")), ("오늘 tc-gateway 오류 로그를 시각은 빼고 보여 줘", ("10:59:59",))])
def test_a_column_left_out_stays_out_of_a_long_list(monkeypatch, question, absent):
    text, _ = errors(monkeypatch, question, summed(logs(34, 16)))
    assert "34건" in text and not any(word in text for word in absent), text


# 2. 수준별 건수

def test_one_level_is_told_too(monkeypatch):
    text, _ = errors(monkeypatch, "오늘 tc-gateway 오류 로그 보여 줘", summed(logs(34, 34)))
    assert "\n오류 수준별: 경고 34건\n" in text


def test_a_single_row_has_no_level_line(monkeypatch):
    assert "수준별" not in errors(monkeypatch, "오늘 tc-gateway 오류 로그 보여 줘", summed(logs(1, 1)))[0]


@pytest.mark.parametrize("question", ["오늘 tc-gateway 오류 로그 보여 줘", "오늘 tc-gateway 오류 로그 몇 건이야?"])
def test_levels_of_a_cut_list_are_told_as_what_was_read(monkeypatch, question):
    text, _ = errors(monkeypatch, question, summed(logs(99, 40), 150), **CUT)
    assert "읽은 99건의 오류 수준별: 오류 59건, 경고 40건" in text


def test_levels_are_not_told_as_the_whole_when_the_source_counted_more(monkeypatch):
    text, _ = errors(monkeypatch, "오늘 tc-gateway 오류 로그 몇 건이야?", summed(logs(20, 5), 25))
    assert "25건" in text and "읽은 20건의 오류 수준별: 오류 15건, 경고 5건" in text


def test_a_count_comes_with_its_levels(monkeypatch):
    text, lines = errors(monkeypatch, "오늘 tc-gateway 오류 로그 몇 건이야?", summed(logs(34, 16)))
    assert "34건입니다" in text and "\n오류 수준별: 오류 18건, 경고 16건" in text and not lines


@pytest.mark.parametrize("rows", [[], [{"total": {"count": 7, "firstAt": "2026-12-14T00:10:00Z", "lastAt": "2026-12-14T00:20:00Z"}}],
                                  summed([{name: value for name, value in item.items() if name != "level"} for item in logs(12)])])
def test_a_count_without_levels_has_no_line(monkeypatch, rows):
    assert "별:" not in errors(monkeypatch, "오늘 tc-gateway 오류 로그 몇 건이야?", rows)[0]


@pytest.mark.parametrize("question", ["오늘 tc-gateway 경고 로그 보여 줘", "오늘 tc-gateway 경고 로그 몇 건이야?"])
def test_the_column_of_the_condition_is_not_counted_again(monkeypatch, question):
    text, _ = errors(monkeypatch, question, summed(logs(34, 16)))
    assert "16건" in text and "전체 34건" in text and "수준별" not in text


def test_levels_follow_another_condition(monkeypatch):
    # 낱말로 찾는 조회가 없을 때 받은 행을 칸의 값으로 거르는 것을 봅니다. 있을 때는 test_sought.py가 봅니다.
    monkeypatch.setattr("test_answer_records.TC", unsearched())
    rows = [item | {"eventCode": "GW_READ_TIMEOUT" if index % 2 else "GW_OTHER"} for index, item in enumerate(logs(40, 10))]
    text, lines = errors(monkeypatch, "오늘 tc-gateway에서 GW_READ_TIMEOUT 오류 로그 보여 줘", summed(rows))
    assert "20건(전체 40건)" in text and "\n오류 수준별: 오류 15건, 경고 5건\n" in text and len(lines) == 20 and "GW_OTHER" not in text


def test_two_conditions_leave_no_level_line(monkeypatch):
    monkeypatch.setattr("test_answer_records.TC", unsearched())
    rows = [item | {"eventCode": "GW_READ_TIMEOUT" if index % 2 else "GW_OTHER"} for index, item in enumerate(logs(40, 10))]
    text, lines = errors(monkeypatch, "오늘 tc-gateway에서 GW_READ_TIMEOUT 경고 로그 보여 줘", summed(rows))
    assert "5건(전체 40건)" in text and len(lines) == 5 and "수준별" not in text


def test_a_masked_row_is_not_counted_as_the_whole(monkeypatch):
    rows = logs(12, 4)
    rows[0]["message"] = "password=" + "Abcd1234!x"
    text, _ = errors(monkeypatch, "오늘 tc-gateway 오류 로그 보여 줘", summed(rows))
    assert "Abcd1234" not in text and "\n오류 수준별:" not in text and "읽은 " in text, text


# 3. 걸린 시간의 순서

def traces(*lengths, statuses=()):
    return [{"traceId": f"{index:032x}", "service": "tc-ui-backend", "operation": f"GET /{index}", "startedAt": f"2026-12-14T02:{58 - index:02d}:00Z",
             "durationMs": length, "status": statuses[index] if statuses else "OK"} for index, length in enumerate(lengths)]


FIFTY = [(index * 37) % 101 + 1 for index in range(50)]


def order(monkeypatch, question, rows, **extra):
    text, lines = ask(monkeypatch, question, "traceSearch", TRACES, rows, "tc-ui-backend", times=(), **extra)
    return text, [int(found.group(1)) for line in lines if (found := re.search(r"걸린 시간 (\d+) ms", line))]


@pytest.mark.parametrize(("question", "speed"), [
    ("tc-ui-backend에서 오래 걸린 요청 추적을 알려 줘", True), ("tc-ui-backend에서 느린 요청 추적 보여 줘", True), ("tc-ui-backend에서 2초 넘게 걸린 요청 있어?", True),
    ("tc-ui-backend에서 가장 빨리 끝난 요청 추적 목록", False), ("tc-ui-backend 요청 추적을 최근 순으로 보여 줘", None),
    ("tc-ui-backend에서 가장 오래된 요청 추적 목록", None), ("tc-ui-backend 요청 추적 목록을 빨리 알려 줘", None)])
def test_requests_are_ordered_by_what_was_asked(monkeypatch, question, speed):
    text, found = order(monkeypatch, question, traces(*FIFTY), status="PARTIAL", missing_fields=("searchLimit",))
    assert found == (FIFTY if speed is None else sorted(FIFTY, reverse=speed))[:len(found)] and len(found) > 30, text
    assert "2026-12-14 11:58:00" in text and "\n읽은 50건의 요청 결과별: 정상 50건\n" in text
    assert "가장 느린" not in text and "가장 오래" not in text


def test_equal_and_missing_lengths_keep_their_order(monkeypatch):
    rows = traces(5, 9, 0, 9, 5)
    del rows[2]["durationMs"]
    _, lines = ask(monkeypatch, "tc-ui-backend에서 오래 걸린 요청 추적을 알려 줘", "traceSearch", TRACES, rows, "tc-ui-backend", times=())
    assert [re.search(r"GET /(\d)", line).group(1) for line in lines] == ["1", "3", "0", "4", "2"]


def test_only_the_slow_ids_are_ordered_too(monkeypatch):
    text, _ = ask(monkeypatch, "tc-ui-backend에서 느린 요청 추적 ID만 알려 줘", "traceSearch", TRACES, traces(5, 900, 70), "tc-ui-backend", times=())
    assert [text.index(f"{index:032x}") for index in (1, 2, 0)] == sorted(text.index(f"{index:032x}") for index in range(3)) and "ms" not in text


@pytest.mark.parametrize(("text", "speed"), [
    ("오래 걸린 요청", "LARGEST"), ("느린 구간 알려 줘", "LARGEST"), ("시간이 많이 걸린 호출", "LARGEST"), ("2초 넘게 걸린 요청", "LARGEST"), ("500ms 이상인 구간", "LARGEST"),
    ("가장 빨리 끝난 요청", "SMALLEST"), ("1초 안에 끝난 요청", "SMALLEST"), ("200ms 이하인 요청", "SMALLEST"),
    ("오래된 요청", None), ("가장 오래된 로그", None), ("빨리 알려 줘", None), ("짧은 문장으로 알려 줘", None), ("구간마다 얼마나 오래 걸렸어", None), ("느리지 않은 요청", None),
    ("가장 느린 것과 가장 빠른 것", None), ("최근 1시간 요청", None)])
def test_the_words_for_speed(text, speed):
    assert asked_speed(text) == speed


# 4. 표기가 같은 묶음

def fleet(*groups):
    """(상태, 설비 이름)마다 100대씩 나눈 묶음입니다. 수는 첫 조각에만 있습니다."""
    rows = [{"total": {"count": sum(len(names) for _, names in groups)}}]
    for state, names in groups:
        rows += [{"byConnection": {"state": state, **({"count": len(names)} if start == 0 else {}), "eqpIds": names[start:start + 100]}} for start in range(0, len(names), 100)]
    return rows


def names(prefix, count):
    return [f"{prefix}_{index:03d}" for index in range(count)]


GROUPS = ("ENDED", names("A", 111)), ("OFFLINE", names("B", 123)), ("ONLINE", names("C", 160))


@pytest.mark.parametrize("question", ["연결이 끊긴 설비가 몇 대인지 알려 주세요", "전체 설비 현황 알려 줘"])
def test_groups_shown_alike_become_one(monkeypatch, question):
    text, _ = ask(monkeypatch, question, "fleet", FLEET, fleet(*GROUPS), times=())
    assert len(re.findall(r"^- .*연결 끊김", text, re.MULTILINE)) == 1 and "234대" in text and "111대" not in text and "123대" not in text, text
    line, = re.findall(r"^- .*연결 끊김.*$", text, re.MULTILINE)
    assert all(name in line for name in ("A_000", "A_110", "B_000", "B_122"))


def test_a_piece_without_its_number_adds_nothing_that_was_not_read(monkeypatch):
    rows = fleet(*GROUPS)
    rows[1]["byConnection"].pop("count")  # 끝남 묶음의 수를 받지 못했습니다
    text, _ = ask(monkeypatch, "전체 설비 현황 알려 줘", "fleet", FLEET, rows, times=(), **CUT)
    assert "234대" not in text and "123대" in text


def test_a_joined_list_too_long_says_how_many_are_left(monkeypatch):
    long = [f"PHOTO_LITHOGRAPHY_LINE_{index:04d}" for index in range(500)]
    text, _ = ask(monkeypatch, "연결이 끊긴 설비가 몇 대인지 알려 주세요", "fleet", FLEET, fleet(("ENDED", long[:250]), ("OFFLINE", long[250:])), times=())
    left = int(re.search(r"\(외 (\d+)대는 길이 제한으로 표시하지 않았습니다\)", text).group(1))
    assert "500대" in text and len(re.findall(r"PHOTO_LITHOGRAPHY_LINE_\d{4}", text)) == 500 - left


# 5. 일부만 읽은 사유

@pytest.mark.parametrize(("missing", "told", "absent"), [
    (("sourcePartial",), "원천에서 일부 항목을 받지 못해", "가린 값"),
    (("sourcePartial", "publicProjection"), "보안을 위해 가린 값이 있어", "원천에서 일부"),
    (("publicProjection", "sourcePartial"), "보안을 위해 가린 값이 있어", "원천에서 일부")])
def test_a_hidden_value_is_told_before_a_source_that_gave_a_part(monkeypatch, missing, told, absent):
    rows = [{"paramName": "P_1", "paramValue": "1"}]
    text, _ = ask(monkeypatch, "PVD-3 파라미터 이름 알려 줘", "parameters", PARAMETERS, rows, "PVD-3", times=(), status="PARTIAL", missing_fields=missing)
    assert told in text and absent not in text
