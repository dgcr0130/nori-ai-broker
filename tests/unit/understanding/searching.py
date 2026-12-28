"""낱말 검색 도구와 파일 읽기 도구의 TC 등록입니다. 운영 등록 파일(tc.yaml)에서 일부를 바꿔 읽습니다."""

import json

import yaml
from conftest import CONFIG_ROOT, TC_TOOLS

from nori_ai_broker.registration import HostRegistration, WorkflowRegistration, _workflow


SUMMARY = {"count": "total.count", "first": "total.firstAt", "last": "total.lastAt"}
SEARCHES = {"serverErrors": "tc.logs.searchErrors", "serverLogs": "tc.logs.searchService", "equipmentLogs": "tc.logs.searchEquipment"}
FILE_READ = {"tool": "tc.code.read", "fields": {"path": "path", "repository": "repository", "commit": "commit", "text": "snippet",
                                                "start": "startLine", "end": "endLine", "total": "totalLines"}}


def registered(changes: dict[str, dict] | None = None, tools=TC_TOOLS) -> WorkflowRegistration:
    raw = yaml.safe_load((CONFIG_ROOT / "tc.yaml").read_bytes())
    for intent, change in (changes or {}).items():
        raw["intents"][intent] |= change
    return _read(raw, tools)


def unsearched() -> WorkflowRegistration:
    """낱말 검색과 파일 읽기, 파일을 읽는 코드 검토를 등록하지 않은 TC 등록입니다."""
    raw = yaml.safe_load((CONFIG_ROOT / "tc.yaml").read_bytes())
    for intent in raw["intents"].values():
        intent.pop("textSearch", None)
        intent.pop("fileRead", None)
    raw.pop("codeReview", None)  # 파일을 읽어야 하는 기능입니다
    return _read(raw, TC_TOOLS)


def _read(raw: dict, tools) -> WorkflowRegistration:
    return _workflow(json.dumps(raw, ensure_ascii=False).encode(), HostRegistration("", "", "", "", "", 8, "", tools))[0]
