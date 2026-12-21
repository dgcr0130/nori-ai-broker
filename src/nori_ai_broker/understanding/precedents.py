"""등록된 역사적 질문 선례의 결정적 의미 검색."""

import base64
import gzip
import hashlib
import math
import re
import struct
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from types import MappingProxyType
from typing import Mapping

from ..json_codec import read_json


ASSET_NAME = "tc-classification-precedents.json.gz"
CORPUS_OWNER = "tc"
MIN_SIMILARITY = .70
MAX_PRECEDENTS = 4
DIMENSIONS = 1024
TOKEN = re.compile(r"[A-Za-z0-9_.-]+")
CAMEL = re.compile(r"[a-z][A-Z]")
SPECIAL_ACTIONS = {"CLARIFY": "CLARIFY", "GENERAL_HELP": "HELP", "OUT_OF_SCOPE": "OTHER", "UNSUPPORTED": "WRITE"}


def mask_question(text: str) -> str:
    def token(match):
        value = match.group()
        identifier = any("0" <= c <= "9" for c in value) or "_" in value or "." in value.strip(".") or CAMEL.search(value)
        return " # " if identifier else value.lower()

    return " ".join(TOKEN.sub(token, text).split())


def unit_vector(values) -> tuple[float, ...]:
    # 동일한 Gateway float[] → double 단위벡터 계약을 재현합니다.
    if (not isinstance(values, (list, tuple)) or len(values) != DIMENSIONS
            or any(type(v) not in {int, float} or not math.isfinite(v) for v in values)):
        raise ValueError("선례 임베딩이 유효하지 않습니다")
    vector = struct.unpack("<1024f", struct.pack("<1024f", *values))
    norm = math.sqrt(sum(v*v for v in vector))
    if not math.isfinite(norm) or abs(norm*norm - 1) > .005:
        raise ValueError("선례 임베딩 정규화 계약이 다릅니다")
    return tuple(v/norm for v in vector)


@dataclass(frozen=True)
class PrecedentNeed:
    act: str
    intent: str
    subject: str | None


@dataclass(frozen=True)
class Precedent:
    index: int
    question: str
    masked: str
    needs: tuple[PrecedentNeed, ...]


@dataclass(frozen=True)
class PrecedentCorpus:
    sha256: str
    owner_system: str
    space: str
    examples: tuple[Precedent, ...]
    vectors: Mapping[str, tuple[float, ...]]

    def nearest(self, result) -> tuple[tuple[float, Precedent], ...]:
        if (not isinstance(result, dict) or result.get("space") != self.space
                or not isinstance(result.get("vectors"), list) or len(result["vectors"]) != 1):
            return ()
        try:
            query = unit_vector(result["vectors"][0])
        except (ValueError, OverflowError, struct.error):
            return ()
        ranked = sorted(
            ((sum(x*y for x,y in zip(query, self.vectors[row.masked], strict=True)), row.index, row)
             for row in self.examples),
            key=lambda item: (-item[0], item[1]),
        )
        return tuple((score, row) for score, _, row in ranked[:MAX_PRECEDENTS])

    def select(self, result) -> tuple[Precedent, ...]:
        ranked = self.nearest(result)
        if not ranked or ranked[0][0] < MIN_SIMILARITY:
            return ()
        return tuple(row for _, row in ranked)


@lru_cache(maxsize=2)
def load_corpus(expected_sha: str) -> PrecedentCorpus:
    # 파일명은 등록 경로가 아니라 패키지에 고정된 자원입니다.
    raw = files("nori_ai_broker").joinpath("assets", ASSET_NAME).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError("등록 선례 자원의 지문이 다릅니다")
    data = read_json(gzip.decompress(raw))
    if (data["version"] != 1 or data["system"] != CORPUS_OWNER or data["dimensions"] != DIMENSIONS
            or not re.fullmatch(r"[0-9a-f]{64}", data["space"])):
        raise ValueError("등록 선례 자원 계약이 다릅니다")
    examples = tuple(Precedent(row["index"], row["question"], row["masked"],
                               tuple(PrecedentNeed(n["act"], n["intent"], n["subject"]) for n in row["mappedNeeds"]))
                     for row in data["examples"])
    if (not examples or len(examples) > 1960 or len({row.index for row in examples}) != len(examples)
            or any(type(row.index) is not int or row.index < 0 or not row.question.strip()
                   or mask_question(row.question) != row.masked or not row.needs for row in examples)):
        raise ValueError("등록 선례 문장 계약이 다릅니다")
    vectors = {text: unit_vector(struct.unpack("<1024f", base64.b64decode(encoded, validate=True)))
               for text, encoded in data["vectors"].items()}
    if set(vectors) != {row.masked for row in examples}:
        raise ValueError("등록 선례 문장과 벡터가 일치하지 않습니다")
    return PrecedentCorpus(expected_sha, data["system"], data["space"], examples, MappingProxyType(vectors))


def registered_corpus(value, intents, owner_system: str | None = None) -> PrecedentCorpus | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"sha256"} or not isinstance(value["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"]):
        raise ValueError("등록 선례 지문이 필요합니다")
    # 다른 소유 시스템이 같은 업무 규칙 파일을 사용해도 TC의 선례는 그 시스템에 등록하지 않습니다.
    if owner_system is not None and owner_system.casefold() != CORPUS_OWNER:
        return None
    try:
        corpus = load_corpus(value["sha256"])
    except (OSError, EOFError, KeyError, TypeError, struct.error, OverflowError) as error:
        raise ValueError("등록 선례 자원이 유효하지 않습니다") from error
    for row in corpus.examples:
        for need in row.needs:
            action = SPECIAL_ACTIONS.get(need.intent) if need.intent in SPECIAL_ACTIONS else (
                intents[need.intent].action if need.intent in intents else None)
            if action is None or need.act != action or (need.subject is not None and not isinstance(need.subject, str)):
                raise ValueError("선례 의도가 등록 계약과 다릅니다")
    return corpus


def precedent_text(rows: tuple[Precedent, ...]) -> str:
    header = "\n\n[과거 분류 선례] 아래는 다른 질문의 행위·의도·대상 참고입니다. 현재 질문의 대상, 기간, 권한, 산출물과 S/U 선택지는 현재 입력에서 독립 판단합니다. 후보 의도와 같으면 KEEP, 다르면 현재 선택 가능한 의도를 고릅니다."
    lines = []
    for row in rows:
        labels = ", ".join(f"{n.act}/{n.intent}" + (f"({n.subject})" if n.subject and n.subject in row.question else "") for n in row.needs)
        lines.append(f"- «{row.question}» → {labels}")
    return header + "\n" + "\n".join(lines)
