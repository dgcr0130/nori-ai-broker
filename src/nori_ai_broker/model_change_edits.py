"""Flow의 조건·필드, MDF의 필드·본문과 쉼표 목록을 지금 값에서 하나씩 고칩니다. 고치지 않은 부분은 그대로 둡니다."""

import re
from collections.abc import Iterable, Iterator, Mapping
from copy import deepcopy

SOURCES = ("data", "metadata", "param")


def split_source(path: str) -> tuple[str | None, str]:
    """`data.lotId`처럼 앞에 붙여 말한 곳과 그 안의 경로입니다."""
    head, dot, rest = path.strip().partition(".")
    return (head.casefold(), rest) if dot and rest and head.casefold() in SOURCES else (None, path.strip())


# ---------------------------------------------------------------- 조건

def leaves(node, trail: tuple = ()) -> Iterator[tuple[tuple, dict]]:
    """(그 조건까지의 자리, 조건)입니다."""
    if not isinstance(node, dict):
        return
    group = next((key for key in ("and", "or") if key in node), None)
    if group is None:
        yield trail, node
        return
    for index, child in enumerate(node[group]):
        yield from leaves(child, (*trail, group, index))


def condition_text(leaf: Mapping) -> str:
    expected = leaf.get("expected")
    shown = f"[{', '.join(map(str, expected))}]" if isinstance(expected, list) else str(expected)
    return f"{leaf.get('from')}.{leaf.get('path')} {leaf.get('comparison')} {shown}"


def filter_text(node, show=condition_text, joined=(" and ", " or ")) -> str:
    """조건 전체를 한 줄로 적습니다. 안쪽 묶음은 괄호로 둡니다."""
    if not isinstance(node, dict):
        return ""
    group = next((key for key in ("and", "or") if key in node), None)
    if group is None:
        return show(node)
    parts = [f"({filter_text(child, show, joined)})" if isinstance(child, dict) and len(child.get("and", child.get("or", ()))) > 1 else filter_text(child, show, joined)
             for child in node[group]]
    return joined[group == "or"].join(parts)


def _parent(root, trail):
    for step in trail[:-1]:
        root = root[step]
    return root


def with_leaf(root: dict, trail: tuple, leaf: dict) -> dict:
    root = deepcopy(root)
    _parent(root, trail)[trail[-1]] = leaf
    return root


def without_leaves(root: dict, trails: Iterable[tuple]) -> dict | None:
    """조건들을 뺀 나머지입니다. 비게 된 묶음은 없애고, 남은 것이 없으면 None입니다."""
    gone = set(trails)

    def kept(node, trail):
        group = next((key for key in ("and", "or") if key in node), None)
        if group is None:
            return None if trail in gone else node
        children = [found for index, child in enumerate(node[group]) if (found := kept(child, (*trail, group, index))) is not None]
        return {group: children} if children else None

    return kept(root, ())


def with_conditions(root: dict | None, added: list[dict], among: str, joined: str) -> dict:
    """새 조건들을 더합니다. `among`은 새 조건끼리, `joined`는 지금 조건과 잇는 말(and, or)입니다."""
    if root is None:
        return {among: added}
    if joined in root and (among == joined or len(added) == 1):
        return {joined: [*root[joined], *added]}
    group = added[0] if len(added) == 1 else {among: added}
    if joined in root:
        return {joined: [*root[joined], group]}
    return {joined: [root, *(added if among == joined else [group])]}


def used_sources(indexes: Iterable, filters: Iterable) -> dict[str, dict[str, list]]:
    """지금 Flow들이 쓰는 경로마다, 어디에서 읽는지와 견주는 값들입니다."""
    used: dict[str, dict[str, list]] = {}
    for root in filters:
        for _, leaf in leaves(root):
            if isinstance(leaf.get("path"), str) and isinstance(leaf.get("from"), str):
                used.setdefault(leaf["path"], {}).setdefault(leaf["from"], []).append(leaf.get("expected"))
    for index in indexes:
        fields = index.get("fields") if isinstance(index, dict) else None
        for value in (fields.values() if isinstance(fields, dict) else ()):
            source, path = (value.get("from", "data"), value.get("path")) if isinstance(value, dict) else ("data", value)
            if isinstance(path, str):
                used.setdefault(path, {}).setdefault(source, [])
    return used


_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?")


def expected_value(text: str, comparison: str, existing: Iterable):
    """비교할 값의 자료형입니다. 크기 비교는 수로 견주고, 나머지는 같은 경로를 견주는 지금 값과 같은 자료형을 씁니다."""
    samples = [value for item in existing for value in (item if isinstance(item, list) else [item])]
    if _NUMBER.fullmatch(text) and (comparison.startswith(("greater", "less")) or samples and all(
            isinstance(value, (int, float)) and not isinstance(value, bool) for value in samples)):
        return float(text) if "." in text else int(text)
    if text.casefold() in {"true", "false"} and samples and all(isinstance(value, bool) for value in samples):
        return text.casefold() == "true"
    return text


def same_value(left, right) -> bool:
    return str(left).casefold() == str(right).casefold()


# ---------------------------------------------------------------- 필드

def field_value(source: str, path: str, transforms: list[str]):
    """Flow 필드의 값입니다. `data`에서 그대로 읽으면 경로 글자만 적습니다."""
    if source == "data" and not transforms:
        return path
    return {"from": source, "path": path} | ({"transforms": transforms} if transforms else {})


def field_source(value) -> str:
    if isinstance(value, dict):
        return f"{value.get('from')}.{value.get('path')}"
    return f"data.{value}"


# ---------------------------------------------------------------- 목록과 글

def tokens(text: str | None) -> list[str]:
    return [part.strip() for part in (text or "").split(",") if part.strip()]


def separator(*texts: str | None) -> str:
    """목록의 구분 글자입니다. 앞의 목록부터 봅니다."""
    return next((found.group() for text in texts if (found := re.search(r"\s*,\s*", text or ""))), ",")


def with_token(text: str | None, token: str, between: str) -> str:
    return f"{text}{between}{token}" if tokens(text) else token


def without_token(text: str, token: str) -> str | None:
    """이름 하나와 그 구분 글자 하나를 뺍니다."""
    name = re.escape(token)
    left = re.sub(rf"(?:^\s*{name}\s*,\s*|\s*,\s*{name}(?=\s*(?:,|$))|^\s*{name}\s*$)", "", text, count=1)
    return left if left.strip() else None


def with_text(template: str | None, added: str, after: str | None) -> str | None:
    """본문에 글을 더합니다. 어디 뒤인지 말하지 않았으면 끝입니다. `after`가 본문에 없거나 여럿이면 None입니다."""
    if not template:
        return added
    between = "\n" if "\n" in template or "\n" in added else " "
    if after is None:
        return f"{template}{between}{added}"
    if template.count(after) != 1:
        return None
    # 앞 글이 든 낱말이나 줄의 끝에 붙입니다.
    end = template.index(after) + len(after)
    stop = re.compile(r"\n|$" if between == "\n" else r"\s|$").search(template, end).start()
    return f"{template[:stop]}{between}{added}{template[stop:]}"


def without_text(template: str, removed: str) -> str | None:
    """본문에서 글 하나와 그 앞뒤의 구분 글자 하나를 뺍니다. 없거나 여럿이면 None입니다."""
    if template.count(removed) != 1:
        return None
    start = template.index(removed)
    end = start + len(removed)
    if start and template[start - 1] in "\n ":
        start -= 1
    elif end < len(template) and template[end] in "\n ":
        end += 1
    return template[:start] + template[end:]
