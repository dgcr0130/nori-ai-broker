"""문서로 답하는 문항의 정답 기준표가 문서 원문과 맞는지 확인한다."""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[3]
CRITERIA = ROOT / "tests" / "answers" / "documents.tsv"
QUESTIONS = ROOT / "docs" / "tc-classification-questions"
COLUMNS = ["id", "objectKey", "section", "mustSay", "mustNotSay", "quote"]
DOCUMENT_INTENTS = {"howTo", "explain", "adminHowTo"}
NOT_IN_DOCUMENT = "NOT_IN_DOCUMENT"
EMPTY = "-"
MAX_ITEMS = 4


class Criterion(NamedTuple):
    line: int
    id: str
    object_key: str
    section: str
    must_say: str
    must_not_say: str
    quote: str

    @property
    def items(self) -> list[list[str]]:
        """꼭 말해야 할 항목마다 인정하는 표현들."""
        return [item.split(" | ") for item in self.must_say.split(" || ")]


def _cells() -> list[list[str]]:
    lines = CRITERIA.read_text(encoding="utf-8").splitlines()
    return [line.split("\t") for line in lines]


def _criteria() -> list[Criterion]:
    return [Criterion(number, *cells) for number, cells in enumerate(_cells()[1:], start=2)]


def _in_document() -> list[Criterion]:
    return [row for row in _criteria() if row.must_say != NOT_IN_DOCUMENT]


def _document_question_ids() -> set[str]:
    ids: set[str] = set()
    for path in sorted((QUESTIONS / "expected").glob("*.tsv")):
        with path.open(encoding="utf-8", newline="") as file:
            for row in csv.DictReader(file, delimiter="\t", quoting=csv.QUOTE_NONE):
                intents = {need.split("(")[0].strip() for need in row["needs"].split(" || ")}
                if row["answerKind"] == "document" or (
                    row["answerKind"] == "mixed" and intents & DOCUMENT_INTENTS
                ):
                    ids.add(row["id"])
    return ids


def _document_path(object_key: str) -> Path:
    return QUESTIONS / "reference-documents" / object_key


def _section_lines(object_key: str, title: str) -> list[str] | None:
    """절 제목 아래 본문 줄을 돌려준다. 출처 표시(rag-meta)는 본문이 아니다."""
    found: list[str] | None = None
    current: list[str] | None = None
    fence: str | None = None
    for line in _document_path(object_key).read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("```"):
            fence = line.strip()[3:] if fence is None else None
            continue
        heading = re.match(r"#+\s+(.*?)\s*$", line) if fence is None else None
        if heading:
            current = None
            if heading[1] == title:
                assert found is None, f"같은 절 제목이 둘 이상이다: {object_key} [{title}]"
                found = current = []
        elif current is not None and fence != "rag-meta":
            current.append(line.strip())
    return found


def test_every_line_has_the_agreed_columns() -> None:
    cells = _cells()
    assert cells[0] == COLUMNS
    wrong = [
        number
        for number, row in enumerate(cells, start=1)
        if len(row) != len(COLUMNS) or any(cell != cell.strip() for cell in row)
    ]
    assert wrong == []


def test_every_document_question_has_criteria() -> None:
    expected = _document_question_ids()
    written = {row.id for row in _criteria()}
    assert expected
    assert sorted(expected - written) == []
    assert sorted(written - expected) == []


def test_sections_exist_in_the_documents() -> None:
    wrong = [
        f"{row.line}: {row.object_key} [{row.section}]"
        for row in _in_document()
        if not _document_path(row.object_key).is_file()
        or _section_lines(row.object_key, row.section) is None
    ]
    assert wrong == []


def test_quotes_are_exact_lines_of_the_section() -> None:
    wrong = [
        f"{row.line}: {row.quote}"
        for row in _in_document()
        if not row.quote or row.quote not in (_section_lines(row.object_key, row.section) or [])
    ]
    assert wrong == []


def test_first_expressions_are_written_in_the_section() -> None:
    wrong = [
        f"{row.line}: {item[0]}"
        for row in _in_document()
        for item in row.items
        if item[0] not in "\n".join(_section_lines(row.object_key, row.section) or [])
    ]
    assert wrong == []


def test_items_are_short_and_few() -> None:
    counts: dict[str, int] = {}
    for row in _in_document():
        assert all(text.strip() for item in row.items for text in item), row.line
        counts[row.id] = counts.get(row.id, 0) + len(row.items)
    assert {id: count for id, count in counts.items() if count > MAX_ITEMS} == {}


def test_missing_answers_stand_alone_without_a_source() -> None:
    rows = _criteria()
    missing = [row for row in rows if row.must_say == NOT_IN_DOCUMENT]
    for row in missing:
        assert (row.object_key, row.section, row.quote) == (EMPTY, EMPTY, EMPTY), row.line
        assert sum(other.id == row.id for other in rows) == 1, row.id
