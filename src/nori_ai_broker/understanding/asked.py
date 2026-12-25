"""모델이 나눠 적은 줄마다 그 구절이 물은 항목과 조건을 읽고, 같은 조회를 다시 적은 줄을 합쳐도 뜻이 섞이지 않는지 봅니다."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from ..answer_check import _LEFT_OUT, _LONGEST, _SHORTEST, asked_names, asked_values, question_words
from ..registration import IntentRule, OutputRule, WorkflowRegistration
from .mentions import called_as
from .operations import usable_mentions
from .slot_period import _THRESHOLD, resolve_selectors
from .slot_refs import resolve_outputs
from .types import (
    Clause, ClauseMood, ConditionTerm, Draft, IntentTerm, Mention, Origin, OutputState, OutputTerm, Selector, Span, TextAnalysis, ValueEdge,
    ValueTerm,
)

# "마지막 통신 시각을 알려 주고, 그때 메시지 이름도"처럼 앞에서 고른 그 행을 가리키는 말입니다. "그중"과 "그 구간"은 아닙니다.
_SAME_ROW = re.compile(r"(?<![가-힣])(?:그때|(?:그|해당|이)\s*(?:시각|시점|순간|통신|메시지|기록|항목|건|이벤트))(?![가-힣]*\s*(?:부터|까지|이후|이전))")

# "FOUP인지 카세트인지", "실패했나요", "다 연결돼 있어?", "정상으로 끝났습니까"는 값이 무엇인지 묻는 말이지 그 값인 행만 달라는 말이 아닙니다.
_WHICH = re.compile(r"(?<=[돼어겨여])\s*있(?:어|나(?![가-힣])|니|습니까|는지)|\s*(?:상태)?(?:이|가)?(?:인지|이냐|냐(?![가-힣])|(?:(?:으로|로)\s+)?(?:[가-힣]{0,2}(?:났|됐|되었|했|하였))(?:습니까|나(?![가-힣]*\s*(?:설비|건|것))|는지))")
_EITHER = re.compile(r"[^\s/]+(?:\s*/\s*[^\s/]+?)+(?=(?:으로|로|\s*여부|인지|별|\s*구분)(?:[^가-힣]|$))")
# "오류만", "오류 수준 로그"처럼 값으로 부른 말입니다. "오류 수준별로"나 "오류 수준이 뭐야"의 "오류 수준"은 칸의 이름입니다.
_AS_VALUE = re.compile(r"\s*(?:(?:수준|레벨|등급|단계)(?:인|의|만)?\s*(?:오류|에러|로그|기록|건(?!수)|것|거|만)|만(?![가-힣])|만\s*(?:은|을|이)|인(?![가-힣])|뿐)")
_CAUSE = r"(?!\s*(?:이유|원인|까닭|문제|때))"
_THING = re.compile(r"(?<=[된한른린긴힌는인])(?=(?:거|것|건|게|애)(?:들|만|이|은|는|를|도)?(?:[^가-힣]|$))")
# 값 뒤에 붙어도 그 값을 부른 말입니다. "정지율"이나 "대기실"처럼 다른 낱말이 되면 아닙니다.
_VALUE_END = re.compile(r"$|[^가-힣]|(?:으로|로|은|는|이|가|을|를|과|와|의|에|도|만|이나|나|하고|이랑|랑|하[는여던고며거지]|한|할|된|될|했|됐|되|돼|인(?:지|데|가|거|게|건|것)?(?![가-힣])|이?라[는고]|이?[고며거]|상태|중(?=[인이]|[^가-힣]|$)|측|쪽|뿐|까지|부터|마다|보다|별)")
# "가동 중인 설비", "정지 상태인 것", "실패한 배포"에서 값과 함께 읽는 꼬리입니다.
_VALUE_TAIL = re.compile(r"(?:\s*상태(?=[인의이로]|[^가-힣]|$))?(?:\s*중(?=[인이]|[^가-힣]|$))?(?:(?:인|이던|이었던|한|했던|하는|된|됐던|되었던|난|나는)(?![가-힣]))?")
# "오류 없는 요청", "완료되지 않은 배포", "완료 안 된 배포"처럼 그 값이 아니라고 말한 꼴입니다.
_NEGATED = re.compile(r"\s*(?:이|가|은|는|도)?\s*(?:안\s*(?:된|되는|돼\s*있는|한|하는|난|나는)(?![가-힣])|못\s*한(?![가-힣])|(?:되|하|나|이)?지\s*(?:않|못)[은한는](?![가-힣])|없(?:는(?!\s*지)|이)(?![가-힣]))")
# "에러 나기 직전 로그", "오류 전후 로그"는 그 값인 행이 아니라 그 무렵의 행입니다.
_AROUND = re.compile(r"\s*(?:이|가|을|를)?\s*(?:(?:난|나기|발생(?:한|하기)?|생긴|생기기|뜬)\s*)?(?:시각|시점|때)?(?:의)?\s*(?:전후|앞뒤|직전|직후|이전|이후|무렵|당시|(?:전|후)(?=[에의]?(?:[^가-힣]|$)))")
_KIND_OF = re.compile(r"\s*(?:여부|유무|별(?:로)?(?![가-힣]))")  # "가동 여부", "오류별"은 값을 고른 말이 아닙니다
_TIME_NOUN = re.compile(r"(?:시각|시간|일시|날짜|시점)$")
_PLAIN = frozenset({"정보", "상세"})  # 값이 아니라 여느 낱말로도 쓰는 표시값. "로그 상세 내용"의 상세는 수준이 아닙니다
_NAME_WORDS = re.compile(r"\s*(?:이름|ID|번호|코드|항목|식별자)$")
_OPEN, _VALUE = "\ue000", 0xE100  # question_words가 이름을 뺀 자리와, 값을 읽은 자리에 대신 넣는 글자


@dataclass(frozen=True)
class ValueColumn:
    """값으로 행을 고를 수 있는 칸입니다. `words`는 원래 값마다 질문이 그 값을 부르는 말입니다."""

    label: str
    noun: str  # 이 칸의 행을 부르는 말
    shown: Mapping[str | bool, str]
    words: Mapping[str | bool, tuple[re.Pattern[str], ...]]


def _spoken_forms(label: str) -> tuple[str, ...]:
    """표시값을 뒤 명사를 꾸미는 말로 쓴 꼴입니다. "연결 끊김"은 "연결 끊긴 설비"나 "끊긴 설비"로 말합니다."""
    syllable = ord(label[-1]) - ord("가")
    if not 0 <= syllable < 11172 or syllable % 28 != 16:
        return ()
    form = label[:-1] + chr(ord(label[-1]) - 12)
    head, _, last = form.rpartition(" ")
    return (form, f"{head}이 {last}", f"{head}가 {last}", last) if head and len(last) > 1 else (form,)


def _literal(word: str) -> re.Pattern[str]:
    return re.compile(r"\s*".join(map(re.escape, word.split())), re.IGNORECASE)


def _group(output: OutputRule) -> str:
    return (output.path or "").rpartition(".")[0]


def _row_noun(rule: IntentRule, output: OutputRule) -> str:
    """이 칸이 든 행을 부르는 말입니다. "배포 이름"이 이름인 행은 배포, "대상 설비"가 이름인 행은 설비입니다."""
    if not rule.companions:
        return "설비"
    names = [_NAME_WORDS.sub("", other.description) for other in rule.outputs.values() if other.path and _group(other) == _group(output)
             and other.kind in {"string", "strings"} and not other.display_values]
    return names[0].split()[-1] if names else ""


def value_names(rule: IntentRule) -> list[str]:
    """값으로 행을 고를 수 있는 산출물입니다. 함께 읽는 칸이 먼저입니다."""
    return list(dict.fromkeys([*rule.companions, *(name for name, output in rule.outputs.items()
                                                  if output.path is not None and (output.display_values or output.value_aliases or output.kind == "boolean"))]))


def value_columns(rule: IntentRule, names: Iterable[str], read: Mapping[str, Mapping[str, tuple[str, ...]]] | None = None) -> dict[str, ValueColumn]:
    """`read`는 이번에 읽은 값을 부르는 말입니다. 표시값이 없는 칸은 읽은 값으로만 고릅니다."""
    target = rf"(?:{_OPEN}\s*(?:{called_as(rule.target_type)})?|(?:이\s*|그\s*|해당\s*)?{called_as(rule.target_type)})" if rule.target_type else r"(?!)"
    columns = {}
    for name in names:
        output = rule.outputs[name]
        shown: dict[str | bool, str] = {**output.display_values}
        words = {raw: [_literal(raw), _literal(label), *map(_literal, _spoken_forms(label))] for raw, label in output.display_values.items()}
        if output.kind == "boolean":
            shown = {True: "예", False: "아니요"}
            words = {True: [_literal(f"{output.description.removesuffix(' 여부')}된")] if output.description.endswith(" 여부") else [], False: []}
        for raw, patterns in output.value_aliases.items():
            words[raw] += [re.compile(pattern.replace("{target}", target), re.IGNORECASE) for pattern in patterns]
        for raw, forms in (read or {}).get(name, {}).items():
            words.setdefault(raw, []).extend(map(_literal, forms))
        columns[name] = ValueColumn(output.description, _row_noun(rule, output), shown, {raw: tuple(patterns) for raw, patterns in words.items()})
    return columns


def row_nouns(rule: IntentRule) -> frozenset[str]:
    """"오류 건수"의 "오류"처럼 그 조회의 행을 통틀어 부르는 말입니다."""
    return frozenset(output.description.removesuffix(" 건수") for output in rule.outputs.values() if output.description.endswith(" 건수"))


def time_words(rule: IntentRule) -> tuple[re.Pattern[str], ...]:
    """시각 칸을 부르는 말입니다. "완료 시각"의 "완료"는 값이 아닙니다."""
    return tuple(re.compile(pattern, re.IGNORECASE) for output in rule.outputs.values() if output.kind == "instant" for pattern in output.matches)


def _denied(stem: str) -> re.Pattern[str]:
    """"적용 안 된", "적용되지 않은", "미적용"처럼 그 상태가 아니라고 꾸미는 말입니다."""
    word = r"\s*".join(map(re.escape, stem.split()))
    return re.compile(rf"(?<![가-힣])(?:{word}\s*(?:이|가|은|는|도)?\s*(?:안\s*(?:된|되는|돼\s*있는|되어\s*있는)|(?:되|하)지\s*(?:않|못)[은한는])|미{word}(?:된|인)?(?=[^가-힣]|$)){_CAUSE}")


def _undone(label: str) -> re.Pattern[str] | None:
    """"연결 끊김"을 "연결 안 끊긴", "연결이 끊기지 않은"처럼 아니라고 말한 꼴입니다."""
    forms = _spoken_forms(label)
    if not forms or re.search(r"(?:^|\s)안\s", label):
        return None
    head, _, last = forms[0].rpartition(" ")
    front = rf"(?:{re.escape(head)}\s*(?:이|가|은|는|도)?\s*)?" if head else ""
    stem = last[:-1] + chr(ord(last[-1]) - 4)
    return re.compile(rf"(?<![가-힣]){front}(?:안\s*{re.escape(last)}|{re.escape(stem)}지\s*(?:않|못)[은한는])(?![가-힣])")


def _places(text: str, pattern: re.Pattern[str]) -> list[tuple[int, int, int]]:
    """값을 부른 말이 온전한 낱말로 나온 자리와 읽은 길이입니다. "비활성"의 "활성"이나 "송수신"의 "수신"은 세지 않습니다.

    "TC가 (받은)"처럼 앞말까지 보고 알아보는 값은 괄호로 묶은 부분이 값의 자리입니다.
    """
    found = []
    for match in pattern.finditer(text):
        start, end = match.span(1 if pattern.groups else 0)
        if start == end:
            continue
        before = text[start - 1:start]
        if ("가" <= text[start] <= "힣" and "가" <= before <= "힣" or re.match(r"[A-Za-z0-9_]", text[start]) and re.match(r"[A-Za-z0-9_.-]", before)):
            continue
        if _VALUE_END.match(text, end) if "가" <= text[end - 1] <= "힣" else not re.match(r"[A-Za-z0-9_-]|\.[A-Za-z0-9]", text[end:]):
            found.append((start, end, match.end() - match.start()))
    return found


@dataclass(frozen=True)
class _Said:
    """질문이 값을 부른 자리입니다. 표기가 같은 원래 값이 여럿이면 모두 듭니다."""

    start: int
    end: int
    name: str
    raws: tuple[str | bool, ...]


def _chosen_column(text: str, start: int, end: int, owners: dict[str, list[str | bool]], columns: Mapping[str, ValueColumn]) -> str:
    """같은 말이 여러 칸의 값이면 앞에서 부른 칸이나 뒤에서 부른 행의 것입니다. "실패한 배포"는 배포의, "실패한 설비"는 대상 설비의 결과입니다."""
    if len(owners) > 1:
        for name in owners:
            if re.search(rf"{_literal(columns[name].label).pattern}\s*(?:이|가|은|는|의|을|를)?\s*$", text[:start]):
                return name
        for name in owners:
            if columns[name].noun and re.match(rf"(?:\s*대상)?\s*{re.escape(columns[name].noun)}", text[_tail(text, end):]):
                return name
    return next(iter(owners))


def _tail(text: str, end: int) -> int:
    tail = _VALUE_TAIL.match(text, end)
    return tail.end() if tail else end


def _said_values(text: str, columns: Mapping[str, ValueColumn]) -> list[_Said]:
    """질문이 부른 값들입니다. 겹치면 더 길게 부른 말을 읽습니다."""
    found: dict[tuple[int, int, int], dict[str, list[str | bool]]] = {}
    for name, column in columns.items():
        for raw, patterns in column.words.items():
            for place in {place for pattern in patterns for place in _places(text, pattern)}:
                found.setdefault(place, {}).setdefault(name, []).append(raw)
    said: list[_Said] = []
    for (start, end, _), owners in sorted(found.items(), key=lambda item: (-item[0][2], item[0])):
        if not any(start < other.end and other.start < end for other in said):
            name = _chosen_column(text, start, end, owners, columns)
            said.append(_Said(start, end, name, tuple(owners[name])))
    return sorted(said, key=lambda item: item.start)


def _is_condition(text: str, item: _Said, said: list[_Said], columns: Mapping[str, ValueColumn], nouns: frozenset[str], times: tuple[re.Pattern[str], ...]) -> bool:
    """값을 부른 말이 행을 고르는 조건인지입니다. 행을 통틀어 부르거나, 칸의 이름에 들었거나, "소켓을 사용하는"처럼 다른 값을 받는 말이면 아닙니다."""
    column, word = columns[item.name], text[item.start:item.end]
    labels = {column.shown.get(raw) for raw in item.raws}
    alone = not any(other.name == item.name and not labels & {column.shown.get(raw) for raw in other.raws} for other in said)
    if alone and labels & nouns and word not in item.raws and not _AS_VALUE.match(text, item.end):
        return False
    if (alone and word in _PLAIN and not _AS_VALUE.match(text, item.end) and not _LEFT_OUT.match(text, item.end)
            and not re.match(rf"\s*{re.escape(column.noun)}", text[item.end:])):
        return False
    if _KIND_OF.match(text, item.end) or not _AS_VALUE.match(text, item.end) and any(
            match.start() <= item.start and item.end < match.end() for other in columns.values() for match in _literal(other.label).finditer(text)):
        return False
    if word == "사용" and any(other.name != item.name and re.fullmatch(r"\s*(?:을|를)?\s*", text[other.end:item.start]) for other in said if other.end <= item.start):
        return False
    return _AROUND.match(text, item.end) is None and not any(
        match.start() <= item.start and item.end < match.end() and _TIME_NOUN.search(match[0]) for pattern in times for match in pattern.finditer(text))


def asked_filters(text: str, columns: Mapping[str, ValueColumn], nouns: frozenset[str], times: tuple[re.Pattern[str], ...]
                  ) -> tuple[list[dict], list[str], str]:
    """질문이 말한 행의 조건, 값이 무엇인지 물은 칸, 조건을 뺀 나머지 글입니다.

    `nouns`는 행을 통틀어 부르는 말이고 `times`는 시각 칸을 부르는 말입니다.
    """
    text = _THING.sub(" ", text)
    denied: dict[str, dict] = {}

    def deny(pattern, entry):
        nonlocal text
        if match := pattern.search(text):
            # "적용 안 된 것은 빼고"는 적용된 것만 달라는 말입니다.
            denied.setdefault(entry["output"], entry | {"excluded": entry["excluded"] != bool(_LEFT_OUT.match(text, match.end()))})
            text = pattern.sub("\ue001", text)

    for name, column in columns.items():
        if column.shown.keys() == {True, False} and column.label.endswith(" 여부"):
            deny(_denied(column.label.removesuffix(" 여부")), {"output": name, "values": [False], "excluded": False})
        for label in dict.fromkeys(column.shown.values()):
            entry = {"output": name, "values": [raw for raw, shown in column.shown.items() if shown == label], "excluded": True}
            if label.endswith("됨") and len(label) > 2:
                deny(_denied(label[:-1]), entry)
            if pattern := _undone(label):
                deny(pattern, entry)
    said = _said_values(text, columns)
    either = [match.span() for match in _EITHER.finditer(text)]
    which = [item for item in said if _WHICH.match(text, item.end) or any(first <= item.start and item.end <= last for first, last in either)]
    held = [item for item in said if item not in which and _is_condition(text, item, said, columns, nouns, times)]
    # 값을 읽은 자리를 한 글자로 바꿔 "빼고"와 "말고"가 어느 값에 걸리는지 봅니다.
    tokens = {chr(_VALUE + place): item for place, item in enumerate(held)}
    for token, item in reversed(tokens.items()):
        end = _tail(text, item.end)
        negated = _NEGATED.match(text, item.end)
        text = text[:item.start] + token + (" 아닌 " + text[negated.end():] if negated else text[end:])
    values: dict[str, dict[str, tuple[str, ...]]] = {}
    for token, item in tokens.items():
        values.setdefault(item.name, {})[token] = (token,)
    filters, rest = asked_values(text, {name: values[name] for name in columns if name in values})
    for token, item in tokens.items():
        rest = rest.replace(token, "\ue001")
    filters = [entry | {"values": list(dict.fromkeys(raw for token in entry["values"] for raw in tokens[token].raws))} for entry in filters]
    named = {entry["output"] for entry in filters}
    return [*filters, *(entry for name, entry in denied.items() if name not in named)], sorted({item.name for item in which}), rest


_EDGES = (
    ("EARLIEST", r"(?:맨\s*)?(?:처음(?:으로)?|첫(?:\s*번째)?|최초(?:로)?)|(?:가장|제일|맨)\s*(?:먼저|이른|일찍|오래된|오래전(?:에)?)"),
    ("LATEST", r"(?:맨\s*)?마지막(?:으로)?|최종|(?:가장|제일)\s*(?:최근(?:에)?|나중(?:에)?|늦은|늦게|최신|새로운)"),
)
# 이름(\ue000)과 값(\ue001)이 사이에 있어도 됩니다. "마지막으로 ETCX-702가 보낸 메시지", "마지막 에러 로그"
_MODIFIERS = r"(?:\s*(?:에|의)(?=\s))?(?:\s*(?:\ue000|[A-Za-z가-힣]+(?=(?:이|가)\s*\ue001))?(?:이|가|에서|에)?\s*\ue001|\s*(?!보는|본\s)[가-힣]+(?:한|된|난|은|는|긴|온|린|간|진|킨)(?=\s)|\s*(?:난|뜬|온|쌓인))*"
_BOUNDARY = r"(?:의)?\s*(?:시각|시점|시간)?\s*(?:부터|까지|이후|이전|전후|앞뒤|직전|직후|뒤|다음|전(?![가-힣])|후(?![가-힣]))"
_NOT_ONLY = r"(?:\s*(?:하나|한\s*건))?\s*(?:(?:만|뿐)\s*(?:이|은)?\s*아니|(?:만|은|는|이|가)?\s*(?:말고|빼고|제외))"  # "마지막 한 건만이 아니라 전부"
_GOVERNED = re.compile(r"\ue001(?:을|를|이|가|으로|로)?(?:\s*[가-힣]*(?:인|된|한|는|은))*\s*$")


def asked_edges(text: str, rule: IntentRule) -> list[str]:
    """"처음 난 에러", "로그 마지막 것", "가장 오래된 작업"처럼 행을 부르는 말에 붙은 처음·마지막입니다.

    "최근 배포"는 한 건이 아니라 요즘 것들이고, "첫 오류 시각부터"는 기간의 경계입니다. `text`는 조건으로 읽은 값을 \ue001로 바꾼 글입니다.
    """
    rows = [output for output in rule.outputs.values() if output.evidence == "row" and output.path is not None and output.kind == "string" and not output.display_values][:1]
    nouns = [*(pattern for output in rows for pattern in output.matches), *(re.escape(noun) for output in rows if (noun := _row_noun(rule, output))),
             *map(re.escape, row_nouns(rule)), r"것|거|건|게|걸|하나|한\s*건|기록|항목|\ue001"]
    text = _THING.sub(" ", text)
    found = []
    for selector, words in _EDGES:
        for match in re.finditer(rf"(?<![가-힣])(?:{words}){_MODIFIERS}\s*(?:{'|'.join(f'(?:{noun})' for noun in nouns)})", text, re.IGNORECASE):
            if _VALUE_END.match(text, match.end()) and not re.match(_BOUNDARY, text[match.end():]) and not re.match(_NOT_ONLY, text[match.end():]):
                found.append(selector)
                break
    return found


def names_edge_row(text: str) -> bool:
    """"마지막 메시지가 뭐야"처럼 그 행이 무엇인지 물었는지입니다. "마지막 메시지가 언제야"는 시각만 묻습니다."""
    return re.search(r"뭐|뭔|무엇|무슨|어떤|어느|이름|보여", text) is not None and re.search(r"언제|시각|시간|시점|일시", text) is None


# "오래된 요청"은 시각 이야기이고, "빨리 알려 줘"와 "짧은 문장으로"는 답하는 방식이며, "얼마나 오래 걸렸는지"는 시간을 물을 뿐 느린 것을 고르지 않습니다.
_NOT_SPEED = re.compile(
    r"오래\s*(?:된|되[어었]|됐|돼|전)|얼마나\s*(?:오래|길|빨리|빠르|느리|짧)[가-힣]*"
    r"|(?:짧게|길게|빠르게|빨리)\s*(?:(?:좀|한\s*\S+|다시)\s*)?(?=알[려리]|답|보여|설명|정리|요약|말|확인|찾|뽑|조회|부탁|적[어으]|써|봐|추려|골라)"
    r"|(?:짧은|긴|빠른)\s*(?=문장|답|글|목록|설명|요약|보고|확인|조회|시일|이름)|(?:느리|빠르|길|짧|오래\s*걸리)지\s*(?:는|도)?\s*않[가-힣]*")
_SLOW = re.compile(r"많이\s*걸[린리렸]|길게\s*걸[린리렸]|(?:시간|소요|지연)(?:이|은)?\s*(?:(?:가장|제일)\s*)?(?:큰|많은|심한)|지연된|병목")
_FAST = re.compile(r"(?:빨리|금방)\s*(?:끝|처리|완료|응답|마[치친]|돌아)|적게\s*걸[린리렸]|시간(?:이|은)?\s*(?:(?:가장|제일)\s*)?(?:작은|적은)")
_SECONDS = re.compile(r"\d[\d.,]*\s*(?:초|ms|밀리초)\s*(?:을|를|이|가|보다)?\s*(?=넘|이상|이하|초과|미만|안에|이내)", re.IGNORECASE)
_UNDER = re.compile(r"이하|미만|안에|이내|넘지\s*않")
_OVER = re.compile(r"넘|이상|초과|오래|길")


def asked_speed(text: str) -> str | None:
    """걸린 시간이 긴 것(LARGEST)이나 짧은 것(SMALLEST)을 물었는지입니다. 둘 다 말했거나 말하지 않았으면 None입니다.

    "2초 넘게 걸린 요청"처럼 시간의 기준을 말했으면 그 기준에 드는 쪽입니다.
    """
    text = _NOT_SPEED.sub(" ", text)
    large, small = bool(_LONGEST.search(text) or _SLOW.search(text)), bool(_SHORTEST.search(text) or _FAST.search(text))
    for pattern in (_THRESHOLD, _SECONDS):
        for match in pattern.finditer(text):
            said = text[match.start():match.end() + 8]
            if _UNDER.search(said):
                small = True
            elif _OVER.search(said):
                large = True
    return None if large == small else "LARGEST" if large else "SMALLEST"


def counted_apart(rest: str, rule: IntentRule, names: Iterable[str], filters: list[dict]) -> list[str]:
    """"설비 총 몇 대고 정지는 몇 대야"의 "설비 총 몇 대"처럼 조건 없이 따로 물은 수입니다. `rest`는 조건으로 읽은 값을 뺀 글입니다."""
    groups = {_group(rule.outputs[entry["output"]]) for entry in filters}
    rest = rest.replace(_OPEN, "설비")  # "전체 설비 대수"의 "전체 설비"는 대상의 이름이기도 합니다
    found = []
    for name in names:
        output = rule.outputs[name]
        if output.kind == "integer" and output.path is not None and groups and _group(output) not in groups and any(
                not _GOVERNED.search(rest[:match.start()]) and not re.match(r"\s*(?:가|나|이나|정도)?\s*\ue001", rest[match.end():])
                for pattern in output.matches for match in re.finditer(pattern, rest, re.IGNORECASE)):
            found.append(name)
    return found


_EACH = re.compile(r"몇|개수|대수|(?:설비|장비|것|거|건)?\s*(?:이랑|랑|과|와|하고|및|그리고|,)(?![가-힣])")


def crossed_filters(rest: str, rule: IntentRule, filters: list[dict]) -> str | None:
    """설비 현황의 "가동"과 "연결 끊김"처럼 서로 다른 묶음에 건 조건을 함께 만족해야 하는지(BOTH), 하나씩 따로 물은 것인지(EACH)입니다.

    "가동 중인데 연결 끊긴 설비"는 둘 다인 설비이고 "가동 중인 건 몇 대고 끊긴 건 몇 대"는 따로 센 수입니다. `rest`는 값을 뺀 글입니다.
    """
    groups = {_group(rule.outputs[entry["output"]]) for entry in filters}
    if not rule.mixed_rows or len(groups) < 2 or not all(groups):
        return None
    return "EACH" if any(_EACH.search(between) for between in rest.split("\ue001")[1:-1]) else "BOTH"


@dataclass(frozen=True)
class Asked:
    """한 줄의 구절이 물은 것입니다. 구절에 적지 않은 것은 비어 있습니다."""

    span: Span
    outputs: frozenset[str] = frozenset()
    selectors: tuple[Selector, ...] = ()
    conditions: frozenset[tuple[tuple[str, str], str | int | bool]] = frozenset()
    names: frozenset[str] = frozenset()
    filters: frozenset[tuple[str, tuple[str, ...], bool]] = frozenset()  # 등록된 표시값으로 말한 조건
    named: bool = False  # 기능이나 항목을 부른 말이 있는지
    same_row: bool = False
    derived: bool = False  # 앞 조회의 시각을 기간의 경계로 적었는지


def names_intent(mention: Mention, intent: str) -> bool:
    term = mention.payload
    return (isinstance(term, IntentTerm) and intent in term.intents
            or isinstance(term, OutputTerm | ValueTerm) and any(owner == intent for owner, _ in term.outputs))


def clause_of(span: Span, intent: str, text: TextAnalysis, active: tuple[Mention, ...]) -> Clause:
    """요구 구간에서 기능 낱말이 있는 요청 절을 고르고, 없으면 첫 요청 절을 씁니다."""
    clauses = tuple(clause for clause in text.clauses if clause.span.overlaps(span)) or text.clauses[-1:]
    named = {mention.clause for mention in active if span.covers(mention.span) and names_intent(mention, intent)}
    requests = tuple(clause for clause in clauses if clause.mood == ClauseMood.REQUEST)
    for group in (tuple(clause for clause in requests if clause.id in named), requests,
                  tuple(clause for clause in clauses if clause.id in named), clauses):
        if group:
            return group[0]
    raise ValueError("질문에 절이 없습니다")


def asked_by_rows(places: Iterable[tuple[str, Span]], names: Iterable[str], text: TextAnalysis, registration: WorkflowRegistration
                  ) -> dict[tuple[str, Span], Asked]:
    """(조회 의도, 구간)마다 그 구절이 물은 것입니다. names는 조회할 대상을 적은 이름입니다."""
    active = usable_mentions(text)
    drafts = {}
    for number, (intent, span) in enumerate(dict.fromkeys(places)):
        anchors = tuple(mention.id for mention in active if span.covers(mention.span) and (
            names_intent(mention, intent) or not isinstance(mention.payload, IntentTerm | OutputTerm | ValueTerm)
            or isinstance(mention.payload, ValueTerm) and mention.payload.anaphor))
        drafts[intent, span] = Draft(f"r{number}", intent, anchors, clause_of(span, intent, text, active).id, span, Origin.TERM)
    everyone, targets = tuple(drafts.values()), tuple(names)
    return {place: _asked(draft, everyone, targets, text, registration) for place, draft in drafts.items()}


def _asked(draft: Draft, drafts: tuple[Draft, ...], targets: tuple[str, ...], text: TextAnalysis, registration: WorkflowRegistration) -> Asked:
    rule = registration.intents[draft.intent]
    terms = [text.mention(anchor).payload for anchor in draft.anchors]
    values = [term for term in terms if isinstance(term, ValueTerm)]
    # "통신 기록이 일부만 보인다면"처럼 조건으로만 적은 말은 물은 것이 아닙니다.
    said = text.clause(draft.clause).mood != ClauseMood.CONDITION and (any(isinstance(term, OutputTerm) and term.state == OutputState.POSITIVE for term in terms) or any(
        term.edge == ValueEdge.NONE and not term.anaphor for term in values))
    words = question_words(draft.span.text(text.question), targets)
    filters = asked_filters(words, value_columns(rule, value_names(rule)), row_nouns(rule), time_words(rule))[0] if rule.companions else []
    return Asked(
        draft.span,
        frozenset(slot.name for slot in resolve_outputs(draft, drafts, text, registration)) if said else frozenset(),
        tuple(slot.value for slot in resolve_selectors(draft, text, registration) if slot.value is not None),
        frozenset((term.output, term.value) for term in terms if isinstance(term, ConditionTerm)
                  and not term.self_condition and term.output is not None and term.value is not None),
        frozenset(name for name in asked_names(words, frozenset()) if re.search(r"[\d_]", name)),
        frozenset((item["output"], tuple(item["values"]), item["excluded"]) for item in filters),
        any(not isinstance(term, ConditionTerm) and names_intent(text.mention(anchor), draft.intent) for anchor, term in zip(draft.anchors, terms, strict=True)),
        _SAME_ROW.search(words) is not None,
        any(term.edge in {ValueEdge.FROM, ValueEdge.TO, ValueEdge.BETWEEN} for term in values),
    )


def mixes(first: Asked, second: Asked, rule: IntentRule) -> bool:
    """두 구절을 한 요구로 합치면 한쪽의 조건이나 처음·마지막 선택이 다른 쪽의 항목에도 적용되는지입니다."""
    if not second.conditions <= first.conditions:
        return True
    if not all(asked.outputs or asked.selectors for asked in (first, second)):
        return False
    # 함께 읽는 칸이 있는 조회만 질문의 이름과 표시값으로 행을 고릅니다.
    if rule.companions and (first.filters, first.names) != (second.filters, second.names):
        return True
    if set(first.selectors) == set(second.selectors) or first.selectors and second.same_row and not second.selectors:
        return False
    outputs = {name: rule.outputs[name] for name in first.outputs | second.outputs}
    if any(output.evidence != "count" and output.kind != "instant" for output in outputs.values()):
        return True
    unpicked = [asked for asked in (first, second) if not asked.selectors]
    if any(outputs[name].kind == "instant" for asked in unpicked for name in asked.outputs):
        return True
    return len({*first.selectors, *second.selectors}) > 1 and not rule.summary
