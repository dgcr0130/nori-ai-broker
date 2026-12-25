"""조사할 때 앞에서 본 값으로 다음에 볼 자료를 골라 이어서 조회합니다.

무엇을 볼지는 등록한 규칙으로만 정하므로 같은 자료에는 언제나 같은 조회를 만듭니다. 조회의 승인·한도·재개는 `execution`이 맡습니다.
"""

import asyncio
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, timedelta

from .authorization import Scope
from .json_codec import canonical_json
from .references import _canonical_time, _valid_window
from .registration import MAIN_STEP, MAX_MINUTES, FollowUp, IntentRule
from .scheduler import WRITING_WAIT_SECONDS
from .wire import _time, mask_text

ROUNDS = 3
KEPT_ROWS = 20  # 한 조회에서 저장하는 행. 문제를 기록한 행부터 남깁니다
GROUPS = 6  # 내용이 같은 문제를 묶은 수
WRITING_TIME = timedelta(seconds=WRITING_WAIT_SECONDS + 4)  # 답 쓰기를 보내는 데 필요한 시간에, 마지막 조회가 끝날 4초를 더해 남깁니다
READ_STATES = {"SUCCESS", "EMPTY", "PARTIAL"}
LONG_ID = re.compile(r"[0-9a-fA-F-]{16,}")
_CODE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")  # GW_READ_TIMEOUT처럼 정해 둔 이름
_VARYING = re.compile(r"[0-9a-fA-F]{16,}|(?<![A-Za-z0-9_-])\d+(?![A-Za-z0-9_-])")


async def follow(rule: IntentRule, main: dict, reserve: Callable[[str, dict], Awaitable[str | None]],
                 call: Callable[[str, dict], Awaitable[dict]], parallel: bool) -> tuple[list[dict], list[dict]]:
    """주 조회 뒤에 등록한 단계를 이어서 조회합니다. (단계별 조회 결과, 조회하지 않은 단계)를 돌려줍니다.

    `reserve`는 조회할 자리를 잡고, 잡지 못하면 그 이유를 돌려줍니다.
    """
    sources = {MAIN_STEP: [_source(main["request"], main["result"], main["rule"])]}
    asked = {_question(main["request"])}
    used, refused, reads = Counter(), {}, []
    for _ in range(ROUNDS):
        batch = []
        for step in rule.follow_ups:
            for request, origin in _requests(step, main["request"], sources):
                if step.id in refused or used[step.id] >= step.limit:
                    break
                if _question(request) in asked:
                    continue
                position = f"{step.id}/{used[step.id]}"
                if reason := await reserve(position, request):
                    refused[step.id] = reason
                    break
                asked.add(_question(request))
                used[step.id] += 1
                batch.append((step, position, request, origin))
        if not batch:
            break
        if parallel:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(call(position, request)) for _, position, request, _ in batch]
            results = [task.result() for task in tasks]
        else:
            results = [await call(position, request) for _, position, request, _ in batch]
        for (step, _, request, origin), result in zip(batch, results, strict=True):
            sources.setdefault(step.id, []).append(_source(request, result, step.rule))
            reads.append({"step": step, "origin": origin, "request": request, "result": result})
    known = {name for name, found in sources.items() if any(source["read"] for source in found)}
    skipped = []
    for step in rule.follow_ups:
        if step.id in refused or not used[step.id]:
            needed = [entry.step for entry in step.inputs if entry.step]
            status = refused.get(step.id) or ("NO_INPUT" if known.intersection(needed) else "DEPENDENCY_UNVERIFIED")
            skipped.append({"id": step.id, "description": step.rule.description, "tool": step.rule.tool, "status": status, "from": needed})
    return reads, skipped


def _question(request):
    return request["tool"], canonical_json(request["arguments"])


def _source(request, result, rule):
    """다음 조회의 값을 뽑을 행입니다. 문제를 알아보는 산출물을 등록한 자료에서는 문제를 기록한 행만 씁니다."""
    from .execution import _data_facts

    names = [name for name, output in rule.outputs.items() if output.path is not None and output.kind in {"string", "instant"}]
    facts = _data_facts(result, rule, names, request["target"], request["period"]) if result["status"] in READ_STATES else {}
    columns = {name: {value["row"]: value for value in fact["values"]} for name, fact in facts.items()}
    problems = _problem_rows(rule, {row for held in columns.values() for row in held}, columns)
    return {"request": request, "read": result["status"] in READ_STATES,
            "times": {name: columns[name] for name, fact in facts.items() if fact["kind"] == "instant"},
            "values": {name: [value for value in fact["values"] if not rule.problem or value["row"] in problems]
                       for name, fact in facts.items() if fact["kind"] == "string"}}


def _problem_rows(rule, rows, columns):
    """등록한 산출물의 값으로 알아본, 문제를 기록한 행입니다. `columns`는 산출물마다 {행: 값}입니다."""
    return [row for row in rows if any(row in columns.get(name, {}) and (not values or columns[name][row]["value"] in values)
                                       for name, values in rule.problem.items())]


def _requests(step: FollowUp, main, sources):
    """지금까지의 자료로 이 단계가 할 수 있는 조회를 앞선 것부터 돌려줍니다."""
    for entry in step.inputs:
        if entry.step is None:
            targets = main["targets"] if entry.value is None else []
            value = main["target"] if entry.value is None else entry.value
            yield _request(step, main, value, targets, [], None), {"value": value}
            continue
        found = {}
        for source in sources.get(entry.step, ()):
            times = source["times"].get(step.window.output, {}) if step.window and step.window.output else next(iter(source["times"].values()), {})
            for item in source["values"].get(entry.output, ()):
                value, time = _extracted(item["value"], entry.pattern), times.get(item["row"])
                if value is not None and (time is not None or not (step.window and step.window.output)):
                    found.setdefault(value, []).append((_time(time["value"], UTC) if time else (0, 0), item, time, source["request"]))
        latest = {value: max(rows, key=lambda row: row[0]) for value, rows in found.items()}
        # 많이 나온 값, 늦은 값, 값의 순서로 골라 같은 자료에서는 언제나 같은 조회를 만듭니다.
        for value in sorted(found, key=lambda value: (-len(found[value]), *(-part for part in latest[value][0]), value)):
            _, item, time, source = latest[value]
            scopes = [*source["scopes"], *item["scopes"], *(time["scopes"] if step.window and time else [])]
            yield (_request(step, main, value, [], scopes, time["value"] if time else None),
                   {"step": entry.step, "output": entry.output, "value": value})


def _extracted(value, pattern):
    match = pattern.search(value) if pattern else None
    value = match[1] if match else value if pattern is None else None
    if value is None or not value.strip() or len(value) > 256 or not value.isprintable() or mask_text(value) != value:
        return None
    return value


def _request(step, main, value, targets, scopes, time):
    window, period = step.window, None
    if window:
        start, end = (_time(edge, UTC) for edge in (main["period"] if window.output is None else (time, time)))
        period = [_canonical_time((start[0] - window.before * 60, start[1])), _canonical_time((end[0] + window.after * 60, end[1]))]
        if not _valid_window(period, 2 * MAX_MINUTES):
            raise ValueError("이어서 조회할 기간이 잘못되었습니다")
    return {"tool": step.rule.tool, "arguments": {step.rule.resource_argument: value} | (dict(zip(("from", "to"), period, strict=True)) if period else {}),
            "targets": targets, "target": value, "period": period, "bindings": {},
            "scopes": list({Scope.load(scope): scope for scope in [*main["scopes"], *scopes]}.values()),
            **({"documents": main["documents"]} if main.get("documents") else {})}


def observed(rule: IntentRule, result: dict, facts: dict, period) -> tuple[dict, dict]:
    """(저장할 행만 남긴 사실, 모든 행을 보고 센 결과)입니다.

    문제를 기록한 행은 등록한 산출물의 값으로 알아보고, 내용이 같은 것끼리 묶어 건수와 처음·마지막 시각을 셉니다.
    """
    from .execution import SUMMARY_REF, _complete_result, _summary

    columns = {name: {value["row"]: value for value in fact["values"]} for name, fact in facts.items()
               if not fact.get("summary") and "rowIds" not in fact["values"][0]}
    rows = [item["ref"] for item in result["items"] if not rule.summary or item["ref"] != SUMMARY_REF]
    problems = _problem_rows(rule, rows, columns)
    clock = next((columns[name] for name, fact in facts.items() if fact["kind"] == "instant" and name in columns), {})
    groups = {}
    for row in problems:
        groups.setdefault(_content(columns, facts, row), []).append(row)
    ordered = sorted(groups.values(), key=lambda held: -len(held))[:GROUPS]
    entire = _complete_result(result)
    total = _summary(result, rule, period).get("count")
    read = [value for name in rule.problem for value in columns.get(name, {}).values()] + ([total] if total else [])
    read += [clock[row] for row in problems if row in clock]
    seen = {"rows": len(rows), "total": total["value"] if total else len(rows) if entire else None,
            # 문제인지 정하는 칸을 읽지 못한 행이 있으면 문제가 없다고 말하지 못합니다.
            "whole": entire or bool(total) and total["value"] == len(rows),
            **({"problems": len(problems), "groups": [{"rows": held[:1], "count": len(held)} | _edges(clock, held) for held in ordered],
                } | _edges(clock, problems) if rule.problem else {}),
            "scopes": list({Scope.load(scope): scope for value in read for scope in value["scopes"]}.values())}
    first = [group[0] for group in ordered]
    kept = set(list(dict.fromkeys([*first, *problems, *rows]))[:KEPT_ROWS])
    if len(kept) == len(rows):
        return facts, seen
    trimmed = {}
    for name, fact in facts.items():
        if name not in columns:
            trimmed[name] = fact
        elif values := [value for value in fact["values"] if value["row"] in kept]:
            trimmed[name] = {key: value for key, value in fact.items() if key not in {"blankRows", "unblank", "ends", "matched"}} | {
                "values": values, "complete": False, "read": False, "completeScopes": []}
    return trimmed, seen


def _edges(clock, rows):
    times = sorted((clock[row]["value"] for row in rows if row in clock), key=lambda value: _time(value, UTC))
    return {"first": times[0], "last": times[-1]} if len(times) == len(rows) and times else {}


def _content(columns, facts, row):
    """행마다 달라지는 번호와 시각을 뺀 내용입니다."""
    found = []
    for name, held in columns.items():
        value = held[row]["value"] if row in held else None
        if facts[name]["kind"] == "string" and value is not None and not LONG_ID.fullmatch(value):
            found.append((name, _VARYING.sub("#", value) if " " in value.strip() else value))
    return tuple(found)


def need_facts(inputs):
    """요구의 사실입니다. 이어서 조회한 것은 `<단계>.<산출물>`로 넣고, 같은 단계를 여러 번 조회했으면 값을 모읍니다."""
    facts = {}
    for operand in inputs:
        for name, fact in operand.get("facts", {}).items():
            if "step" in operand:
                name = f"{operand['step']}.{name}"
                if name in facts:
                    fact = facts[name] | {"values": [*facts[name]["values"], *fact["values"]]}
            facts[name] = fact
    return facts


def step_records(rule: IntentRule, inputs, skipped):
    """단계마다 무엇을 왜 조회했고 어떻게 됐는지입니다. `input`은 요구의 `inputs`에서 그 결과가 있는 자리입니다."""
    steps = {step.id: step.rule for step in rule.follow_ups}
    return [{"id": operand["step"], "description": steps[operand["step"]].description, "tool": steps[operand["step"]].tool,
             "arguments": operand["arguments"], "status": operand["status"], "count": operand["observed"]["rows"], "origin": operand["origin"], "input": index}
            for index, operand in enumerate(inputs) if "step" in operand] + skipped


def visible_steps(steps, inputs):
    """지금의 권한으로 다시 본 단계입니다. 볼 수 없게 된 단계는 건수와 조회한 값도 남기지 않습니다."""
    hidden = {operand.get("step", MAIN_STEP) for operand in inputs if "observed" in operand and operand["observed"] is None}
    found = []
    for entry in steps:
        operand = inputs[entry["input"]] if "input" in entry else None
        if operand is None and entry["status"] == "NO_INPUT" and hidden.intersection(entry["from"]):
            entry = entry | {"status": "DEPENDENCY_UNVERIFIED"}
        elif operand is not None and operand["observed"] is None:
            entry = {key: value for key, value in entry.items() if key not in {"arguments", "count", "origin"}} | {"status": operand["status"]}
        found.append(entry)
    return found


def problem_terms(rule: IntentRule, inputs):
    """문서에서 찾을 말입니다. 이어서 찾은 문제마다 그 문제를 이르는 값과 오류 코드를 돌아가며 고릅니다."""
    rules = {MAIN_STEP: rule, **{step.id: step.rule for step in rule.follow_ups}}
    ranked = []
    for order, operand in enumerate(inputs):
        problem = rules[operand.get("step", MAIN_STEP)].problem
        for place, group in enumerate((operand.get("observed") or {}).get("groups", ())):
            for name, fact in operand["facts"].items():
                ranked += [(place, order, value) for value in fact["values"] if value["row"] in group["rows"] and fact["kind"] == "string"
                           and (problem.get(name) == () or _CODE.fullmatch(value["value"]))]
    return [value for _, _, value in sorted(ranked, key=lambda item: item[:2])]
