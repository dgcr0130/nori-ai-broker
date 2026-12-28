"""`tc.model.changeContext`가 돌려준 지금 모델입니다. 행의 칸 이름과 값은 변경안에 적는 모양 그대로입니다."""

import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from .model_change_words import SECRET_VALUES, bare, ranged
from .registration import ModelChangeRules

TEMPLATE = "mdfTemplateName"  # Flow의 actionDataIndex 안에 있는 칸입니다
_GROUPS = {"flow": "workflow", "dcop": "dcop-itemes", "mdf": "mdf", "plcGroup": "plc-group", "plcRegister": "plc-register"}
_NAMED = {"flow": ("messageName", "workflowName"), "plcRegister": ("name", "groupName")}
_VALUE = {"model-parameter": "value", "reportides": "variableId", "eventides": "reportId"}


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass(frozen=True)
class Row:
    node: str
    name: str
    values: Mapping[str, str | None]  # 읽지 못한 칸은 없습니다
    owner: str | None = None
    type: str | None = None
    scopes: tuple[dict, ...] = field(default=(), repr=False)

    @property
    def key(self) -> tuple[str, str | None, str | None, str]:
        return self.node, self.owner, self.type, self.name

    def readable(self, column: str) -> bool:
        """고쳐 쓸 수 있게 모두 읽은 칸인지입니다."""
        return column in self.values and not any(secret in (self.values[column] or "") for secret in SECRET_VALUES)

    def json(self, column: str):
        """JSON 칸의 내용입니다. 비었거나 읽지 못했으면 None입니다."""
        text = self.values.get(column)
        try:
            return json.loads(text) if text else None
        except ValueError:
            return None

    @property
    def template(self) -> str | None:
        index = self.json("actionDataIndex")
        return index.get(TEMPLATE) if isinstance(index, dict) else None


@dataclass(frozen=True)
class ModelContext:
    name: str
    comm: str
    nodes: tuple[str, ...]  # 이 모델에 있는 종류
    rows: tuple[Row, ...] = ()  # 요청이 부른 이름과 가까운 순서
    state: str | None = None
    owner: str | None = None
    parent: str | None = None
    matched_by: str | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    complete: bool = True
    scopes: tuple[dict, ...] = field(default=(), repr=False)

    def of(self, node: str) -> list[Row]:
        return [row for row in self.rows if row.node == node]

    def whole(self, node: str) -> bool:
        """이 종류의 행을 모두 읽었는지입니다."""
        return self.complete or self.counts.get(node) == len(self.of(node))

    def joined(self, other: "ModelContext") -> "ModelContext":
        """같은 모델을 다시 읽어 얻은 행을 더한 것입니다."""
        keys = {row.key for row in self.rows}
        return replace(self, rows=type(self.rows)([*self.rows, *(row for row in other.rows if row.key not in keys)]))

    @property
    def flows(self) -> frozenset[str]:
        return frozenset(row.name for row in self.of("workflow"))


def unread_names(context: ModelContext, text: str) -> list[str]:
    """요청이 다르게 불러서 TC가 함께 보내지 않은, 행을 다 읽지 못한 모델의 이름입니다.

    "sv 047 limit"은 이어 붙이고, "A_01부터 A_09까지"는 사이의 이름을 모두 부르며, "40번 구간"은 읽어 온 `SV_001_LIMIT` 같은 이름에서 번호만 바꿉니다.
    """
    names = {row.name for row in context.rows if not context.whole(row.node)}
    if not names:
        return []
    spaced = [re.sub(r"[ \-]+", "_", found) for found in re.findall(r"(?<![A-Za-z0-9_])[A-Za-z]+(?:[ \-]+[A-Za-z0-9]+)+(?![A-Za-z0-9_])", text) if re.search(r"\d", found)]
    between = [name for found in ranged(text, ())[1] for name in found]
    shapes = Counter((found[1], len(found[2]), found[3]) for name in names if (found := re.fullmatch(r"(\D*[A-Za-z]\D*)(\d+)(\D*)", name)))
    numbered = [f"{head}{int(number):0{width}}{tail}" for number in dict.fromkeys(re.findall(r"(?<![A-Za-z0-9_.])(\d+)\s*번(?!\s*째)", text))
                if not any(int(number) in map(int, re.findall(r"\d+", row.name)) for row in context.rows)
                for (head, width, tail), count in shapes.most_common(3) if count > 1]
    held = {bare(row.name) for row in context.rows}
    return [name for name in dict.fromkeys((*spaced, *between, *numbered)) if bare(name) not in held]


def _text(value) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return compact(value) if value else None
    return str(value)


def _row(group: str, values: Mapping, comm: str, rules: ModelChangeRules, whole: bool, scopes) -> Row | None:
    node = values.get("node") if group == "row" else _GROUPS[group]
    name_field, owner_field = _NAMED.get(group, ("name", None))
    name, owner = values.get(name_field), values.get(owner_field) if owner_field else None
    if node not in rules.nodes[comm] or not isinstance(name, str) or owner_field and not isinstance(owner, str):
        return None
    held = {}
    for column in rules.columns(node, comm):
        source = _VALUE.get(node) if group == "row" and column == _VALUE.get(node) else column
        source = "value" if group == "row" and column == _VALUE.get(node) else source
        # 원천은 빈 칸을 빼고 줍니다. 빠진 것이 있는 결과에서는 없는 칸이 빈 값이 아니라 모르는 값입니다.
        if column != TEMPLATE and (whole or source in values):
            held[column] = _text(values.get(source))
    return Row(node, name, held, owner, values.get("type") if rules.kinds[node].types else None, scopes)


def read_context(result: Mapping, rules: ModelChangeRules) -> ModelContext | None:
    """모델을 알 수 없으면 None입니다."""
    protected: dict[str, list[dict]] = {}
    for scope in result["scopes"]:
        protected.setdefault(scope["rowId"], []).append(scope)
    # 행을 덜 준 것 말고 다른 이유로도 빠진 것이 있는 결과인지입니다.
    whole = result["status"] == "SUCCESS" or bool(result["missingFields"]) and set(result["missingFields"]) <= {"itemLimit", "truncatedItems"}
    model = next((item["values"]["model"] for item in result["items"] if "model" in item["values"]), None)
    if model is None or not isinstance(model.get("name"), str) or model.get("commInterface") not in rules.nodes:
        return None
    nodes, counts, rows, scopes = [], {}, [], []
    for item in result["items"]:
        values, held = item["values"], tuple(protected.get(item["ref"], ()))
        if "model" in values:
            scopes += held
        elif "count" in values and values["count"].get("node") in rules.kinds:
            nodes.append(values["count"]["node"])
            counts[values["count"]["node"]] = values["count"].get("rows")
            scopes += held
        else:
            group = next((name for name in ("row", *_GROUPS) if name in values), None)
            row = _row(group, values[group], model["commInterface"], rules, whole, held) if group else None
            if row is not None:
                rows.append(row)
    return ModelContext(model["name"], model["commInterface"], tuple(nodes), tuple(rows), model.get("editState"), model.get("editOwner"), model.get("parent"),
                        model.get("matchedBy"), counts, result["status"] == "SUCCESS", tuple(scopes))


def empty_context(name: str, comm: str, rules: ModelChangeRules) -> ModelContext:
    """본뜨지 않고 새로 만드는 모델입니다."""
    return ModelContext(name, comm, rules.nodes[comm], state="NONE")
