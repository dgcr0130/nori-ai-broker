"""모델을 바꾸거나 새로 만들어 달라는 요청을 변경안으로 만듭니다.

모델은 바꾸지 않습니다. TC의 원장에 변경안만 만들고, 저장은 사용자가 카드에서 "적용"을 눌러야 합니다.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from .json_codec import canonical_json
from .model_change_before import key_of, recorded, saved_changes
from .model_change_check import RENAME, Checked, check
from .model_change_context import ModelContext, empty_context, read_context, unread_names
from .model_change_request import MAX_CHANGES, MAX_SCOPES, asked_kinds, fitted_input, kind_input, new_model_input, refused_before
from .model_change_text import change_line, flow_lines
from .model_change_words import ARROW, NAME, NAMES, QUOTED, before_kind, beside_kind, inside, named, names_in, says_no, says_yes, spoken, unquoted, without_names
from .registration import ChangeKind, ModelChangeRules, WorkflowRegistration
from .wire import TIME, UUID_TEXT, mask_text

RESULT_STAGE = "model-change.result"
FOCUS_LENGTH = 256
MODEL_GUESSES = 3  # 모델이라고 말하지 않은 이름을 TC에서 찾아 볼 수 있는 개수
SAVED_BY_USER = '아직 저장하지 않았습니다. 아래 카드에서 확인하고 "적용"을 누르면 저장합니다.'
NOTHING_SAVED = "저장한 것은 없습니다."
JOINED = "앞에서 보여 드린 변경안의 내용까지 합쳤습니다. 이 카드만 적용하시면 됩니다."
SAME = "앞에서 보여 드린 변경안과 내용이 같습니다. 방금 하신 말씀이 들어가지 않았다면 무엇을 어떻게 바꿀지 다시 알려 주세요."
LEFT = "앞에서 보여 드린 변경안에서 이미 저장된 것은 빼고, 남은 것만 담았습니다."

_BOUND = r"(?:(?:붙은|연결된|등록된|적용된|걸린|물린|쓰는|쓰고\s*있는|사용하는|사용\s*중인)\s*)?"
_WIRED = r"(?:(?:SECS|SOCKET|소켓|PLC)\s*(?:방식의?|통신)?\s*)?"
_BEFORE_MODEL = re.compile(
    rf"(?<![A-Za-z0-9_])({NAME})(?:이?라는|이란)?\s*(?:설비|장비)?(?:의|에|가|이|에서)?\s*{_BOUND}{_WIRED}(?:모델|model(?![A-Za-z]))", re.I)
_AFTER_MODEL = re.compile(rf"(?:모델|model)\s*(?:이름[은이]?|명[은이]?)?\s*({NAME})(?=\s*(?:에다|에|의|쪽|안에)(?!러))", re.I)
_EQUIPMENT = re.compile(rf"(?<![A-Za-z0-9_])({NAME})\s*(?:설비|장비)", re.I)
_PLACE = re.compile(rf"(?<![A-Za-z0-9_])({NAME})(?:에다가|에다|에서|에도|에는|에|의|쪽)(?![가-힣])(?!\s*(?:설명|값|이름|비고))", re.I)
_QUOTED_MODEL = re.compile(r"\s*(?:이?라는\s*)?(?:설비|장비)?\s*(?:모델|model(?![A-Za-z]))", re.I)
# "세트로", "메시지"처럼 이름만 늘어놓은 말이 아니라 서술어가 있는 말입니다.
_PREDICATE = re.compile(r"[가-힣](?:요|다|죠|줘|까|해|돼|네|니|거든|는데|은데|한데|인데|함|됨)(?=\s*(?:[.,!~\n]|$))")
_LEADING = re.compile(rf"\s*({NAME})\s+({NAME})(?![A-Za-z0-9_])")


# ---------------------------------------------------------------- 길잡이

@dataclass(frozen=True)
class Route:
    """실행을 요청한 구간을 어디로 보낼지입니다."""

    kind: str | None  # CHANGE(변경안), NEW(새 모델), PARAMETER(설비의 것인지 모델의 것인지 되묻기), SCREEN(화면에서 하는 일), None(지금의 안내)
    screen: tuple[str, ...] = ()  # 함께 말한, 화면에서만 하는 일


def _without_others(text: str, rules: ModelChangeRules) -> tuple[str, tuple[str, ...]]:
    """모델 변경이 아닌 실행을 부른 말을 뺀 나머지와, 뺀 것 가운데 화면에서 하는 일입니다."""
    screen = []
    for label, pattern in rules.screen.items():
        text, count = pattern.subn(" 〃 ", text)
        screen += [label] * bool(count)
    for pattern in rules.elsewhere:
        text = pattern.sub(" 〃 ", text)
    return text, tuple(screen)


def _speaks_of_model(text: str, rules: ModelChangeRules) -> bool:
    return rules.model.search(text) is not None or find_target(text, rules).certain


def _message(text: str, names: Iterable[str], rules: ModelChangeRules) -> bool:
    return rules.message.search(text) is not None or any(
        kind.names is not None and kind.names.fullmatch(name) for kind in rules.kinds.values() for name in names)


def _quoted(text: str) -> tuple[bool, bool]:
    """따옴표로 묶어 부른 것 가운데 모델 안의 것이 있는지와, 모델이 있는지입니다. 영문 이름만 묶은 것은 이름으로 읽습니다."""
    marks = [match for match in QUOTED.finditer(text) if inside(match) and not NAMES.fullmatch(inside(match))]
    models = [match for match in marks if _QUOTED_MODEL.match(text, match.end())]
    return len(marks) > len(models), bool(models)


def _parts_said(rest: str, names: Iterable[str], rules: ModelChangeRules) -> list[ChangeKind]:
    """메시지 말고 요청이 부른 종류입니다."""
    bare = without_names(rest, names)
    return [kind for kind in rules.kinds.values() if not kind.message and kind.pattern.search(bare)]


def _ordered(rest: str, rules: ModelChangeRules) -> bool:
    """바꾸라고 시킨 말인지입니다. "추가한 메시지", "변경 후"처럼 꾸미는 말은 아닙니다."""
    return any(rules.order.match(rest, match.end()) for match in rules.edit.finditer(rest))


def route(text: str, whole: str, rules: ModelChangeRules) -> Route:
    """실행을 요청한 구간 `text`가 모델 변경인지입니다. `whole`은 그 구간이 든 질문입니다."""
    names = names_in(text, rules)
    rest, screen = _without_others(unquoted(text), rules)
    refused = Route("SCREEN" if screen else None, screen)
    if (rules.new_model.pattern.search(rest) or rules.new_model.needed.search(rest)) and not rules.new_model.about.search(rest):
        return Route("NEW", screen)
    said, target = _parts_said(rest, names, rules), find_target(text, rules).name
    alone = any(kind.alone is not None and kind.alone.search(rest) for kind in said)
    quoted, quoted_model = _quoted(text)
    message, speaks = _message(rest, names, rules), _speaks_of_model(rest, rules)
    if not rules.edit.search(rest):
        # 이미 실행을 요청한 구간이므로, 모델과 그 안의 무엇을 말했으면 바꾸라는 말이 없어도 됩니다. 조회나 다른 실행을 부른 말은 아닙니다.
        named_row = speaks and (said or message or quoted or len(names) > 1)
        if not (rules.wish.search(rest) and (named_row or alone) or named_row and rest == unquoted(text) and not rules.lookup.search(rest)):
            return refused
    if speaks:
        if not said and not message and not quoted and len(names) <= 1 and (target or quoted_model) and not rules.edit.search(rules.remove.sub(" ", rest)):
            return Route("SCREEN", tuple(dict.fromkeys((next(iter(rules.screen)), *screen))))  # 지울 행을 말하지 않았으면 모델을 지워 달라는 말입니다
        if names or said or message or quoted or rules.current.search(rest) or rules.object.search(rest):
            return Route("CHANGE", screen)
        return refused
    if rules.not_model.search(rest):
        return refused
    if names and (message or alone and (_ordered(rest, rules) or not rules.edit.search(rest))):
        return Route("CHANGE", screen)
    if target and _ordered(rest, rules) and not re.search(r"ECID|값|\d\s*(?:으로|로)(?![가-힣])", rest, re.I) and any(
            before.name == target and before.row and before.numbered for before in before_kind(rest, rules)):
        return Route("CHANGE", screen)  # "ZZ_01 이벤트 5100 꺼 줘"처럼 모델 안의 번호를 불렀습니다. ECID나 변수에 값을 넣는 것은 설비에 하는 일입니다
    around, _ = _without_others(unquoted(whole), rules)
    if names and text != whole and _speaks_of_model(around, rules) and not rules.equipment.search(rest) and (
            _message(around, (), rules) or any(kind.pattern.search(around) for kind in rules.kinds.values() if not kind.message)):
        return Route("CHANGE", screen)
    if names and any(kind.equipment for kind in said) and not rules.equipment.search(rest):
        return Route("PARAMETER", screen)
    return refused


@dataclass(frozen=True)
class Target:
    name: str | None = None
    several: tuple[str, ...] = ()  # 서로 다른 모델을 함께 말했으면 그 이름들
    current: bool = False  # "이 모델"처럼 앞에서 다룬 모델을 가리켰는지
    certain: bool = False  # 모델이라고 말했는지


def find_target(text: str, rules: ModelChangeRules) -> Target:
    """요청이 말한 모델입니다. 설비로 말했으면 TC가 그 설비의 모델로 풉니다."""
    text = unquoted(text)
    names, beside = set(names_in(text, rules)), beside_kind(text, rules)
    kinds = [kind.names for kind in rules.kinds.values() if kind.names is not None]

    def picked(*patterns):
        found = [match[1] for pattern in patterns for match in pattern.finditer(text)]
        return tuple(dict.fromkeys(name for name in found if name in names and not any(kind.fullmatch(name) for kind in kinds)))

    said = picked(_BEFORE_MODEL) or picked(_AFTER_MODEL) or tuple(
        name for name in names_in(text, rules) if "MODEL" in name.upper() and NAMES.fullmatch(name) and name not in beside)
    if said:
        return Target(said[0] if len(said) == 1 else None, said if len(said) > 1 else (), certain=True)
    if rules.current.search(text):
        return Target(current=True)
    before = [found for found in before_kind(text, rules) if not any(kind.fullmatch(found.name) for kind in kinds)]
    owners = tuple(dict.fromkeys(found.name for found in before if found.row and found.clear))
    models = tuple(name for name in owners if "MODEL" in name.upper())
    equipment, rows = picked(_EQUIPMENT), {found.row for found in before}
    placed = equipment or tuple(name for name in picked(_PLACE) if name not in rows)
    if not models and not placed:
        models = tuple(dict.fromkeys(found.name for found in before if "MODEL" in found.name.upper()))
    if models:
        return Target(models[0] if len(models) == 1 else None, models if len(models) > 1 else (), certain=True)
    if owners and not equipment:
        return Target(owners[0] if not set(placed) - {owners[0]} else None)  # 둘이 다르면 어느 쪽이 모델인지 되묻습니다
    if not placed and (first := _LEADING.match(text)) and first[1] not in beside and first[2] in beside:
        placed = picked(_LEADING)  # "ASH_12 LOT_END Flow"처럼 조사 없이 앞에 부른 이름입니다
    return Target(placed[0] if placed else None)


# ---------------------------------------------------------------- 이어받기와 계획

def _short_answer(text: str, rules: ModelChangeRules) -> bool:
    """이름·숫자·종류만 말한 답인지입니다."""
    if "?" in text or len(text) > 200:
        return False
    text = QUOTED.sub(" ", text)
    for pattern in (NAMES, *(kind.pattern for kind in rules.kinds.values()), *rules.new_model.comms.values(), rules.reply):
        text = pattern.sub(" ", text)
    return not re.search(r"\w", text)


def applies(text: str, rules: ModelChangeRules) -> bool:
    """방금 만든 변경안을 그대로 적용하라는 말뿐인지입니다."""
    text = unquoted(text)
    if len(text) > 60 or not rules.apply.search(text):
        return False
    return not re.search(r"\w", rules.reply.sub(" ", re.sub(r"변경\s*안|카드|제안|[그이]렇게|[그이]대로|[그이]걸로", " ", rules.apply.sub(" ", text))))


def _cancels(text: str, prior: Mapping, rules: ModelChangeRules) -> bool:
    """앞의 요청 전체를 그만두라는 말인지입니다. "투입 취소 요청"처럼 넣을 글에 든 말과, "TRAY_OUT은 취소하고요"처럼 부른 것 하나만 빼라는 말은 아닙니다."""
    plain, before = unquoted(text), "\n".join(prior["questions"])
    for match in rules.cancel.finditer(plain):
        clause = re.split(r"[.,!?\n]", plain[:match.start()])[-1]
        if re.match(r"\s*(?:요청|보고|메시지|메세지|이벤트|명령|신호|처리|완료|알림|사유|건수|여부|시각|시간|응답|통보)", plain[match.end():]) or rules.describe.search(clause):
            continue
        called = names_in(clause, rules)
        kinds = [kind for kind in rules.kinds.values() if kind.pattern.search(clause)]
        rest = plain[:match.start() - len(clause)] + plain[match.end():]
        if (called or kinds) and (set(called) - set(names_in(before, rules)) and names_in(rest, rules)
                                  or kinds and any(kind.pattern.search(before) for kind in rules.kinds.values() if kind not in kinds) or kinds and rules.message.search(before)):
            continue  # "PRESS_MAX만요. TEMP_AVG는 됐습니다", "파라미터 추가는 취소할게요"처럼 하나만 뺐습니다
        spared = [name for name in called if spoken(name, before)]
        if spared and set(names_in(before, rules)) - {*spared, prior["model"]} or spared and re.search(r"[은는만]\s*$", clause) and names_in(plain[match.end():], rules):
            continue
        return True
    return False


def _answers(text: str, prior: Mapping, rules: ModelChangeRules) -> bool:
    """바로 앞에 되물은 것(종류, 이름, 값, 업무, 짐작, 모델)에 대한 답이 들어 있는지입니다."""
    reply, plain, names = prior["replies"][-1] if prior["replies"] else "", unquoted(text), names_in(text, rules)
    if says_yes(text) or says_no(text):
        return True
    if "인가요" in reply and any(kind.message and kind.pattern.search(plain) for kind in rules.kinds.values()):
        return True
    listed = [name for name in re.findall(rf"[·,]\s*({NAME})|({NAME})(?=\s*(?:·|,|가운데|에 모두))", reply) for name in name if name]
    if any(spoken(name, text) for name in listed):
        return True
    first = re.split(r"(?<=[.!?])\s+|\n", text.strip())[0]
    if re.search(r"이름을|어느 모델|업무|그룹", reply) and names and not rules.lookup.search(unquoted(first)):
        return prior["model"] is None or not find_target(text, rules).certain
    return re.search(r"값|수를|경로|글자|단위|주소|설명|어떻게|무엇", reply) is not None and re.match(r"\s*(?:값은\s*)?-?\d[\d.,]*\s*\S{0,8}(?:이?요|입니다|으로|로|이에요|예요)", first) is not None


def continues(text: str, planned: Mapping, prior: Mapping | None, rules: ModelChangeRules) -> bool:
    """바로 앞에서 되물은 변경 요청에 답한 글인지입니다."""
    if prior is None or prior["status"] != "ASK" or _cancels(text, prior, rules):
        return False
    rest, screen = _without_others(unquoted(text), rules)
    replied = _answers(text, prior, rules)
    if (screen or "〃" in rest and rules.also.search(unquoted(text))) and not replied:
        return False
    if prior.get("asked") == "PARAMETER" and rules.equipment.search(rest) and not rules.model.search(rest):
        return False
    target, names, found = find_target(text, rules), names_in(text, rules), route(text, text, rules)
    if found.kind == "NEW" and not (prior["new"] and len(text) <= 60):
        return False
    if found.kind == "CHANGE" and target.certain and not prior["new"] and not (replied and target.name == prior["model"]) and (
            len(names) > 1 or _message(rest, (), rules) or any(kind.pattern.search(rest) for kind in rules.kinds.values())):
        return False
    if _short_answer(text, rules) or replied and not rules.lookup.search(rest):
        return True
    needs = planned["requirements"]
    return bool(needs) and len(text) <= 400 and all(need["index"] is not None and "error" in need and not need["inputs"] and not need["outputs"]
                                                    for need in needs) and not rules.lookup.search(rest)


def follows(question: str, prior: Mapping | None, rules: ModelChangeRules) -> bool:
    """바로 앞에 보여 준 변경안이나 거절에 이어서 한 말일 수 있는지입니다. 이어서 한 말인지는 27B가 고릅니다. 적용하라는 말과 앞의 요청을 취소하는 말은 아닙니다."""
    return (prior is not None and prior["status"] in {"CREATED", "REJECTED"} and prior.get("shown") is not None and len(prior["shown_scopes"]) <= MAX_SCOPES
            and not (prior["status"] == "CREATED" and applies(question, rules)) and not _cancels(question, prior, rules))


def _carried(change: Mapping) -> dict:
    """앞에서 보여 준 변경안에 이어진 요청이 다음 말까지 가져가는 것입니다. 그 변경안의 내용과, 보여 준 글이 쓴 범위입니다."""
    return {name: change[name] for name in ("before", "shown_scopes") if change.get(name)}


def _to_execute(need: Mapping) -> dict:
    """실행을 요청한 요구의 계획입니다. 조회할 것이 남지 않아 도구를 부르지 않습니다."""
    return {key: need[key] for key in ("id", "index", "span", "resumeNeedId")} | {
        "intent": "UNSUPPORTED", "inputs": [], "outputs": [], "missingOutputs": [], "conditions": [], "dependsOn": [], "operation": None, "error": "UNSUPPORTED"}


def _orders_change(text: str, whole: str, rules: ModelChangeRules) -> bool:
    """모델 안의 것을 이름이나 번호로 불러 바꾸라고 분명히 시킨 말인지입니다.

    "추가한 메시지"처럼 꾸미는 말, 보여 달라는 말이 함께 있는 것과 답의 모양을 바꾸라는 말은 아닙니다.
    """
    names, plain = names_in(text, rules), unquoted(text)
    if rules.lookup.search(plain) or rules.display.search(plain) or route(text, whole, rules).kind != "CHANGE":
        return False
    target, (rest, _) = find_target(text, rules), _without_others(plain, rules)
    numbered = any(re.search(rf"(?:{kind.pattern.pattern})\s*\d", rest, re.I) for kind in _parts_said(rest, names, rules))
    if not (set(names) - {target.name, *target.several} or numbered or _quoted(text)[0]):
        return False
    return _ordered(rest, rules)


def _misread(planned: Mapping, question: str, rules: ModelChangeRules) -> dict:
    """모델의 내용을 보여 주는 조회로 읽었지만 바꾸라고 시킨 말인 요구를 실행 요구로 바로잡은 계획입니다.

    다른 요구가 그 값을 쓰거나 앞 조회의 결과에 따라 할 일이면 조회로 둡니다.
    """
    needs = planned["requirements"]
    used = {place for need in needs for place in need["dependsOn"]}
    return dict(planned) | {"requirements": [
        _to_execute(need) if need["intent"] in rules.reads and place not in used and not need["conditions"]
        and _orders_change(question[need["span"]["start"]:need["span"]["end"]], question, rules) else need for place, need in enumerate(needs)]}


def _continued(planned: Mapping, question: str, job_id: UUID, change: Mapping) -> dict:
    """질문 전체가 앞의 변경에 이어진 것인 계획입니다."""
    planned = _whole(planned, question, job_id)
    return planned | {
        "modelChange": {"needs": [need["id"] for need in planned["requirements"]], "questions": [question], "replies": [], "request": None, "also": [], "model": None, "recent": None,
                        "several": [], "asked": None, "new": False, "apply": False, "scopes": []} | change}


def _refused(need: Mapping) -> bool:
    return need.get("error") == "UNSUPPORTED"


def _part(question: str, need: Mapping) -> str:
    return question[need["span"]["start"]:need["span"]["end"]]


def _other_work(text: str, rules: ModelChangeRules) -> bool:
    """화면에서 하는 일이나 다른 실행, 설비 파라미터만 말해 모델 변경이 아닌 것이 분명한 구간인지입니다."""
    names, plain = names_in(text, rules), unquoted(text)
    rest, _ = _without_others(plain, rules)
    said, message = _parts_said(rest, names, rules), _message(rest, names, rules)
    if rules.equipment.search(rest) and not rules.model.search(rest) and said and not message and all(kind.equipment for kind in said):
        return True
    return rest != plain and len(names) <= 1 and not (said or message or _quoted(text)[0]) and not any(
        pattern.search(rest) for pattern in (rules.edit, rules.more, rules.new_model.pattern, rules.new_model.needed))


def _after_cancel(text: str, prior: Mapping | None, rules: ModelChangeRules) -> str | None:
    """앞에서 다루던 모델의 요청을 취소하면서 새로 부탁한 말입니다. "아까 건 취소하고요. Report 300이나 지워 주세요"의 뒷말입니다. 취소만 했으면 None입니다."""
    if prior is None or prior["status"] not in _HANDLED or prior["model"] is None or (found := rules.cancel.search(text)) is None:
        return None
    after = re.sub(r"^[가-힣]*(?:\s*(?:주시고요?|주세요|줘요?|할게요?|부탁\S*))*[\s.,!~]*", "", text[found.end():], count=1)
    before = " ".join(line.strip() for line in re.split(r"(?<=[.!?])\s+|\n", text) if not rules.cancel.search(line))
    for rest in (after, before):
        names = names_in(rest, rules)
        if names or _parts_said(unquoted(rest), names, rules) or rules.message.search(rest):
            return rest
    return None


def asks_kind(planned: Mapping, question: str, rules: ModelChangeRules, prior: Mapping | None) -> bool:
    """모델 변경인지를 27B에게 물어볼 질문인지입니다. 되물은 것에 답한 말과, 모델이라는 말도 이름도 없는 말은 묻지 않습니다. 변경안이나 거절 바로 뒤의 말은 모두 묻습니다."""
    if planned["error"] not in {None, "PLAN_INVALID"}:
        return False
    if follows(question, prior, rules):
        return True
    if planned.get("answer") or prior is not None and prior["status"] == "CREATED" and applies(question, rules):
        return False
    plain, names, needs = unquoted(question), names_in(question, rules), planned["requirements"]
    model = rules.model.search(plain) is not None
    if not (model or names or _after_cancel(question, prior, rules)) or continues(question, _misread(planned, question, rules), prior, rules):
        return False
    if any(_refused(need) and not _other_work(_part(question, need), rules) for need in needs):
        return True
    if needs and all(map(_refused, needs)) or rules.lookup.search(plain) or rules.display.search(plain):
        return False
    bare = without_names(plain, names)
    return model or rules.message.search(plain) is not None or any(kind.pattern.search(bare) for kind in rules.kinds.values())


async def read_kind(store, job, question: str, state, drive, prior: Mapping | None = None) -> str | None:
    """27B가 고른, 부탁한 일의 종류입니다. 답을 받지 못했으면 None이고, 그때는 낱말만으로 정합니다. `prior`는 이 말이 이어졌을 수 있는 앞의 결과입니다."""
    from .model_contract import ModelInputError
    from .scheduler import KIND_STAGE

    data = kind_input(question, prior)
    for profile in await _writing_profiles(store, job):
        try:
            profile.prepare(data)
            break
        except ModelInputError:
            continue
    else:
        return None
    try:
        output, _ = await _written(store, job, state, drive, KIND_STAGE, data, prior["shown_scopes"] if prior else [])
    except _Lost:
        return None  # 놓친 작업의 계획은 저장하지 않습니다
    return output["what"] if output else None


def _says_change(text: str, rules: ModelChangeRules) -> bool:
    """바꾸라는 말이나 화살표가 있는지입니다. "등록된 메시지"처럼 꾸미는 말은 아닙니다."""
    plain = unquoted(text)
    return ARROW.search(plain) is not None or any(pattern.search(plain) for pattern in (rules.edit, rules.wish, rules.more)) or any(
        not re.match(r"된|되(?!게|도록)|돼|한(?![가-힣])", plain[match.end():]) for match in rules.create.finditer(plain))


def _only_looks(text: str, rules: ModelChangeRules) -> bool:
    """바꾸라는 말이 없고, 보여 달라는 말이거나 서술어 없이 이름만 늘어놓은 말인지입니다."""
    plain = unquoted(text)
    return not _says_change(text, rules) and (rules.lookup.search(plain) is not None or rules.display.search(plain) is not None or _PREDICATE.search(plain) is None)


def _asked_text(question: str, changed: list[Mapping], kept: list[Mapping], rules: ModelChangeRules) -> str:
    """변경으로 읽을 글입니다. 요구의 구간이 이름, 수나 종류를 빠뜨렸으면 따로 답할 구간만 뺀 질문이고, 그래도 바꿀 것이 없으면 질문 전체입니다."""
    def said(text):
        names = names_in(text, rules)
        bare = without_names(unquoted(text), names)
        return {*names, *re.findall(r"\d+", bare), *(node for node, kind in rules.kinds.items() if kind.pattern.search(bare)),
                *["message"] * (rules.message.search(bare) is not None), *["quoted"] * _quoted(text)[0]}

    text, rest = "\n".join(_part(question, need) for need in changed), question
    for need in sorted(kept, key=lambda need: -need["span"]["start"]):
        rest = f"{rest[:need['span']['start']]}\n{rest[need['span']['end']:]}"
    rest = "\n".join(filter(None, map(str.strip, rest.splitlines()))) if kept else question
    if said(rest) - said(text):
        text = rest
    target = find_target(question, rules).name
    return question if kept and not said(text) - {target} else text


def _agreed(planned: Mapping, question: str, rules: ModelChangeRules, job_id: UUID, kind: str) -> tuple[Mapping, list[tuple[Mapping, str, Route]], str | None]:
    """27B가 모델 변경이나 새 모델이라고 고른 질문의 (계획, 변경인 요구들, 변경으로 읽을 글)입니다. 조회가 분명하면 요구가 비어 있습니다."""
    needs = planned["requirements"]
    if not any(map(_refused, needs)) and planned["error"] is None and needs and _only_looks(question, rules) and all(
            need["intent"] in rules.lookups and need.get("error") is None for need in needs):
        return planned, [], None
    planned, changed, request = _parted(planned, question, rules, job_id)
    found = [(need, text, route(text, question, rules)) for need in changed for text in [_part(question, need)]]
    if kind == "new" or any(route_.kind == "NEW" for _, _, route_ in found):
        chosen = "NEW"
    elif not any(route_.kind == "CHANGE" for _, _, route_ in found) and any(route_.kind == "PARAMETER" for _, _, route_ in found):
        chosen = "PARAMETER"
    else:
        chosen = "CHANGE"
    return planned, [(need, text, replace(route_, kind=chosen)) for need, text, route_ in found], request


def _parted(planned: Mapping, question: str, rules: ModelChangeRules, job_id: UUID) -> tuple[Mapping, list[Mapping], str]:
    """27B가 모델 변경이라고 고른 질문의 (계획, 변경인 요구들, 변경으로 읽을 글)입니다. 보여 달라고 했거나 다른 실행인 것이 분명한 요구는 따로 답하게 둡니다."""
    needs = planned["requirements"]
    refused = any(map(_refused, needs))
    kept = {place for place, need in enumerate(needs) if (
        _other_work(_part(question, need), rules) if _refused(need)
        else refused and need["intent"] == "OUT_OF_SCOPE" or rules.lookup.search(unquoted(_part(question, need))) is not None)}
    while more := {used for place in kept for used in needs[place]["dependsOn"] if not _refused(needs[used])} - kept:
        kept |= more  # 따로 답할 요구가 값을 쓰는 조회입니다
    if len(kept) == len(needs):
        kept = set()
    if not kept and not refused:
        planned = _whole(planned, question, job_id)
        changed = planned["requirements"]
    else:
        needs = [need if place in kept or _refused(need) else _to_execute(need) for place, need in enumerate(needs)]
        planned, changed = dict(planned) | {"requirements": needs, "error": None}, [need for place, need in enumerate(needs) if place not in kept]
    return planned, changed, _asked_text(question, changed, [needs[place] for place in kept], rules)


def _also_said(request: str, rules: ModelChangeRules) -> list[str]:
    """변경과 함께 다른 실행도 부탁했으면 그것을 하지 않는다고 알릴 표시입니다."""
    plain = unquoted(request)
    return ["다른 작업"] * (_without_others(plain, rules)[0] != plain and rules.also.search(plain) is not None)


def _followed(planned: Mapping, question: str, rules: ModelChangeRules, job_id: UUID, prior: Mapping, recent: str | None) -> dict:
    """바로 앞의 변경안이나 거절에 이어서 한 말의 계획입니다. 앞의 말까지 모두 합쳐 변경안을 다시 만듭니다."""
    planned, changed, request = _parted(planned, question, rules, job_id)
    ids, screen = {need["id"] for need in changed}, _without_others(unquoted(request), rules)[1]
    needs = [need | {"notice": screen_notice(told)} if _refused(need) and need["id"] not in ids and (told := _without_others(unquoted(_part(question, need)), rules)[1]) else need
             for need in planned["requirements"]]
    target = find_target(request, rules)
    # 앞의 모델 말고 다른 모델을 분명히 불렀으면 모델을 바로잡은 것이거나, 같은 변경을 그 모델에도 해 달라는 것입니다.
    others = [name for name in (target.several or ((target.name,) if target.certain and target.name else ())) if name != prior["model"]]
    return dict(planned) | {"requirements": needs, "modelChange": {
        "needs": [need["id"] for need in needs if need["id"] in ids], "questions": [*prior["questions"], request], "replies": [*prior["replies"], prior["shown"]], "request": None,
        "also": list(dict.fromkeys([*screen, *_also_said(request, rules)])), "recent": recent, "new": prior["new"], "asked": None, "apply": False, "chosen": True,
        "model": None if prior["new"] else others[0] if len(others) == 1 else prior["model"] or target.name, "several": others if len(others) > 1 and not prior["new"] else [],
        "scopes": prior["shown_scopes"] if prior["new"] else []} | _carried(prior)}


def _model_names(question: str, rules: ModelChangeRules) -> list[str]:
    """모델이라는 말 없이 부른, 모델일 수 있는 이름입니다. "BIG_77 EVT_017에서"처럼 앞에 부른 이름이 먼저이고, "CVD_31에서도"처럼 자리로 부른 이름이 다음입니다."""
    kinds = [kind.names for kind in rules.kinds.values() if kind.names is not None]
    names = [name for name in names_in(question, rules) if not any(pattern.fullmatch(name) for pattern in kinds)]
    plain = unquoted(question)
    first = names[:1] if names and not any(re.search(rf"(?:{kind.pattern.pattern})\s*$", plain[:plain.find(names[0])], re.I) for kind in rules.kinds.values()) else []
    placed = [name for name in names if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}\s*(?:에서도|에서|에도|에는|에|쪽)(?![가-힣])", plain)]
    leads = first and re.match(r"\s+[A-Za-z0-9]", plain[plain.find(first[0]) + len(first[0]):])
    said = [found] if (found := find_target(question, rules).name) else []
    return list(dict.fromkeys([*first, *said, *placed] if leads else [*said, *placed, *first]))[:MODEL_GUESSES]


def _whole(planned: Mapping, question: str, job_id: UUID) -> dict:
    """질문 전체가 실행을 요청한 요구 하나인 계획입니다."""
    need = _to_execute({"id": str(uuid5(NAMESPACE_URL, f"{job_id}/need/0")), "index": 0, "span": {"start": 0, "end": len(question)}, "resumeNeedId": None})
    return {key: value for key, value in planned.items() if key not in {"overflow", "modelChange"}} | {"requirements": [need], "answer": None, "error": None}


def planned_changes(planned: dict, question: str, rules: ModelChangeRules, job_id: UUID, prior: Mapping | None = None,
                    recent: str | None = None, kind: str | None = None) -> dict:
    """모델 변경 요구를 변경안 단계로 보내도록 표시한 계획입니다.

    `prior`는 바로 앞 작업의 변경 결과이고, `recent`는 같은 대화에서 마지막으로 다룬 모델입니다.
    `kind`는 27B가 고른 종류이며, 묻지 않았거나 답을 받지 못했으면 None이고 낱말만으로 정합니다. other이면 변경으로 보지 않고, follow이면 `prior`에 이어진 말입니다.
    """
    if kind == "follow":
        return _followed(planned, question, rules, job_id, prior, recent)
    if kind == "other" and not all(map(_refused, planned["requirements"])):
        if not any(map(_refused, planned["requirements"])):
            return planned
        kind = None  # 따로 답할 요구가 함께 있으면 그것을 보고 고른 것일 수 있어, 바꾸라는 말인지는 낱말로 정합니다
    original, planned = planned, planned if kind == "other" else _misread(planned, question, rules)
    if prior is not None and prior["status"] == "CREATED" and applies(question, rules):
        return _continued(planned, question, job_id, {"apply": True, "model": prior["model"]})
    if continues(question, planned, prior, rules):
        target = find_target(question, rules)
        if prior["model"] is None and not prior["new"] and not target.name and not target.several:
            names = names_in(question, rules)
            target = Target(names[0]) if names else target  # 모델과 바꿀 것의 이름을 차례로 물었습니다
        model = target.name if target.certain or prior["model"] is None else prior["model"]
        return _continued(planned, question, job_id, {
            "questions": [*prior["questions"], question], "replies": prior["replies"], "new": prior["new"], "recent": recent,
            "model": None if prior["new"] else model or (recent if target.current else None), "several": [] if prior["new"] else list(target.several),
            "scopes": prior["scopes"] if prior["new"] else []} | _carried(prior))
    agreed, request = [], None
    if kind in {"model", "new"}:
        planned, agreed, request = _agreed(original, question, rules, job_id, kind)
        if not agreed:
            return planned
    if planned["error"] or planned.get("answer"):
        return planned
    needs, chosen = [], {"NEW": [], "CHANGE": [], "PARAMETER": []}
    decided, resumed = {need["id"]: found for need, _, found in agreed}, None if kind == "other" else _after_cancel(question, prior, rules)
    for need in planned["requirements"]:
        if not _refused(need):
            needs.append(need)
            continue
        text = _part(question, need)
        found = decided.get(need["id"]) or route(text, question, rules)
        if kind == "other" and found.kind in {"NEW", "CHANGE"}:
            found = replace(found, kind=None)
        elif resumed and found.kind is None and rules.edit.search(unquoted(resumed)):
            found = replace(found, kind="CHANGE")
        if found.kind in chosen and (not agreed or need["id"] in decided):
            chosen[found.kind].append((need, text, found))
        elif found.screen:
            need = need | {"notice": screen_notice(found.screen)}
        needs.append(need)
    # 새 모델을 만들면서 함께 말한 변경은 그 모델의 것입니다.
    picked = chosen["NEW"] + chosen["CHANGE"] if chosen["NEW"] else chosen["CHANGE"] or chosen["PARAMETER"]
    if not picked:
        return planned | {"requirements": needs}
    picked.sort(key=lambda item: item[0]["span"]["start"])
    request = resumed or request or "\n".join(text for _, text, _ in picked)
    target = find_target(request, rules)
    if resumed and target.name is None and not target.several and not target.current:
        target = Target(prior["model"], certain=True)  # 앞에서 다룬 모델의 다른 것을 부탁했습니다
    if target == Target() and (agreed or len(planned["requirements"]) > len(picked)):
        target = find_target(question, rules)
    also = [label for _, _, found in picked for label in found.screen]
    # 설비의 파라미터에는 설명이 없으므로, 설명을 적어 달라는 것은 모델의 파라미터입니다.
    described = kind == "model" and rules.describe.search(unquoted(request)) is not None
    new, asked = bool(chosen["NEW"]), None if chosen["CHANGE"] or chosen["NEW"] or described else "PARAMETER"
    guess = _model_names(question, rules) if kind == "model" and not new and not (target.certain or target.current or target.several) else None
    return planned | {"requirements": needs, "modelChange": {
        "needs": [need["id"] for need, _, _ in picked], "questions": [question], "replies": [], "request": request if request != question else None,
        "also": list(dict.fromkeys(also + _also_said(request, rules))),
        "model": None if new else recent if target.current else target.name, "recent": recent, "several": [] if new else list(target.several),
        "asked": asked, "new": new, "apply": False, "scopes": []} | ({"guess": guess} if guess else {}) | ({"chosen": True} if kind == "model" else {})}


# ---------------------------------------------------------------- 답 글

def screen_notice(labels: Iterable[str]) -> str:
    return f"{named('·'.join(dict.fromkeys(labels)), '은', '는')} TC 화면에서 할 수 있습니다."


def _result(status: str, lines: Iterable[str], change: Mapping, **more) -> dict:
    lines = [line for line in lines if line]
    if status == "REJECTED" and "shown" not in more:
        more = {"shown": {"refused": mask_text("\n".join(line for line in lines if line != NOTHING_SAVED))},
                "shown_scopes": _unique([*change.get("shown_scopes", ()), *more.get("scopes", ())])} | more
    text = mask_text("\n".join(lines))
    return {"status": status, "text": text, "questions": change["questions"], "replies": change["replies"], "asked": change["asked"], "model": change["model"],
            "new": bool(change["new"]), "proposal": None, "scopes": [], "error": None} | _carried(change) | more


def _proposed(lines: Iterable[str]) -> str:
    return mask_text("\n".join(line for line in lines if line))


def _joined(change: Mapping, changes: Iterable[Mapping], context: ModelContext | None, lines: Iterable[str]) -> str:
    """앞 변경안에 이어 만든 카드에 붙이는 말입니다. 바로 앞에 보여 준 카드와 같으면 합쳤다고 하지 않습니다. 긴 값은 글에 줄여 적으므로 글이 같으면 변경의 내용도 견줍니다."""
    last = next((reply["proposed"] for reply in reversed(change["replies"]) if isinstance(reply, dict) and "proposed" in reply), None)
    held, made = change["before"]["changes"], recorded(changes, context)
    return SAME if _proposed(lines) == last and held[max(len(held) - len(made), 0):] == made else JOINED


def _card(change: Mapping, model: str, changes: Iterable[Mapping], context: ModelContext | None, lines: Iterable[str], scopes: Iterable[dict], kept=frozenset(), **new) -> dict:
    """보여 준 변경안에 이어서 말할 때 쓰도록 결과에 남기는 것입니다. 바뀔 내용의 글, 그 글이 쓴 범위와 변경의 내용입니다. 이미 저장되어 그대로 두기로 한 행(`kept`)은 이제 앞 변경안의 것이 아닙니다."""
    held = change.get("before")
    held = held | {"changes": [item for item in held["changes"] if key_of(item) not in kept]} if held and held["model"] == model else {"changes": []}
    return {"shown": {"proposed": _proposed(lines)}, "shown_scopes": _unique([*change.get("shown_scopes", ()), *scopes]),
            "before": held | {"model": model, "changes": [*held["changes"], *recorded(changes, context)]} | new}


def _ask(lines: Iterable[str], change: Mapping, **more) -> dict:
    """되묻는 말은 다음 질문을 읽을 때 함께 쓰므로 남겨 둡니다."""
    lines = [line for line in lines if line]
    return _result("ASK", [*lines, f"아직 변경안을 만들지 않았고 {NOTHING_SAVED}"], change, replies=[*change["replies"], mask_text("\n".join(lines))], **more)


def opening(change: Mapping, rules: ModelChangeRules) -> dict | None:
    """모델을 읽지 않고도 정해지는 답입니다. 모델을 읽어야 하면 None입니다."""
    text = "\n".join(change["questions"][:-1] + [change["request"] or change["questions"][-1]])
    if change["apply"]:
        return _result("APPLY", ['AI가 대신 적용하지 않습니다. 위 답변의 카드에서 내용을 확인하고 "적용"을 눌러 주세요.', "누르기 전에는 모델이 바뀌지 않습니다."], change)
    if change["new"]:
        named_in = [name for name in names_in(text, rules) if not any(pattern.fullmatch(name) for pattern in rules.new_model.comms.values())]
        return None if named_in else _ask(["새로 만들 모델의 이름을 알려 주세요."], change)
    if change["asked"] == "PARAMETER":
        return _ask(["설비 파라미터 변경은 지원하지 않습니다. 설비에 연결된 모델의 파라미터를 바꾸려는 것이면 \"모델 파라미터\"라고 알려 주세요."], change)
    if change["several"]:
        return _result("SEVERAL", [f"한 번에 모델 하나만 바꿀 수 있습니다. {'·'.join(change['several'])} 가운데 하나씩 요청해 주세요.", NOTHING_SAVED], change)
    # 이름은 바꿀 수 없다고 이미 알린 뒤에는 마지막 말만 봅니다.
    if rules.rename.search(change["questions"][-1] if refused_before(change) else text):
        return _result("REJECTED", [RENAME, NOTHING_SAVED], change)
    if change["model"] is None:
        unnamed = not names_in(text, rules) and re.search(r"\d{2,}", text) is None
        return _ask(["어느 모델을 바꿀지 알려 주세요. 모델 이름이나 설비 ID로 말씀하시면 됩니다.",
                     "추가하거나 바꿀 것의 이름도 함께 알려 주세요." if unnamed else ""], change)
    return None


def _also(change: Mapping) -> list[str]:
    screen = [label for label in change["also"] if label != "다른 작업"]
    return ([f"{named('·'.join(screen), '은', '는')} AI가 하지 않습니다. TC 화면에서 할 수 있습니다."] if screen else []) + (
        ["함께 요청하신 다른 작업의 실행은 지원하지 않습니다."] if "다른 작업" in change["also"] else [])


def closed_model(context: ModelContext) -> str | None:
    """바꿀 수 없는 모델이면 그 이유와 할 수 있는 일입니다."""
    if context.state in {"MINE", "NONE"}:
        return None
    if context.state == "OTHER":
        owner = f"{context.owner}님이" if context.owner else "다른 사람이"
        return f"{context.name} 모델은 {owner} 편집하고 있어 바꿀 수 없습니다. 그 편집이 끝난 뒤 다시 요청해 주세요."
    branch = f"\"{context.name} 아래에 브랜치 만들어 줘\"처럼 요청해 브랜치를 만든 뒤 그 이름으로 요청해 주세요."
    if context.state == "ROOT_ONLY":
        return f"{named(context.name, '은', '는')} 루트 모델이라 바로 바꿀 수 없습니다. {branch}"
    if context.state == "DEPRECATED":
        return f"{context.name} 모델은 사용이 끝난(DEPRECATED) 모델이라 바꿀 수 없습니다. 루트 모델 아래에 새 브랜치를 만든 뒤 그 이름으로 요청해 주세요."
    return f"{context.name} 모델을 편집할 수 있는 상태인지 확인하지 못해 변경안을 만들지 못했습니다. 잠시 후 다시 요청해 주세요."


# ---------------------------------------------------------------- 실행

_FAILED = "모델 정보를 읽지 못해 변경안을 만들지 못했습니다."
_LATER = f"{NOTHING_SAVED} 잠시 후 다시 요청해 주세요."


def _failed(line, change, *, code=None, **more):
    return _result("FAILED", [line, _LATER], change, error=code, **more)


def _refused_call(status, change, model) -> dict:
    """도구가 결과를 주지 않은 이유입니다. 없는 모델과 권한이 없는 모델은 원천이 구별해 주지 않습니다."""
    if status in {"DENIED", "EMPTY"}:
        return _result("NOT_FOUND", [f"{named(model, '을', '를')} 모델이나 설비에서 찾지 못했거나 볼 권한이 없어 변경안을 만들지 못했습니다. "
                                     "이름을 확인해 주세요.", NOTHING_SAVED], change)
    if status == "PERMISSION_UNAVAILABLE":
        return _failed("권한을 확인하지 못해 변경안을 만들지 못했습니다.", change)
    if status == "CALL_LIMIT":
        return _failed("한 질문에서 쓸 수 있는 조회 횟수를 넘어 변경안을 만들지 못했습니다.", change)
    return _failed(_FAILED, change)


def _unique(scopes) -> list[dict]:
    return list({canonical_json(scope): scope for scope in scopes}.values())


_HANDLED = frozenset({"CREATED", "REJECTED", "ASK"})  # 찾지 못했거나 바꿀 수 없던 모델은 "이 모델"이 가리키지 않습니다


async def previous_changes(store, job) -> tuple[dict | None, str | None]:
    """바로 앞 작업의 변경 결과와, 같은 대화에서 마지막으로 다룬 모델입니다."""
    async with store.pool.connection() as db:
        rows = await (await db.execute("""
            SELECT s.result FROM broker.job j
              LEFT JOIN broker.job_stage s ON s.job_id = j.id AND s.stage = %s AND s.state = 'CONFIRMED'
             WHERE j.conversation_id = %s AND j.owner_system = %s AND j.owner_subject = %s AND j.admission_order < %s
             ORDER BY j.admission_order DESC
            """, (RESULT_STAGE, job["conversation_id"], job["owner_system"], job["owner_subject"], job["admission_order"]))).fetchall()
    return rows[0]["result"] if rows else None, next(
        (row["result"]["model"] for row in rows if row["result"] and row["result"]["model"] and row["result"]["status"] in _HANDLED), None)


async def propose(store, job, registration: WorkflowRegistration, planned: Mapping, state, drive) -> dict | None:
    """변경안을 한 번만 만들고 그 결과를 저장합니다. 이미 저장한 결과가 있으면 그대로 돌려주며, 작업을 놓쳤으면 None입니다."""
    from .execution import _current, _save, _stage

    async with store.pool.connection() as db:
        saved = await _stage(db, job, RESULT_STAGE)
    if saved is not None:
        return saved["result"]
    try:
        result = await _Proposing(store, job, registration, planned, state, drive).result()
    except _Lost:
        return None
    async with store.pool.connection() as db, db.transaction():
        if await _current(db, store, job) is None:
            return None
        await _save(db, job, RESULT_STAGE, result)
    return result


class _Lost(Exception):
    """작업의 소유권을 놓쳤습니다."""


async def _writing_profiles(store, job) -> list:
    from .runtime import runtime

    async with store.pool.connection() as db:
        config = await runtime(db, job["runtime_revision"])
    return [config.profiles[name] for name in config.systems[job["owner_system"]].routes.get("writing", [])] if config else []


async def _written(store, job, state, drive, name, data, scopes) -> tuple[dict | None, str | None]:
    """27B를 부른 단계의 답과, 답이 없으면 그 오류입니다. 끝난 단계는 다시 부르지 않습니다."""
    from .execution import _current, _stage
    from .scheduler import queue_stage

    queued = await queue_stage(store, job["id"], job["worker_id"], job["ownership"], name, "writing", data)
    if queued:
        await drive(state, job, name, scopes, [], [], data)
    async with store.pool.connection() as db, db.transaction():
        if await _current(db, store, job) is None:
            raise _Lost
        stage = await _stage(db, job, name)
    result = (stage["result"] or {}) if queued else {}
    return (result.get("structured") if queued and stage["state"] == "CONFIRMED" else None), result.get("error")


class _Answered(Exception):
    """변경안을 더 만들지 않고 이 결과로 답합니다."""

    def __init__(self, result: dict):
        self.result = result


class _Proposing:
    """작업 하나의 변경안을 만듭니다. 도구와 27B를 부른 단계는 모두 원장에 남으므로 다시 시작해도 두 번 보내지 않습니다."""

    def __init__(self, store, job, registration, planned, state, drive):
        self.store, self.job, self.registration, self.state, self.drive = store, job, registration, state, drive
        self.rules, self.change = registration.model_change, planned["modelChange"]
        self.position = "context"  # 모델을 읽은 호출의 자리
        self.index = next(need["index"] for need in planned["requirements"] if need["id"] == self.change["needs"][0])

    async def result(self) -> dict:
        rules, change = self.rules, self.change
        tools = self.store.access.host(self.job["owner_system"]).tools
        required = tools[rules.context_tool].required_permissions | tools[rules.propose_tool].required_permissions | tools[rules.new_tool].required_permissions
        if not required <= set(self.job["permission_codes"]):
            return _result("DENIED", ["모델을 바꿀 권한이 없어 변경안을 만들 수 없습니다. 권한이 필요하면 관리자에게 요청해 주세요.", NOTHING_SAVED], change)
        if change.get("guess") and (named_so := await self.guessed(change["guess"])) is not None:
            self.change = change = named_so
        elif change["model"] and not change["asked"] and change["model"].upper() != change["model"]:
            self.change = change = await self.capital() or change
        if (answered := opening(change, rules)) is not None:
            return answered
        try:
            return await (self.new_model() if change["new"] else self.model_change())
        except _Answered as answered:
            return answered.result

    async def guessed(self, names) -> dict | None:
        """모델이라고 말하지 않고 부른 이름 가운데 TC에 있는 것이 있으면 그 모델을 바꾸는 요청입니다. 설비의 이름이고 설비의 파라미터일 수 있으면 None이고, 되묻습니다."""
        text = "\n".join(self.change["questions"])
        for index, name in enumerate(names):
            context = await self.found(f"context{index or ''}", name)
            if context is None:
                continue
            if self.change["asked"] and context.matched_by == "EQUIPMENT" and not (self.rules.create.search(text) or self.rules.remove.search(text)):
                return None  # 설비의 파라미터는 더하거나 지우지 않으므로, 값을 바꾸라는 말일 때만 되묻습니다
            self.position = f"context{index or ''}"
            return {**self.change, "model": name, "asked": None}
        return None

    async def capital(self) -> dict | None:
        """모델 이름을 소문자로 적었고 그대로는 TC에 없으면, 대문자로 적은 모델입니다."""
        name = self.change["model"]
        if await self.found("context", name) is not None or await self.found("capital", name.upper()) is None:
            return None
        self.position = "capital"
        return {**self.change, "model": name.upper()}

    async def found(self, position, name) -> ModelContext | None:
        read = await self.read(position, name)
        return read_context(read, self.rules) if read["status"] in {"SUCCESS", "PARTIAL"} else None

    # ------------------------------------------------------------ 도구와 27B

    async def call(self, position, tool, arguments, scopes) -> dict:
        from .execution import _execute_call

        return await _execute_call(self.store, self.job, self.registration, {"index": self.index}, position, {
            "targets": [], "target": arguments["model"], "period": None, "bindings": {}, "tool": tool, "arguments": arguments, "scopes": scopes})

    async def read(self, position, model, first=()) -> dict:
        focus = ""
        text = "\n".join(self.change["questions"])
        # 숫자로 된 이름(변수·Report·Event ID)과 기호가 든 이름(CMD=PING)도 먼저 달라고 합니다.
        held = [item["name"] for item in (self.change.get("before") or {"changes": []})["changes"]]  # 앞 변경안의 행이 이미 저장되었는지 봅니다
        for name in dict.fromkeys((*first, *held, *names_in(text, self.rules), *re.findall(r"(?<![\w.,=])\d{2,10}(?![\w.,=])|[A-Za-z0-9_]+=[A-Za-z0-9_]+", text))):
            joined = f"{focus},{name}" if focus else name
            if name != model and len(joined) <= FOCUS_LENGTH:
                focus = joined
        return await self.call(position, self.rules.context_tool, {"model": model, "focus": focus}, [])

    async def context(self, position, model, first=()) -> ModelContext:
        read = await self.read(position, model, first)
        if read["status"] not in {"SUCCESS", "PARTIAL"}:
            raise _Answered(_refused_call(read["status"], self.change, model))
        context = read_context(read, self.rules)
        if context is None:
            raise _Answered(_failed(_FAILED, self.change))
        return context

    async def profiles(self) -> list:
        profiles = await _writing_profiles(self.store, self.job)
        if not profiles:
            raise _Answered(_failed("답을 만드는 모델을 쓸 수 없어 변경안을 만들지 못했습니다.", self.change, code="LLM_UNAVAILABLE"))
        return profiles

    def too_long(self) -> _Answered:
        return _Answered(_failed("요청이 길어 변경안을 만들지 못했습니다. 요청을 나누어 주세요.", self.change, code="INPUT_BUDGET_EXCEEDED"))

    async def write(self, name, data, scopes) -> dict:
        """27B가 읽은 요청입니다."""
        output, error = await _written(self.store, self.job, self.state, self.drive, name, data, scopes)
        if output is None:
            denied = error in {"DENIED", "PERMISSION_UNAVAILABLE"}
            raise _Answered(_failed("권한을 확인하지 못해 변경안을 만들지 못했습니다." if denied else "답을 만드는 모델에서 응답을 받지 못해 변경안을 만들지 못했습니다.",
                                    self.change, code=None if denied else "LLM_UNAVAILABLE"))
        return output

    async def requested(self, context: ModelContext, change: Mapping) -> tuple[Checked, list[str], list[dict]]:
        """요청이 말한 변경을 27B로 읽고 지금 모델에 대조한 결과와, 함께 알릴 말과, 답이 쓴 범위입니다."""
        from .model_contract import ModelInputError
        from .scheduler import CHANGE_STAGE

        text = "\n".join([*change["questions"][:-1], change["request"] or change["questions"][-1]])
        # 앞 변경안이 이미 저장되어 있으면 저장하기 전의 모델을 보입니다. 27B는 앞 변경안까지 처음부터 다시 적고, 이미 저장된 것은 뒤에서 뺍니다.
        saved = saved_changes(context, change.get("before"))
        live, context = context, saved.context if saved else context
        said, absent = asked_kinds(context, text, self.rules)
        if absent and not said:
            raise _Answered(self.no_kind([self.rules.kinds[node].label for node in absent], context, list(context.scopes)))  # 27B에 물을 것이 없습니다
        fitted = fitted_input(context, change, self.rules, await self.profiles(), ModelInputError, text)
        if fitted is None:
            raise self.too_long()
        data, rows = fitted
        scopes = _unique([*change.get("shown_scopes", ()), *context.scopes, *(scope for row in rows for scope in row.scopes)])
        output = await self.write(CHANGE_STAGE, data, scopes)
        checked, touched = check(output, live, change, self.rules)
        notes = [f"{named('·'.join(checked.absent), '은', '는')} {context.comm} 모델에 없는 종류라 넣지 않았습니다."] if checked.absent else []
        if checked.outside:
            shown = "·".join(filter(None, checked.outside)) or "함께 말씀하신 것 가운데 일부"
            notes.append(f"{named(shown, '은', '는')} 모델의 내용이 아니어서 넣지 않았습니다.")
        notes += [*checked.notes, *_also(change)]
        used = _unique([*context.scopes, *(scope for row in touched for scope in row.scopes)])
        if checked.several:
            raise _Answered(_result("SEVERAL", [f"한 번에 {MAX_CHANGES}개까지만 바꿀 수 있습니다. 나누어 요청해 주세요.", NOTHING_SAVED], change, scopes=scopes))
        if checked.missing:
            raise _Answered(_ask([f"{context.name} 모델을 바꾸기 전에 확인할 것이 있습니다." if not change["new"] else "새 모델을 만들기 전에 확인할 것이 있습니다.",
                                  *(f"- {line}" for line in (*checked.missing, *checked.refused)), *notes], change, scopes=scopes))
        if checked.refused:
            raise _Answered(_result("REJECTED", [f"{context.name} 모델의 변경안을 만들지 못했습니다.", *(f"- {line}" for line in checked.refused), NOTHING_SAVED, *notes],
                                    change, scopes=scopes, shown_scopes=_unique([*change.get("shown_scopes", ()), *used])))
        return checked, notes, used

    def no_kind(self, labels, context: ModelContext, scopes) -> dict:
        return _result("NO_KIND", [f"{named('·'.join(labels), '은', '는')} {context.comm} 모델에 없는 종류라 바꿀 수 없습니다. {context.name} 모델에 있는 종류는 "
                                   f"{', '.join(self.rules.kinds[node].label for node in context.nodes)}입니다.", NOTHING_SAVED, *_also(self.change)], self.change, scopes=scopes)

    # ------------------------------------------------------------ 있는 모델 바꾸기

    async def model_change(self) -> dict:
        change = self.change
        context = await self.context(self.position, change["model"])
        if called := unread_names(context, "\n".join(change["questions"])):
            context = context.joined(await self.context("unread", change["model"], called))
        if (closed := closed_model(context)) is not None:
            return _result("LOCKED", [closed, NOTHING_SAVED], change, scopes=list(context.scopes))
        checked, notes, used = await self.requested(context, change)
        if not checked.changes:
            if checked.absent:
                return self.no_kind(checked.absent, context, used)
            if checked.saved and not checked.outside:
                return _result("REJECTED", ["앞에서 보여 드린 변경안의 내용은 이미 모델에 저장되어 있고, 더 바꿀 것을 찾지 못해 변경안을 만들지 않았습니다.",
                                            "더 바꿀 것이 있으면 무엇을 어떤 값으로 바꿀지 알려 주세요.", *notes], change, scopes=used)
            return _result("NOT_MODEL_CHANGE", [], change)
        sent = await self.call("propose", self.rules.propose_tool, {
            "model": change["model"], "changes": canonical_json(list(checked.changes)).decode("utf-8")}, used)
        values, used = self.answered(sent, change["model"], context.name, notes, used)
        warnings = values.get("warnings") or []
        made = [change_line(item, context, self.rules) for item in checked.changes]
        before = change.get("before") or {}
        lines = [f"{context.name} 모델의 변경안을 만들었습니다.", *made,
                 *(f"주의: {self.readable(line)}" for line in warnings), *flow_lines(checked.changes, context, self.rules, warnings), *notes,
                 "" if before.get("model") != context.name else LEFT if checked.saved or before.get("new") else _joined(change, checked.changes, context, made),
                 "적용하면 편집본을 새로 만듭니다." if context.state == "NONE" else "", SAVED_BY_USER]
        return _result("CREATED", lines, change, proposal=values["proposal"], scopes=used, **_card(change, context.name, checked.changes, context, made, used, checked.kept))

    def readable(self, line: str) -> str:
        """원천이 적은 종류 이름을 사용자가 부르는 말로 바꿉니다."""
        for node in sorted(self.rules.kinds, key=len, reverse=True):
            line = re.sub(rf"(?<![A-Za-z0-9_-]){re.escape(node)}(?![A-Za-z0-9_-])", self.rules.kinds[node].label, line)
        return line

    def answered(self, sent, model, shown, notes, used) -> tuple[dict, list[dict]]:
        """제안 도구의 응답입니다. 만들어진 것을 확인하지 못했으면 만들었다고 말하지 않습니다."""
        change = self.change
        if sent["status"] in {"DENIED", "EMPTY", "PERMISSION_UNAVAILABLE", "CALL_LIMIT"}:
            raise _Answered(_refused_call(sent["status"], change, model))
        values = sent["items"][0]["values"] if len(sent["items"]) == 1 else {}
        used = _unique([*used, *sent["scopes"]])
        if values.get("status") == "REJECTED":
            raise _Answered(_result("REJECTED", [f"{shown} 모델의 변경안을 만들지 못했습니다.", *(f"- {self.readable(line)}" for line in values.get("problems") or []),
                                                 NOTHING_SAVED, *notes], change, scopes=used))
        proposal = {"version": 1, "kind": "TC_MODEL_CHANGE", "proposalId": values.get("proposalId"), "expiresAt": values.get("expiresAt")}
        if values.get("status") != "CREATED" or not valid_proposal(proposal):
            raise _Answered(_result("FAILED", ["변경안이 만들어졌는지 확인하지 못해 카드를 보여 드릴 수 없습니다.", f"모델에 {_LATER}"], change))
        return values | {"proposal": proposal}, used

    # ------------------------------------------------------------ 새 모델

    async def new_model(self) -> dict:
        from .model_contract import ModelInputError
        from .scheduler import NEW_MODEL_STAGE

        rules, change = self.rules, self.change
        data = new_model_input(change, rules, change["recent"])
        for profile in await self.profiles():
            try:
                profile.prepare(data)
                break
            except ModelInputError:
                continue
        else:
            raise self.too_long()
        wanted = new_model_request(await self.write(NEW_MODEL_STAGE, data, _unique([*change["scopes"], *change.get("shown_scopes", ())])), change, rules)
        if wanted.name is None and not (wanted.branch and wanted.base):
            return _ask(["어느 모델 아래에 브랜치를 만들지 모델 이름을 알려 주세요." if wanted.branch else "새로 만들 모델의 이름을 알려 주세요."], change)
        # 있는 이름인지 먼저 봅니다. 브랜치를 달라고 했는데 없는 이름을 보내면 TC가 새 루트를 만듭니다.
        place = wanted.name or wanted.base
        read = await self.read("context-root", place)
        if read["status"] not in {"SUCCESS", "PARTIAL", "DENIED", "EMPTY"}:
            return _refused_call(read["status"], change, place)
        held = read_context(read, rules) if read["status"] in {"SUCCESS", "PARTIAL"} else None
        if wanted.branch:
            if held is None:
                return _refused_call("EMPTY", change, place)
            if held.parent and (wanted.name is None or held.matched_by == "EQUIPMENT"):
                wanted = replace(wanted, name=held.parent, base=wanted.base or place)
        if held is not None and await self.made_already(wanted):
            return await self.model_change()
        if not wanted.branch and held is not None and held.matched_by != "EQUIPMENT":
            return _result("REJECTED", [f"{held.name} 모델이 이미 있습니다. 다른 이름을 쓰거나, 그 모델을 바꾸려면 바꿀 내용을 말씀해 주세요.",
                                        f"브랜치가 필요하면 \"{held.parent or held.name} 아래에 브랜치 만들어 줘\"처럼 요청해 주세요.", NOTHING_SAVED], change, scopes=list(held.scopes))
        if not wanted.branch and wanted.base is None and wanted.comm is None:
            return _ask([f"{named(wanted.name, '을', '를')} 어떤 통신 방식({', '.join(rules.new_model.comms)})으로 만들지 알려 주세요. 본뜰 모델이 있으면 그 이름을 말씀하셔도 됩니다."],
                        change, scopes=list(change["scopes"]))
        used, notes, changes, source = list(held.scopes) if held else [], _also(change), (), None
        if wanted.changes:
            source = (held if held is not None and wanted.base in {None, place} else await self.context("context", wanted.base)) if wanted.base or held and wanted.branch \
                else empty_context(wanted.name, wanted.comm, rules)
            checked, notes, more = await self.requested(source, change | {"model": wanted.name, "new": wanted.names()})
            changes, used = checked.changes, _unique([*used, *more])
        sent = await self.call("propose", rules.new_tool, {"model": wanted.name, "spec": canonical_json({
            "commInterface": wanted.comm, "maker": wanted.maker, "suffix": wanted.suffix, "copyFrom": wanted.base, "copyVersion": wanted.version,
            "changes": list(changes)}).decode("utf-8")}, used)
        values, used = self.answered(sent, wanted.name, wanted.name, notes, used)
        source = source or (held if wanted.branch else None)
        comm = wanted.comm or (source.comm if source else None)
        copied = f"{wanted.base} 모델의 {f'{wanted.version} 버전' if wanted.version else '최신 저장 버전'}" if wanted.base else (
            f"{wanted.name}의 최신 버전" if wanted.branch else None)
        made = [f"- {named(wanted.name, '은', '는')} 이미 있는 루트 모델입니다. 그 아래에 브랜치만 만듭니다." if wanted.branch else f"- 루트 모델 {named(wanted.name, '을', '를')} 새로 만듭니다.",
                 f"- 만들 브랜치: {values.get('modelName') or '확인하지 못함'}", f"- 통신 방식: {comm or '본뜬 모델과 같음'}", f"- 제조사: {wanted.maker}" if wanted.maker else "",
                 f"- 본뜬 모델: {copied}" if copied else "- 빈 모델에서 시작합니다.", *(change_line(item, source, rules) for item in changes)]
        lines = ["새 모델의 변경안을 만들었습니다.", *made,
                 *(f"주의: {self.readable(line)}" for line in values.get("warnings") or []), *notes, _joined(change, changes, source, made) if change.get("before") else "", "적용하면 편집본까지 만듭니다.", SAVED_BY_USER]
        model = values.get("modelName") or wanted.name
        return _result("CREATED", lines, change, model=model, proposal=values["proposal"], scopes=used,
                       **_card(change, model, changes, source, made, used, new={"name": wanted.name, "suffix": wanted.suffix}))

    async def made_already(self, wanted: "NewModel") -> bool:
        """앞에서 보여 준 새 모델을 사용자가 이미 만들었는지입니다. 만들었으면 그 모델을 바꾸는 요청으로 고칩니다."""
        before = self.change.get("before") or {}
        if before.get("new") != {"name": wanted.name, "suffix": wanted.suffix} or await self.found("made", before["model"]) is None:
            return False
        self.change, self.position = {**self.change, "model": before["model"], "new": False}, "made"
        return True


@dataclass(frozen=True)
class NewModel:
    """새 모델 요청이 말한 것입니다. 말하지 않은 것은 None입니다."""

    name: str | None  # 브랜치만 만들면 그 위의 루트입니다
    branch: bool
    base: str | None
    version: str | None
    comm: str | None
    maker: str | None
    suffix: str | None
    changes: bool  # 만들면서 함께 바꿀 것이 있는지

    def names(self) -> dict:
        return {key: value for key, value in (("name", self.name), ("base", self.base), ("version", self.version), ("maker", self.maker), ("suffix", self.suffix)) if value}


def new_model_request(output: Mapping, change: Mapping, rules: ModelChangeRules) -> NewModel:
    """27B가 읽은 새 모델 요청에서 질문에 근거가 있는 것만 남깁니다."""
    text = "\n".join([*change["questions"][:-1], change["request"] or change["questions"][-1]])
    plain, new = unquoted(text), rules.new_model

    def said(value):
        return spoken(value.strip(), text) if value else None

    base = said(output["base"])
    if output["base"] and (base is None or base.casefold() == "current"):
        base = change["recent"] if rules.current.search(plain) else None
    name, branch = said(output["name"]), output["branch"] and new.branch.search(plain) is not None
    if name is not None and name == base:
        name, base = (name, None) if branch else (None, base)
    comms = [comm for comm, pattern in new.comms.items() if pattern.search(plain)]
    comm = output["comm"] if output["comm"] in comms else comms[0] if len(comms) == 1 and base is None and not branch else None
    maker, suffix = said(output["maker"]), said(output["suffix"])
    known = {value for value in (name, base, maker, suffix, said(output["base_version"])) if value}
    others = [found for found in names_in(text, rules) if found not in known]
    about = rules.message.search(plain) or any(kind.pattern.search(plain) for kind in rules.kinds.values() if not kind.message)
    return NewModel(name, branch, base, said(output["base_version"]), comm, maker if maker not in {name, base} else None, suffix if suffix not in {name, base} else None,
                    output["with_changes"] or bool(others and about))


def _utc(value) -> bool:
    try:
        return isinstance(value, str) and TIME.fullmatch(value) is not None and value.endswith("Z") and datetime.fromisoformat(value) is not None
    except ValueError:
        return False


def valid_proposal(value) -> bool:
    """화면이 카드를 그릴 때 읽는 네 칸입니다."""
    return (isinstance(value, dict) and value.keys() == {"version", "kind", "proposalId", "expiresAt"}
            and type(value["version"]) is int and value["version"] == 1 and value["kind"] == "TC_MODEL_CHANGE"
            and isinstance(value["proposalId"], str) and UUID_TEXT.fullmatch(value["proposalId"]) is not None
            and value["proposalId"] == value["proposalId"].lower()
            and _utc(value["expiresAt"]))


# ---------------------------------------------------------------- 답 합치기

_STATES = {
    "CREATED": ("SUCCEEDED", "SUCCESS"), "ASK": ("SUCCEEDED", "EMPTY"), "REJECTED": ("SUCCEEDED", "EMPTY"), "NO_KIND": ("SUCCEEDED", "EMPTY"), "APPLY": ("SUCCEEDED", "EMPTY"),
    "LOCKED": ("SUCCEEDED", "EMPTY"), "SEVERAL": ("SUCCEEDED", "EMPTY"), "NOT_FOUND": ("SUCCEEDED", "EMPTY"), "DENIED": ("FAILED", "DENIED"),
    "FAILED": ("FAILED", "SOURCE_UNAVAILABLE"),
}


def without_changes(gathered: dict, planned: Mapping, change: dict | None) -> tuple[dict, dict | None]:
    """변경 요구를 뺀 조회 결과와 변경의 결과입니다. 모델 변경이 아니었으면 지금의 안내로 답하게 그대로 둡니다."""
    if change is None or change["status"] == "NOT_MODEL_CHANGE":
        return gathered, None
    needs = set(planned["modelChange"]["needs"])
    kept = [need for need in gathered["requirements"] if need["id"] not in needs]
    # 뺀 요구는 다음 질문이 이 질문을 끝난 조회로 읽지 않게 대화 기록에 남깁니다.
    return gathered | {"requirements": kept}, change | {"requirements": [need for need in gathered["requirements"] if need["id"] in needs]}


def withheld(change: Mapping) -> dict:
    """변경안을 만든 뒤 볼 권한이 바뀌었을 때의 결과입니다."""
    return dict(change) | {"status": "DENIED", "proposal": None, "scopes": [], "error": None,
                           "text": f"권한을 다시 확인하지 못해 변경안을 보여 드릴 수 없습니다.\n모델에 {NOTHING_SAVED}"}


def combined(base, change: Mapping):
    """조회의 답 `base`와 변경의 결과를 한 답으로 합칩니다. 함께 물은 조회가 없으면 `base`는 None입니다."""
    from .jobs import Outcome

    status, kind = change["status"], "ANSWER" if change["proposal"] else "NO_EVIDENCE"
    added = {"proposal": change["proposal"]} if change["proposal"] else {}
    if base is None:
        job_status, result_status = ("FAILED", "FAILED") if change["error"] else _STATES[status]
        return Outcome(job_status, result_status, change["error"], added | {
            "answer": {"kind": kind, "text": change["text"], "citations": [], "sentences": []}}, assistant_text=change["text"],
            source_dependencies={"hostScopes": change["scopes"]} if change["scopes"] else {})
    text = mask_text(f"{base.assistant_text or '함께 물으신 자료는 확인하지 못했습니다.'}\n\n{change['text']}")
    answer = base.payload.get("answer") or {"citations": [], "sentences": []}
    complete = status == "CREATED" and base.job_status == "SUCCEEDED" and base.result_status in {"SUCCESS", "EMPTY"}
    scopes = _unique([*base.source_dependencies.get("hostScopes", []), *change["scopes"]])
    return replace(base, job_status="SUCCEEDED" if complete else "PARTIAL", result_status="SUCCESS" if complete else "PARTIAL", error_code=None,
                   payload=base.payload | added | {"answer": answer | {"kind": "ANSWER" if complete else "PARTIAL", "text": text}},
                   assistant_text=text, source_dependencies=base.source_dependencies | ({"hostScopes": scopes} if scopes else {}))
