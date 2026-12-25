from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from re import compile, escape
from unicodedata import is_normalized

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

from ..wire import mask_text

MASK_VERSION = "mask-v1"
MAX_FILE_BYTES = 1_048_576
TITLE_LIMIT = 60
PARENT_LIMIT = 450
CHILD_LIMIT = 200
PARSER = MarkdownIt("commonmark").enable("table")
DOCUMENT_TYPES = {"사용 절차", "개념", "운영", "트러블슈팅", "알려진 제약", "참조", "FAQ"}
DATE = compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
SOURCE = compile(r"([^ @;]+/[^ @;]+) @ (sha256=[0-9a-f]{64}|[0-9a-f]{7,64}) ; (\S(?:.*\S)?)")
ORDERED = compile(r"[ \t]*([0-9]{1,9})[.)][ \t]+")


class DocumentError(ValueError):
    def __init__(self, line: int, reason: str):
        super().__init__(reason)
        self.line = line
        self.reason = reason


@dataclass(frozen=True)
class Child:
    line_from: int
    line_to: int
    body: str


@dataclass(frozen=True)
class Parent:
    section: str
    line_from: int
    line_to: int
    body: str
    children: tuple[Child, ...]


@dataclass(frozen=True)
class Document:
    revision: str
    title: str
    parents: tuple[Parent, ...]
    sources: tuple[str, ...]
    masking_changed: bool


def _fail(node, reason):
    raise DocumentError(node.map[0] + 1 if node.map else 1, reason)


def _inline(node, owner):
    result = []
    for child in node.children:
        if child.type in {"text", "code_inline"}:
            result.append(child.content)
        elif child.type in {"em", "strong", "link"}:
            result.append(_inline(child, owner))
        elif child.type == "softbreak":
            result.append(" ")
        elif child.type == "hardbreak":
            result.append("\n")
        else:
            _fail(owner, "지원하지 않는 인라인 문법입니다")
    return "".join(result)


def _bounded(text, maximum, node, reason):
    if not text.strip() or len(text) > maximum:
        _fail(node, reason)
    return text


def _fence(node, lines):
    # 파서는 닫지 않은 펜스도 성립시키므로 마지막 원본 줄을 확인합니다.
    start, end = node.map
    close = lines[end - 1].strip(" \t")
    if end - start < 2 or not close or close.strip(node.markup[0]) or len(close) < len(node.markup):
        _fail(node, "펜스의 마지막 표시가 필요합니다")
    return node.content.removesuffix("\n")


def _metadata(node, lines, *, head, prefix):
    if node.type != "fence" or node.info != "rag-meta":
        _fail(node, "제목 바로 뒤에 rag-meta가 필요합니다")
    metadata = {}
    for offset, line in enumerate(_fence(node, lines).split("\n"), start=node.map[0] + 2):
        key, separator, value = line.partition(": ")
        allowed = {"유형", "적용", "확인일", "담당", "관련문서"} if head else {"원천", "적용"}
        if not separator or key not in allowed or value.strip() != value or not value or (key != "원천" and key in metadata):
            raise DocumentError(offset, "rag-meta 키 또는 값을 확인해 주세요")
        if mask_text(value) != value:
            raise DocumentError(offset, "rag-meta에 보호 문자열을 쓸 수 없습니다")
        if key == "원천":
            if not SOURCE.fullmatch(value):
                raise DocumentError(offset, "원천의 경로·판본·위치를 확인해 주세요")
            metadata.setdefault(key, []).append(value)
        else:
            metadata[key] = value
    if head:
        if not {"유형", "적용", "확인일", "담당"} <= metadata.keys() or metadata["유형"] not in DOCUMENT_TYPES:
            _fail(node, "문서 유형·적용 판본·확인일·담당이 필요합니다")
        try:
            if not DATE.fullmatch(metadata["확인일"]):
                raise ValueError
            date.fromisoformat(metadata["확인일"])
        except ValueError:
            _fail(node, "확인일은 유효한 YYYY-MM-DD 날짜여야 합니다")
        reference = metadata.get("관련문서")
        if reference and (not reference.endswith(".md") or not reference.startswith((prefix, "00.rag/user/"))
                          or any(part in {"", ".", ".."} for part in reference.split("/"))):
            _fail(node, "관련문서 경로가 허용 구획과 일치하지 않습니다")
        return ()
    if "원천" not in metadata:
        _fail(node, "절의 원천이 필요합니다")
    return tuple(metadata["원천"])


def _row_cells(line):
    # GFM에서 이스케이프된 파이프는 칸 경계를 만들지 않습니다.
    cells = []
    start = 0
    slash = False
    for index, char in enumerate(line):
        if char == "|" and not slash:
            cells.append(line[start:index].strip())
            start = index + 1
        slash = char == "\\" and not slash
    cells.append(line[start:].strip())
    if not cells[0] and line.lstrip().startswith("|"):
        cells.pop(0)
    if cells and not cells[-1] and line.rstrip().endswith("|") and start == len(line.rstrip()):
        cells.pop()
    return cells


def _table(node, lines):
    header = node.children[0].children[0]
    labels = [_inline(cell.children[0], header).strip() for cell in header.children]
    if len(node.children) != 2 or len(set(labels)) != len(labels) or not all(labels):
        _fail(node, "표 머리글과 자료 행을 확인해 주세요")
    for row in node.children[1].children:
        values = [_inline(cell.children[0], row).strip() for cell in row.children]
        if len(_row_cells(lines[row.map[0]])) != len(labels) or len(values) != len(labels) or not all(values):
            _fail(row, "표의 칸 수와 빈 값을 확인해 주세요")
        yield row, " | ".join(f"{name}={value}" for name, value in zip(labels, values, strict=True))


def _body(node, lines):
    if node.type == "paragraph":
        yield node, _inline(node.children[0], node)
    elif node.type == "fence" and node.info != "rag-meta":
        yield node, _fence(node, lines)
    elif node.type in {"bullet_list", "ordered_list"}:
        for item in node.children:
            marker = "- "
            if node.type == "ordered_list":
                numbered = ORDERED.match(lines[item.map[0]])
                if numbered is None:
                    _fail(item, "원본 목록 번호를 확인할 수 없습니다")
                marker = numbered[1] + ". "
            yield item, marker + "\n".join(text for block in item.children for _, text in _body(block, lines))
    elif node.type == "table":
        yield from _table(node, lines)
    else:
        _fail(node, "지원하지 않는 본문 블록입니다")


def _heading(node):
    if node.type != "heading" or node.tag not in {"h1", "h2"}:
        _fail(node, "문서 제목과 절에는 H1 및 H2만 사용할 수 있습니다")
    title = _inline(node.children[0], node).strip()
    return _bounded(title, TITLE_LIMIT, node, "제목의 1~60자 제한을 확인해 주세요")


def validate_document(raw: bytes, *, prefix: str, max_bytes: int = MAX_FILE_BYTES) -> Document:
    if not 0 < len(raw) <= max_bytes <= MAX_FILE_BYTES:
        raise DocumentError(1, "파일 바이트 제한을 확인해 주세요")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as issue:
        raise DocumentError(raw[:issue.start].count(b"\n") + 1, "UTF-8 파일이 필요합니다") from None
    lines = text.split("\n")
    for index, line in enumerate(lines, start=1):
        if (index == 1 and line.startswith("\ufeff")) or "\r" in line or "\0" in line or not is_normalized("NFC", line):
            raise DocumentError(index, "BOM 없는 UTF-8·LF·NFC가 필요합니다")
        if prefix == "00.rag/user/" and "00.rag/admin/" in line.casefold():
            raise DocumentError(index, "사용자 구획에는 관리자 문서 경로를 저장할 수 없습니다")
    parsed = {}
    nodes = SyntaxTreeNode(PARSER.parse(text, parsed)).children
    if parsed.get("references") or parsed.get("duplicate_refs"):
        ref = next(iter(parsed.get("references", {}).values()), {})
        raise DocumentError(ref.get("map", [0])[0] + 1, "링크 참조 정의는 지원하지 않습니다")
    if not nodes or nodes[0].type != "heading" or nodes[0].tag != "h1":
        raise DocumentError(1, "첫 블록에 문서 제목 H1이 필요합니다")
    title = _heading(nodes[0])
    if len(nodes) < 2:
        _fail(nodes[0], "문서의 rag-meta와 H2가 필요합니다")
    _metadata(nodes[1], lines, head=True, prefix=prefix)
    if len(nodes) < 3:
        _fail(nodes[0], "H2 절이 필요합니다")

    parents, sources = [], []
    headings = set()
    masked_title = mask_text(title)
    changed = masked_title != title
    position = 2
    while position < len(nodes):
        heading = nodes[position]
        section = _heading(heading)
        masked_section = mask_text(section)
        if heading.tag != "h2" or masked_section in headings:
            _fail(heading, "중복되지 않은 H2가 필요합니다")
        headings.add(masked_section)
        if position + 1 == len(nodes):
            _fail(heading, "절의 rag-meta와 본문이 필요합니다")
        sources.extend(_metadata(nodes[position + 1], lines, head=False, prefix=prefix))
        position += 2
        children = []
        parent_text = []
        while position < len(nodes) and nodes[position].type != "heading":
            for node, body in _body(nodes[position], lines):
                _bounded(body, CHILD_LIMIT, node, "자식 본문의 1~200자 제한을 확인해 주세요")
                masked = mask_text(body)
                changed |= masked != body
                start, end = node.map
                # 리스트의 마지막 빈 줄은 원문 블록 범위에 포함하지 않습니다.
                while end > start + 1 and not lines[end - 1].strip():
                    end -= 1
                children.append(Child(start + 1, end, masked))
                parent_text.append(body)
            position += 1
        _bounded("\n".join(parent_text), PARENT_LIMIT, heading, "부모 본문의 1~450자 제한을 확인해 주세요")
        masked_parent = mask_text("\n".join(parent_text))
        if masked_parent != "\n".join(child.body for child in children):
            _fail(heading, "자료 경계에서 마스킹 결과가 일치하지 않습니다")
        changed |= masked_section != section
        parents.append(Parent(masked_section, heading.map[0] + 1, children[-1].line_to, masked_parent, tuple(children)))
    return Document(sha256(raw).hexdigest(), masked_title, tuple(parents), tuple(sources), changed)


def _written(names):
    """글에 적힌 문서 이름입니다. 다른 파일 이름이나 경로의 일부는 아닙니다. 뒤에 붙는 조사는 이름이 아니므로 가리지 않습니다."""
    return compile(rf"(?<![\w./\\-])({'|'.join(map(escape, names))})(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9])")


def document_titles(body, titles):
    """본문에 적힌 다른 문서의 {경로: 제목}입니다. `titles`는 볼 수 있는 문서의 {경로: 제목}입니다."""
    return {path: title for path, title in titles.items() if path in body and _written([path]).search(body) and mask_text(title) == title}


def with_document_titles(text, titles):
    """글에 적힌 문서 경로를 화면의 근거 목록에서 찾을 수 있는 제목으로 바꿉니다. 앞부분을 뗀 파일 이름은 그 이름의 문서가 하나일 때 바꿉니다."""
    names = {}
    for path, title in titles.items():
        names.setdefault(path.rpartition("/")[2], set()).add(title)
    shown = {name: next(iter(found)) for name, found in names.items() if len(found) == 1} | titles
    return compile(rf"{_written(shown).pattern}(?: 문서)?").sub(lambda match: f"「{shown[match[1]]}」 문서", text) if shown else text
