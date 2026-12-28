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
_UNITS = {"ms": (r"ms|밀리\s*초|milliseconds?", 1), "s": (r"초|sec(?:onds?)?|s", 1_000), "m": (r"분|min(?:utes?)?", 60_000),
          "h": (r"시간|hours?|hrs?|h", 3_600_000)}
ARROW = re.compile(r"(?<![<>=~-])(?:-{1,2}>|=>|~>|→|⇒)(?![=>])")  # "A에서 B로"와 같은 말입니다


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


def with_called(text: str, names: Iterable[str] = ()) -> str:
    """`unquoted`와 같고, 따옴표로 묶어 부른 이름도 남긴 글입니다. 화살표는 "에서"로 읽으며, 화살표가 든 이름(`names`)과 따옴표 안은 그대로 둡니다."""
    kept = [QUOTED.pattern, *(re.escape(name) for name in sorted(names, key=len, reverse=True) if ARROW.search(name))]
    text = re.sub(rf"(?:{'|'.join(kept)})|(?P<arrow>{ARROW.pattern})", lambda match: "에서 " if match["arrow"] else match.group(), text)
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
    before = _BEFORE if re.match("[0-9]", value) else r"(?<![A-Za-z0-9_])" if re.match("[A-Za-z]", value) else ""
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
            (("REMOVE", rules.remove), ("ADD", rules.create), ("ADD", rules.more), ("SET", rules.edit))) if (match := pattern.search(text, start))]
        return min(found)[2] if found else None

    after = {first(place.end()) for place in places(name, text)} - {None} if name else set()
    if after:
        return after
    return {action for action, pattern in (("REMOVE", rules.remove), ("ADD", rules.create), ("ADD", rules.more)) if pattern.search(text)} or (
        {"SET"} if rules.edit.search(text) else set())


def _shown(amount: float) -> str:
    return f"{amount:.6f}".rstrip("0").rstrip(".")


def _joined_times(text: str) -> tuple[list[tuple[str, tuple[str, ...], float]], str]:
    """`1분 30초`처럼 큰 단위부터 이어 붙여 말한 시간의 (글, 그 조각들, 밀리초)와, 그 시간을 뺀 나머지 글입니다."""
    part = rf"\d+(?:\.\d+)?\s*(?:{'|'.join(f'(?:{words})' for words, _ in _UNITS.values())})"
    found = []

    def taken(match):
        pieces = tuple(re.findall(part, match.group(), re.I))
        sized = [next((float(number[1]) * size, size) for words, size in _UNITS.values()
                      if (number := re.fullmatch(rf"(\d+(?:\.\d+)?)\s*(?:{words})", piece, re.I))) for piece in pieces]
        if any(left[1] <= right[1] for left, right in zip(sized, sized[1:])):
            return match.group()
        found.append((match.group(), pieces, sum(amount for amount, _ in sized)))
        return " 〃 "

    rest = re.sub(rf"{_BEFORE}{part}(?:\s*{part})+(?![A-Za-z0-9])", taken, text, flags=re.I)
    return found, rest


def joined_time(value: str, text: str) -> tuple[str, float] | None:
    """값이 이어 붙여 말한 시간이거나 그 조각이면 (질문에 적힌 글, 밀리초)입니다. 같은 값을 따로도 말했으면 그 값이므로 None입니다."""
    same = "".join(value.split()).casefold()
    found, rest = _joined_times(text)
    for said, pieces, total in found:
        if same == "".join(said.split()).casefold():
            return said, total
    number = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([A-Za-z가-힣]*)", value.replace(",", "").strip())
    if number is None or spoken(value, rest) is not None or _in_unit(value, rest, None) is not None:
        return None
    for said, pieces, total in found:
        whole = {_shown(total / size) for words, size in _UNITS.values() if not number[2] or re.fullmatch(words, number[2], re.I)}
        if _shown(float(number[1])) in whole or any(same in {"".join(piece.split()).casefold(), re.match(r"[\d.]+", piece)[0]} for piece in pieces):
            return said, total
    return None


def _in_unit(value: str, text: str, unit: str | None) -> tuple[str, str] | None:
    number = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[A-Za-z가-힣]*", value.replace(",", "").strip())
    if number is None:
        return None
    wanted = float(number[1])
    for reading in _readings(text):
        for said, (words, size) in _UNITS.items():
            if said == "h" and unit is None:
                continue
            for match in re.finditer(rf"{_BEFORE}(\d+(?:\.\d+)?)\s*(?:{words})(?![A-Za-z])", reading, re.I):
                amount = float(match[1])
                turned = amount * size / _UNITS[unit or said][1]
                if wanted in {amount, turned}:
                    return (match[1] if unit in {None, said} else _shown(turned)), match.group()
    return None


def in_unit(value: str, text: str, unit: str | None) -> tuple[str, str] | None:
    """`7초`나 `1분 30초`처럼 단위를 붙여 말한 수를 칸의 단위로 바꾼 값과, 질문에 적힌 글입니다. 단위를 붙여 말하지 않았으면 None입니다."""
    if (joined := joined_time(value, text)) is not None:
        return (_shown(joined[1] / _UNITS[unit][1]), joined[0]) if unit else None
    return _in_unit(value, text, unit)


def unit_in(text: str, *, told: bool = False) -> str | None:
    """`초로요`, `ms 단위입니다`처럼 수 없이 말한 시간 단위입니다. 여럿이면 None입니다. `told`이면 묻지 않은 글이므로 "초 단위"나 "초로 읽는"처럼 분명한 말만 봅니다."""
    after = r"단위|기준|(?:으로|로)\s*(?:올라|쓰|쓴|써|씁|읽|들어|받|보내|저장|관리|계산|재|적)" if told else r"단위|기준|으로|로|이?나|또는|혹은|이?요|이?에요|예요|입니다|$|[.,!]"
    found = [unit for unit, (words, _) in _UNITS.items()
             if re.search(rf"(?<![A-Za-z가-힣\d])(?<!\d )(?:{words})(?=\s*(?:{after}))", text, re.I)]
    return found[0] if len(found) == 1 else None


def counted(value: str) -> str:
    """`3회`, `80%`처럼 세는 말만 붙은 수에서 수만 남긴 값입니다."""
    found = re.fullmatch(r"(-?\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:회|번|개|건|장|매|대|명|도|단계|℃|°C?|%|퍼센트|프로)", value.strip(), re.I)
    return found[1] if found else value


# ---------------------------------------------------------------- 되물은 것에 한 답과, 여럿을 함께 부른 말

# 행을 하나씩 부르지 않고 모두를 부른 말입니다.
EVERY = re.compile(r"전부|모두|모든|전체|싹|일괄|나머지|죄다|몽땅|(?:둘|셋|넷|다섯|여섯|일곱|여덟|\d+\s*개)\s*(?:다(?![가-힣])|다요|모두|전부)"
                   r"|(?<![가-힣])다(?=요|\s*(?:꺼|끄|켜|지우|지워|바꾸|바꿔|빼|없애|삭제|변경|수정|비우|비워|맞춰|맞추|해\s*(?:줘|주)))")
_YES = re.compile(r"\s*(?:(?:응|네|넵|넹|네네|예|어|ㅇㅇ|ㅇㅋ|ok|okay|yes|오케이|그래요?|좋아요?|좋습니다)(?![가-힣A-Za-z])|맞(?:아|습니다|음|는\s*(?:것|거)|네)|그거(?:요|예요|에요|입니다|\s*맞)|그렇(?:습니다|게))", re.I)
_NO = re.compile(r"^\s*(?:아니|아뇨|아닙)|말고|아니에요|아닙니다|틀렸|틀리|잘못")
# 짐작을 보이고 확인받는 글입니다.
_GUESS = re.compile(r"(?:[을를]\s*말씀하신)?\s*(?:것이\s*맞는지\s*알려|것인지\s*확인해)\s*주세요")


def says_yes(text: str) -> bool:
    """되물은 짐작이 맞다고 한 답인지입니다."""
    return _YES.match(text) is not None and _NO.search(text) is None


def says_no(text: str) -> bool:
    return _NO.search(text) is not None


def guesses(reply: str) -> list[str]:
    """되물은 글에서 짐작을 보인 문장들입니다. "맞는지 알려 주세요"는 빼고 짐작만 남깁니다."""
    return [sentence[:found.start()].lstrip("- ") for sentence in re.split(r"(?<=[.?])\s+|\n", reply) if (found := _GUESS.search(sentence))]


# ---------------------------------------------------------------- 띄어 쓰거나 기호를 뺀 이름

def bare(name: str) -> str:
    """대소문자, 빈칸, `_`와 `-`를 무시한 이름입니다."""
    return re.sub(r"[\s_\-]", "", name).casefold()


def _loosely(name: str) -> re.Pattern | None:
    """`MES_TRACK_OUT`을 `mes track out`으로 적은 것도 찾는 글자입니다. 이어진 숫자는 띄어 쓴 것으로 보지 않습니다."""
    if not re.fullmatch(r"[A-Za-z0-9]+(?:[ _\-]+[A-Za-z0-9]+)*", name):
        return None
    made = ""
    for match in re.finditer(r"([ _\-]*)([A-Za-z0-9])", name):
        joined = made[-1:].isdigit() and match[2].isdigit() and not match[1]
        made += ("" if not made or joined else r"[ _\-]{0,2}") + match[2]
    return re.compile(rf"(?<![A-Za-z0-9_]){made}(?![A-Za-z0-9_])", re.I)


def respelled(text: str, name: str, others: Iterable[str]) -> str:
    """띄어 쓰거나 기호를 빼고 부른 `name`을 모델의 표기로 바꾼 글입니다. 더 긴 이름(`others`)의 일부는 그대로 둡니다."""
    pattern = _loosely(name)
    if pattern is None:
        return text
    longer = [found for other in others if bare(name) in bare(other) and bare(other) != bare(name) and (wide := _loosely(other)) for found in wide.finditer(text)]
    return pattern.sub(lambda match: match.group() if any(found.start() <= match.start() and match.end() <= found.end() for found in longer) else name, text)


# ---------------------------------------------------------------- 범위로 부른 이름

_TO = r"\s*(?:번)?\s*(?:부터|에서|~|∼|〜|～|–)\s*"
_RANGES = tuple(re.compile(pattern + r"(?:\s*번?\s*까지)?", re.I) for pattern in (
    rf"(?<![A-Za-z0-9_.\-])(?P<head>[A-Za-z][A-Za-z_\-]*?(?:\d+[A-Za-z_\-]+)*?)(?P<first>\d+)(?P<tail>[A-Za-z_][A-Za-z_]*)?{_TO}(?P=head)(?P<last>\d+)(?(tail)(?P=tail))(?![A-Za-z0-9_])",
    r"(?<![A-Za-z0-9_.\-])(?P<head>[A-Za-z][A-Za-z_\-]*?(?:\d+[A-Za-z_\-]+)*?)(?P<first>\d+)\s*[~∼〜～–-]\s*(?P<last>\d+)(?P<tail>_[A-Za-z_]+)(?![A-Za-z0-9_])",
    rf"(?<![A-Za-z0-9_.\-])(?P<head>[A-Za-z][A-Za-z_\-]*?(?:\d+[A-Za-z_\-]+)*?)(?P<first>\d+)(?P<tail>[A-Za-z_]+)?{_TO}(?P<last>\d+)(?![A-Za-z0-9_.])",
    rf"(?<![A-Za-z0-9_.\-])(?P<head>)(?P<first>\d{{2,}}){_TO}(?P<last>\d{{2,}})(?P<tail>)(?![A-Za-z0-9_.])"))


def ranged(text: str, held: Iterable[str]) -> tuple[str, list[list[str]]]:
    """`SV_054_LIMIT부터 SV_057_LIMIT까지`나 `6001~6003`을 그 사이의 이름을 모두 부른 글로 바꾸고, 범위마다 그 이름들을 돌려줍니다.

    사이의 이름은 모델에 있는 것(`held`)만이고, 하나도 없으면 새로 만들 이름이므로 모두입니다. 양 끝이 모델에 없는 수의 범위는 값이므로 그대로 둡니다.
    """
    known, found = {name.casefold(): name for name in held}, []

    def named(match):
        head, tail, first, last = match["head"], match["tail"] or "", match["first"], match["last"]
        low, high = int(first), int(last)
        if low >= high or high - low > 200:
            return match.group()
        names = [f"{head}{number:0{len(first)}}{tail}" for number in range(low, high + 1)]
        inside_model = [known[name.casefold()] for name in names if name.casefold() in known]
        if not head and not (names[0] in known and names[-1] in known):
            return match.group()
        found.append(inside_model or names)
        return ", ".join(found[-1])

    for pattern in _RANGES:
        text = pattern.sub(named, text)
    return text, found


def likeness(left: str, right: str) -> float:
    from difflib import SequenceMatcher

    return SequenceMatcher(None, left.casefold(), right.casefold()).ratio()


def named(name: str, closed: str, opened: str) -> str:
    """이름 뒤의 조사입니다. 영문과 숫자는 읽는 소리의 받침을 따릅니다."""
    last = name[-1:]
    batchim = (ord(last) - 0xAC00) % 28 != 0 if "가" <= last <= "힣" else last.upper() in "013678LMNR"
    return name + (closed if batchim else opened)


def near(name: str, names: Iterable[str]) -> list[str]:
    """이름이 가까운 순서로 세 개까지입니다."""
    scored = sorted(((likeness(name, other), other) for other in dict.fromkeys(names)), key=lambda item: (-item[0], item[1]))
    return [other for score, other in scored[:3] if score >= 0.5]
