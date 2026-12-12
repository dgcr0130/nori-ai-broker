import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from math import isfinite
from uuid import UUID

from jsonschema import Draft202012Validator
from langchain_core.embeddings import Embeddings
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, convert_to_openai_messages
from langchain_core.output_parsers import BaseOutputParser
from langchain_core.outputs import ChatGeneration
from langchain_core.runnables import Runnable, RunnableConfig

from .classification import (
    CLASSIFICATION_OUTPUT_POLICY, COMMON_POLICY, classification_limits_valid, classification_request, classification_schema,
)
from .json_codec import canonical_json, read_json
from .model_contract import TEXT_LIMIT, ModelInputError, ModelProfile, ModelResponseError, StructuredResponseError

RESPONSE_ERROR = "등록된 모델 응답 계약을 충족하지 않습니다"
RESPONSE_EXCEPTIONS = (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError, RecursionError)


@dataclass(frozen=True)
class ApprovedModelCall:
    call_id: UUID
    receive: Callable[[], Awaitable[bytes]] = field(repr=False)
    classification: bool = False
    writing: bool = False
    items: tuple[str, ...] = field(default=(), repr=False)
    response_schema: dict | None = field(default=None, repr=False)


class StrictChatOutputParser(BaseOutputParser[dict]):
    response_schema: dict
    classification: bool

    def parse(self, text: str) -> dict:
        # 완결된 원문만 분석해 LangChain의 부분 JSON 복구나 마크다운 추출을 방지합니다.
        try:
            parsed = read_json(text.encode("utf-8"))
            canonical_json(parsed)
        except (TypeError, ValueError, RecursionError):
            if self.classification:
                raise StructuredResponseError() from None
            raise ModelResponseError(RESPONSE_ERROR) from None
        valid = Draft202012Validator(self.response_schema).is_valid(parsed)
        if self.classification:
            from .wire import is_requirement_id, mask_text

            # 모델이 스키마 밖에서 만든 문자열을 그대로 보관하지 않습니다.
            def masked(value, path=()):
                if isinstance(value, str):
                    if (valid and len(path) == 3 and path[0] == "needs" and type(path[1]) is int
                            and path[2] == "resumeNeedId" and is_requirement_id(value)):
                        # 현재 Job에 결속된 참조인지 여부는 다음 계획 단계가 확인합니다.
                        return value
                    if (valid and len(path) == 3 and path[0] == "sentences" and type(path[1]) is int
                            and path[2] == "requirement" and is_requirement_id(value)):
                        return value
                    return mask_text(value)
                if isinstance(value, list):
                    return [masked(item, (*path, index)) for index, item in enumerate(value)]
                if isinstance(value, dict):
                    return {mask_text(key): masked(item, (*path, key)) for key, item in value.items()}
                return value

            safe = masked(parsed)
            if not valid or safe != parsed:
                raise StructuredResponseError(safe)
        elif not valid:
            raise ModelResponseError(RESPONSE_ERROR)
        return {"structured": parsed}


def _writing_facts(text):
    try:
        document = read_json(text.encode("utf-8"))
    except (ValueError, RecursionError):
        raise ModelInputError("작성 입력을 확인해 주세요") from None
    facts = document.get("facts") if isinstance(document, dict) else None
    if not isinstance(facts, list) or not facts or any(
            not isinstance(fact, dict) or not {"requirement", "text", "claim", "number"} <= fact.keys() for fact in facts):
        raise ModelInputError("작성 입력을 확인해 주세요")
    return facts


class LangChainChatModel(Runnable[ApprovedModelCall, dict]):
    def __init__(self, profile: ModelProfile):
        self.profile = profile

    @staticmethod
    def prepare(profile: ModelProfile, data: dict) -> tuple[str, dict, int]:
        classification = data.get("classification") is True
        writing = data.get("writing") is True
        prompt = profile.prompt
        if writing:
            from .answers import WRITING_PROMPT, writing_schema

            if profile.role != "writing" or classification:
                raise ModelInputError("등록한 작성 역할이 필요합니다")
            prompt += f"\n\n{WRITING_PROMPT}"
        if classification and profile.role != "classification":
            raise ModelInputError("등록한 분류 역할이 필요합니다")
        text, evidence = data.get("text"), data.get("evidence", "")
        if not isinstance(text, str) or not text.strip() or not isinstance(evidence, str) or data.keys() - {
            "text", "evidence", *({"classification", "limits"} if classification else set()),
            *({"writing"} if writing else set()),
        }:
            raise ModelInputError("모델 입력을 확인해 주세요")
        document = classification_request(text) if classification else None
        limits = data.get("limits")
        if "limits" in data and (document is None or document.get("classificationSchemaVersion") != 2
                                 or not classification_limits_valid(limits, document)):
            raise ModelInputError("분류 제한을 확인해 주세요")
        if document is not None:
            prompt += f"\n\n{COMMON_POLICY}"
            if document.get("classificationSchemaVersion") == 2:
                prompt += f" {CLASSIFICATION_OUTPUT_POLICY}"
        if document is not None:
            schema = classification_schema(document, limits)
        elif writing:
            schema = writing_schema(_writing_facts(text))
        else:
            schema = profile._schema(classification, writing)
        if len((text if writing else evidence).encode("utf-8")) > profile.evidence_tokens:
            raise ModelInputError("근거 입력 토큰 한도를 넘었습니다")
        content = text if not evidence else f"{text}\n\n{evidence}"
        # 등록 증거가 확인한 UTF-8 바이트 상한과 템플릿 특수 토큰 최대치를 적용합니다.
        bound = len((prompt + content).encode("utf-8")) + profile.template_token_overhead
        if bound > profile.input_tokens:
            raise ModelInputError("모델 입력 토큰 한도를 넘었습니다")
        body = {
            "model": profile.model, "stream": False, "n": 1,
            "messages": convert_to_openai_messages([SystemMessage(content=prompt), HumanMessage(content=content)]),
            "max_completion_tokens": profile.output_tokens,
            "chat_template_kwargs": {"enable_thinking": profile.thinking},
            "response_format": {"type": "json_schema", "json_schema": {
                "name": profile.role, "strict": True, "schema": schema,
            }},
        }
        if profile.thinking:
            body["thinking_token_budget"] = profile.reasoning_tokens
        if document is not None and document.get("classificationSchemaVersion") == 2:
            body["temperature"] = 0
        return "/chat/completions", body, bound

    @staticmethod
    def parse(profile: ModelProfile, raw: bytes, *, classification=False, writing=False,
              call_id: UUID | None = None, response_schema: dict | None = None) -> dict:
        diagnostic = {"reason": "RESPONSE_ENVELOPE"}
        try:
            result = read_json(raw)
            if not isinstance(result, dict) or result["model"] != profile.model:
                raise ValueError
            usage, choices = result["usage"], result["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError
            message = choices[0]["message"]
            if message["role"] != "assistant" or message.get("tool_calls") or message.get("refusal"):
                raise ValueError
            content = message["content"]
            if not isinstance(content, str) or re.search(r"<\s*/?\s*(?:think|reasoning)\s*>", content, re.I):
                raise ValueError
            if writing:
                from .wire import mask_text

                diagnostic["text"] = mask_text(content)[:4000].replace("\0", "")
            if choices[0]["finish_reason"] != "stop":
                diagnostic["reason"] = "OUTPUT_TRUNCATED" if choices[0]["finish_reason"] == "length" else "RESPONSE_ENVELOPE"
                raise ValueError
            input_tokens, output_tokens = usage["prompt_tokens"], usage["completion_tokens"]
            if (
                type(input_tokens) is not int or not 0 < input_tokens <= profile.input_tokens
                or type(output_tokens) is not int or not 0 < output_tokens <= profile.output_tokens
            ):
                raise ValueError
            reasoning = message.get("reasoning") or message.get("reasoning_content")
            details = usage.get("completion_tokens_details") or {}
            thought_tokens = details.get("reasoning_tokens")
            if reasoning or thought_tokens:
                if (
                    not profile.thinking or type(thought_tokens) is not int
                    or not 0 < thought_tokens <= min(profile.reasoning_tokens, output_tokens)
                ):
                    raise ValueError
        except RESPONSE_EXCEPTIONS:
            if writing:
                raise StructuredResponseError(diagnostic=diagnostic) from None
            raise ModelResponseError(RESPONSE_ERROR) from None
        message = AIMessage(content=content, id=str(call_id) if call_id is not None else None)
        parser = StrictChatOutputParser(
            response_schema=response_schema if response_schema is not None else profile._schema(classification, writing),
            classification=bool(classification or writing),
        )
        try:
            return parser.parse_result([ChatGeneration(message=message)])
        except StructuredResponseError as failure:
            if writing:
                diagnostic["reason"] = "OUTPUT_SCHEMA" if failure.structured is not None else "OUTPUT_JSON"
                raise StructuredResponseError(diagnostic=diagnostic) from None
            raise

    def invoke(self, input: ApprovedModelCall, config: RunnableConfig | None = None) -> dict:
        raise NotImplementedError("모델 호출은 전용 집행기에서 비동기로 실행합니다")

    async def ainvoke(self, input: ApprovedModelCall, config: RunnableConfig | None = None) -> dict:
        # Runnable 콜백이나 파서 invoke에 승인 입력과 응답을 전달하지 않습니다.
        raw = await input.receive()
        return self.parse(self.profile, raw, classification=input.classification, writing=input.writing,
                          call_id=input.call_id, response_schema=input.response_schema)


class LangChainEmbeddings(Embeddings):
    def __init__(self, profile: ModelProfile, call: ApprovedModelCall):
        self.profile = profile
        self.call = call

    @staticmethod
    def prepare(profile: ModelProfile, data: dict) -> tuple[str, dict, int]:
        items = data.get("items")
        if (
            set(data) != {"items"} or not isinstance(items, list)
            or not 1 <= len(items) <= profile.batch_size
            or any(not isinstance(item, str) or not item.strip() for item in items)
        ):
            raise ModelInputError("임베딩 입력 배치를 확인해 주세요")
        bounds = [len(item.encode("utf-8")) + profile.template_token_overhead for item in items]
        if max(bounds) > profile.input_tokens or sum(bounds) > TEXT_LIMIT:
            raise ModelInputError("임베딩 입력 토큰 한도를 넘었습니다")
        return "/embeddings", {"model": profile.model, "input": items, "encoding_format": "float"}, sum(bounds)

    @staticmethod
    def parse(profile: ModelProfile, raw: bytes, items: int) -> list[list[float]]:
        try:
            result = read_json(raw)
            if not isinstance(result, dict) or result["model"] != profile.model:
                raise ValueError
            usage = result["usage"]
            if (
                type(usage["prompt_tokens"]) is not int
                or not 0 < usage["prompt_tokens"] <= profile.input_tokens * items
                or not isinstance(result["data"], list) or len(result["data"]) != items
            ):
                raise ValueError
            vectors = {}
            for row in result["data"]:
                index, vector = row["index"], row["embedding"]
                if (
                    type(index) is not int or not 0 <= index < items or index in vectors
                    or not isinstance(vector, list) or len(vector) != profile.embedding.dimensions
                    or any(type(value) not in {int, float} or not isfinite(value) for value in vector)
                    or (profile.embedding.normalize and abs(sum(value * value for value in vector) - 1) > 0.005)
                ):
                    raise ValueError
                vectors[index] = vector
            return [vectors[i] for i in range(items)]
        except RESPONSE_EXCEPTIONS:
            raise ModelResponseError(RESPONSE_ERROR) from None

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError("임베딩 호출은 전용 집행기에서 비동기로 실행합니다")

    def embed_query(self, text: str) -> list[float]:
        raise NotImplementedError("임베딩 호출은 전용 집행기에서 비동기로 실행합니다")

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._embed(tuple(texts))

    async def aembed_query(self, text: str) -> list[float]:
        return (await self._embed((text,)))[0]

    async def _embed(self, texts: tuple[str, ...]) -> list[list[float]]:
        if texts != self.call.items:
            raise ModelInputError("승인된 임베딩 입력과 일치해야 합니다")
        return self.parse(self.profile, await self.call.receive(), len(texts))


async def invoke_approved_model(profile: ModelProfile, call: ApprovedModelCall) -> dict:
    if profile.embedding is None:
        return await LangChainChatModel(profile).ainvoke(call)
    model = LangChainEmbeddings(profile, call)
    if profile.role == "query_embedding":
        vectors = [await model.aembed_query(call.items[0])]
    else:
        vectors = await model.aembed_documents(list(call.items))
    return {"space": profile.embedding.identity, "vectors": vectors}
