from hashlib import sha256

import pytest

from nori_ai_broker.knowledge.documents import DocumentError, validate_document
from nori_ai_broker.knowledge.search import contains_exact, identifiers, normalize
from nori_ai_broker.knowledge.source import parse_sources
from nori_ai_broker.registration import HostRegistration, ToolContract


def sample(body, *, title="설비 사용법", heading="설비 입력 범위"):
    return (
        f"# {title}\n"
        "~~~rag-meta\n유형: 사용 절차\n적용: 제품 판본 1\n확인일: 2026-12-01\n담당: 문서 담당\n~~~\n\n"
        f"## {heading}\n~~~rag-meta\n원천: repo/settings.md @ sha256={'1' * 64} ; 입력 조건\n~~~\n\n"
        f"{body}\n"
    ).encode()


def test_exact_title_parent_child_limits_and_original_lines():
    raw = sample("가" * 200 + "\n\n" + "나" * 200 + "\n\n" + "다" * 48, title="문" * 60, heading="절" * 60)
    parsed = validate_document(raw, prefix="00.rag/user/")
    parent = parsed.parents[0]
    assert parsed.revision == sha256(raw).hexdigest()
    assert (len(parsed.title), len(parent.section), len(parent.body)) == (60, 60, 450)
    assert (parent.line_from, parent.line_to) == (9, 18)
    assert [(child.line_from, child.line_to) for child in parent.children] == [(14, 14), (16, 16), (18, 18)]
    for invalid in (
        sample("가" * 201),
        sample("가" * 200 + "\n\n" + "나" * 200 + "\n\n" + "다" * 49),
        sample("본문", title="문" * 61),
        sample("본문", heading="절" * 61),
        b"\xef\xbb\xbf" + raw,
    ):
        with pytest.raises(DocumentError):
            validate_document(invalid, prefix="00.rag/user/")


@pytest.mark.parametrize("invalid", [
    b"\xff", b"\r", b"\x00", "가".encode(), b"<b>raw</b>",
    b"![img](uri)", b"> quoted", b"    code", b"---\n\nresult", b"[id]: https://example.com",
    b"## extra\n\nbody", b"~~~text\nunclosed",
    b"| k | k |\n|---|---|\n| x | y |", b"| k | v |\n|---|---|\n| x | y | ignored |",
])
def test_rejects_entire_file_with_line(invalid):
    with pytest.raises(DocumentError) as error:
        validate_document(sample("본문") + b"\n" + invalid + b"\n", prefix="00.rag/user/")
    assert error.value.line > 1


def test_serializes_gfm_and_masks_after_enforcing_lengths():
    body = (
        "일반 **설비** [표시](https://example.com) \x60T3\x60  \n계속\n\n"
        "1. 첫 항목\n3. 끝 항목\n   - 하위 항목\n\n"
        "| 설정 | 값 |\n|---|---|\n| linger.ms | a\\|b |\n\n"
        "~~~text\n설비 이름=EQP01\n~~~"
    )
    result = validate_document(sample(body), prefix="00.rag/user/")
    assert [child.body for child in result.parents[0].children] == [
        "일반 설비 표시 T3\n계속", "1. 첫 항목", "3. 끝 항목\n- 하위 항목", "설정=linger.ms | 값=a|b", "설비 [마스킹]",
    ]
    assert result.masking_changed


def test_rejects_metadata_keys_duplicates_and_overlapping_source_routes():
    original = sample("본문")
    for invalid in (
        original.replace("유형:".encode(), "권한:".encode()),
        original.replace("담당: 문서 담당".encode(), "담당: 문서 담당\n담당: 문서 담당".encode()),
        original.replace(b"repo/settings.md", b"settings.md"),
        original.replace(b"2026-12-01", b"2026-02-29"),
    ):
        with pytest.raises(DocumentError):
            validate_document(invalid, prefix="00.rag/user/")
    contract = ToolContract("document.user.v1", "permission.v1", frozenset({"AI_DOC_READ"}))
    host = HostRegistration("", "", "", "", "", 4, "", {"document.user": contract})
    area = {"bucket": "nori-tc", "prefix": "00.rag/", "tool": "document.user", "resource": "user"}
    assert parse_sources("TC", [area], host)[0].permissions == {"AI_DOC_READ"}
    with pytest.raises(ValueError):
        parse_sources("Example", [area, area | {"prefix": "00.rag/admin/"}], host)


def test_query_identifiers_match_whole_code_without_caller_targets():
    actual = identifiers("RESOURCE_BLOCKED, WO_CAR_UNLOAD_REQ, linger.ms와 EQP-001의 42")
    assert actual == ("resource_blocked", "wo_car_unload_req", "linger.ms", "eqp-001", "42")
    assert all(contains_exact(normalize(" | ".join(actual)), value) for value in actual)
    assert not contains_exact(normalize("WRAP_RESOURCE_BLOCKED_2 linger.msg"), "resource_blocked")
    assert not contains_exact(normalize("linger.msg"), "linger.ms")


@pytest.mark.parametrize(("missing_outputs", "reason", "fields"), [
    (["requested"], None, ["outputs"]),
    ([], "RESOURCE_NOT_FOUND", ["target"]),
    ([], "TIME_WINDOW_REQUIRED", ["period"]),
    ([], "DEPENDENCY_UNVERIFIED", []),
])
def test_document_requirements_keep_existing_clarification_fields(missing_outputs, reason, fields):
    from nori_ai_broker.knowledge.workflow import document_result

    item = {"id": "doc", "intent": "howTo", "outputs": [], "missingOutputs": missing_outputs}
    result = document_result({"revision": "r1"}, None, item, {"error": reason})
    assert result["error"] == reason
    assert result["clarification"] == fields and "dependsOn" not in result


def test_a_document_result_tells_which_needs_it_took_values_from():
    from nori_ai_broker.knowledge.workflow import document_result

    item = {"id": "doc", "intent": "howTo", "outputs": [], "missingOutputs": [], "dependsOn": [1], "requirements": [{"id": "a"}, {"id": "b"}, {"id": "doc"}]}
    assert document_result({"revision": "r1"}, None, item, {"error": None})["dependsOn"] == ["b"]


def test_registered_systems_cannot_overlap_source_prefixes_in_the_same_bucket(registration_files):
    import json
    from secrets import token_urlsafe

    from nori_ai_broker.registration import RegistrationRevision

    path, config = registration_files
    for system_id, entry in config["systems"].items():
        token = path.parent / f"{system_id}-document-test-token"
        token.write_text(token_urlsafe(40), encoding="utf-8")
        entry["host"] = {
            "queryUrl": "http://127.0.0.1:8001/internal/ai/v1/query",
            "accessDecisionUrl": "http://127.0.0.1:8001/internal/ai/v1/access-decisions",
            "serviceTokenFile": token.name, "credentialRef": system_id + "-document-host", "maxConcurrent": 1,
            "contractUrl": "http://127.0.0.1:8001/internal/ai/v1/contract", "contractDigest": "0" * 64,
        }
        entry["documentSources"] = [
            {"bucket": "rag-" + system_id, "prefix": "docs/", "tool": "document.user", "resource": "user"},
        ]
    path.write_text(json.dumps(config), encoding="utf-8")
    assert len(RegistrationRevision.from_file(path).systems) == 2
    first, second = config["systems"].values()
    jwks = second.pop("actorJwksFile")
    second["documentSources"][0]["bucket"] = first["documentSources"][0]["bucket"]
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError):
        RegistrationRevision.from_file(path)
    second["actorJwksFile"] = jwks
    second["documentSources"][0]["prefix"] = "docs/nested/"
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError):
        RegistrationRevision.from_file(path)
    second["documentSources"][0]["prefix"] = "separate/"
    first["documentSources"].append(first["documentSources"][0] | {"prefix": "docs/nested/"})
    path.write_text(json.dumps(config), encoding="utf-8")
    assert len(RegistrationRevision.from_file(path).systems) == 2

def _mask_also(monkeypatch, value):
    """가림 규칙은 이제 문서 지문과 요구 ID를 가리지 않으므로, 규칙에 걸린 경우를 만들어 정해진 자리의 예외를 확인합니다."""
    from nori_ai_broker import jobs
    from nori_ai_broker.wire import mask_text

    assert mask_text(value) == value
    monkeypatch.setattr(jobs, "mask_text", lambda text: mask_text(text.replace(value, "010-1234-5678")))
    assert jobs.mask_text(value) != value


def test_actual_document_sha_survives_only_in_an_authorized_source_location(monkeypatch):
    from copy import deepcopy

    from nori_ai_broker.jobs import Outcome

    revision = "46c142cfc4b20f168463052f25a89d470081e943106be71a7f5d889570c8451f"
    _mask_also(monkeypatch, revision)
    location = {"bucket": "nori-tc", "objectKey": "00.rag/user/common-faq.md", "revision": revision,
                "section": "사용 방법", "lineFrom": 9, "lineTo": 14}
    metadata = {"sourceType": "DOCUMENT", "location": location, "title": "승인된 문서"}
    dependencies = {"documents": [{"bucket": location["bucket"], "objectKey": location["objectKey"],
                                   "revision": revision, "aclRevision": 1}]}
    payload = {"answer": {"text": "문서를 확인했습니다.", "citations": [metadata]}, "evidence": [metadata]}
    stored = Outcome("SUCCEEDED", "SUCCESS", payload=payload, source_dependencies=dependencies).response()
    assert stored["payload"]["answer"]["citations"][0]["location"]["revision"] == revision
    assert stored["payload"]["evidence"][0]["location"]["revision"] == revision
    with pytest.raises(ValueError):
        Outcome("SUCCEEDED", "SUCCESS", payload=payload)
    for wrong in ({"objectKey": "00.rag/user/other.md"}, {"revision": "a" * 64}, {"section": revision}):
        changed = deepcopy(payload)
        changed["answer"]["citations"][0]["location"].update(wrong)
        with pytest.raises(ValueError):
            Outcome("SUCCEEDED", "SUCCESS", payload=changed, source_dependencies=dependencies)
    with pytest.raises(ValueError):
        Outcome("SUCCEEDED", "SUCCESS", payload=payload | {"untagged": revision}, source_dependencies=dependencies)
    with pytest.raises(ValueError):
        Outcome("SUCCEEDED", "SUCCESS", assistant_text=revision, source_dependencies=dependencies)


def test_requirement_uuid_is_exempt_only_in_the_structured_identifier_field(monkeypatch):
    from uuid import NAMESPACE_URL, uuid5

    from nori_ai_broker.jobs import Outcome

    identifier = str(uuid5(NAMESPACE_URL, "phase5-testing/238/need/0"))
    _mask_also(monkeypatch, identifier)
    entry = {"id": identifier, "intent": "howTo", "status": "SUCCESS"}
    stored = Outcome("SUCCEEDED", "SUCCESS", payload={"requirements": [entry]}).response()
    assert stored["payload"]["requirements"][0]["id"] == identifier
    for changed in (entry | {"id": identifier.upper()}, entry | {"id": "invalid"}, entry | {"intent": identifier}):
        with pytest.raises(ValueError):
            Outcome("SUCCEEDED", "SUCCESS", payload={"requirements": [changed]})
    with pytest.raises(ValueError):
        Outcome("SUCCEEDED", "SUCCESS", payload={"answer": {"text": identifier}})
