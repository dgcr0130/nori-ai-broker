"""가상 공장이 도구 계약대로, 언제나 같고 서로 어긋나지 않는 자료를 주는지 확인합니다."""

from __future__ import annotations

import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from types import MappingProxyType

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "answers"))
from world import ITEM_LIMIT, SUMMARIZED, SUMMARY, TOOLS, World  # noqa: E402

WORLD = World()
FLEET = WORLD.everyone()
START, END = "2026-12-14T00:00:00Z", "2026-12-14T03:00:00Z"
COMM, DLQ, READ = "tc.commLogs.search", "tc.dlq.list", "tc.eqp.readRegistration"


def _instant(value):
    return isinstance(value, str) and value.endswith("Z") and datetime.fromisoformat(value) is not None


KINDS = {"string": lambda value: isinstance(value, str) and value != "", "integer": lambda value: type(value) is int, "boolean": lambda value: type(value) is bool,
         "strings": lambda value: isinstance(value, (list, tuple)) and all(isinstance(entry, str) for entry in value), "instant": _instant}


def _arguments(tool, target):
    found = {"eqp": target, "scope": "ALL", "service": "tc-gateway", "trace": "9ae0c4d27b13f586", "symbol": "HsmsSession", "file": "HsmsSession.java", "text": "처리", "from": "2026-12-08T00:00:00Z", "to": END}
    return {name: found[name] for name in TOOLS[tool][0]}


@pytest.mark.parametrize("tool", TOOLS)
def test_every_tool_answers_with_contract_fields_and_kinds(tool):
    fields, filled = TOOLS[tool][1], set()
    for target in FLEET:
        response = WORLD.respond(tool, _arguments(tool, target))
        assert response.status in {"SUCCESS", "EMPTY", "PARTIAL"}
        assert (response.status == "EMPTY") == (not response.items)
        assert len({item.ref for item in response.items}) == len(response.items) <= ITEM_LIMIT
        for item in response.items:
            assert item.values.keys() <= fields.keys()
            assert all(value is None or KINDS[fields[path]](value) for path, value in item.values.items()), item
            filled |= {path for path, value in item.values.items() if value is not None}
    assert filled, tool


def test_there_are_25_tools():
    assert len(TOOLS) == 25


@pytest.mark.parametrize("tool", TOOLS)
def test_the_same_question_always_gets_the_same_answer(tool):
    arguments = _arguments(tool, FLEET[0])
    assert World().respond(tool, arguments) == World().respond(tool, arguments)


def test_arguments_outside_the_contract_are_refused():
    with pytest.raises(ValueError, match="계약"):
        WORLD.respond(COMM, {"eqp": FLEET[0]})


def test_unknown_states_are_refused():
    with pytest.raises(ValueError, match="모르는 자료 상태"):
        World(states=MappingProxyType({(COMM, "*"): ("PARTIEL", None)}))


def test_nothing_happens_after_now():
    later = "2026-12-20T00:00:00Z"
    for tool, (inputs, fields) in TOOLS.items():
        when = [path for path, kind in fields.items() if kind == "instant" or path == "createdAt"]
        for target in FLEET:
            arguments = _arguments(tool, target) | ({"to": later} if "to" in inputs else {})
            shown = [item.values.get(path) for item in (*WORLD.complete(tool, arguments), *WORLD.respond(tool, arguments).items) for path in when]
            assert all(datetime.fromisoformat(value) <= WORLD.now for value in shown if value is not None), tool


@pytest.mark.parametrize("state", [None, "PARTIAL"])
def test_a_window_reaching_past_now_reads_the_same_rows(state):
    world = World(states=MappingProxyType({(COMM, "*"): (state, None)} if state else {}))
    for name in FLEET:
        assert (world.respond(COMM, {"eqp": name, "from": START, "to": "2026-12-14T15:00:00Z"})
                == world.respond(COMM, {"eqp": name, "from": START, "to": END}))


def test_registration_groups_follow_the_interface():
    seen = set()
    for name in FLEET:
        values = {path: value for path, value in WORLD.respond(READ, {"eqp": name}).items[0].values.items() if value is not None}
        groups = {path.split(".")[0] for path in values} & {"hsms", "socket", "plc"}
        assert groups == {{"SECS": "hsms", "SOCKET": "socket", "PLC": "plc"}[values["commInterface"]]}
        seen |= groups
    assert seen == {"hsms", "socket", "plc"}


def test_tools_agree_about_one_equipment():
    overview = next(item for item in WORLD.respond("tc.eqp.overview", {"scope": "ALL"}).items if item.values.get("total.count") is not None)
    assert overview.values["total.count"] == len(FLEET)
    for name in FLEET:
        connection = WORLD.respond("tc.eqp.getConnectionState", {"eqp": name}).items[0].values["runtimeState.connectionState"]
        assert WORLD.respond("tc.eqp.getOperationalSnapshot", {"eqp": name}).items[0].values["runtimeState.connectionState"] == connection
        registered = WORLD.respond(READ, {"eqp": name}).items[0].values
        model = WORLD.respond("tc.model.read", {"eqp": name}).items[0].values
        assert (registered["model.modelName"], registered["model.modelVersion"]) == (model["modelName"], model["modelVersion"])


def test_communicated_messages_are_in_the_model():
    checked = 0
    for name in FLEET:
        defined = {item.values.get(path) for item in WORLD.complete("tc.model.read", {"eqp": name})
                   for path in ("row.mesMsgName", "row.secsMsgName", "row.socketMsgName")}
        for item in WORLD.complete(COMM, {"eqp": name, "from": START, "to": END}):
            if WORLD.equipment(name)["interface"] != "PLC":
                assert item.values["messageName"] in defined, (name, item)
                checked += 1
    assert checked


def test_summary_counts_every_row_even_when_the_list_is_cut():
    sizes = Counter()
    for name in FLEET:
        for tool in (COMM, DLQ):
            arguments = {"eqp": name, "from": START, "to": END}
            rows, response = WORLD.complete(tool, arguments), WORLD.respond(tool, arguments)
            times = [item.values["occurredAt" if tool == COMM else "entry.occurredAt"] for item in rows]
            assert all(START <= when < END for when in times)
            if rows:
                summary = next(item for item in response.items if item.ref == SUMMARY)
                assert dict(summary.values) == {"total.count": len(rows), "total.firstAt": min(times), "total.lastAt": max(times)}
                assert (response.status, response.missing) == (("PARTIAL", ("truncatedItems",)) if len(rows) > ITEM_LIMIT - 1 else ("SUCCESS", ()))
            if tool == COMM:
                sizes["없음" if not rows else "몇 건" if len(rows) <= ITEM_LIMIT else "초과"] += 1
    assert all(sizes[size] for size in ("없음", "몇 건", "초과")), sizes


def test_equipment_values_differ():
    ports = [WORLD.respond(READ, {"eqp": name}).items[0].values["eqpPort"] for name in FLEET]
    assert len(set(ports)) == len(ports)


@pytest.mark.parametrize(("state", "status"), [("OUT_OF_RETENTION", "OUT_OF_RETENTION"), ("SOURCE_UNAVAILABLE", "SOURCE_UNAVAILABLE"), ("TIMEOUT", "TIMEOUT"),
                                               ("DENIED", "DENIED"), ("NOT_REGISTERED", "DENIED"), ("EMPTY", "EMPTY")])
def test_chosen_states_carry_no_rows(state, status):
    world = World(states=MappingProxyType({(COMM, "*"): (state, None)}))
    response = world.respond(COMM, {"eqp": FLEET[0], "from": START, "to": END})
    assert (response.status, response.items) == (status, ())
    assert response.missing_ranges == (((START, END),) if state == "OUT_OF_RETENTION" else ())


def test_partial_state_keeps_only_the_later_rows_without_a_summary():
    busy = next(name for name in FLEET if 9 < len(WORLD.complete(COMM, {"eqp": name, "from": START, "to": END})) < ITEM_LIMIT)
    response = World(states=MappingProxyType({(COMM, busy): ("PARTIAL", None)})).respond(COMM, {"eqp": busy, "from": START, "to": END})
    (start, cut), = response.missing_ranges
    assert (response.status, response.missing, start) == ("PARTIAL", ("retention",), START) and SUMMARIZED
    assert response.items and all(item.ref != SUMMARY and item.values["occurredAt"] >= cut for item in response.items)


@pytest.mark.parametrize(("tool", "reason"), [
    (READ, "sourcePartial"), ("tc.eqp.overview", "byConnection"), ("tc.eqp.repairTasks", "malformedRows"), ("tc.traces.read", "foreignServices"),
    ("tc.code.search", "lineLimit"), ("tc.model.flows", "flows.itemLimit")])
def test_a_part_comes_with_the_reason_its_tool_sends(tool, reason):
    response = World(states=MappingProxyType({(tool, "*"): ("PARTIAL", next(iter(TOOLS[tool][1])))})).respond(tool, _arguments(tool, FLEET[0]))
    assert (response.status, response.missing) == ("PARTIAL", (reason,))
