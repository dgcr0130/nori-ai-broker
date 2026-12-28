"""TC 소스 코드의 결함과 보완점을 찾아 달라는 요청에 답합니다.

코드를 읽어 27B에 관점마다 따로 묻고, 잘못됐다고 한 지적을 하나씩 다시 확인합니다. 코드 저장소는 읽기만 합니다.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from uuid import NAMESPACE_URL, UUID, uuid5

from .code_review_request import LABELS, LENGTHS, VIEWS, Piece, check_input, code_text, kind_input, largest_inputs, view_input
from .code_review_source import Source
from .model_change import _Lost, _part, _to_execute, _unique, _whole, _writing_profiles, _written
from .registration import CodeReviewRules, WorkflowRegistration
from .understanding.sought import _AROUND, _FILE, _RANGE, _REPOSITORY, _TOP, AROUND, FILE_LENGTH, LAST_LINE, _last, _lines
from .wire import mask_text

RESULT_STAGE = "code-review.result"
LINES = 300  # 한 번에 살피는 줄 수
MAX_CHECKS = 8
MAX_SCOPES = 240  # 27B로 보낼 때 권한 범위는 한 번에 256개까지 판정합니다
NEAR = 5  # 같은 자리로 보는 줄 간격
SEARCHES = 3  # 참고 코드를 찾는 횟수. 하나는 검토할 이름을 부르는 곳이고 나머지는 거기서 부르는 우리 코드의 정의입니다
HIDDEN = "[비공개]"
READ_ONLY = "코드는 직접 고치지 않습니다. 코드 저장소는 읽기만 합니다."
MAY_MISS = "놓친 결함이 있을 수 있습니다. 위에 적은 줄의 코드만 살폈습니다."

_NUMBER = re.compile(r"(?<![\dA-Za-z])(\d{1,2})\s*번(?!\s*(?:째|줄|라인|행))")
_ORDINAL = re.compile(r"(첫|두|세|네|다섯|여섯|일곱|여덟)\s*번째(?!\s*(?:줄|라인|행))")
_ORDINALS = ("첫", "두", "세", "네", "다섯", "여섯", "일곱", "여덟")
_UNITS = re.compile(r"\d+\s*(?:번째|번)?\s*(?:줄|라인|행)?|저장소|파일|부터|까지")


# ---------------------------------------------------------------- 길잡이

@dataclass(frozen=True)
class Prior:
    """바로 앞 작업이 코드를 다뤘을 때 이어받을 것입니다."""

    review: dict | None  # 검토의 결과
    target: str | None  # 코드 조회가 읽은 이름이나 파일


@dataclass(frozen=True)
class _Mentions:
    """질문이 부른 코드의 이름과, 이름을 빼고 남은 글입니다."""

    files: tuple[re.Match[str], ...]
    names: tuple[str, ...]
    rest: str

    def __bool__(self):
        return bool(self.files or self.names)


def _mentions(text: str, rules: CodeReviewRules) -> _Mentions:
    files = tuple(match for match in _FILE.finditer(text) if rules.file.search(match["path"]))
    rest = text
    for match in files:
        rest = rest[:match.start()] + " " * len(match[0]) + rest[match.end():]
    names = [match for match in rules.name.finditer(rest) if not rules.not_name.search(match[0])]
    for match in names:
        rest = rest[:match.start()] + " " * len(match[0]) + rest[match.end():]
    return _Mentions(files, tuple(dict.fromkeys(match[0] for match in names)), rest)


def points_to_code(text: str, rules: CodeReviewRules) -> bool:
    """소스 코드를 가리키는 말인지입니다. 모델을 말한 질문에서 소문자로 시작하는 이름은 코드가 아니라 필드나 레지스터입니다."""
    mentions = _mentions(text, rules)
    return (bool(mentions.files) or any(name[0].isupper() or rules.model_part.search(text) is None for name in mentions.names)
            or rules.source.search(rules.not_source.sub(" ", text)) is not None)


def _about_tc(text: str, registration: WorkflowRegistration) -> bool:
    rules = registration.code_review
    services = registration.aliases.get(rules.service, {})
    words = [word for name, others in services.items() for word in (name, *others)]
    return (rules.domain.search(text) is not None or re.search(registration.identifier_patterns[rules.service], text, re.I) is not None
            or any(word.casefold() in text.casefold() for word in words))


def _number(text: str) -> int | None:
    """목록의 몇 번째를 말했는지입니다. 줄 번호는 아닙니다."""
    if match := _NUMBER.search(text):
        return int(match[1])
    match = _ORDINAL.search(text)
    return _ORDINALS.index(match[1]) + 1 if match else None


def _bare(text: str, rules: CodeReviewRules) -> bool:
    """이름, 줄 번호와 짧은 끝말뿐인 답인지입니다."""
    rest = rules.repository.sub(" ", _mentions(text, rules).rest)
    return "?" not in text and len(re.findall(r"[가-힣A-Za-z]", _UNITS.sub(" ", rules.source.sub(" ", rest)))) <= 6


def _picked(text: str, candidates: Sequence[Mapping]) -> dict | None:
    """앞에서 고르게 한 파일 가운데 하나로 정해지면 그 파일입니다."""
    folded = text.casefold()
    for key in ("path", "repository"):
        found = [item for item in candidates if re.search(rf"(?<![a-z0-9._-]){re.escape(item[key].casefold())}(?![a-z0-9_-])", folded)]
        if len(found) == 1:
            return dict(found[0])
    number = _number(text)
    return dict(candidates[number - 1]) if number is not None and 1 <= number <= len(candidates) else None


def _follow_up(question: str, registration: WorkflowRegistration, prior: Prior | None) -> dict | None:
    """바로 앞의 검토에 이어진 것이 분명해 27B에 묻지 않는 말입니다. 고르게 한 파일을 고른 답, 되물은 이름, 번호로 부른 지적과 고쳐 달라는 말입니다."""
    rules, review = registration.code_review, prior.review if prior else None
    if review is None or len(question) > 200:
        return None
    mentions = _mentions(question, rules)
    if review["status"] == "CHOOSE" and not rules.show.search(question) and (chosen := _picked(question, review["candidates"])) is not None:
        return {"subject": review["subject"] | chosen}
    if review["status"] in {"ASK", "CHOOSE"} and mentions and _bare(question, rules):
        return {"subject": _subject(question, rules, None)}
    if not review["items"] or mentions or len(question) > 60 or _about_tc(question, registration):
        return None
    number, fix = _number(question), rules.fix.search(question) is not None
    known = number is not None and any(item["number"] == number for item in review["items"])
    return {"detail": number if known else None, "previous": review} if known or fix else None


def asks_kind(planned: Mapping, question: str, registration: WorkflowRegistration, prior: Prior | None) -> bool:
    """코드 검토인지를 27B에게 물어볼 질문인지입니다."""
    if planned["error"] not in {None, "PLAN_INVALID"} or _follow_up(question, registration, prior) is not None:
        return False
    return prior is not None or points_to_code(question, registration.code_review)


async def read_kind(store, job, question: str, state, drive) -> str | None:
    """27B가 고른 종류입니다. 답을 받지 못했으면 None이고, 그때는 검토로 보지 않습니다."""
    from .model_contract import ModelInputError
    from .scheduler import REVIEW_KIND_STAGE

    data = kind_input(question)
    if not _fits(await _writing_profiles(store, job), [data], ModelInputError):
        return None
    try:
        output, _ = await _written(store, job, state, drive, REVIEW_KIND_STAGE, data, [])
    except _Lost:
        return None  # 놓친 작업의 계획은 저장하지 않습니다
    return output["what"] if output else None


def _fits(profiles, inputs: Iterable[dict], error: type[Exception]) -> bool:
    for profile in profiles:
        try:
            for data in inputs:
                profile.prepare(data)
        except error:
            continue
        return True
    return False


def _read_fully(need: Mapping, registration: WorkflowRegistration) -> bool:
    """코드가 아닌 도구로 값을 읽는 조회로 온전히 읽힌 요구인지입니다."""
    rule = registration.intents.get(need["intent"])
    return (rule is not None and rule.action == "READ" and rule.tool is not None and need["intent"] != registration.code_review.intent
            and not need.get("error") and not need["missingOutputs"] and not any(values["error"] for values in need["inputs"]))


def _own_question(need: Mapping, question: str, registration: WorkflowRegistration) -> bool:
    """검토와 따로 답할 조회인지입니다. 기간을 말했거나, 코드나 서비스의 이름이 아닌 대상을 말했습니다."""
    rule, rules = registration.intents.get(need["intent"]), registration.code_review
    if rule is None or rule.tool is None or need.get("error") or need["intent"] == rules.intent:
        return False
    if any(values["period"] is not None and values.get("periodSource") != "DEFAULT" for values in need["inputs"]):
        return True
    rest = _mentions(question, rules).rest.casefold()
    return rule.target_type not in {None, rules.service, registration.intents[rules.intent].target_type} and any(
        isinstance(values["target"], str) and values["target"].casefold() in rest for values in need["inputs"])


def _chosen(planned: Mapping, question: str, registration: WorkflowRegistration) -> set[int]:
    """검토로 답할 요구의 자리입니다. 나머지는 지금처럼 답합니다."""
    rules, needs, chosen = registration.code_review, planned["requirements"], set()
    for place, need in enumerate(needs):
        text, rule = _part(question, need), registration.intents.get(need["intent"])
        if _own_question(need, question, registration):
            continue
        if need["intent"] == rules.intent:
            take = rules.show.search(text) is None
        elif len(needs) == 1:
            take = True
        elif rule is None:  # 실행, 범위 밖, 되묻기로 읽은 요구입니다
            take = points_to_code(text, rules) or rules.judge.search(text) is not None and not _about_tc(text, registration)
        else:
            take = points_to_code(text, rules)
        if take:
            chosen.add(place)
    # 따로 답할 요구가 값을 쓰는 조회는 남깁니다.
    while used := {place for index, need in enumerate(needs) if index not in chosen for place in need["dependsOn"]} & chosen:
        chosen -= used
    return chosen


def _subject(text: str, rules: CodeReviewRules, held: str | None) -> dict | None:
    """검토할 코드입니다. 이름을 부르지 않았으면 분류가 앞의 답에서 이어받은 이름(`held`)이고, 그것도 없으면 None입니다."""
    mentions = _mentions(text, rules)
    files = {match["path"].casefold(): match for match in mentions.files}
    subject = {"path": None, "repository": None, "type": None, "member": None, "lines": None, "last": None, "around": False}
    several = []
    if not mentions and held is not None:
        if (named := _FILE.fullmatch(held)) is not None:
            files = {named["path"]: named}
        else:
            mentions = replace(mentions, names=(held,))
    if files:
        several = [match["path"] for match in files.values()] if len(files) > 1 else []
        match = next(iter(files.values()))
        subject |= {"path": match["path"], "repository": match["repository"]}
        if first := match["from"] or match["first"]:
            subject["lines"] = sorted((max(int(first), 1), max(int(match["to"] or match["last"] or first), 1)))
    types = list(dict.fromkeys(re.split(r"[.#]", name)[0] for name in mentions.names if name[0].isupper()))
    members = [name for name in mentions.names if not name[0].isupper()]
    joined = [re.split(r"[.#]", name)[1] for name in mentions.names if name[0].isupper() and re.search(r"[.#]", name)]
    if not files and len(types) > 1:
        several = types
    elif types and not (files and types[0] == _base(subject["path"])):
        subject["type"] = types[0]
    if named := [*joined, *members]:
        subject["member"] = named[0].rpartition(".")[2]
    if not files and not types and len(members) > 1:
        several = members
    if not (files or types or members):
        return None
    if lines := _lines(mentions.rest):
        spoken = next((match for match in _RANGE.finditer(mentions.rest) if re.search(r"줄|라인|행|line|\bL\d", match[0], re.I)), None)
        subject |= {"lines": list(lines), "around": lines[1] != LAST_LINE and spoken is None and (_AROUND.search(mentions.rest) is not None or _TOP.search(mentions.rest) is None)}
    elif last := _last(mentions.rest):
        subject |= {"lines": None, "last": last}
    if subject["repository"] is None and (owner := _REPOSITORY.search(mentions.rest) or rules.repository.search(mentions.rest)):
        subject["repository"] = owner[1] if owner.re is _REPOSITORY else owner[0]
    return subject | ({"several": several} if several else {})


def _base(path: str) -> str:
    return path.rpartition("/")[2].rpartition(".")[0]


def _continued(text: str, rules: CodeReviewRules, prior: Prior | None) -> dict | None:
    """코드의 이름 없이 앞의 답에 이어 말한 검토 대상입니다."""
    if prior is None:
        return None
    before = (prior.review or {}).get("subject")
    if before is None:
        return _subject(text, rules, prior.target)
    if before["path"] is None:
        return None if before.get("several") else before
    named = _subject(f"{before['path']} {text}", rules, None)
    if named is None:
        return None
    subject = before | {key: named[key] for key in ("lines", "last", "around", "member")}
    if named["lines"] is None and named["last"] is None and named["member"] is None:
        following = before.get("next") if rules.next.search(text) else None
        subject |= {"lines": [following, LAST_LINE] if following else before["lines"], "member": None if following else before["member"]}
    return subject


def planned_review(planned: dict, question: str, registration: WorkflowRegistration, job_id: UUID, prior: Prior | None, kind: str | None) -> dict:
    """코드 검토를 검토 단계로 보내도록 표시한 계획입니다. 검토가 아니면 그대로입니다.

    `kind`는 27B가 고른 종류이며, 묻지 않았거나 답을 받지 못했으면 None입니다.
    """
    rules, needs = registration.code_review, planned["requirements"]
    if planned["error"] not in {None, "PLAN_INVALID"}:
        return planned
    if (follow := _follow_up(question, registration, prior)) is not None:
        whole = _whole(planned, question, job_id)
        return whole | {"codeReview": {"needs": [whole["requirements"][0]["id"]], "subject": None} | follow}
    if kind != "review":
        return planned
    if needs and all(_read_fully(need, registration) for need in needs) and rules.judge.search(question) is None:
        return planned
    if (needs and all(need.get("error") == "OUT_OF_SCOPE" for need in needs) and prior is None and not _mentions(question, rules)
            and not _about_tc(question, registration)):
        return planned  # 사용자가 따로 짠 프로그램입니다
    held = next((values["target"] for need in needs if need["intent"] == rules.intent for values in need["inputs"] if isinstance(values["target"], str)), None)
    if not needs or planned["error"] or planned.get("answer"):
        planned = _whole(planned, question, job_id)
        text, marked = question, [planned["requirements"][0]["id"]]
    else:
        chosen = _chosen(planned, question, registration)
        text = "\n".join(_part(question, needs[place]) for place in sorted(chosen)) if chosen and len(chosen) < len(needs) else question
        listed = [_to_execute(need) if place in chosen else need for place, need in enumerate(needs)]
        if not chosen:
            index = max((need["index"] for need in needs if need["index"] is not None), default=-1) + 1
            listed.append(_to_execute({"id": str(uuid5(NAMESPACE_URL, f"{job_id}/need/review")), "index": index,
                                       "span": {"start": 0, "end": len(question)}, "resumeNeedId": None}))
            chosen = {len(listed) - 1}
        planned, marked = dict(planned) | {"requirements": listed}, [listed[place]["id"] for place in sorted(chosen)]
    # 요구의 구간이 이름을 빠뜨렸으면 질문 전체에서 찾습니다.
    subject = _subject(text, rules, None) or _subject(question, rules, None) or _continued(question, rules, prior) or _subject(question, rules, held)
    before = prior.review.get("subject") if prior and prior.review else None
    if subject and subject["member"] and not (subject["path"] or subject["type"]) and before and before["path"]:
        subject = subject | {"within": [before["repository"], before["path"]]}
    return planned | {"codeReview": {"needs": marked, "subject": subject}}


def beside_changes(planned: dict, change) -> dict:
    """검토와 함께 부탁한 실행 요구를 `change`(모델 변경의 계획 만들기)로 정한 계획입니다. 검토할 요구는 건드리지 않습니다."""
    review = planned["codeReview"]
    others = [need for need in planned["requirements"] if need["id"] not in review["needs"]]
    if not any(need.get("error") == "UNSUPPORTED" for need in others):
        return planned
    changed = change({key: value for key, value in planned.items() if key != "codeReview"} | {"requirements": others})
    made = {need["id"]: need for need in changed["requirements"]}
    return changed | {"requirements": [made.get(need["id"], need) for need in planned["requirements"]], "codeReview": review}


async def previous_code(store, job, registration: WorkflowRegistration) -> Prior | None:
    """바로 앞 작업이 코드를 검토했거나 읽었으면 이어받을 것입니다."""
    from .execution import GATHER

    async with store.pool.connection() as db:
        row = await (await db.execute("""
            SELECT r.result AS review, g.result AS gathered FROM broker.job j
              LEFT JOIN broker.job_stage r ON r.job_id = j.id AND r.stage = %s AND r.state = 'CONFIRMED'
              LEFT JOIN broker.job_stage g ON g.job_id = j.id AND g.stage = %s AND g.state = 'CONFIRMED'
             WHERE j.conversation_id = %s AND j.owner_system = %s AND j.owner_subject = %s AND j.admission_order < %s
             ORDER BY j.admission_order DESC LIMIT 1
            """, (RESULT_STAGE, GATHER, job["conversation_id"], job["owner_system"], job["owner_subject"], job["admission_order"]))).fetchone()
    return prior_code(row["review"], row["gathered"], registration) if row else None


def prior_code(review: dict | None, gathered: Mapping | None, registration: WorkflowRegistration) -> Prior | None:
    if review is not None:
        return Prior(review, None)
    for need in (gathered or {}).get("requirements", ()):
        if need["intent"] == registration.code_review.intent and need["facts"]:
            if target := next((item["target"] for item in need["inputs"] if isinstance(item.get("target"), str)), None):
                return Prior(None, target)
    return None


# ---------------------------------------------------------------- 결과

def _shown(item: Mapping, name: str) -> str:
    """답에 보일 한 줄입니다. 보호할 값으로 보이는 글은 보이지 않고, 길이 한도에 걸려 끊긴 글은 끊긴 낱말을 빼고 줄임표를 붙입니다."""
    text = " ".join(item[name].split())
    if mask_text(text) != text:
        return "보호할 값이 들어 있어 보여 드리지 않습니다."
    cut = len(item[name]) >= LENGTHS[name] and not text.endswith((".", "!", "?"))
    return f"{text.rpartition(' ')[0] or text}…" if cut else text


def _line_range(first: int, last: int) -> str:
    return f"{first}줄" if first == last else f"{first}~{last}줄"


def _result(status: str, texts: Iterable[str], **more) -> dict:
    """`pieces`는 답에 차례대로 적는 글과 그 근거의 번호입니다."""
    return {"status": status, "error": None, "pieces": [{"text": text, "citations": []} for text in texts if text], "evidence": [], "scopes": [],
            "subject": None, "items": [], "candidates": [], "partial": False} | more


def _failed(text: str, code: str | None = None, **more) -> dict:
    return _result("FAILED", [text, "잠시 후 다시 요청해 주세요."], error=code, **more)


_ASK_NAME = "저장소를 통째로 살필 수는 없습니다. 검토할 클래스나 파일 이름을 알려 주세요. 메서드 이름이나 줄 번호를 함께 말씀하시면 그 부분만 살핍니다."


def opening(review: Mapping) -> dict | None:
    """코드를 읽지 않고도 정해지는 답입니다. 읽어야 하면 None입니다."""
    if "previous" in review:
        return _detail(review["previous"], review["detail"])
    subject = review["subject"]
    if subject is None:
        return _result("ASK", [_ASK_NAME])
    if several := subject.get("several"):
        return _result("ASK", [f"한 번에 하나만 살필 수 있습니다. {'·'.join(several)} 가운데 하나씩 요청해 주세요."])
    return None


def _detail(previous: Mapping, number: int | None) -> dict:
    """앞에서 답한 지적 하나를 자세히 적은 답입니다. 번호를 말하지 않았으면 직접 고치지 않는다는 말만 합니다."""
    kept = {key: previous[key] for key in ("subject", "items", "evidence", "scopes")}
    item = next((item for item in previous["items"] if item["number"] == number), None)
    if item is None:
        return _result("DETAIL", [READ_ONLY, "고치는 방법은 위 답의 항목마다 적었습니다. \"1번 자세히\"처럼 번호를 말씀하시면 더 자세히 적어 드립니다."], **kept)
    text = "\n".join([f"{number}번: {_TIERS[item['tier']]}, {item['line']}번 줄", *(f"    {line}: {_code(code)}" for line, code in item["around"]),
                      f"- 상황: {_shown(item, 'case')}", *([f"- 실행되는 차례: {_shown(item, 'follow')}"] if item["follow"].strip() else []),
                      f"- 결과: {_shown(item, 'result')}", *([f"- 고치는 방법: {_shown(item, 'way')}"] if item["way"].strip() else [])])
    return _result("DETAIL", [], pieces=[{"text": text, "citations": [1]}, {"text": READ_ONLY, "citations": []}], **kept)


def _code(line: str) -> str:
    return line.rstrip() if mask_text(line) == line else HIDDEN


_TIERS = {"CONFIRMED": "먼저 확인해 볼 곳", "LOOK": "확인해 볼 곳", "IMPROVE": "보완하면 좋은 점"}
_UNSURE = "맞지 않을 수 있으니 코드로 확인해 주세요."
_NOTICES = {"CONFIRMED": f"두 관점 이상에서 나온 지적입니다. {_UNSURE}", "LOOK": _UNSURE}
_EMPTY_WORDS = {"null": r"(?:null|널|None|undefined)", "빈 값": r"(?:빈\s*(?:값|글자|문자열|목록|배열)|비어\s*있)"}
_NOT = r"(?:\s*(?:값)?\s*(?:이|가|은|는)?\s*(?:아니|아닌|아닐|않)|지\s*않)"


def _opposed(left: Mapping, right: Mapping) -> bool:
    """한쪽은 값이 비어서, 다른 쪽은 비지 않아서 잘못된다고 한 두 지적인지입니다."""
    def says(finding, word):
        text = f"{finding['case']} {finding['result']}"
        denied = len(re.findall(rf"{word}{_NOT}|(?:not|!=+)\s*{word}", text, re.I))
        return len(re.findall(word, text, re.I)) > denied, denied > 0

    for word in _EMPTY_WORDS.values():
        (empty, filled), (other_empty, other_filled) = says(left, word), says(right, word)
        if empty and not filled and other_filled and not other_empty or filled and not empty and other_empty and not other_filled:
            return True
    return False


def _groups(findings: Iterable[dict]) -> list[list[dict]]:
    """같은 자리(5줄 안)를 짚은 지적끼리 묶은 것입니다."""
    groups = []
    for finding in sorted(findings, key=lambda finding: finding["at"]):
        if groups and finding["at"] - groups[-1][0]["at"] <= NEAR:
            groups[-1].append(finding)
        else:
            groups.append([finding])
    return groups


def _views(group: Iterable[Mapping]) -> int:
    return len({finding["view"] for finding in group})


def _to_check(findings: list[dict]) -> list[dict]:
    """확인할 차례입니다. 두 관점이 같은 자리를 짚은 것부터, 그다음 물은 차례입니다."""
    shared = {id(finding) for group in _groups(findings) if _views(group) > 1 for finding in group}
    return sorted(findings, key=lambda finding: id(finding) not in shared)


def _items(checked: Iterable[dict], source: Source) -> list[dict]:
    """확인을 통과한 지적을 자리마다 하나로 묶어 두 단과 보완점으로 나눈 것입니다."""
    checked = list(checked)
    tiers = {"CONFIRMED": [], "LOOK": [], "IMPROVE": []}
    defects = _groups(finding for finding in checked if finding["verdict"] == "DEFECT")
    for group in defects:
        opposed = any(_opposed(left, right) for index, left in enumerate(group) for right in group[index + 1:])
        tiers["CONFIRMED" if _views(group) > 1 and not opposed else "LOOK"].append(group)
    taken = [finding["at"] for group in defects for finding in group]
    tiers["IMPROVE"] = _groups(finding for finding in checked if finding["verdict"] == "MINOR" and all(abs(finding["at"] - at) > NEAR for at in taken))
    items = []
    for tier, groups in tiers.items():
        for group in groups:
            best = max(group, key=lambda finding: len(finding["case"] + finding["result"] + finding["way"]))
            at = best["at"]
            items.append({"number": len(items) + 1, "tier": tier, "line": at, "code": source.lines[at - 1],
                          "around": [[line, source.lines[line - 1]] for line in range(max(at - 3, 1), min(at + 3, source.count) + 1)],
                          **{key: best[key] for key in ("case", "result", "way", "follow")}})
    return items


def _item_text(item: Mapping) -> str:
    return "\n".join([f"{item['number']}. {item['line']}번 줄", f"    {item['line']}: {_code(item['code'])}", f"- 상황: {_shown(item, 'case')}", f"- 결과: {_shown(item, 'result')}",
                      *([f"- 고치는 방법: {_shown(item, 'way')}"] if item["way"].strip() else [])])


# ---------------------------------------------------------------- 실행

class _Answered(Exception):
    """검토를 더 하지 않고 이 결과로 답합니다."""

    def __init__(self, result: dict):
        self.result = result


async def review(store, job, registration: WorkflowRegistration, planned: Mapping, state, drive) -> dict | None:
    """검토를 한 번만 하고 그 결과를 저장합니다. 이미 저장한 결과가 있으면 그대로 돌려주며, 작업을 놓쳤으면 None입니다."""
    from .execution import _current, _save, _stage

    async with store.pool.connection() as db:
        saved = await _stage(db, job, RESULT_STAGE)
    if saved is not None:
        return saved["result"]
    reviewing = _Reviewing(store, job, registration, planned, state, drive)
    try:
        result = await reviewing.result()
    except _Answered as answered:
        result = answered.result
    except _Lost:
        return None
    if result["subject"] is None:
        result = result | {"subject": reviewing.subject}
    async with store.pool.connection() as db, db.transaction():
        if await _current(db, store, reviewing.job) is None:
            return None
        await _save(db, reviewing.job, RESULT_STAGE, result)
    return result


@dataclass(frozen=True)
class _Row:
    """코드 도구가 돌려준 조각 하나입니다."""

    path: str
    repository: str
    commit: str | None
    total: int | None
    start: int | None
    lines: tuple[str, ...] | None  # 보호할 값이 있어 빠진 조각은 None입니다
    end: int | None
    scopes: tuple[dict, ...]


class _Reviewing:
    """작업 하나의 검토입니다. 도구와 27B를 부른 단계는 모두 원장에 남으므로 다시 시작해도 두 번 보내지 않습니다."""

    def __init__(self, store, job, registration, planned, state, drive):
        self.store, self.job, self.registration, self.state, self.drive = store, job, registration, state, drive
        self.rules, self.review = registration.code_review, planned["codeReview"]
        self.subject = self.review["subject"]
        self.rule = registration.intents[self.rules.intent]
        self.index = next(need["index"] for need in planned["requirements"] if need["id"] == self.review["needs"][0])
        self.searched = {}  # 이미 찾은 이름의 조각
        others = [registration.intents.get(need["intent"]) for need in planned["requirements"] if need["id"] not in self.review["needs"] and not need.get("error")]
        # 함께 물은 문서의 답을 쓰고 확인하는 호출은 남겨 둡니다.
        self.spared = 2 if any(rule is not None and (rule.document or rule.optional_document) for rule in others) else 0

    async def result(self) -> dict:
        if (answered := opening(self.review)) is not None:
            return answered
        tools = self.store.access.host(self.job["owner_system"]).tools
        if not tools[self.rule.tool].required_permissions | tools[self.rule.file_read.tool].required_permissions <= set(self.job["permission_codes"]):
            return _result("DENIED", ["코드를 읽을 권한이 없어 검토할 수 없습니다. 권한이 필요하면 관리자에게 요청해 주세요."])
        # 여기서부터는 늘어난 기한이 든 행만 씁니다. 앞의 행으로 만든 실행 신원은 저장된 기한과 달라 거절됩니다.
        if (job := await self.store.extend_review(self.job)) is None:
            raise _Lost
        self.job = job
        profiles = await _writing_profiles(self.store, self.job)
        if not profiles:
            return _failed("답을 만드는 모델을 쓸 수 없어 코드를 검토하지 못했습니다.", "LLM_UNAVAILABLE")
        self.profiles = profiles
        rows, about = await self.file()
        source, hidden = self.loaded(about["path"], rows)
        first, last, wanted = self.range(source, about)
        last = self.fitted(source, about, first, last)
        read = [row for row in rows if row.start is not None and row.start <= last and row.end >= first]
        scopes = _unique(scope for row in read for scope in row.scopes)
        piece = Piece(about["path"], first, tuple(source.lines[first - 1:last]))
        references = await self.references(source, about, first, last, piece, scopes)
        scopes = _unique([*scopes, *(scope for _, held in references for scope in held)])
        code = code_text(piece, self.label(about), [reference for reference, _ in references])
        findings, seen = await self.views(code, scopes, piece)
        if not seen:
            return _failed("답을 만드는 모델에서 응답을 받지 못해 코드를 검토하지 못했습니다.", "LLM_UNAVAILABLE")
        checked, unchecked = await self.checks(code, scopes, findings)
        return self.answer(source, about, first, last, wanted, sorted(line for line in hidden if first <= line <= last), [item for item, _ in references], seen,
                           _items(checked, source), unchecked, scopes)

    # ------------------------------------------------------------ 코드 읽기

    async def call(self, position: str, tool: str, argument: str, value: str) -> dict:
        from .execution import _execute_call

        return await _execute_call(self.store, self.job, self.registration, {"index": self.index}, position, {
            "targets": [{"type": self.rule.target_type, "ref": value}], "target": value, "period": None, "bindings": {}, "tool": tool, "arguments": {argument: value}, "scopes": []})

    def rows(self, result: Mapping) -> list[_Row]:
        from .execution import _value

        held = {}
        for scope in result["scopes"]:
            held.setdefault(scope["rowId"], []).append(scope)
        fields = {role: output.path for role, output in self.rule.file_read.outputs.items()}
        rows = []
        for item in result["items"]:
            values = {role: _value(item, path) for role, path in fields.items()}
            if not isinstance(values["path"], str) or not isinstance(values["repository"], str):
                continue
            start, end, text = values["start"], values["end"], values["text"]
            lines = tuple(text.removesuffix("\n").split("\n")) if isinstance(text, str) else None
            if start is None or end is None or lines is not None and len(lines) != end - start + 1:
                lines = None  # 한 줄이 여러 조각으로 나뉘어 줄 번호와 맞지 않습니다
            rows.append(_Row(values["path"], values["repository"], values["commit"], values["total"], start, lines, end, tuple(held.get(item["ref"], ()))))
        return rows

    def refused(self, status: str, name: str) -> dict:
        if status == "DENIED":
            return _result("DENIED", ["코드를 읽을 권한이 없어 검토할 수 없습니다. 권한이 필요하면 관리자에게 요청해 주세요."])
        if status == "PERMISSION_UNAVAILABLE":
            return _failed("권한을 확인하지 못해 코드를 검토하지 못했습니다.")
        if status == "CALL_LIMIT":
            return _failed("한 질문에서 쓸 수 있는 조회 횟수를 넘어 코드를 검토하지 못했습니다.")
        return _failed(f"소스 저장소에서 {name} 코드를 읽지 못해 검토하지 못했습니다.")

    def missing(self, name: str, partial: bool) -> dict:
        unsure = "저장소 일부를 읽지 못해 없는 이름인지는 확정할 수 없습니다. " if partial else ""
        return _result("NOT_FOUND", [f"읽을 수 있는 소스 파일에서 {name}의 선언을 찾지 못했습니다. {unsure}클래스나 파일 이름을 확인해 주세요."], partial=partial)

    def choose(self, name: str, rows: Iterable[_Row], more: bool) -> dict:
        found = {(row.repository, row.path): row for row in rows}
        texts = [f"{number}. {repository} 저장소의 {path}" for number, (repository, path) in enumerate(found, 1)]
        text = "\n".join([f"{name}에 맞는 파일이 {len(texts)}개{' 이상' if more else ''}입니다.", *texts])
        return _result("CHOOSE", [], pieces=[{"text": text, "citations": [1]}, {"text": "어느 파일인지 저장소 이름, 경로나 번호로 알려 주시면 그 파일을 검토합니다.", "citations": []}],
                       evidence=[self.evidence(f"업무 조회 · {name}", text, self.rule.file_read.tool)], scopes=_unique(scope for row in found.values() for scope in row.scopes)[:MAX_SCOPES],
                       candidates=[{"repository": repository, "path": path} for repository, path in found], subject=self.subject)

    def one(self, name: str, rows: list[_Row], more: bool) -> _Row:
        """질문이 말한 저장소에서 하나로 정해지는 파일입니다. 여럿이거나 그 저장소에 없으면 고르게 합니다."""
        owner, within = self.subject["repository"], self.subject.get("within")
        found = [row for row in rows if owner is None or row.repository.casefold() == owner.casefold()]
        if len({(row.repository, row.path) for row in found}) > 1 and within:  # 이름만 말한 메서드는 앞에서 살핀 파일의 것입니다
            found = [row for row in found if [row.repository, row.path] == within] or found
        if len({(row.repository, row.path) for row in found}) != 1:
            raise _Answered(self.choose(name, found or rows, more))
        return found[0]

    async def file(self) -> tuple[list[_Row], dict]:
        """검토할 파일의 조각들과, 그 저장소·경로·커밋·전체 줄 수입니다."""
        path, repository = self.subject["path"], self.subject["repository"]
        if path is None:
            path, repository = await self.declared()
        reader, name = self.rule.file_read, path.rpartition("/")[2]

        async def read(position, target):
            if len(target) > FILE_LENGTH:
                raise _Answered(_result("NOT_FOUND", ["파일 경로가 너무 길어 읽지 못했습니다. 클래스 이름으로 요청해 주세요."]))
            result = await self.call(position, reader.tool, reader.argument, target)
            if result["status"] not in {"SUCCESS", "PARTIAL", "EMPTY"}:
                raise _Answered(self.refused(result["status"], name))
            return result, self.rows(result)

        target = f"{repository}:{path}" if repository and self.subject["path"] is None else path
        result, rows = await read("file", target)
        if "ambiguousFile" in result["missingFields"]:
            if not rows:
                raise _Answered(self.missing(name, True))
            chosen = self.one(name, rows, any(field.endswith("itemLimit") for field in result["missingFields"]))
            result, rows = await read("file/chosen", f"{chosen.repository}:{chosen.path}")
        if not rows:
            raise _Answered(self.missing(name, result["status"] == "PARTIAL"))
        self.one(name, rows, False)
        read_to, lines = max((row.end or 0 for row in rows), default=0), self.subject["lines"]
        total = next((row.total for row in rows if row.total is not None), None)
        if lines and total is not None and read_to < lines[0] <= total:
            target = f"{rows[0].repository}:{rows[0].path}#L{lines[0]}-L{min(lines[1], lines[0] + LINES - 1, total)}"
            _, more = await read("file/lines", target)
            rows += more
        return rows, {"path": rows[0].path, "repository": rows[0].repository, "commit": rows[0].commit, "total": total}

    async def declared(self) -> tuple[str, str]:
        """이름이 선언된 파일 하나입니다. 여럿이면 고르게 합니다."""
        name = self.subject["type"] or self.subject["member"]
        result = await self.search("name", name)
        if result["status"] not in {"SUCCESS", "PARTIAL", "EMPTY"}:
            raise _Answered(self.refused(result["status"], name))
        found = [row for row in self.rows(result) if _base(row.path) == name or _declares(row, name)]
        if not found:
            raise _Answered(self.missing(name, result["status"] == "PARTIAL"))
        chosen = self.one(name, [row for row in found if not self.rules.test_file.search(row.path)] or found, result["status"] == "PARTIAL")
        return chosen.path, chosen.repository

    async def search(self, position: str, name: str) -> dict:
        if name not in self.searched:
            self.searched[name] = await self.call(position, self.rule.tool, self.rule.resource_argument, name)
        return self.searched[name]

    def loaded(self, path: str, rows: Iterable[_Row]) -> tuple[Source, set[int]]:
        """읽은 파일과, 보호할 값이 있어 볼 수 없는 줄입니다."""
        lines, hidden = {}, set()
        for row in rows:
            if row.start is None or row.end is None:
                continue
            for offset, number in enumerate(range(row.start, row.end + 1)):
                lines[number] = row.lines[offset] if row.lines is not None else HIDDEN
                if row.lines is None:
                    hidden.add(number)
        if not lines:
            raise _Answered(_failed("파일의 내용을 읽지 못해 검토하지 못했습니다."))
        for number in range(min(lines), max(lines)):
            if number not in lines:
                lines[number] = HIDDEN
                hidden.add(number)
        return Source(path, lines), hidden

    def label(self, about: Mapping) -> str:
        owner, member, base = self.subject["type"], self.subject["member"], _base(about["path"])
        # 클래스 밖에 함수를 두는 언어에서는 파일 이름이 함수의 주인이 아닙니다.
        owner = owner or (base if about["path"].endswith((".java", ".kt", ".groovy", ".scala")) else None)
        return ".".join(filter(None, (owner, member))) if member else owner or base

    def range(self, source: Source, about: Mapping) -> tuple[int, int, int]:
        """검토할 첫 줄과 끝 줄, 그리고 질문이 말한 범위의 끝 줄입니다. 메서드의 중간에서 끊지 않습니다."""
        subject, name = self.subject, about["path"].rpartition("/")[2]
        total = about["total"] or source.count
        if lines := subject["lines"]:
            first, last = lines
            if first > total:
                raise _Answered(_result("NOT_FOUND", [f"{name} 파일은 {total}줄까지여서 {first}줄이 없습니다."]))
            if subject["around"]:
                first, last = (max(first - AROUND, 1), last + AROUND) if first == last else (first, last)
                first, last = source.whole(first, min(last, source.count), LINES)
            wanted = min(last, total)
        elif subject["last"]:
            first, wanted = max(total - subject["last"] + 1, 1), total
        elif subject["member"]:
            span = source.member(subject["member"])
            if span is None:
                raise _Answered(_result("NOT_FOUND", [f"{name} 파일에서 {subject['member']}의 선언을 찾지 못했습니다. 메서드 이름을 확인하시거나 줄 번호로 알려 주세요."]))
            first, wanted = span
        else:
            first, wanted = (subject["type"] and subject["type"] != _base(about["path"]) and source.member(subject["type"])) or (source.first, total)
        while wanted > first and wanted <= source.count and not source.lines[wanted - 1].strip():
            wanted -= 1
        last = min(wanted, source.count)
        return first, source.cut(first, first + LINES - 1) if last - first + 1 > LINES else last, wanted

    def fits(self, code: str) -> bool:
        from .model_contract import ModelInputError

        return _fits(self.profiles, largest_inputs(code), ModelInputError)

    def fitted(self, source: Source, about: Mapping, first: int, last: int) -> int:
        """27B의 입력 한도에 드는 끝 줄입니다."""
        while not self.fits(code_text(Piece(about["path"], first, tuple(source.lines[first - 1:last])), self.label(about), [])):
            size = (last - first + 1) * 9 // 10
            if size < 1:
                raise _Answered(_failed("코드 한 줄이 너무 길어 검토하지 못했습니다.", "INPUT_BUDGET_EXCEEDED"))
            last = source.cut(first, first + size - 1)
        return last

    async def references(self, source: Source, about: Mapping, first: int, last: int, piece: Piece, scopes: list[dict]) -> list[tuple[Piece, list[dict]]]:
        """검토할 코드가 부르는 우리 코드의 정의와, 검토할 코드를 부르는 곳입니다. 입력 한도에 들 때까지만 넣고, 찾지 못하면 없이 진행합니다."""
        found, named = [], self.subject["member"] if self.subject["member"] and not self.subject["lines"] else self.subject["type"] or _base(about["path"])
        wanted = [name for name in (*source.called(first, last)[:SEARCHES - (named not in self.searched)], named)
                  if re.fullmatch(self.registration.reference_patterns[self.rule.target_type], name)]
        for index, name in enumerate(wanted):
            result = await self.search(f"reference/{index}", name)
            pieces = _pieces(self.rows(result)) if result["status"] in {"SUCCESS", "PARTIAL"} else []
            found += pieces if name == named else [part for part in pieces if any(_declares(row, name.rpartition(".")[2]) for row in part)]
        kept, used = [], scopes
        for rows in found:
            start, lines = rows[0].start, tuple(line for row in rows for line in row.lines)
            part = Piece(rows[0].path, start, lines)
            same = [other for other, _ in kept if other.path == part.path] + ([piece] if part.path == piece.path and rows[0].repository == about["repository"] else [])
            if self.rules.test_file.search(part.path) or any(part.start <= other.end and other.start <= part.end for other in same):
                continue
            held = _unique(scope for row in rows for scope in row.scopes)
            if len(_unique([*used, *held])) > MAX_SCOPES or not self.fits(code_text(piece, self.label(about), [*(other for other, _ in kept), part])):
                continue
            kept.append((part, held))
            used = _unique([*used, *held])
        return kept

    # ------------------------------------------------------------ 27B

    async def room(self, seconds: int, calls: int) -> bool:
        """이만큼의 시간과 호출이 남았는지입니다. 뒤에 답을 확정하는 시간은 따로 남깁니다."""
        from .execution import _current
        from .runtime import runtime
        from .scheduler import WRITING_WAIT_SECONDS, current_time

        async with self.store.pool.connection() as db, db.transaction():
            live = await _current(db, self.store, self.job)
            if live is None:
                raise _Lost
            budget = (await runtime(db, self.job["runtime_revision"])).systems[self.job["owner_system"]].call_budget
            left = (live["expires_at"] - await current_time(db)).total_seconds() - WRITING_WAIT_SECONDS
        return left >= seconds and budget - live["calls_used"] - self.spared >= calls

    async def write(self, name: str, data: dict, scopes: list[dict], seconds: int, calls: int) -> dict | None:
        """27B의 답입니다. 이미 보낸 단계는 다시 보내지 않고 그 결과를 쓰며, 시간이나 호출이 모자라 보내지 않았으면 None입니다."""
        from .execution import _stage

        async with self.store.pool.connection() as db:
            sent = await _stage(db, self.job, name) is not None
        if not sent and not await self.room(seconds, calls):
            return None
        output, error = await _written(self.store, self.job, self.state, self.drive, name, data, scopes)
        if error in {"DENIED", "PERMISSION_UNAVAILABLE"}:
            raise _Answered(self.refused(error, ""))
        return output

    async def views(self, code: str, scopes: list[dict], piece: Piece) -> tuple[list[dict], list[str]]:
        """잘못됐다고 한 지적과, 답을 받은 관점입니다. 지적을 확인할 몫을 남길 수 없으면 남은 관점은 보지 않습니다."""
        from .scheduler import REVIEW_CHECK_SECONDS, REVIEW_VIEW_SECONDS, REVIEW_VIEW_STAGES

        findings, seen = [], []
        for view, stage in zip(VIEWS, REVIEW_VIEW_STAGES, strict=True):
            waiting = min(max(len(findings), 1), MAX_CHECKS)  # 확인하지 못할 지적만 새로 얻는 관점은 보내지 않습니다
            output = await self.write(stage, view_input(code, view), scopes, REVIEW_VIEW_SECONDS + waiting * REVIEW_CHECK_SECONDS, 1 + waiting)
            if output is None:
                continue
            seen.append(view)
            # 참고 코드의 줄이나 볼 수 없는 줄을 짚은 지적은 검토할 줄을 가리키지 않으므로 뺍니다.
            findings += [finding | {"view": view} for finding in output["checks"]
                         if finding["wrong"] and piece.start <= finding["at"] <= piece.end and HIDDEN not in piece.lines[finding["at"] - piece.start]]
        return findings, seen

    async def checks(self, code: str, scopes: list[dict], findings: list[dict]) -> tuple[list[dict], int]:
        """확인한 지적과, 확인하지 못한 지적의 수입니다."""
        from .scheduler import REVIEW_CHECK_SECONDS, REVIEW_CHECK_STAGES

        checked = []
        for stage, finding in zip(REVIEW_CHECK_STAGES, _to_check(findings), strict=False):
            output = await self.write(stage, check_input(code, finding), scopes, REVIEW_CHECK_SECONDS, 1)
            if output is not None:
                checked.append(finding | {key: output[key] for key in ("verdict", "follow", "way")})
        return checked, len(findings) - len(checked)

    # ------------------------------------------------------------ 답

    def evidence(self, title: str, body: str, tool: str) -> dict:
        from .answers import EVIDENCE_LENGTH

        return {"title": title if mask_text(title) == title else "업무 조회", "body": body[:EVIDENCE_LENGTH], "tool": tool,
                "fields": [output.path for output in self.rule.file_read.outputs.values()]}

    def code_evidence(self, repository: str, piece: Piece, tool: str) -> dict:
        title = f"{repository} 저장소의 {piece.path}" if repository else piece.path
        lines = []
        whole = "\n".join(f"    {number}: {line}" for number, line in enumerate(piece.lines, piece.start))
        if mask_text(whole) == whole:
            lines = [whole]
        else:  # 줄이 이어져 보호 대상으로 보이면 그 줄만 가립니다
            for number, line in enumerate(piece.lines, piece.start):
                joined = "\n".join([*lines, f"    {number}: {line}"])
                lines.append(f"    {number}: {line if mask_text(joined) == joined else HIDDEN}")
        return self.evidence(f"업무 조회 · {title}", "\n".join([f"{title} {_line_range(piece.start, piece.end)}", *lines]), tool)

    def answer(self, source, about, first, last, wanted, hidden, references, seen, items, unchecked, scopes) -> dict:
        name = about["path"].rpartition("/")[2]
        missed = [LABELS[view] for view in VIEWS if view not in seen]
        commit = f" (커밋 {about['commit'][:12]})" if about["commit"] else ""
        pieces = [{"text": f"{about['repository']} 저장소의 {about['path']}{commit} {_line_range(first, last)}에서 {self.label(about)} 코드를 관점 {len(seen)}개"
                           f"({', '.join(LABELS[view] for view in seen)})로 살폈습니다.", "citations": [1]}]
        if references:
            pieces.append({"text": "함께 본 참고 코드: " + ", ".join(f"{part.path} {_line_range(part.start, part.end)}" for part in references),
                           "citations": [index + 2 for index in range(len(references))]})
        notes = []
        if last < wanted:
            notes.append(f"한 번에 살필 수 있는 길이를 넘어 {last}줄까지만 살폈습니다. 이어서 보려면 \"{name} {last + 1}번 줄부터 검토해 줘\"처럼 말씀해 주세요.")
        if hidden:
            notes.append(f"{', '.join(_line_range(*span) for span in _spans(hidden))}은 보호할 값이 있거나 읽지 못해 살피지 못했습니다.")
        if missed:
            notes.append(f"끝까지 보지 못한 관점이 있습니다: {', '.join(missed)}.")
        if unchecked:
            notes.append(f"나온 지적 가운데 {unchecked}건은 맞는지 확인하지 못해 보여 드리지 않습니다.")
        if notes:
            pieces.append({"text": "\n".join(notes), "citations": []})
        if not any(item["tier"] != "IMPROVE" for item in items):
            pieces.append({"text": "살핀 범위에서 결함을 확인하지 못했습니다. 결함이 없다는 뜻은 아닙니다.", "citations": []})
        first_tier = next((item["tier"] for item in items if item["tier"] in _NOTICES), None)  # 맞지 않을 수 있다는 말은 맨 앞의 제목 밑에 한 번만 적습니다
        for tier, title in _TIERS.items():
            for index, item in enumerate(held := [item for item in items if item["tier"] == tier]):
                heading = [f"{title} {len(held)}건", *([_NOTICES[tier]] if tier == first_tier else [])] if index == 0 else []
                pieces.append({"text": "\n".join([*heading, _item_text(item)]), "citations": [1]})
        pieces.append({"text": MAY_MISS, "citations": []})
        body = Piece(about["path"], first, tuple(source.lines[first - 1:last]))
        evidence = [self.code_evidence(about["repository"], body, self.rule.file_read.tool), *(self.code_evidence("", part, self.rule.tool) for part in references)]
        subject = self.subject | {"path": about["path"], "repository": about["repository"], "next": last + 1 if last < wanted else None}
        return _result("DONE", [], pieces=pieces, evidence=evidence, scopes=scopes, items=items, subject=subject, partial=bool(missed or unchecked or hidden))


def _spans(numbers: Iterable[int]) -> list[tuple[int, int]]:
    spans = []
    for number in numbers:
        if spans and number == spans[-1][1] + 1:
            spans[-1] = spans[-1][0], number
        else:
            spans.append((number, number))
    return spans


def _declares(row: _Row, name: str) -> bool:
    """이 조각에 이름의 선언이 있는지입니다."""
    return row.lines is not None and Source(row.path, dict(enumerate(row.lines, 1))).member(name) is not None


def _pieces(rows: Iterable[_Row]) -> list[list[_Row]]:
    """줄이 이어지는 조각끼리 붙인 것입니다. 찾은 차례를 지킵니다."""
    pieces = []
    for row in rows:
        if row.lines is None:
            continue
        joined = next((part for part in pieces if (part[-1].repository, part[-1].path, part[-1].end + 1) == (row.repository, row.path, row.start)), None)
        if joined is not None:
            joined.append(row)
        else:
            pieces.append([row])
    return pieces


# ---------------------------------------------------------------- 답 합치기

_STATES = {"DONE": ("SUCCEEDED", "SUCCESS", "ANSWER"), "DETAIL": ("SUCCEEDED", "SUCCESS", "ANSWER"), "ASK": ("SUCCEEDED", "EMPTY", "NO_EVIDENCE"),
           "CHOOSE": ("SUCCEEDED", "EMPTY", "NO_EVIDENCE"), "NOT_FOUND": ("SUCCEEDED", "EMPTY", "NO_EVIDENCE"), "DENIED": ("FAILED", "DENIED", "NO_EVIDENCE"),
           "FAILED": ("FAILED", "SOURCE_UNAVAILABLE", "NO_EVIDENCE")}


def without_review(gathered: dict, planned: Mapping, reviewed: dict | None) -> tuple[dict, dict | None]:
    """검토할 요구를 뺀 조회 결과와 검토의 결과입니다."""
    if reviewed is None:
        return gathered, None
    needs = set(planned["codeReview"]["needs"])
    # 뺀 요구는 다음 질문이 이 질문을 끝난 조회로 읽지 않게 대화 기록에 남깁니다.
    return (gathered | {"requirements": [need for need in gathered["requirements"] if need["id"] not in needs]},
            reviewed | {"requirements": [need for need in gathered["requirements"] if need["id"] in needs]})


def withheld(reviewed: Mapping) -> dict:
    """검토한 뒤 코드를 볼 권한이 바뀌었을 때의 결과입니다."""
    return _result("DENIED", ["권한을 다시 확인하지 못해 검토한 결과를 보여 드릴 수 없습니다."]) | {"requirements": reviewed["requirements"]}


def combined(base, reviewed: Mapping, job_id: UUID):
    """조회의 답 `base`와 검토의 결과를 한 답으로 합칩니다. 함께 물은 것이 없으면 `base`는 None입니다."""
    from .answers import GENERAL_NOTICE, _evidence_id, _marks
    from .jobs import Outcome

    job_status, result_status, kind = _STATES[reviewed["status"]]
    if reviewed["error"]:
        job_status, result_status = "FAILED", "FAILED"
    if reviewed["partial"] and reviewed["status"] == "DONE":
        job_status, result_status, kind = "PARTIAL", "PARTIAL", "PARTIAL"
    answer = (base.payload.get("answer") if base is not None else None) or {"citations": [], "sentences": []}
    blocks = list(base.payload.get("blocks", ())) if base is not None else []
    text = (base.assistant_text or "함께 물으신 자료는 확인하지 못했습니다.") if base is not None else ""
    shift = max((citation["number"] for citation in answer["citations"]), default=0)
    citations, evidence, sentences = [], [], []
    for number, item in enumerate(reviewed["evidence"], shift + 1):
        citation = {"evidenceId": _evidence_id(job_id, f"review/{number}"), "sourceType": "SYSTEM", "location": {"toolId": item["tool"], "ref": "aggregate", "fields": item["fields"]},
                    "title": item["title"], "number": number}
        citations.append(citation)
        evidence.append(citation | {"maskedText": item["body"]})
    for piece in reviewed["pieces"]:
        numbers = [number + shift for number in piece["citations"]]
        content = piece["text"]
        joined = f"{text}\n\n{content}{_marks(numbers)}" if text else content + _marks(numbers)
        if mask_text(joined) != joined:
            # 앞뒤 글이 이어져 보호 대상 표기로 보이는 조각은 뺍니다.
            content, numbers = GENERAL_NOTICE, []
            joined = f"{text}\n\n{content}" if text else content
        sentences.append({"text": content, "citations": numbers})
        blocks.append({"id": f"b{len(blocks)}", "type": "TEXT", "content": content})
        text = joined
    used = {number for sentence in sentences for number in sentence["citations"]}
    citations, evidence = [item for item in citations if item["number"] in used], [item for item in evidence if item["number"] in used]
    dependencies = {"hostScopes": reviewed["scopes"]} if reviewed["scopes"] else {}
    if base is None:
        payload = {"answer": {"kind": kind, "text": text, "citations": citations, "sentences": sentences}, "blocks": blocks}
        return Outcome(job_status, result_status, reviewed["error"], payload, assistant_text=text, source_dependencies=dependencies, evidence=tuple(evidence))
    complete = reviewed["status"] in {"DONE", "DETAIL"} and job_status == "SUCCEEDED" and base.job_status == "SUCCEEDED" and base.result_status in {"SUCCESS", "EMPTY"}
    scopes = _unique([*base.source_dependencies.get("hostScopes", []), *reviewed["scopes"]])
    return replace(base, job_status="SUCCEEDED" if complete else "PARTIAL", result_status="SUCCESS" if complete else "PARTIAL", error_code=None,
                   payload=base.payload | {"answer": answer | {"kind": "ANSWER" if complete else "PARTIAL", "text": text, "citations": [*answer["citations"], *citations],
                                                               "sentences": [*answer["sentences"], *sentences]}, "blocks": blocks},
                   assistant_text=text, source_dependencies=base.source_dependencies | ({"hostScopes": scopes} if scopes else {}), evidence=(*base.evidence, *evidence))

