"""앞에서 보여 준 변경안이 지금 모델에 이미 저장되어 있는지 찾습니다.

사용자가 카드를 적용해도 broker는 알지 못합니다. 앞 변경안의 내용과 TC에서 읽은 지금 모델을 견주어 압니다.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from .model_change_context import ModelContext, Row

Key = tuple[str, str | None, str | None, str]


def key_of(item: Mapping) -> Key:
    return item["node"], item["workflowName"], item["type"], item["name"]


def _loaded(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def _same(left: str | None, right: str | None) -> bool:
    """같은 값인지입니다. JSON은 띄어쓰기와 칸의 순서를 보지 않습니다."""
    left, right = (left or "").strip(), (right or "").strip()
    return left == right or left[:1] in {"{", "["} and _loaded(left) == _loaded(right)


def recorded(changes: Iterable[Mapping], context: ModelContext | None) -> list[dict]:
    """다음 말을 읽을 때 쓰도록 남기는 변경들입니다. 고치는 칸은 고치기 전 값(`was`)도 남깁니다."""
    rows = {row.key: row for row in context.rows} if context else {}
    return [{name: change[name] for name in ("op", "node", "name", "workflowName", "type", "cells")} | {
        "was": {column: rows[key_of(change)].values[column] for column in change["cells"] if column in rows[key_of(change)].values} if change["op"] == "SET" and key_of(change) in rows else {}}
        for change in changes]


@dataclass(frozen=True)
class Saved:
    """앞 변경안 가운데 지금 모델에 이미 들어 있는 것입니다."""

    context: ModelContext  # 그 변경안을 적용하기 전으로 되돌려 본 모델
    keys: frozenset[Key]  # 더하거나 고친 행
    gone: frozenset[Key]  # 지운 행


def saved_changes(context: ModelContext, before: Mapping | None) -> Saved | None:
    """`before`는 앞에서 보여 준 변경안입니다. 다른 모델의 것이거나 저장된 것이 없으면 None입니다."""
    if not before or before["model"] != context.name:
        return None
    rows, counts, keys = {row.key: row for row in context.rows}, dict(context.counts), set()
    gone = {key_of(change) for change in before["changes"] if change["op"] == "REMOVE"} - rows.keys()
    for change in reversed(before["changes"]):
        row = rows.get(key := key_of(change))
        if row is None or change["op"] == "REMOVE":
            continue
        if change["op"] == "ADD":
            del rows[key]
            keys.add(key)
            if counts.get(row.node):
                counts[row.node] -= 1
            continue
        turned = [column for column, value in change["cells"].items() if column in row.values and _same(row.values[column], value) and not _same(change["was"].get(column), value)]
        if turned:
            kept = {column: value for column, value in row.values.items() if column not in turned}
            rows[key] = replace(row, values=kept | {column: change["was"][column] for column in turned if column in change["was"]})
            keys.add(key)
    return Saved(replace(context, rows=tuple(rows.values()), counts=counts), frozenset(keys), frozenset(gone)) if keys or gone else None


def unsaved(changes: Iterable[dict], saved: Saved, context: ModelContext) -> list[dict]:
    """합친 변경에서 이미 저장된 것을 뺀 나머지입니다. 이미 더한 행은 달라지는 칸만 고칩니다."""
    rows, left = {row.key: row for row in context.rows}, []
    for change in changes:
        row = rows.get(key_of(change))
        if change["op"] == "REMOVE" or row is None or row.key not in saved.keys:
            left.append(change)
            continue
        like: Row | None = rows.get((row.node, change["like"]["workflowName"], change["like"]["type"], change["like"]["name"])) if change["like"] else None
        wanted = ({column: value for column, value in like.values.items() if like.readable(column)} if like else {}) | change["cells"]
        if cells := {column: value for column, value in wanted.items() if column not in row.values or not _same(row.values[column], value)}:
            left.append(change | {"op": "SET", "like": None, "cells": cells})
    return left
