"""앞에서 본 값으로 다음 조회를 고르는 반복과 그 결과의 형식을 봅니다."""

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from investigation_case import (
    FROM, JOB, TO, Host, answer, follow_ups, investigate, load, need_item, raw, recheck, reply, status, trace,
)

from nori_ai_broker import execution
from nori_ai_broker.authorization import Scope
from nori_ai_broker.host import QueryResult
from nori_ai_broker.knowledge.workflow import observation_request
from nori_ai_broker.scheduler import WRITING_WAIT_SECONDS

RULES = load()


def changed(place, **parts):
    steps = follow_ups()
    steps[place] |= parts
    return steps


def error(number, **extra):
    return {"service": "lab-gate", "level": "ERROR", "event": f"E_{number}", "text": f"실패 {number}", "at": f"2026-12-01T00:{number:02d}:00Z",
            "trace": trace(number)} | extra


# 1. 등록

def test_steps_may_point_at_each_other_in_both_directions():
    steps = changed(0, input=[{"value": "target"}, {"step": "deploys", "output": "name"}])
    rule = load(raw(steps)).intents["probe"]
    assert [step.id for step in rule.follow_ups] == ["logs", "trace", "code", "deploys"]
    assert rule.follow_ups[0].inputs[1].step == "deploys" and rule.follow_ups[3].window.before == 1440


@pytest.mark.parametrize(("place", "parts"), [
    (0, {"tool": "lab.none"}), (0, {"resourceArgument": "scope"}), (0, {"limit": 0}), (0, {"limit": 4}), (0, {"id": "main"}), (0, {"id": "trace"}),
    (0, {"outputs": {"none": {"path": "none", "kind": "string", "unit": "string", "cardinality": "multiple", "selectors": [], "evidence": "row",
                              "description": "없는 칸", "matches": []}}}),
    (0, {"window": {"mode": "request", "beforeMinutes": 0}}), (0, {"window": {"mode": "later"}}),
    (0, {"window": {"mode": "around", "output": "loggedAt", "beforeMinutes": 5, "afterMinutes": 5}}),
    (0, {"problem": {"loggedAt": []}}), (0, {"problem": {"none": []}}), (0, {"input": []}), (0, {"input": [{"value": "other"}]}),
    (1, {"input": [{"step": "none", "output": "traceId"}]}), (1, {"input": [{"step": "logs", "output": "none"}]}),
    (1, {"input": [{"step": "trace", "output": "error"}]}), (1, {"input": [{"step": "logs", "output": "loggedAt"}]}),
    (1, {"input": [{"step": "logs", "output": "text", "pattern": "("}]}), (1, {"input": [{"step": "logs", "output": "text", "pattern": "a"}]}),
    (1, {"input": [{"step": "logs", "output": "text", "pattern": "(a)(b)"}]}), (1, {"window": {"mode": "request"}}), (1, {"unknown": 1}),
])
def test_wrong_steps_are_refused_when_loading(place, parts):
    with pytest.raises((ValueError, KeyError, TypeError, re.error)):  # 등록 파일을 읽는 쪽이 거절로 다루는 예외입니다
        load(raw(changed(place, **parts)))


def test_only_investigations_take_up_to_eight_steps():
    value = raw()
    value["intents"]["talks"]["followUps"] = follow_ups()
    with pytest.raises(ValueError):
        load(value)
    many = [follow_ups()[3] | {"id": f"d{number}"} for number in range(9)]
    assert len(load(raw(many[:8])).intents["probe"].follow_ups) == 8
    for steps in (many, "logs", [None]):
        with pytest.raises((ValueError, TypeError)):
            load(raw(steps))
    without_window = {name: part for name, part in follow_ups()[0].items() if name != "window"}
    with pytest.raises(ValueError):
        load(raw([without_window]))


# 2. 반복

@pytest.mark.parametrize("comparison", ["parallel", "serial"])
def test_a_normal_chain_reaches_logs_traces_code_and_deploys(monkeypatch, comparison):
    host = Host(load(raw(comparison=comparison)))
    need = investigate(monkeypatch, host)
    assert host.sent == [
        ("lab.talk", "B-1", [FROM, TO]), ("lab.logs", "B-1", [FROM, TO]), ("lab.deploys", "B-1", ["2026-11-30T00:00:00Z", TO]),
        ("lab.trace", trace(1), None), ("lab.trace", trace(2), None), ("lab.code", "com.nori.lab.Pool.take", None), ("lab.code", "POOL_EMPTY", None)]
    assert need["error"] is None and [operand.get("step") for operand in need["inputs"]] == [None, "logs", "deploys", "trace", "trace", "code", "code"]
    assert {"names", "logs.text", "trace.error", "code.line", "deploys.name"} <= need["facts"].keys()
    assert [value["value"] for value in need["facts"]["trace.error"]["values"]] == ["응답이 없습니다"] * 2
    first = next(entry for entry in need["steps"] if entry["id"] == "code")
    assert first == {"id": "code", "description": "관련 코드", "tool": "lab.code", "arguments": {"symbol": "com.nori.lab.Pool.take"}, "status": "SUCCESS",
                     "count": 1, "origin": {"step": "logs", "output": "text", "value": "com.nori.lab.Pool.take"}, "input": 5}


def test_step_scopes_hold_what_the_value_came_from(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    code = next(operand for operand in need["inputs"] if operand.get("step") == "code")
    assert {("lab.logs", "text"), ("lab.code", "body")} <= {(scope["toolId"], scope["fieldId"]) for scope in code["scopes"]}
    assert {("lab.trace", "error"), ("lab.deploys", "name")} <= {(scope["toolId"], scope["fieldId"]) for scope in need["scopes"]}


def test_the_same_question_is_never_asked_twice(monkeypatch):
    steps = follow_ups()
    # 다른 단계가 주 조회나 앞 단계와 같은 도구·인자를 부르게 합니다.
    steps += [{"id": "again", "tool": "lab.talk", "source": "lab.talk", "resourceArgument": "box", "description": "통신 다시", "limit": 1,
               "input": [{"value": "target"}], "window": {"mode": "request"}, "outputs": {"name": follow_ups()[3]["outputs"]["name"]}},
              follow_ups()[3] | {"id": "more"}]
    host = Host(load(raw(steps)))
    need = investigate(monkeypatch, host)
    assert len({(tool, resource, str(period)) for tool, resource, period in host.sent}) == len(host.sent) == 7
    assert {entry["id"]: "input" in entry for entry in need["steps"]}["more"] is False


def test_candidates_are_ordered_by_count_then_time_then_value(monkeypatch):
    items = [error(10, trace=trace(3)), error(11, trace=trace(3)), error(20, trace=trace(5)), error(20, trace=trace(4)), error(5, trace=trace(1))]
    sent = []
    for rows in (items, items[::-1]):
        host = Host(load(raw(changed(1, limit=3))), logs=rows)
        investigate(monkeypatch, host)
        sent.append([resource for tool, resource, _ in host.sent if tool == "lab.trace"])
    assert sent == [[trace(3), trace(4), trace(5)]] * 2


def test_only_problem_rows_lead_to_the_next_read(monkeypatch):
    host = Host(RULES, logs=[error(1), *({"level": "INFO", "event": "FINE", "text": "정상", "at": FROM, "trace": trace(7)} for _ in range(5))])
    investigate(monkeypatch, host)
    assert [resource for tool, resource, _ in host.sent if tool in {"lab.trace", "lab.code"}] == [trace(1), "E_1"]


def test_values_that_are_masked_or_blank_are_not_sent(monkeypatch):
    host = Host(RULES, logs=[error(1, event="password=hunter2secret", trace=" ")])
    need = investigate(monkeypatch, host)
    assert {tool for tool, _, _ in host.sent} == {"lab.talk", "lab.logs", "lab.deploys"}
    assert status(need) == {"logs": "SUCCESS", "deploys": "SUCCESS", "trace": "NO_INPUT", "code": "NO_INPUT"}


def test_around_window_follows_the_time_of_the_row(monkeypatch):
    steps = changed(3, input=[{"step": "logs", "output": "service"}], window={"mode": "around", "output": "loggedAt", "beforeMinutes": 30, "afterMinutes": 5})
    host = Host(load(raw(steps)))
    investigate(monkeypatch, host)
    assert ("lab.deploys", "lab-gate", ["2026-12-01T00:00:00Z", "2026-12-01T00:35:00Z"]) in host.sent


def test_steps_that_feed_each_other_stop_after_three_rounds(monkeypatch):
    steps = [{"id": name, "tool": "lab.code", "source": "lab.code", "resourceArgument": "symbol", "description": name, "limit": 3,
              "input": [*([{"value": "const", "const": "S0"}] if name == "left" else []), {"step": other, "output": "path"}],
              "outputs": {"path": follow_ups()[2]["outputs"]["path"]}} for name, other in (("left", "right"), ("right", "left"))]
    host = Host(load(raw(steps)), code={f"S{number}": [{"path": f"S{number + 1}"}] for number in range(9)})
    need = investigate(monkeypatch, host)
    assert [resource for _, resource, _ in host.sent[1:]] == ["S0", "S1", "S2"]
    assert [entry["id"] for entry in need["steps"]] == ["left", "right", "left"]


def test_limits_stop_the_rest_and_say_so(monkeypatch):
    need = investigate(monkeypatch, host := Host(load(raw(tools=4))))
    assert [tool for tool, _, _ in host.sent] == ["lab.talk", "lab.logs", "lab.deploys", "lab.trace"]
    assert [(entry["id"], entry["status"]) for entry in need["steps"]] == [
        ("logs", "SUCCESS"), ("deploys", "SUCCESS"), ("trace", "SUCCESS"), ("trace", "CALL_LIMIT"), ("code", "CALL_LIMIT")]
    assert need["error"] is None and "code.line" not in need["facts"]
    investigate(monkeypatch, host := Host(load(raw(per_tool=1))))
    assert [tool for tool, _, _ in host.sent].count("lab.trace") == 1


def test_calls_of_waiting_needs_are_left_for_them(monkeypatch):
    other = need_item(RULES, index=2, intent="history")
    del other["requirements"]
    limited = load(raw(tools=5))
    investigate(monkeypatch, alone := Host(limited))
    investigate(monkeypatch, shared := Host(limited), need_item(limited, others=[other]))
    assert (len(alone.sent), len(shared.sent)) == (5, 4)
    # 이미 끝난 요구의 몫은 남기지 않습니다.
    done = investigate(monkeypatch, Host(limited), {**other, "outputs": ["name"], "requirements": [other]})
    investigate(monkeypatch, after := Host(limited), need_item(limited, others=[other]), {1: done})
    assert len(after.sent) == 5
    # 같은 도구의 한도도 남겨 둡니다.
    investigate(monkeypatch, per_tool := Host(load(raw(per_tool=1))), need_item(limited, others=[other]))
    assert "lab.deploys" not in {tool for tool, _, _ in per_tool.sent}


def test_no_new_read_starts_when_time_is_short(monkeypatch):
    host = Host(RULES)
    host.refusals = {"lab.trace": "TIME_LIMIT", "lab.code": "TIME_LIMIT"}
    need = investigate(monkeypatch, host)
    assert status(need) == {"logs": "SUCCESS", "deploys": "SUCCESS", "trace": "TIME_LIMIT", "code": "TIME_LIMIT"} and need["error"] is None


@pytest.mark.parametrize("comparison", ["parallel", "serial"])
@pytest.mark.parametrize("stop", range(1, 7))
def test_a_stopped_investigation_continues_from_what_was_confirmed(monkeypatch, comparison, stop):
    rules = load(raw(comparison=comparison))
    whole = investigate(monkeypatch, complete := Host(rules))
    host = Host(rules)
    host.stop_after = stop
    with pytest.raises((ConnectionError, ExceptionGroup)):
        investigate(monkeypatch, host)
    before, host.stop_after = list(host.sent), None
    assert len(before) == stop
    assert investigate(monkeypatch, host) == whole
    assert sorted(map(str, host.sent)) == sorted(map(str, complete.sent)) and host.sent[:stop] == before


# 3. 단계의 실패와 빈 결과

@pytest.mark.parametrize("failure", ["DENIED", "SOURCE_UNAVAILABLE", "TIMEOUT", "WORKER_INTERRUPTED"])
@pytest.mark.parametrize("tool", ["logs", "trace", "code", "deploys"])
def test_a_failed_step_stays_in_the_step(monkeypatch, tool, failure):
    need = investigate(monkeypatch, Host(RULES, **{tool: reply(f"lab.{tool}", "x", status=failure)}))
    assert need["error"] is None and "names" in need["facts"] and not any(name.startswith(f"{tool}.") for name in need["facts"])
    found = status(need)
    assert found[tool] == failure and found["deploys" if tool != "deploys" else "logs"] == "SUCCESS"
    if tool == "logs":
        assert found["trace"] == found["code"] == "DEPENDENCY_UNVERIFIED"


def test_an_empty_step_is_a_confirmed_zero(monkeypatch):
    need = investigate(monkeypatch, Host(RULES, logs=[], deploys=[]))
    assert need["error"] is None and status(need) == {"logs": "EMPTY", "deploys": "EMPTY", "trace": "NO_INPUT", "code": "NO_INPUT"}
    assert [entry["count"] for entry in need["steps"] if "count" in entry] == [0, 0]


@pytest.mark.parametrize(("main", "error"), [([], None), (reply("lab.talk", "B-1", status="DENIED"), "PARTIAL"),
                                             (reply("lab.talk", "B-1", status="SOURCE_UNAVAILABLE"), "PARTIAL")])
def test_steps_go_on_without_the_main_read(monkeypatch, main, error):
    need = investigate(monkeypatch, host := Host(RULES, talk=main))
    assert len(host.sent) == 7 and need["error"] == error and "logs.text" in need["facts"]


def test_a_refused_name_may_be_unregistered(monkeypatch):
    refused = QueryResult("DENIED")
    need = investigate(monkeypatch, Host(RULES, talk=refused, logs=refused, deploys=refused))
    _, result = answer(RULES, need)
    assert result.assistant_text.startswith("B-1은 등록되지 않았거나 조회 권한이 없어 통신 기록을 확인할 수 없습니다.\n서버 로그는 조회 권한이 없어 ")
    assert (result.job_status, result.result_status) == ("FAILED", "DENIED")
    # 이어서 한 조회가 이 대상을 읽었으면 있는 이름입니다.
    need = investigate(monkeypatch, Host(RULES, talk=refused))
    text = answer(RULES, need)[1].assistant_text
    assert "B-1의 통신 기록은 조회 권한이 없어 확인할 수 없습니다." in text and "등록되지" not in text


def test_the_need_fails_only_when_everything_failed(monkeypatch):
    down = QueryResult("SOURCE_UNAVAILABLE")
    need = investigate(monkeypatch, Host(RULES, talk=down, logs=down, deploys=down))
    assert need["error"] == "SOURCE_UNAVAILABLE" and not need["facts"]
    need = investigate(monkeypatch, Host(RULES, talk=down, logs=down, deploys=[]))
    assert need["error"] == "PARTIAL"


def test_many_rows_are_counted_whole_but_kept_short(monkeypatch):
    rows = [{"level": "INFO", "text": "정상", "at": FROM} for _ in range(60)] + [
        error(number % 60, event="SAME", text=f"실패 {number}", trace=None) for number in range(30)] + [error(59, event="OTHER")]
    need = investigate(monkeypatch, Host(RULES, logs=reply("lab.logs", "B-1", rows, total=len(rows))))
    logs = next(operand for operand in need["inputs"] if operand.get("step") == "logs")
    seen = logs["observed"]
    assert (seen["rows"], seen["total"], seen["whole"], seen["problems"], [group["count"] for group in seen["groups"]]) == (91, 91, True, 31, [30, 1])
    assert (seen["first"], seen["last"]) == ("2026-12-01T00:00:00Z", "2026-12-01T00:59:00Z")
    kept = {value["row"] for value in logs["facts"]["event"]["values"]}
    assert len(kept) == 20 and {group["rows"][0] for group in seen["groups"]} <= kept


# 4. 지금의 권한

def test_a_revoked_step_leaves_nothing_behind(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    current = recheck(monkeypatch, need, lambda scope: scope.tool_id == "lab.logs")
    assert current["error"] is None and set(current["facts"]) == {"names", "deploys.name", "deploys.at", "deploys.status"}
    # 로그의 값으로 고른 추적·코드도 함께 사라지고, 무엇으로 조회했는지도 남지 않습니다.
    assert {entry["id"]: entry["status"] for entry in current["steps"]} == {"logs": "DENIED", "deploys": "SUCCESS", "trace": "DENIED", "code": "DENIED"}
    assert not any(word in repr(current) for word in ("POOL_EMPTY", "com.nori", trace(1), "연결 풀"))
    hidden = [entry for entry in current["steps"] if entry["status"] == "DENIED"]
    assert not any({"count", "origin", "arguments"} & entry.keys() for entry in hidden)


def test_revoking_the_main_read_keeps_the_steps(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    current = recheck(monkeypatch, need, lambda scope: scope.tool_id == "lab.talk")
    assert current["error"] == "DENIED" and "names" not in current["facts"] and "logs.text" in current["facts"]


def test_unchanged_permissions_change_nothing(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    current = recheck(monkeypatch, need, lambda _: False)
    assert current["steps"] == need["steps"] and current["facts"] == need["facts"] and current["error"] is None


# 5. 등록하지 않은 조사와 문서 검색

def test_an_investigation_without_steps_is_unchanged(monkeypatch):
    plain, with_steps = load(raw([])), investigate(monkeypatch, Host(RULES))
    need = investigate(monkeypatch, host := Host(plain))
    assert [tool for tool, _, _ in host.sent] == ["lab.talk"] and "steps" not in need and set(need["facts"]) == {"names"}
    operand, = need["inputs"]
    assert not {"step", "observed", "origin", "arguments"} & operand.keys()
    assert operand == with_steps["inputs"][0] and need["facts"]["names"] == with_steps["facts"]["names"]


def test_documents_are_searched_with_the_found_problem(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    item = need_item(RULES) | {"optionalDocument": "document.user"}
    request = observation_request(item, RULES.intents["probe"], need)
    assert request["targets"] == ["POOL_EMPTY", "IllegalStateException", "응답이 없습니다", "HELLO"]
    assert {"lab.logs", "lab.trace", "lab.talk"} == {scope["toolId"] for scope in request["scopes"]}
    plain = investigate(monkeypatch, Host(load(raw([]))))
    assert observation_request(item, load(raw([])).intents["probe"], plain)["targets"] == ["HELLO"]


# 6. 원장

class Ledger:
    """조회 자리를 잡는 데 쓰는 원장입니다."""

    def __init__(self, monkeypatch, left=120, stages=(), sent=(), live=True):
        now = datetime(2026, 12, 1, tzinfo=UTC)
        self.stages, self.saved, self.sent = dict(stages), {}, set(sent)
        self.pool = SimpleNamespace(connection=self.connection)

        async def current(*_):
            return {"expires_at": now + timedelta(seconds=left)} if live else None

        async def stage(_db, _job, name):
            return self.stages.get(name)

        async def one(_db, _query, parameters):
            return {"?column?": 1} if parameters[0] in self.sent else None

        async def time(_db):
            return now

        async def add(_db, _job, name, _role, request):
            self.stages[name] = {"state": "PENDING", "input": request, "result": None}

        async def save(_db, _job, name, result):
            self.saved[name] = result["status"]

        for name, function in {"_current": current, "_stage": stage, "one": one, "current_time": time, "_add_stage": add, "_save": save}.items():
            monkeypatch.setattr(execution, name, function)

    @asynccontextmanager
    async def connection(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, *_):
        rows = [{"stage": name, "tool": stage["input"]["tool"]} for name, stage in self.stages.items()]

        async def fetchall():
            return rows
        return SimpleNamespace(fetchall=fetchall)

    def reserve(self, rules=RULES, tool="lab.logs", waiting=()):
        return asyncio.run(execution._reserve_call(self, JOB, rules, {"index": 1}, "logs/0", {"tool": tool}, list(waiting)))


PLACE = f"{execution.CALL_PREFIX}1/logs/0"


def held(number, tool="lab.talk"):
    return {f"{execution.CALL_PREFIX}{index + 2}/0": {"state": "CONFIRMED", "input": {"tool": tool}, "result": {}} for index in range(number)}


def test_a_place_is_taken_once(monkeypatch):
    ledger = Ledger(monkeypatch)
    assert ledger.reserve() is None and ledger.stages[PLACE]["input"] == {"tool": "lab.logs"}
    assert ledger.reserve() is None and len(ledger.stages) == 1


@pytest.mark.parametrize(("left", "reason"), [(WRITING_WAIT_SECONDS + 5, None), (WRITING_WAIT_SECONDS + 4, None), (WRITING_WAIT_SECONDS + 3, "TIME_LIMIT"),
                                              (WRITING_WAIT_SECONDS, "TIME_LIMIT"), (0, "TIME_LIMIT")])
def test_the_time_to_send_a_writing_is_left(monkeypatch, left, reason):
    ledger = Ledger(monkeypatch, left)
    assert ledger.reserve() == reason and (PLACE in ledger.stages) == (reason is None)


def test_a_started_read_is_finished_and_an_unsent_one_is_closed_when_time_is_short(monkeypatch):
    waiting = {PLACE: {"state": "PENDING", "input": {"tool": "lab.logs"}, "result": None}}
    ledger = Ledger(monkeypatch, 10, waiting, [execution.uuid5(JOB["id"], PLACE)])
    assert ledger.reserve() is None and not ledger.saved
    ledger = Ledger(monkeypatch, 10, waiting)
    assert ledger.reserve() is None and ledger.saved == {PLACE: "TIME_LIMIT"}
    ledger = Ledger(monkeypatch, 10, {PLACE: waiting[PLACE] | {"state": "CONFIRMED"}})
    assert ledger.reserve() is None and not ledger.saved


def test_limits_count_other_calls_and_waiting_ones_once(monkeypatch):
    rules = load(raw(tools=4, per_tool=2))
    first = f"{execution.CALL_PREFIX}2/0"
    assert Ledger(monkeypatch, stages=held(3)).reserve(rules) is None
    assert Ledger(monkeypatch, stages=held(4)).reserve(rules) == "CALL_LIMIT"
    assert Ledger(monkeypatch, stages=held(2, "lab.logs")).reserve(rules) == "CALL_LIMIT"
    assert Ledger(monkeypatch, stages=held(3)).reserve(rules, waiting=[(first, "lab.talk")]) is None
    assert Ledger(monkeypatch, stages=held(3)).reserve(rules, waiting=[(f"{execution.CALL_PREFIX}9/0", "lab.talk")]) == "CALL_LIMIT"
    assert Ledger(monkeypatch, stages=held(1, "lab.logs")).reserve(rules, waiting=[(f"{execution.CALL_PREFIX}9/0", "lab.logs")]) == "CALL_LIMIT"


def test_a_lost_job_takes_no_place(monkeypatch):
    ledger = Ledger(monkeypatch, live=False)
    assert ledger.reserve() == "SOURCE_UNAVAILABLE" and not ledger.stages


# 7. 요구의 피연산자를 세는 곳

def test_the_next_question_still_points_at_the_investigated_target(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    scopes = [Scope.load(scope) for scope in need["scopes"]]
    record = need | {"revision": "rev", "requested": ["names"], "clarification": []}
    history = [{"id": UUID(int=1), "revision": "rev", "status": "PARTIAL", "position": 1, "snapshot": None, "question": "질문", "answer": "답",
                "result": {"status": "PARTIAL"}, "result_dependencies": {"hostScopes": need["scopes"]},
                "gathered": {"requirements": [record], "error": None, "hasFacts": True},
                "plan": {"requirements": [{"id": need["id"], "intent": "probe", "error": None}], "error": None}}]
    job = {"revision": "rev", "permission_codes": ["READ"]}
    turn, = asyncio.run(execution._prompt_history(SimpleNamespace(), job, RULES, history, dict.fromkeys(scopes, "ALLOW")))
    assert {item["tag"] for item in turn["references"]} == {"target", "period"}


def test_another_need_takes_its_value_from_the_main_read_only(monkeypatch):
    done = {0: investigate(monkeypatch, Host(RULES, talk=[{"name": "HELLO", "at": FROM}]))}
    bind = {"producerNeed": 0, "output": "names", "selector": "ONLY", "offsetMinutes": 0}
    chosen = execution._selected(bind, done, "그 통신 기록", RULES.intents["probe"])
    assert chosen is not None and "HELLO" in repr(chosen)
    assert execution._selected(bind | {"output": "text"}, done, "그 로그", RULES.intents["probe"]) is None
