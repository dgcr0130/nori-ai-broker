"""원문 언급·절·비요청 기록을 만듭니다(analysis-v5.md 4.1, 5.1-1, 6.2, 6.3)."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from ..registration import WorkflowRegistration
from .time_parse import find_periods
from .types import (
    Clause, ClauseMood, ConditionTerm, DistributiveKind, DistributiveTerm, DocMarker, DocTerm, FormatKind,
    FormatTerm, IntentTerm, Mention, MentionType, NonRequest, NonRequestReason, OffsetStatus,
    OperationKind, OperationTerm, OutputState, OutputTerm, Payload, PeriodTerm, ReferenceKind,
    ReferenceTerm, Selector, Span, TargetKind, TargetTerm, TextAnalysis, ValueEdge, ValueTerm, WriteMood,
    WriteTerm,
)


_CLAUSE = re.compile(r"[;?!。\n]+|\.(?=\s|$)|,\s+|\s+(?:그리고|또한|그런데)\s+"
                     r"|(?:(?<=알려)|(?<=보여)|(?<=설명해)|(?<=확인해)|(?<=조회해)|(?<=조사해)|(?<=설명)|(?<=안내))"
                     r"\s*(?:주(?:시)?|하)고(?=\s|,|$)")
_REQUEST_END = re.compile(r"(?:알려|보여|확인해|조회해|설명해|조사해|안내해|봐|부탁(?:해|드립니다)|"
                          r"하라|해라|하세요|바꾸세요|해|줘|주라|달라|주세요|주십시오|"
                          r"주(?:시겠어요|시겠습니까|실래요|실\s*수\s*있나요)|"
                          r"(?:[나가]요|습니까|을까요|ㄹ까요|할까요|일까요|였지|인지|인가|이야)|"
                          r"(?:확인|조회|검색|조사|설명|비교|집계)하고)\s*[.!?。]*$")
_CONDITION = re.compile(r"[가-힣]*(?:다면|라면|으면|[가나두되보오이키하켜히으]면|더라도|(?:있|없)어도|비어도|비었어도)(?=\s|[,;.!?]|$)")
_CONCESSIVE = re.compile(r"[^,.?!]*?(?:더라도|(?:있|없)어도|비어도|비었어도)")
_EXCLUDED = re.compile(r"(?:\S+\s+){0,2}\S+?\s*(?:말고|빼고|제외하고)|(?:\S+\s+){0,2}\S+?(?:은|는)\s*제외")

_WRITE = re.compile(
    r"(?:변경|수정|등록|삭제|실행|재시작|초기화|시작|중지|정지|저장|설정|재처리|재전송|"
    r"제거|발급|확정\s*처리|종료\s*처리|정상\s*처리로\s*표시)\s*(?:좀\s*)?"
    r"(?:해|하여|하라|해라|하세요)|바꿔(?:\s*(?:줘|주세요))?|늘려\s*(?:줘|주(?:시)?세(?:요)?|주십시오)|바꾸세요"
    r"|(?:직접|실제로|새로)\s*(?:직접\s*|실제로\s*|새로\s*)*접속\s*해\s*(?:볼|봐|줘|주)"
    r"|\b(?:delete|restart|update|execute|write|change)\b"
    r"|명령(?:을|를)?\s*(?:(?:지금|즉시|바로|좀|실제로)\s*)*(?:(?:보내|(?:전송|송신|발송)\s*해)"
    r"\s*(?:줘|주(?:시)?세(?:요)?|주십시오)|(?:전송|송신|발송)\s*(?:하라|하세요))", re.I,
)
_COMPLETED = re.compile(r"^\s*(?:둔|뒀|두었|두신|놓은|놨|놓았)")
_ABOUT = re.compile(r"^(?:도\s*(?:되|돼|괜찮|좋)|야\s*(?:하|해|되|돼|할)|\s*(?:볼\s*)?수\s*(?:있|없)|서는\s*안|선\s*안|려면)")
_NEGATED = re.compile(r"^\s*(?:달라|주라|줘라)\S*\s*(?:뜻|말|건|게|의미|요청)\S*\s*(?:아니|아냐)|^\s*(?:주지|달라고\s*하지)\s*말")
_PARAMETER = re.compile(r"(?:시작|종료|끝|기준|조건|범위)\s*(?:으로|로)\s*$")
_PRESENT = re.compile(r"(?:목록|표|글머리표|요약|문장|줄|형식|형태)\S*\s*(?:으로|로)\s*$")
_IMPERATIVE_TAIL = re.compile(r"^\s*(?:좀\s*)?(?:주|줘|줄|달라|드|봐)|^\s*[.!?]|^\s*$")
_IMPERATIVE_WORD = re.compile(r"(?:하라|해라|하세요|바꾸세요|줘|주세요|주십시오)$")

_QUOTE_PAIR = re.compile(r"‘[^’\n]*’|“[^”\n]*”|\"[^\"\n]*\"|(?<!\w)'[^'\n]*'(?!\w)|「[^」\n]*」|『[^』\n]*』")
_QUOTED_HEADER = re.compile(
    r"(?:\A|(?<=[.;?!\n]))\s*(?:(?:다음|아래|이)\s*[^:：;\n.?!]*?"
    r"(?:예시|예문|견본|인용문|받아\s*적|옮겨\s*적|그대로\s*(?:적|써|읽|복사)|번역|전사)"
    r"[^:：;\n.?!]*|(?:예시(?:\s*(?:구절|문구|문장))?|예문|인용문))\s*[:：]\s*(?=\S)"
)
_CANCELLED = re.compile(
    r"(?:조회|확인|검색|조사|점검|실행|변경)(?:\s*(?:은|는|을|를)\s*(?:취소|생략|제외)(?:해|하)?"
    r"|\s*(?:하지\s*(?:말|마|않아도)|안\s*해도))|(?:그\s*)?(?:요청|조회|확인)\s*(?:은|는)?\s*취소(?:해|할)?"
)
_CANCELLED_REFERENCE = re.compile(
    r"(?:방금\s*(?:한|요청한)?|앞(?:의|서\s*한)|위의|해당|이|그)\s*(?:업무\s*)?"
    r"(?:요청|조회|확인|조사)(?:은|는|을|를)?\s*(?:지금\s*)?(?:철회|취소)(?:합니|하겠|할게|하세|해)"
)
_RESULT_FILTER = re.compile(r"(?:^|\s)(?:다른|나머지)\s+(?:[가-힣]+\s+)*?(?:실행|항목|기록|로그|결과)(?:은|는|을|를)?\s*제외(?:해|하)")
_DIRECT_REQUEST = re.compile(r"(?:알려|보여|확인해|조회해|설명해|안내해|조사해)\s*(?:줘|주[시세실]|주십시오)|"
                             r"(?:조회|확인|검색|조사|설명|실행)(?:해|하)(?:\s|[?!.]|$)")
_QUOTED_TASK = re.compile(r"\s*(?:(?:같은\s*말|라는\s*(?:말|문장|요청)|라고\s*(?:적혀|쓰여|표시|기재))"
                          r"|(?:은|는)?\s*(?:하지\s*말|요청은\s*취소))")
_IDENTIFIER_WORD = re.compile(r"(?<![a-zA-Z0-9_-])[A-Za-z][A-Za-z0-9]+[_-][A-Za-z0-9][A-Za-z0-9_-]*")
_TARGET_MODIFIER = re.compile(r"(?:관측|측정|확인|선택|등록|저장|사용|연결|접속|운영|조회)(?:한|된|할|하는|되는)|"
                              r"(?:조회|요청|확인|조사)의|해당|현재|같은|어느|어떤|이전|최근|직전|모든|"
                              r"당시|오늘|어제|그제|일부|여러|고른|상대|빠진")
_TARGET_NOUN = r"(?:설비|장비|대상)"
_NUMBER = r"[1-9]\d*|첫(?:째)?|한|두|둘째|둘|세|셋째|셋|네|넷째|넷"
_NUMBERS = {"첫": 1, "첫째": 1, "한": 1, "두": 2, "둘째": 2, "둘": 2,
            "세": 3, "셋째": 3, "셋": 3, "네": 4, "넷째": 4, "넷": 4}
_TARGETS = (
    (TargetKind.REQUEST, re.compile(rf"(?:(?:이|현재)\s*화면에서\s*)?(?:고른|선택한|선택된)\s*{_TARGET_NOUN}")),
    (TargetKind.HISTORY, re.compile(rf"(?:직전(?:에)?|앞서|아까|이전(?:에)?)\s*(?:조회한|확인한|조회했던)\s*{_TARGET_NOUN}")),
    (TargetKind.ANAPHOR, re.compile(rf"(?:그|해당|같은)\s*(?:(?P<count>{_NUMBER})\s*)?(?:상대\s*)?{_TARGET_NOUN}")),
)

_SELECTORS = (
    (Selector.EARLIEST, r"처음(?:으로)?|첫(?:\s*번째)?|최초(?:로)?|(?:가장|제일)\s*(?:먼저|이르\w*)"),
    (Selector.LATEST, r"마지막(?:으로)?|최종|(?:가장|제일)\s*늦게"),
    (Selector.ONLY, r"유일(?:하게|한)"),
)
_SELECTOR = "|".join(f"(?P<{kind.name}>{pattern})" for kind, pattern in _SELECTORS)
_VALUE_SELECTOR_PRE = re.compile(rf"(?:맨\s*)?(?:{_SELECTOR})\s*$")
_SELECTED_VALUE = re.compile(
    rf"(?:(?P<demonstrative>그)\s+)?(?:맨\s*)?(?:(?:통신|발생)\s*)?(?:{_SELECTOR})"
    r"\s*(?:(?:통신(?:한|의)?|발생한|기록된|관측된|이벤트|기록)\s*){0,3}(?:시각|시점|시간|통신(?!한)|언제)"
)
_ANAPHOR_VALUE = re.compile(r"(?:그\s*)?두\s*시각\s*사이|그때|그\s*(?:시각|시점|뒤|이후)")
_VALUE_OFFSET = re.compile(r"(?:\s*(?:에서|의|으로|로|부터|기준으로))?\s*(?:정확히\s*)?"
                           r"(?P<minutes>\d+)\s*분\s*(?:(?P<seconds>\d+)\s*초\s*)?(?P<direction>동안|전|후|뒤|간)")
_VALUE_OFFSET_FRONT = re.compile(r"(?P<minutes>\d+)\s*분\s*(?:(?P<seconds>\d+)\s*초\s*)?(?P<direction>동안|전|후|뒤|간)\s*(?:의\s*)?$")
_VALUE_EDGE = re.compile(r"\s*(?:에서)?\s*(부터|까지)")
_VALUE_ROLE = re.compile(r"\s*(?:을|를)?\s*(시작|종료|끝)(?:\s*(?:시각|시점))?\s*(?:으로|로)")
_COORDINATE = re.compile(r"(?:이랑|와|과|랑)\s+|\s+및\s+")
_NOUN = re.compile(r"[가-힣A-Za-z][가-힣A-Za-z0-9_-]*")
_OUTPUT_PREFIX = re.compile(r"(?:\s*(?:현재|등록(?:된)?|저장된|진행\s*중인|생성|실행|전체|총|실제|개별|"
                            r"관측된|마지막|최초|첫|오늘|어제|그제|서로\s*다른|(?:RECV|SEND)))+\s*", re.I)
_OUTPUT_SUFFIX = re.compile(r"(?:\s*(?:ID|번호|항목|값|상태|이름|명칭))+\s*", re.I)
_NON_NOMINAL = re.compile(r"(?:함께|같이|각각|따로|별도로|상관없이|정확히|서로|동일하게|다르게|설비|장비|대상|"
                           r"현재|등록|생성|전체|총|오늘|어제|그제|한편|그리고|기준으로)")
_ROLE = re.compile(r"기준으로|보다|에\s*비해|대비")
_OPERATIONS = (
    (OperationKind.COMPARE, re.compile(r"비교|더\s*많은(?:지)?|앞섰는지|같은지|\bcompare\b", re.I)),
    (OperationKind.SUM, re.compile(r"합계|합산|합쳐|\bsum\b", re.I)),
    (OperationKind.DIFFERENCE, re.compile(r"차이|늘었|줄었|많았|\bdifference\b", re.I)),
)
_ENUMERATION = re.compile(r"한\s*번(?=\s|[,;.!?]|$)[^;?!。\n]*?한\s*번(?=\s|[,;.!?]|$)")
_DISTRIBUTIVES = (
    (DistributiveKind.EACH, re.compile(r"각각")),
    (DistributiveKind.SEPARATE, re.compile(r"따로|별도로")),
    (DistributiveKind.REGARDLESS, re.compile(r"상관없이")),
    (DistributiveKind.ENUMERATION, _ENUMERATION),
)
_SELF = re.compile(r"(?:있(?:었다면|다면|으면)|없(?:었다면|다면|으면))$")
_EXISTENCE_GAP = re.compile(r"\s*(?:(?:항목|번호|ID)\s*)?(?:[이가은는]\s*)?$", re.I)
_DOC_MARKERS = (
    (DocMarker.HOW, re.compile(r"방법|어떻게")), (DocMarker.EXPLAIN, re.compile(r"설명|무엇인가요|뜻")),
    (DocMarker.PROCEDURE, re.compile(r"절차|순서")),
)
_ORDINAL = rf"(?P<ordinal>{_NUMBER})\s*번째|(?P<alternate>첫째|둘째|셋째|넷째)\s*(?:건|요구|답|것)"
_ANSWER = re.compile(rf"(?:앞선|앞의|앞서|이전|직전|아까|그|방금|마지막)\s*(?:답변|답들|답)(?:\s*(?:{_NUMBER})\s*개)?"
                     rf"(?:\s*중\s*(?:{_ORDINAL}))?")
_ANSWER_TOPIC = re.compile(r"(?P<topic>[^,;?!。\n]+?)\s*(?:을|를)\s*(?:설명한|안내한|다룬)\s*답(?:변)?만")
_ANSWER_GROUP = re.compile(r"\s*중\s+")
_RESUME = re.compile(rf"(?:앞에서\s*못\s*끝낸(?:\s*(?:{_NUMBER})\s*가지\s*중)?\s*(?:{_ORDINAL})?"
                     r"|(?:앞서|앞의|직전|방금)\s*(?:문의한|요청한|미해결인)\s*(?P<topic>[^,;?!。\n ]+)\s*(?:건|요구)"
                     r"|(?:마저|이어서|계속)\s*(?:확인|조회|조사|진행|처리))")
_RESUME_ORDINAL = re.compile(rf"(?:{_ORDINAL})(?:만|을|를)?\s*(?:마저|이어서|계속)\s*(?:확인|조회|조사|진행|처리)")
_SKIP = re.compile(r"넘어가고|건너뛰고")
_FORMAT_MARKERS = (
    (FormatKind.LIST, re.compile(r"글머리표(?:\s*목록)?|목록(?:으로|만)?|(?:표|리스트)로|\bas a (?:list|table)\b", re.I)),
    (FormatKind.BRIEF, re.compile(rf"(?:{_NUMBER})\s*줄(?:\s*이내(?:로)?)?|짧게|간단히|요약|\b(?:brief|summarize)\b", re.I)),
    (FormatKind.RESTYLE, re.compile(r"형식|문체|말투|다시\s*(?:써|표현)|\b(?:rephrase|restyle)\b", re.I)),
)


@dataclass(frozen=True)
class _Hit:
    type: MentionType
    span: Span
    payload: Payload


type _Mark = tuple[Span, NonRequestReason]
type _Output = tuple[str, str]


def _span(match: re.Match[str]) -> Span:
    return Span(*match.span())


def _mask(question: str, spans: tuple[Span, ...]) -> str:
    chars = list(question)
    for span in spans:
        chars[span.start:span.end] = " " * (span.end - span.start)
    return "".join(chars)


def _number(text: str | None) -> int | None:
    if text is None:
        return None
    return _NUMBERS[text] if text in _NUMBERS else int(text)


def _clauses(question: str, protected: tuple[Span, ...]) -> tuple[Clause, ...]:
    chars = list(question)
    for span in protected:
        chars[span.start:span.end] = "·" * (span.end - span.start)
    masked = "".join(chars)
    condition_ends = {match.end() for match in _CONDITION.finditer(masked)}
    breaks: list[tuple[int, int, ClauseMood | None]] = [(end, end, ClauseMood.CONDITION) for end in condition_ends]
    for match in _CLAUSE.finditer(masked):
        word = match.group().strip()
        if word == "," and match.start() not in condition_ends and not _REQUEST_END.search(question[:match.start()]):
            continue
        if word.startswith("주") or word == "하고":
            breaks.append((match.end(), match.end(), ClauseMood.REQUEST))
        else:
            breaks.append((match.start(), match.end(), ClauseMood.REQUEST if "?" in word else None))
    breaks.append((len(question), len(question), None))
    clauses: list[Clause] = []
    start = 0
    for end, following, mood in sorted(breaks, key=lambda entry: entry[:2]):
        if end < start:
            continue
        phrase = question[start:end]
        trimmed = phrase.strip()
        if trimmed:
            left = start + len(phrase) - len(phrase.lstrip())
            span = Span(left, left + len(trimmed))
            mood = mood or (ClauseMood.REQUEST if _REQUEST_END.search(trimmed) else ClauseMood.BACKGROUND)
            clauses.append(Clause(f"c{len(clauses) + 1}", span, mood))
        start = following
    return tuple(clauses)


def _quoted(question: str) -> tuple[tuple[Span, ...], tuple[Span, ...]]:
    pairs = tuple(_QUOTE_PAIR.finditer(question))
    commands = [_span(match) for match in pairs
                if _WRITE.search(match.group()[1:-1]) or _DIRECT_REQUEST.search(match.group()[1:-1])
                or _QUOTED_TASK.match(question, match.end())]
    for header in _QUOTED_HEADER.finditer(question):
        payload = _QUOTE_PAIR.match(question, header.end())
        commands.append(Span(header.end(), payload.end() if payload else len(question)))
    quoted = {*commands, *(_span(match) for match in pairs
                          if not re.fullmatch(r"[\w–-]+", match.group()[1:-1]))}
    return tuple(sorted(quoted)), tuple(sorted(set(commands)))


def _cancelled(question: str, clauses: tuple[Clause, ...], quoted: tuple[Span, ...]) -> tuple[Span, ...]:
    active = _mask(question, quoted)
    spans: set[Span] = set()
    for index, clause in enumerate(clauses):
        left, right = clause.span.start, clause.span.end
        filters = tuple(_span(match) for match in _RESULT_FILTER.finditer(active, left, right))
        spans.update(Span(left, match.end()) for match in _CANCELLED.finditer(active, left, right)
                     if not any(span.covers(_span(match)) for span in filters))
        if _CANCELLED_REFERENCE.search(active, left, right):
            previous = next((item.span for item in reversed(clauses[:index])
                             if item.span not in spans and _DIRECT_REQUEST.search(item.span.text(active))), None)
            if previous:
                spans.update((previous, clause.span))
    return tuple(sorted(spans))


def _targets(question: str, registration: WorkflowRegistration, commands: tuple[Span, ...]) -> list[_Hit]:
    targets: list[_Hit] = []
    for target_type, pattern in registration.identifier_patterns.items():
        references = [_Hit(MentionType.TARGET, _span(match), TargetTerm(kind, target_type, None,
                           _number(match.groupdict().get("count"))))
                      for kind, regex in _TARGETS for match in regex.finditer(question)]
        targets.extend(references)
        targets.extend(_Hit(MentionType.TARGET, _span(match), TargetTerm(TargetKind.EXPLICIT, target_type, match.group(), None))
                       for match in re.finditer(pattern, question, re.I)
                       if not any(span.overlaps(_span(match)) for span in commands)
                       and not any(item.span.overlaps(_span(match)) for item in references)
                       and (match.start() > 0 and question[match.start() - 1] in '"“'
                            or not _TARGET_MODIFIER.fullmatch(match.group())))
    return targets


def _matches(patterns: tuple[str, ...], question: str, span: Span) -> set[Span]:
    return {_span(match) for pattern in patterns for match in re.compile(pattern, re.I).finditer(question, span.start, span.end)}


def _evidence(patterns: tuple[str, ...], question: str, clause: Span) -> set[Span]:
    groups = [_matches((pattern,), question, clause) for pattern in patterns]
    if not groups or not all(groups):
        return set()
    # 각 용어에서 가장 가까운 나머지 근거를 묶어 같은 절의 구절을 만듭니다.
    spans: set[Span] = set()
    for index, group in enumerate(groups):
        for anchor in group:
            terms = [min(other, key=lambda term: (max(0, term.start - anchor.end, anchor.start - term.end), term))
                     for other_index, other in enumerate(groups) if other_index != index]
            spans.add(Span(min(term.start for term in (*terms, anchor)), max(term.end for term in (*terms, anchor))))
    return spans


def _output_status(span: Span, excluded: tuple[Span, ...], concessions: tuple[Span, ...]) -> OutputState:
    if any(mark.covers(span) for mark in excluded):
        return OutputState.EXCLUDED
    if any(mark.covers(span) for mark in concessions):
        return OutputState.CONCESSIVE
    return OutputState.POSITIVE


def _unmatched_outputs(question: str, clause: Span, outputs: list[_Hit], targets: list[_Hit]) -> list[_Hit]:
    occupied = [item.span for item in (*outputs, *targets)]
    positive = [item.span for item in outputs if isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.POSITIVE]
    unmatched: set[Span] = set()
    for join in _COORDINATE.finditer(question, clause.start, clause.end):
        left = any(term.end <= join.start() and (not (gap := question[term.end:join.start()].strip())
                                                or _OUTPUT_SUFFIX.fullmatch(gap)) for term in positive)
        right = any(term.start >= join.end() and (not (gap := question[join.end():term.start].strip())
                                                 or _OUTPUT_PREFIX.fullmatch(gap)) for term in positive)
        if right and not left:
            noun = re.search(r"[가-힣A-Za-z][가-힣A-Za-z0-9_-]*$", question[clause.start:join.start()])
            if noun:
                unmatched.add(Span(clause.start + noun.start(), clause.start + noun.end()))
        if left and not right and (noun := _NOUN.match(question, join.end(), clause.end)):
            unmatched.add(_span(noun))
    return [_Hit(MentionType.OUTPUT, span, OutputTerm((), OutputState.UNMATCHED_COORDINATE))
            for span in sorted(unmatched) if not any(other.overlaps(span) for other in occupied)
            and not _NON_NOMINAL.fullmatch(span.text(question))
            and not span.text(question).endswith(("해서", "하고", "되면", "이면"))]


def _registered_mentions(question: str, semantic: str, registration: WorkflowRegistration, clause: Clause,
                         excluded: tuple[Span, ...], concessions: tuple[Span, ...], targets: list[_Hit]) -> list[_Hit]:
    intents: dict[Span, list[str]] = defaultdict(list)
    outputs: dict[Span, list[_Output]] = defaultdict(list)
    for name, rule in registration.intents.items():
        matches = _matches(rule.matches, semantic, clause.span)
        for patterns in rule.evidence:
            matches.update(_evidence(patterns, question, clause.span))
        for span in matches:
            intents[span].append(name)
        for output_name, output in rule.outputs.items():
            patterns = output.matches
            if (name, output_name) == ("flows", "messageName"):
                patterns = (*patterns, r"(?:매핑|대응|연결)\s*메시지")
            for span in _matches(patterns, semantic, clause.span):
                outputs[span].append((name, output_name))
    terms = [_Hit(MentionType.OUTPUT, span, OutputTerm(tuple(names), _output_status(span, excluded, concessions)))
             for span, names in outputs.items()]
    return [*(_Hit(MentionType.INTENT, span, IntentTerm(tuple(names))) for span, names in intents.items()),
            *terms, *_unmatched_outputs(question, clause.span, terms, targets)]


def _write_mood(question: str, match: re.Match[str], quoted: tuple[Span, ...],
                cancelled: tuple[Span, ...]) -> tuple[WriteMood, Span]:
    span = _span(match)
    if any(mark.covers(span) for mark in quoted):
        return WriteMood.QUOTED, span
    if any(mark.covers(span) for mark in cancelled):
        return WriteMood.CANCELLED, span
    head = question[max(0, span.start - 16):span.start]
    tail = question[span.end:span.end + 24]
    for pattern, mood in ((_COMPLETED, WriteMood.COMPLETED), (_NEGATED, WriteMood.NEGATED),
                          (_ABOUT, WriteMood.ABOUT_ACTION)):
        if ending := pattern.match(tail):
            return mood, Span(span.start, span.end + ending.end())
    if prefix := _PARAMETER.search(head):
        return WriteMood.PARAMETER, Span(span.start - len(prefix.group()), span.end)
    if match.group().startswith("바꿔") and (prefix := _PRESENT.search(head)):
        return WriteMood.PRESENTATION, Span(span.start - len(prefix.group()), span.end)
    if _IMPERATIVE_WORD.search(match.group()) or _IMPERATIVE_TAIL.match(tail):
        return WriteMood.IMPERATIVE, span
    return WriteMood.AMBIGUOUS, span


def _writes(question: str, matches: tuple[re.Match[str], ...], quoted: tuple[Span, ...],
            cancelled: tuple[Span, ...]) -> tuple[list[_Hit], list[_Mark]]:
    hits: list[_Hit] = []
    marks: list[_Mark] = []
    for match in matches:
        mood, scope = _write_mood(question, match, quoted, cancelled)
        hits.append(_Hit(MentionType.WRITE, _span(match), WriteTerm(mood)))
        if mood in {WriteMood.COMPLETED, WriteMood.NEGATED, WriteMood.PARAMETER, WriteMood.PRESENTATION}:
            marks.append((scope, NonRequestReason(mood.value)))
    return hits, marks


def _value_at(question: str, clause: Span, anchor: Span, outputs: tuple[_Output, ...],
              selector: Selector | None, anaphor: bool) -> _Hit | None:
    edge = ValueEdge.POINT if anaphor else ValueEdge.NONE
    start, end = anchor.start, anchor.end
    if anchor.text(question).endswith("사이"):
        edge = ValueEdge.BETWEEN
    offset = _VALUE_OFFSET.match(question, end, clause.end)
    if offset is None:
        offset = _VALUE_OFFSET_FRONT.search(question, clause.start, start)
    offset_status, minutes = OffsetStatus.NONE, None
    if offset:
        start, end = min(start, offset.start()), max(end, offset.end())
        extra_minutes, remainder = divmod(int(offset["seconds"] or "0"), 60)
        if remainder:
            offset_status = OffsetStatus.NOT_INTEGER
        else:
            offset_status = OffsetStatus.MINUTES
            minutes = (int(offset["minutes"]) + extra_minutes) * (-1 if offset["direction"] == "전" else 1)
    if suffix := _VALUE_EDGE.match(question, end, clause.end):
        edge = ValueEdge.FROM if suffix[1] == "부터" else ValueEdge.TO
        end = suffix.end()
    elif offset and offset["direction"] in {"동안", "간"} and re.search(r"부터|그\s*(?:뒤|이후)", question[anchor.start:offset.start("minutes")]):
        # 시작값과 그 값에서 이동한 끝값을 한 구절이 함께 지정합니다.
        edge = ValueEdge.BETWEEN
    elif role := _VALUE_ROLE.match(question, end, clause.end):
        edge = ValueEdge.FROM if role[1] == "시작" else ValueEdge.TO
        end = role.end()
    if not anaphor and selector is None and offset_status == OffsetStatus.NONE and edge == ValueEdge.NONE:
        return None
    return _Hit(MentionType.VALUE, Span(start, end), ValueTerm(outputs, selector, offset_status, minutes, edge, anaphor, None))


def _values(question: str, clause: Span, registered: list[_Hit], instants: frozenset[_Output]) -> list[_Hit]:
    instant_terms = [(item.span, tuple(pair for pair in item.payload.outputs if pair in instants))
                     for item in registered if isinstance(item.payload, OutputTerm)]
    instant_terms = [(span, outputs) for span, outputs in instant_terms if outputs]
    hits: list[_Hit] = []
    anchors: list[Span] = []
    for match in _SELECTED_VALUE.finditer(question, clause.start, clause.end):
        anchor = _span(match)
        outputs = tuple(sorted({pair for span, names in instant_terms if span.overlaps(anchor) for pair in names}))
        anaphor = bool(match["demonstrative"])
        if outputs or instants or anaphor:
            selector = next(kind for kind, _ in _SELECTORS if match[kind.name] is not None)
            hit = _value_at(question, clause, anchor, outputs or tuple(sorted(instants)), selector, anaphor)
            if hit:
                hits.append(hit)
                anchors.append(anchor)
    for match in _ANAPHOR_VALUE.finditer(question, clause.start, clause.end):
        anchor = _span(match)
        if not any(span.overlaps(anchor) for span in anchors):
            hit = _value_at(question, clause, anchor, (), None, True)
            if hit:
                hits.append(hit)
                anchors.append(anchor)
    for anchor, outputs in instant_terms:
        if not any(span.overlaps(anchor) for span in anchors):
            selector = None
            if prefix := _VALUE_SELECTOR_PRE.search(question, clause.start, anchor.start):
                selector = next(kind for kind, _ in _SELECTORS if prefix[kind.name] is not None)
                anchor = Span(prefix.start(), anchor.end)
            hit = _value_at(question, clause, anchor, outputs, selector, False)
            if hit:
                hits.append(hit)
    return hits


def _role_distance(role: Span, operation: Span) -> tuple[int, Span]:
    return max(operation.start - role.end, role.start - operation.end, 0), role


def _operations(question: str, clause: Span) -> list[_Hit]:
    markers = [_span(match) for match in _ROLE.finditer(question, clause.start, clause.end)]
    hits: list[_Hit] = []
    for kind, pattern in _OPERATIONS:
        for match in pattern.finditer(question, clause.start, clause.end):
            span = _span(match)
            marker = min(markers, key=lambda role: _role_distance(role, span), default=None)
            hits.append(_Hit(MentionType.OPERATION, span, OperationTerm(kind, marker)))
    return hits


def _conditions(question: str, clause: Span, registration: WorkflowRegistration,
                registered: list[_Hit]) -> tuple[list[_Hit], list[_Mark]]:
    hits: list[_Hit] = []
    marks: list[_Mark] = []
    for condition in _CONDITION.finditer(question, clause.start, clause.end):
        predicates: list[tuple[Span, _Output, str]] = []
        for name, rule in registration.intents.items():
            for output_name, output in rule.outputs.items():
                for value, label in output.display_values.items():
                    pattern = re.escape(label).replace(r"\ ", r"\s*")
                    if value == "ONLINE" and label == "연결됨":
                        pattern += r"|연결(?:이\s*)?(?:돼|되어|된)\s*있"
                    if value == "OFFLINE" and label == "연결 끊김":
                        pattern += r"|연결(?:이|은)?\s*끊겨\s*있"
                    for match in re.compile(pattern, re.I).finditer(question, clause.start, condition.end()):
                        predicates.append((Span(match.start(), condition.end()), (name, output_name), value))
        if predicates:
            hits.extend(_Hit(MentionType.CONDITION, span, ConditionTerm(False, output, value))
                        for span, output, value in predicates)
            continue

        existence = _SELF.search(condition.group())
        if existence:
            start = condition.start() + existence.start()
            candidates = [item for item in registered if isinstance(item.payload, OutputTerm)
                          and item.span.end <= start and _EXISTENCE_GAP.fullmatch(question[item.span.end:start])]
            if candidates:
                term = min(candidates, key=lambda item: (start - item.span.end, item.span.start))
                assert isinstance(term.payload, OutputTerm)
                span = Span(term.span.start, condition.end())
                outputs = term.payload.outputs
                hits.append(_Hit(MentionType.CONDITION, span, ConditionTerm(True, outputs[0] if len(outputs) == 1 else None, None)))
                marks.append((span, NonRequestReason.SELF_CONDITION))
                continue
            if communication := re.search(r"통신(?:이|은)?\s*$", question[clause.start:start]):
                span = Span(clause.start + communication.start(), condition.end())
                hits.append(_Hit(MentionType.CONDITION, span, ConditionTerm(True, None, None)))
                marks.append((span, NonRequestReason.SELF_CONDITION))
                continue
        hits.append(_Hit(MentionType.CONDITION, _span(condition), ConditionTerm(False, None, None)))
    return hits, marks


def _references(question: str, clause: Span) -> tuple[list[_Hit], list[_Mark]]:
    hits: list[_Hit] = []
    marks: list[_Mark] = []
    left, right = clause.start, clause.end
    skips = tuple(_SKIP.finditer(question, left, right))
    topic_start = left
    for match in _ANSWER.finditer(question, left, right):
        ordinal = _number(match["ordinal"] or match["alternate"])
        if after := _ANSWER_GROUP.match(question, match.end(), right):
            topic_start = after.end()
        else:
            hits.append(_Hit(MentionType.REFERENCE, _span(match), ReferenceTerm(ReferenceKind.ANSWER, ordinal, None)))
    for match in _ANSWER_TOPIC.finditer(question, topic_start, right):
        topic = Span(*match.span("topic"))
        hits.append(_Hit(MentionType.REFERENCE, _span(match), ReferenceTerm(ReferenceKind.ANSWER, None, topic)))
        marks.append((topic, NonRequestReason.SELECTOR))

    if not hits:
        ordinal_matches = tuple(_RESUME_ORDINAL.finditer(question, left, right))
        for match in (*ordinal_matches, *_RESUME.finditer(question, left, right)):
            if skips and match.end() <= skips[-1].end():
                continue
            if match.re is _RESUME and any(_span(item).covers(_span(match)) for item in ordinal_matches):
                continue
            ordinal = _number(match["ordinal"] or match["alternate"])
            topic = Span(*match.span("topic")) if match.groupdict().get("topic") else None
            hits.append(_Hit(MentionType.REFERENCE, _span(match), ReferenceTerm(ReferenceKind.RESUME, ordinal, topic)))
    cancelled_start = left
    for skip in skips:
        hits.append(_Hit(MentionType.REFERENCE, _span(skip), ReferenceTerm(ReferenceKind.SKIP_RESUME, None, None)))
        marks.append((Span(cancelled_start, skip.end()), NonRequestReason.CANCELLED))
        cancelled_start = skip.end()
    return hits, marks


def _clause_hits(question: str, clause: Clause) -> list[_Hit]:
    left, right = clause.span.start, clause.span.end
    return [
        *(_Hit(MentionType.DISTRIBUTIVE, _span(match), DistributiveTerm(kind))
          for kind, pattern in _DISTRIBUTIVES for match in pattern.finditer(question, left, right)),
        *(_Hit(MentionType.DOC, _span(match), DocTerm(kind))
          for kind, pattern in _DOC_MARKERS for match in pattern.finditer(question, left, right)),
        *(_Hit(MentionType.FORMAT, _span(match), FormatTerm(kind))
          for kind, pattern in _FORMAT_MARKERS for match in pattern.finditer(question, left, right)),
    ]


def _target_modifier(question: str, value: Mention, targets: tuple[Mention, ...]) -> str | None:
    matching = [item for item in targets if item.clause == value.clause and item.span.end <= value.span.start
                and re.fullmatch(r"\s*의\s*", question[item.span.end:value.span.start])]
    return matching[0].id if len(matching) == 1 else None


def _bind_mentions(question: str, hits: list[_Hit], clauses: tuple[Clause, ...],
                   period_links: dict[Span, Span]) -> tuple[Mention, ...]:
    ordered = sorted(dict.fromkeys(hits), key=lambda item: (item.span, item.type))
    mentions = tuple(Mention(f"m{index}", item.type, item.span,
                             next(clause.id for clause in clauses if clause.span.covers(item.span)), item.payload)
                     for index, item in enumerate(ordered, 1))
    period_ids = {item.span: item.id for item in mentions if item.type == MentionType.PERIOD}
    targets = tuple(item for item in mentions if item.type == MentionType.TARGET)
    bound: list[Mention] = []
    for item in mentions:
        payload = item.payload
        if isinstance(payload, PeriodTerm) and item.span in period_links:
            item = replace(item, payload=replace(payload, relative_to=period_ids[period_links[item.span]]))
        if isinstance(payload, ValueTerm):
            item = replace(item, payload=replace(payload, target_modifier=_target_modifier(question, item, targets)))
        bound.append(item)
    return tuple(bound)


def analyze_text(question: str, registration: WorkflowRegistration, zone: ZoneInfo,
                 reference: datetime) -> TextAnalysis:
    """마스킹한 현재 질문에서 절, 모든 유형의 언급, 문법상 확실한 비요청 기록을 결정적으로 만듭니다."""
    quoted, commands = _quoted(question)
    periods = find_periods(question, zone, reference)
    targets = _targets(question, registration, commands)
    quoted_identifiers = {Span(item.span.start - 1, item.span.end + 1) for item in targets
                          if isinstance(item.payload, TargetTerm) and item.payload.kind == TargetKind.EXPLICIT
                          and 0 < item.span.start and item.span.end < len(question)}
    quoted = tuple(span for span in quoted if span not in quoted_identifiers)
    write_matches = tuple(_WRITE.finditer(question))
    clauses = _clauses(question, (*quoted, *(period.span for period in periods), *(item.span for item in targets),
                                  *(_span(match) for match in write_matches)))
    cancelled = _cancelled(question, clauses, quoted)
    semantic = _mask(question, tuple(_span(match) for match in _IDENTIFIER_WORD.finditer(question)))
    excluded = tuple(_span(match) for match in _EXCLUDED.finditer(question))
    instants = frozenset((name, output_name) for name, rule in registration.intents.items()
                         for output_name, output in rule.outputs.items() if output.kind == "instant")

    writes, write_marks = _writes(question, write_matches, quoted, cancelled)
    hits = [*targets, *writes]
    marks: list[_Mark] = [*write_marks, *((span, NonRequestReason.QUOTED) for span in quoted),
                         *((span, NonRequestReason.CANCELLED) for span in cancelled)]
    period_links = {period.span: periods[period.relative_to].span for period in periods if period.relative_to is not None}
    hits.extend(_Hit(MentionType.PERIOD, period.span,
                     PeriodTerm(period.kind, period.edge, period.status, period.start, period.end, None)) for period in periods)
    for clause in clauses:
        concessions = tuple(_span(match) for match in _CONCESSIVE.finditer(question, clause.span.start, clause.span.end))
        registered = _registered_mentions(question, semantic, registration, clause, excluded, concessions, targets)
        conditions, condition_marks = _conditions(question, clause.span, registration, registered)
        references, reference_marks = _references(question, clause.span)
        hits.extend((*registered, *conditions, *references, *_values(question, clause.span, registered, instants),
                     *_operations(question, clause.span), *_clause_hits(question, clause)))
        marks.extend((*condition_marks, *reference_marks))
        marks.extend((span, NonRequestReason.CONCESSIVE) for span in concessions)
        # 제외 표현은 앞쪽의 일치한 산출물과 나머지 요청을 구분합니다.
        marks.extend((item.span, NonRequestReason.EXCLUDED) for item in registered
                     if isinstance(item.payload, OutputTerm) and item.payload.state == OutputState.EXCLUDED)
        if clause.mood == ClauseMood.BACKGROUND:
            marks.append((clause.span, NonRequestReason.BACKGROUND))

    mentions = _bind_mentions(question, hits, clauses, period_links)
    non_requests = tuple(NonRequest(span, reason, clause.id,
                                    tuple(item.id for item in mentions if item.clause == clause.id and span.covers(item.span)))
                         for span, reason in sorted(set(marks)) for clause in clauses if clause.span.overlaps(span))
    return TextAnalysis(question, clauses, mentions, non_requests)
