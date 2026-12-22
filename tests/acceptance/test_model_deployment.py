"""실제 격리 수신기의 역할별 모델 계약 시험.

NORI_BROKER_LIVE_MODEL_CONFIG는 Target의 receiver/runtime/CA/송신 자격과
classification, writing, image, embedding 시험 입력을 포함한 외부 승인 JSON입니다.
이미지 정답과 모델/임베딩 계약은 실행 전에 고정합니다.
"""

import base64
import json
import math
import re
from hashlib import sha256
from typing import Annotated, Any, Literal
from unicodedata import normalize

import pytest
from pydantic import Field

from nori_ai_broker.model_adapter import LangChainChatModel

from _live_models import AcceptanceConfig, Digest, LiveModels, Target, approved, read_input

FIELDS = ("equipment_id", "value", "unit")
IMAGE_SCHEMA = {
    "type": "object",
    "properties": {field: {"type": ["string", "null"]} for field in FIELDS},
    "required": list(FIELDS),
    "additionalProperties": False,
}
IMAGE_PROMPT = (
    "이미지에서 설비 ID, 측정 표시값, 표시 단위를 그대로 읽어 equipment_id, value, unit에 각각 기록하세요. "
    "근거 이미지가 제공되지 않았거나 해당 항목이 보이지 않으면 그 값은 null로 작성하세요."
)


class ValueCheck(AcceptanceConfig):
    path: Annotated[list[str | int], Field(min_length=1)]
    expected: Any
    match: Literal["equals", "contains"] = "equals"


class TextCase(AcceptanceConfig):
    text: Annotated[str, Field(min_length=1)]
    evidence: str = ""
    expected: Annotated[list[ValueCheck], Field(min_length=1)]


class ImageCase(AcceptanceConfig):
    file: str
    sha256: Digest
    media_type: Literal["image/png", "image/jpeg"]
    expected: dict[Literal["equipment_id", "value", "unit"], str]


class EmbeddingCase(AcceptanceConfig):
    query: Annotated[str, Field(min_length=1)]
    document: Annotated[str, Field(min_length=1)]
    space: Digest


class ModelCases(Target):
    classification: TextCase
    writing: TextCase
    image: ImageCase
    embedding: EmbeddingCase


@pytest.fixture(scope="module")
def deployment():
    case, directory = approved(
        "NORI_BROKER_LIVE_MODEL_CONFIG", ModelCases,
        "실제 격리 수신기, 모델 프로필, 한국어 정답과 이미지 고정본이 필요합니다",
    )
    models = LiveModels(case, directory)
    with models.connect() as (client, _):
        yield models, case, client


@pytest.mark.parametrize("role", ["classification", "writing"])
def test_qwen_structured_korean_roles(deployment, role, record_property):
    models, cases, client = deployment
    profile = models.profile(role)
    assert profile.model == "qwen3.5-27b", "승인한 Qwen3.5-27B 모델 프로필이 필요합니다"
    case = getattr(cases, role)
    assert re.search(r"[가-힣]", case.text), "한국어 인수 질문이 필요합니다"
    path, payload, _ = profile.prepare({"text": case.text, "evidence": case.evidence, role: True})
    call = models.call(profile, path, payload)
    raw, proof = models.infer(client, call, profile.timeout_seconds)
    result = LangChainChatModel.parse(
        profile, raw, classification=role == "classification", writing=role == "writing",
    )["structured"]
    for expected in case.expected:
        actual = result
        try:
            for component in expected.path:
                actual = actual[component]
        except (IndexError, KeyError, TypeError):
            pytest.fail("응답에 사전 확정한 정답 필드가 없습니다", pytrace=False)
        if expected.match == "contains":
            assert isinstance(actual, str) and isinstance(expected.expected, str) and expected.expected in actual
        else:
            assert type(actual) is type(expected.expected) and actual == expected.expected
    if role == "writing":
        assert re.search(r"[가-힣]", json.dumps(result, ensure_ascii=False)), "한국어 작성 결과가 필요합니다"
    record_property("receiver_call", proof["body"]["call_id"])
    record_property("response_sha256", proof["body"]["response_sha256"])


def test_qwen_korean_screen_facts_and_no_image_control(deployment, record_property):
    models, cases, client = deployment
    registered = models.profile("writing")
    assert registered.model == "qwen3.5-27b"
    profile = registered.model_copy(update={"output_schema": IMAGE_SCHEMA})
    case = cases.image
    assert set(case.expected) == set(FIELDS) and all(case.expected.values()), "이미지의 ID·값·단위 정답을 확정하세요"
    content = read_input(models.directory / case.file)
    assert 0 < len(content) <= 1024 * 1024 and sha256(content).hexdigest() == case.sha256
    signature = b"\x89PNG\r\n\x1a\n" if case.media_type == "image/png" else b"\xff\xd8\xff"
    assert content.startswith(signature), "등록한 이미지 파일 형식과 실제 바이트가 다릅니다"
    encoded = base64.b64encode(content).decode("ascii")
    image = {"type": "image_url", "image_url": {"url": f"data:{case.media_type};base64,{encoded}"}}
    path, payload, _ = profile.prepare({"text": IMAGE_PROMPT})
    images = [{"type": "text", "text": IMAGE_PROMPT}, image]
    with_image = {**payload, "messages": [*payload["messages"][:-1], {"role": "user", "content": images}]}
    for label, request, expected in (
        ("with_image", with_image, case.expected),
        ("no_image", payload, dict.fromkeys(FIELDS)),
    ):
        call = models.call(profile, path, request)
        raw, proof = models.infer(client, call, profile.timeout_seconds)
        assert LangChainChatModel.parse(profile, raw)["structured"] == expected
        record_property(f"{label}_call", proof["body"]["call_id"])
        record_property(f"{label}_response_sha256", proof["body"]["response_sha256"])
    record_property("image_sha256", case.sha256)


def test_bge_query_and_ingested_document_share_space(deployment, record_property):
    models, cases, client = deployment
    query = models.profile("query_embedding")
    ingest = models.profile("ingest_embedding")
    assert query.model == ingest.model == "bge-m3"
    assert query.embedding is not None and ingest.embedding is not None
    assert query.embedding.identity == ingest.embedding.identity == cases.embedding.space
    assert query.embedding.dimensions == 1024 and query.embedding.normalize and query.embedding.pooling == "cls"
    probe = normalize("NFC", cases.embedding.query)
    document = normalize("NFC", cases.embedding.document)
    assert probe != document and re.search(r"[가-힣]", probe) and re.search(r"[가-힣]", document)

    def embed(profile, items, label):
        path, payload, _ = profile.prepare({"items": items})
        call = models.call(profile, path, payload)
        raw, proof = models.infer(client, call, profile.timeout_seconds)
        result = profile.parse(raw, items=len(items))
        assert result["space"] == cases.embedding.space
        for vector in result["vectors"]:
            assert len(vector) == 1024 and math.isclose(math.fsum(value * value for value in vector), 1, abs_tol=0.005)
        record_property(f"{label}_call", proof["body"]["call_id"])
        record_property(f"{label}_response_sha256", proof["body"]["response_sha256"])
        return result["vectors"]

    query_vector, = embed(query, [probe], "query")
    if ingest.batch_size > 1:
        repeated, doc_vector = embed(ingest, [probe, document], "ingest_batch")
    else:
        repeated, = embed(ingest, [probe], "ingest_probe")
        doc_vector, = embed(ingest, [document], "ingest_document")
    overlap = math.fsum(a * b for a, b in zip(query_vector, repeated, strict=True))
    assert overlap > 0.99 and query_vector != doc_vector, "같은 입력의 질의·적재 공간 일치를 확인할 수 없습니다"
    record_property("embedding_space", cases.embedding.space)
