"""호스트가 구간 전체를 센 요약 항목으로 건수·처음·마지막을 확정하는지 확인합니다."""

import asyncio
from types import SimpleNamespace

import pytest
from classified import graph, row
from test_target_execution import JOB, execute
from wide import TOOLS, WIDE_DAY, with_failures

from nori_ai_broker import execution
from nori_ai_broker.answers import answer_draft, build_result, shown_time
from nori_ai_broker.authorization import Scope
from nori_ai_broker.host import QueryResult
from nori_ai_broker.registration import WorkflowRegistration
from nori_ai_broker.understanding.convert import to_plan


TOOL = "wide.failures"
FIRST, LAST = "2026-12-01T00:00:01Z", "2026-12-01T23:59:58Z"
FAILURES = with_failures()
CUT = {"status": "PARTIAL", "missing_fields": ("truncatedItems",),
       "retention": {"missingRanges": [{"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T12:00:00Z"}], "unverifiedRanges": []}}


def rows(*times: str) -> list[dict[str, object]]:
    return [{"ref": f"row:{index}", "values": {"name": f"F{index}", "occurredAt": time}} for index, time in enumerate(times)]


def total(count: int, first: str = FIRST, last: str = LAST) -> dict[str, object]:
    return {"ref": "summary", "values": {"total": {"count": count, "firstAt": first, "lastAt": last}}}


def answer(*items: dict[str, object], status: str = "SUCCESS", blocked: tuple[str, ...] = (), **extra: object) -> QueryResult:
    """`blocked`는 호스트가 권한 때문에 뺀 필드입니다."""
    kept, scopes = [], []
    for item in items:
        values: dict[str, object] = {}
        for name, value in item["values"].items():
            for path, part in ({f"{name}.{key}": part for key, part in value.items()} if isinstance(value, dict) else {name: value}).items():
                if path in blocked:
                    continue
                if "." in path:
                    values.setdefault(name, {})[path.split(".")[1]] = part
                else:
                    values[name] = part
                scopes.append(Scope.for_resource(TOOL, "tc-gateway", TOOLS[TOOL], item["ref"], path))
        if values:
            kept.append({"ref": item["ref"], "values": values})
    if not kept:
        scopes = [Scope.for_resource(TOOL, "tc-gateway", TOOLS[TOOL])]
    return QueryResult("PARTIAL" if blocked else status, tuple(kept), tuple(scopes), **extra)


def run(monkeypatch: pytest.MonkeyPatch, ask: str, result: QueryResult, registration: WorkflowRegistration = FAILURES) -> dict:
    need, _ = execute(monkeypatch, registration, f"{WIDE_DAY} 게이트웨이 {ask}", "failures", result, "tc-gateway")
    return need


def outcome(need: dict, ask: str = "장애 알려 줘") -> tuple[str, str]:
    """작성 모델의 문장 없이 서버가 만든 최종 상태와 답입니다."""
    gathered = {"error": None, "requirements": [need], "hasFacts": bool(need["facts"])}
    built = build_result(gathered, answer_draft(JOB, gathered, FAILURES, ask, "2026-12-03T00:00:00Z"), [])
    return built.result_status, built.assistant_text


COUNT, WHEN, FIRST_ONLY, BOTH, LIST = ("장애 건수 알려 줘", "마지막 장애 발생 시각 알려 줘", "처음 장애 발생 시각 알려 줘",
                                       "장애의 첫 발생 시각과 마지막 발생 시각 알려 줘", "장애 기록 보여 줘")
MANY = rows(LAST, *(f"2026-12-01T22:{index:02d}:00Z" for index in range(59)), *(f"2026-12-01T21:{index:02d}:00Z" for index in range(39)))


# 1. 건수

def test_no_event_is_confirmed_by_the_state(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, COUNT, answer(status="EMPTY"))
    fact = need["facts"]["count"]
    assert [value["value"] for value in fact["values"]] == [0] and fact["complete"] and need["error"] is None
    assert outcome(need)[0] == "SUCCESS"
    # 첫 시각은 없는 값이므로 사실도 오류도 만들지 않습니다.
    need = run(monkeypatch, WHEN, answer(status="EMPTY"))
    assert need["facts"] == {} and need["error"] is None


@pytest.mark.parametrize(("count", "items", "state"), [
    (1, rows(LAST), {}), (3, rows(LAST, FIRST, FIRST), {}), (150, MANY, CUT), (150, MANY, {"status": "PARTIAL"}),
])
def test_summary_count_is_the_whole_count(monkeypatch: pytest.MonkeyPatch, count: int, items: list[dict[str, object]],
                                          state: dict[str, object]) -> None:
    need = run(monkeypatch, COUNT, answer(total(count), *items, **state))
    fact, = need["facts"].values()
    value, = fact["values"]
    assert (value["value"], value["row"], value["field"]) == (count, "summary", "total.count")
    assert [(scope["rowId"], scope["fieldId"]) for scope in value["scopes"]] == [("summary", "total.count")]
    assert fact["complete"] and need["error"] is None
    status, text = outcome(need)
    assert status == "SUCCESS" and f"{count}건" in text and "확인하지 못한" not in text


def test_count_without_summary_follows_the_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, COUNT, answer(*rows(LAST, FIRST)))
    value, = need["facts"]["count"]["values"]
    assert value["value"] == 2 and value["rowIds"] == ["row:0", "row:1"] and need["error"] is None
    need = run(monkeypatch, COUNT, answer(*MANY, **CUT))
    assert need["facts"] == {} and need["error"] == "PARTIAL"


def test_blocked_summary_field_is_not_a_summary_nor_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, COUNT, answer(total(2), *rows(LAST, FIRST), blocked=("total.count",)))
    assert need["facts"] == {} and need["error"] == "PARTIAL"
    # 건수만 막혔으면 시각은 그대로 확정입니다.
    need = run(monkeypatch, WHEN, answer(total(2), *rows(LAST, FIRST), blocked=("total.count",)))
    assert need["facts"]["at"]["complete"] and need["error"] is None
    need = run(monkeypatch, WHEN, answer(total(2), *rows(LAST, FIRST), blocked=("total.lastAt",)))
    assert not need["facts"]["at"]["complete"] and need["error"] == "PARTIAL"
    assert {value["row"] for value in need["facts"]["at"]["values"]} == {"row:0", "row:1"}


def test_summary_of_another_period_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, COUNT, answer(total(7, first="2026-11-30T00:00:00Z"), *rows(LAST), **CUT))
    assert need["facts"] == {} and need["error"] == "PARTIAL"


@pytest.mark.parametrize("word", ["비교해", "합쳐"])
def test_cut_lists_still_give_a_calculation(monkeypatch: pytest.MonkeyPatch, word: str) -> None:
    question = f"{WIDE_DAY} 게이트웨이와 비즈니스 장애 건수를 {word} 줘"
    calc = "비교" if word == "비교해" else "합계"
    planned = to_plan(graph(question, FAILURES, row(question, "failures", "tc-gateway", "tc-business", calc=calc)),
                      FAILURES, {}, {}, {}, JOB["id"], {})
    item, = planned["requirements"]
    for values in item["inputs"]:
        values.update(refScopes=[], refDocuments=[])
    replies = iter((answer(total(150), *MANY, **CUT), answer(total(120), *MANY, **CUT)))

    async def call(*_: object) -> dict:
        return next(replies).stored()

    monkeypatch.setattr(execution, "_execute_call", call)
    need = asyncio.run(execution._execute_need(None, JOB, FAILURES, item, {}, question))
    assert need["comparison"] == ([150, 120] if word == "비교해" else 270) and need["error"] is None


# 2. 처음·마지막

@pytest.mark.parametrize(("ask", "expected", "field"), [(WHEN, LAST, "total.lastAt"), (FIRST_ONLY, FIRST, "total.firstAt")])
@pytest.mark.parametrize(("count", "items", "state"), [
    (3, rows(LAST, "2026-12-01T10:00:00Z", FIRST), {}), (150, MANY, CUT), (4, rows(LAST, LAST, FIRST, FIRST), {}),
])
def test_summary_time_is_certain(monkeypatch: pytest.MonkeyPatch, ask: str, expected: str, field: str, count: int,
                                 items: list[dict[str, object]], state: dict[str, object]) -> None:
    need = run(monkeypatch, ask, answer(total(count), *items, **state))
    fact, = need["facts"].values()
    value, = fact["values"]
    assert (value["value"], value["field"], fact["complete"], need["error"]) == (expected, field, True, None)
    same = [item["ref"] for item in items if item["values"]["occurredAt"] == expected]
    assert value.get("matchedRows", []) == same
    protected = {(scope["rowId"], scope["fieldId"]) for scope in value["scopes"]}
    assert protected == {("summary", field), *((ref, "occurredAt") for ref in same)}
    status, text = outcome(need)
    assert status == "SUCCESS" and f"{'마지막' if ask == WHEN else '첫'} " in text and shown_time(expected) in text


def test_first_and_last_together(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, BOTH, answer(total(150), *MANY, **CUT))
    fact, = need["facts"].values()
    assert [(value["selector"], value["value"]) for value in fact["values"]] == [("EARLIEST", FIRST), ("LATEST", LAST)]
    assert fact["complete"] and need["error"] is None
    status, text = outcome(need)
    # 처음과 마지막은 값이 뒤바뀌지 않게 문장을 나눕니다.
    first, last = (next(line for line in text.splitlines() if word in line) for word in ("의 첫 ", "의 마지막 "))
    assert status == "SUCCESS" and shown_time(FIRST) in first and shown_time(LAST) in last and first != last


def test_first_and_last_from_the_whole_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, BOTH, answer(*rows(LAST, "2026-12-01T10:00:00Z", FIRST)))
    fact, = need["facts"].values()
    assert fact["displaySelectors"] == ["EARLIEST", "LATEST"] and fact["complete"]
    status, text = outcome(need)
    first, last = (next(line for line in text.splitlines() if word in line) for word in ("의 첫 ", "의 마지막 "))
    assert status == "SUCCESS" and shown_time(FIRST) in first and shown_time(LAST) in last
    # 못 읽은 구간이 모두 앞이면 마지막만 확정하고 처음은 확정하지 못했다고 적습니다.
    status, text = outcome(run(monkeypatch, BOTH, answer(*MANY, **CUT)))
    assert status == "PARTIAL" and "의 첫 " not in text and shown_time(LAST) in text and "처음은 전체를 확인하지 못해 확정할 수 없습니다" in text
    # 어느 구간을 못 읽었는지 모르면 둘 다 확정하지 않습니다.
    status, text = outcome(run(monkeypatch, BOTH, answer(*MANY, **CUT | {"retention": {"missingRanges": [], "unverifiedRanges": []}})))
    assert status == "PARTIAL" and "의 첫 " not in text and "의 마지막 " not in text and "확정할 수 없습니다" in text


def test_evidence_of_a_summary_time_tells_the_whole_count(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, WHEN, answer(total(150), *MANY, **CUT))
    gathered = {"error": None, "requirements": [need], "hasFacts": True}
    draft = answer_draft(JOB, gathered, FAILURES, WHEN, "2026-12-03T00:00:00Z")
    assert "전체 150건을 대조했습니다" in draft.evidence[0]["body"]
    current = recheck(monkeypatch, need, "total.count")
    assert "150" not in repr(current["facts"]) and "matched" not in current["facts"]["at"]


def test_time_without_summary_follows_the_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, WHEN, answer(*rows(LAST, FIRST)))
    fact = need["facts"]["at"]
    assert len(fact["values"]) == 2 and fact["displaySelector"] == "LATEST" and fact["complete"]
    status, text = outcome(need)
    assert status == "SUCCESS" and shown_time(LAST) in text and shown_time(FIRST) not in text
    # 못 읽은 구간이 모두 읽은 행보다 앞이면 마지막은 확정이고, 처음은 확정하지 못합니다.
    need = run(monkeypatch, WHEN, answer(*MANY, **CUT))
    assert need["error"] is None and shown_time(LAST) in outcome(need)[1]
    need = run(monkeypatch, WHEN.replace("마지막", "첫"), answer(*MANY, **CUT))
    assert not need["facts"]["at"]["complete"] and need["error"] == "PARTIAL"
    # 어느 구간을 못 읽었는지 모르면 마지막도 확정하지 못합니다.
    need = run(monkeypatch, WHEN, answer(*MANY, **CUT | {"retention": {"missingRanges": [], "unverifiedRanges": []}}))
    assert not need["facts"]["at"]["complete"] and need["error"] == "PARTIAL"


# 3. 목록을 함께 물은 경우

def test_only_the_cut_list_is_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, "장애 기록과 건수 보여 줘", answer(total(150), *MANY, **CUT))
    assert need["facts"]["count"]["complete"] and need["facts"]["count"]["values"][0]["value"] == 150
    assert not need["facts"]["name"]["complete"] and len(need["facts"]["name"]["values"]) == 99
    assert need["error"] == "PARTIAL"
    status, text = outcome(need)
    assert status == "PARTIAL" and "150건입니다" in text and "일부 자료만 확인했습니다" in text


def test_whole_list_does_not_count_the_summary_as_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, LIST, answer(total(2), *rows(LAST, FIRST)))
    fact = need["facts"]["name"]
    assert [value["row"] for value in fact["values"]] == ["row:0", "row:1"] and fact["complete"] and need["error"] is None


def test_unread_permission_is_still_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, COUNT, answer(total(150), *MANY, **CUT | {"warnings": ("PERMISSION_UNAVAILABLE",)}))
    assert need["error"] == "PERMISSION_UNAVAILABLE" and need["facts"]["count"]["complete"]


# 4. 다른 요구가 쓰는 선행값

def bound(need: dict, selector: str, output: str = "at") -> dict | None:
    binding = {"producerNeed": 0, "output": output, "selector": selector, "offsetMinutes": 0}
    values = {"target": "tc-gateway", "period": {"from": {"kind": "DEPENDENCY", "binding": binding}, "to": "2026-12-02T00:00:00Z"},
              "refScopes": []}
    return execution._call_inputs({}, values, FAILURES.intents["failures"], {0: need}, "")


@pytest.mark.parametrize("ask", [LIST, WHEN, "장애 발생 시각 보여 줘"])
@pytest.mark.parametrize(("selector", "expected", "field"), [("EARLIEST", FIRST, "total.firstAt"), ("LATEST", LAST, "total.lastAt")])
def test_dependent_query_uses_the_summary_time(monkeypatch: pytest.MonkeyPatch, ask: str, selector: str, expected: str,
                                               field: str) -> None:
    need = run(monkeypatch, "장애 기록과 발생 시각 보여 줘" if ask == LIST else ask, answer(total(150), *MANY, **CUT))
    request = bound(need, selector)
    assert request is not None and request["period"][0] == expected and request["bindings"]["from"]["row"] == "summary"
    assert ("summary", field) in {(scope["rowId"], scope["fieldId"]) for scope in request["scopes"]}


def test_same_time_rows_do_not_hide_the_summary_time(monkeypatch: pytest.MonkeyPatch) -> None:
    items = rows(LAST, LAST, FIRST)
    assert bound(run(monkeypatch, "장애 발생 시각 보여 줘", answer(total(3), *items)), "LATEST")["period"][0] == LAST
    assert bound(run(monkeypatch, "장애 발생 시각 보여 줘", answer(*items)), "LATEST") is None
    assert bound(run(monkeypatch, "장애 발생 시각 보여 줘", answer(*MANY, **CUT)), "LATEST") is None


def test_shown_last_time_is_not_the_only_time(monkeypatch: pytest.MonkeyPatch) -> None:
    assert bound(run(monkeypatch, WHEN, answer(total(150), *MANY, **CUT)), "ONLY") is None
    assert bound(run(monkeypatch, WHEN, answer(total(1, LAST, LAST), *rows(LAST))), "ONLY")["period"][0] == LAST


def test_summary_time_is_used_when_rows_have_no_time(monkeypatch: pytest.MonkeyPatch) -> None:
    result = answer(total(2), *rows(LAST, FIRST), blocked=("occurredAt",))
    need = run(monkeypatch, "장애 발생 시각 보여 줘", result)
    fact = need["facts"]["at"]
    assert [value["value"] for value in fact["values"]] == [FIRST, LAST] and not fact["complete"] and need["error"] == "PARTIAL"
    assert bound(need, "LATEST")["period"][0] == LAST


# 5. 답을 남기기 직전의 권한 재확인

def recheck(monkeypatch: pytest.MonkeyPatch, need: dict, *denied: str) -> dict:
    async def decide(*_: object, scopes: list[Scope], **__: object) -> dict[Scope, str]:
        return {scope: "DENY" if scope.field_id in denied else "ALLOW" for scope in scopes}

    monkeypatch.setattr(execution, "decide_scopes", decide)
    monkeypatch.setattr(execution.ExecutionIdentity, "from_job",
                        classmethod(lambda *_: SimpleNamespace(permissions=frozenset(), deadline=None)))
    gathered = {"error": None, "requirements": [need], "hasFacts": True}
    current, = asyncio.run(execution._current_results(SimpleNamespace(access=None), JOB, gathered))["requirements"]
    return current


def test_settled_need_stays_settled_after_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, COUNT, answer(total(150), *MANY, **CUT))
    current = recheck(monkeypatch, need)
    assert current["error"] is None and current["facts"]["count"]["values"] == need["facts"]["count"]["values"]
    assert outcome(current)[0] == "SUCCESS"
    current = recheck(monkeypatch, need, "total.count")
    assert current["error"] == "DENIED" and current["facts"] == {}


def test_revoked_summary_time_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    need = run(monkeypatch, "장애 발생 시각 보여 줘", answer(total(150), *MANY, **CUT))
    assert FIRST in repr(need["facts"])
    current = recheck(monkeypatch, need, "total.firstAt", "total.lastAt")
    assert FIRST not in repr([current["facts"], *(item["facts"] for item in current["inputs"])])
