import json

import pytest
from conftest import CONFIG_ROOT, HEADER_TOOLS, TC_TOOLS, workflow

from nori_ai_broker.json_codec import read_json
from nori_ai_broker.registration import HostRegistration, ToolContract, WorkflowRegistration, _workflow


def _load(raw: dict[str, object], tools: dict[str, ToolContract]) -> WorkflowRegistration:
    data = json.dumps(raw, ensure_ascii=False).encode()
    return _workflow(data, HostRegistration("", "", "", "", "", 8, "", tools))[0]


def _raw(name: str) -> dict[str, object]:
    raw = read_json((CONFIG_ROOT / f"{name}.yaml").read_bytes())
    assert isinstance(raw, dict)
    return raw


def test_tc_documents_are_read_in_registration_order() -> None:
    registration = workflow("tc")
    assert list(registration.documents) == ["document.user", "document.admin"]
    assert all(isinstance(topic, str) for topics in registration.documents.values() for topic in topics)
    assert "메트릭·대시보드·알람" in registration.documents["document.admin"]
    assert "TC 설치·기동·정지·확장" in registration.documents["document.admin"]
    used = {rule.document for rule in registration.intents.values() if rule.document is not None}
    assert set(registration.documents) == used


def test_registration_without_documents_has_empty_topics() -> None:
    assert dict(workflow("header").documents) == {}
    raw = _raw("tc")
    del raw["documents"]
    assert dict(_load(raw, TC_TOOLS).documents) == {}


@pytest.mark.parametrize("documents", [
    {"document.user": {"topics": ["안내"]}},
    {"document.user": {"topics": ["안내"]}, "document.admin": {"topics": ["점검"]}, "document.other": {"topics": ["기타"]}},
    {"document.user": {"topics": ["안내"]}, "document.adm": {"topics": ["점검"]}},
    {"document.user": {"topics": []}, "document.admin": {"topics": ["점검"]}},
    {"document.user": {"topics": ["안내", "안내"]}, "document.admin": {"topics": ["점검"]}},
    {"document.user": {"topics": ["안내"], "extra": []}, "document.admin": {"topics": ["점검"]}},
    {"document.user": ["안내"], "document.admin": {"topics": ["점검"]}},
    [],
])
def test_document_keys_must_match_intent_documents(documents: object) -> None:
    raw = _raw("tc")
    raw["documents"] = documents
    with pytest.raises(ValueError):
        _load(raw, TC_TOOLS)


def test_documents_on_registration_without_document_intents_is_rejected() -> None:
    raw = _raw("header")
    raw["documents"] = {"document.user": {"topics": ["안내"]}}
    with pytest.raises(ValueError):
        _load(raw, HEADER_TOOLS)
    raw["documents"] = {}
    assert dict(_load(raw, HEADER_TOOLS).documents) == {}


@pytest.mark.parametrize("data", [b"[]", b"null", b"\"tc\""])
def test_non_mapping_registration_is_rejected(data: bytes) -> None:
    with pytest.raises(ValueError):
        _workflow(data, HostRegistration("", "", "", "", "", 8, "", TC_TOOLS))
