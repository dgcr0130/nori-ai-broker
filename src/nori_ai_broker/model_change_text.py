"""모델 변경의 답 글입니다. JSON은 사용자가 읽을 말로 풀어 적습니다."""

import json
from collections.abc import Iterable, Mapping

from .model_change_context import TEMPLATE, ModelContext, Row
from .model_change_edits import field_source, filter_text
from .model_change_words import spoken
from .registration import ModelChangeRules

SHOWN_LENGTH = 80  # 답 글에 보이는 값의 길이
READ_LENGTH = 240  # 조건과 필드처럼 풀어 적은 글의 길이
CARD = "전체는 아래 카드에서 확인"
_SIGNS = {"equals": "=", "not_equals": "≠", "greater_than": ">", "greater_than_or_equal": "≥", "less_than": "<", "less_than_or_equal": "≤"}


def shown(value: str | None, length: int) -> str:
    if value is None or not str(value).strip():
        return "빈 값"
    value = " ".join(str(value).split())
    return value if len(value) <= length else f"{value[:length]}… ({CARD})"


def _condition(leaf: Mapping) -> str:
    expected, comparison = leaf.get("expected"), leaf.get("comparison")
    values = ", ".join(map(str, expected)) if isinstance(expected, list) else str(expected)
    path = f"{leaf.get('from')}.{leaf.get('path')}"
    if transforms := leaf.get("transforms"):
        path += f"({', '.join(name if isinstance(name, str) else str(name.get('name')) for name in transforms)} 적용)"
    if comparison == "in":
        return f"{path} = {values} 가운데 하나"
    return f"{path}에 {values} 포함" if comparison == "contains" else f"{path} {_SIGNS.get(comparison, comparison)} {values}"


def _field(name: str, value) -> str:
    via = f" ({', '.join(name if isinstance(name, str) else str(name.get('name')) for name in value['transforms'])} 적용)" if isinstance(value, dict) and value.get("transforms") else ""
    return f"{name} ← {field_source(value)}{via}"


def _mdf_field(field: Mapping) -> str:
    return f"{field['name']} ← {field['var']}({'필수' if field['required'] else '선택'})"


def _loaded(text):
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def cell_text(column: str, value: str | None) -> str:
    """칸 하나의 값입니다."""
    held = _loaded(value) if column in {"workflowFilter", "actionDataIndex", "dcopItems", "fields"} else None
    if held is None:
        return {"true": "켬", "false": "끔"}.get(value, shown(value, SHOWN_LENGTH)) if column == "enabled" else shown(value, SHOWN_LENGTH)
    if column == "workflowFilter":
        return shown(filter_text(held, _condition, (" 그리고 ", " 또는 ")), READ_LENGTH)
    if column == "actionDataIndex":
        fields = [_field(name, source) for name, source in (held.get("fields") or {}).items()]
        return shown(", ".join(([f"MDF 메시지 {held[TEMPLATE]}"] if held.get(TEMPLATE) else []) + fields), READ_LENGTH)
    return shown(", ".join(held if column == "dcopItems" else map(_mdf_field, held)), READ_LENGTH)


def _entries(before: str | None, after: str | None, column: str) -> list[str] | None:
    """목록 칸에서 달라진 것만 적은 글입니다. 목록이 아니면 None입니다."""
    old, new = _loaded(before), _loaded(after)
    if column == "actionDataIndex":
        old, new = old or {}, new or {}
        lines = [] if old.get(TEMPLATE) == new.get(TEMPLATE) else [f"MDF 메시지 {old.get(TEMPLATE) or '빈 값'} → {new.get(TEMPLATE) or '빈 값'}"]
        left, right = old.get("fields") or {}, new.get("fields") or {}
        lines += [f"필드 {name} 빼기 ({field_source(value)})" for name, value in left.items() if name not in right]
        lines += [f"필드 {_field(name, value)} 추가" for name, value in right.items() if name not in left]
        return lines + [f"필드 {_field(name, left[name])} → {_field(name, value).split(' ← ', 1)[1]}" for name, value in right.items() if name in left and left[name] != value]
    if column == "fields":
        left, right = ({field["name"]: field for field in held or []} for held in (old, new))
        lines = [f"필드 {name} 빼기" for name in left if name not in right] + [f"필드 {_mdf_field(field)} 추가" for name, field in right.items() if name not in left]
        return lines + [f"필드 {_mdf_field(left[name])} → {_mdf_field(field).split(' ← ', 1)[1]}" for name, field in right.items() if name in left and left[name] != field]
    if column == "dcopItems":
        return [f"DCOP {name} 연결 해제" for name in old or [] if name not in (new or [])] + [f"DCOP {name} 연결" for name in new or [] if name not in (old or [])]
    return None


def change_line(item: Mapping, context: ModelContext, rules: ModelChangeRules) -> str:
    """변경 하나를 사용자에게 보이는 글입니다."""
    kind = rules.kinds[item["node"]]
    columns = rules.columns(item["node"], context.comm)
    key = (item["node"], item["workflowName"], item["type"], item["name"])
    row: Row | None = next((row for row in context.rows if row.key == key), None)
    head = f"- {kind.label} {f'{item['type']} ' if item['type'] else ''}{item['name']}" + (f" ({kind.owner} {item['workflowName']})" if item["workflowName"] else "")
    if item["op"] == "REMOVE":
        held = [f"{columns[column].label} {cell_text(column, value)}" for column, value in row.values.items() if value] if row else []
        return f"{head} 삭제" + (f"\n  - 지금 값: {' / '.join(held)}" if held else "")
    if item["op"] == "ADD":
        cells = [f"{columns[column].label} {cell_text(column, value)}" for column, value in item["cells"].items()]
        like = item["like"]
        lines = [f"{like['name']}{f' ({kind.owner} {like['workflowName']})' if like['workflowName'] else ''}의 내용을 본뜸"] if like else []
        return f"{head} 추가" + "".join(f"\n  - {line}" for line in lines + cells)
    lines = []
    for column, value in item["cells"].items():
        before = row.values.get(column) if row else None
        entries = _entries(before, value, column)
        if entries:
            lines += entries[:10] + ([f"그 밖에 {len(entries) - 10}개 ({CARD})"] if len(entries) > 10 else [])
        else:
            lines.append(f"{columns[column].label}: " + (f"{cell_text(column, before)} → " if row and column in row.values else "") + cell_text(column, value))
    return f"{head} 수정" + "".join(f"\n  - {line}" for line in lines)


def flow_lines(changes: Iterable[Mapping], context: ModelContext, rules: ModelChangeRules, warnings: Iterable[str]) -> list[str]:
    """더하는 메시지를 처리할 Flow가 없으면 알립니다. TC가 이미 경고한 메시지는 되풀이하지 않습니다."""
    if "workflow" not in context.nodes:
        return []
    handled = context.flows | {item["name"] for item in changes if item["node"] == "workflow" and item["op"] == "ADD"}
    names = [item["name"] for item in changes if item["op"] == "ADD" and rules.kinds[item["node"]].message and item["name"] not in handled]
    told = [name for name in names if any("Flow" in line and spoken(name, line) for line in warnings)]
    if not names:
        return []
    missing = "·".join(name for name in names if name not in told)
    return [(f"{missing} 메시지를 처리하는 Flow가 없습니다. " if missing else "") + "처리할 Flow도 추가해 달라고 요청할 수 있습니다."]
