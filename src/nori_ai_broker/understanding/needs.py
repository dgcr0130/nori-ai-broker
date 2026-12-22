"""모델이 읽은 요구를 서버 규칙으로 정리하고 개수를 셉니다. 모델은 기능·대상·기간·계산만 고릅니다."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace

from ..registration import IntentRule, WorkflowRegistration
from .types import OperationKind, Span


FOLLOWING = "앞결과"
CALCULATIONS: Mapping[str, OperationKind | None] = {
    "없음": None, "비교": OperationKind.COMPARE, "합계": OperationKind.SUM, "차이": OperationKind.DIFFERENCE,
}
OUT_OF_SCOPE, UNSUPPORTED, CLARIFY = "OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY"
_MARKER = 10
_CALCULATION = re.compile(r"비교|차이|합계|더하|더한|합산|합친|빼|서로 같은|몇 건 더|평균|보다")
_PROHIBITION = re.compile(r"(?<!까)지(?:는|도|를)?\s*(?:말(?:아\s*(?:줘|주\w*))?|마(?!지막|저)\w*)")
_REQUEST_ENDING = re.compile(r"줘|주세요|주시|주실|주십|까요|나요|싶")
_CLAUSE_START = re.compile(r"(?:^|[,.?!\n]|(?<=[고며서면]))\s*$|(?:는데|지만|주시고|주고)\s+$")
# "연결 상태와 상관없이", "아까 조회했던"처럼 기능 낱말이 배경으로만 쓰인 자리입니다.
_BACKGROUND = re.compile(r"^[^,.?!]{0,6}?(?:상관\s*없이|관계\s*없이|무관하게|봤던|조회했던|확인했던|물어봤던)")


@dataclass(frozen=True)
class ReadNeed:
    """모델이 적은 요구 하나입니다. span은 요구가 시작된 곳부터 다음 요구 앞까지이며, 원문에서 못 찾으면 None입니다."""

    text: str
    span: Span | None
    intent: str
    subjects: tuple[str, ...]
    times: tuple[str, ...] = ()
    calculation: OperationKind | None = None


@dataclass(frozen=True)
class CountedNeed:
    """서버가 센 독립 요구 하나입니다. operands는 등록된 계산의 (대상, 기간) 피연산자입니다."""

    source: ReadNeed
    intent: str
    subjects: tuple[str, ...]
    times: tuple[str, ...]
    operands: frozenset[tuple[str | None, str | None]] = frozenset()


def _occurrences(text: str, marker: str, start: int) -> Iterator[int]:
    while start >= 0:
        yield start
        start = text.find(marker, start + 1)


def locate(question: str, rows: tuple[ReadNeed, ...]) -> tuple[ReadNeed, ...]:
    """요구가 시작되는 곳을 공백을 무시하고 찾아 다음 요구가 시작되기 전까지의 원문 구간으로 되살립니다."""
    positions = [index for index, char in enumerate(question) if not char.isspace()]
    packed = "".join(question[index] for index in positions)
    starts: list[int | None] = []
    previous = 0
    last = ""
    for row in rows:
        marker = "".join(row.text.split())
        if marker not in packed:
            # 모델이 뒷부분을 조금 다르게 옮겨 적었으면 앞 글자들로 찾습니다.
            marker = marker[:_MARKER]
        found = packed.find(marker, previous) if marker else -1
        if found < 0 and marker:
            found = packed.find(marker)
        if found > previous and marker != last:
            # 같은 이름으로 시작하는 곳이 여럿이면 구절이 시작되는 곳을 고릅니다.
            found = next((at for at in _occurrences(packed, marker, found) if _CLAUSE_START.search(question[:positions[at]])), found)
        last = marker
        starts.append(positions[found] if found >= 0 else None)
        previous = max(found, previous)
    result = []
    for row, start in zip(rows, starts, strict=True):
        if start is None:
            result.append(row)
            continue
        end = min((other for other in starts if other is not None and other > start), default=len(question))
        end = start + len(question[start:end].rstrip(" \t\r\n,;"))
        result.append(replace(row, text=question[start:end], span=Span(start, end)))
    return tuple(result)


def _reads(registration: WorkflowRegistration) -> dict[str, tuple[re.Pattern[str], ...]]:
    return {name: tuple(re.compile(pattern, re.I) for pattern in rule.matches)
            for name, rule in registration.intents.items() if rule.action == "READ"}


def _mentioned(text: str, reads: Mapping[str, tuple[re.Pattern[str], ...]], *, requested: bool) -> list[str]:
    """등록된 기능 낱말이 처음 나온 순서대로 조회 기능을 돌려줍니다. requested면 배경으로만 쓰인 기능을 뺍니다."""
    first: dict[str, int] = {}
    for name, patterns in reads.items():
        matches = [match for pattern in patterns for match in pattern.finditer(text)]
        if matches and (not requested or any(not _BACKGROUND.match(text[match.end():]) for match in matches)):
            first[name] = min(match.start() for match in matches)
    return sorted(first, key=first.__getitem__)


def _prohibited(text: str) -> bool:
    """"바꾸지 말고"로 끝나는 구절입니다. "검토하지 말고 저장해 줘"처럼 뒤에 다른 실행 요청이 있으면 아닙니다."""
    *_, last = (None, *_PROHIBITION.finditer(text))
    return last is not None and _REQUEST_ENDING.search(text, last.end()) is None


def _restored(rows: tuple[ReadNeed, ...], registration: WorkflowRegistration,
              reads: Mapping[str, tuple[re.Pattern[str], ...]]) -> tuple[ReadNeed, ...]:
    """대상이 있는 '범위 밖'과 '확인 필요'에 등록 기능 낱말이 있으면 그 기능으로 되돌리고, 하지 말라는 구절은 뺍니다."""
    result: list[ReadNeed] = []
    for row in rows:
        if row.intent == OUT_OF_SCOPE and row.subjects:
            names = _mentioned(row.text, reads, requested=False)
            if _CALCULATION.search(row.text):
                names = [name for name in names if registration.intents[name].operations]
        elif row.intent == CLARIFY:
            names = _mentioned(row.text, reads, requested=True)
        else:
            names = []
        result.extend(replace(row, intent=name) for name in names)
        if not names and not (row.intent == UNSUPPORTED and _prohibited(row.text)):
            result.append(row)
    return tuple(result)


def _completed(rows: tuple[ReadNeed, ...], reads: Mapping[str, tuple[re.Pattern[str], ...]]) -> tuple[ReadNeed, ...]:
    """조회 한 항목의 구간에 다른 조회 기능이 함께 적혀 있으면 빠진 기능을 채웁니다."""
    result: list[ReadNeed] = []
    for row in rows:
        peers = {other.intent for other in rows if other.text == row.text}
        names = _mentioned(row.text, reads, requested=True) if row.intent in reads else []
        if row.intent not in names or len(names) < 2 or len(peers) > 1:
            result.append(row)
            continue
        for name in names:
            if name == row.intent:
                result.append(row)
            elif not any(other.intent == name and set(other.subjects) == set(row.subjects) for other in rows):
                times = tuple(time for time in row.times if time != FOLLOWING)
                result.append(replace(row, intent=name, times=times, calculation=None))
    return tuple(result)


def _pairs(subjects: tuple[str, ...], times: tuple[str, ...]) -> frozenset[tuple[str | None, str | None]]:
    return frozenset((subject, time) for subject in subjects or (None,) for time in times or (None,))


def _measured(text: str, rule: IntentRule) -> frozenset[str]:
    """요구가 묻는 시각·건수처럼 셈할 수 있는 산출물의 단위입니다."""
    return frozenset(output.unit for output in rule.outputs.values() if output.kind not in {"string", "strings"}
                     and any(re.search(pattern, text, re.I) for pattern in output.matches))


def _incomparable(row: ReadNeed, times: tuple[str, ...], same: list[CountedNeed], rule: IntentRule) -> bool:
    """앞에서 따로 읽은 시각과 건수처럼 단위가 다른 값끼리의 합계·차이입니다."""
    if row.calculation not in {OperationKind.SUM, OperationKind.DIFFERENCE}:
        return False
    operands = _pairs(row.subjects, times)
    used = [item for item in same if not times and len(row.subjects) < 2 or _pairs(item.subjects, item.times) & operands]
    units = [_measured(item.source.text, rule) for item in used]
    return len(set(units)) > 1 and all(len(unit) == 1 for unit in units)


def _calculated(row: ReadNeed, times: tuple[str, ...], result: list[CountedNeed]) -> bool:
    """등록된 계산을 요구 하나로 셉니다. 피연산자를 이미 따로 적었으면 그 요구들을 계산 하나로 바꿉니다."""
    operands = _pairs(row.subjects, times)
    same = [item for item in result if item.intent == row.intent and not item.operands]
    covered = frozenset(pair for item in same for pair in _pairs(item.subjects, item.times))
    beyond = bool(times) and bool(same) and not operands <= covered
    if len(operands) == 1 and len(same) < 2 and not beyond:
        return False
    if len(operands) == 1 and beyond:
        # 앞에서 읽은 값을 아직 읽지 않은 기간과 셈하는 요구는 앞 요구들과 별개입니다.
        replaced = []
    elif len(operands) == 1:
        replaced = same
    elif operands <= covered:
        replaced = [item for item in same if _pairs(item.subjects, item.times) <= operands]
    else:
        replaced = []
    position = result.index(replaced[0]) if replaced else len(result)
    result[:] = [item for item in result if not any(item is other for other in replaced)]
    result.insert(position, CountedNeed(row, row.intent, row.subjects, times, operands))
    return True


def _repeated(intent: str, subjects: tuple[str, ...], times: tuple[str, ...], result: list[CountedNeed]) -> bool:
    for item in result:
        if item.intent != intent:
            continue
        if not item.operands:
            if item.subjects == subjects and (not times or item.times == times):
                return True
        elif ((subjects[0] if subjects else None, times[0] if times else None) in item.operands
              or not times and subjects and subjects[0] in item.subjects):
            return True
    return False


def _joined_refusals(counted: list[CountedNeed]) -> tuple[CountedNeed, ...]:
    """잇달아 나온 범위 밖 요구나 실행 요구는 답이 같으므로 하나로 셉니다."""
    result: list[CountedNeed] = []
    for need in counted:
        if not result or need.intent not in {OUT_OF_SCOPE, UNSUPPORTED} or result[-1].intent != need.intent:
            result.append(need)
            continue
        first, last = result[-1].source, need.source
        if first.span is not None and last.span is not None and last.span.start >= first.span.end:
            result[-1] = replace(result[-1], source=replace(first, span=Span(first.span.start, last.span.end)))
    return tuple(result)


def count(rows: tuple[ReadNeed, ...], registration: WorkflowRegistration) -> tuple[CountedNeed, ...]:
    """기능·대상·기간이 같으면 요구 하나, 등록된 계산은 하나, 등록되지 않은 합계·차이는 범위 밖 하나로 셉니다."""
    result: list[CountedNeed] = []
    for row in rows:
        rule = registration.intents.get(row.intent)
        if rule is None or rule.action not in {"READ", "INVESTIGATE"}:
            result.append(CountedNeed(row, row.intent, row.subjects, ()))
            continue
        times = row.times if rule.period_required else ()
        if rule.action == "READ" and row.calculation is not None:
            if row.calculation.value in rule.operations:
                if _incomparable(row, times, [item for item in result if item.intent == row.intent and not item.operands], rule):
                    result.append(CountedNeed(row, OUT_OF_SCOPE, (), ()))
                    continue
                if _calculated(row, times, result):
                    continue
            elif row.calculation != OperationKind.COMPARE and (len(row.subjects) > 1 or len(times) > 1):
                result.append(CountedNeed(row, OUT_OF_SCOPE, (), ()))
                continue
        if FOLLOWING in times:
            times = (FOLLOWING,)
        for subjects in tuple((subject,) for subject in row.subjects) or ((),):
            for window in tuple((time,) for time in times) or ((),):
                if not _repeated(row.intent, subjects, window, result):
                    result.append(CountedNeed(row, row.intent, subjects, window))
    return _joined_refusals(result)


def settle(question: str, rows: tuple[ReadNeed, ...], registration: WorkflowRegistration) -> tuple[CountedNeed, ...]:
    reads = _reads(registration)
    return count(_completed(_restored(locate(question, rows), registration, reads), reads), registration)
