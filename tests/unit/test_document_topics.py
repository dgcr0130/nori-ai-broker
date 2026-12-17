import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "document_topics.py"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("document_topics", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _folder(root: Path) -> Path:
    _write(root / "user" / "b-second.md", "머리 문장\n\n# 둘째 문서\n\n## 절\n# 다른 제목\n")
    _write(root / "user" / "a-first.md", "# 첫 문서·안내\n본문\n")
    _write(root / "admin" / "backup.md", "# 백업·복구\n")
    _write(root / "admin" / "notes.txt", "# 문서가 아님\n")
    return root


def test_topics_follow_file_name_order_and_first_heading(tmp_path: Path) -> None:
    documents = _script().documents(_folder(tmp_path))
    assert documents == {
        "document.user": {"topics": ["첫 문서·안내", "둘째 문서"]},
        "document.admin": {"topics": ["백업·복구"]},
    }
    assert list(documents) == ["document.user", "document.admin"]


def test_same_folder_gives_same_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    module = _script()
    root = _folder(tmp_path)
    module.main(["document_topics.py", str(root)])
    first = capsys.readouterr().out
    module.main(["document_topics.py", str(root)])
    assert capsys.readouterr().out == first
    assert json.loads(first) == module.documents(root)


def test_document_without_title_is_rejected(tmp_path: Path) -> None:
    root = _folder(tmp_path)
    _write(root / "admin" / "empty.md", "## 소제목만 있음\n")
    with pytest.raises(ValueError, match="empty.md"):
        _script().documents(root)


def test_missing_section_folder_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path / "user" / "a.md", "# 제목\n")
    with pytest.raises(ValueError, match="admin"):
        _script().documents(tmp_path)
