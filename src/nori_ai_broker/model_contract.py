import re
from datetime import UTC, datetime
from hashlib import sha256
from math import isfinite
from typing import Annotated, Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from .json_codec import canonical_json as canonical, decode_base64url, read_json

ROLES = ("classification", "writing", "query_embedding", "ingest_embedding", "preparation")
USER_ROLES = ROLES[:3]
Role = Literal["classification", "writing", "query_embedding", "ingest_embedding", "preparation"]
Name = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")]
Bound = Annotated[int, Field(ge=1, le=100_000)]
SlotCount = Annotated[int, Field(ge=0, le=100_000)]
TEXT_LIMIT = 256 * 1024
RESPONSE_LIMIT = 2 * 1024 * 1024


class ModelInputError(ValueError):
    pass


class ModelResponseError(ValueError):
    pass


class StructuredResponseError(ValueError):
    def __init__(self, structured=None):
        super().__init__("구조화 분류 응답 계약을 충족하지 않습니다")
        self.structured = structured


class Configuration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def fingerprint(value: object) -> str:
    return sha256(canonical(value)).hexdigest()


def https_base(value: str) -> str:
    url = urlsplit(value)
    if (
        any(char.isspace() for char in value)
        or url.scheme != "https" or not url.hostname or url.username or url.password
        or url.query or url.fragment or not url.port or url.path.rstrip("/") != url.path
        or any(part in {".", ".."} for part in url.path.split("/"))
    ):
        raise ValueError("등록 URL은 명시 포트가 있는 HTTPS 주소여야 합니다")
    return value


class Group(Configuration):
    physical_identity: Name
    limit: Bound
    batch_turn: Bound
    control_url: str
    controller_key: str
    control_credential: Name

    @field_validator("control_url")
    @classmethod
    def validate_url(cls, value):
        return https_base(value)

    @field_validator("controller_key")
    @classmethod
    def validate_key(cls, value):
        Ed25519PublicKey.from_public_bytes(decode_base64url(value))
        return value

    def authority(self) -> dict:
        return self.model_dump(exclude={"limit", "batch_turn"})


class ModelPool(Configuration):
    group: Name
    server_identity: Name
    limit: Bound


class Endpoint(Configuration):
    url: str
    pool: Name
    limit: Bound
    credential: Name

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        return https_base(value)


class EmbeddingSpace(Configuration):
    weights: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    tokenizer: Name
    pooling: Literal["cls", "mean", "last"]
    normalize: bool
    preprocessing: Name
    dimensions: Annotated[int, Field(ge=1, le=4096)]

    @property
    def identity(self) -> str:
        return fingerprint(self.model_dump())


class ModelProfile(Configuration):
    transport: Literal["vllm-openai"]
    role: Role
    model: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    endpoint: Name
    quality: Name
    timeout_seconds: Annotated[int, Field(ge=1, le=180)]
    tokenizer: Name
    input_tokens: Bound
    output_tokens: Bound
    evidence_tokens: SlotCount
    context_tokens: Bound
    template: Name
    template_token_overhead: SlotCount
    prompt: Annotated[str, StringConstraints(max_length=16000)] = ""
    output_schema: dict | None = None
    thinking: bool = False
    reasoning_tokens: SlotCount = 0
    embedding: EmbeddingSpace | None = None
    batch_size: Annotated[int, Field(ge=1, le=256)] = 1

    @model_validator(mode="after")
    def validate_role(self):
        if self.input_tokens + self.output_tokens > self.context_tokens:
            raise ValueError("입출력 토큰의 합은 문맥 한도 이하여야 합니다")
        if self.evidence_tokens > self.input_tokens or self.template_token_overhead >= self.input_tokens:
            raise ValueError("입력 토큰 한도를 확인해 주세요")
        if self.embedding is not None:
            if (
                self.role not in {"query_embedding", "ingest_embedding", "preparation"}
                or self.prompt or self.output_schema is not None or self.thinking or self.reasoning_tokens
                or self.embedding.tokenizer != self.tokenizer
                or (self.role == "query_embedding" and self.batch_size != 1)
            ):
                raise ValueError("임베딩 역할의 공간·토큰 계약을 확인해 주세요")
        else:
            if self.role in {"query_embedding", "ingest_embedding"} or not self.prompt or not self.output_schema:
                raise ValueError("생성 모델의 프롬프트와 결과 스키마가 필요합니다")
            if self.thinking != (0 < self.reasoning_tokens < self.output_tokens):
                raise ValueError("사고 모드와 토큰 한도를 확인해 주세요")
            if self.batch_size != 1 or len(canonical(self.output_schema)) > 16000:
                raise ValueError("생성 호출의 스키마 및 배치 크기를 확인해 주세요")
            if self.output_schema.get("type") != "object":
                raise ValueError("구조화 응답의 최상위 타입은 객체여야 합니다")
            _local_schema(self.output_schema)
            try:
                Draft202012Validator.check_schema(self.output_schema)
            except SchemaError:
                raise ValueError("결과 JSON 스키마를 확인해 주세요") from None
        return self

    def prepare(self, data: dict) -> tuple[str, dict, int]:
        # 등록 증거가 확인한 UTF-8 바이트 상한과 템플릿 특수 토큰 최대치를 적용합니다.
        if self.embedding:
            items = data.get("items")
            if (
                set(data) != {"items"} or not isinstance(items, list)
                or not 1 <= len(items) <= self.batch_size
                or any(not isinstance(item, str) or not item.strip() for item in items)
            ):
                raise ModelInputError("임베딩 입력 배치를 확인해 주세요")
            bounds = [len(item.encode("utf-8")) + self.template_token_overhead for item in items]
            if max(bounds) > self.input_tokens or sum(bounds) > TEXT_LIMIT:
                raise ModelInputError("임베딩 입력 토큰 한도를 넘었습니다")
            return "/embeddings", {"model": self.model, "input": items, "encoding_format": "float"}, sum(bounds)

        classification = data.get("classification") is True
        if classification and self.role != "classification":
            raise ModelInputError("등록한 분류 역할이 필요합니다")
        text, evidence = data.get("text"), data.get("evidence", "")
        if not isinstance(text, str) or not text.strip() or not isinstance(evidence, str) or data.keys() - {
            "text", "evidence", *({"classification"} if classification else set()),
        }:
            raise ModelInputError("모델 입력을 확인해 주세요")
        if len(evidence.encode("utf-8")) > self.evidence_tokens:
            raise ModelInputError("근거 입력 토큰 한도를 넘었습니다")
        content = text if not evidence else f"{text}\n\n{evidence}"
        bound = len((self.prompt + content).encode("utf-8")) + self.template_token_overhead
        if bound > self.input_tokens:
            raise ModelInputError("모델 입력 토큰 한도를 넘었습니다")
        body = {
            "model": self.model, "stream": False, "n": 1,
            "messages": [{"role": "system", "content": self.prompt}, {"role": "user", "content": content}],
            "max_completion_tokens": self.output_tokens,
            "chat_template_kwargs": {"enable_thinking": self.thinking},
            "response_format": {"type": "json_schema", "json_schema": {
                "name": self.role, "strict": True, "schema": self._schema(classification),
            }},
        }
        if self.thinking:
            body["thinking_token_budget"] = self.reasoning_tokens
        return "/chat/completions", body, bound

    def _schema(self, classification):
        if classification:
            from .classification import CLASSIFICATION_SCHEMA
            return CLASSIFICATION_SCHEMA
        return self.output_schema

    def parse(self, raw: bytes, items: int = 1, *, classification=False) -> dict:
        try:
            result = read_json(raw)
            if not isinstance(result, dict) or result["model"] != self.model:
                raise ValueError
            usage = result["usage"]
            if self.embedding:
                if (
                    type(usage["prompt_tokens"]) is not int
                    or not 0 < usage["prompt_tokens"] <= self.input_tokens * items
                    or not isinstance(result["data"], list) or len(result["data"]) != items
                ):
                    raise ValueError
                vectors = {}
                for row in result["data"]:
                    index, vector = row["index"], row["embedding"]
                    if (
                        type(index) is not int or not 0 <= index < items or index in vectors
                        or not isinstance(vector, list) or len(vector) != self.embedding.dimensions
                        or any(type(value) not in {int, float} or not isfinite(value) for value in vector)
                        or (self.embedding.normalize and abs(sum(value * value for value in vector) - 1) > 0.005)
                    ):
                        raise ValueError
                    vectors[index] = vector
                return {"space": self.embedding.identity, "vectors": [vectors[i] for i in range(items)]}

            choices = result["choices"]
            if not isinstance(choices, list) or len(choices) != 1 or choices[0]["finish_reason"] != "stop":
                raise ValueError
            message = choices[0]["message"]
            if message["role"] != "assistant" or message.get("tool_calls") or message.get("refusal"):
                raise ValueError
            input_tokens, output_tokens = usage["prompt_tokens"], usage["completion_tokens"]
            if (
                type(input_tokens) is not int or not 0 < input_tokens <= self.input_tokens
                or type(output_tokens) is not int or not 0 < output_tokens <= self.output_tokens
            ):
                raise ValueError
            reasoning = message.get("reasoning") or message.get("reasoning_content")
            details = usage.get("completion_tokens_details") or {}
            thought_tokens = details.get("reasoning_tokens")
            if reasoning or thought_tokens:
                if (
                    not self.thinking or type(thought_tokens) is not int
                    or not 0 < thought_tokens <= min(self.reasoning_tokens, output_tokens)
                ):
                    raise ValueError
            content = message["content"]
            if not isinstance(content, str) or re.search(r"<\s*/?\s*(?:think|reasoning)\s*>", content, re.I):
                raise ValueError
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
            raise ModelResponseError("등록된 모델 응답 계약을 충족하지 않습니다") from None
        try:
            parsed = read_json(content.encode("utf-8"))
            canonical(parsed)
        except (TypeError, ValueError, RecursionError):
            if classification:
                raise StructuredResponseError() from None
            raise ModelResponseError("등록된 모델 응답 계약을 충족하지 않습니다") from None
        if classification:
            from .wire import mask_text
            # 모델이 스키마 밖에서 만든 문자열을 그대로 보관하지 않습니다.
            def masked(value):
                if isinstance(value, str):
                    return mask_text(value)
                if isinstance(value, list):
                    return [masked(item) for item in value]
                if isinstance(value, dict):
                    return {mask_text(key): masked(item) for key, item in value.items()}
                return value
            if not Draft202012Validator(self._schema(True)).is_valid(parsed) or masked(parsed) != parsed:
                raise StructuredResponseError(masked(parsed))
        elif not Draft202012Validator(self.output_schema).is_valid(parsed):
            raise ModelResponseError("등록된 모델 응답 계약을 충족하지 않습니다")
        return {"structured": parsed}


def _local_schema(node: object) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"$ref", "$dynamicRef", "$recursiveRef", "$schema", "$id"}:
                raise ValueError("결과 스키마는 참조를 포함하지 않아야 합니다")
            _local_schema(value)
    elif isinstance(node, list):
        for value in node:
            _local_schema(value)


class SystemLimits(Configuration):
    running: SlotCount
    waiting: SlotCount
    call_budget: Bound
    routes: dict[Role, Annotated[list[Name], Field(min_length=1, max_length=32)]]


class RoutingPolicy(Configuration):
    method: Literal["utilization", "estimated_completion"]
    window_seconds: Annotated[int, Field(ge=1, le=86400)] = 300
    freshness_seconds: Annotated[int, Field(ge=1, le=86400)] = 60
    minimum_samples: Annotated[int, Field(ge=1, le=500)] = 3


class RuntimeConfig(Configuration):
    revision: Name
    registration_revision: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    running: SlotCount
    waiting: SlotCount
    systems: dict[Name, SystemLimits]
    profiles: dict[Name, ModelProfile]
    endpoints: dict[Name, Endpoint]
    pools: dict[Name, ModelPool]
    groups: dict[Name, Group]
    routing: RoutingPolicy

    @model_validator(mode="after")
    def validate_links(self):
        for values in (self.systems, self.profiles, self.endpoints, self.pools, self.groups):
            if not values or len(values) > 128:
                raise ValueError("운영 설정의 항목 수를 확인해 주세요")
        if self.routing.freshness_seconds > self.routing.window_seconds:
            raise ValueError("모델 관측 기간과 신선도 설정을 확인해 주세요")
        if len({g.physical_identity for g in self.groups.values()}) != len(self.groups):
            raise ValueError("같은 물리 장치에 중복 정원을 부여할 수 없습니다")
        if len({e.url for e in self.endpoints.values()}) != len(self.endpoints):
            raise ValueError("같은 모델 연결 주소에 중복 정원을 부여할 수 없습니다")
        if len({p.server_identity for p in self.pools.values()}) != len(self.pools):
            raise ValueError("같은 서버 실행 풀에 중복 정원을 부여할 수 없습니다")
        if any(pool.group not in self.groups for pool in self.pools.values()):
            raise ValueError("모델 실행 풀의 물리 그룹이 필요합니다")
        if any(endpoint.pool not in self.pools for endpoint in self.endpoints.values()):
            raise ValueError("endpoint의 모델 실행 풀이 필요합니다")
        if any(profile.endpoint not in self.endpoints for profile in self.profiles.values()):
            raise ValueError("모델 프로필의 endpoint가 필요합니다")
        for system in self.systems.values():
            for role, candidates in system.routes.items():
                if len(set(candidates)) != len(candidates) or any(
                    name not in self.profiles or self.profiles[name].role != role for name in candidates
                ):
                    raise ValueError("시스템별 모델 역할 후보를 확인해 주세요")
                profiles = [self.profiles[name] for name in candidates]
                contracts = {(p.quality, p.embedding.identity if p.embedding else None) for p in profiles}
                if len(contracts) != 1:
                    raise ValueError("라우팅 후보의 품질 또는 임베딩 공간이 다릅니다")
            if "query_embedding" in system.routes and "ingest_embedding" in system.routes:
                query = self.profiles[system.routes["query_embedding"][0]].embedding
                ingest = self.profiles[system.routes["ingest_embedding"][0]].embedding
                if query.identity != ingest.identity:
                    raise ValueError("질의와 적재의 임베딩 공간이 다릅니다")
        return self


def verify_proof(public_key: str, envelope: dict, expected: dict) -> dict:
    try:
        if set(envelope) != {"body", "signature"} or not isinstance(envelope["body"], dict):
            raise ValueError
        body = envelope["body"]
        key = Ed25519PublicKey.from_public_bytes(decode_base64url(public_key))
        key.verify(decode_base64url(envelope["signature"]), canonical(body))
        if any(type(body.get(name)) is not type(value) or body[name] != value for name, value in expected.items()):
            raise ValueError
        return body
    except (InvalidSignature, ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("등록된 수신 제어자의 증거를 검증할 수 없습니다") from None


def proof_time(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("수신 증거 시각 형식이 잘못되었습니다")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("수신 증거의 시각대가 필요합니다")
    return parsed.astimezone(UTC)
