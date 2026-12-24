"""본인 것만 읽는 조회에서 질문이 누구의 것을 물었는지 읽습니다. 사람과 자료를 부르는 말은 등록에서 받습니다."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class OwnOnly:
    """로그인한 본인의 것만 돌려주는 조회의 등록입니다."""

    own: tuple[str, ...]  # 본인을 부르는 말
    others: tuple[str, ...]  # 다른 사람을 부르는 말
    maybe_others: tuple[str, ...]  # 다른 사람일 수도 있는 말
    things: tuple[str, ...]  # 이 조회가 읽는 것을 부르는 말
    notice: str  # 다른 사람의 것은 조회하지 못한다는 안내


@dataclass(frozen=True)
class Asked:
    own: bool
    others: bool
    names: frozenset[str]  # 사람을 부른 말에 든 이름
    compared: bool


@dataclass(frozen=True)
class _Person:
    start: int
    end: int
    own: bool
    sure: bool


_JOSA = r"(?:에게서|에게는|에게도|에게|한테는|한테도|한테|께서|께|에서|에는|에도|에|의|은|는|이|가|을|를|도|만|게)"
_GAP = r"[\s,]*"
_HELD = r"(?:갖|가지|가진|가졌|있|없|보유|부여(?:된|돼|되|됐|받)|할당(?:된|돼|되|됐|받)|들어\s*있|포함)"
_NAME = r"[A-Za-z](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?"
# 사람과 자료 사이에 올 수 있는 말입니다. "박 담당자의 TC 권한", "user01 계정에 EQP_READ 권한", "동료가 지금 가진 권한"입니다.
_BETWEEN = (rf"(?:(?:계정|사용자|아이디|님|씨|현재|지금|실제로?|모든|전체|활성|어떤|무슨|가진|(?:갖고|가지고)\s*있는|보유(?:한|\s*중인)|부여(?:된|받은)|할당(?:된|받은)|등록된|있는"
            rf"|로그인한|접속한|사용하는|쓰는|(?>{_NAME})){_JOSA}?(?:\s*(?:과|와|이나|나|,)(?=\s))?{_GAP})*?")
# 자료를 읽어 달라는 말이 아니라 그 자료로 하는 다른 일이거나, 빼 달라는 말입니다.
_NOT_READ = (r"(?!\s*(?:을|를|이|가|은|는)?\s*(?:신청|요청|승인|회수|때문|관련|설정|관리|정책|문제|주|준|줬|말고|빼고|아니|아닌|대신|제외|(?:으로|로)(?![가-힣])))")
_THEN = r"(?:\s*(?:뭐|무엇|어떤|무슨|몇|지금|현재|실제로|이미|아직|모두|다|둘\s*다|개|같이|함께)(?>\S*))*\s*"
_ALSO = re.compile(r"\s*(?:들)?(?:은|는|도)요?\s*(?:\?|$|어때|어떤|어떻|확인|보여|알려|볼\s*수|조회)|\s*(?:들)?(?:의)?\s*(?:것|거|껏)(?![가-힣]*\s*(?:말고|빼고|아니))")
_COMPARE = r"비교|같은지|같은가|같나|같아|같습|똑같|동일|일치|겹치|차이|다른지|다른가|다르"
_COMPARED = re.compile(_COMPARE)
_WITH = re.compile(rf"들?(?:의)?\s*(?:계정|것|거)?(?:과|와|이랑|랑|하고|보다)\s*(?:\S+\s+)?(?:{_COMPARE})")
_AND = re.compile(r"들?(?:의)?\s*(?:(?:계정|것|거)\s*)?(?:과|와|이랑|랑|하고|및|이나|,|·|/)\s*(?:\S+인\s+)?")
_REPORTED = re.compile(r"[^.?!]*?(?:다던데|다는데|다고|다며|대요|라던데)")
_ASIDE = re.compile(r"(?![^.?!]*?(?:궁금|알고\s*싶|보고\s*싶|확인|조회|비교|필요)[^.?!]*?(?:는데|은데|니까))[^.?!]*?(?:는데|은데|니까|때문에)")
_BOUNDARY = re.compile(r"(?:서|데|고|지만|니까|으니|전에|후에|거든요?|요)[\s,]|[,?!]|\.(?!\w)")
_SENTENCE = re.compile(r"(?:[^.?!\n]|\.(?=\w))+")


def asked_whose(text: str, rule: OwnOnly) -> Asked:
    """본인의 것과 다른 사람의 것 가운데 무엇을 물었는지입니다. 어느 쪽인지 확실하지 않으면 둘 다 물은 것으로 봅니다."""
    thing = f"(?:{'|'.join(rule.things)})"
    # "김 대리의 권한", "김 대리한테 EQP_READ가 있나요"처럼 그 사람의 것을 부른 자리입니다. "팀장님이 권한을 주셨는데"는 아닙니다.
    of = re.compile(rf"들?(?:의)?\s*{_BETWEEN}{thing}{_NOT_READ}")
    holds = re.compile(rf"들?\s*{_JOSA}?\s*(?:{_BETWEEN}(?:{thing}{_JOSA}?)?{_THEN}(?:{_HELD}|뭐|무엇|몇)|{_BETWEEN}{_HELD}\S*\s*{_BETWEEN}{thing}){_NOT_READ}")
    people = _people(text, rule)
    asked: dict[_Person, int] = {}
    for index in reversed(range(len(people))):
        person, following = people[index], people[index + 1] if index + 1 < len(people) else None
        limit = following.start if following else len(text)
        match = next((found for pattern in (of, holds) if (found := pattern.match(text, person.end)) and found.end() <= limit), None)
        joined = _AND.match(text, person.end)
        if match or (match := _ALSO.match(text, person.end) or _WITH.match(text, person.end)):
            asked[person] = match.end()
        elif joined and (other := next((other for other in asked if other.start == joined.end()), None)):
            asked[person] = asked[other]
    own = [person for person in asked if person.own]
    others = [person for person in asked if not person.own and not (
        own and (_REPORTED.match(text, asked[person]) or (aside := _ASIDE.match(text, asked[person])) and any(item.start >= aside.end() for item in own)))]
    named = frozenset(name for person in people if not person.own for name in re.findall(_NAME, text[person.start:person.end]))
    unclear = not asked and not any(person.own for person in people) and any(
        person.sure and re.search(thing, _BOUNDARY.split(text[person.end:], maxsplit=1)[0]) for person in people)
    # 다른 사람의 것이라고 분명히 말한 문장뿐일 때만 본인의 것을 묻지 않은 것으로 봅니다.
    certain = bool(others) and all(person.sure and _said_whole(text, person, of, holds) for person in others)
    unsaid = any(re.search(thing, sentence[0]) and not any(sentence.start() <= person.start < sentence.end() for person in people)
                 for sentence in _SENTENCE.finditer(text))
    return Asked(bool(own) or not certain or unsaid, bool(others) or unclear, named, _COMPARED.search(text) is not None)


def _said_whole(text: str, person: _Person, *patterns: re.Pattern[str]) -> bool:
    return any(pattern.match(text, person.end) for pattern in patterns) or _AND.match(text, person.end) is not None


def _people(text: str, rule: OwnOnly) -> list[_Person]:
    """질문에 나온 사람입니다. "제 동료", "우리 팀 김 대리"처럼 다른 사람을 꾸미는 말은 그 사람에 합칩니다."""
    found: list[_Person] = []
    for patterns, own, sure in ((rule.others, False, True), (rule.maybe_others, False, False), (rule.own, True, True)):
        for match in (match for pattern in patterns for match in re.finditer(pattern, text)):
            if not any(match.start() < other.end and other.start < match.end() for other in found):
                found.append(_Person(match.start(), match.end(), own, sure))
    found.sort(key=lambda person: person.start)
    people: list[_Person] = []
    for person in found:
        if people and not person.own and text[people[-1].end:person.start].isspace():
            person = _Person(people.pop().start, person.end, False, person.sure)
        people.append(person)
    return people
