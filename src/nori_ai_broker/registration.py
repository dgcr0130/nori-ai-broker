import logging
import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit

import yaml
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, ed448, rsa

from .json_codec import canonical_json, decode_base64url, read_json
from .understanding.precedents import PrecedentCorpus, registered_corpus
from .understanding.whose import OwnOnly
from .wire import ApiProblem, _timezone, mask_text

SYSTEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PERMISSION = re.compile(r"[A-Z0-9_]{1,64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
PRIVATE_KEY_FIELDS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth", "k"})
REVISION = re.compile(r"[A-Za-z0-9_.-]{1,128}")
MAX_WORKFLOW_BYTES = 256 * 1024
HOST_TOKEN = re.compile(r"[!-~]{16,4096}")
MAX_MINUTES = 527040
MODEL_VERSION = "model.version"  # 모델 이름으로 읽은 결과에 함께 두는 그 모델의 버전
MAIN_STEP = "main"  # 이어서 하는 조회가 조사 의도 자신의 결과를 가리키는 이름
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolContract:
    input_schema: str
    output_schema: str
    required_permissions: frozenset[str]

    def digest(self, tool_id: str) -> str:
        wire = "\n".join((tool_id, self.input_schema, self.output_schema, ",".join(sorted(self.required_permissions))))
        return sha256(wire.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class HostRegistration:
    query_url: str
    access_url: str
    contract_url: str
    credential_ref: str
    token: str = field(repr=False)
    max_concurrent: int
    contract_digest: str
    tools: Mapping[str, ToolContract]

@dataclass(frozen=True)
class OutputRule:
    path: str
    kind: str
    unit: str
    cardinality: str
    selectors: frozenset[str]
    evidence: str
    description: str
    matches: tuple[str, ...]
    display_values: Mapping[str, str] = field(default_factory=dict)
    value_format: str | None = None  # 이 칸에 들어갈 수 있는 이름의 형식. 질문이 부른 다른 이름을 이 칸에서 찾지 않습니다
    value_aliases: Mapping[str | bool, tuple[str, ...]] = field(default_factory=dict)  # 질문이 값을 부르는 다른 말. "{target}"은 조회 대상을 적은 자리입니다


@dataclass(frozen=True)
class ConditionRule:
    intent: str
    matches: tuple[str, ...]
    output: str
    equals: str | int | bool


@dataclass(frozen=True)
class TextSearch:
    """주 도구와 같은 자료에서 낱말이 든 행만 찾는 도구입니다."""

    tool: str
    summary: Mapping[str, str]  # 찾은 행 전체의 건수·처음·마지막을 담는 요약 항목의 경로


@dataclass(frozen=True)
class FileRead:
    """이름이나 경로로 부른 파일을 줄 순서로 읽는 도구입니다. outputs는 역할(path·text 등)마다 읽을 필드입니다."""

    tool: str
    argument: str
    outputs: Mapping[str, OutputRule]


@dataclass(frozen=True)
class IntentRule:
    action: str
    description: str
    target_type: str | None
    period_required: bool
    fields: frozenset[str]
    operations: frozenset[str]
    matches: tuple[str, ...]
    tool: str | None
    document: str | None
    source: str
    resource_argument: str | None
    max_minutes: int
    max_offset: int
    outputs: Mapping[str, OutputRule]
    optional_document: str | None = None
    supplemental_tool: str | None = None
    conditions: tuple[ConditionRule, ...] = ()
    source_permissions: tuple[str, ...] = ()
    relation_fields: Mapping[str, str] = field(default_factory=dict)
    source_grants: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    evidence: tuple[tuple[str, ...], ...] = ()
    default_target: str | None = None  # 질문이 대상을 말하지 않았을 때 쓰는 값
    mixed_rows: bool = False  # 한 결과에 종류가 다른 행이 섞여 있어 산출물이 없는 행이 정상입니다
    default_minutes: int | None = None  # 질문이 기간을 말하지 않았을 때 기준 시각에서 거슬러 읽는 길이
    summary: Mapping[str, str] = field(default_factory=dict)  # 구간 전체의 건수·처음·마지막을 담는 요약 항목의 경로
    returns: str | None = None  # 기능 목록에서 출력 설명 대신 쓰는 글
    companions: tuple[str, ...] = ()  # 행이나 건수를 물었을 때 같은 응답의 같은 행에서 함께 읽는 산출물
    problem: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # 문제를 기록한 행을 알아보는 산출물과 그 값. 값을 적지 않으면 값이 있는 행 모두입니다
    follow_ups: tuple["FollowUp", ...] = ()  # 조사할 때 앞에서 본 값으로 이어서 하는 조회
    own_only: OwnOnly | None = None  # 로그인한 본인의 것만 읽는 조회에서 다른 사람을 알아보는 말과 안내
    by_target: Mapping[str, str] = field(default_factory=dict)  # 받지 않는 유형의 대상만 골랐을 때 대신 쓰는 의도. 분류 요청에는 넣지 않습니다
    text_search: TextSearch | None = None  # 질문이 찾을 낱말을 말했을 때 쓰는 도구. 분류 요청에는 넣지 않습니다
    file_read: FileRead | None = None  # 질문이 파일을 말했을 때 쓰는 도구. 분류 요청에는 넣지 않습니다


@dataclass(frozen=True)
class StepInput:
    """이어서 할 조회에 넣을 값의 출처입니다. `step`이 있으면 그 단계의 산출물이고, 없으면 정해 둔 값이나 조사 대상입니다."""

    value: str | None = None  # None이면 조사 대상
    step: str | None = None
    output: str | None = None
    pattern: re.Pattern[str] | None = None  # 산출물에서 쓸 부분을 묶은 정규식
    incident: bool = False  # 대표 사건의 행에서, 기록이 말하는 시작부터 보아 맨 먼저 나온 값 하나만 씁니다
    thrown: bool = False  # 예외 기록에서 처음 예외를 던진 자리를 고릅니다


@dataclass(frozen=True)
class StepWindow:
    output: str | None  # 이 시각의 앞뒤를 읽습니다. None이면 조사 기간이거나 대표 사건입니다
    before: int
    after: int
    incident: bool = False  # 대표 사건의 첫 오류 앞뒤를 읽습니다


@dataclass(frozen=True)
class FollowUp:
    id: str
    rule: IntentRule
    inputs: tuple[StepInput, ...]
    window: StepWindow | None
    limit: int
    others: str | None = None  # 이 산출물의 값이 주 조회에 없는 행만 문제로 봅니다. 같은 때 다른 서비스를 보는 단계입니다


@dataclass(frozen=True)
class ChangeColumn:
    """모델의 표에서 바꿀 수 있는 칸입니다."""

    label: str
    required: bool  # 새 행에 반드시 있어야 하는지
    values: Mapping[str, re.Pattern[str]] | None  # 정해진 값과, 그 값을 말했다고 볼 말
    unit: str | None  # 값의 시간 단위
    without: frozenset[str]  # 이 칸이 없는 통신 방식


@dataclass(frozen=True)
class ChangeKind:
    """AI로 바꿀 수 있는 모델의 표입니다."""

    label: str
    pattern: re.Pattern[str]
    hints: re.Pattern[str] | None  # 이 표를 고칠 수도 있다는 말입니다. 27B에 이 종류를 보일지에만 씁니다
    alone: re.Pattern[str] | None  # 질문에 "모델"이 없어도 이 말이 있으면 모델의 것입니다
    message: bool
    equipment: bool  # 설비에도 같은 이름의 자료가 있어 모델의 것인지 물어야 하는지
    names: re.Pattern[str] | None  # 이 표에만 쓰는 이름의 모양
    owner: str | None  # 행을 가리킬 때 함께 쓰는 이름(Flow의 업무, 레지스터의 그룹)
    types: Mapping[str, re.Pattern[str]] | None  # 행을 가리킬 때 함께 쓰는 종류와, 그 종류를 말했다고 볼 말
    columns: Mapping[str, ChangeColumn]


@dataclass(frozen=True)
class NewModelRules:
    pattern: re.Pattern[str]
    needed: re.Pattern[str]  # "새 모델이 필요해요"처럼 만들라는 말 없이 바랄 때
    about: re.Pattern[str]  # 만드는 방법이나 권한처럼, 만들어 달라는 것이 아닌 말
    branch: re.Pattern[str]
    maker: re.Pattern[str]
    comms: Mapping[str, re.Pattern[str]]  # 통신 방식과, 그 방식을 말했다고 볼 말


@dataclass(frozen=True)
class ModelChangeRules:
    """실행을 요청한 요구 가운데 모델 변경을 알아보는 말입니다. 분류 요청에는 넣지 않습니다."""

    lookups: frozenset[str]  # 도구를 불러 자료를 보여 주는 조회. 문서로 답하는 안내는 아닙니다
    reads: frozenset[str]  # 모델의 내용을 보여 주는 조회. 바꾸라는 말을 이 조회로 읽은 요구를 바로잡습니다
    context_tool: str
    propose_tool: str
    new_tool: str
    model: re.Pattern[str]
    edit: re.Pattern[str]
    wish: re.Pattern[str]  # "돌게 해 줘"처럼 바꾸는 말 없이 바랄 때. 모델과 무엇을 함께 말했을 때만 봅니다
    create: re.Pattern[str]
    order: re.Pattern[str]  # 바꾸는 말 바로 뒤에 와서 시키는 말로 만드는 끝말. "모델"이라고 하지 않았거나 조회로 읽은 요구가 정말 시킨 말인지 볼 때 씁니다
    display: re.Pattern[str]  # "표로 만들어 줘"처럼 모델이 아니라 답의 모양을 바꾸라는 말
    remove: re.Pattern[str]
    clear: re.Pattern[str]
    describe: re.Pattern[str]
    current: re.Pattern[str]
    object: re.Pattern[str]
    also: re.Pattern[str]
    reply: re.Pattern[str]
    rename: re.Pattern[str]
    equipment: re.Pattern[str]
    not_model: re.Pattern[str]
    message: re.Pattern[str]
    cancel: re.Pattern[str]
    lookup: re.Pattern[str]
    apply: re.Pattern[str]
    excepted: re.Pattern[str]
    copy: re.Pattern[str]
    skip: re.Pattern[str]  # 조건의 값 바로 뒤에 이어 말한, 그 값이면 Flow를 돌지 않게 하라는 말
    more: re.Pattern[str]  # "필드가 하나 모자라요"처럼 만들라는 말 없이 새로 더해 달라는 말
    comparisons: tuple[str, ...]  # 조건을 비교하는 방법. 같은지(equals)는 뺀 것입니다
    transforms: Mapping[str, re.Pattern[str]]  # 비교하거나 옮기기 전에 값을 다듬는 방법
    outside: str  # 모델의 내용이 아닌 것을 27B에 설명하는 말
    kinds: Mapping[str, ChangeKind]
    nodes: Mapping[str, tuple[str, ...]]  # 통신 방식마다 있는 종류
    new_model: NewModelRules
    screen: Mapping[str, re.Pattern[str]]  # AI가 하지 않지만 화면에서 할 수 있는 일. 첫 항목은 모델 삭제입니다
    elsewhere: tuple[re.Pattern[str], ...]  # 모델 변경이 아닌 다른 실행
    words: frozenset[str]  # 이름으로 보지 않는 영문 낱말

    def columns(self, node: str, comm: str) -> dict[str, ChangeColumn]:
        """이 통신 방식의 모델에서 바꿀 수 있는 칸입니다."""
        return {name: column for name, column in self.kinds[node].columns.items() if comm not in column.without}


@dataclass(frozen=True)
class CodeReviewRules:
    """소스 코드의 결함을 찾아 달라는 요청을 27B에 물어볼지 정하는 말입니다. 분류 요청에는 넣지 않습니다."""

    intent: str  # 코드를 찾고 읽는 조회
    service: str  # TC를 이루는 서비스의 대상 유형. 정식 이름과 별칭을 TC를 가리키는 말로 씁니다
    source: re.Pattern[str]
    not_source: re.Pattern[str]  # "권한 코드"처럼 소스 코드가 아닌 코드
    file: re.Pattern[str]  # 소스 파일의 이름
    name: re.Pattern[str]  # 클래스나 메서드의 이름
    not_name: re.Pattern[str]  # 붙여 쓰지만 검토할 우리 코드가 아닌 이름
    model_part: re.Pattern[str]  # 필드처럼 이름을 waferId로 붙여 쓰는 모델의 부분
    repository: re.Pattern[str]
    domain: re.Pattern[str]  # 서비스 이름이 아니지만 TC의 일을 가리키는 말
    judge: re.Pattern[str]  # 판단을 부탁한 말. 다른 조회로 온전히 읽힌 질문을 그대로 둘지 볼 때만 씁니다
    show: re.Pattern[str]  # 검토와 함께 코드도 보여 달라는 말
    fix: re.Pattern[str]  # 검토한 답에 이어 고쳐 달라는 말
    next: re.Pattern[str]  # 살핀 곳의 다음부터 이어 달라는 말
    test_file: re.Pattern[str]  # 참고 코드에서 빼는 시험 파일의 경로


@dataclass(frozen=True)
class WorkflowRegistration:
    timezone: str
    max_needs: int
    max_tools: int
    max_per_tool: int
    max_supplements: int
    max_search_rounds: int
    comparison: str
    identifier_patterns: Mapping[str, str]
    reference_patterns: Mapping[str, str]
    intents: Mapping[str, IntentRule]
    contrast_enabled: bool
    contrast_pairs: Mapping[str, tuple[dict, dict]]
    documents: Mapping[str, tuple[str, ...]]  # 문서 도구별 주제 제목. documents 절이 없으면 비어 있습니다
    aliases: Mapping[str, Mapping[str, tuple[str, ...]]]  # 대상 유형 → 정식 값 → 질문에 쓰는 표현
    precedents: PrecedentCorpus | None = field(default=None, repr=False)
    model_change: ModelChangeRules | None = field(default=None, repr=False)
    code_review: CodeReviewRules | None = field(default=None, repr=False)

    def canonical(self, target_type: str, value: str) -> str:
        return _canonical(self.aliases.get(target_type, {}), value)


def _canonical(aliases: Mapping[str, tuple[str, ...]], value: str) -> str:
    """정식 값과 대소문자만 다르면 정식 값으로 맞춥니다."""
    folded = value.casefold()
    return next((name for name in aliases if name.casefold() == folded), value)


def _keys(value, required):
    if not isinstance(value, dict) or value.keys() != set(required.split()):
        raise ValueError
    return value


def _strings(values, valid=None):
    if not isinstance(values, list) or any(
        not isinstance(item, str) or not item.strip() or len(item) > 500 for item in values
    ) or len(set(values)) != len(values) or valid and not set(values) <= valid:
        raise ValueError
    return tuple(values)


def _patterns(values):
    patterns = _strings(values)
    for pattern in patterns:
        if re.compile(pattern).match("") is not None:
            raise ValueError
    return patterns


def _limit(value, maximum, minimum=1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError
    return value


def _outputs(items, schema, tool):
    if not isinstance(items, dict) or not items:
        raise ValueError
    outputs = {}
    for output_id, output in items.items():
        if not isinstance(output, dict):
            raise ValueError
        _keys({name: value for name, value in output.items() if name not in {"displayValues", "valueFormat", "valueAliases"}},
              "path kind unit cardinality selectors evidence description matches")
        kind, evidence, path_ = output["kind"], output["evidence"], output["path"]
        selectors = _strings(output["selectors"], {"ONLY", "EARLIEST", "LATEST"})
        if (kind not in {"string", "instant", "integer", "boolean", "strings"}
                or output["cardinality"] not in {"single", "multiple"}
                or evidence not in {"row", "complete", "count", "document"}
                or evidence == "count" and (kind != "integer" or path_ is not None)
                or evidence != "count" and tool and schema.get(path_) != kind
                or {"EARLIEST", "LATEST"} & set(selectors) and (kind != "instant" or evidence != "complete")):
            raise ValueError
        _strings([output_id, output["description"], output["unit"]])
        display_values = output.get("displayValues", {})
        if (not isinstance(display_values, dict) or len(display_values) > 64 or display_values and kind != "string"
                or any(not isinstance(label, str) or not label.strip() or len(label) > 128
                       or "\n" in label or "\r" in label or mask_text(label) != label for label in display_values.values())):
            raise ValueError
        value_format = output.get("valueFormat")
        if "valueFormat" in output and (kind not in {"string", "strings"} or not _patterns([value_format])):
            raise ValueError
        outputs[output_id] = OutputRule(path_, kind, output["unit"], output["cardinality"],
                                       frozenset(selectors), evidence, output["description"], _patterns(output["matches"]),
                                       MappingProxyType(display_values), value_format,
                                       _value_aliases(output["valueAliases"], kind, display_values) if "valueAliases" in output else MappingProxyType({}))
    return MappingProxyType(outputs)


def _value_aliases(value, kind, display_values):
    known = {"true": True, "false": False} if kind == "boolean" else {name: name for name in display_values}
    if not isinstance(value, dict) or not value or not value.keys() <= known.keys():
        raise ValueError
    for expressions in value.values():
        if not _patterns([expression.replace("{target}", "x") for expression in _strings(expressions)]):
            raise ValueError
    return MappingProxyType({known[name]: tuple(expressions) for name, expressions in value.items()})


def _summary(value, schema):
    _keys(value, "count first last")
    if (any(not isinstance(path_name, str) for path_name in value.values())
            or [schema.get(value[name]) for name in ("count", "first", "last")] != ["integer", "instant", "instant"]
            or value["first"] == value["last"]):
        raise ValueError
    return MappingProxyType(value)


def _covering_tool(value, contract, host):
    """주 도구의 출력을 모두 돌려주는 다른 도구의 계약입니다."""
    found = host.tools.get(value) if isinstance(value, str) else None
    if found is None or found is contract or not set(contract.output_schema.split(",")) <= set(found.output_schema.split(",")):
        raise ValueError
    return found, dict(entry.split(":") for entry in found.output_schema.split(","))


def _text_search(value, argument, contract, host):
    _keys(value, "tool summary")
    found, schema = _covering_tool(value["tool"], contract, host)
    period = "from:instant,to:instant"
    if contract.input_schema != f"{argument}:string,{period}" or found.input_schema != f"{argument}:string,text:string,{period}":
        raise ValueError
    return TextSearch(value["tool"], _summary(value["summary"], schema))


FILE_FIELDS = {"path": "string", "repository": "string", "commit": "string", "text": "string",
               "start": "integer", "end": "integer", "total": "integer"}


def _file_read(value, contract, host):
    _keys(value, "tool fields")
    found, schema = _covering_tool(value["tool"], contract, host)
    argument = re.fullmatch(r"([A-Za-z0-9_]+):string", found.input_schema)
    fields = _keys(value["fields"], " ".join(FILE_FIELDS))
    if argument is None or any(schema.get(fields[role]) != kind for role, kind in FILE_FIELDS.items()):
        raise ValueError
    return FileRead(value["tool"], argument[1], MappingProxyType({
        role: OutputRule(fields[role], kind, kind, "multiple", frozenset(), "row", role, ()) for role, kind in FILE_FIELDS.items()}))


def _problem(value, outputs):
    if not isinstance(value, dict) or not value or any(
            name not in outputs or outputs[name].kind != "string" or outputs[name].path is None for name in value):
        raise ValueError
    return MappingProxyType({name: _strings(values) for name, values in value.items()})


def _own_only(value):
    _keys(value, "own others maybeOthers things notice")
    notice = value["notice"]
    words = [_patterns(value[name]) for name in ("own", "others", "maybeOthers", "things")]
    if (not words[0] or not words[1] or not words[3] or not isinstance(notice, str) or not notice.strip() or len(notice) > 300
            or not notice.isprintable() or mask_text(notice) != notice):
        raise ValueError
    return OwnOnly(*words, notice)


def _follow_ups(value, target, period_required, outputs, problem, host):
    """조사에서 이어서 하는 조회입니다. 단계끼리 서로의 값을 쓸 수 있으므로 모두 읽은 뒤 참조를 확인합니다."""
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError
    steps, available = [], {MAIN_STEP: outputs}
    for item in value:
        if not isinstance(item, dict):
            raise ValueError
        _keys({name: part for name, part in item.items() if name not in {"window", "problem", "summary", "others"}},
              "id tool source resourceArgument outputs description input limit")
        name, argument = item["id"], item["resourceArgument"]
        for text in (name, item["description"], item["source"], argument):
            _strings([text])
        contract = host.tools.get(item["tool"])
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", name) or name in available or contract is None:
            raise ValueError
        if contract.input_schema != f"{argument}:string" + (",from:instant,to:instant" if "window" in item else ""):
            raise ValueError
        schema = dict(entry.split(":") for entry in contract.output_schema.split(",") if ":" in entry)
        available[name] = _outputs(item["outputs"], schema, item["tool"])
        rule = IntentRule(
            "READ", item["description"], None, "window" in item, frozenset(), frozenset(), (), item["tool"], None, item["source"],
            argument, MAX_MINUTES, 0, available[name], mixed_rows=True, summary=_summary(item["summary"], schema) if "summary" in item else MappingProxyType({}),
            problem=_problem(item["problem"], available[name]) if "problem" in item else MappingProxyType({}),
        )
        steps.append(FollowUp(name, rule, _step_inputs(item["input"], target), _step_window(item["window"]) if "window" in item else None,
                              _limit(item["limit"], 3), item.get("others")))
        if "others" in item:
            _strings([item["others"]])
    # 사건은 기간을 정해 문제를 읽는 자료의 시각으로 찾습니다.
    timed = {name for name, noted in ((MAIN_STEP, problem), *((step.id, step.rule.problem) for step in steps if step.window and not step.window.incident))
             if noted and any(output.kind == "instant" for output in available[name].values())}
    for step in steps:
        if (step.window and step.window.incident and not timed or any(entry.incident and entry.step not in timed for entry in step.inputs)
                or step.others and not (step.window and step.window.incident and step.rule.problem and all(
                    step.others in found and found[step.others].kind == "string" for found in (available[step.id], outputs)))):
            raise ValueError
        for source in step.inputs:
            found = available[source.step] if source.step else {}
            if source.step and (source.step == step.id or source.output not in found or found[source.output].kind != "string"):
                raise ValueError
            if step.window and step.window.output and (step.window.output not in found or found[step.window.output].kind != "instant"):
                raise ValueError
        if step.window and step.window.output is None and not step.window.incident and not period_required:
            raise ValueError
    return tuple(steps)


def _step_inputs(value, target):
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError
    inputs = []
    for item in value:
        if item == {"value": "target"} and target is not None:
            inputs.append(StepInput())
        elif isinstance(item, dict) and item.get("value") == "const":
            constant, = _strings([_keys(item, "value const")["const"]])
            if len(constant) > 256 or not constant.isprintable():
                raise ValueError
            inputs.append(StepInput(value=constant))
        elif isinstance(item, dict):
            _keys({name: part for name, part in item.items() if name not in {"pattern", "from", "match"}}, "step output")
            _strings([item["step"]])
            _strings([item["output"]])
            pattern = None
            if "pattern" in item:
                pattern = re.compile(*_patterns([item["pattern"]]))
                if pattern.groups != 1:
                    raise ValueError
            if item.get("from", "incident") != "incident" or item.get("match", "thrown") != "thrown" or "match" in item and pattern is None:
                raise ValueError
            inputs.append(StepInput(step=item["step"], output=item["output"], pattern=pattern, incident="from" in item, thrown="match" in item))
        else:
            raise ValueError
    return tuple(inputs)


def _step_window(value):
    if not isinstance(value, dict):
        raise ValueError
    if value.get("mode") == "request":
        _keys({"beforeMinutes": 1} | value, "mode beforeMinutes")
        return StepWindow(None, _limit(value["beforeMinutes"], MAX_MINUTES) if "beforeMinutes" in value else 0, 0)
    if value.get("mode") == "incident":
        _keys(value, "mode beforeMinutes afterMinutes")
        window = StepWindow(None, _limit(value["beforeMinutes"], MAX_MINUTES, 0), _limit(value["afterMinutes"], MAX_MINUTES, 0), True)
        if not 0 < window.before + window.after <= MAX_MINUTES:
            raise ValueError
        return window
    _keys(value, "mode output beforeMinutes afterMinutes")
    _strings([value["output"]])
    window = StepWindow(value["output"], _limit(value["beforeMinutes"], MAX_MINUTES, 0), _limit(value["afterMinutes"], MAX_MINUTES, 0))
    if value["mode"] != "around" or not 0 < window.before + window.after <= MAX_MINUTES:
        raise ValueError
    return window


def _expression(value):
    """질문에서 찾는 말입니다. 여러 말을 함께 적으므로 이름 목록보다 깁니다."""
    if not isinstance(value, str) or not value.strip() or len(value) > 2_000:
        raise ValueError
    pattern = re.compile(value, re.IGNORECASE)
    if pattern.match("") is not None:
        raise ValueError
    return pattern


def _expressions(value):
    if not isinstance(value, dict) or not value:
        raise ValueError
    _strings(list(value))
    return MappingProxyType({name: _expression(pattern) for name, pattern in value.items()})


def _optional(value, read):
    return None if value is None else read(value)


def _label(value):
    return _strings([value])[0]


def _change_kind(value, comms):
    _keys(value, "label matches hints alone message equipment names owner types columns")
    if any(type(value[name]) is not bool for name in ("message", "equipment")) or not isinstance(value["columns"], dict) or not value["columns"]:
        raise ValueError
    pattern = _expression(value["matches"])
    # true는 이 종류를 부른 말이면 언제나, 글자는 그 말도 있을 때만입니다.
    alone = pattern if value["alone"] is True else None if value["alone"] is False else _expression(value["alone"])
    columns = {}
    for name, column in value["columns"].items():
        _keys(column, "label required values unit without")
        if (type(column["required"]) is not bool or column["unit"] not in {None, "ms"} or not isinstance(column["without"], list)
                or not set(column["without"]) < comms):
            raise ValueError
        columns[_label(name)] = ChangeColumn(_label(column["label"]), column["required"], _optional(column["values"], _expressions), column["unit"],
                                             frozenset(column["without"]))
    return ChangeKind(_label(value["label"]), pattern, _optional(value["hints"], _expression), alone, value["message"],
                      value["equipment"], _optional(value["names"], _expression), _optional(value["owner"], _label), _optional(value["types"], _expressions),
                      MappingProxyType(columns))


def _model_change(value, host, intents):
    """모델 변경 요청을 알아보는 말과 도구입니다."""
    words = ("model edit wish create order display remove clear describe current object also reply rename equipmentParameter notModel message cancel lookup apply except copy "
             "skip more")
    _keys(value, f"reads context propose proposeNew {words} comparisons transforms outside kinds nodes newModel screen elsewhere words")
    for name, schema in (("context", "model:string,focus:string"), ("propose", "model:string,changes:string"), ("proposeNew", "model:string,spec:string")):
        tool = value[name]
        if not isinstance(tool, str) or tool not in host.tools or host.tools[tool].input_schema != schema:
            raise ValueError
    if not set(reads := _strings(value["reads"])) <= {name for name, rule in intents.items() if rule.action == "READ"}:
        raise ValueError
    new = _keys(value["newModel"], "matches needed about branch maker comms")
    comms = _expressions(new["comms"])
    if not isinstance(value["kinds"], dict) or not value["kinds"] or not isinstance(value["nodes"], dict) or value["nodes"].keys() != comms.keys():
        raise ValueError
    kinds = {_label(node): _change_kind(kind, set(comms)) for node, kind in value["kinds"].items()}
    if any(not set(_strings(nodes)) <= kinds.keys() for nodes in value["nodes"].values()):
        raise ValueError
    return ModelChangeRules(
        frozenset(name for name, rule in intents.items() if rule.document is None), frozenset(reads), value["context"], value["propose"], value["proposeNew"], *(_expression(value[name]) for name in words.split()),
        tuple(_strings(value["comparisons"])), _expressions(value["transforms"]), _label(value["outside"]), MappingProxyType(kinds),
        MappingProxyType({comm: tuple(nodes) for comm, nodes in value["nodes"].items()}),
        NewModelRules(_expression(new["matches"]), _expression(new["needed"]), _expression(new["about"]), _expression(new["branch"]), _expression(new["maker"]), comms), _expressions(value["screen"]),
        tuple(_expression(pattern) for pattern in _strings(value["elsewhere"])), frozenset(_strings(value["words"])),
    )


def _code_review(value, intents, identifiers):
    """코드 검토 요청을 알아보는 말입니다."""
    words = "source notSource file name notName modelPart repository domain judge show fix next testFile"
    _keys(value, f"intent service {words}")
    rule = intents.get(value["intent"])
    if rule is None or rule.tool is None or rule.file_read is None or value["service"] not in identifiers:
        raise ValueError
    return CodeReviewRules(value["intent"], value["service"], *(_expression(value[name]) for name in words.split()))


def _aliases(value, reference):
    if not isinstance(value, dict) or len(value) > 64 or any(not re.fullmatch(reference, name, flags=re.I) for name in value):
        raise ValueError
    owners = {name.casefold(): name for name in value}
    if len(owners) != len(value):
        raise ValueError
    used = set()
    for name, expressions in value.items():
        if len(_strings(expressions)) > 16:
            raise ValueError
        for expression in map(str.casefold, expressions):
            # 한 표현이 두 정식 값을 가리키면 어느 대상인지 정할 수 없습니다.
            if expression in used or owners.get(expression, name) != name:
                raise ValueError
            used.add(expression)
    return MappingProxyType({name: tuple(expressions) for name, expressions in value.items()})


class _UniqueYaml(yaml.SafeLoader):
    pass


def _mapping(loader, node):
    result = {}
    for key, value in loader.construct_pairs(node, deep=True):
        if not isinstance(key, str) or key in result:
            raise ValueError
        result[key] = value
    return result


_UniqueYaml.add_constructor("tag:yaml.org,2002:map", _mapping)


def _workflow(path: Path | bytes, host: HostRegistration | None, *, owner_system: str | None = None):
    data = path.read_bytes() if isinstance(path, Path) else path
    if len(data) > MAX_WORKFLOW_BYTES:
        raise ValueError
    raw = yaml.load(data.decode("utf-8"), Loader=_UniqueYaml)
    if not isinstance(raw, dict):
        raise ValueError
    _keys({name: value for name, value in raw.items() if name not in {"documents", "precedents", "modelChange", "codeReview"}},
          "timezone limits comparison identifiers intents contrasts")
    _timezone(raw["timezone"])
    limits = _keys(raw["limits"], "needs tools perTool supplements searchRounds")
    if raw["comparison"] not in {"parallel", "serial"}:
        raise ValueError
    identifiers = raw["identifiers"]
    if not isinstance(identifiers, dict) or not identifiers:
        raise ValueError
    lexical = {}
    references = {}
    aliases = {}
    for name, identifier in identifiers.items():
        if isinstance(identifier, str):
            lexical[name] = references[name] = identifier
        elif isinstance(identifier, dict):
            _keys({key: value for key, value in identifier.items() if key != "aliases"}, "explicit reference")
            lexical[name], references[name] = identifier["explicit"], identifier["reference"]
        else:
            raise ValueError
    _patterns(list(dict.fromkeys(lexical.values())))
    _patterns(list(dict.fromkeys(references.values())))
    for name, identifier in identifiers.items():
        if isinstance(identifier, dict) and "aliases" in identifier:
            aliases[name] = _aliases(identifier["aliases"], references[name])
    intents = {}
    if not isinstance(raw["intents"], dict) or not raw["intents"] or len(raw["intents"]) > 48:
        raise ValueError
    for intent_id, item in raw["intents"].items():
        if not isinstance(item, dict):
            raise ValueError
        _keys({name: value for name, value in item.items() if name not in {
            "optionalDocument", "supplementalTool", "conditions", "sourcePermissions", "sourceGrants", "relationFields",
            "evidence", "defaultTarget", "mixedRows", "defaultMinutes", "summary", "returns", "companions", "problem", "followUps", "ownOnly",
            "byTarget", "textSearch", "fileRead",
        }},
              "action description targetType periodRequired fields operations matches tool document source resourceArgument maxMinutes maxOffset outputs")
        action, target, tool, document = item["action"], item["targetType"], item["tool"], item["document"]
        if (not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", intent_id)
                or action not in {"READ", "EXPLAIN", "HOW_TO", "INVESTIGATE"}
                or target is not None and target not in identifiers or type(item["periodRequired"]) is not bool
                or (tool is None) == (document is None)):
            raise ValueError
        contract = host.tools.get(tool or document) if host else None
        if contract is None:
            raise ValueError
        default_target, mixed_rows = item.get("defaultTarget"), item.get("mixedRows", False)
        if "defaultTarget" in item:
            if (target is None or not isinstance(default_target, str)
                    or not re.fullmatch(references[target], default_target, flags=re.I)):
                raise ValueError
            default_target = _canonical(aliases.get(target, {}), default_target)
        if type(mixed_rows) is not bool:
            raise ValueError
        default_minutes = None
        if "defaultMinutes" in item:
            if tool is None or not item["periodRequired"] or "period" not in item["fields"]:
                raise ValueError
            default_minutes = _limit(item["defaultMinutes"], _limit(item["maxMinutes"], MAX_MINUTES))
        returns = item.get("returns")
        # 기능 목록은 한 기능이 한 줄이고, 돌려주는 값은 조회 기능에만 적습니다.
        if "returns" in item and (action not in {"READ", "INVESTIGATE"} or not isinstance(returns, str)
                                  or not returns.strip() or len(returns) > 300 or not returns.isprintable()):
            raise ValueError
        optional_document = item.get("optionalDocument")
        if optional_document is not None and (tool is None or not isinstance(optional_document, str)
                or not optional_document.startswith("document.") or optional_document not in host.tools):
            raise ValueError
        supplemental = item.get("supplementalTool")
        if supplemental is not None:
            alternate = host.tools.get(supplemental)
            if (tool is None or supplemental == tool or alternate is None
                    or (alternate.input_schema, alternate.output_schema) != (contract.input_schema, contract.output_schema)):
                raise ValueError
        argument = item["resourceArgument"]
        if tool and ((argument is None and contract.input_schema != "self.v1")
                     or argument is not None and not contract.input_schema.startswith(f"{argument}:string")
                     or item["periodRequired"] and not contract.input_schema.endswith(",from:instant,to:instant")):
            raise ValueError
        schema = dict(entry.split(":") for entry in contract.output_schema.split(",") if ":" in entry)
        if "summary" in item and tool is None:
            raise ValueError
        summary = _summary(item["summary"], schema) if "summary" in item else MappingProxyType({})
        source_permissions = _strings(item.get("sourcePermissions", []))
        if len(source_permissions) > 64 or any(not PERMISSION.fullmatch(code) for code in source_permissions):
            raise ValueError
        source_grants = item.get("sourceGrants", {})
        if not isinstance(source_grants, dict) or set(source_grants) != set(source_permissions):
            raise ValueError
        grants = {}
        for code, grant in source_grants.items():
            _keys(grant, "tool resource")
            tool_id, resource = grant["tool"], grant["resource"]
            policy = host.tools.get(tool_id)
            if (not policy or policy.required_permissions != {code}
                    or not isinstance(resource, str) or not 0 < len(resource) <= 256
                    or any(ord(char) < 32 or ord(char) == 127 for char in resource)):
                raise ValueError
            grants[code] = tool_id, resource
        relation_fields = item.get("relationFields", {})
        if relation_fields or not isinstance(relation_fields, dict):
            _keys(relation_fields, "incident target observation time causeObservation")
            if (tool is None or action != "INVESTIGATE" or len(set(relation_fields.values())) != len(relation_fields)
                    or any(schema.get(path_name) != ("instant" if key == "time" else "string")
                           for key, path_name in relation_fields.items())):
                raise ValueError
        outputs = _outputs(item["outputs"], schema, tool)
        # 처음·마지막을 고를 시각이 둘 이상이면 요약의 시각이 어느 산출물의 것인지 정할 수 없습니다.
        if summary and sum(bool({"EARLIEST", "LATEST"} & output.selectors) for output in outputs.values()) > 1:
            raise ValueError
        _strings([item["description"], item["source"]])
        # 함께 읽는 칸은 조회한 행에 있는 값이어야 합니다. 건수와 문서에는 행이 없습니다.
        companions = _strings(item.get("companions", []), outputs.keys())
        if "companions" in item and (tool is None or not companions or any(outputs[name].path is None for name in companions)):
            raise ValueError
        problem, follow_ups = MappingProxyType({}), ()
        if "followUps" in item:
            if action != "INVESTIGATE" or tool is None or item["operations"]:
                raise ValueError
            problem = _problem(item["problem"], outputs) if "problem" in item else problem
            follow_ups = _follow_ups(item["followUps"], target, item["periodRequired"], outputs, problem, host)
        elif "problem" in item:
            raise ValueError
        own_only = None
        if "ownOnly" in item:
            # 대상을 받는 조회는 다른 사람의 것도 대상으로 읽을 수 있습니다.
            if action != "READ" or tool is None or target is not None:
                raise ValueError
            own_only = _own_only(item["ownOnly"])
        by_target = item.get("byTarget", {})
        if (not isinstance(by_target, dict) or "byTarget" in item and not by_target
                or any(kind not in identifiers or kind == target or not isinstance(name, str) for kind, name in by_target.items())):
            raise ValueError
        text_search = file_read = None
        if {"textSearch", "fileRead"} & item.keys():
            if action != "READ" or tool is None or target is None:
                raise ValueError
            text_search = _text_search(item["textSearch"], argument, contract, host) if "textSearch" in item else None
            file_read = _file_read(item["fileRead"], contract, host) if "fileRead" in item else None
        conditions = []
        raw_conditions = item.get("conditions", [])
        if not isinstance(raw_conditions, list) or len(raw_conditions) > 4:
            raise ValueError
        for condition in raw_conditions:
            _keys(condition, "intent matches output equals")
            _strings([condition["intent"], condition["output"]])
            pattern = _patterns(condition["matches"])
            if not pattern or type(condition["equals"]) not in {str, int, bool}:
                raise ValueError
            conditions.append(ConditionRule(condition["intent"], pattern, condition["output"], condition["equals"]))
        evidence = item.get("evidence", [])
        if not isinstance(evidence, list) or len(evidence) > 8:
            raise ValueError
        evidence = tuple(_patterns(group) for group in evidence)
        if any(not 2 <= len(group) <= 4 for group in evidence):
            raise ValueError
        intents[intent_id] = IntentRule(
            action, item["description"], target, item["periodRequired"], frozenset(_strings(item["fields"], {"target", "period"})),
            frozenset(_strings(item["operations"], {"COMPARE", "SUM", "DIFFERENCE"})),
            _patterns(item["matches"]), tool, document, item["source"], argument,
            _limit(item["maxMinutes"], MAX_MINUTES), _limit(item["maxOffset"], 10080, 0), outputs,
            optional_document, supplemental, tuple(conditions), source_permissions, MappingProxyType(relation_fields),
            MappingProxyType(grants), evidence, default_target, mixed_rows, default_minutes, summary, returns, companions,
            problem, follow_ups, own_only, MappingProxyType(dict(by_target)), text_search, file_read,
        )
    for intent in intents.values():
        for kind, name in intent.by_target.items():
            # 대신 쓸 의도는 그 유형의 대상을 받고 하는 일이 같아야 합니다.
            if name not in intents or intents[name].target_type != kind or intents[name].action != intent.action:
                raise ValueError
        for condition in intent.conditions:
            output = intents[condition.intent].outputs[condition.output]
            expected_type = {"string": str, "integer": int, "boolean": bool}.get(output.kind)
            if ("ONLY" not in output.selectors or output.cardinality != "single"
                    or type(condition.equals) is not expected_type):
                raise ValueError
    documents = _documents(raw.get("documents", {}), intents)
    contrast = _keys(raw["contrasts"], "enabled pairs")
    pairs = {}
    if type(contrast["enabled"]) is not bool:
        raise ValueError
    # 선택 예가 잘못 등록되어도 의도와 보호 범위 계약은 유지합니다.
    try:
        if not isinstance(contrast["pairs"], dict) or len(contrast["pairs"]) > 64:
            raise ValueError
        for name, pair in contrast["pairs"].items():
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError
            for example in pair:
                _keys(example, "text action intent outputs")
                text = example["text"]
                _strings([text])
                intent = intents[example["intent"]]
                if mask_text(text) != text or example["action"] != intent.action:
                    raise ValueError
                _strings(example["outputs"], intent.outputs.keys())
            if pair[0]["intent"] == pair[1]["intent"]:
                raise ValueError
            pairs[name] = tuple(pair)
    except (ValueError, KeyError, TypeError):
        pairs = {}
    precedents = registered_corpus(raw.get("precedents"), intents, owner_system)
    return WorkflowRegistration(
        raw["timezone"], _limit(limits["needs"], 4), _limit(limits["tools"], 12),
        _limit(limits["perTool"], 8), _limit(limits["supplements"], 1, 0), _limit(limits["searchRounds"], 2, 0),
        raw["comparison"], MappingProxyType(lexical), MappingProxyType(references), MappingProxyType(intents), contrast["enabled"],
        MappingProxyType(pairs), documents, MappingProxyType(aliases), precedents,
        _model_change(raw["modelChange"], host, intents) if "modelChange" in raw else None,
        _code_review(raw["codeReview"], intents, identifiers) if "codeReview" in raw else None,
    ), sha256(data).hexdigest()


def _documents(value, intents):
    # 주제는 문서 의도가 쓰는 문서마다 하나씩 등록합니다.
    used = {rule.document for rule in intents.values() if rule.document is not None}
    if not isinstance(value, dict) or value and value.keys() != used:
        raise ValueError
    documents = {}
    for name, entry in value.items():
        topics = _strings(_keys(entry, "topics")["topics"])
        if not topics:
            raise ValueError
        documents[name] = topics
    return MappingProxyType(documents)


@dataclass(frozen=True)
class SystemRegistration:
    system_id: str
    issuer: str
    token_digest: bytes = field(repr=False)
    actor_keys: Mapping[str, ec.EllipticCurvePublicKey | None] = field(repr=False)
    queue_limit: int
    admission_enabled: bool
    revision: str
    fingerprint: str
    host: HostRegistration | None = None
    workflow_file: Path | None = None
    workflow_sha256: str | None = None
    workflow_bytes: bytes | None = field(default=None, repr=False)
    document_entries: tuple[object, ...] = ()


@dataclass(frozen=True)
class RegistrationRevision:
    queue_limit: int
    systems: Mapping[str, SystemRegistration]
    invalid: frozenset[str] = frozenset()

    def restricted(self, system_ids: frozenset[str]) -> "RegistrationRevision":
        return RegistrationRevision(
            self.queue_limit,
            MappingProxyType({key: value for key, value in self.systems.items() if key in system_ids}),
            self.invalid | (self.systems.keys() - system_ids),
        )

    @classmethod
    def from_file(cls, path: Path) -> "RegistrationRevision":
        try:
            return cls._load(path)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, re.error, yaml.YAMLError, ApiProblem):
            raise ValueError("브로커 등록 또는 인입 인증 자격 파일이 잘못되었습니다") from None

    @classmethod
    def _load(cls, path: Path) -> "RegistrationRevision":
        raw = read_json(path.read_bytes())
        if not isinstance(raw, dict) or raw.keys() != {"queueLimit", "systems"}:
            raise ValueError
        queue_limit = _queue_limit(raw["queueLimit"])
        if not isinstance(raw["systems"], dict):
            raise ValueError

        from .knowledge.source import source_path

        systems = {}
        invalid = set()
        tokens = set()
        document_prefixes = {}
        for system_id, config in raw["systems"].items():
            if not SYSTEM_ID.fullmatch(system_id):
                raise ValueError
            if not isinstance(config, dict):
                LOGGER.error("system=%s reason=REGISTRATION_INVALID", system_id)
                invalid.add(system_id)
                continue
            host_config = config.get("host")
            token_path = host_config.get("serviceTokenFile") if isinstance(host_config, dict) else None
            host_token = _read_credential(path.parent, token_path, HOST_TOKEN)
            inbound_digest = _read_credential(path.parent, config.get("serviceTokenSha256File"), SHA256)
            host_digest = sha256(host_token.encode()).hexdigest() if host_token is not None else None
            digests = [digest for digest in (inbound_digest, host_digest) if digest is not None]
            if len(set(digests)) != len(digests) or tokens.intersection(digests):
                raise ValueError
            tokens.update(digests)
            entries = config.get("documentSources", [])
            for source in entries if isinstance(entries, list) else ():
                location = source_path(source)
                if location is None:
                    continue
                bucket, prefix = location
                prefixes = document_prefixes.setdefault(bucket, [])
                if any(owner != system_id and (prefix.startswith(other) or other.startswith(prefix))
                       for owner, other in prefixes):
                    raise ValueError("같은 버킷의 시스템 간 문서 원천 경로가 겹칩니다")
                prefixes.append((system_id, prefix))
            try:
                system = _system(system_id, config, path.parent, inbound_digest, host_token, host_digest)
            except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, re.error):
                LOGGER.error("system=%s reason=REGISTRATION_INVALID", system_id)
                invalid.add(system_id)
                continue
            systems[system_id] = system
        return cls(queue_limit, MappingProxyType(systems), frozenset(invalid))


def _read_credential(parent, filename, pattern):
    if not isinstance(filename, str):
        return None
    try:
        value = (parent / filename).read_text("utf-8").strip()
    except (OSError, ValueError):
        return None
    return value if pattern.fullmatch(value) else None


def _system(system_id, config, parent, digest, host_token, host_digest):
    if digest is None or config.keys() - {"host", "workflowFile", "documentSources"} != {
        "revision", "issuer", "serviceTokenSha256File", "actorJwksFile", "queueLimit", "admissionEnabled",
    }:
        raise ValueError
    revision, issuer, enabled = config["revision"], config["issuer"], config["admissionEnabled"]
    if (not isinstance(revision, str) or not REVISION.fullmatch(revision)
            or not isinstance(issuer, str) or not issuer.strip() or type(enabled) is not bool):
        raise ValueError
    jwks = read_json((parent / config["actorJwksFile"]).read_bytes())
    keys = _actor_keys(jwks)
    system_queue = _queue_limit(config["queueLimit"])
    host = _host(config["host"], host_token) if "host" in config else None
    entries = config.get("documentSources", [])
    if not isinstance(entries, list):
        raise ValueError
    sources = tuple(MappingProxyType(item) if isinstance(item, dict) else item for item in entries)
    workflow_file = parent / config["workflowFile"] if "workflowFile" in config else None
    if workflow_file is not None:
        with workflow_file.open("rb") as stream:
            workflow_bytes = stream.read(MAX_WORKFLOW_BYTES + 1)
        if len(workflow_bytes) > MAX_WORKFLOW_BYTES:
            raise ValueError
    else:
        workflow_bytes = None
    workflow_digest = sha256(workflow_bytes).hexdigest() if workflow_bytes is not None else None
    fingerprint = sha256(canonical_json({
        "issuer": issuer, "serviceTokenSha256": digest, "actorJwks": jwks,
        "queueLimit": system_queue, "admissionEnabled": enabled, "documentSources": entries,
        "workflowSha256": workflow_digest, "host": None if host is None else {
            "queryUrl": host.query_url, "accessDecisionUrl": host.access_url, "contractUrl": host.contract_url,
            "credentialRef": host.credential_ref, "serviceTokenSha256": host_digest,
            "maxConcurrent": host.max_concurrent, "contractDigest": host.contract_digest,
        },
    })).hexdigest()
    return SystemRegistration(
        system_id, issuer, bytes.fromhex(digest), MappingProxyType(keys), system_queue, enabled,
        revision, fingerprint, host, workflow_file, workflow_digest, workflow_bytes, sources,
    )


def _host(config: object, token: str | None) -> HostRegistration:
    if token is None or not isinstance(config, dict) or config.keys() != {
        "queryUrl", "accessDecisionUrl", "contractUrl", "credentialRef", "serviceTokenFile", "maxConcurrent", "contractDigest",
    }:
        raise ValueError
    credential_ref = config["credentialRef"]
    concurrent = config["maxConcurrent"]
    digest = config["contractDigest"]
    if not isinstance(credential_ref, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", credential_ref):
        raise ValueError
    if type(concurrent) is not int or not 1 <= concurrent <= 1024 or not isinstance(digest, str) or not SHA256.fullmatch(digest):
        raise ValueError
    return HostRegistration(
        _host_url(config["queryUrl"], "/internal/ai/v1/query"),
        _host_url(config["accessDecisionUrl"], "/internal/ai/v1/access-decisions"),
        _host_url(config["contractUrl"], "/internal/ai/v1/contract"),
        credential_ref, token, concurrent, digest, MappingProxyType({}),
    )


def _host_url(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.isascii() or any(c.isspace() for c in value):
        raise ValueError
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError
    if parsed.path != path or parsed.query or parsed.fragment or parsed.port == 0:
        raise ValueError
    return value


def _queue_limit(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 2_147_483_647:
        raise ValueError
    return value


def _reject_private_fields(value: object) -> None:
    if isinstance(value, dict):
        if value.keys() & PRIVATE_KEY_FIELDS:
            raise ValueError
        for item in value.values():
            _reject_private_fields(item)
    elif isinstance(value, list):
        for item in value:
            _reject_private_fields(item)


def _actor_keys(jwks: object) -> dict[str, ec.EllipticCurvePublicKey | None]:
    _reject_private_fields(jwks)
    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list) or not jwks["keys"]:
        raise ValueError
    keys = {}
    for item in jwks["keys"]:
        kid = item["kid"]
        if not isinstance(kid, str) or not kid.strip() or kid in keys:
            raise ValueError
        keys[kid] = _actor_key(item)
    return keys


def _actor_key(jwk: dict) -> ec.EllipticCurvePublicKey | None:
    kind = jwk["kty"]
    alg = jwk.get("alg")
    supported = None
    if kind == "EC":
        curve, algorithm = {
            "P-256": (ec.SECP256R1(), "ES256"),
            "P-384": (ec.SECP384R1(), "ES384"),
            "P-521": (ec.SECP521R1(), "ES512"),
        }[jwk["crv"]]
        x, y = decode_base64url(jwk["x"]), decode_base64url(jwk["y"])
        if len(x) != (curve.key_size + 7) // 8 or len(y) != len(x):
            raise ValueError
        key = ec.EllipticCurvePublicNumbers(int.from_bytes(x), int.from_bytes(y), curve).public_key()
        algorithms = {algorithm}
        if algorithm == "ES256":
            supported = key
    elif kind == "RSA":
        e, n = (int.from_bytes(decode_base64url(jwk[field])) for field in ("e", "n"))
        rsa.RSAPublicNumbers(e, n).public_key()
        algorithms = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512"}
    elif kind == "OKP":
        key_type = {"Ed25519": ed25519.Ed25519PublicKey, "Ed448": ed448.Ed448PublicKey}[jwk["crv"]]
        key_type.from_public_bytes(decode_base64url(jwk["x"]))
        algorithms = {"EdDSA", "Ed25519", "Ed448"}
    else:
        raise ValueError
    if alg is not None and alg not in algorithms:
        raise ValueError
    return supported
