import re
from datetime import UTC, date, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from .classification import (
    BoundEdge, ContextPeriod, ContractError, DependentPeriod, ExplicitEdge, Span, bindings,
)
from .model_contract import fingerprint
from .wire import ApiProblem, EPOCH, TIME, _time, _timezone

CLAUSE = re.compile(r"[;?!。\n]+|\.(?=\s|$)|,\s+|\s+(?:그리고|또한|그런데)\s+"
                    r"|(?:(?<=알려)|(?<=보여)|(?<=설명해)|(?<=확인해)|(?<=조회해)|(?<=조사해)|(?<=설명)|(?<=안내))"
                    r"\s*(?:주(?:시)?|하)고\s+")
# 업무 용어 뒤에서 그 용어를 따로 요청하는 표현입니다.
REQUEST = re.compile(r"알려|보여|조회|보고|확인|[,.!?]|[고와과]\s")
WRITE = re.compile(r"(?:변경|수정|등록|삭제|실행|재시작|초기화|시작|중지|정지|저장|설정|재처리|재전송|"
                   r"제거|발급|확정\s*처리|종료\s*처리|정상\s*처리로\s*표시)\s*(?:좀\s*)?"
                   r"(?:해|하여|하라|해라|하세요)|바꿔(?:\s*(?:줘|주세요))?|늘려\s*(?:줘|주(?:시)?세(?:요)?|주십시오)|바꾸세요"
                   r"|(?:직접|실제로|새로)\s*(?:직접\s*|실제로\s*|새로\s*)*접속\s*해\s*(?:볼|봐|줘|주)"
                   r"|\b(?:delete|restart|update|execute|write|change)\b"
                   r"|명령(?:을|를)?\s*(?:(?:지금|즉시|바로|좀|실제로)\s*)*(?:(?:보내|(?:전송|송신|발송)\s*해)"
                   r"\s*(?:줘|주(?:시)?세(?:요)?|주십시오)|(?:전송|송신|발송)\s*(?:하라|하세요))", re.I)
HELP = re.compile(r"^\s*(?:안녕(?:하세요|하십니까)?|도움말|감사합니다|고마워|hello|hi|help)[!?.\s]*$", re.I)
# 조회하거나 설명할 자료의 범위를 명시한 구절만 분리합니다. MES 연동 기록과 같은 TC 관측은 유지합니다.
TC_FOREIGN_SOURCE = re.compile(r"^\s*(?:WM(?:S)?|ERP|HRM|QMS|(?:사내\s*)?인사\s*(?:시스템|포털)|게임(?:\s*서버)?"
                               r"|(?:카드\s*)?경비\s*시스템|(?:개인\s*일정|전자책|(?:제\s*)?채팅)\s*앱|(?:비행|열차\s*모형|온라인\s*강의)\s*시뮬레이터"
                               r"|문서\s*관리\s*사이트|온라인\s*전시장|(?:영화\s*)?음향\s*편집\s*프로그램"
                               r"|(?:별도로\s*)?(?:내\s*|제\s*|개인\s*)?(?:노트북|블로그)|집\s*공유기"
                               r"|온라인\s*스토어|고객\s*문의\s*챗봇|외부\s*고객\s*지원|외부\s*우편)"
                               r"\s*(?:시스템\s*|화면\s*|투어\s*)?(?:에서(?:도)?|[에의을를이가](?=\s)|기준으로|(?=\s))"
                               r"|^\s*MES\s*에서[^;?!。\n]*생산\s*오더", re.I)
TC_SOURCE = re.compile(r"(?<![\w-])TC(?:\s*(?:에서|의|화면|로그|설비)|\b)", re.I)
TC_OBSERVATION = re.compile(r"(?<![\w-])TC\s*(?:(?:에서|가)[^;?!\n]*(?:기록(?:한|된|을)|관측(?:한|된|을))"
                            r"|(?:의|에서)?\s*(?:통신\s*)?(?:로그|기록)(?:에서|으로|의))", re.I)
COORDINATE = re.compile(r"[와과랑]\s+|\s+및\s+")
FOREIGN_FOLLOWUP = re.compile(r"(?:조회|확인|검색|설명|문의)(?:하|해\s*주(?:시)?)고\s+")
FOREIGN_JOINT = re.compile(r"[와과랑]\s+|\s+(?:그리고|및|이어서|별도로)\s+|(?:한|해|하고|주신)\s*(?:뒤|다음)\s+")
FOREIGN_TASK = re.compile(r"(?:날씨|기온|강수량|비가\s*(?:오|올|내리|내릴)|눈이\s*(?:오|올|내리|내릴)|"
                          r"레시피\s+(?:한\s*편|추천)|여행\s*(?:때|경비|일정)|동호회\s+(?:운동|일정)|"
                          r"택배\s*(?:운송장|배송|가\s*늦)|스트레칭\s*자세|엑셀에서|건강\s*(?:상담|검진)|"
                          r"식료품|의류|가계부|공기청정기|캠핑|초콜릿|카메라\s*플래시|블루투스\s*스피커|"
                          r"오디오\s*장비|밥을?\s+(?:한\s*공기|짓)|집에서[^;?!]*정리\s*방법|일반적인\s*업무\s*인수인계)")
TRANSLATION = re.compile(r"(?:[가-힣]+로\s+)?(?:번역|통역)\s*(?:해|하라|하세요|해라|할\s*수)")
IDENTIFIER_WORD = re.compile(r"(?<![a-zA-Z0-9_-])[A-Za-z][A-Za-z0-9]+[_-][A-Za-z0-9][A-Za-z0-9_-]*")
QUOTED_COMMAND = re.compile(r"[‘“\"'][^’”\"'\n]+[’”\"'](?=\s*(?:같은\s*말|라는\s*(?:말|문장|요청)|가\s*보입니다))")
QUOTED_ACTION = re.compile(r"(?:입력|말|요청)하면\s*어떤\s*처리|(?:적힌|나온)\s*실행\s*요청[^?!]*(?:차이|설명)")
DECLINED_READ = re.compile(r"(?:말고|알고\s*싶었는데\s*지금은)")
TC_OTHER_ACCOUNT = re.compile(r"(?:동료|다른\s*(?:사람|사용자))[^;?!]*계정[^;?!]*(?:부여|할당|유효)[^;?!]*(?:권한|조회)")
TC_HISTORICAL_STATE = re.compile(r"(?:어제|그제|지난|[0-9]+\s*년\s*[0-9]+\s*월)[^;?!]*"
                                 r"(?:연결\s*상태|운영\s*상태\s*조회)")
TC_HISTORY_SUBJECT = re.compile(r"통신|송수신|메시지|DLQ|등록|현재|지금|마지막|최종|비교", re.I)
CAPABILITY_QUESTION = re.compile(r"(?:설명하는|조회하는|조사하는)\s*질문(?:도|을|은)?\s*할\s*수\s*있")
REQUEST_TAIL = re.compile(r"(?:(?:알려|보여|확인해|조회해|설명해|조사해)\s*(?:줘|주(?:시)?세(?:요)?|주십시오)?|"
                          r"(?:같이|함께|각각|만|도|좀)|[\W_])+", re.I)
OUTSIDE_SCOPE_END = re.compile(r"[;,.?!。]+|\s*주(?:시)?고(?=\s)|")
REFERENTIAL = re.compile(r"그\s*(?:설비|장비|대상)|같은\s*(?:설비|장비|대상)|해당\s*(?:설비|장비)|\b(?:same|that|it)\b", re.I)
HISTORY_PERIOD = re.compile(r"(?:같은|그|이전|아까|직전)\s*(?:기간|시간|구간)|\b(?:same|previous)\s+(?:range|period|time)\b", re.I)
LAST = re.compile(r"마지막|최종|가장\s*늦|latest|last", re.I)
FIRST = re.compile(r"최초|첫(?:\s|번)|가장\s*이르|earliest|first", re.I)
NEXT = re.compile(r"다시|이후|뒤|후속|부터|까지|기준|\b(?:after|follow.up|again)\b", re.I)
TIME_SLOTS = re.compile(r"(?:시작|출발)(?:\s*시각)?(?:은|이|을)\s+.+?(?:기준|부터).+?(?:끝|종료)(?:\s*시각)?(?:은|이|를)", re.I)
COUNT = re.compile(r"몇\s*건|건수|개수|count", re.I)
DIFFERENCE = re.compile(r"보다|늘었|많았|줄었|차이|\bdifference\b", re.I)
COMPARE = re.compile(r"비교|\bcompare\b", re.I)
SUM = re.compile(r"합계|합산|\bsum\b", re.I)
PRESENTATION = (
    ("LIST", re.compile(r"목록(?:으로|만)|(?:표|리스트)로|\b(?:as a list|as a table)\b", re.I)),
    ("BRIEF", re.compile(r"짧게|간단히|요약|한\s*줄|brief|summarize", re.I)),
    ("RESTYLE", re.compile(r"형식|말투|다시\s*(?:써|표현)|rephrase|restyle", re.I)),
)
FORMAT_ONLY = re.compile(r"(?:(?:이전|직전|아까|마지막|그|앞의|두|첫\s*번째|[0-9]+\s*번째)"
                         r"|답변|답|내용|중|다시|바꿔|정리|보여|해|써|줘|주세(?:요)?|로|을|를|만|\s|[.?!])*", re.I)
CLARIFICATION_REPLY = re.compile(r"\s*(?:이요|요|로|으로|입니다|이에요|예요|맞아요|(?:으)?로\s*"
                                 r"(?:변경|수정|정정)해\s*(?:줘|주세요))?[.?!\s]*$")
RESUME_REFERENCE = re.compile(r"(?:[1-9]\d*|첫)\s*번째|첫\s*요구|(?:이전|앞의|앞서|직전|마지막|바로\s*전|그|해당)"
                              r"\s*(?:요구|요청|질문|확인)|보충|정정|말고|대신|바꿔|고쳐")
ISO = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:\d{2})?"
ZONE = r"Z|UTC(?:[+-]\d{1,2}(?::\d{2})?)?|[+-]\d{2}:\d{2}|[A-Za-z_]+/[A-Za-z_/]+"
DAY = r"오늘|어제|그제|\d{4}-\d{2}-\d{2}|(?:\d{4}\s*년\s*)?\d{1,2}\s*월\s*\d{1,2}\s*일"
CLOCK = r"(?P<noon>정오)|(?:(?P<period>오전|오후)\s*)?(?P<hour>\d{1,2})\s*시(?:\s*(?P<minute>\d{1,2})\s*분)?"
LOCAL = rf"(?P<day>{DAY})(?:\s*(?:{CLOCK}))?(?:[ ]*(?P<zone>{ZONE}))?"
TIME_TOKEN = re.compile(rf"(?<![\dT])(?:{ISO}|{LOCAL})(?![\dT])")
LITERAL_TIME = re.compile(LOCAL)
MONTH_DAY = re.compile(r"(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일")
RANGE_FROM = re.compile(r"\s*부터\s*")
RANGE_TO = re.compile(r"\s*(까지|$)")
END_CLOCK = re.compile(rf"(?:{CLOCK})(?:\s*(?P<zone>{ZONE}))?")


def _match(patterns, text):
    return [match for pattern in patterns for match in re.finditer(pattern, text, flags=re.I)]


def _semantic_text(text):
    # 구절 좌표를 유지하면서 식별자나 인용 속 어휘가 요청 행위·산출물이 되는 것을 막습니다.
    for pattern, marker in ((QUOTED_COMMAND, " "), (IDENTIFIER_WORD, "#")):
        text = pattern.sub(lambda match: marker * len(match.group()), text)
    return text


def _requested_outputs(intent, text):
    """구절이 요청한 산출물을 돌려줍니다.

    모든 산출물의 용어에 공통으로 맞은 구절(예: `Flow`, `메시지 정의`)은 산출물을 가르지 않는 의도의 주제어입니다.
    어느 산출물에만 맞은 구절이 있으면 그 산출물만 요청한 것이고, 주제어만 있으면 주제어가 맞은 산출물을 모두 요청한 것입니다.
    """
    found = {name: {match.span() for match in _match(output.matches, _semantic_text(text))}
             for name, output in intent.outputs.items()}
    common = set.intersection(*found.values()) if found else set()
    specific = {name for name, spans in found.items() if spans - common}
    return specific or {name for name, spans in found.items() if spans}


def _span(start, end):
    return {"start": start, "end": end}


def _canonical_time(value):
    seconds, nanos = value
    day = EPOCH + timedelta(seconds=seconds)
    fraction = f".{nanos:09d}".rstrip("0") if nanos else ""
    return day.isoformat(timespec="seconds")[:-6] + fraction + "Z"


def _time_matches(text, start=0, end=None):
    end = len(text) if end is None else end
    for match in TIME_TOKEN.finditer(text, start, end):
        yield match
        following = RANGE_FROM.match(text, match.end(), end)
        if following and (match["hour"] is not None or match["noon"] is not None):
            abbreviated = END_CLOCK.match(text, following.end(), end)
            if abbreviated and RANGE_TO.match(text, abbreviated.end(), end):
                yield abbreviated


def _parse_time(text, zone, reference):
    text = text.strip()
    if TIME.fullmatch(text):
        return _time(text, zone), None
    match = LITERAL_TIME.fullmatch(text)
    if not match:
        raise ValueError("시각을 확인해 주세요")
    day, period, hour, minute, offset = match.group("day", "period", "hour", "minute", "zone")
    local_zone = _timezone(offset) if offset else zone
    if day in {"오늘", "어제", "그제"}:
        distance = {"오늘": 0, "어제": 1, "그제": 2}[day]
        date_text = (reference.astimezone(local_zone).date() - timedelta(days=distance)).isoformat()
    elif month_day := MONTH_DAY.fullmatch(day):
        year, month, day_of_month = month_day.groups()
        date_text = date(int(year) if year else reference.astimezone(local_zone).year,
                         int(month), int(day_of_month)).isoformat()
    else:
        date_text = day
    if match["noon"] is not None:
        return _time(date_text + "T12:00:00", local_zone), None
    if hour is None:
        following = (datetime.fromisoformat(date_text) + timedelta(days=1)).date().isoformat()
        return _time(date_text + "T00:00:00", local_zone), _time(following + "T00:00:00", local_zone)
    value = int(hour)
    if period:
        if not 1 <= value <= 12:
            raise ValueError("오전과 오후 시각을 확인해 주세요")
        value = value % 12 + (12 if period == "오후" else 0)
    return _time(f"{date_text}T{value:02d}:{int(minute or '0'):02d}:00", local_zone), None


def _window(text, zone, reference):
    matches = list(_time_matches(text))
    if len(matches) == 1 and matches[0].group().strip() == text.strip():
        start, end = _parse_time(matches[0].group(), zone, reference)
        if end is not None:
            return _canonical_time(start), _canonical_time(end)
    if len(matches) == 2:
        between = text[matches[0].end():matches[1].start()].strip()
        after = text[matches[1].end():].strip()
        if not text[:matches[0].start()].strip() and between in {"~", "부터", "-", "to"} and after in {"", "까지"}:
            first, last = matches
            start, _ = _parse_time(first.group(), zone, reference)
            end_text = last.group()
            if last.re is END_CLOCK:
                # 생략된 날짜·오전/오후·시간대는 같은 구간의 시작 표현을 따릅니다.
                period = first["period"] if last["hour"] is not None and last["period"] is None else None
                offset = first["zone"] if last["zone"] is None else None
                end_text = " ".join(part for part in (first["day"], period, end_text, offset) if part)
            end, end_day = _parse_time(end_text, zone, reference)
            if end_day is not None and after == "까지":
                end = end_day
            if start < end:
                return _canonical_time(start), _canonical_time(end)
    raise ValueError("조회 기간을 확인해 주세요")


def _valid_window(period, max_minutes):
    if period is None:
        return True
    first, last = (_time(value, UTC) for value in period)
    return first < last and (last[0] - first[0]) * 10**9 + last[1] - first[1] <= max_minutes * 60 * 10**9


def resolve_references(fields, registration, admitted, authorize):
    """비동기 호스트 승인 전에 이번 요청의 후보와 고정 기간을 만듭니다."""
    context = fields.get("context") or {}
    zone = _timezone(context.get("timezone", registration.timezone))
    seconds, nanos = _time(context["referenceTime"], zone) if context else (None, None)
    reference = admitted if seconds is None else EPOCH + timedelta(seconds=seconds, microseconds=nanos // 1000)
    candidates = {}
    for item in fields.get("resourceRefs") or []:
        target_type, value = item["type"], item["ref"]
        pattern = registration.reference_patterns.get(target_type)
        if pattern is None:
            continue
        candidates[(target_type, value)] = authorize(target_type, value) if re.fullmatch(pattern, value, flags=re.I) else None
    window = context.get("timeWindow")
    period = tuple(_canonical_time(_time(window[key], zone)) for key in ("from", "to")) if window else None
    return candidates, period, zone, reference


def _clause_ranges(text):
    start = 0
    for separator in CLAUSE.finditer(text):
        end = separator.start()
        if text[start:end].strip():
            yield start, end
        start = separator.end()
    if text[start:].strip():
        yield start, len(text)


def _foreign_subject(clause):
    text = _semantic_text(clause)
    return (TC_FOREIGN_SOURCE.match(text) and not TC_OBSERVATION.search(text) or TC_OTHER_ACCOUNT.search(text)
            or re.search(r"시뮬레이터(?:의)?\s*카탈로그", text)
            or (TC_HISTORICAL_STATE.search(text) and not TC_HISTORY_SUBJECT.search(text))
            or (FOREIGN_TASK.search(text) and not TC_SOURCE.search(text) and not IDENTIFIER_WORD.search(clause)))


def _scope_clauses(question, registration):
    tc = any(rule.source.startswith("tc.") for rule in registration.intents.values())
    for left, right in _clause_ranges(question):
        clause = question[left:right]
        if not tc:
            yield left, right, False
            continue
        if TRANSLATION.search(_semantic_text(clause)):
            yield left, right, True
            continue
        for joint in FOREIGN_JOINT.finditer(question, left, right):
            prefix = question[left:joint.start()]
            remainder = question[joint.end():right]
            if not _foreign_subject(prefix) and _foreign_subject(remainder) and any(
                    _match(rule.matches, _semantic_text(prefix)) for rule in registration.intents.values()):
                yield left, joint.start(), False
                yield joint.end(), right, True
                break
        else:
            joint = None
        if joint is not None:
            continue
        if not _foreign_subject(clause):
            yield left, right, False
            continue
        # 외부 시스템의 조회 뒤에 TC 또는 명시 설비를 주어로 한 별개 조회가 이어질 수 있습니다.
        joints = sorted([*FOREIGN_FOLLOWUP.finditer(question, left, right), *FOREIGN_JOINT.finditer(question, left, right)],
                        key=lambda match: match.start())
        for joint in joints:
            rest = (joint.end(), right)
            remainder = question[slice(*rest)]
            if TC_SOURCE.match(remainder) or IDENTIFIER_WORD.match(remainder) and any(
                    _match(rule.matches, _semantic_text(remainder)) for rule in registration.intents.values()):
                yield left, joint.end() if joint.re is FOREIGN_FOLLOWUP else joint.start(), True
                yield rest[0], rest[1], False
                break
        else:
            yield left, right, True


def _tc_action(clause):
    if re.search(r"(?:방법|사용법|어떻게|어디(?:서|에서)|어느\s*(?:메뉴|화면|탭|버튼)|[가-힣]+는\s*법)"
                 r"[^;?!]*$", clause) and not re.search(r"차이|다른\s*점|구별|의미|뜻", clause):
        return "HOW_TO"
    if QUOTED_ACTION.search(clause) or re.search(r"차이|다른\s*점|(?:어떤|무슨)\s*의미|(?:어떻게|무엇이)\s*다르", clause):
        return "EXPLAIN"
    return None


def _evidence_ranges(clause, intent):
    # 서로 떨어진 대상·행위 단서도 같은 요청 구절에서 함께 확인합니다.
    for group in intent.evidence:
        matches = [re.search(pattern, clause, re.I) for pattern in group]
        if all(matches):
            yield min(match.start() for match in matches), max(match.end() for match in matches)


def expectations(question, registration):
    expected = []
    tc = any(rule.source.startswith("tc.") for rule in registration.intents.values())
    for start, end, outside in _scope_clauses(question, registration):
        if outside:
            continue
        original = question[start:end]
        clause = _semantic_text(original)
        write = list(WRITE.finditer(clause))
        intents = [(match.start(), match.end(), intent_id, intent) for intent_id, intent in registration.intents.items()
                   for match in _match(intent.matches, clause)]
        direct = {intent_id for _, _, intent_id, _ in intents}
        ranges = [(left, right) for left, right, _, _ in intents]
        intents.extend(
            (left, right, intent_id, intent)
            for intent_id, intent in registration.intents.items() if intent_id not in direct
            for left, right in _evidence_ranges(clause, intent)
            if not any(left < finish and begin < right for begin, finish in ranges)
        )
        if tc:
            if excluded := DECLINED_READ.search(clause):
                if any(match.start() > excluded.end() for match in write):
                    intents = [item for item in intents if item[0] >= excluded.end()]
            # 요청 행위가 용어와 달라지는 구절만 다시 판정합니다. 쉼표로 분리되지 않은 병렬 주제는 개별 용어를 사용합니다.
            if CAPABILITY_QUESTION.search(clause):
                expected.append({"intent": "GENERAL_HELP", "start": start, "end": end, "clause": (start, end), "outputs": []})
                continue
            action = _tc_action(clause)
            if action and not any(COORDINATE.search(clause[entry[1]:]) for entry in intents if entry[3].action != "READ"):
                qualified = [item for item in intents if item[3].action == action]
                if qualified and action == "EXPLAIN" and not re.search(r"(?:[와과랑]|및)\s+TC(?:에서|의|\s)", clause):
                    intents = qualified
                elif qualified and all(item[2] == "permissions" or item[3].action == "HOW_TO" for item in intents):
                    intents = qualified
        # 겹친 용어는 등록 표현이 가리킨 가장 구체적인 구절을 사용합니다.
        intents.sort(key=lambda item: (-(item[1] - item[0]), item[0], item[2]))
        selected = []
        for left, right, intent_id, intent in intents:
            if any(left < finish and begin < right for begin, finish, *_ in selected):
                continue
            selected.append((left, right, intent_id, intent))
        selected.sort()
        merged = []
        for left, right, intent_id, intent in selected:
            between = clause[merged[-1][1]:left] if merged else ""
            # 송신·수신 메시지를 한 TC 기록에서 찾는 경우 메시지가 검색 대상이고 기록은 근거입니다.
            record_source = (intent.action == "READ" and intent.source == "tc.commLogs.search"
                             and re.match(r"\s*중(?:에서)?\s+", between)
                             and TC_OBSERVATION.search(clause, merged[-1][1]) and not REQUEST.search(between))
            if merged and merged[-1][2] == intent_id and (
                    re.fullmatch(r"[\s,와과·및]*(?:현재\s*)?", between) or record_source):
                previous = merged.pop()
                merged.append((previous[0], right, intent_id, intent))
            else:
                merged.append((left, right, intent_id, intent))
        selected = merged
        for position, (left, right, intent_id, intent) in enumerate(selected):
            before = selected[position - 1][1] if position else 0
            after = selected[position + 1][0] if position + 1 < len(selected) else len(clause)
            if any(right <= match.start() < after and not REQUEST.search(clause[right:match.start()]) for match in write):
                continue
            # 사용법 구절이 요청 표현 없이 바로 뒤따르는 업무 용어는 사용법의 대상이므로 업무 조회를 기대하지 않습니다.
            if (intent.tool is not None and position + 1 < len(selected) and selected[position + 1][3].action == "HOW_TO"
                    and not REQUEST.search(clause[right:after])):
                continue
            local = original[before:after]
            outputs = _requested_outputs(intent, local)
            if not outputs:
                outputs = {next(iter(intent.outputs))}
            # lead는 앞 요구 용어가 끝난 위치로, lead부터 이 용어 앞까지가 이 요구를 꾸미는 구간입니다.
            expected.append({"intent": intent_id, "start": start + left, "end": start + right,
                             "clause": (start, end), "outputs": sorted(outputs), "lead": start + before})
            if intent.period_required and LAST.search(local) and NEXT.search(local) and re.search(r"\d+\s*분(?:간|동안)", local):
                trigger = re.search(r"다시|재조회|조회", local[LAST.search(local).end():])
                if trigger:
                    offset = start + before + LAST.search(local).end()
                    expected.append({"intent": intent_id, "start": offset + trigger.start(),
                                     "end": offset + trigger.end(), "clause": (start, end),
                                     "outputs": [next(iter(intent.outputs))], "derived": True})
        for match in write:
            expected.append({"intent": "UNSUPPORTED", "start": start + match.start(), "end": start + match.end(),
                             "clause": (start, end), "outputs": []})
    if not expected and HELP.fullmatch(question):
        expected.append({"intent": "GENERAL_HELP", "start": 0, "end": len(question),
                         "clause": (0, len(question)), "outputs": []})
    return sorted(expected, key=lambda value: (value["start"], value["end"]))


def _outside_scope_spans(question, registration, clauses, expected):
    """등록 요구를 가리지 않고 별개 의도로 분류할 수 있는 현행 질문의 구간입니다."""
    mode = next((pattern for _, pattern in PRESENTATION if pattern.search(question)), None)
    if not expected and mode and FORMAT_ONLY.fullmatch(mode.sub("", question)):
        return []
    spans = []
    for left, right, _ in clauses:
        local = [item for item in expected if left <= item["start"] < right]
        if not local and any(char.isalnum() for char in question[left:right]):
            spans.append((left, OUTSIDE_SCOPE_END.match(question, right).end()))
            continue
        # 접속 조사가 마지막 등록 용어에 직접 이어진 경우에만 나머지 구절을 따로 받을 수 있습니다.
        if local and (joint := COORDINATE.match(question, max(item["end"] for item in local), right)):
            tail = question[joint.end():right]
            # 등록 IP와 포트처럼 뒤에 나온 같은 의도의 산출물은 독립된 범위 밖 요청이 아닙니다.
            if not any(_requested_outputs(rule, tail) for item in local
                       if (rule := registration.intents.get(item["intent"])) is not None):
                spans.append((joint.end(), OUTSIDE_SCOPE_END.match(question, right).end()))
        if local and (rule := registration.intents.get(local[0]["intent"])) is not None:
            for joint in COORDINATE.finditer(question, left, local[0]["start"]):
                if any(start == joint.end() for start, _, _ in _explicit_options(
                        question, rule, registration, (joint.end(), right))):
                    spans.append((left, joint.start()))
                    break
    return [(left, right) for left, right in spans if left < right and not REQUEST_TAIL.fullmatch(question[left:right])]


def _scope_only(question, clauses):
    return len(clauses) == 1 and clauses[0][2] and not question[:clauses[0][0]].strip()


def _uncertain_coverage(question, registration, clauses, expected):
    """구절 일부만 등록 용어로 확인되면 다른 행위를 생성 문법에서 닫을 수 없습니다."""
    for left, right, outside in clauses:
        if outside:
            continue
        local = [entry for entry in expected if left <= entry["start"] < right]
        if not local:
            return True
        for joint in COORDINATE.finditer(question, left, right):
            if any(entry["start"] < joint.start() < entry["end"] for entry in local):
                continue
            if any(entry["start"] >= joint.end() for entry in local):
                continue
            tail = question[joint.end():right]
            if any(_requested_outputs(rule, tail) for item in local
                   if (rule := registration.intents.get(item["intent"])) is not None):
                continue
            if re.search(r"(?:메시지|권한|상태|항목|번호|기록|실행|Flow|방법|\b법\b)|[가-힣]+는\s*법", _semantic_text(tail), re.I):
                return True
    return False


def _required_mixed_scope(question, registration, clauses, expected, outside_spans, references):
    if len(clauses) != 2 or len(expected) != 1 or len(outside_spans) != 1 or registration.max_needs < 2:
        return None
    inside = [clause for clause in clauses if not clause[2]]
    entry, = expected
    if (len(inside) != 1 or entry["clause"] != inside[0][:2] or entry.get("derived")
            or _mentions_resume(question, references) or _uncertain_coverage(question, registration, clauses, expected)):
        return None
    rule = registration.intents.get(entry["intent"])
    if rule is None or rule.conditions or not _match(rule.matches, _semantic_text(question[slice(*entry["clause"])])):
        return None
    if rule.target_type is not None and len(_explicit_options(question, rule, registration, entry["clause"])) != 1:
        return None
    external = next((left, OUTSIDE_SCOPE_END.match(question, right).end()) for left, right, outside in clauses if outside)
    if external != outside_spans[0]:
        return None
    return external


def _presentation_mode(question, clauses):
    return next(((kind, pattern) for kind, pattern in PRESENTATION
                 if any(pattern.search(_semantic_text(question[left:right])) for left, right, outside in clauses if not outside)), None)


def _single_observation(question, registration, expected, outside_spans):
    if len(expected) != 1 or outside_spans:
        return False
    entry, = expected
    rule = registration.intents.get(entry["intent"])
    if rule is None or rule.source != "tc.eqp.getConnectionState":
        return False
    choices = _explicit_options(question, rule, registration, entry["clause"])
    if len(choices) != 1:
        return False
    left, right, _ = choices[0]
    return re.fullmatch(r"\s*(?:설비\s+)?", question[:left]) is not None and re.fullmatch(
        r"(?:의|\s+설비의?)?\s*마지막\s+연결\s*상태\s*(?:[을를은는이])?\s*"
        r"(?:(?:알려|보여)\s*(?:줘|주(?:시)?세(?:요)?|주십시오)|(?:확인|조회)해\s*(?:줘|주세요))?[.?!\s]*",
        question[right:]) is not None


def classification_limits(question, registration, references, history):
    """계획 단계가 거절할 의도와 대상 선택지를 분류 문법에서 뺄 제한을 돌려줍니다.

    보충·정정 참조, 확인 답변 형태, 원문 요구 없음·초과처럼 계획 단계가 원문 규칙 밖 의도를 받을 수 있는 경우는
    제한하지 않습니다(None). 대상은 의도의 모든 원문 구절에 같은 유형 명시값이 하나씩 있거나 용어를 꾸미는
    명시값이 하나씩 있어 계획 단계가 그 명시 범위만 받는 경우에만 고정합니다. 고정하지 못한 대상의 명시 범위는
    원문 명시값 범위로만 제한합니다(`explicit`).
    """
    shown = [*references, *(ref for turn in history for ref in turn.get("references", []))]
    expected = expectations(question, registration)
    clauses = list(_scope_clauses(question, registration))
    outside_spans = _outside_scope_spans(question, registration, clauses, expected)
    refs = sorted({ref["id"] for ref in shown})
    if _scope_only(question, clauses) and outside_spans:
        return {"intents": [], "targets": {}, "spans": {}, "outputs": {}, "explicit": {}, "refs": refs,
                "special": ["OUT_OF_SCOPE"], "outOfScope": [list(outside_spans[0])], "singleNeed": True}
    if (not expected and not any(outside for _, _, outside in clauses)
            or len(expected) > registration.max_needs or _mentions_resume(question, shown)):
        return None
    times = list(_time_matches(question))
    if len(times) == 1 and CLARIFICATION_REPLY.fullmatch(question[:times[0].start()] + question[times[0].end():]):
        return None
    whole = (0, len(question))
    for rule in registration.intents.values():
        choices = _explicit_options(question, rule, registration, whole)
        if len(choices) == 1 and CLARIFICATION_REPLY.fullmatch(question[:choices[0][0]] + question[choices[0][1]:]):
            return None
    if _uncertain_coverage(question, registration, clauses, expected):
        return None
    intents = sorted({entry["intent"] for entry in expected if entry["intent"] in registration.intents})
    special = {"DIFFERENCE": DIFFERENCE, "COMPARE": COMPARE, "SUM": SUM}
    targets = {}
    for name in intents:
        rule = registration.intents[name]
        entries = [entry for entry in expected if entry["intent"] == name]
        if rule.target_type is None or any(operation in rule.operations and pattern.search(question[slice(*entry["clause"])])
                                           for entry in entries for operation, pattern in special.items()):
            continue
        found = []
        for entry in entries:
            choices = _explicit_options(question, rule, registration, entry["clause"])
            own = _modifier_options(choices, entry) if len(choices) > 1 else []
            found.append(own if len(own) == 1 else choices)
        if all(len(choices) == 1 for choices in found):
            texts = {choices[0][2] for choices in found}
            targets[name] = [[start, end] for start, end, text in _explicit_options(question, rule, registration, whole)
                             if text in texts]
    # 고정하지 못한 대상도 명시(EXPLICIT) 범위는 계획 단계가 받는 원문 명시값의 범위만 남깁니다.
    explicit = {}
    for name in intents:
        rule = registration.intents[name]
        if rule.target_type is None or name in targets:
            continue
        options = {(start, end) for clause in [whole, *(entry["clause"] for entry in expected if entry["intent"] == name)]
                   for start, end, _ in _explicit_options(question, rule, registration, clause)}
        explicit[name] = [list(span) for span in sorted(options)]
    # 요구 구간은 같은 의도의 원문 규칙 구간 하나를 덮어야 계획 단계가 받습니다.
    spans = {name: sorted({(entry["start"], entry["end"]) for entry in expected if entry["intent"] == name})
             for name in intents}
    # 원문 구절이 요청하지 않은 산출물은 계획 단계가 거절하므로 의도별로 원문이 요청한 산출물만 남깁니다.
    outputs = {name: sorted({output for entry in expected if entry["intent"] == name for output in entry["outputs"]})
               for name in intents}
    reserved = {"CLARIFY", *(entry["intent"] for entry in expected if entry["intent"] not in registration.intents)}
    if outside_spans:
        reserved.add("OUT_OF_SCOPE")
    # 요청·이전 대화 참조 대상은 보인 참조의 ID만 계약을 통과합니다.
    mode = _presentation_mode(question, clauses)
    limits = {"intents": intents, "targets": targets,
              "spans": {name: [list(span) for span in ranges] for name, ranges in spans.items()}, "outputs": outputs,
              "explicit": explicit, "special": sorted(reserved), "refs": refs}
    if outside_spans:
        limits["outOfScope"] = [list(span) for span in outside_spans]
    if _single_observation(question, registration, expected, outside_spans):
        limits["singleNeed"] = True
    external = _required_mixed_scope(question, registration, clauses, expected, outside_spans, shown)
    if external:
        left, _ = external
        outside = {"intent": "OUT_OF_SCOPE", "start": left, "end": left + 1, "clause": external, "outputs": []}
        ordered = sorted([*expected, outside], key=lambda entry: entry["start"])
        sequence = _positions(question, registration, ordered, bool(refs))
        for position, entry in zip(sequence, ordered):
            position["start"][0] = entry["clause"][0]
        limits.update(requiredMixedScope=True, sequence=sequence, presentation=mode[0] if mode else None)
    elif expected and not any(left < expected[-1]["start"] for left, _ in outside_spans):
        # 필수가 아닌 범위 밖 구절이 먼저 나오면 등록 요구의 배열 위치가 달라집니다.
        limits.update(sequence=_positions(question, registration, expected, bool(refs)), presentation=mode[0] if mode else None)
    return limits


def _positions(question, registration, expected, referenced):
    """요구 자리마다 계획 단계(`build_requirements`)가 그 자리 요구에 기대하는 값을 같은 함수로 계산합니다.

    요구는 원문 등장 순서이므로(4.3.2) i번째 자리는 i번째 기대 요구(또는 확인 등 특수 의도)로 계획됩니다. 구간 시작은
    앞 기대 요구의 규칙 시작 이상이고 같은 의도의 앞 기대 요구 시작보다 뒤여서, 계획 단계가 이 자리를 다른 기대 요구에
    대응시키지 않습니다. 각 항목의 `None`은 그 값을 계획 단계가 이 자리만으로 정하지 못해 문법을 좁히지 않는다는
    뜻입니다. 대상 없는 의도가 같은 구절의 앞 기대 요구와 같은 의도이면 앞 요구가 그 구절을 함께 답할 수 있어(joined)
    이후 자리의 대응이 달라지므로, 그 요구 앞에서 자리 고정을 멈춥니다.
    """
    lows = [max([expected[index - 1]["start"] if index else 0,
                 *(other["start"] + 1 for other in expected[:index] if other["intent"] == entry["intent"])])
            for index, entry in enumerate(expected)]
    # 같은 시작의 같은 의도 기대 요구는 자리로 가를 수 없어 그 요구부터 자리를 고정하지 않습니다.
    fixed = next((index for index, entry in enumerate(expected)
                  if lows[index] > entry["start"] or (rule := registration.intents.get(entry["intent"])) is not None
                  and rule.target_type is None
                  and any(other["intent"] == entry["intent"] and other["clause"] == entry["clause"] for other in expected[:index])),
                 len(expected))
    times = list(_time_matches(question))
    special = {"DIFFERENCE": DIFFERENCE, "COMPARE": COMPARE, "SUM": SUM}
    positions = []
    for index, entry in enumerate(expected[:fixed]):
        item = {"intent": entry["intent"], "start": [lows[index], entry["start"]], "end": entry["end"], "outputs": None,
                "missing": None, "target": None, "period": None, "dependsOn": None, "operation": None}
        positions.append(item)
        rule = registration.intents.get(entry["intent"])
        if rule is None:
            continue
        left, right = entry["clause"]
        clause = question[left:right]
        # 대상 없는 의도는 같은 구절의 뒤 같은 의도 기대 요구도 함께 답할 수 있어 그 산출물까지 받습니다.
        item["outputs"] = sorted({output for other in expected[index:] if other is entry or rule.target_type is None
                                  and other["intent"] == entry["intent"] and other["clause"] == entry["clause"]
                                  for output in other["outputs"]})
        choices = _explicit_options(question, rule, registration, entry["clause"])
        time_matches = [match for match in times if left <= match.start() and match.end() <= right]
        operation = next((name for name, pattern in special.items() if name in rule.operations and pattern.search(clause)), None)
        if operation:
            count = max(len(choices), len(time_matches), 2)
            if count <= 4:
                item["operation"] = {"kind": operation, "count": count, "roles": _operation_roles(
                    operation, clause, left, choices, time_matches, count)}
            continue
        item["operation"] = {"kind": None, "count": 0, "roles": None}
        # 기대 요구가 모두 계획된다고 보고 계획 단계와 같은 선행값 의존을 구합니다. 자리 고정 밖 생산 요구는 정하지 않습니다.
        dependency = _dependency(question, entry, index, expected, registration) if rule.period_required else None
        settled = dependency is None or dependency[0] < fixed
        all_choices = _explicit_options(question, rule, registration, (0, len(question)))
        prior = [choice for choice in all_choices if choice[1] <= left]
        uncertain = False
        if not choices and len({choice[2] for choice in prior}) == 1:
            if dependency or TIME_SLOTS.search(clause):
                choices = [prior[0]]
            elif REFERENTIAL.search(clause):
                # 그 설비 등 지시어 구절은 권한 차단·이전 대화 참조 포함 여부에 따라 앞 명시값을 대상으로 삼거나 삼지 않습니다.
                uncertain = True
        if rule.target_type is not None:
            chosen = None
            if len(choices) == 1:
                chosen = choices[0]
            elif choices:
                relevant = _modifier_options(choices, entry)
                chosen = relevant[0] if len(relevant) == 1 else None
            texts = {chosen[2]} if chosen else {choice[2] for choice in (prior if uncertain else choices)}
            spans = [[start, end] for start, end, text in all_choices if text in texts]
            if chosen and settled:
                item["target"] = {"explicit": spans, "others": False, "dependency": False}
            elif settled:
                # 명시값이 없는 구절의 요구만 선행 대상 결속을 받고(planning._target), 여러 명시값 중 요구 구간에 따라
                # 대상이 정해지는 요구는 그 명시값들과 대상 없음만 받습니다.
                item["target"] = {"explicit": spans, "others": True,
                                  "dependency": not choices and NEXT.search(question) is not None}
        if rule.period_required and settled:
            item["period"] = {"dependency": None, "span": None}
            if dependency:
                producer, selector, output, offset, explicit, position = dependency
                item["period"]["dependency"] = {"producer": producer, "selector": selector, "output": output,
                                                "offset": list(offset) if offset else None,
                                                "explicit": list(explicit) if explicit else None, "position": position}
            elif time_matches:
                item["period"]["span"] = _expected_period(question, entry, time_matches, include_end_marker=True)
        producers = {dependency[0]} if dependency else set()
        for condition in rule.conditions:
            if _match(condition.matches, clause):
                found = [position for position, other in enumerate(expected) if position != index
                         and other["intent"] == condition.intent and condition.output in other["outputs"]]
                producers.update(found if len(found) == 1 else [])
        target = item["target"]
        if settled and all(producer < fixed for producer in producers) and (
                rule.target_type is None or target is not None and not target["dependency"]):
            item["dependsOn"] = sorted(producers)
        if rule.target_type is not None and target is None:
            continue
        # 원문에 명시된 두 기간 경계 또는 선행값 기간이 있으면 분류에서 기간을 생략하지 않습니다.
        period = item["period"]
        explicit = period["span"] if period else None
        full_period = explicit and len([match for match in time_matches
                                        if explicit[0] <= match.start() and match.end() <= explicit[1]]) == 2
        item["missing"] = sorted(rule.fields - ({"target"} if target and not target["others"] and not referenced else set())
                                 - ({"period"} if period and (period["dependency"] or full_period) else set()))
    return positions


def _expected_period(question, spec, time_matches, *, include_end_marker=False):
    """선행값 의존이 없는 요구의 원문 기간 구절입니다(계획 단계 `build_requirements`의 기대 기간 범위와 같습니다)."""
    first, last = time_matches[0], time_matches[-1]
    ranges = [(begin, finish) for begin, finish in zip(time_matches, time_matches[1:])
              if question[begin.end():finish.start()].strip() in ("~", "부터", "-", "to")]
    if len(time_matches) == 1:
        return [first.start(), last.end()]
    if ranges:
        begin, end = min(ranges, key=lambda bounds: abs(bounds[1].end() - spec["start"]))
        # 생성 문법의 범위는 종료 표현 전체를 포함합니다. 날짜만 쓴 종료점의 '까지'는 그날을 포함합니다.
        marker = RANGE_TO.match(question, end.end(), spec["clause"][1]) if include_end_marker else None
        return [begin.start(), marker.end() if marker and marker[1] == "까지" else end.end()]
    nearest = min(time_matches, key=lambda match: abs(match.start() - spec["start"]))
    return [nearest.start(), nearest.end()]


def _operation_roles(operation, clause, left, choices, time_matches, count):
    """연산 피연산자의 역할을 자리 순서대로 돌려줍니다. 계획 단계가 역할을 원문으로 정하지 않으면 None입니다."""
    if operation != "DIFFERENCE":
        return ["VALUE"] * count
    marker = DIFFERENCE.search(clause)
    points = choices if len(choices) > 1 else [match.span() for match in time_matches]
    if marker is None or marker.group() != "보다" or len(points) != 2 or count != 2:
        return None
    boundary = left + marker.start()
    if not points[0][0] < boundary < points[1][0]:
        return None
    return ["BASELINE", "COMPARAND"]


def _modifier_options(choices, entry):
    """구절의 명시 대상 선택지 중 앞 요구 용어 뒤부터 이 요구 용어 앞까지, 즉 이 요구를 꾸미는 구간에 든 것입니다.

    `A의 X와 B의 Y`처럼 한 구절에 같은 유형 명시값이 여럿이면 각 요구의 대상은 그 용어를 꾸미는 값입니다.
    꾸밈 구간이 없는 기대 요구(파생 요구)는 빈 목록입니다.
    """
    lead = entry.get("lead")
    return [] if lead is None else [choice for choice in choices if lead <= choice[0] and choice[1] <= entry["start"]]


def _matching_ref(refs, *, source, tag, target_type=None):
    return [item for item in refs.values() if item["tag"] == tag and item["kind"] == source
            and (target_type is None or item.get("type") == target_type)]


def _explicit_options(question, intent, registration, clause):
    if intent.target_type is None:
        return []
    left, right = clause
    pattern = registration.identifier_patterns[intent.target_type]
    segment = QUOTED_COMMAND.sub(lambda match: " " * len(match.group()), question[left:right])
    return [(start + left, end + left, question[start + left:end + left])
            for match in re.finditer(pattern, segment, flags=re.I)
            for start, end in [match.span()]]


def _select_ref(refs, expected, chosen_kind, chosen_id, *, tag, target_type=None):
    if chosen_kind in {"REQUEST", "HISTORY"}:
        actual = refs.get(chosen_id)
        if actual is None or actual["tag"] != tag or actual["kind"] != chosen_kind:
            raise ContractError("허용된 참조가 아닙니다")
        if target_type is not None and actual.get("type") != target_type:
            raise ContractError("참조가 등록 대상 유형과 다릅니다")
        if expected is None:
            return None
        if actual != expected:
            raise ContractError("참조가 현재 발화의 대상이나 기간과 다릅니다")
        return actual
    if expected is not None:
        raise ContractError("확정 가능한 참조가 분류에 없습니다")
    return None


def _applicable(refs, kind, tag, target_type=None):
    matches = _matching_ref(refs, source=kind, tag=tag, target_type=target_type)
    return matches[0] if len(matches) == 1 else None


def _same_slots(model, expected):
    return model.start == expected[0] and model.end == expected[1]


def _target(question, slots, intent, refs, choices, all_choices, blocked, blocked_unknown, expected_choice, resume):
    model = slots.target
    request = _applicable(refs, "REQUEST", "target", intent.target_type)
    history = _applicable(refs, "HISTORY", "target", intent.target_type)
    if intent.target_type is None:
        if model.kind != "NONE":
            raise ContractError("대상 없는 의도에 대상을 지정했습니다")
        return None, None
    if model.kind == "DEPENDENCY":
        if expected_choice is not None or choices or not NEXT.search(question):
            raise ContractError("명시 대상과 선행 대상 결속이 일치하지 않습니다")
        return model.model_dump(by_alias=True), None
    if expected_choice is not None:
        if model.kind != "EXPLICIT" or not any(
                _same_slots(model.span, choice) and choice[2] == expected_choice[2] for choice in all_choices):
            raise ContractError("원문 대상과 분류가 일치하지 않습니다")
        marker = fingerprint(expected_choice[2])
        if marker in blocked:
            return None, "DENIED"
        if marker in blocked_unknown:
            return None, "PERMISSION_UNAVAILABLE"
        if request and request["value"] != expected_choice[2]:
            return None, "RESOURCE_NOT_FOUND"
        return expected_choice[2], None
    if model.kind == "EXPLICIT":
        if not any(_same_slots(model.span, choice) for choice in choices):
            raise ContractError("명시 대상의 유형이나 범위가 일치하지 않습니다")
        return None, "RESOURCE_NOT_FOUND"
    if blocked or blocked_unknown:
        if model.kind in {"REQUEST", "HISTORY"}:
            _select_ref(refs, None, model.kind, model.ref, tag="target", target_type=intent.target_type)
        return None, "DENIED" if blocked else "PERMISSION_UNAVAILABLE"
    expected = request or (history if not _matching_ref(refs, source="REQUEST", tag="target", target_type=intent.target_type)
                           and REFERENTIAL.search(question) else None)
    actual = _select_ref(refs, expected, model.kind, model.ref, tag="target", target_type=intent.target_type)
    if actual:
        return actual["value"], None
    if resume and resume.get("target") is not None and model.kind in {"NONE", "AMBIGUOUS"}:
        return resume["target"], None
    return None, "RESOURCE_NOT_FOUND"


def _edge(edge, expected, refs, question, zone, reference, producer, selector, output, offset, label):
    if isinstance(edge, BoundEdge):
        binding = edge.binding
        if (producer is None or binding.producerNeed != producer or binding.selector != selector or binding.output != output
                or expected is not None or (offset is None) != (binding.offsetSpan is None)
                or offset is not None and not _same_slots(binding.offsetSpan, offset)):
            raise ContractError("선행 시간과 소비 경계가 원문과 다릅니다")
        return edge.model_dump(by_alias=True)
    if isinstance(edge, ExplicitEdge):
        if expected is None or not _same_slots(edge.span, expected):
            raise ContractError("원문에 명시된 시간 경계가 아닙니다")
        value, _ = _parse_time(edge.span.text(question), zone, reference)
        return _canonical_time(value)
    if expected != "context" or edge.edge != label:
        raise ContractError("이력 기간의 경계가 원문과 다릅니다")
    ref = _applicable(refs, edge.kind, "period")
    resolved = _select_ref(refs, ref, edge.kind, edge.ref, tag="period")
    return resolved["value"][0 if label == "FROM" else 1] if resolved else None


def _period(question, slots, intent, refs, zone, reference, expected_span, dependency, resume):
    request = _applicable(refs, "REQUEST", "period")
    carry_period = HISTORY_PERIOD.search(question) is not None
    history = _applicable(refs, "HISTORY", "period") if carry_period else None
    if not intent.period_required:
        return None, "TIME_WINDOW_REQUIRED" if expected_span or slots.periodSpan or slots.periodRef else None
    if isinstance(slots.periodRef, DependentPeriod):
        if dependency is None:
            raise ContractError("원문이 요구하지 않은 기간 의존입니다")
        producer, mode, output, offset, explicit, position = dependency
        period = {
            "from": _edge(slots.periodRef.from_, explicit if position == "TO" else None, refs, question, zone,
                          reference, producer, mode, output, None, "FROM"),
            "to": _edge(slots.periodRef.to, explicit if position == "FROM" else None, refs, question, zone,
                        reference, producer, mode, output, offset, "TO"),
        }
        return period, None
    if dependency is not None:
        raise ContractError("원문이 요구한 기간 의존이 빠졌습니다")
    if slots.periodSpan is not None:
        if expected_span is None or not slots.periodSpan.covers(expected_span.start, expected_span.end):
            raise ContractError("명시 기간의 범위가 원문과 다릅니다")
        try:
            period = _window(slots.periodSpan.text(question), zone, reference)
            if (request is not None and tuple(request["value"]) != period
                    or not _valid_window(period, intent.max_minutes)):
                return None, "TIME_WINDOW_REQUIRED"
        except (ValueError, ApiProblem, OverflowError):
            return None, "TIME_WINDOW_REQUIRED"
        return period, None
    if expected_span is not None:
        raise ContractError("확정 가능한 명시 기간이 분류에 없습니다")
    expected = history if carry_period else request
    if isinstance(slots.periodRef, ContextPeriod):
        chosen = _select_ref(refs, expected, slots.periodRef.kind, slots.periodRef.ref, tag="period")
        period = chosen["value"] if chosen else None
    else:
        _select_ref(refs, expected, "NONE", None, tag="period")
        period = resume.get("period") if resume else None
    if carry_period and (history is None or request and tuple(request["value"]) != tuple(history["value"])):
        return None, "TIME_WINDOW_REQUIRED"
    return (period, None) if period and _valid_window(period, intent.max_minutes) else (None, "TIME_WINDOW_REQUIRED")


def _has_ref_id(question, ref):
    return re.search(r"(?<![\w-])" + re.escape(ref["id"]) + r"(?![\w-])", question) is not None


def _mentions_resume(question, references):
    candidates = [ref for ref in references if ref["tag"] == "resume"]
    return bool(candidates and (RESUME_REFERENCE.search(question) or any(_has_ref_id(question, ref) for ref in candidates)))


def _named_ref(question, references, tag, *, automatic=False):
    candidates = [item for item in references.values() if item["tag"] == tag]
    explicit = [item for item in candidates if _has_ref_id(question, item)]
    if explicit:
        return explicit[0] if len(explicit) == 1 else None
    ordinal = re.search(r"([1-9]\d*)\s*번째", question)
    if ordinal or re.search(r"첫\s*(?:번째|답변|요구)", question):
        index = int(ordinal.group(1)) if ordinal else 1
        return candidates[index - 1] if index <= len(candidates) else None
    if re.search(r"직전|마지막|바로\s*전", question) and candidates:
        return candidates[-1]
    return candidates[0] if automatic and len(candidates) == 1 else None


def _selected_id(question, references, tag, chosen, *, automatic):
    expected = _named_ref(question, references, tag, automatic=automatic)
    mentioned = chosen is not None
    if mentioned and (chosen not in references or references[chosen]["tag"] != tag):
        raise ContractError("다른 대화 또는 허용되지 않은 참조입니다")
    if expected is not None and expected["id"] != chosen:
        raise ContractError("발화와 다른 참조를 선택했습니다")
    if expected is None and mentioned and not automatic:
        raise ContractError("새 요청에 이전 참조가 지정되었습니다")
    return expected


def _dependency(question, spec, index, mapped, registration):
    if not registration.intents[spec["intent"]].period_required or not NEXT.search(question):
        return None
    starts = sorted([match for pattern in (LAST, FIRST) for match in pattern.finditer(question)], key=lambda item: item.start())
    if not starts:
        return None
    sources = []
    for position, entry in enumerate(mapped):
        if position == index or not entry or entry.get("derived"):
            continue
        rule = registration.intents.get(entry["intent"])
        if not rule or not any(rule.outputs[output].kind == "instant" for output in entry["outputs"]):
            continue
        for marker in starts:
            if not entry["clause"][0] <= marker.start() < entry["clause"][1] or min(
                    abs(marker.end() - entry["start"]), abs(marker.start() - entry["end"])) > 18:
                continue
            forward = position > index and TIME_SLOTS.search(question[spec["end"]:])
            backward = position < index and (spec.get("derived") or re.search(r"부터|이후", question[marker.end():spec["end"]]))
            if forward or backward:
                sources.append((abs(entry["start"] - spec["start"]), position, entry, marker, forward))
    if not sources:
        return None
    _, producer, source, last, forward = min(sources, key=lambda item: item[:2])
    rule = registration.intents[source["intent"]]
    instant_outputs = [name for name in source["outputs"] if rule.outputs[name].kind == "instant"]
    described = [name for name in instant_outputs if _match(rule.outputs[name].matches, question[slice(*source["clause"])])]
    outputs = described or instant_outputs
    if len(outputs) != 1:
        return None
    portion = re.search(r"[+-]?\d{1,6}\s*분(?:간|동안|\s*(?:뒤|후|까지))", question[last.end():])
    offset = None
    if portion:
        token = re.match(r"[+-]?\d{1,6}\s*분", portion.group())
        offset = (last.end() + portion.start(), last.end() + portion.start() + token.end())
    clause_start, _ = spec["clause"]
    if forward:
        explicit = next((match.span() for match in TIME_TOKEN.finditer(question, spec["end"] + forward.end())), None)
        return producer, "LATEST" if LAST.fullmatch(last.group()) else "EARLIEST", outputs[0], None, explicit, "FROM"
    after = [match.span() for match in TIME_TOKEN.finditer(question) if last.end() <= match.start() < spec["end"]]
    reverse = next((match.span() for match in TIME_TOKEN.finditer(question, clause_start, spec["start"])
                    if re.match(r"\s*부터\s*(?:그\s*시각|마지막\s*통신|최초\s*통신)\s*까지",
                                question[match.end():spec["start"]])), None)
    explicit = reverse or (after[-1] if after and offset is None else None)
    return producer, "LATEST" if LAST.fullmatch(last.group()) else "EARLIEST", outputs[0], offset, explicit, "TO" if reverse else "FROM"


def build_requirements(result, question, registration, references, blocked_types, zone, reference, job_id, options, *, blocked_unknown=None):
    expected = expectations(question, registration)
    clauses = list(_scope_clauses(question, registration))
    outside_spans = _outside_scope_spans(question, registration, clauses, expected)
    outside_needs = [need for need in result.needs if need.intent == "OUT_OF_SCOPE"]
    required_external = _required_mixed_scope(question, registration, clauses, expected, outside_spans, references.values())
    scope_only = _scope_only(question, clauses)
    if scope_only and (len(result.needs) != 1 or not outside_needs):
        raise ContractError("별개 업무 범위의 요청입니다")
    if any(not any(left <= need.span.start < need.span.end <= right for left, right in outside_spans)
           or REQUEST_TAIL.fullmatch(need.span.text(question)) for need in outside_needs):
        raise ContractError("범위 밖 요청은 별개의 원문 구절로 분류해 주세요")
    if any(outside.span.start < need.span.end and need.span.start < outside.span.end
           for outside in outside_needs for need in result.needs if need is not outside):
        raise ContractError("범위 밖 요청과 다른 요구의 원문 구절이 겹칩니다")
    if any(need.span.start < right and left < need.span.end for need in result.needs if need.intent in registration.intents
           for left, right, outside in clauses if outside):
        raise ContractError("범위 밖 구절은 등록 업무로 계획할 수 없습니다")
    for entry in expected:
        left, right = entry["clause"]
        for start, end in outside_spans:
            if left < start < right <= end and any(start <= need.span.start and need.span.end <= end for need in outside_needs):
                entry["clause"] = left, start
            elif left == start < end <= entry["start"] and any(start <= need.span.start and need.span.end <= end
                                                               for need in outside_needs):
                entry["clause"] = end, right
    mode = _presentation_mode(question, clauses)
    presentation_kind = mode[0] if mode else None
    pure = not expected and mode is not None and FORMAT_ONLY.fullmatch(mode[1].sub("", question)) is not None
    supplied = result.presentation
    if supplied is not None and supplied.kind != presentation_kind or supplied is None and presentation_kind is not None:
        raise ContractError("답변 형식이 현재 발화와 다릅니다")
    answer = _selected_id(question, references, "answer", supplied.answerRef if supplied else None, automatic=pure)
    if pure:
        if result.needs:
            raise ContractError("형식 변경에 새 조회가 포함되었습니다")
        return {"requirements": [], "presentation": presentation_kind, "answer": answer, "error": None if answer else "PLAN_INVALID"}
    if supplied and supplied.answerRef is not None:
        raise ContractError("새 조회는 이전 답변을 참조하지 않습니다")

    limit = registration.max_needs
    if result.overflowSpan is not None:
        if len(expected) <= limit or not result.overflowSpan.covers(expected[limit]["start"], expected[limit]["end"]):
            raise ContractError("초과 요구 범위가 원문과 다릅니다")
    if len(expected) > limit:
        return {"requirements": [], "presentation": presentation_kind, "answer": None, "error": "PLAN_INVALID", "overflow": True}
    if len(result.needs) > limit:
        raise ContractError("등록 요구 상한을 넘었습니다")

    mapped = []
    used = set()
    outputs = {}
    requirements = []
    blocked_option = any(
        (rule.tool and options.get("allowTools") is False) or (rule.document and options.get("allowKnowledge") is False)
        for entry in expected if (rule := registration.intents.get(entry["intent"])) is not None
    )
    times = list(_time_matches(question))
    resumes_current_need = _mentions_resume(question, references.values())
    repeated = set()
    for index, need in enumerate(result.needs):
        spec = next((entry for entry in expected if id(entry) not in used and entry["intent"] == need.intent
                     and need.span.covers(entry["start"], entry["end"])), None)
        # 앞 요구가 대응한 원문 구절을 구간만 달리해 다시 낸 요구는 새 원문 요구가 아니므로 앞 요구 하나로 계획합니다.
        if spec is None and any(entry is not None and need.span.covers(entry["start"], entry["end"])
                                and other.model_dump(exclude={"span"}) == need.model_dump(exclude={"span"})
                                for other, entry in zip(result.needs, mapped)):
            repeated.add(index)
        mapped.append(spec)
        if spec:
            used.add(id(spec))
            # 대상 유형이 없는 의도는 대상으로 요구를 나눌 수 없으므로, 요구 구간이 덮는 같은 구절의 같은 의도 용어도
            # 이 요구가 함께 답합니다(주제별로 나눈 요구는 각자의 구간만 덮어 그대로 나뉩니다).
            rule = registration.intents.get(need.intent)
            joined = [entry for entry in expected if rule is not None and rule.target_type is None and id(entry) not in used
                      and entry["intent"] == need.intent and entry["clause"] == spec["clause"]
                      and need.span.covers(entry["start"], entry["end"])]
            used.update(id(entry) for entry in joined)
            outputs[index] = sorted({output for entry in [spec, *joined] for output in entry["outputs"]})
    # 실행은 계획 요구의 목록 위치로 선행 요구를 찾으므로, 뺀 요구 이후 순번을 참조하는 요구가 있으면 합치지 않습니다.
    if repeated and any(position >= min(repeated) for index, need in enumerate(result.needs) if index not in repeated
                        for position in [*need.dependsOn, *(binding.producerNeed for slots in (
                            need.operation.operands if need.operation else [need]) for _, binding in bindings(slots))]):
        repeated = set()
    for index, need in enumerate(result.needs):
        if index in repeated:
            continue
        if need in result.needs[:index]:
            raise ContractError("중복 요구입니다")
        spec = mapped[index]
        rule = registration.intents.get(need.intent)
        choices = _explicit_options(question, rule, registration, spec["clause"] if spec else (0, len(question))) if rule else []
        reply = spec is None and rule is not None and (len(choices) == 1 and CLARIFICATION_REPLY.fullmatch(
            question[:choices[0][0]] + question[choices[0][1]:]) is not None
            or len(times) == 1 and CLARIFICATION_REPLY.fullmatch(question[:times[0].start()] + question[times[0].end():]) is not None)
        allowed_resumes = references if spec is None or resumes_current_need else {}
        resume = _selected_id(question, allowed_resumes, "resume", need.resumeNeedId, automatic=reply)
        if resume is not None and resume["intent"] != need.intent:
            raise ContractError("보충·정정의 의도가 다릅니다")
        if spec is None and not resume and need.intent not in {"CLARIFY", "OUT_OF_SCOPE"}:
            if reply and not any(item["tag"] == "resume" for item in references.values()):
                spec = {"intent": need.intent, "start": need.span.start, "end": need.span.end,
                        "clause": (0, len(question)), "outputs": list(need.outputs), "unresolved": True}
            else:
                raise ContractError("원문에 없는 행위나 의도입니다")
        stable = str(uuid5(NAMESPACE_URL, f"{job_id}/need/{index}"))
        required = outputs[index] if index in outputs else spec["outputs"] if spec else resume["outputs"] if resume else []
        extra = set(need.outputs) - set(required)
        if extra:
            raise ContractError("원문에 없는 산출물입니다")
        omitted = [name for name in required if name not in need.outputs]
        requested = need.span.model_dump()
        if spec is not None and id(spec) in used and sum(entry["clause"] == spec["clause"] for entry in expected) == 1:
            # 요구 구간은 행위와 산출물이 든 원문 구절 전체입니다. 구절의 원문 요구가 하나뿐이면 그 구절까지 넓혀
            # 모델이 행위 단어만 돌려줘도 문서 검색어에서 주제가 빠지지 않게 합니다.
            requested = _span(min(need.span.start, spec["clause"][0]), max(need.span.end, spec["clause"][1]))
        item = {"id": stable, "index": index, "intent": need.intent, "span": requested, "outputs": need.outputs,
                "dependsOn": need.dependsOn, "resumeNeedId": need.resumeNeedId, "missingOutputs": omitted,
                "operation": need.operation.kind if need.operation else None, "inputs": []}
        requirements.append(item)
        if rule is None:
            item["error"] = {"GENERAL_HELP": None, "UNSUPPORTED": "UNSUPPORTED", "CLARIFY": "PLAN_INVALID",
                             "OUT_OF_SCOPE": "OUT_OF_SCOPE"}[need.intent]
            continue
        if spec and spec.get("unresolved"):
            item["error"] = "PLAN_INVALID"
            continue
        left, right = spec["clause"] if spec else (0, len(question))
        clause = question[left:right]
        requested_span = need.span.text(question)
        extremum = [name for name, pattern in (("LATEST", LAST), ("EARLIEST", FIRST)) if pattern.search(requested_span)]
        if len(extremum) == 1 and any(rule.outputs[output].kind == "instant" and extremum[0] in rule.outputs[output].selectors
                                     for output in item["outputs"]):
            item["displaySelector"] = extremum[0]
        time_matches = [match for match in times if left <= match.start() and match.end() <= right]
        special = {"DIFFERENCE": DIFFERENCE, "COMPARE": COMPARE, "SUM": SUM}
        operation = next((name for name, pattern in special.items() if name in rule.operations and pattern.search(clause)), None)
        if operation and max(len(choices), len(time_matches)) > 4:
            return {"requirements": [], "presentation": presentation_kind, "answer": None, "error": "PLAN_INVALID", "overflow": True}
        if operation != item["operation"] and (operation or item["operation"]):
            raise ContractError("원문과 연산 종류가 다릅니다")
        slots_list = need.operation.operands if need.operation else [need]
        if operation and len(slots_list) != max(len(choices), len(time_matches), 2):
            raise ContractError("원문과 피연산자 수가 다릅니다")
        if operation == "DIFFERENCE":
            marker = DIFFERENCE.search(clause)
            if marker is None or marker.group() != "보다":
                item["error"] = "PLAN_INVALID"
                continue
            boundary = left + marker.start()
            points = choices if len(choices) > 1 else [match.span() for match in time_matches]
            if len(points) != 2 or not points[0][0] < boundary < points[1][0]:
                item["error"] = "PLAN_INVALID"
                continue
        dependency = _dependency(question, spec, index, mapped, registration) if spec else None
        all_choices = _explicit_options(question, rule, registration, (0, len(question)))
        denied = blocked_types.get(rule.target_type, ()) if isinstance(blocked_types, dict) else (
            ("unknown",) if rule.target_type in blocked_types else ()
        )
        unknown = (blocked_unknown or {}).get(rule.target_type, ())
        prior_choices = [choice for choice in all_choices if choice[1] <= left]
        linked = dependency or TIME_SLOTS.search(clause) or (
            REFERENTIAL.search(clause) and not (denied or unknown)
            and not _matching_ref(references, source="REQUEST", tag="target", target_type=rule.target_type)
            and not _matching_ref(references, source="HISTORY", tag="target", target_type=rule.target_type)
        )
        if not choices and linked and len({choice[2] for choice in prior_choices}) == 1:
            choices = [prior_choices[0]]
        semantic_deps = {binding.producerNeed for slots in slots_list for _, binding in bindings(slots)}
        if dependency:
            semantic_deps.add(dependency[0])
        item["conditions"] = []
        for condition in rule.conditions:
            if not _match(condition.matches, clause):
                continue
            producers = [position for position, entry in enumerate(mapped) if entry and position != index
                         and entry["intent"] == condition.intent and condition.output in entry["outputs"]]
            if len(producers) != 1:
                item["error"] = "PLAN_INVALID"
                continue
            producer = producers[0]
            semantic_deps.add(producer)
            item["conditions"].append({"producerNeed": producer, "output": condition.output, "selector": "ONLY",
                                       "offsetSpan": None, "equals": condition.equals})
        if semantic_deps != set(need.dependsOn):
            raise ContractError("원문이 요구하지 않은 실행 조건입니다")
        for position, slots in enumerate(slots_list):
            if operation and slots.output not in required:
                raise ContractError("피연산자 산출물이 원문과 다릅니다")
            if operation == "DIFFERENCE" and slots.role != ("BASELINE" if points[position][0] < boundary else "COMPARAND"):
                raise ContractError("비교량과 기준량이 원문과 다릅니다")
            expected_choice = choices[position] if operation and len(choices) > 1 else choices[0] if len(choices) == 1 else None
            if not operation and len(choices) > 1 and spec:
                relevant = _modifier_options(choices, spec)
                if len(relevant) != 1:
                    relevant = [item_ for item_ in choices if need.span.covers(item_[0], item_[1])]
                expected_choice = relevant[0] if len(relevant) == 1 else None
            expected_span = None
            if time_matches:
                if operation and len(time_matches) > 1:
                    match = time_matches[position]
                    expected_span = Span(start=match.start(), end=match.end())
                elif not dependency and (spec is not None or len(time_matches) == 1):
                    begin, end = _expected_period(question, spec, time_matches)
                    expected_span = Span(start=begin, end=end)
            target, target_error = _target(question, slots, rule, references, choices, all_choices, denied, unknown, expected_choice, resume)
            try:
                period, period_error = _period(question, slots, rule, references, zone, reference, expected_span, dependency, resume)
            except (ValueError, ApiProblem, OverflowError) as error:
                if isinstance(error, ContractError):
                    raise
                period, period_error = None, "TIME_WINDOW_REQUIRED"
            missing = {key for key, error in (("target", target_error), ("period", period_error))
                       if error in {"RESOURCE_NOT_FOUND", "TIME_WINDOW_REQUIRED"}}
            if set(need.missingFields) - missing:
                raise ContractError("누락 필드가 원문과 다릅니다")
            item["inputs"].append({"target": target, "period": period, "error": target_error or period_error,
                                   "output": slots.output if need.operation else None,
                                   "role": slots.role if need.operation else None})
        if rule.tool and options.get("allowTools") is False or rule.document and options.get("allowKnowledge") is False:
            item["error"] = "PLAN_INVALID"
            blocked_option = True
        if rule.optional_document and options.get("allowKnowledge") is not False:
            item["optionalDocument"] = rule.optional_document
        if rule.supplemental_tool and registration.max_supplements:
            item["supplementalTool"] = rule.supplemental_tool

    for index, spec in enumerate(entry for entry in expected if id(entry) not in used):
        requirements.append({"id": str(uuid5(NAMESPACE_URL, f"{job_id}/omitted/{index}")), "index": None,
                             "intent": spec["intent"], "span": _span(spec["start"], spec["end"]), "outputs": [],
                             "missingOutputs": spec["outputs"], "inputs": [], "dependsOn": [], "error": "PLAN_INVALID"})
    if required_external and not outside_needs:
        # 분류가 외부 요구를 빼도 확정한 범위 안내는 보존하며 등록 업무의 실행을 막지 않습니다.
        requirements.append({"id": str(uuid5(NAMESPACE_URL, f"{job_id}/omitted/out-of-scope")), "index": None,
                             "intent": "OUT_OF_SCOPE", "span": _span(*required_external), "outputs": [], "missingOutputs": [],
                             "inputs": [], "dependsOn": [], "error": "OUT_OF_SCOPE"})
        requirements.sort(key=lambda requirement: requirement["span"]["start"])
    return {"requirements": requirements, "presentation": presentation_kind, "answer": None,
            "error": "PLAN_INVALID" if blocked_option else None, "searchRounds": registration.max_search_rounds}
