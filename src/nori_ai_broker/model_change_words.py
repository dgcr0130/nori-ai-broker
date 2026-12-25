"""모델 변경 요청에서 이름, 값과 동작을 글자로 찾습니다."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from .registration import ModelChangeRules

SECRET_VALUES = ("[비공개]", "[마스킹]")
NUMBERED = ("variableides", "reportides", "eventides")  # 번호로 부르는 종류

NAME = r"[A-Za-z0-9]+(?:[_.\-][A-Za-z0-9]+)*"
NAMES = re.compile(rf"(?<![A-Za-z0-9_]){NAME}(?![A-Za-z0-9_])")
QUOTED = re.compile(r"‘([^’\n]*)’|“([^”\n]*)”|\"([^\"\n]*)\"|(?<![A-Za-z0-9_])'([^'\n]*)'|「([^」\n]*)」|『([^』\n]*)』|`([^`\n]*)`")
# 따옴표로 묶은 글이 부른 이름이 아니라 넣을 값인 말입니다.
_AS_VALUE = re.compile(r"\s*(?:으로|로|이?라고)(?![가-힣])")
_VALUE_OF = re.compile(r"(?:설명|값|본문|내용)(?:은|는|을|를|에|:|=)?\s*$")
# 소수의 점과 자릿수 쉼표는 수의 일부이고, 문장 끝의 마침표는 아닙니다.
_BEFORE, _AFTER = r"(?<![A-Za-z0-9_])(?<!\d[.,])", r"(?![A-Za-z0-9_])(?!\.\d)"
_SCALES = {"백": 100, "천": 1_000, "만": 10_000}
_UNITS = {"ms": (r"ms|밀리\s*초|milliseconds?", 1), "s": (r"초|sec(?:onds?)?|s", 1_000), "m": (r"분|min(?:utes?)?", 60_000)}


def inside(match: re.Match) -> str:
    """따옴표 안의 글입니다."""
    return next(group for group in match.groups() if group is not None).strip()


def unquoted(text: str) -> str:
    """따옴표 안의 이름은 이름으로 남기고, 그 밖의 글은 뜻을 읽지 않게 가립니다."""
    return QUOTED.sub(lambda match: f" {inside(match)} " if NAMES.fullmatch(inside(match)) else " 〃 ", text)


def _called(match: re.Match) -> bool:
    """`'EVT=DOOR'`처럼 기호나 공백이 든 이름을 따옴표로 묶어 부른 것인지입니다. 우리말 글, 쉼표로 이은 목록과 값으로 말한 글은 아닙니다."""
    said = inside(match)
    return (re.search("[A-Za-z0-9]", said) is not None and re.search("[가-힣,]", said) is None and not NAMES.fullmatch(said)
            and not _AS_VALUE.match(match.string, match.end()) and not _VALUE_OF.search(match.string[:match.start()]))


def with_called(text: str) -> str:
    """`unquoted`와 같고, 따옴표로 묶어 부른 이름도 남긴 글입니다."""
    return QUOTED.sub(lambda match: f" {inside(match)} " if NAMES.fullmatch(inside(match)) or _called(match) else " 〃 ", text)


def _kind_words(rules: ModelChangeRules) -> str:
    return "|".join(f"(?:{pattern.pattern})" for pattern in (rules.message, *(kind.pattern for kind in rules.kinds.values() if not kind.message)))


def beside_kind(text: str, rules: ModelChangeRules) -> set[str]:
    """종류를 부른 말에 붙어 있어 이름인 것이 분명한 영문입니다."""
    words = _kind_words(rules)
    return {name for pattern in (rf"({NAME})\s*(?:이?라는\s*)?(?:{words})", rf"(?:{words})\s*({NAME})")
            for match in re.finditer(rf"(?<![A-Za-z0-9_]){pattern}", text, re.I) for name in [match[1]] if re.search("[A-Za-z]", name)}


@dataclass(frozen=True)
class Before:
    """종류를 부른 말 앞의 이름과, 그 말 뒤에 따로 부른 바꿀 행입니다."""

    name: str
    row: str | None  # 따로 부른 행이 없으면 None이고, `name`이 바꿀 행일 수 있습니다
    numbered: bool = False  # 번호로 부른 행인지
    clear: bool = True  # `row`가 바꿀 행인 것이 분명한지. 아니면 어느 쪽이 모델인지 되묻습니다


# "ZZ_01 파라미터 손보려고요. WAIT_A는 12로"처럼 무엇을 할지만 꺼낸 말입니다. 값을 말했거나 지우고 더하라고 했으면 그 이름이 바꿀 행입니다.
_INTENT = (r"\s*(?:을|를)?\s*(?:(?:좀|하나|몇\s*개|조금)\s*)*(?:손보|손봐|손\s*좀|고치|고쳐|바꾸|바꿔|바꿀|수정|변경|정리|조정|편집)[^.,!?\n0-9A-Za-z]{0,24}(?<!고)[.,!?:\n]\s*")
_INNER = r"조건|필터|필드|액션|연결|항목|본문|템플릿|설명"


def before_kind(text: str, rules: ModelChangeRules) -> list[Before]:
    """종류를 부른 말 바로 앞의 이름들입니다. 바꿀 행을 뒤에 따로 불렀으면 앞의 이름은 모델이나 설비입니다."""
    words, names, found = _kind_words(rules), names_in(text, rules), []
    owners = "|".join(kind.owner for kind in rules.kinds.values() if kind.owner)
    columns = {column.casefold() for kind in rules.kinds.values() for column in kind.columns}
    # 뒤의 이름이 바꿀 행이 아니라 견주는 것, 새 값, 조건이나 다른 것의 이름, 모델인 말입니다.
    other = re.compile(rf"\s*(?:(?:으로|로)(?![가-힣])|(?:이|가)(?=\s)|(?:와|과|랑|이랑|하고)\s*(?:\S+\s+)?(?:같|똑|동일|맞[추춰])|처럼|같이|만큼|보다|대신|말고|빼고|제외|다음|뒤|앞"
                       rf"|(?:을|를)?\s*(?:복사|복제|참고|본[떠뜨따]|기반|바탕|베이스)|값\s*(?:으로|로|이랑|과)(?![가-힣])"
                       rf"|(?:을|를)?\s*(?:실행|돌[게리려]|쓰|사용|호출|부르)|조건|필터|필드|연결|항목|본문|(?:액션|템플릿|설명)\s*(?:으로|로)|{owners}|{words}|설비|장비|모델|model(?![A-Za-z]))", re.I)
    for match in re.finditer(rf"(?<![A-Za-z0-9_])({NAME})\s*(?:이?라는\s*)?((?:{words})(?:\s*(?:ID(?![A-Za-z])|항목|{words}))*)", text, re.I):
        name = match[1]
        if name not in names:
            continue
        said = [node for node in rules.kinds if re.search(rules.kinds[node].pattern, match[2])]
        numbered, holds = any(node in NUMBERED for node in said), not {"workflow", "mdf", "plc-group"}.isdisjoint(said)
        inner = rules.kinds["plc-register"].pattern.pattern if "plc-group" in said else _INNER
        gap = r"\s*(?:(?:중에서|중에|중|가운데서?)\s*|에서\s*)?[:\-\s]*" if not holds else r"\s*(?:(?:중에서|중에|중|가운데서?)\s*)?[:\-\s]*"
        row, clear = None, True
        ahead = re.search(rf"(?<![A-Za-z0-9_])({NAME})\s*(?:에서|의|에)?\s*$", text[:match.start()])
        led = ahead is not None and ahead[1] in names  # "ZZ_01 bathTemp 레지스터 scale 0.1로"는 앞의 앞 이름이 모델이고 바로 앞 이름이 바꿀 행입니다
        for start, spoken_of in () if led else ((gap, True), (_INTENT, False)):
            after = re.compile(start + (r"(\d+)(?![A-Za-z0-9_]|\.\d)" if numbered else rf"({NAME})(?![A-Za-z0-9_])")).match(text, match.end())
            if after is None or not numbered and (after[1] not in names or after[1].casefold() in columns) or after[1] == name:
                continue
            tail = text[after.end():]
            if other.match(tail) and not (numbered and re.match(r"\s*(?:을|를)?\s*(?:쓰|사용)", tail)) or not spoken_of and re.match(r"\s*도(?![가-힣])", tail):
                continue
            clause = re.split(r"[.\n]", tail)[0]
            if not numbered and (at := re.match(r"\s*(?:에다가|에다|에|쪽에|쪽)(?![가-힣])\s*(?:(?:좀|새로|하나|바로|지금)\s*)*", tail)):
                if rules.edit.match(tail, at.end()):
                    continue  # "TRAY_IN 메시지 ZZ_01에 추가해 줘"의 ZZ_01은 모델입니다
                clear = holds and re.search(inner, clause, re.I) is not None
            elif "plc-group" in said and re.search(inner, clause, re.I):
                clear = False  # "BATH_STATUS 그룹 bathTemp 온도 레지스터"의 앞 이름은 그룹입니다
            row = after[1]
            break
        found.append(Before(name, row, numbered, clear))
    return found


def names_in(text: str, rules: ModelChangeRules) -> tuple[str, ...]:
    """요청이 부른 이름입니다. 숫자만 있는 값과 종류를 부르는 낱말은 이름이 아닙니다."""
    called = [inside(match) for match in QUOTED.finditer(text) if _called(match)]
    # 따옴표로 묶어 부른 이름은 통째로 하나이므로 자리만 남기고 다른 이름을 찾습니다.
    text = unquoted(QUOTED.sub(lambda match: " ☞ " if _called(match) else match.group(), text))
    beside = beside_kind(text, rules)

    def named(word):
        if word.casefold() in rules.words or not re.search("[A-Za-z]", word) or re.fullmatch(r"\d+(?:\.\d+)?(?:ms|s|sec)", word, re.I):
            return False
        return (word in beside or re.search(r"[_.\-0-9]", word) is not None or re.search("[a-z][A-Z]", word) is not None
                or len(word) >= 4 and word.isupper())

    left = iter(called)
    return tuple(dict.fromkeys(next(left) if match.group() == "☞" else match.group() for match in re.finditer(rf"☞|{NAMES.pattern}", text)
                               if match.group() == "☞" or named(match.group())))


def without_names(text: str, names: Iterable[str]) -> str:
    """이름을 가린 글입니다. `GAS_FLOW`의 FLOW를 종류로 읽지 않습니다."""
    names = sorted(names, key=len, reverse=True)
    return re.sub(r"(?<![A-Za-z0-9_])(?:" + "|".join(map(re.escape, names)) + r")(?![A-Za-z0-9_])", "◇", text) if names else text


def _readings(text: str) -> Iterator[str]:
    """질문의 글과, 수를 풀어 쓴 글입니다. `7,000`과 `5천`은 7000과 5000입니다."""
    yield text
    plain = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    yield plain
    yield re.sub(r"(?<![\d.])(\d+)\s*([백천만])(?=[\s으로에초번이을를개]|$)", lambda match: str(int(match[1]) * _SCALES[match[2]]), plain)


def _pattern(value: str) -> str:
    before = _BEFORE if re.match("[A-Za-z0-9]", value) else ""
    after = _AFTER if re.search("[A-Za-z0-9]$", value) else ""
    return before + re.escape(" ".join(value.split())).replace(r"\ ", r"\s+") + after


def spoken(value: str, text: str) -> str | None:
    """질문에 글자 그대로 있는 값입니다. 대소문자만 다르면 질문의 표기입니다."""
    if not value.strip():
        return None
    for reading in _readings(text):
        found = re.search(_pattern(value), reading) or re.search(_pattern(value), reading, re.I)
        if found:
            return " ".join(found.group().split())
    return None


def spoken_block(value: str, text: str) -> str | None:
    """여러 줄의 본문입니다. 줄바꿈과 띄어쓰기는 모델이 아니라 질문에 적힌 것을 씁니다."""
    if not value.strip():
        return None
    found = re.search(_pattern(value), text)
    return "\n".join(line.rstrip() for line in found.group().splitlines()) if found else None


def places(name: str, text: str) -> list[re.Match]:
    return list(re.finditer(_pattern(name), text, re.I))


def actions_of(name: str | None, text: str, rules: ModelChangeRules) -> set[str]:
    """이름 뒤에 처음 나오는 동작입니다. 이름 뒤에 동작이 없으면 글 전체의 동작입니다."""
    def first(start):
        found = [(match.start(), order, action) for order, (action, pattern) in enumerate(
            (("REMOVE", rules.remove), ("ADD", rules.create), ("SET", rules.edit))) if (match := pattern.search(text, start))]
        return min(found)[2] if found else None

    after = {first(place.end()) for place in places(name, text)} - {None} if name else set()
    if after:
        return after
    return {action for action, pattern in (("REMOVE", rules.remove), ("ADD", rules.create)) if pattern.search(text)} or (
        {"SET"} if rules.edit.search(text) else set())


def relative(value: str, text: str) -> bool:
    """`5만큼 올려`, `2배로`처럼 지금 값에서 얼마나 바꿀지를 말한 수인지입니다."""
    unit = r"\s*(?:초|분|ms|밀리\s*초|번|회|개|도)?\s*"
    after = rf"(?:만큼|씩|배(?![가-힣]*터리)|%|퍼센트|프로(?![가-힣])|(?:정도\s*|더\s*)*(?:늘|줄|올|내리|내려|낮|높|더해|더하|빼))"
    return any(re.search(rf"{_BEFORE}{re.escape(value)}{unit}{after}", reading) for reading in _readings(text))


def in_unit(value: str, text: str, unit: str | None) -> str | None:
    """`7초`처럼 단위를 붙여 말한 수를 칸의 단위로 바꾼 값입니다. 단위를 붙여 말하지 않았으면 None입니다."""
    number = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[A-Za-z가-힣]*", value.replace(",", "").strip())
    if number is None:
        return None
    wanted = float(number[1])
    for reading in _readings(text):
        for said, (words, size) in _UNITS.items():
            for match in re.finditer(rf"{_BEFORE}(\d+(?:\.\d+)?)\s*(?:{words})(?![A-Za-z])", reading, re.I):
                amount = float(match[1])
                turned = amount * size / _UNITS[unit or said][1]
                if wanted in {amount, turned}:
                    return match[1] if unit in {None, said} else f"{turned:.6f}".rstrip("0").rstrip(".")
    return None


def named(name: str, closed: str, opened: str) -> str:
    """이름 뒤의 조사입니다. 영문과 숫자는 읽는 소리의 받침을 따릅니다."""
    last = name[-1:]
    batchim = (ord(last) - 0xAC00) % 28 != 0 if "가" <= last <= "힣" else last.upper() in "013678LMNR"
    return name + (closed if batchim else opened)


def near(name: str, names: Iterable[str]) -> list[str]:
    """이름이 가까운 순서로 세 개까지입니다."""
    from difflib import SequenceMatcher

    scored = sorted(((SequenceMatcher(None, name.casefold(), other.casefold()).ratio(), other) for other in dict.fromkeys(names)), key=lambda item: (-item[0], item[1]))
    return [other for score, other in scored[:3] if score >= 0.5]
