import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import lru_cache
from math import isfinite
from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from langchain_core.embeddings import Embeddings
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, convert_to_openai_messages
from langchain_core.output_parsers import BaseOutputParser
from langchain_core.outputs import ChatGeneration
from langchain_core.runnables import Runnable, RunnableConfig

from .json_codec import canonical_json, read_json
from .model_contract import TEXT_LIMIT, ModelInputError, ModelProfile, ModelResponseError, StructuredResponseError, _local_schema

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
    writing: bool = False

    def parse(self, text: str) -> dict:
        # 완결된 원문만 분석해 LangChain의 부분 JSON 복구나 마크다운 추출을 방지합니다.
        try:
            parsed = read_json(text.encode("utf-8"))
            canonical_json(parsed)
        except (TypeError, ValueError, RecursionError):
            if self.classification or self.writing:
                raise StructuredResponseError() from None
            raise ModelResponseError(RESPONSE_ERROR) from None
        valid = Draft202012Validator(self.response_schema).is_valid(parsed)
        if self.writing:
            from .wire import mask_text

            def masked(value):
                if isinstance(value, str):
                    return mask_text(value)
                if isinstance(value, list):
                    return [masked(item) for item in value]
                if isinstance(value, dict):
                    return {mask_text(key): masked(item) for key, item in value.items()}
                return value

            # 가릴 글이 있어도 응답 전체를 버리지 않습니다. 가린 문장은 답을 만들 때 그 문장만 버립니다.
            parsed = masked(parsed)
            if not valid:
                raise StructuredResponseError(parsed)
        elif not valid:
            if self.classification:
                raise StructuredResponseError(diagnostic={"reason": "OUTPUT_SCHEMA"})
            raise ModelResponseError(RESPONSE_ERROR)
        return {"structured": parsed}


def _writing_groups(text):
    try:
        document = read_json(text.encode("utf-8"))
    except (ValueError, RecursionError):
        raise ModelInputError("작성 입력을 확인해 주세요") from None
    groups = document.get("groups") if isinstance(document, dict) else None
    if (not isinstance(groups, list) or not isinstance(document.get("question"), str)
            or any(not isinstance(group, dict) or not isinstance(group.get("facts"), list) for group in groups)):
        raise ModelInputError("작성 입력을 확인해 주세요")
    facts = [fact for group in groups for fact in group["facts"]]
    if not facts or any(not isinstance(fact, dict) or fact.keys() != {"id", "text"} or type(fact["id"]) is not int
                        or not isinstance(fact["text"], str) for fact in facts) or len({fact["id"] for fact in facts}) != len(facts):
        raise ModelInputError("작성 입력을 확인해 주세요")
    return groups


def _check_count(text):
    try:
        document = read_json(text.encode("utf-8"))
    except (ValueError, RecursionError):
        raise ModelInputError("확인 입력을 확인해 주세요") from None
    documents, sentences = (document.get("documents"), document.get("sentences")) if isinstance(document, dict) else (None, None)
    if (not isinstance(documents, list) or not documents or any(not isinstance(item, str) for item in documents)
            or not isinstance(sentences, list) or not sentences
            or any(not isinstance(item, dict) or item.keys() != {"id", "text"} or not isinstance(item["text"], str) for item in sentences)
            or [item["id"] for item in sentences] != list(range(1, len(sentences) + 1))):
        raise ModelInputError("확인 입력을 확인해 주세요")
    return len(sentences)


def _proposal_document(text):
    from .model_change_request import proposal_document

    try:
        return proposal_document(text)
    except (ValueError, RecursionError):
        raise ModelInputError("변경 요청 입력을 확인해 주세요") from None


@lru_cache(maxsize=8)
def _checked_schema(text: bytes) -> None:
    """답 형식이 올바른지 봅니다. 변경 요청의 형식은 늘 같으므로 한 번 본 것은 다시 보지 않습니다."""
    schema = read_json(text)
    _local_schema(schema)
    Draft202012Validator.check_schema(schema)


def _given_schema(schema, label):
    """부르는 쪽이 정해 준 답 형식입니다."""
    if not isinstance(schema, dict):
        raise ModelInputError(f"{label} 결과 스키마가 필요합니다")
    try:
        _checked_schema(canonical_json(schema))
    except (ValueError, SchemaError) as error:
        raise ModelInputError(f"{label} 결과 스키마를 확인해 주세요") from error
    return schema


def _writing_size(text):
    """작성 입력의 토큰 상한입니다. ASCII와 한글 음절은 한 글자를 1로, 나머지는 UTF-8 바이트로 세고 0.7을 곱해 올립니다.

    실제 작성 요청 1,209건(qwen3.5-27b, 2026-12-25)의 토큰은 이렇게 센 수의 0.38~0.616배였고, 0.7은 가장 큰 값에 여유 14%를 둔 것입니다.
    """
    units = sum(1 if char.isascii() or "가" <= char <= "힣" else len(char.encode("utf-8")) for char in text)
    return (units * 7 + 9) // 10


class LangChainChatModel(Runnable[ApprovedModelCall, dict]):
    def __init__(self, profile: ModelProfile):
        self.profile = profile

    @staticmethod
    def prepare(profile: ModelProfile, data: dict) -> tuple[str, dict, int]:
        classification = data.get("classification") is True
        writing = data.get("writing") is True
        prompt = profile.prompt
        if writing:
            from .answers import CHECK_PROMPT, GUIDE_PROMPT, check_schema, guide_schema
            from .code_review_request import SCHEMAS, review_prompt
            from .model_change_request import proposal_prompt

            if profile.role != "writing" or classification:
                raise ModelInputError("등록한 작성 역할이 필요합니다")
            # 값과 로그까지 풀어 쓰게 하던 옛 입력에는 `guide`가 없습니다. 거절하면 작성 단계만 실패하고 서버 문장으로 답합니다.
            check, proposal, review = data.get("check") is True, data.get("proposal") is True, data.get("review")
            if [check, proposal, data.get("guide") is True, review is not None].count(True) != 1 or review not in (None, *SCHEMAS):
                raise ModelInputError("작성, 확인, 변경 요청 읽기, 코드 검토 가운데 하나를 맡겨 주세요")
            if review is not None:
                prompt = review_prompt(review, prompt)
            elif not proposal:
                prompt += f"\n\n{CHECK_PROMPT if check else GUIDE_PROMPT}"
        if classification and profile.role != "classification":
            raise ModelInputError("등록한 분류 역할이 필요합니다")
        text, evidence = data.get("text"), data.get("evidence", "")
        allowed = {"instructions", "text", "classification", "schema"} if classification else {"text", "evidence"}
        if writing:
            allowed |= {"writing", "guide", "check", "proposal", "review"} | ({"schema"} if proposal else set())
        if not isinstance(text, str) or not text.strip() or not isinstance(evidence, str) or data.keys() - allowed:
            raise ModelInputError("모델 입력을 확인해 주세요")
        if classification:
            instructions = data.get("instructions")
            if not isinstance(instructions, str) or not instructions.strip():
                raise ModelInputError("분류 지시문이 필요합니다")
            prompt = f"{prompt}\n\n{instructions}" if prompt else instructions
            schema = _given_schema(data.get("schema"), "분류")
        elif writing and proposal:
            document = _proposal_document(text)
            prompt += f"\n\n{proposal_prompt(document)}"
            schema = _given_schema(data.get("schema"), "변경 요청")
        elif writing and review is not None:
            schema = SCHEMAS[review]
        elif writing:
            schema = check_schema(_check_count(text)) if check else guide_schema(_writing_groups(text))
        else:
            schema = profile._schema(classification, writing)
        size = _writing_size if profile.role == "writing" else lambda part: len(part.encode("utf-8"))
        if size(text if writing else evidence) > profile.evidence_tokens:
            raise ModelInputError("근거 입력 토큰 한도를 넘었습니다")
        content = text if not evidence else f"{text}\n\n{evidence}"
        # 등록 증거가 확인한 상한(작성은 `_writing_size`, 나머지 역할은 UTF-8 바이트)과 템플릿 특수 토큰 최대치를 적용합니다. 질문과 상관없이 같은 분류 지시문은
        # 모델에서 잰 토큰 수를 등록했으면 그 값으로 셉니다.
        measured = profile.instruction_tokens if classification else 0
        bound = (measured or size(prompt)) + size(content) + profile.template_token_overhead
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
        # 분류 v2와 작성은 같은 입력에 같은 결과를 내도록 탐욕 생성합니다.
        if writing or classification:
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
        if classification and response_schema is None:
            raise StructuredResponseError(diagnostic={"reason": "OUTPUT_SCHEMA"})
        parser = StrictChatOutputParser(
            response_schema=response_schema if response_schema is not None else profile._schema(classification, writing),
            classification=classification, writing=writing,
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
