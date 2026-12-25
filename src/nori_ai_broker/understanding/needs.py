"""모델이 읽은 요구를 서버 규칙으로 정리하고 개수를 셉니다. 모델은 기능·대상·기간·계산만 고릅니다."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from itertools import product

from ..registration import IntentRule, WorkflowRegistration
from .asked import Asked, asked_by_rows, mixes
from .mentions import CODE_TYPE, called_otherwise, fits_target_type, may_be_code
from .sought import read_search
from .types import (
    ApprovedContext, ConditionTerm, Mention, MentionType, OperationKind, RefTag, Span, TargetTerm, TextAnalysis,
)


FOLLOWING = "앞결과"
CALCULATIONS: Mapping[str, OperationKind | None] = {
    "없음": None, "비교": OperationKind.COMPARE, "합계": OperationKind.SUM, "차이": OperationKind.DIFFERENCE,
}
OUT_OF_SCOPE, UNSUPPORTED, CLARIFY = "OUT_OF_SCOPE", "UNSUPPORTED", "CLARIFY"
_MARKER = 10
_PROHIBITION = re.compile(r"(?<!까)지(?:는|도|를)?\s*(?:말(?:아\s*(?:줘|주\w*))?|마(?!지막|저)\w*)")
_REQUEST_ENDING = re.compile(r"줘|주세요|주시|주실|주십|까요|나요|싶")
_CLAUSE_START = re.compile(r"(?:^|[,.?!\n]|(?<=[고며서면]))\s*$|(?:는데|지만|주시고|주고)\s+$")
# "아까 조회했던"처럼 기능 낱말이 지난 조회를 가리키는 자리와, "연결 상태와 상관없이"를 더한 배경 자리입니다.
_RECALLED = re.compile(r"^[^,.?!]{0,6}?(?:봤던|조회했던|확인했던|물어봤던)")
# "연결 상태 말고", "작업 이름 대신", "접속 여부는 따로 보고,"처럼 답에서 빼 달라는 자리입니다. "말고도", "바꾸지 말고", "통신 기록에서 S6 빼고"는 아닙니다.
_EXCLUDED = re.compile(r"^(?:(?!에서)[^,.?!]){0,6}?(?:빼고|제외하고|제쳐\s*두|(?<!지)(?<!지 )말고(?!도)"
                       r"|(?<![을를도은는])(?<![을를도은는] )대신|(?<=[은는] )따로\s*(?:보고|두고)(?=,|$|\s+(?!싶)))")
# "연결 상태를 확인하는 방법", "통신 로그 메뉴"처럼 값이 아니라 안내를 묻는 자리입니다.
_GUIDED = re.compile(r"^[^,.?!]{0,16}?(?:방법|메뉴|절차)")
_BACKGROUND = re.compile(rf"{_RECALLED.pattern}|{_EXCLUDED.pattern}|{_GUIDED.pattern}|^[^,.?!]{{0,6}}?(?:상관\s*없이|관계\s*없이|무관하게)")
# "연결된 작업 이름"처럼 뒤 이름을 꾸미는 말입니다. "연결된 설비", "연결된 상태"는 그 기능을 물은 것입니다.
_MODIFYING = re.compile(r"된\s*(?!설비|장비|상태|것|건|적|채|지)[가-힣A-Za-z]")
# "제 권한으로 데모 시작이 되나요"처럼 권한이 미치는 대상으로 적은 기능은 따로 조회하지 않습니다.
_PERMITTED = re.compile(r"권한(?:만)?으로")
# "운영 상태와 등록 IP"처럼 기능 낱말 뒤에 다른 기능을 나란히 적은 자리입니다. "통신 로그에서 LOT가 든 것", "운영 상태와 달리"는 아닙니다.
# "마지막 통신 시각과 발생 시각이 같은 DLQ"처럼 견주는 시각도 아닙니다.
_JOINED = re.compile(r"\s*[가-힣A-Za-z]{0,4}?(?:와|과|(?:이)?랑|하고|및|,|·|/)(?!\s*(?:달리|다르게|별개|관련|비슷"
                     r"|(?:[가-힣]+\s+)?(?:시각|시점|시간)이\s+(?:정확히\s*)?(?:똑?같은|동일한|일치)"
                     r"|(?:정확히\s*)?(?:(?:똑?같은|동일한)\s*(?:시각|시점)|일치하는)))")
_GUIDANCE = re.compile(r"방법|절차|경로|순서|어떻게|어디서|어디에|어느|화면|메뉴|려면|무슨\s*말|뜻|의미|차이|이유|규칙|설명")
# "순서대로 볼 수 있나요", "이번에 확인한 내용만 글머리표로 보여 줘"처럼 앞 요구의 답을 보여 주는 방식만 적은 말입니다.
_ARRANGED = re.compile(
    r"(?:\W*(?:이번에|방금|위|그|모두|전부|각각|같이|함께|순서대로|차례(?:대)?로|한\s?번에|한꺼번에|한눈에|나란히|보기|좋게|쉽게|간단히|짧게"
    r"|확인한|조회한|정리해서?|요약해서?|내용|결과|값|항목|정보|것|표|목록|글머리표|한\s?줄|형식|교대|인수인계|메모|보고서|붙이도록|붙일"
    r"|볼|수|있게|있도록|보여|알려|적어|있나요|있을까요|있어요?|줘|주세요|주시겠어요|주실래요)(?:만|을|를|은|는|도|으?로|에|의)?)+\W*")
# "두 항목을 어디까지 볼 수 있나요"처럼 앞에 적은 항목들을 보여 달라고만 한 말입니다.
_LISTED = re.compile(r"\W*(?:위|이|그)?\s*(?:두|세|네)\s*(?:항목|값|가지|정보|내용)(?:을|를|은|는|도|만)?"
                     r"\s*(?:(?:어디까지|모두|전부|각각|같이|함께|한\s?번에)\s*)*(?:볼|보여|알려|확인할)[가-힣\s]*\W*")
# "DLQ 항목도 보여 줘", "재연결 방법을 알려 줘"처럼 낱말 바로 뒤에서 그 답을 달라고 하는 자리입니다.
_ASKED = re.compile(r"^[^,.?!]{0,20}?(?:보여|알려|조회해|정리해|찾아|가져|뽑아|나열|목록|설명|뭐|무엇|뭔|궁금"
                    r"|(?:봐|확인해|체크해|살펴|점검해|세어)\s*(?:줘|주|줄))")

# "모델 정의에 있더라도", "기록은 따로 볼 테니", "목록을 보기 전에", "데모에 들었는지보다"처럼 다음 요구의 배경으로 끝나는 구절입니다.
_SETTING = re.compile(r"(?:더라도|\s테니까?|기\s*전에|(?:[는은인]지|것|기)보다)$")
_REQUESTING = re.compile(rf"{_REQUEST_ENDING.pattern}|가요|알려|보여|궁금")
# "모델 화면과 통신 로그 화면에서 각각 무엇을 보나요"의 "모델 화면과"처럼 묻는 말 없이 다음 말로 이어지는 구절을 찾습니다. "조회 방법과"에는 묻는 말이 있습니다.
_CONTINUED = re.compile(r"(?:와|과|랑|및|[·/])$")
_QUESTIONED = re.compile(r"방법|절차|경로|순서|뜻|의미|차이|이유|원인|규칙|기준|설명|왜|언제|누가|무엇|뭐|뭔|무슨|어떻|어떤|어디|어느|몇|얼마|란(?!\w)"
                         r"|[는은인할]지|까요|나요|가요|세요|\?")

# "아까 그 코드에서"처럼 기능 낱말 바로 앞에서 앞에 나온 것을 가리키는 말과, "로그 말이야"처럼 가리키기만 하고 끝나는 말입니다.
_POINTED = re.compile(r"(?<![가-힣])[그저]\s*$")
_POINTING = re.compile(r"말(?:이야|이에요|예요|인데요?|입니다|이죠|이지)\W*$")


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
    """서버가 센 독립 요구 하나입니다. operands는 등록된 계산의 (대상, 기간) 피연산자이고, repeats는 같은 조회를 다시 적은 줄이 물은 것입니다."""

    source: ReadNeed
    intent: str
    subjects: tuple[str, ...]
    times: tuple[str, ...]
    operands: frozenset[tuple[str | None, str | None]] = frozenset()
    repeats: tuple[Asked, ...] = ()
    unnamed: bool = False  # 첫 줄이 기능이나 항목을 부르지 않고 대상과 기간만 적었는지


def _occurrences(text: str, marker: str, start: int) -> Iterator[int]:
    while start >= 0:
        yield start
        start = text.find(marker, start + 1)


def locate(question: str, rows: tuple[ReadNeed, ...]) -> tuple[ReadNeed, ...]:
    """요구가 시작되는 곳을 공백을 무시하고 찾아 다음 요구가 시작되기 전까지의 원문 구간으로 되살리고, 질문에 나온 순서로 돌려줍니다."""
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
    # 모델이 한 구절의 다른 기능을 맨 뒤에 덧붙이기도 합니다. 원문에서 못 찾은 요구는 앞 요구 바로 뒤에 둡니다.
    places: list[int] = []
    for start in starts:
        places.append(start if start is not None else places[-1] if places else 0)
    return tuple(result[index] for index in sorted(range(len(result)), key=places.__getitem__))


def _one_question(question: str, rows: tuple[ReadNeed, ...], registration: WorkflowRegistration) -> tuple[ReadNeed, ...]:
    """모델이 두 이름을 한꺼번에 물은 설명을 둘로 나눠 적었으면 하나로 되돌립니다. 앞 구절에는 이름만 있고 묻는 말은 뒤 구절에 있습니다."""
    documented = {name for name, rule in registration.intents.items() if rule.action in {"EXPLAIN", "HOW_TO"}}
    result: list[ReadNeed] = []
    for row in rows:
        last = result[-1] if result else None
        if (last is not None and last.span is not None and row.span is not None and last.span.end <= row.span.start
                and {last.intent, row.intent} <= documented
                and _CONTINUED.search(last.text) is not None and _QUESTIONED.search(last.text) is None):
            span = Span(last.span.start, row.span.end)
            result[-1] = replace(row, text=span.text(question), span=span)
        else:
            result.append(row)
    return tuple(result)


def _reads(registration: WorkflowRegistration) -> dict[str, tuple[re.Pattern[str], ...]]:
    return {name: tuple(re.compile(pattern, re.I) for pattern in rule.matches)
            for name, rule in registration.intents.items() if rule.action == "READ"}


def _background(text: str, match: re.Match[str]) -> bool:
    return _BACKGROUND.match(text[match.end():]) is not None or _MODIFYING.match(text, match.end() - 1) is not None


def _mentioned(text: str, reads: Mapping[str, tuple[re.Pattern[str], ...]]) -> list[str]:
    """등록된 기능 낱말이 처음 나온 순서대로 조회 기능을 돌려줍니다. 배경으로만 쓰인 기능은 뺍니다."""
    first: dict[str, int] = {}
    for name, patterns in reads.items():
        matches = [match for pattern in patterns for match in pattern.finditer(text)]
        if matches and not all(_background(text, match) for match in matches):
            first[name] = min(match.start() for match in matches)
    return sorted(first, key=first.__getitem__)


def _prohibited(text: str) -> bool:
    """"바꾸지 말고"로 끝나는 구절입니다. "검토하지 말고 저장해 줘"처럼 뒤에 다른 실행 요청이 있으면 아닙니다."""
    *_, last = (None, *_PROHIBITION.finditer(text))
    return last is not None and _REQUEST_ENDING.search(text, last.end()) is None


def _only_pointed(row: ReadNeed, names: list[str], reads: Mapping[str, tuple[re.Pattern[str], ...]]) -> bool:
    """"아까 그 코드에서 그 부분 말이야"처럼 앞에 나온 것을 가리키기만 하고 무엇을 알려 달라는지 말하지 않은 구절입니다."""
    if row.subjects or _REQUESTING.search(row.text) or _QUESTIONED.search(row.text):
        return False
    words = [match for name in names for pattern in reads[name] for match in pattern.finditer(row.text)]
    return _POINTING.search(row.text) is not None or all(_POINTED.search(row.text[:match.start()]) for match in words)


def _restored(rows: tuple[ReadNeed, ...], registration: WorkflowRegistration,
              reads: Mapping[str, tuple[re.Pattern[str], ...]]) -> tuple[ReadNeed, ...]:
    """'확인 필요'와, 문서가 받지 않는 기간까지 고른 안내에 등록 기능 낱말이 있으면 그 기능으로 되돌리고, 하지 말라는 구절은 뺍니다.

    앞에 나온 것을 가리키기만 한 구절은 '확인 필요'로 둡니다.
    """
    result: list[ReadNeed] = []
    for row in rows:
        rule = registration.intents.get(row.intent)
        if (row.intent == CLARIFY or rule is not None and rule.action in {"EXPLAIN", "HOW_TO"} and row.subjects and row.times
                and _GUIDANCE.search(row.text) is None):
            names = _mentioned(row.text, reads)
            if row.intent == CLARIFY and names and _only_pointed(row, names, reads):
                names = []
        else:
            names = []
        result.extend(replace(row, intent=name) for name in names)
        if not names and not (row.intent == UNSUPPORTED and _prohibited(row.text)):
            result.append(row)
    return tuple(result)


def _joined(text: str, own: tuple[re.Pattern[str], ...], other: tuple[re.Pattern[str], ...]) -> bool:
    """두 기능 낱말 가운데 앞에 적은 것 바로 뒤에 "와", "이랑", 쉼표가 붙었는지 봅니다."""
    spans = ([match.span() for pattern in patterns for match in pattern.finditer(text)] for patterns in (own, other))
    return any(first[1] <= second[0] and _JOINED.match(text, first[1]) is not None
               for first, second in map(sorted, product(*spans)))


def _completed(rows: tuple[ReadNeed, ...], reads: Mapping[str, tuple[re.Pattern[str], ...]]) -> tuple[ReadNeed, ...]:
    """조회 한 항목의 구간에 다른 조회 기능이 나란히 적혀 있으면 빠진 기능을 채웁니다."""
    result: list[ReadNeed] = []
    for row in rows:
        peers = {other.intent for other in rows if other.text == row.text}
        fillable = row.intent in reads and _PERMITTED.search(row.text) is None
        names = [name for name in (_mentioned(row.text, reads) if fillable else ())
                 if name == row.intent or _joined(row.text, reads[row.intent], reads[name])]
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


def _conditioned(rows: tuple[ReadNeed, ...], text: TextAnalysis, reads: Mapping[str, tuple[re.Pattern[str], ...]]
                 ) -> tuple[ReadNeed, ...]:
    """"연결이 끊겨 있으면 통신 기록을 보여 줘"처럼 조회나 실행의 조건으로 다른 조회의 값을 적었는데 그 조회가 없으면 바로 앞에 둡니다."""
    result = list(rows)
    for mention in text.of_type(MentionType.CONDITION):
        term = mention.payload
        assert isinstance(term, ConditionTerm)
        if term.self_condition or term.output is None or term.value is None:
            continue
        intent, _ = term.output
        place = next((index for index, row in enumerate(result) if row.span is not None and row.span.covers(mention.span)), None)
        if place is None or intent not in reads or any(row.intent == intent for row in result):
            continue
        if result[place].intent in reads or result[place].intent == UNSUPPORTED:
            result.insert(place, replace(result[place], intent=intent, times=(), calculation=None))
    return tuple(result)


def _followed(text: str, patterns: tuple[re.Pattern[str], ...], by: re.Pattern[str]) -> bool:
    """기능 낱말이 나온 곳마다 그 말이 뒤따르는지 봅니다."""
    matches = [match for pattern in patterns for match in pattern.finditer(text)]
    return bool(matches) and all(by.match(text[match.end():]) for match in matches)


def _asked(text: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(_ASKED.match(text[match.end():]) for pattern in patterns for match in pattern.finditer(text))


def _setting(row: ReadNeed) -> bool:
    return row.span is not None and _SETTING.search(row.text) is not None and _REQUESTING.search(row.text) is None


def _attached(row: ReadNeed, rows: tuple[ReadNeed, ...], registration: WorkflowRegistration,
              reads: Mapping[str, tuple[re.Pattern[str], ...]]) -> bool:
    """다른 요구에 딸린 말인지 봅니다.

    배경만 적은 구절, 답을 보여 주는 방식, 빼 달라는 기능, 앞 항목들만 가리킨 안내, 조사에 쓰는 자료, 지난 조회를 가리킨 말, 조회를 안내로 한 번 더 적은 것입니다.
    """
    if _setting(row) and not all(_setting(other) for other in rows):
        return True
    if row.intent == OUT_OF_SCOPE:
        return row is not rows[0] and _ARRANGED.fullmatch(row.text) is not None
    rule = registration.intents.get(row.intent)
    if rule is None or rule.action == "INVESTIGATE":
        return False
    if row.intent in reads and len(rows) > 1 and _followed(row.text, reads[row.intent], _EXCLUDED):
        return True
    if row.intent not in reads and row is not rows[0] and _LISTED.fullmatch(row.text) and _GUIDANCE.search(row.text) is None:
        return True
    peers = tuple(other for other in rows if other.text == row.text and other.intent != row.intent)
    actions = {other.intent: found.action for other in peers if (found := registration.intents.get(other.intent)) is not None}
    if "INVESTIGATE" in actions.values():
        return not _asked(row.text, reads.get(row.intent, (_GUIDANCE,)))
    if row.intent in reads:
        return bool(actions) and _followed(row.text, reads[row.intent], _RECALLED)
    return (any(other.intent in reads and set(other.subjects) & set(row.subjects) for other in peers)
            and _GUIDANCE.search(row.text) is None)


def _pairs(subjects: tuple[str, ...], times: tuple[str, ...]) -> frozenset[tuple[str | None, str | None]]:
    return frozenset((subject, time) for subject in subjects or (None,) for time in times or (None,))


def _measured(text: str, rule: IntentRule) -> frozenset[str]:
    """요구가 묻는 시각·건수처럼 셈할 수 있는 산출물의 단위입니다."""
    return frozenset(output.unit for output in rule.outputs.values() if output.kind not in {"string", "strings"}
                     and any(re.search(pattern, text, re.I) for pattern in output.matches))


def _asked_part(item: CountedNeed, subjects: frozenset[str], written: Mapping[str, tuple[str, ...]]) -> str:
    """"A의 통신 시각과 B의 통신 건수"처럼 한 구절에 여러 대상을 적었으면 그 대상 이름부터 다음 대상 이름 앞까지입니다."""
    text = item.source.text

    def places(subject: str, start: int) -> list[int]:
        return [at for name in written.get(subject, (subject,)) if (at := text.find(name, start)) >= 0]

    start = min(places(item.subjects[0], 0), default=-1) if item.subjects else -1
    if start < 0:
        return text
    return text[start:min((at for subject in subjects - {*item.subjects} for at in places(subject, start)), default=len(text))]


def _incomparable(row: ReadNeed, times: tuple[str, ...], same: list[CountedNeed], rule: IntentRule,
                  written: Mapping[str, tuple[str, ...]]) -> bool:
    """앞에서 따로 읽은 시각과 건수처럼 단위가 다른 값끼리의 합계·차이입니다."""
    if row.calculation not in {OperationKind.SUM, OperationKind.DIFFERENCE}:
        return False
    operands = _pairs(row.subjects, times)
    used = [item for item in same if not times and len(row.subjects) < 2 or _pairs(item.subjects, item.times) & operands]
    subjects = frozenset(subject for item in used for subject in item.subjects)
    units = [_measured(_asked_part(item, subjects, written), rule) for item in used]
    return len(set(units)) > 1 and all(len(unit) == 1 for unit in units)


def _parts(item: CountedNeed, asked: Mapping[tuple[str, Span], Asked]) -> frozenset[str]:
    """요구에 합친 줄까지 모두 물은 산출물입니다."""
    first = asked.get((item.intent, item.source.span)) if item.source.span is not None else None
    return (first.outputs if first is not None else frozenset()).union(*(part.outputs for part in item.repeats))


def _calculated(row: ReadNeed, times: tuple[str, ...], asked: Mapping[tuple[str, Span], Asked], result: list[CountedNeed]) -> bool:
    """등록된 계산을 요구 하나로 셉니다. 피연산자를 이미 따로 적었으면 그 요구들을 계산 하나로 바꾸고, 셈하지 않는 항목도 물은 요구는 남깁니다."""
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
    parts = {id(item): _parts(item, asked) for item in replaced}
    measured = _parts(CountedNeed(row, row.intent, row.subjects, times), asked) or (
        frozenset.intersection(*parts.values()) if parts else frozenset())
    replaced = [item for item in replaced if parts[id(item)] <= measured]
    position = result.index(replaced[0]) if replaced else len(result)
    result[:] = [item for item in result if not any(item is other for other in replaced)]
    result.insert(position, CountedNeed(row, row.intent, row.subjects, times, operands))
    return True


def _repeats(item: CountedNeed, intent: str, subjects: tuple[str, ...], times: tuple[str, ...]) -> bool:
    """이미 센 요구와 기능·대상·기간이 같은 줄인지 봅니다."""
    if item.intent != intent:
        return False
    if not item.operands:
        return item.subjects == subjects and (not times or item.times == times)
    return ((subjects[0] if subjects else None, times[0] if times else None) in item.operands
            or not times and bool(subjects) and subjects[0] in item.subjects)


def _add(need: CountedNeed, asked: Mapping[tuple[str, Span], Asked], rule: IntentRule, result: list[CountedNeed]) -> None:
    """같은 조회를 다시 적은 줄이면 그 줄이 물은 것만 앞 요구에 더하고, 더하면 뜻이 섞이는 줄은 따로 셉니다."""
    same = [index for index, item in enumerate(result) if _repeats(item, need.intent, need.subjects, need.times)]
    row = asked.get((need.intent, need.source.span)) if need.source.span is not None else None
    if not same:
        result.append(replace(need, unnamed=row is not None and not row.named))
        return
    if row is None:
        return
    if row.derived and not need.times:
        # "그 시각부터 30분 동안의 건수"는 기간을 고르지 않았어도 앞 요구가 찾은 시각을 쓰는 다른 구간입니다.
        result.append(replace(need, times=(FOLLOWING,)))
        return
    for index in same:
        item = result[index]
        first = asked.get((item.intent, item.source.span)) if item.source.span is not None else None
        if first is None or first.span == row.span or _included(row, item, first, rule):
            return
    for index in same:
        item = result[index]
        first = asked[item.intent, item.source.span]
        if not item.operands and not any(mixes(part, row, rule) for part in (first, *item.repeats)):
            result[index] = replace(item, repeats=(*item.repeats, row))
            return
    result.append(replace(need, times=need.times or result[same[0]].times))


def _included(row: Asked, item: CountedNeed, first: Asked, rule: IntentRule) -> bool:
    """앞 요구가 이미 물은 것만 다시 적은 줄인지 봅니다. 계산은 셈하는 값 하나만 답합니다."""
    outputs = first.outputs.union(*(part.outputs for part in item.repeats))
    if item.operands and not outputs:
        outputs = frozenset(name for name, output in rule.outputs.items() if output.kind == "integer")
    parts = (first, *item.repeats)
    return (row.outputs <= outputs and row.conditions <= first.conditions and not any(mixes(part, row, rule) for part in parts)
            and set(row.selectors) <= {selector for part in parts for selector in part.selectors}
            and row.names <= frozenset().union(*(part.names for part in parts)) and row.filters <= frozenset().union(*(part.filters for part in parts)))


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


def count(rows: tuple[ReadNeed, ...], written: Mapping[str, tuple[str, ...]], asked: Mapping[tuple[str, Span], Asked],
          registration: WorkflowRegistration) -> tuple[CountedNeed, ...]:
    """기능·대상·기간이 같으면 요구 하나, 등록된 계산은 하나, 등록되지 않은 합계·차이는 범위 밖 하나로 셉니다. 대상을 받지 않는 기능은 대상으로 나누지 않습니다.

    written은 대상마다 질문에 적힌 표현이고, asked는 줄마다 그 구절이 물은 것입니다.
    """
    result: list[CountedNeed] = []
    for row in rows:
        rule = registration.intents.get(row.intent)
        if rule is None or rule.action not in {"READ", "INVESTIGATE"}:
            result.append(CountedNeed(row, row.intent, row.subjects, ()))
            continue
        if rule.target_type is None:
            row = replace(row, subjects=())
        times = row.times if rule.period_required else ()
        if rule.action == "READ" and row.calculation is not None:
            if row.calculation.value in rule.operations:
                if _incomparable(row, times, [item for item in result if item.intent == row.intent and not item.operands],
                                 rule, written):
                    result.append(CountedNeed(row, OUT_OF_SCOPE, (), ()))
                    continue
                if _calculated(row, times, asked, result):
                    continue
            elif row.calculation != OperationKind.COMPARE and (len(row.subjects) > 1 or len(times) > 1):
                result.append(CountedNeed(row, OUT_OF_SCOPE, (), ()))
                continue
        if FOLLOWING in times:
            # 앞 조회와 그 결과로 정하는 뒤 조회를 한 항목에 적었으면 앞 조회의 기간은 아직 읽지 않은 것입니다.
            own = tuple(time for time in times if time != FOLLOWING)
            read = {time for item in result for time in item.times}
            unread = rule.action == "READ" and row.calculation is None and read.isdisjoint(own)
            times = (*own, FOLLOWING) if unread else (FOLLOWING,)
        for subjects in tuple((subject,) for subject in row.subjects) or ((),):
            for window in tuple((time,) for time in times) or ((),):
                _add(CountedNeed(row, row.intent, subjects, window), asked, rule, result)
    return _joined_refusals(result)


def _subject_types(targets: Iterable[Mention], context: ApprovedContext) -> dict[str, set[str | None]]:
    """이 언급들과 승인 문맥에 나온 대상마다 읽힌 유형입니다."""
    types: dict[str, set[str | None]] = {}
    for mention in targets:
        term = mention.payload
        assert isinstance(term, TargetTerm)
        if term.value is not None:
            types.setdefault(term.value, set()).add(term.target_type)
    for ref in context.refs:
        if ref.tag == RefTag.TARGET and ref.target is not None:
            types.setdefault(ref.target, set()).add(ref.target_type)
    return types


def _fitted(rows: tuple[ReadNeed, ...], text: TextAnalysis, context: ApprovedContext, registration: WorkflowRegistration
            ) -> tuple[ReadNeed, ...]:
    """고른 대상이 모두 그 기능이 받지 않는 유형이고 그 유형을 받는 기능이 등록되어 있으면 그 기능으로 바꿉니다.

    "OAK-N10 관련 서버 경고"에서 서버 오류를 고른 줄이 설비 로그가 됩니다. 이벤트 코드나 예외 이름은 대상이 아니라 찾을 값입니다.
    """
    targets = text.of_type(MentionType.TARGET)
    targets = tuple(mention for mention in targets if not called_otherwise(text.question, mention, targets))
    read = _subject_types(targets, context)
    sure = _subject_types((mention for mention in targets if not may_be_code(text.question, mention)), context)

    def fits(types: Mapping[str, set[str | None]], subject: str, wanted: str) -> bool:
        return any(fits_target_type(found, subject, wanted, registration) for found in types.get(subject, ()))

    def points(row: ReadNeed, wanted: str) -> bool:
        """"그 추적", "선택한 설비"처럼 이름 없이 이 기능의 대상을 가리켰는지 봅니다."""
        return any(term.value is None and fits_target_type(term.target_type, None, wanted, registration) for mention in targets
                   if (row.span is None or row.span.covers(mention.span)) and isinstance(term := mention.payload, TargetTerm))

    def opens(index: int, intent: str, subjects: tuple[str, ...]) -> bool:
        """"느린 요청 하나 골라서 구간별 시간"처럼 기간을 정해 찾는 앞 조회의 결과에서 하나를 여는 요구인지 봅니다."""
        return (registration.intents[intent].period_required and not registration.intents[rows[index].intent].period_required
                and any(before.intent == intent and set(subjects) <= set(before.subjects) for before in rows[:index]))

    result: list[ReadNeed] = []
    for index, row in enumerate(rows):
        rule = registration.intents.get(row.intent)
        if (rule is not None and rule.target_type is not None and not points(row, rule.target_type)
                and not any(fits(read, subject, rule.target_type) for subject in row.subjects)):
            named = tuple(subject for subject in row.subjects if not sure.get(subject, set()) <= {CODE_TYPE})
            found = {intent for kind, intent in rule.by_target.items() if named and all(fits(sure, subject, kind) for subject in named)}
            if len(found) == 1 and not opens(index, *found, named):
                row = replace(row, intent=found.pop(), subjects=named)
        result.append(row)
    return tuple(result)


def _without_search_words(rows: tuple[ReadNeed, ...], text: TextAnalysis, registration: WorkflowRegistration) -> tuple[ReadNeed, ...]:
    """"'connection refused'가 들어간 로그"의 따옴표 안처럼 찾을 낱말로 적은 이름을 대상에서 뺍니다. 빼고 나서 조회할 대상이 있을 때만 뺍니다."""
    result: list[ReadNeed] = []
    for row in rows:
        rule = registration.intents.get(row.intent)
        found = rule and rule.text_search and read_search(text.question, (), (), registration, rule)
        if rule is not None and found:
            words = [word for word in (*found.words, *found.without) if word.stated]
            places = _places(text)
            left = tuple(subject for subject in row.subjects if subject not in places or not all(
                any(word.start <= span.start and span.end <= word.end for word in words) for span in places[subject]))
            if rule.default_target is not None or left:
                row = replace(row, subjects=left)
        result.append(row)
    return tuple(result)


def _places(text: TextAnalysis) -> dict[str, tuple[Span, ...]]:
    """대상의 정식 값마다 질문에 적힌 자리입니다."""
    places: dict[str, tuple[Span, ...]] = {}
    for mention in text.of_type(MentionType.TARGET):
        if isinstance(term := mention.payload, TargetTerm) and term.value is not None:
            places[term.value] = (*places.get(term.value, ()), mention.span)
    return places


def _own_subjects(rows: tuple[ReadNeed, ...], types: Mapping[str, set[str | None]],
                  registration: WorkflowRegistration) -> tuple[ReadNeed, ...]:
    """한 질문에 유형이 다른 대상이 함께 있으면 요구마다 자기 기능의 유형만 남깁니다.

    맞는 대상이 없으면 기본 대상이 있는 기능은 대상을 비우고, 없는 기능은 확인을 요청하도록 하나를 남깁니다.
    """
    result: list[ReadNeed] = []
    for row in rows:
        rule = registration.intents.get(row.intent)
        if rule is not None and rule.target_type is not None:
            own = tuple(subject for subject in row.subjects if any(
                fits_target_type(found, subject, rule.target_type, registration) for found in types.get(subject, {rule.target_type})))
            row = replace(row, subjects=own if own or rule.default_target is not None else row.subjects[:1])
        result.append(row)
    return tuple(result)


def _written(text: TextAnalysis) -> dict[str, tuple[str, ...]]:
    names: dict[str, tuple[str, ...]] = {}
    for mention in text.of_type(MentionType.TARGET):
        term = mention.payload
        if isinstance(term, TargetTerm) and term.value is not None:
            names[term.value] = (*names.get(term.value, ()), mention.span.text(text.question))
    return names


def settle(text: TextAnalysis, context: ApprovedContext, rows: tuple[ReadNeed, ...], registration: WorkflowRegistration
           ) -> tuple[CountedNeed, ...]:
    reads = _reads(registration)
    located = _one_question(text.question, locate(text.question, rows), registration)
    read = _conditioned(_completed(_restored(located, registration, reads), reads), text, reads)
    kept = tuple(row for row in read if not _attached(row, read, registration, reads))
    # 위 규칙은 구절의 낱말이 모델이 고른 기능을 부르는지로 판단하므로, 기능은 그 뒤에 바꿉니다. 대상을 버리는 규칙과 항목·조건을 읽는 규칙보다는 앞입니다.
    kept = _fitted(_without_search_words(kept, text, registration), text, context, registration)
    kept, written = _own_subjects(kept, _subject_types(text.of_type(MentionType.TARGET), context), registration), _written(text)
    # 대상을 받지 않는 조회에 적힌 이름은 대상이 아니라 찾을 값입니다.
    targets = {subject for row in kept if (rule := registration.intents.get(row.intent)) is not None and rule.target_type is not None
               for subject in row.subjects}
    places = ((row.intent, row.span) for row in kept if row.span is not None and row.intent in reads)
    asked = asked_by_rows(places, (name for target in targets for name in (target, *written.get(target, ()))), text, registration)
    return count(kept, written, asked, registration)
