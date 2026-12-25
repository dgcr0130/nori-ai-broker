"""같은 행에서 함께 읽은 칸과 질문의 조건으로 답하는지 봅니다.

등록은 업무가 다른 가짜 시스템(민원 창구)의 것입니다. 규칙이 등록한 이름표·표시값과 읽은 값에서만 나오는지 함께 확인합니다.
"""

import asyncio
import json
import re
from types import SimpleNamespace
from uuid import UUID

import pytest

from nori_ai_broker import execution
from nori_ai_broker.answer_check import rejection
from nori_ai_broker.answers import MAX_TALLIES, SENT_ROWS, answer_draft, build_result
from nori_ai_broker.authorization import Scope
from nori_ai_broker.host import QueryResult
from nori_ai_broker.registration import HostRegistration, ToolContract, _workflow

JOB = {"id": UUID(int=9), "revision": "rev"}
TOOL = "desk.papers"
DAY = ["2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"]
TOOLS = {
    TOOL: ToolContract("desk:string,from:instant,to:instant", "form:string,way:string,room:string,at:instant,note:string,"
                       "total.count:integer,total.firstAt:instant,total.lastAt:instant", frozenset({"READ"})),
    "desk.state": ToolContract("desk:string", "mode:string,jobs:strings", frozenset({"READ"})),
}


def output(path, label, kind="string", evidence="row", selectors=(), display=None):
    return {"path": path, "kind": kind, "unit": "건" if evidence == "count" else kind, "cardinality": "single" if evidence == "count" else "multiple",
            "selectors": list(selectors), "evidence": evidence, "description": label, "matches": [], **({"displayValues": display} if display else {})}


def intent(tool, outputs, period, **extra):
    return {"action": "READ", "description": "창구 기록을 읽습니다.", "matches": ["창구"], "targetType": "DESK", "periodRequired": period,
            "fields": ["target", *(["period"] if period else [])], "operations": ["COMPARE", "SUM", "DIFFERENCE"] if period else [], "tool": tool,
            "document": None, "source": tool, "resourceArgument": "desk", "maxMinutes": 44640, "maxOffset": 1440, "outputs": outputs, **extra}


def raw(per_tool=8, **extra):
    papers = {"form": output("form", "서류 이름"), "at": output("at", "서류 시각", "instant", "complete", ("ONLY", "LATEST", "EARLIEST")),
              "way": output("way", "처리 구분", display={"IN": "접수", "OUT": "발송"}), "room": output("room", "창구실"),
              "note": output("note", "서류 메모"), "count": output(None, "서류 건수", "integer", "count")}
    state = {"mode": output("mode", "창구 상태"), "jobs": output("jobs", "진행 업무의 번호", "strings")}
    return {"timezone": "Asia/Seoul", "limits": {"needs": 4, "tools": 12, "perTool": per_tool, "supplements": 0, "searchRounds": 0},
            "comparison": "parallel", "identifiers": {"DESK": {"explicit": r"D-\d+", "reference": r"\S{1,64}"}}, "contrasts": {"enabled": False, "pairs": []},
            "intents": {"papers": intent(TOOL, papers, True, summary={"count": "total.count", "first": "total.firstAt", "last": "total.lastAt"},
                                         **({"companions": ["form", "at", "way", "room"]} | extra)),
                        "state": intent("desk.state", state, False, companions=["mode", "jobs"])}}


def load(value=None):
    return _workflow(json.dumps(value or raw(), ensure_ascii=False).encode(), HostRegistration("", "", "", "", "", 8, "", TOOLS))[0]


RULES = load()


def rows(*found):
    """(서류, 구분, 창구실) 또는 (서류, 구분)입니다. 시각은 최신순입니다."""
    return [{"form": item[0], "way": item[1], "room": item[2] if len(item) > 2 else "R1",
             "at": f"2026-12-01T{20 - index // 60:02d}:{59 - index % 60:02d}:00Z"} for index, item in enumerate(found)]


def reply(items, tool=TOOL, *, desk="D-1", total=None, cut=False, status=None):
    """값이 None인 필드는 호스트가 보내지 않습니다."""
    found = [{"ref": f"row:{index}", "values": {name: value for name, value in item.items() if value is not None}} for index, item in enumerate(items)]
    paths = [(item["ref"], name) for item in found for name in item["values"]]
    if total is not None:
        times = sorted(item["values"]["at"] for item in found)
        found.append({"ref": "summary", "values": {"total": {"count": total, "firstAt": DAY[0] if cut else times[0], "lastAt": times[-1]}}})
        paths += [("summary", f"total.{name}") for name in ("count", "firstAt", "lastAt")]
    scopes = [Scope.for_resource(tool, desk, TOOLS[tool], ref, path) for ref, path in paths] or [Scope.for_resource(tool, desk, TOOLS[tool])]
    extra = {"missing_fields": ("truncatedItems",), "retention": {"missingRanges": [
        {"from": DAY[0], "to": min(item["at"] for item in items)}], "unverifiedRanges": []}} if cut else {}
    return QueryResult(status or ("PARTIAL" if cut else "SUCCESS" if items else "EMPTY"), tuple(found), tuple(scopes), **extra)


def ask(monkeypatch, question, outputs, *replies, intent="papers", rules=RULES, operation=None, selector=None, completed=None, **extra):
    """질문의 요구 하나를 조회까지 합니다. 조회는 준비한 응답을 차례로 돌려줍니다."""
    desks = ["D-1", "D-2"][:len(replies)] or ["D-1"]
    period = DAY if intent == "papers" else None
    inputs = [{"target": desk, "period": period, "output": outputs[0] if operation else None, "error": None, "refScopes": [], "refDocuments": [],
               "role": ("COMPARAND", "BASELINE")[index] if operation else None} for index, desk in enumerate(desks)]
    item = {"id": f"q{len(completed or {}) + 1}", "index": 1, "intent": intent, "outputs": list(outputs), "missingOutputs": [], "dependsOn": [],
            "operation": operation, "inputs": inputs, "planTargets": desks, **({"displaySelector": selector} if selector else {}), **extra}
    waiting = iter(replies)

    async def call(*_):
        return next(waiting).stored()

    monkeypatch.setattr(execution, "_execute_call", call)
    return asyncio.run(execution._execute_need(None, JOB, rules, item, completed or {}, question))


def answer(question, *needs, rules=RULES):
    gathered = {"error": None, "requirements": list(needs), "hasFacts": any(need["facts"] for need in needs)}
    draft = answer_draft(JOB, gathered, rules, question)
    return draft, build_result(gathered, draft, [])


def judged(draft, text, *words):
    """글에 낱말이 있는 사실들을 가리킨 문장의 판정입니다. 통과하면 None입니다."""
    cited = [next(item for item in draft.facts if word in item.text) for word in words]
    return rejection(text, cited, draft.question, draft.facts)


EIGHT = rows(("P-10", "OUT"), ("P-11", "OUT"), ("P-12", "IN"), ("P-13", "IN"), ("P-14", "OUT", "R2"), ("P-15", "IN"), ("P-16", "IN"), ("P-17", "IN"))
MANY = rows(*((f"P-{10 + index % 4}", "OUT" if index % 3 == 0 else "IN") for index in range(99)))


# 1. 등록

@pytest.mark.parametrize("companions", [["count"], ["none"], [], ["form", "form"], "form"])
def test_only_row_columns_can_be_companions(companions):
    with pytest.raises((ValueError, TypeError)):
        load(raw(companions=companions))


def test_a_question_can_use_the_same_tool_up_to_eight_times():
    assert load(raw(per_tool=8)).max_per_tool == 8
    with pytest.raises(ValueError):
        load(raw(per_tool=9))


def test_companions_are_optional():
    value = raw()
    del value["intents"]["papers"]["companions"]
    assert load(value).intents["papers"].companions == ()


# 2. 함께 읽은 칸의 저장

def test_companions_are_kept_apart_with_their_own_scopes(monkeypatch):
    need = ask(monkeypatch, "D-1 서류 이름", ["form"], reply(EIGHT))
    operand, = need["inputs"]
    assert set(operand["facts"]) == {"form"} == set(need["facts"]) and set(operand["companions"]) == {"at", "way", "room"}
    assert {(scope["rowId"], scope["fieldId"]) for value in operand["companions"]["way"]["values"] for scope in value["scopes"]} == {
        (f"row:{index}", "way") for index in range(8)}
    assert need["error"] is None


@pytest.mark.parametrize(("question", "kept"), [
    ("D-1 서류 목록", {"at", "way", "room"}), ("D-1 서류의 창구실은 빼고", {"at", "way"}), ("D-1 서류의 창구실도 알려 줘", {"at", "way", "room"}),
    ("D-1에서 발송한 서류", {"way", "at", "room"}),
    ("D-1 서류를 빠짐없이", {"at", "way", "room"})])
def test_long_lists_of_records_keep_what_was_read_together(monkeypatch, question, kept):
    need = ask(monkeypatch, question, ["form"], reply(MANY))
    companions = need["inputs"][0].get("companions", {})
    assert set(companions) == kept
    if "발송한" in question:
        # 조건 칸은 모든 행을 남겨야 셀 수 있고, 나머지 칸은 맞는 행만 남깁니다.
        assert len(companions["way"]["values"]) == 99 and len(companions["room"]["values"]) == 33 and not companions["room"]["read"]


@pytest.mark.parametrize(("question", "outputs", "shown", "absent"), [
    ("D-1 서류 이름만 알려 줘", ["form"], ["P-10, P-11"], ["05:59", "발송", "창구실"]),
    ("D-1 서류 이름과 시각만", ["form", "at"], ["P-10", "05:59"], ["발송", "창구실"]),
    ("D-1 서류에서 창구실은 빼 주세요", ["form"], ["P-10", "05:59", "발송"], ["창구실", "R1"]),
    ("D-1 서류의 창구실과 처리 구분은 빼 주세요", ["form"], ["P-10", "05:59"], ["발송", "창구실"]),
    ("D-1 서류 이름을 창구실 없이 알려 줘", ["form"], ["P-10", "발송"], ["창구실"]),
    ("D-1 서류를 처리 구분 상관없이 알려 줘", ["form"], ["P-10", "창구실 R1"], ["발송", "처리 구분"]),
    ("D-1 서류의 처리 구분도 알려 줘", ["form"], ["P-10", "처리 구분 발송"], []),
    # 조건을 보는 칸은 고르는 데만 쓰고, 부르지 않았으면 보여 주지 않습니다.
    ("D-1에서 발송한 서류 이름만", ["form"], ["발송인 서류 1건(전체 2건)", "P-10"], ["P-11", "05:59", "창구실"]),
    ("D-1 서류 건수만", ["count"], ["서류 건수는 2건"], ["P-10", "\n"]),
    ("D-1 서류는 몇 건?", ["count"], ["서류 건수는 2건"], ["P-10", "\n"]),
])
def test_only_the_asked_columns_are_shown(monkeypatch, question, outputs, shown, absent):
    need = ask(monkeypatch, question, outputs, reply(rows(("P-10", "OUT"), ("P-11", "IN")), total=2))
    draft, built = answer(question, need)
    text = built.assistant_text
    assert all(word in text for word in shown) and not any(word in text for word in absent), text
    assert built.result_status == "SUCCESS" and not draft.notices


def test_a_word_for_the_rows_is_not_a_column(monkeypatch):
    value = raw()
    value["intents"]["papers"]["outputs"]["form"]["description"] = "서류 항목"
    rules = load(value)
    for question in ("D-1에서 반려된 항목만 보여 줘", "D-1 서류 가운데 일부 항목만 볼 수 있으면 그것도 알려 줘"):
        need = ask(monkeypatch, question, ["form"], reply(rows(("P-10", "OUT"), ("P-11", "IN")), total=2), rules=rules)
        text = answer(question, need, rules=rules)[1].assistant_text
        assert "05:59" in text and "발송" in text, text


def test_a_column_with_words_for_its_absence_is_asked_too(monkeypatch):
    value = raw()
    state = value["intents"]["state"]
    del state["companions"]
    state["outputs"]["jobs"]["matches"] = ["업무\\s*번호"]
    rules, closed = load(value), [{"mode": "OPEN", "jobs": []}]
    for question, asked in (("D-1에서 업무 번호가 없으면 빈 목록으로 표시하고 창구 상태도 적어 줘", True), ("D-1 창구 상태 알려 줘", False),
                            ("D-1 업무 번호 말고 창구 상태만 알려 줘", False)):
        need = ask(monkeypatch, question, ["mode"], reply(closed, "desk.state"), intent="state", rules=rules)
        text = answer(question, need, rules=rules)[1].assistant_text
        assert "OPEN" in text and ("없" in text) == asked == ("jobs" in need["requested"]), text


def test_a_missing_companion_is_not_an_unread_answer(monkeypatch):
    need = ask(monkeypatch, "D-1 서류 이름", ["form"], reply([item | {"way": None, "room": None} for item in EIGHT]))
    assert need["error"] is None
    draft, built = answer("D-1 서류 이름", need)
    assert built.result_status == "SUCCESS" and not draft.notices


def recheck(monkeypatch, need, *denied):
    async def decide(*_, scopes, **__):
        return {scope: "DENY" if scope.field_id in denied else "ALLOW" for scope in scopes}

    monkeypatch.setattr(execution, "decide_scopes", decide)
    monkeypatch.setattr(execution.ExecutionIdentity, "from_job", classmethod(lambda *_: SimpleNamespace(permissions=frozenset(), deadline=None)))
    gathered = {"error": None, "requirements": [need], "hasFacts": True}
    current, = asyncio.run(execution._current_results(SimpleNamespace(access=None), JOB, gathered))["requirements"]
    return current


def test_a_revoked_companion_disappears_quietly(monkeypatch):
    current = recheck(monkeypatch, ask(monkeypatch, "D-1 서류 이름", ["form"], reply(EIGHT)), "room")
    assert current["error"] is None and set(current["inputs"][0]["companions"]) == {"at", "way"}
    assert not any(scope["fieldId"] == "room" for scope in current["scopes"]) and "R2" not in repr(current["inputs"])
    draft, built = answer("D-1 서류 이름", current)
    assert built.result_status == "SUCCESS" and not draft.notices


def test_a_revoked_condition_is_never_answered_with_every_row(monkeypatch):
    question = "D-1에서 발송한 서류는 몇 건?"
    need = ask(monkeypatch, question, ["count"], reply(EIGHT, total=8))
    assert "발송인 서류는 3건입니다(전체 8건)" in answer(question, need)[1].assistant_text
    draft, built = answer(question, recheck(monkeypatch, need, "way"))
    assert "0건" not in built.assistant_text and "3건" not in built.assistant_text and built.result_status == "PARTIAL"
    assert any("처리 구분" in notice and "OUT" in notice for notice in draft.notices)
    # 한쪽만 볼 수 없게 되어도 계산하지 않습니다.
    total = ask(monkeypatch, "D-1과 D-2에서 발송한 서류 합계", ["count"], reply(EIGHT, total=8), reply(EIGHT, total=8, desk="D-2"), operation="SUM")
    assert total["comparison"] == 6 and recheck(monkeypatch, total, "way")["comparison"] is None


# 3. 조건에 맞는 행

@pytest.mark.parametrize(("question", "filters"), [
    ("D-1에서 발송한 서류", [("way", ["OUT"], False)]),
    ("D-1에서 OUT 처리한 서류", [("way", ["OUT"], False)]),
    ("D-1에서 발송(OUT)으로 남은 서류", [("way", ["OUT"], False)]),
    ("D-1 접수와 발송 서류", [("way", ["IN", "OUT"], False)]),
    ("D-1에서 발송은 빼고 서류", [("way", ["OUT"], True)]),
    ("D-1에서 P-10과 P-11 말고 다른 서류", [("form", ["P-10", "P-11"], True)]),
    ("D-1에서 발송한 P-10 서류", [("way", ["OUT"], False), ("form", ["P-10"], False)]),
    ("D-1에서 접수발송 서류", []), ("D-1에서 받은 서류와 보낸 서류", []), ("D-1에서 발송기가 만든 서류", []),
])
def test_conditions_come_from_values_said_as_words(monkeypatch, question, filters):
    need = ask(monkeypatch, question, ["form"], reply(EIGHT))
    assert {(item["output"], tuple(item["values"]), item["excluded"]) for item in need.get("filters", [])} == {
        (name, tuple(values), excluded) for name, values, excluded in filters}


@pytest.mark.parametrize(("question", "expected", "absent"), [
    ("D-1에서 발송한 서류 이름", ["처리 구분 발송인 서류 3건(전체 8건)", "20:59", "P-10", "P-11", "P-14"], ["P-12", "P-17"]),
    ("D-1에서 발송은 빼고 서류 이름", ["처리 구분 발송을 제외한 서류 5건(전체 8건)", "P-12", "P-17"], ["P-10", "P-14"]),
    ("D-1 R2에서 발송한 서류 이름", ["1건(전체 8건)", "P-14"], ["P-10", "P-12"]),
    ("D-1 접수와 발송 서류 이름", ["접수인 서류 5건(전체 8건)", "발송인 서류 3건(전체 8건)"], []),
])
def test_only_matching_rows_are_listed(monkeypatch, question, expected, absent):
    text = answer(question, ask(monkeypatch, question, ["form"], reply(EIGHT)))[1].assistant_text
    assert all(word in text.replace("2026-12-02 05:59:00", "20:59") for word in expected), text
    assert not any(word in text for word in absent), text


def test_no_matching_row_is_a_confirmed_absence_only_when_all_rows_were_read(monkeypatch):
    received = [item for item in EIGHT if item["way"] == "IN"]
    question = "D-1에서 발송한 서류 이름"
    draft, built = answer(question, ask(monkeypatch, question, ["form"], reply(received)))
    assert "처리 구분 발송인 서류는 없습니다(0건, 전체 5건)" in built.assistant_text and built.result_status == "SUCCESS"
    assert any("0건(전체 5건) (없음이 확정됨)" in item.text and item.zero for item in draft.facts)
    draft, built = answer(question, ask(monkeypatch, question, ["form"], reply(received, total=120, cut=True)))
    assert "없습니다" not in built.assistant_text.replace("확정할 수 없습니다", "") and built.result_status == "PARTIAL" and not any(item.zero for item in draft.facts)


def test_a_name_that_no_row_has_is_a_condition_when_counting(monkeypatch):
    question = "D-1에서 접수한 P-99 서류는 몇 건?"
    text = answer(question, ask(monkeypatch, question, ["count"], reply(EIGHT, total=8)))[1].assistant_text
    assert "처리 구분 접수·서류 이름 P-99인 서류는 없습니다(0건, 전체 8건)" in text and "8건입니다" not in text
    # 다른 요구가 조회하는 대상의 이름은 자료의 이름이 아닙니다.
    question = "D-1과 D-2 서류는 각각 몇 건?"
    assert "filters" not in ask(monkeypatch, question, ["count"], reply(EIGHT, total=8), planTargets=["D-1", "D-2"])


def test_the_last_row_follows_the_condition(monkeypatch):
    question = "D-1에서 접수한 서류의 마지막 시각"
    text = answer(question, ask(monkeypatch, question, ["at"], reply(EIGHT, total=8), selector="LATEST"))[1].assistant_text
    assert "2026-12-02 05:57:00" in text and "P-12" in text and "05:59:00" not in text
    # 잘린 목록은 최신순이므로 조건에 맞는 마지막은 확정이고 처음은 확정할 수 없습니다.
    need = ask(monkeypatch, question, ["at"], reply(MANY, total=150, cut=True), selector="LATEST")
    built = answer(question, need)[1]
    assert "마지막 서류 시각은 2026-12-02 05:58:00입니다" in built.assistant_text and built.result_status == "SUCCESS"
    question = "D-1에서 접수한 서류의 첫 시각"
    built = answer(question, ask(monkeypatch, question, ["at"], reply(MANY, total=150, cut=True), selector="EARLIEST"))[1]
    assert "확정할 수 없습니다" in built.assistant_text and built.result_status == "PARTIAL"


def test_a_next_question_starts_from_the_matching_row(monkeypatch):
    first = ask(monkeypatch, "D-1에서 접수한 마지막 서류", ["at"], reply(EIGHT, total=8), selector="LATEST")
    bind = {"producerNeed": 0, "output": "at", "selector": "LATEST", "offsetMinutes": 0}
    value, scopes, _ = execution._selected(bind, {0: first}, "", RULES.intents["papers"])
    assert value == "2026-12-01T20:57:00Z" and {scope["fieldId"] for scope in scopes} >= {"way", "at"}


# 4. 건수와 계산

@pytest.mark.parametrize(("operation", "expected", "text"), [
    ("SUM", 6, "처리 구분 발송인 서류 건수 합계는 6건입니다(D-1 3건, D-2 3건)"),
    ("DIFFERENCE", 0, "서로 같습니다"), ("COMPARE", [3, 3], "서로 같습니다")])
def test_calculations_count_only_matching_rows(monkeypatch, operation, expected, text):
    question = "D-1과 D-2에서 발송한 서류 건수"
    need = ask(monkeypatch, question, ["count"], reply(EIGHT, total=8), reply(EIGHT, total=8, desk="D-2"), operation=operation)
    assert need["comparison"] == expected
    built = answer(question, need)[1].assistant_text
    assert text in built and "16건" not in built


def test_a_cut_operand_is_not_replaced_by_the_whole_count(monkeypatch):
    question = "D-1과 D-2에서 발송한 서류 건수 합계"
    need = ask(monkeypatch, question, ["count"], reply(EIGHT, total=8), reply(MANY, total=150, cut=True, desk="D-2"), operation="SUM")
    assert need["comparison"] is None
    built = answer(question, need)[1]
    assert "합계를 확정할 수 없습니다" in built.assistant_text and "한 번에 100건까지만" in built.assistant_text and "158건" not in built.assistant_text
    # 조건이 없으면 원천이 센 전체 건수로 계산합니다.
    question = "D-1과 D-2 서류 건수 합계"
    need = ask(monkeypatch, question, ["count"], reply(EIGHT, total=8), reply(MANY, total=150, cut=True, desk="D-2"), operation="SUM")
    assert need["comparison"] == 158 and need["error"] is None


def test_two_ends_are_compared(monkeypatch):
    question = "D-1과 D-2 가운데 마지막 서류가 어느 쪽이 먼저야?"
    need = ask(monkeypatch, question, ["at"], reply(EIGHT, total=8), reply(EIGHT[2:], total=6, desk="D-2"), operation="COMPARE", selector="LATEST")
    draft, built = answer(question, need)
    assert "D-1 쪽이 D-2보다 2분 늦습니다" in built.assistant_text and built.result_status == "SUCCESS"
    fact = "2분 늦습니다"
    for right in ("D-2의 마지막 서류가 D-1보다 2분 빠릅니다.", "D-2가 먼저입니다.", "D-1의 마지막 서류 시각이 D-2보다 늦습니다."):
        assert judged(draft, right, fact) is None, right
    for wrong in ("D-1의 마지막 서류가 D-2보다 2분 빠릅니다.", "D-1이 먼저입니다.", "D-1과 D-2의 마지막 시각은 같습니다.", "D-1이 D-2보다 3분 늦습니다.",
                  "D-1은 2026-12-02 05:57:00이고 D-2는 2026-12-02 05:59:00입니다.", "D-1이 D-2보다 2분 더 많습니다."):
        assert judged(draft, wrong, fact) is not None, wrong


def test_two_lists_are_compared(monkeypatch):
    question = "D-1과 D-2 서류 이름을 비교해 줘"
    one, two = rows(("P-10", "IN"), ("P-11", "IN"), ("P-10", "OUT")), rows(("P-10", "IN"), ("P-12", "OUT"), ("P-13", "OUT"))
    need = ask(monkeypatch, question, ["form"], reply(one), reply(two, desk="D-2"), operation="COMPARE")
    draft, built = answer(question, need)
    assert need["comparison"] == [["P-10", "P-11"], ["P-10", "P-12", "P-13"]] and built.result_status == "SUCCESS"
    fact = "서로 다릅니다"
    for right in ("양쪽에 모두 있는 것은 P-10입니다.", "D-1에만 있는 것은 P-11입니다.", "P-12와 P-13은 D-2에만 있습니다.",
                  "양쪽에 모두 있는 것은 P-10이고, D-1에만 있는 것은 P-11입니다."):
        assert judged(draft, right, fact) is None, right
    for wrong in ("양쪽에 모두 있는 것은 P-11입니다.", "양쪽에 모두 있는 것은 P-10, P-12입니다.", "D-1에만 있는 것은 P-12, P-13입니다.", "D-2에만 있는 것은 P-12입니다.",
                  "D-1과 D-2의 서류 이름은 서로 같습니다.", "P-10은 D-1에만 있습니다.", "양쪽에 모두 있는 것은 없습니다.", "P-11입니다."):
        assert judged(draft, wrong, fact) is not None, wrong
    cut = ask(monkeypatch, question, ["form"], reply(one), reply(two, desk="D-2", cut=True), operation="COMPARE")
    assert cut["comparison"] is None and "확정할 수 없습니다" in answer(question, cut)[1].assistant_text


# 5. 보여 주기와 모델에 보내는 양

def test_short_lists_start_with_the_time_and_show_what_was_read_together(monkeypatch):
    question = "D-1 서류 이름"
    text = answer(question, ask(monkeypatch, question, ["form"], reply(EIGHT)))[1].assistant_text
    assert "- 2026-12-02 05:59:00 P-10: 처리 구분 발송, 창구실 R1" in text and text.count("\n- ") == 8


def row_facts(draft):
    """목록의 행 하나를 그대로 옮긴 사실입니다."""
    return [item for item in draft.facts if "서류 시각 " in item.text and not item.text.startswith("가장")]


def test_long_lists_count_what_was_asked_and_show_the_rows(monkeypatch):
    question = "D-1 서류의 처리 구분도 알려 줘"
    draft, built = answer(question, ask(monkeypatch, question, ["form"], reply(MANY)))
    assert "P-10 25건" in built.assistant_text and "처리 구분별: 접수 66건, 발송 33건" in built.assistant_text and "05:59:00 P-10: 처리 구분 발송" in built.assistant_text
    # 부르지 않은 칸은 보여 주기만 하고, 모델에 보내는 사실에는 넣지 않습니다.
    assert not any("창구실" in fact.text for fact in draft.facts)
    assert not row_facts(draft)
    question = "D-1 서류를 빠짐없이 보여 줘"
    text = answer(question, ask(monkeypatch, question, ["form"], reply(MANY)))[1].assistant_text
    shown = text.count("\n- ")
    assert shown > 50 and (shown == 99 or f"(외 {99 - shown}건" in text)


@pytest.mark.parametrize("many", [SENT_ROWS, SENT_ROWS + 1, 30])
def test_the_model_gets_at_most_twelve_rows(monkeypatch, many):
    question = "D-1 서류 이름"
    draft, _ = answer(question, ask(monkeypatch, question, ["form"], reply(MANY[:many])))
    assert len(row_facts(draft)) == (many if many <= SENT_ROWS else 0) and draft.facts
    assert sum(len(item.tallies) for item in draft.facts if item.tallies) <= 4 * MAX_TALLIES


def test_the_last_row_answers_name_and_time_together(monkeypatch):
    question = "D-1의 마지막 서류 이름과 시각"
    tied = [item | {"at": EIGHT[0]["at"]} if index < 2 else item for index, item in enumerate(MANY)]
    for items, names in ((MANY, ["P-10"]), (tied, ["P-10", "P-11"])):
        draft, built = answer(question, ask(monkeypatch, question, ["form", "at"], reply(items, total=150, cut=True), selector="LATEST"))
        assert built.result_status == "SUCCESS" and "건" not in built.assistant_text and all(name in built.assistant_text for name in names)
        assert "P-13" not in built.assistant_text and not draft.notices
    assert judged(draft, "마지막 서류는 P-10과 P-11입니다.", "마지막") is None
    assert judged(draft, "마지막 서류는 P-10입니다.", "마지막") is not None


def test_an_only_row_is_told_as_the_only_one(monkeypatch):
    question = "D-1에서 유일하게 처리한 서류의 시각"
    text = answer(question, ask(monkeypatch, question, ["at"], reply(EIGHT[:1], total=1), selector="ONLY"))[1].assistant_text
    assert "2026-12-02 05:59:00" in text and "하나뿐" in text
    draft, built = answer(question, ask(monkeypatch, question, ["at"], reply(EIGHT, total=8), selector="ONLY"))
    assert "서류는 8건이라 하나가 아닙니다" in built.assistant_text


# 6. 없음과 빈 값

def test_an_asked_name_that_is_nowhere_is_said_to_be_absent(monkeypatch):
    question = "D-1에 P-99라는 서류가 있나요?"
    draft, built = answer(question, ask(monkeypatch, question, ["form"], reply(EIGHT)))
    assert "서류 이름 가운데 P-99는 없습니다(전체 8건)" in built.assistant_text
    assert any(item.text == "서류 이름 가운데 P-99는 없음(전체 8건, 없음이 확정됨)" for item in draft.facts)
    fact = "없음이 확정됨"
    assert judged(draft, "P-99라는 서류는 없습니다.", fact) is None
    for wrong in ("P-10이라는 서류는 없습니다.", "P-98이라는 서류는 없습니다.", "서류는 없습니다.", "P-99라는 서류가 있습니다.", "P-10과 P-99는 없습니다."):
        assert judged(draft, wrong, fact) is not None, wrong
    # 일부만 읽었거나 있는 이름이면 말하지 않습니다.
    for question, given in (("D-1에 P-99라는 서류가 있나요?", reply(MANY, total=150, cut=True)), ("D-1에 P-10이라는 서류가 있나요?", reply(EIGHT)),
                            ("D-1 서류 가운데 P-99로 시작하는 것", reply(EIGHT))):
        assert "가운데 P" not in answer(question, ask(monkeypatch, question, ["form"], given))[1].assistant_text


def jobs(desk, *names, **extra):
    return reply([{"mode": "RUN", "jobs": list(names)}], tool="desk.state", desk=desk, **extra)


@pytest.mark.parametrize(("question", "replies", "told"), [
    ("D-1에서 J-1과 J-9 업무가 진행 중인가요?", [jobs("D-1", "J-1", "J-2")], ["D-1의 진행 업무의 번호 가운데 J-1은 있고 J-9는 없습니다(전체 2개)."]),
    ("D-1에서 J-1 업무가 진행 중인가요?", [jobs("D-1", "J-1", "J-2")], ["D-1의 진행 업무의 번호 가운데 J-1은 있습니다(전체 2개)."]),
    ("D-1에서 J-9 업무가 진행 중인가요?", [jobs("D-1", "J-1", "J-2")], ["D-1의 진행 업무의 번호 가운데 J-9는 없습니다(전체 2개)."]),
    # 이미 그 이름만 답한 문장이 있으면 되풀이하지 않습니다.
    ("D-1에서 J-1 업무가 진행 중인가요?", [jobs("D-1", "J-1")], []),
    # 두 대상이면 대상마다 말합니다.
    ("D-1과 D-2에서 J-1 업무가 진행 중인가요?", [jobs("D-1", "J-1", "J-3"), jobs("D-2", "J-2")],
     ["D-1의 진행 업무의 번호 가운데 J-1은 있습니다(전체 2개).", "D-2의 진행 업무의 번호 가운데 J-1은 없습니다(전체 1개)."]),
    # 다 읽지 못했으면 있는 이름만, 전체 수 없이 말합니다.
    ("D-1에서 J-1과 J-9 업무가 진행 중인가요?", [jobs("D-1", "J-1", "J-2", status="PARTIAL")], ["D-1의 진행 업무의 번호 가운데 J-1은 있습니다."]),
    # 부른 이름이 없으면 덧붙이지 않습니다.
    ("D-1에서 진행 중인 업무 번호 알려 주세요", [jobs("D-1", "J-1", "J-2")], []),
])
def test_asked_names_are_told_to_be_there_or_not(monkeypatch, question, replies, told):
    draft, built = answer(question, ask(monkeypatch, question, ["jobs"], *replies, intent="state"))
    lines = built.assistant_text.splitlines()
    assert [line for line in lines if " 가운데 " in line] == told
    # 값은 그대로 이어서 보여 줍니다.
    assert all(any(name in line and " 가운데 " not in line for line in lines) for name in ("J-1", "J-2") if name in repr(draft.evidence))


def test_a_name_used_as_a_condition_or_by_another_need_is_not_added(monkeypatch):
    # P-10은 조건으로 골라 답하고, 없는 P-99만 없다고 합니다.
    question = "D-1에 P-99와 P-10 서류가 있나요?"
    text = answer(question, ask(monkeypatch, question, ["form"], reply(EIGHT)))[1].assistant_text
    assert "가운데 P-99는 없습니다(전체 8건)" in text and "P-10은 있" not in text and "서류 이름 P-10인 서류 1건" in text
    # J-1은 앞의 요구가 자기 자료에서 찾은 이름이라 뒤의 요구에는 없다고 하지 않습니다.
    question = "D-1에서 J-1 업무가 진행 중인지와 D-1의 서류 이름"
    first = ask(monkeypatch, question, ["jobs"], jobs("D-1", "J-1", "J-2"), intent="state")
    second = ask(monkeypatch, question, ["form"], reply(EIGHT), completed={1: first})
    text = answer(question, first, second)[1].assistant_text
    assert "J-1은 있습니다(전체 2개)" in text and "J-1은 없습니다" not in text


KOREAN = [item | {"form": name, "at": None, "way": None, "room": None} for item, name in zip(EIGHT, ("완료 보고", "자재 투입", "캐리어 반출"), strict=False)]


def test_a_korean_name_is_absent_only_when_the_whole_column_says_so(monkeypatch):
    question = "D-1에 LOT 접수라는 서류가 있나요?"
    # 비슷한 이름을 함께 물어도 같은 사실로 같은 판정을 해야 합니다.
    wider = "D-1에 LOT 접수라는 서류나 완료보고 서류, 완료 보고서가 있나요?"
    draft, _ = answer(question, ask(monkeypatch, question, ["form"], reply(KOREAN)))
    whole = next(item for item in draft.facts if "3건" in item.text)
    for right in ("LOT 접수라는 서류는 없습니다.", "서류 이름 가운데 ‘LOT 접수’는 없습니다.", "D-1에 LOT 접수라는 서류는 존재하지 않습니다."):
        assert [rejection(right, [whole], text, draft.facts) for text in (question, wider)] == [None, None], right
    for wrong in ("완료보고 서류는 없습니다.", "완료 보고서는 없습니다.", "자재 투입이라는 서류는 없습니다.", "서류는 없습니다.", "검수 이관이라는 서류는 없습니다.",
                  "완료 보고와 LOT 접수는 없습니다.", "LOT 접수라는 창구실은 없습니다."):
        assert None not in [rejection(wrong, [whole], text, draft.facts) for text in (question, wider)], wrong
    draft, _ = answer(question, ask(monkeypatch, question, ["form"], reply(KOREAN, cut=False, status="PARTIAL")))
    assert all(rejection("LOT 접수라는 서류는 없습니다.", [item], question, draft.facts) for item in draft.facts)


def state(**values):
    return reply([values], "desk.state")


@pytest.mark.parametrize(("question", "outputs", "values", "expected"), [
    ("D-1 진행 업무 번호", ["jobs"], {"jobs": []}, "D-1의 진행 업무는 없습니다."),
    ("D-1 상태와 진행 업무", ["mode", "jobs"], {"mode": "IDLE", "jobs": []}, "D-1의 창구 상태는 IDLE이고 진행 업무는 없습니다."),
    # 계획이 한 칸만 골랐어도 질문이 부른 칸은 함께 답합니다.
    ("D-1 업무 번호가 없으면 빈 목록으로, 상태는 따로", ["mode"], {"mode": "IDLE", "jobs": []}, "D-1의 창구 상태는 IDLE이고 진행 업무는 없습니다."),
    ("D-1 상태", ["mode"], {"mode": "IDLE", "jobs": []}, "D-1의 창구 상태는 IDLE입니다."),
    ("D-1 진행 업무", ["jobs"], {"jobs": ["W-1", "W-2"]}, "D-1의 진행 업무의 번호는 W-1, W-2입니다."),
])
def test_an_empty_list_is_a_confirmed_absence(monkeypatch, question, outputs, values, expected):
    draft, built = answer(question, ask(monkeypatch, question, outputs, state(**values), intent="state"))
    assert built.assistant_text.startswith(expected) and built.result_status == "SUCCESS"
    single = next(item for item in draft.facts if item.single)
    right = "진행 업무는 없습니다."
    assert (rejection(right, [single], question, draft.facts) is None) == ("없습니다" in expected)
    if "IDLE이고" in expected:
        assert rejection("D-1은 IDLE 상태이고, 진행 업무는 없습니다.", [single], question, draft.facts) is None
        assert rejection("D-1의 창구 상태는 없습니다.", [single], question, draft.facts) is not None


def test_blank_rows_are_counted(monkeypatch):
    items = [item | {"form": None, "way": None, "room": None, "at": item["at"]} if index > 5 else item for index, item in enumerate(EIGHT)]
    value = raw()
    del value["intents"]["papers"]["companions"]
    rules = load(value)
    question = "D-1 서류 이름이 비어 있는 행이 있나요?"
    draft, built = answer(question, ask(monkeypatch, question, ["form"], reply(items), rules=rules), rules=rules)
    assert "값 없음 2건" in built.assistant_text and "서류 이름 8건" in built.assistant_text and any("값 없음 2건" in item.text for item in draft.facts)
    draft, built = answer(question, ask(monkeypatch, question, ["form"], reply(EIGHT), rules=rules), rules=rules)
    assert "서류 이름 값이 빈 행은 없습니다(전체 8건)" in built.assistant_text


def test_an_unmet_condition_is_an_answer_not_a_failure(monkeypatch):
    first = ask(monkeypatch, "D-1 상태", ["mode"], state(mode="CLOSED"), intent="state")
    condition = {"producerNeed": 0, "output": "mode", "selector": "ONLY", "offsetMinutes": 0, "equals": "OPEN"}
    question = "D-1이 OPEN이면 서류 이름"
    second = ask(monkeypatch, question, ["form"], completed={0: first}, conditions=[condition], dependsOn=[0])
    assert second["error"] is None and second["inputs"][0]["status"] == "CONDITION_UNMET"
    built = answer(question, first, second)[1]
    assert "창구 상태가 CLOSED이어서 서류는 조회하지 않았습니다." in built.assistant_text and built.result_status == "SUCCESS"
    current = recheck(monkeypatch, second, "mode")
    assert current["error"] and "CLOSED" not in repr(current)


def test_a_window_shorter_than_a_second_is_shown_exactly(monkeypatch):
    need = ask(monkeypatch, "D-1 서류", ["count"], reply([], total=None))
    need["inputs"][0]["period"] = ["2026-12-01T00:00:00.100Z", "2026-12-01T00:00:00.900Z"]
    assert "09:00:00.100부터 2026-12-01 09:00:00.900 전까지" in answer("D-1 서류 몇 건", need)[1].assistant_text


# 7. 조건이 붙은 사실을 쓴 문장

COUNTED = "발송인 서류 3건"
CONDITION_RIGHT = ["D-1에서 발송한 서류는 3건입니다.", "발송 서류는 P-10, P-11, P-14입니다.", "전체 8건 중 발송은 3건입니다.",
                   "발송(OUT) 서류는 P-10, P-11, P-14로 3건입니다."]
CONDITION_WRONG = ["D-1의 서류는 3건입니다.", "D-1에서 발송한 서류는 8건입니다.", "접수한 서류는 3건입니다.", "발송을 제외한 서류는 3건입니다.", "발송 서류는 P-10, P-11입니다.",
                   "발송 서류는 P-10, P-11, P-12입니다.", "발송 8건 중 3건입니다.", "발송 서류는 모두 8건입니다.", "발송 서류는 없습니다.", "서류는 P-10, P-11, P-14입니다."]


@pytest.fixture
def sent(monkeypatch):
    question = "D-1에서 발송(OUT)한 서류 이름과 건수"
    return answer(question, ask(monkeypatch, question, ["form", "count"], reply(EIGHT, total=8)))[0]


@pytest.mark.parametrize("text", CONDITION_RIGHT)
def test_a_sentence_that_keeps_the_condition_passes(sent, text):
    assert judged(sent, text, COUNTED) is None


@pytest.mark.parametrize("text", CONDITION_WRONG)
def test_a_sentence_that_loses_or_turns_the_condition_is_dropped(sent, text):
    assert judged(sent, text, COUNTED) is not None


@pytest.mark.parametrize("text", CONDITION_RIGHT)
def test_every_change_of_a_conditioned_sentence_is_dropped(sent, text):
    made = {text[:found.start()] + str(int(found[0]) + 1) + text[found.end():] for found in re.finditer(r"(?<![\w-])\d+(?=건)", text)}
    made |= {text.replace("발송", "접수").replace("OUT", "IN"), re.sub(r"발송(\(OUT\))?(한|인|은)?\s*", "", text, count=1), text.replace("발송", "발송이 아닌", 1)}
    made |= {text.replace("P-14", name) for name in ("P-12", "P-99") if "P-14" in text} | {text.replace("3건", "8건")}
    left = {wrong for wrong in made - {text} if judged(sent, wrong, COUNTED) is None}
    assert left == set()


def test_split_conditions_stay_with_their_own_numbers(monkeypatch):
    question = "D-1에서 접수와 발송은 각각 몇 건?"
    draft, built = answer(question, ask(monkeypatch, question, ["count"], reply(EIGHT, total=8)))
    assert "접수인 서류는 5건입니다" in built.assistant_text and "발송인 서류는 3건입니다" in built.assistant_text
    both = ("접수인 서류 5건", "발송인 서류 3건")
    assert judged(draft, "접수는 5건이고 발송은 3건입니다.", *both) is None and judged(draft, "접수 5건, 발송 3건입니다.", *both) is None
    for wrong in ("접수는 3건이고 발송은 5건입니다.", "접수와 발송은 8건입니다.", "접수는 5건입니다.", "발송은 5건이고 접수는 5건입니다."):
        assert judged(draft, wrong, *both) is not None, wrong


def test_a_part_is_never_told_as_the_whole(monkeypatch):
    question = "D-1에서 발송한 서류는 몇 건?"
    draft, built = answer(question, ask(monkeypatch, question, ["count"], reply(MANY, total=150, cut=True)))
    assert "전체 150건 중 확인한 99건 가운데 처리 구분 발송인 서류는 33건입니다" in built.assistant_text and built.result_status == "PARTIAL"
    fact = "확인한 99건"
    assert judged(draft, "확인한 99건 가운데 발송 서류는 33건입니다.", fact) is None
    for wrong in ("발송 서류는 33건입니다.", "발송 서류는 모두 33건입니다.", "확인한 99건 가운데 발송 서류는 150건입니다.", "발송 서류는 150건입니다.",
                  "확인한 99건 가운데 접수 서류는 33건입니다."):
        assert judged(draft, wrong, fact) is not None, wrong


def test_unconditioned_facts_cannot_answer_a_condition(monkeypatch):
    """두 요구 가운데 조건이 없는 쪽의 건수를 조건에 맞는 건수로 옮기지 못합니다."""
    question = "D-1에서 발송한 서류 건수"
    first = ask(monkeypatch, question, ["count"], reply(EIGHT, total=8))
    second = ask(monkeypatch, "D-1 서류 건수", ["count"], reply(EIGHT, total=8))
    draft, _ = answer(question, first, second)
    assert judged(draft, "D-1에서 발송한 서류는 8건입니다.", "서류 건수 8건") is not None
    assert judged(draft, "D-1의 서류 건수는 8건입니다.", "서류 건수 8건") is None


def swapped(text, one, other):
    return text.replace(one, "\0").replace(other, one).replace("\0", other)


@pytest.mark.parametrize(("kind", "text"), [
    ("ends", "D-2의 마지막 서류가 D-1보다 2분 빠릅니다."), ("ends", "D-1의 마지막 서류가 D-2보다 2분 늦습니다."),
    ("ends", "D-1은 2026-12-02 05:59:00이고 D-2는 2026-12-02 05:57:00입니다."),
    ("names", "양쪽에 모두 있는 것은 P-10입니다."), ("names", "D-1에만 있는 것은 P-11입니다."), ("names", "P-12와 P-13은 D-2에만 있습니다."),
    ("absent", "P-99라는 서류는 없습니다."),
])
def test_every_change_of_a_comparison_or_an_absence_is_dropped(monkeypatch, kind, text):
    """맞는 문장에서 대상·값·숫자·방향·있고 없음을 하나씩 바꿉니다."""
    if kind == "ends":
        question, word = "D-1과 D-2 가운데 마지막 서류가 어느 쪽이 먼저야?", "2분 늦습니다"
        need = ask(monkeypatch, question, ["at"], reply(EIGHT, total=8), reply(EIGHT[2:], total=6, desk="D-2"), operation="COMPARE", selector="LATEST")
    elif kind == "names":
        question, word = "D-1과 D-2 서류 이름을 비교해 줘", "서로 다릅니다"
        two = rows(("P-10", "IN"), ("P-12", "OUT"), ("P-13", "OUT"))
        need = ask(monkeypatch, question, ["form"], reply(EIGHT[:2]), reply(two, desk="D-2"), operation="COMPARE")
    else:
        question, word = "D-1에 P-99라는 서류가 있나요?", "없음이 확정됨"
        need = ask(monkeypatch, question, ["form"], reply(EIGHT))
    draft = answer(question, need)[0]
    assert judged(draft, text, word) is None
    made = {text.replace(name, other) for name in re.findall(r"P-\d+", text) for other in ("P-10", "P-11", "P-12", "P-14", "P-98")}
    made |= {text[:found.start()] + str(int(found[0]) + 1) + text[found.end():] for found in re.finditer(r"(?<=:)\d\d(?=:)|\d+(?=분)", text)}
    made |= {text.replace(old, new) for old, new in (("빠릅", "늦습"), ("늦습", "빠릅"), ("마지막", "첫"), ("없습니다", "있습니다"), ("양쪽에 모두", "D-1에만"),
                                                     ("양쪽에 모두", "D-2에만"), ("D-1에만", "양쪽에 모두"), ("D-2에만", "양쪽에 모두"))}
    made |= {swapped(text, "D-1", "D-2")} - {text}
    made -= {text}
    assert made
    assert {wrong for wrong in made if judged(draft, wrong, word) is None} == set()
