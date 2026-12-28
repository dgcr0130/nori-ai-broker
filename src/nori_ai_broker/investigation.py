"""조사할 때 앞에서 본 값으로 다음에 볼 자료를 골라 이어서 조회합니다.

무엇을 볼지는 등록한 규칙으로만 정하므로 같은 자료에는 언제나 같은 조회를 만듭니다. 조회의 승인·한도·재개는 `execution`이 맡습니다.
"""

import asyncio
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, timedelta

from .authorization import Scope
from .json_codec import canonical_json
from .references import _canonical_time, _valid_window
from .registration import MAIN_STEP, MAX_MINUTES, FollowUp, IntentRule
from .scheduler import WRITING_WAIT_SECONDS
from .wire import _time, mask_text

ROUNDS = 3
KEPT_ROWS = 20  # 한 조회에서 저장하는 행. 답에 보여 줄 행과 문제를 기록한 행부터 남깁니다
SEARCHED_GROUPS = 6  # 문서를 찾을 말을 고르는 문제의 가짓수
# 문제끼리 이보다 오래 떨어지면 다른 사건입니다. TC 서비스는 살아 있음을 5초마다 알리고 1초 안에 답이 없거나 15초가 지나면 스스로 멈추므로
# (각 서비스의 CoordinationProperties 기본값), 한 고장의 여파는 21초 안에 기록됩니다. 여유를 두어 30초로 정했습니다.
GAP_SECONDS = 30
SHOWN_FLOWS, SHOWN_STEPS = 3, 12  # 이어진 순서로 보여 주는 흐름의 수와 한 흐름에서 보여 주는 문제의 수
SHOWN_PROBLEMS, SHOWN_RELATED = 5, 3  # 한 자료에서 하나씩 보여 주는 문제와 관련 기록의 수
WRITING_TIME = timedelta(seconds=WRITING_WAIT_SECONDS + 4)  # 답 쓰기를 보내는 데 필요한 시간에, 마지막 조회가 끝날 4초를 더해 남깁니다
READ_STATES = {"SUCCESS", "EMPTY", "PARTIAL"}
LONG_ID = re.compile(r"[0-9a-fA-F-]{16,}")
_CODE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")  # GW_READ_TIMEOUT처럼 정해 둔 이름
_VARYING = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|0x[0-9a-fA-F]+|[0-9a-fA-F]{16,}|(?<![A-Za-z0-9_-])\d+(?![A-Za-z0-9_-])")
_REASON = re.compile(r"\breason=([A-Z][A-Z0-9_]{2,})")
_AT = re.compile(r"\s*at [\w$.<>/@-]+\(")  # 예외 기록에서 지나온 자리를 적은 줄
_RAISED = re.compile(r"(?:[A-Za-z_$][\w$]*\.)*[A-Z][\w$]*(?:Exception|Error|Throwable)(?![\w$])(?::[^\n]*)?")
_RAISED_INSIDE = re.compile(r"\[((?:[a-z_][\w$]*\.)+[A-Z][\w$]*(?:Exception|Error|Throwable)(?::[^\n]*?)?)\]?\s*$")  # "Resolved [예외: 문구]"
_FRAME_CLASS = re.compile(r"\(([\w$]+)\.\w+:\d+\)")
_NAMED_VALUE = re.compile(r"[\w.]+=([\w.:/-]{4,})")  # sessionId=…처럼 이름을 붙여 적은 값
_NAMED_NUMBER = re.compile(r"([\w.]+=)[^\s,;\])}]*\d[^\s,;\])}]*")  # shardId=group-1처럼 번호로 어느 것인지 적은 값


# 사건과 흐름


@dataclass(frozen=True)
class Mark:
    """문제를 기록한 행 하나입니다. `kind`는 (자료의 차례, 종류의 차례)이고 `group`은 내용이 같은 묶음의 차례입니다."""

    at: str
    kind: tuple[int, int]
    row: str
    group: int
    warned: bool  # 오류가 아니라 경고로 적은 기록


@dataclass(frozen=True)
class Flow:
    """같은 순서로 난 사건들입니다."""

    steps: tuple[tuple[int, int], ...]  # 처음 난 순서로 놓은 문제의 종류
    incidents: tuple[tuple[Mark, ...], ...]  # 이른 사건부터
    shorter: int  # 뒤의 기록 일부가 없는 사건의 수

    @property
    def count(self) -> int:
        """이 흐름에 든 기록의 수입니다."""
        return sum(map(len, self.incidents))

    @property
    def warned(self) -> bool:
        """오류 없이 경고뿐인지입니다."""
        return all(mark.warned for incident in self.incidents for mark in incident)

    @property
    def shown(self) -> tuple[Mark, ...]:
        """보여 줄 사건에서 종류마다 처음 난 행입니다."""
        return tuple(next(mark for mark in self.latest if mark.kind == kind) for kind in self.steps)

    @property
    def latest(self) -> tuple[Mark, ...]:
        """모든 종류가 있는 가장 늦은 사건입니다."""
        return next(incident for incident in reversed(self.incidents) if _steps(incident) == self.steps)


@dataclass(frozen=True)
class Clue:
    """기록 하나가 직접 말하는 것입니다. 다른 기록과 이어지는지는 이 값이 같은지로만 정합니다."""

    reasons: frozenset[str]  # reason=에 적은 이름과 사유 코드
    codes: tuple[str, ...]  # 사유 코드와 이벤트 코드. 맨 앞의 것으로 이 기록을 부릅니다
    root: str | None  # 맨 안쪽 예외와 그 문구
    traces: frozenset[str]


def _instant(value):
    seconds, nanos = _time(value, UTC)
    return seconds * 10**9 + nanos


def _steps(incident):
    return tuple(dict.fromkeys(mark.kind for mark in incident))


def _within(short, long):
    """짧은 순서의 문제가 긴 순서에 같은 차례로 모두 있는지입니다."""
    rest = iter(long)
    return all(step in rest for step in short)


def flows_of(orders: Iterable[Iterable]) -> list[Flow]:
    """자료마다의 [종류, 행, 시각, 묶음, 경고인지]를 시각순으로 세워 사건으로 나누고, 순서가 같은 사건끼리 합칩니다.

    오류가 있는 흐름을 경고뿐인 흐름보다 먼저, 그 안에서는 기록을 많이 남긴 흐름부터 돌려줍니다.

    같은 문제로 시작해 뒤의 기록 일부만 없는 사건은, 순서의 절반이 넘게 같을 때만 그 흐름이 되풀이된 것으로 셉니다. 시각이 같으면 받은 순서를 씁니다.
    """
    marks = sorted((Mark(at, (place, kind), row, group, warned) for place, order in enumerate(orders) for kind, row, at, group, warned in order),
                   key=lambda mark: _instant(mark.at))
    incidents, last = [], None
    for mark in marks:
        if last is None or _instant(mark.at) - last > GAP_SECONDS * 10**9:
            incidents.append([])
        incidents[-1].append(mark)
        last = _instant(mark.at)
    alike = {}
    for incident in incidents:
        alike.setdefault(_steps(incident), []).append(tuple(incident))
    whole = {steps: len(found) for steps, found in alike.items()}
    for steps in sorted(alike, key=lambda steps: (len(steps), steps)):
        longer = [other for other in alike if len(steps) < len(other) < 2 * len(steps) and other[0] == steps[0] and _within(steps, other)]
        if longer:
            alike[max(longer, key=lambda other: (len(alike[other]), len(other), other))] += alike.pop(steps)
    found = [Flow(steps, tuple(sorted(held, key=lambda incident: _instant(incident[0].at))), len(held) - whole[steps]) for steps, held in alike.items()]
    return sorted(found, key=lambda flow: (flow.warned, -flow.count, -len(flow.steps), -_instant(flow.incidents[-1][0].at), flow.steps))


def shown_flows(flows: Iterable[Flow]) -> tuple[list[Flow], list[Flow]]:
    """답에 보여 줄 (여러 문제가 이어진 흐름, 문제 하나뿐인 흐름)입니다. 하나뿐인 것은 자료마다 정한 수까지 고릅니다."""
    joined, single, used = [], [], Counter()
    for flow in flows:
        if len(flow.steps) > 1:
            joined.append(flow)
        elif used[flow.steps[0][0]] < SHOWN_PROBLEMS:
            used[flow.steps[0][0]] += 1
            single.append(flow)
    return joined[:SHOWN_FLOWS], single


def raised(text: str) -> str | None:
    """예외 기록에서 맨 처음 난 예외와 그 문구입니다. 예외가 이어졌으면 마지막 `Caused by`입니다."""
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip() and not _AT.match(line)]
    if caused := [line.removeprefix("Caused by:").strip() for line in lines if line.startswith("Caused by:")]:
        return caused[-1] or None
    if found := next((line for line in lines if _RAISED.fullmatch(line)), None):
        return found
    return next((match[1] for line in lines if (match := _RAISED_INSIDE.search(line))), None)


def said(text: str) -> str:
    """예외 기록에서 예외 앞에 적은 글입니다. 예외로 시작하면 그 줄입니다."""
    lines = text.strip("\n").splitlines()
    end = next((place for place, line in enumerate(lines) if place and (_AT.match(line) or line.startswith("Caused by:") or _RAISED.fullmatch(line.strip()))), len(lines))
    return "\n".join(lines[:end])


def clue_of(rule: IntentRule, held: Mapping[str, str]) -> Clue:
    """`held`는 그 행의 {산출물: 글}입니다."""
    named = {held[name] for name, values in rule.problem.items() if not values and name in held and _CODE.fullmatch(held[name])}
    codes = [*(value for value in held.values() if value in named), *(value for value in held.values() if _CODE.fullmatch(value))]
    root = next((found for value in held.values() if (found := raised(value)) and ":" in found), None)
    return Clue(frozenset({match[1] for value in held.values() for match in _REASON.finditer(value)} | named), tuple(dict.fromkeys(codes)),
                root or next((found for value in held.values() if (found := raised(value))), None),
                frozenset(value for value in held.values() if LONG_ID.fullmatch(value)))


def same_error(left: Clue, right: Clue) -> bool:
    """맨 안쪽 예외나 적은 이유가 같은지입니다. 문구가 없는 예외는 이름이 같아도 같은 일인지 알 수 없습니다."""
    return bool(left.reasons & right.reasons) or None not in {left.root, right.root} and ":" in left.root and _alike(left.root) == _alike(right.root)


def _alike(text):
    return _VARYING.sub("#", text)


def chain_of(clues: list[Clue]) -> tuple[int, list[int]] | None:
    """기록이 서로 이어진다고 말하는 (맨 앞의 차례, 뒤의 차례들)입니다. 앞의 기록이 예외를 담은 것을 먼저 찾습니다.

    뒤의 기록이 앞의 것과 같은 예외·이유·추적을 적었거나, 앞의 이벤트 코드를 이유로 적었을 때만 이어집니다.
    """
    for needs_root in (True, False):
        for start, first in enumerate(clues):
            if needs_root and first.root is None:
                continue
            held = [start]
            for place in range(start + 1, len(clues)):
                if any(same_error(clues[before], clues[place]) or clues[before].traces & clues[place].traces
                       or clues[place].reasons & set(clues[before].codes) for before in held):
                    held.append(place)
            if len(held) > 1:
                return start, held[1:]
    return None


def is_related(first: Mapping[str, str], row: Mapping[str, str]) -> bool:
    """`row`가 첫 오류와 같은 추적이나 같은 이름(세션·설비처럼 이름을 붙여 적은 값, 예외가 지나온 클래스의 로거)을 적었는지입니다."""
    def names(held):
        # 수만 적은 값과 ACTIVE 같은 상태는 관련이 없어도 같을 수 있으므로 글자와 수가 섞인 값만 봅니다.
        return {match[1].rstrip(".:/-") for value in held.values() for match in _NAMED_VALUE.finditer(value) if re.search(r"\d", match[1]) and re.search("[A-Za-z]", match[1])}

    traces = {value for value in first.values() if LONG_ID.fullmatch(value)}
    classes = {match[1] for value in first.values() for match in _FRAME_CLASS.finditer(value)}
    loggers = {value.rpartition(".")[2] for value in row.values() if re.fullmatch(r"[\w$]+(?:\.[\w$]+)*", value)}
    return bool(traces & set(row.values()) or classes & loggers or names(first) & names(row))


def in_flow(step: FollowUp | None) -> bool:
    """기간을 정해 문제를 읽는 자료인지입니다. 대표 사건의 앞뒤나 추적 하나를 읽은 것은 이미 찾은 문제를 더 본 것입니다."""
    return step is None or step.window is not None and not step.window.incident


async def follow(rule: IntentRule, main: dict, reserve: Callable[[str, dict], Awaitable[str | None]],
                 call: Callable[[str, dict], Awaitable[dict]], parallel: bool) -> tuple[list[dict], list[dict]]:
    """주 조회 뒤에 등록한 단계를 이어서 조회합니다. (단계별 조회 결과, 조회하지 않은 단계)를 돌려줍니다.

    `reserve`는 조회할 자리를 잡고, 잡지 못하면 그 이유를 돌려줍니다.
    """
    sources = {MAIN_STEP: [_source(main["request"], main["result"], main["rule"], None)]}
    # 모든 서비스를 조사하면 다른 서비스가 따로 없습니다.
    steps = [step for step in rule.follow_ups if not (step.others and any(entry.value == main["request"]["target"] for entry in step.inputs))]
    asked = {_question(main["request"])}
    used, refused, reads = Counter(), {}, []
    for _ in range(ROUNDS):
        batch, incident = [], _incident(sources)
        for step in steps:
            for request, origin in _requests(step, main["request"], sources, incident):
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
            sources.setdefault(step.id, []).append(_source(request, result, step.rule, step))
            reads.append({"step": step, "origin": origin, "request": request, "result": result})
    known = {name for name, found in sources.items() if any(source["read"] for source in found)}
    skipped = []
    for step in steps:
        if step.id in refused or not used[step.id]:
            needed = [entry.step for entry in step.inputs if entry.step] or ([MAIN_STEP] if step.window and step.window.incident else [])
            status = refused.get(step.id) or ("NO_INPUT" if known.intersection(needed) else "DEPENDENCY_UNVERIFIED")
            skipped.append({"id": step.id, "description": step.rule.description, "tool": step.rule.tool, "status": status, "from": needed})
    return reads, skipped


def _question(request):
    return request["tool"], canonical_json(request["arguments"])


def _source(request, result, rule, step):
    """다음 조회의 값을 뽑을 행입니다. 문제를 알아보는 산출물을 등록한 자료에서는 문제를 기록한 행만 씁니다."""
    from .execution import _data_facts

    names = [name for name, output in rule.outputs.items() if output.path is not None and output.kind in {"string", "instant"}]
    facts = _data_facts(result, rule, names, request["target"], request["period"]) if result["status"] in READ_STATES else {}
    columns = {name: {value["row"]: value for value in fact["values"]} for name, fact in facts.items()}
    problems = _problem_rows(rule, list(dict.fromkeys(row for held in columns.values() for row in held)), columns)
    return {"request": request, "read": result["status"] in READ_STATES, "rule": rule,
            "times": {name: columns[name] for name, fact in facts.items() if fact["kind"] == "instant"},
            "texts": {name: columns[name] for name, fact in facts.items() if fact["kind"] == "string"},
            "order": _grouped(rule, columns, facts, problems)[1] if in_flow(step) else [],
            "values": {name: [value for value in fact["values"] if not rule.problem or value["row"] in problems]
                       for name, fact in facts.items() if fact["kind"] == "string"}}


def _texts(columns, row):
    """그 행의 {산출물: 글}입니다."""
    return {name: held[row]["value"] for name, held in columns.items() if row in held and isinstance(held[row]["value"], str)}


def _incident(sources):
    """대표 사건의 (자료, 행)을 난 순서로 놓은 것과, 기록이 말하는 시작부터 놓은 것입니다. 문제가 없으면 둘 다 비어 있습니다."""
    held = [source for found in sources.values() for source in found if source["order"]]
    flows = flows_of(source["order"] for source in held)
    if not flows:
        return [], []
    marks = [(held[mark.kind[0]], mark) for mark in flows[0].shown]
    start, linked = chain_of([clue_of(source["rule"], _texts(source["texts"], mark.row)) for source, mark in marks]) or (0, [])
    order = list(dict.fromkeys([start, *linked, *range(len(marks))]))
    return marks, [marks[place] for place in order]


def _problem_rows(rule, rows, columns):
    """등록한 산출물의 값으로 알아본, 문제를 기록한 행입니다. `columns`는 산출물마다 {행: 값}입니다."""
    return [row for row in rows if any(row in columns.get(name, {}) and (not values or columns[name][row]["value"] in values)
                                       for name, values in rule.problem.items())]


def warned_rows(rule, columns, rows):
    """문제를 기록한 행 가운데 오류가 아니라 경고로 적은 행입니다. `columns`는 산출물마다 {행: 값}입니다."""
    return {row for name, values in rule.problem.items() if values for row in rows if row in columns.get(name, {}) and columns[name][row]["value"] == "WARN"}


def _requests(step: FollowUp, main, sources, incident):
    """지금까지의 자료로 이 단계가 할 수 있는 조회를 앞선 것부터 돌려줍니다. `incident`는 대표 사건의 행입니다."""
    in_time, by_chain = incident
    around = step.window is not None and step.window.incident
    if around and not in_time:
        return
    first = [(in_time[0][0], in_time[0][1].at)] if around else []
    for entry in step.inputs:
        if entry.step is None:
            targets = main["targets"] if entry.value is None else []
            value = main["target"] if entry.value is None else entry.value
            yield _request(step, main, value, targets, _scopes_of(first, in_time), first[0][1] if around else None), {"value": value}
            continue
        if entry.incident:
            for source, mark in in_time[:1] if around else by_chain:
                item = source["texts"].get(entry.output, {}).get(mark.row) if any(source is other for other in sources.get(entry.step, ())) else None
                value = _extracted(item["value"], entry) if item else None
                if value is not None:
                    yield (_request(step, main, value, [], [*source["request"]["scopes"], *item["scopes"], *_scopes_of(first, in_time)], first[0][1] if around else None),
                           {"step": entry.step, "output": entry.output, "value": value})
                    break
            continue
        found = {}
        for source in sources.get(entry.step, ()):
            times = source["times"].get(step.window.output, {}) if step.window and step.window.output else next(iter(source["times"].values()), {})
            for item in source["values"].get(entry.output, ()):
                value, time = _extracted(item["value"], entry), times.get(item["row"])
                if value is not None and (time is not None or not (step.window and step.window.output)):
                    found.setdefault(value, []).append((_time(time["value"], UTC) if time else (0, 0), item, time, source["request"]))
        latest = {value: max(rows, key=lambda row: row[0]) for value, rows in found.items()}
        # 많이 나온 값, 늦은 값, 값의 순서로 골라 같은 자료에서는 언제나 같은 조회를 만듭니다.
        for value in sorted(found, key=lambda value: (-len(found[value]), *(-part for part in latest[value][0]), value)):
            _, item, time, source = latest[value]
            scopes = [*source["scopes"], *item["scopes"], *(time["scopes"] if step.window and time else [])]
            yield (_request(step, main, value, [], scopes, time["value"] if time else None),
                   {"step": entry.step, "output": entry.output, "value": value})


def _scopes_of(first, in_time):
    """첫 오류의 시각으로 기간을 정한 조회가 기대는 값의 권한 범위입니다."""
    return [scope for source, mark in in_time[:len(first)] for scope in [*source["request"]["scopes"], *(
        scope for held in source["times"].values() if mark.row in held for scope in held[mark.row]["scopes"])]]


def _extracted(value, entry):
    if entry.pattern is None:
        found = value
    elif entry.thrown:
        found = _thrown(value, entry.pattern)
    else:
        match = entry.pattern.search(value)
        found = match[1] if match else None
    if found is None or not found.strip() or len(found) > 256 or not found.isprintable() or mask_text(found) != found:
        return None
    return found


def _thrown(text, pattern):
    """예외 기록에서 처음 예외를 던진 자리입니다. 안쪽 예외를 잡아 다시 던지기만 해서 바깥 예외에도 나오는 함수는 건너뜁니다."""
    parts = [[match[1] for match in pattern.finditer(part)] for part in re.split(r"(?m)^Caused by:", text)]
    places = [place for part in reversed(parts) for place in dict.fromkeys(part)]
    return next((place for place in places if places.count(place) == 1), places[0] if places else None)


def _request(step, main, value, targets, scopes, time):
    window, period = step.window, None
    if window:
        start, end = (_time(edge, UTC) for edge in (main["period"] if window.output is None and not window.incident else (time, time)))
        period = [_canonical_time((start[0] - window.before * 60, start[1])), _canonical_time((end[0] + window.after * 60, end[1]))]
        if not _valid_window(period, 2 * MAX_MINUTES):
            raise ValueError("이어서 조회할 기간이 잘못되었습니다")
    return {"tool": step.rule.tool, "arguments": {step.rule.resource_argument: value} | (dict(zip(("from", "to"), period, strict=True)) if period else {}),
            "targets": targets, "target": value, "period": period, "bindings": {},
            "scopes": list({Scope.load(scope): scope for scope in [*main["scopes"], *scopes]}.values()),
            **({"documents": main["documents"]} if main.get("documents") else {})}


def observed(rule: IntentRule, result: dict, facts: dict, period, step: FollowUp | None = None, own: frozenset[str] = frozenset()) -> tuple[dict, list[str]]:
    """(모든 행을 보고 센 결과, 저장할 차례로 놓은 행)입니다.

    문제를 기록한 행은 등록한 산출물의 값으로 알아보고, 내용이 같은 것끼리 묶어 건수와 처음·마지막 시각을 셉니다.
    다른 서비스를 보는 단계에서는 조사 대상의 값(`own`)이 있는 행을 빼고 셉니다.
    """
    from .execution import SUMMARY_REF, _complete_result, _summary

    columns = _columns(facts)
    rows = [item["ref"] for item in result["items"] if not rule.summary or item["ref"] != SUMMARY_REF]
    problems = _problem_rows(rule, rows, columns)
    if step is not None and step.others:
        problems = [row for row in problems if row in columns.get(step.others, {}) and columns[step.others][row]["value"] not in own]
    clock = _clock(columns, facts)
    groups, order = _grouped(rule, columns, facts, problems)
    entire = _complete_result(result)
    total = _summary(result, rule, period).get("count")
    read = [value for name in rule.problem for value in columns.get(name, {}).values()] + ([total] if total else [])
    read += [clock[row] for row in problems if row in clock]
    seen = {"rows": len(rows), "total": total["value"] if total else len(rows) if entire else None,
            # 문제인지 정하는 칸을 읽지 못한 행이 있으면 문제가 없다고 말하지 못합니다.
            "whole": entire or bool(total) and total["value"] == len(rows),
            **({"problems": len(problems), "groups": [{"rows": held[:1], "count": len(held)} | _edges(clock, held) for held in groups],
                **({"order": order} if order and in_flow(step) else {})} | _edges(clock, problems) if rule.problem else {}),
            "scopes": list({Scope.load(scope): scope for value in read for scope in value["scopes"]}.values())}
    return seen, list(dict.fromkeys([*(held[0] for held in groups), *problems, *rows]))


def _columns(facts):
    return {name: {value["row"]: value for value in fact["values"]} for name, fact in facts.items()
            if not fact.get("summary") and "rowIds" not in fact["values"][0]}


def _clock(columns, facts):
    return next((columns[name] for name, fact in facts.items() if fact["kind"] == "instant" and name in columns), {})


def _grouped(rule, columns, facts, problems):
    """내용이 같은 행끼리 많은 것부터 묶은 것과, 행마다의 [종류, 행, 시각, 묶음, 경고인지]입니다. 시각을 읽지 못한 행이 있으면 순서를 정하지 않습니다.

    종류는 `이름=값`으로 적은 번호까지 뺀 내용입니다. 사건마다 맡은 묶음이나 세션이 달라도 같은 일이 난 순서로 봅니다.
    """
    groups, clock = {}, _clock(columns, facts)
    for row in problems:
        groups.setdefault(_content(columns, facts, row), []).append(row)
    ordered = sorted(groups.values(), key=lambda held: -len(held))
    if not all(row in clock for row in problems):
        return ordered, []
    place = {row: index for index, held in enumerate(ordered) for row in held}
    named = {row: tuple((name, _NAMED_NUMBER.sub(r"\1#", value)) for name, value in _content(columns, facts, row)) for row in problems}
    kinds = {kind: index for index, kind in enumerate(dict.fromkeys(named[held[0]] for held in ordered))}
    warned = warned_rows(rule, columns, problems)
    return ordered, [[kinds[named[row]], row, clock[row]["value"], place[row], row in warned] for row in problems]


def kept_rows(reads: list[tuple[FollowUp | None, IntentRule, dict, dict]]) -> list[list[str]]:
    """자료마다 답에 보여 줄 행입니다. `reads`는 (단계, 규칙, 모든 행의 사실, 센 결과)입니다."""
    chosen = [[] for _ in reads]
    places = [place for place, (*_, seen) in enumerate(reads) if seen.get("order")]
    flows = flows_of(reads[place][-1]["order"] for place in places)
    joined, single = shown_flows(flows)
    for flow in [*flows[:1], *joined, *single]:
        for mark in flow.shown[:SHOWN_STEPS]:
            chosen[places[mark.kind[0]]].append(mark.row)
    if flows:
        first = flows[0].shown[0]
        error = _texts(_columns(reads[places[first.kind[0]]][2]), first.row)
        for rows, (step, _, facts, seen) in zip(chosen, reads, strict=True):
            if step is not None and before_incident(step):
                columns = _columns(facts)
                times = {row: _instant(value["value"]) for row, value in _clock(columns, facts).items()}
                seen["related"] = [row for row in sorted(times, key=times.get, reverse=True) if is_related(error, _texts(columns, row))][:SHOWN_RELATED]
                rows += seen["related"]
    return chosen


def before_incident(step: FollowUp) -> bool:
    """대표 사건의 첫 오류 바로 앞을 읽는 단계인지입니다."""
    return step.window is not None and step.window.incident and not step.window.after


def trimmed(facts: dict, seen: dict, rows: list[str], chosen: Iterable[str] = ()) -> tuple[dict, dict]:
    """저장할 행만 남긴 (사실, 센 결과)입니다. `rows`는 `observed`가 놓은 행이고 `chosen`은 답에 보여 줄 행입니다."""
    columns, chosen = _columns(facts), list(dict.fromkeys(chosen))
    kept = set(list(dict.fromkeys([*chosen, *rows]))[:max(KEPT_ROWS, len(chosen))])
    if "groups" in seen:
        seen = seen | {"groups": [group | {"rows": [row for row in group["rows"] if row in kept]} for group in seen["groups"]]}
    if len(kept) == len(rows):
        return facts, seen
    left = {}
    for name, fact in facts.items():
        if name not in columns:
            left[name] = fact
        elif values := [value for value in fact["values"] if value["row"] in kept]:
            left[name] = {key: value for key, value in fact.items() if key not in {"blankRows", "unblank", "ends", "matched"}} | {
                "values": values, "complete": False, "read": False, "completeScopes": []}
    return left, seen


def _edges(clock, rows):
    times = sorted((clock[row]["value"] for row in rows if row in clock), key=lambda value: _time(value, UTC))
    return {"first": times[0], "last": times[-1]} if len(times) == len(rows) and times else {}


def _content(columns, facts, row):
    """행마다 달라지는 번호와 시각을 뺀 내용입니다."""
    found = []
    for name, held in columns.items():
        value = held[row]["value"] if row in held else None
        if facts[name]["kind"] == "string" and value is not None and not LONG_ID.fullmatch(value):
            found.append((name, _alike("\n".join(line for line in value.splitlines() if not _AT.match(line))) if " " in value.strip() else value))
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
        for place, group in enumerate((operand.get("observed") or {}).get("groups", ())[:SEARCHED_GROUPS]):
            for name, fact in operand["facts"].items():
                ranked += [(place, order, value) for value in fact["values"] if value["row"] in group["rows"] and fact["kind"] == "string"
                           and (problem.get(name) == () or _CODE.fullmatch(value["value"]))]
    return [value for _, _, value in sorted(ranked, key=lambda item: item[:2])]
