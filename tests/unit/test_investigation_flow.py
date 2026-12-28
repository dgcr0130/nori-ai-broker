"""오류를 난 순서로 이은 흐름과 결론입니다. 운영 등록(tc.yaml)을 그대로 쓰고, 답의 글 전체는 `incident_answers`에 있습니다."""

from pathlib import Path

import pytest
from incident_case import (
    CHANNELS, DAY, EQUIPMENT_DLQ, EQUIPMENT_LOGS, EQUIPMENT_SPANS, JOB, LEADING, REDIS, RESOLVED, STORE_CODE, TC, TIMED_OUT, UNLINKED, Tc, at, channel_error, log, piece,
)
from investigation_case import follow_ups, load, raw, recheck

from nori_ai_broker.answers import answer_draft, build_result
from nori_ai_broker.investigation import GAP_SECONDS, Clue, chain_of, clue_of, flows_of, raised, said

ANSWERS = Path(__file__).parent / "incident_answers"
GATEWAY, BUSINESS = ("investigateService", "tc-gateway"), ("investigateService", "tc-business")
START = "기록상 시작은 ‘io.lettuce.core.RedisCommandTimeoutException: Command timed out after 1 second(s)’(GW_COORDINATION_SELF_FENCE)이고, 이 때문에 GW_SESSION_FENCED → "
HABIT = "위 기록만으로 장애 원인을 확정할 수는 없습니다."


@pytest.mark.parametrize(("name", "tc", "intent", "target"), [
    ("redis", Tc(REDIS), *GATEWAY),  # 하루에 세 번, 세 서비스에서 함께 난 오류
    ("unlinked", Tc(UNLINKED), *BUSINESS),  # 순서는 있으나 이어진다는 기록이 없는 오류
    ("repeated", Tc(CHANNELS), *GATEWAY),  # 한 종류만 되풀이된 오류
    ("equipment", Tc(EQUIPMENT_LOGS, dlq=EQUIPMENT_DLQ, spans=EQUIPMENT_SPANS, code=STORE_CODE), "investigate", "TEST001"),
])
def test_the_whole_answer(monkeypatch, name, tc, intent, target):
    built = tc.ask(monkeypatch, intent, target)[1]
    assert built.assistant_text == (ANSWERS / f"{name}.txt").read_text(encoding="utf-8").rstrip("\n")


def test_what_an_incident_reads(monkeypatch):
    tc = Tc(REDIS)
    tc.ask(monkeypatch, *GATEWAY)
    # 잡아 다시 던지기만 하는 CoordinationScriptExecutor가 아니라 그것을 부른 자리를 찾습니다.
    assert tc.sent == [
        ("tc.logs.errors", "tc-gateway", DAY),
        ("tc.code.search", "HEARTBEAT_REDIS_UNCERTAIN", None),
        ("tc.code.search", "com.nori.tc.common.coordination.store.MembershipRedisStore.renewHeartbeat", None),
        ("tc.logs.errors", "ALL", ["2026-12-25T06:21:21.1Z", "2026-12-25T06:23:21.1Z"]),
        ("tc.logs.service", "tc-gateway", ["2026-12-25T06:19:21.1Z", "2026-12-25T06:22:21.1Z"]),
    ]


def test_all_services_have_no_other_service(monkeypatch):
    tc = Tc(REDIS)
    text = tc.ask(monkeypatch, "investigateService", "ALL")[1].assistant_text
    assert "이 사건은 tc-gateway·tc-business·tc-ui-backend에서 함께 났습니다." in text and "같은 때" not in text
    assert [place for place in tc.sent if place[0] == "tc.logs.errors"] == [("tc.logs.errors", "ALL", DAY)]


def test_unrelated_errors_are_kept_apart(monkeypatch):
    text = Tc([*REDIS, *CHANNELS]).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert START in text and "이 순서가 3번 되풀이됐습니다(처음 2026-12-25 02:09:17, 마지막 2026-12-25 15:22:21)." in text
    flow, apart = text.split("오류 로그의 경고·오류 기록 가운데 따로 난 것\n")
    assert "Channel error" not in flow and "(같은 내용 6건, 2026-12-25 00:05:00부터 2026-12-25 05:05:00까지)" in apart


def test_an_error_comes_before_a_more_frequent_warning(monkeypatch):
    many = [channel_error(f"{hour:02d}:{minute:02d}:30", 40000 + 60 * hour + minute) for hour in range(4, 14) for minute in range(0, 50, 10)]
    text = Tc([*REDIS, *many]).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert START in text and "(같은 내용 50건, " in text


def shards(clock, numbers, epoch):
    return [log("tc-gateway", at(clock, 110 + place), "WARN", f"GW_SHARD_OWNER_ABANDONED. shardId=group-{number}, ownerEpoch={epoch}, reason=SHUTDOWN", code="GW_SHARD_OWNER_ABANDONED")
            for place, number in enumerate(numbers)]


def test_the_same_order_with_other_numbers_is_one_flow(monkeypatch):
    """사건마다 맡고 있던 묶음의 번호와 수가 달라도 같은 순서입니다."""
    rows = [*REDIS, *shards("02:09:17", (1, 4, 7), 71), *shards("03:46:08", (1, 2), 75), *shards("15:22:21", (1, 3, 5, 6), 79)]
    text = Tc(rows).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert "이 순서가 3번 되풀이됐습니다" in text and text.count("난 순서(") == 1
    assert "이벤트 코드 GW_SHARD_OWNER_ABANDONED (이 사건에서 같은 종류 4건)" in text


def test_a_repeated_mvc_exception_names_the_exception_inside_the_message(monkeypatch):
    text = Tc(RESOLVED).ask(monkeypatch, "investigateService", "tc-ui-backend")[1].assistant_text
    assert ("기록상 시작은 ‘org.springframework.web.HttpRequestMethodNotSupportedException: Request method 'GET' is not supported’입니다. "
            "이 기간에 난 경고·오류 기록은 이것뿐입니다.\n같은 오류가 4번 되풀이됐습니다") in text


def test_only_related_lines_before_the_incident_are_shown(monkeypatch):
    text = Tc([*REDIS, *LEADING]).ask(monkeypatch, *GATEWAY)[1].assistant_text
    before = text.split("사건 직전의 관련 기록(오류 앞의 서버 로그)\n")[1]
    assert "Lease refreshed. sessionId=tc-gateway:" in before and "Metrics exported" not in text
    assert "사건 직전" not in Tc([*REDIS, LEADING[1]]).ask(monkeypatch, *GATEWAY)[1].assistant_text


def test_a_partial_reading_does_not_settle_the_start(monkeypatch):
    # 최신 99건만 읽혔고, 맨 앞의 기록은 앞이 잘린 사건의 것입니다.
    rows = [log("tc-gateway", at("10:00:00", number * 10), "ERROR", f"Flush failed. step={number % 3}\njava.io.IOException: disk is full", code=f"GW_FLUSH_{'ABC'[number % 3]}")
            for number in range(150)]
    text = Tc(rows).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert "읽은 기록에서 먼저 난 것은 ‘java.io.IOException: disk is full’" in text and "기록상 시작은" not in text
    assert "읽지 못한 기록이 있어 그보다 앞선 오류가 있는지는 확인하지 못했습니다." in text and "TC 로그에 없습니다" not in text
    # 잘린 뒤쪽에 온전히 든 사건은 그 앞까지 읽은 것입니다. 되풀이된 수는 읽은 만큼이라고 적습니다.
    later = [log("tc-gateway", at("20:00:00"), "ERROR", "Flush failed\njava.io.IOException: disk is full", code="GW_FLUSH_LATE")]
    many = [channel_error(f"{hour:02d}:{minute:02d}:00", 40000 + 60 * hour + minute) for hour in range(5) for minute in range(0, 60, 2)]
    text = Tc([*many, *later]).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert "이 가운데 오류로 적힌 것은 ‘java.io.IOException: disk is full’(GW_FLUSH_LATE)입니다." in text and "로그에 없습니다" not in text


def test_others_read_in_part_do_not_say_only_here(monkeypatch):
    crowd = [log("tc-ui-front", at("15:22:20", number), "ERROR", f"GET /api/eqps/{number} 500") for number in range(120)]
    alone = [row for row in REDIS if row["service"] == "tc-gateway"]
    assert "같은 때 다른 서비스에는 같은 오류가 없어 tc-gateway에서만 났습니다." in Tc(alone).ask(monkeypatch, *GATEWAY)[1].assistant_text
    text = Tc([*alone, *crowd]).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert "같은 때 다른 서비스의 기록은 일부만 읽어 tc-gateway에서만 났는지는 확인하지 못했습니다." in text and "에서만 났습니다" not in text


# 운영에서 난 두 사건을 줄인 자료입니다. 이름과 번호는 지어낸 것입니다

def startup(clock):
    """다시 뜰 때마다 남는, 오류와 관계없는 경고입니다."""
    return [log("tc-ui-backend", at(clock, 0), "WARN", "cache.password 가 설정되지 않았습니다."), log("tc-ui-backend", at(clock, 3500), "WARN", "Docs endpoint is enabled by default.")]


def fenced(clock, service, *, level="ERROR", milliseconds=0):
    return [log(service, at(clock, milliseconds + place), level, f"{code}. sessionId={service}:00000000-0000-4000-8000-00000000000{place}, reason=LOST", code=code)
            for place, code in enumerate(("WORK_FENCED", "WORK_STOPPED"))]


OWN = [log("tc-ui-backend", at("04:07:39", place), "ERROR", "SELF_FENCED. sessionId=tc-ui-backend:00000000-0000-4000-8000-000000000009\n" + TIMED_OUT, code="SELF_FENCED",
           fault="io.lettuce.core.RedisCommandTimeoutException") for place in (368, 370)]
UI = ("investigateService", "tc-ui-backend")


def test_an_error_leads_and_later_warnings_are_not_called_first(monkeypatch):
    """새벽 사건: 오류 한 종류 뒤에 다시 뜨며 남긴 경고가 순서를 이루고, 같은 때 다른 서비스에는 다른 오류가 났습니다."""
    rows = [*OWN, *(row for clock in ("04:08:10", "04:08:34", "04:08:48") for row in startup(clock)), *fenced("04:07:40", "tc-business"), *fenced("04:07:40", "tc-gateway", milliseconds=300)]
    text = Tc(rows).ask(monkeypatch, *UI)[1].assistant_text
    lines = text.split("\n")
    assert "이 가운데 오류로 적힌 것은" in lines[1] and "SELF_FENCED" in lines[1] and "먼저 난 것은" not in text and "이보다 앞서 난" not in text
    assert "같은 때 다른 서비스에도 오류가 났습니다(tc-business WORK_FENCED·WORK_STOPPED, tc-gateway WORK_FENCED·WORK_STOPPED). 같은 원인인지는 기록으로 확인되지 않습니다." in text
    assert "에서만 났습니다" not in text
    later = "이 밖에 다른 순서의 사건은 ‘cache.password 가 설정되지 않았습니다.’부터 기록됐습니다. 뒤의 경고와 이어지는지는 기록으로 확인되지 않습니다."
    assert text.index("따로 난 것\n") < text.index("이벤트 코드 SELF_FENCED") < text.index(later) < text.index("cache.password", text.index(later) + len(later))


def test_an_incident_with_its_own_order_keeps_its_answer(monkeypatch):
    """오후 사건: 대표 사건이 가장 먼저 났고 다른 서비스에도 같은 오류가 났습니다."""
    text = Tc(REDIS[-7:]).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert START in text and "같은 때 tc-business·tc-ui-backend에도 같은 오류가 났습니다(" in text
    assert not any(words in text for words in ("다른 서비스에도 오류가", "이보다 앞서 난", "부터 기록됐", "에서만 났습니다"))


@pytest.mark.parametrize(("others", "said"), [
    (fenced("04:07:40", "tc-business", level="WARN"), "같은 때 다른 서비스에는 경고만 있고 오류가 없어, 오류는 tc-ui-backend에서만 났습니다."),
    ([], "같은 때 다른 서비스에는 같은 오류가 없어 tc-ui-backend에서만 났습니다."),
    ([*fenced("04:07:40", "tc-business", level="WARN"), *fenced("04:07:41", "tc-gateway")], "같은 때 다른 서비스에도 오류가 났습니다(tc-gateway WORK_FENCED·WORK_STOPPED)."),
])
def test_only_here_is_said_when_no_other_service_had_an_error(monkeypatch, others, said):
    text = Tc([*OWN, *others]).ask(monkeypatch, *UI)[1].assistant_text
    conclusion = text.split("오류 로그에는")[0]
    assert said in conclusion and conclusion.count("같은 때 다른 서비스") == 1


def test_a_warning_here_beside_errors_elsewhere(monkeypatch):
    text = Tc([*startup("04:08:10"), *fenced("04:08:10", "tc-business")]).ask(monkeypatch, *UI)[1].assistant_text
    assert "같은 때 다른 서비스에 오류가 났습니다(tc-business WORK_FENCED·WORK_STOPPED)." in text and "에서만 났습니다" not in text


def test_an_earlier_incident_is_told_beside_the_leading_one(monkeypatch):
    rows = [*startup("03:00:00"), *REDIS[-7:-2], *(row | {"service": "tc-gateway"} for row in startup("01:00:00"))]
    text = Tc(rows).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert START in text and "이보다 앞서 난 다른 경고·오류 기록도 있으며, 이 사건과 이어지는지는 기록으로 확인되지 않습니다." in text and "로그에 없습니다" not in text


@pytest.mark.parametrize(("refused", "notice"), [
    ("tc.code.search", "관련 코드(HEARTBEAT_REDIS_UNCERTAIN)는 조회 권한이 없어 확인하지 못했습니다."), ("tc.logs.service", "조회 권한이 없어 확인하지 못했습니다.")])
def test_a_refused_step_leaves_the_conclusion(monkeypatch, refused, notice):
    built = Tc(REDIS, refused={refused: "DENIED"}).ask(monkeypatch, *GATEWAY)[1]
    assert START in built.assistant_text and notice in built.assistant_text and built.result_status == "PARTIAL"
    assert ("코드 설명에는" in built.assistant_text) == (refused != "tc.code.search")


def test_a_refused_start_tells_no_flow(monkeypatch):
    built = Tc(REDIS, refused={"tc.logs.errors": "DENIED"}).ask(monkeypatch, *GATEWAY)[1]
    assert "시작은" not in built.assistant_text and "되풀이" not in built.assistant_text and built.result_status == "DENIED"


def test_a_step_hidden_later_is_not_told(monkeypatch):
    """답하기 직전에 다시 본 권한으로 볼 수 없게 된 자료는 흐름·결론에도 남지 않습니다."""
    need = Tc(REDIS).ask(monkeypatch, *GATEWAY)[0]
    left = recheck(monkeypatch, need, lambda scope: scope.tool_id == "tc.logs.errors" and scope.resource_id == "ALL")
    gathered = {"error": None, "requirements": [left], "hasFacts": True}
    text = build_result(gathered, answer_draft(JOB, gathered, TC, "원인을 조사해 줘"), []).assistant_text
    assert START in text and "tc-business" not in text.split("관련 코드")[0] and "같은 때 다른" not in text


def test_a_reason_missing_from_the_code_is_told(monkeypatch):
    text = Tc(REDIS, code={}).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert START in text and "코드 설명에는" not in text and "관련 코드(HEARTBEAT_REDIS_UNCERTAIN)는 없습니다(0건)." in text
    # 코드는 있으나 설명이 없으면 설명이 있다고 하지 않습니다.
    bare = {"HEARTBEAT_REDIS_UNCERTAIN": [piece("nori-tc-gateway", "Runtime.java", 10, 'void stop() {\n    fenceNow("HEARTBEAT_REDIS_UNCERTAIN");\n}')]}
    text = Tc(REDIS, code=bare).ask(monkeypatch, *GATEWAY)[1].assistant_text
    assert "코드 설명에는" not in text and "nori-tc-gateway Runtime.java:10" in text


def test_the_call_limit_keeps_what_was_found(monkeypatch):
    built = Tc(REDIS, places=2).ask(monkeypatch, *GATEWAY)[1]
    assert START in built.assistant_text and "한 질문에서 조회할 수 있는 횟수를 넘어" in built.assistant_text


def test_an_answer_does_not_add_the_habitual_line(monkeypatch):
    for rows in (REDIS, UNLINKED, CHANNELS):
        assert HABIT not in Tc(rows).ask(monkeypatch, "investigateService", rows[0]["service"])[1].assistant_text


# 순서와 사건을 정하는 규칙


def when(second, nano=0):
    return f"2026-12-25T00:{second // 60:02d}:{second % 60:02d}.{nano:09d}Z"


def order(*marks):
    """(종류, 초)로 적은 기록을 [종류, 행, 시각, 묶음, 경고인지]로 만듭니다."""
    return [[kind, f"row:{place}", when(second), kind, False] for place, (kind, second) in enumerate(marks)]


def test_a_gap_splits_incidents():
    joined, = flows_of([order((0, 0), (1, GAP_SECONDS))])
    assert joined.steps == ((0, 0), (0, 1)) and len(joined.incidents) == 1
    assert sorted(flow.steps for flow in flows_of([order((0, 0), (1, GAP_SECONDS + 1))])) == [((0, 0),), ((0, 1),)]


def test_the_same_time_keeps_the_received_order_and_repeats_are_told_once():
    flow, = flows_of([order((1, 5), (0, 5), (1, 6))])
    assert flow.steps == ((0, 1), (0, 0)) and [mark.row for mark in flow.shown] == ["row:0", "row:1"] and flow.count == 3
    # 자료가 여럿이면 시각으로 섞습니다.
    flow, = flows_of([order((0, 9)), order((0, 3))])
    assert flow.steps == ((1, 0), (0, 0))


def test_only_a_mostly_whole_order_counts_as_the_same_flow():
    whole, short, single = [(0, 0), (1, 1), (2, 2)], [(0, 100), (2, 101)], [(0, 200)]
    flows = flows_of([order(*whole, *short, *single)])
    assert [(len(flow.steps), len(flow.incidents), flow.shorter) for flow in flows] == [(3, 2, 1), (1, 1, 0)]


@pytest.mark.parametrize(("text", "root", "front"), [
    ("저장 실패\na.B1Exception: 밖\n\tat a.B.c(B.java:1)\nCaused by: x.YException: 안\n\tat a.B.c(B.java:2)", "x.YException: 안", "저장 실패"),
    ("Resolved [a.b.CException: 형식이 다릅니다]", "a.b.CException: 형식이 다릅니다", "Resolved [a.b.CException: 형식이 다릅니다]"),
    ("java.lang.IllegalStateException: 닫힘", "java.lang.IllegalStateException: 닫힘", "java.lang.IllegalStateException: 닫힘"),
    ("Exception 없이 끝났습니다", None, "Exception 없이 끝났습니다"),
])
def test_the_innermost_exception(text, root, front):
    assert raised(text) == root and said(text) == front


def clue(root=None, reasons=(), codes=(), traces=()):
    return Clue(frozenset(reasons), tuple(codes), root, frozenset(traces))


@pytest.mark.parametrize(("clues", "chain"), [
    ([clue("a.X: 끊김 1"), clue("a.X: 끊김 2")], (0, [1])),  # 번호만 다른 같은 예외
    ([clue("a.X"), clue("a.X")], None),  # 문구가 없는 예외는 이름이 같아도 같은 일인지 모릅니다
    ([clue("a.X: 끊김"), clue("a.Y: 끊김")], None),
    ([clue("a.X: 끊김", codes=("GATE_LOST",)), clue(reasons=("GATE_LOST",)), clue()], (0, [1])),  # 앞의 코드를 이유로 적은 기록
    ([clue(), clue("a.X: 끊김", traces=("t",)), clue(traces=("t",))], (1, [2])),
])
def test_records_are_joined_only_by_what_they_say(clues, chain):
    assert chain_of(clues) == chain


def test_a_reason_is_read_from_the_record():
    found = clue_of(TC.intents["investigateService"], {"eventCode": "GW_STOPPED", "serviceObservations": "GW_STOPPED. reason=LEASE_LOST, id=3"})
    assert found.reasons == {"LEASE_LOST"} and found.codes[0] == "GW_STOPPED"


# 등록


def with_step(**changes):
    """시험 등록의 `code` 단계 입력이나 창을 바꾼 등록입니다."""
    steps = follow_ups()
    target = next(step for step in steps if step["id"] == changes.pop("step", "code"))
    target.update(changes)
    return raw(steps)


INCIDENT = {"mode": "incident", "beforeMinutes": 1, "afterMinutes": 1}


@pytest.mark.parametrize("changes", [
    {"input": [{"step": "logs", "output": "event", "from": "first"}]},
    {"input": [{"step": "logs", "output": "text", "match": "thrown"}]},  # 자리를 고를 정규식이 없습니다
    {"input": [{"step": "logs", "output": "text", "pattern": "at (.+)", "match": "last"}]},
    {"input": [{"step": "trace", "output": "error", "from": "incident"}]},  # 기간을 정해 읽지 않는 자료에는 사건이 없습니다
    {"step": "logs", "others": "service"},  # 대표 사건의 때를 읽지 않습니다
    {"step": "logs", "window": INCIDENT},  # 사건을 찾을 자료가 남지 않습니다
    {"step": "deploys", "window": INCIDENT | {"beforeMinutes": 0, "afterMinutes": 0}},
    {"step": "deploys", "window": INCIDENT | {"output": "at"}},
])
def test_a_wrong_incident_registration_is_refused(changes):
    with pytest.raises((ValueError, KeyError, TypeError)):
        load(with_step(**changes))


def test_an_incident_registration_is_read():
    rules = load(with_step(input=[{"step": "logs", "output": "text", "pattern": r"at (com\.[\w.]+)\(", "from": "incident", "match": "thrown"}]))
    entry, = next(step for step in rules.intents["probe"].follow_ups if step.id == "code").inputs
    assert entry.incident and entry.thrown
    others = next(step for step in TC.intents["investigateService"].follow_ups if step.others)
    assert others.others == "service" and others.window.incident
