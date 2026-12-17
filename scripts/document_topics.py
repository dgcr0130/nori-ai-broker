"""등록 문서 폴더의 제목으로 등록 정보(`config/systems/<시스템>.yaml`)의 `documents` 절을 만듭니다.

`user/*.md`는 `document.user`, `admin/*.md`는 `document.admin`의 주제가 되며, 파일 이름 순서로 각 파일의
첫 `# ` 제목을 모읍니다. 출력은 같은 입력에서 항상 같습니다.

TC 등록의 원천은 `nori-ai-gateway` 저장소의 `rag-documents/nori-tc/00.rag` 폴더(커밋 `63814f8`)입니다.

사용: python scripts/document_topics.py <문서 폴더>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_SECTIONS = (("user", "document.user"), ("admin", "document.admin"))


def first_title(path: Path) -> str:
    """파일에서 처음 나오는 `# ` 제목을 반환합니다."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()
    raise ValueError(f"{path}에 '# ' 제목이 없습니다")


def documents(root: Path) -> dict[str, dict[str, list[str]]]:
    """문서 절 이름별 주제 제목 목록을 반환합니다."""
    result: dict[str, dict[str, list[str]]] = {}
    for folder, name in _SECTIONS:
        files = sorted((root / folder).glob("*.md"), key=lambda path: path.name)
        if not files:
            raise ValueError(f"{root / folder}에 문서가 없습니다")
        result[name] = {"topics": [first_title(path) for path in files]}
    return result


def main(argv: list[str]) -> None:
    if len(argv) != 2:
        raise SystemExit("사용: python scripts/document_topics.py <문서 폴더>")
    print(json.dumps(documents(Path(argv[1])), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv)
