from collections import Counter, defaultdict
from functools import lru_cache
from math import isfinite, log
from re import compile, escape, sub
from unicodedata import normalize as unicode_normalize

import numpy as np
from kiwipiepy import Kiwi

MAX_REQUIREMENTS = 4
MAX_ROUNDS = 2
TOP_K = 20
RRF_K = 60
MAX_PARENTS = 6
MIN_COSINE = .35
TOKEN = compile(r"[a-z0-9_.-]+")
CODE_SHAPE = compile(r"[a-z0-9]+(?:[_.-][a-z0-9]+)+")
LOWER_ASCII = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
NOUNS = {"NNG", "NNP", "SL", "SH", "SN"}


def normalize(text):
    return sub(r"\s+", " ", unicode_normalize("NFC", text).translate(LOWER_ASCII)).strip()


def identifiers(text, targets=()):
    tokens = (token for token in TOKEN.findall(normalize(text))
              if any(char.isdigit() for char in token) or CODE_SHAPE.fullmatch(token))
    return tuple(dict.fromkeys([*tokens, *(normalize(target) for target in targets if normalize(target))]))


def contains_exact(text, value):
    return compile(r"(?<![a-z0-9_.-])" + escape(value) + r"(?![a-z0-9_.-])").search(text) is not None


@lru_cache(maxsize=1)
def _kiwi():
    return Kiwi(num_workers=1)


@lru_cache(maxsize=16_384)
def _analyze(text):
    return tuple((token.form, token.tag) for token in _kiwi().tokenize(text))


def _terms(text):
    return tuple(word for word, tag in _analyze(normalize(text))
                 if not tag.startswith(("J", "E", "SW", "SF", "SP", "SS", "SE", "SO")))


def validate_vector(vector, dimension):
    if (not isinstance(vector, (tuple, list)) or len(vector) != dimension or not dimension
            or any(type(value) not in {float, int} or not isfinite(value) for value in vector)
            or not any(vector)):
        raise ValueError("벡터 공간과 값의 유효성을 확인해 주세요")


def _stable(row):
    return row["bucket"], row["objectKey"], row["lineFrom"], row["lineTo"]


def _parent_key(row):
    return row["bucket"], row["objectKey"], row["revision"], row["section"], row["parentFrom"], row["parentTo"]


def prepare_candidates(rows):
    prepared = []
    dimension = len(rows[0]["vector"]) if rows else 0
    for row in rows:
        validate_vector(row["vector"], dimension)
        vector = np.asarray(row["vector"], dtype=np.float64)
        tokens = Counter(_terms(row["input"]))
        prepared.append(row | {"terms": tokens, "wordCount": sum(tokens.values()),
                               "unitVector": vector / np.linalg.norm(vector), "normalized": normalize(row["input"])})
    return prepared


def rank_parents(candidates, query, vector, targets=(), *, top_k=TOP_K, parent_limit=MAX_PARENTS, min_cosine=MIN_COSINE):
    ordered = sorted(prepare_candidates(candidates) if candidates and "terms" not in candidates[0] else candidates, key=_stable)
    words = set(_terms(query))
    exact = identifiers(query, targets)
    frequencies = [row["terms"] for row in ordered]
    lengths = [row["wordCount"] for row in ordered]
    average = sum(lengths) / len(lengths) if lengths else 0
    counts = Counter(word for freq in frequencies for word in words.intersection(freq))
    keyword, identifier = [], []
    for idx, row in enumerate(ordered):
        hits = words.intersection(frequencies[idx])
        if hits:
            length_factor = 1.2 * (.25 + .75 * lengths[idx] / average)
            score = sum(log(1 + (len(ordered) - counts[word] + .5) / (counts[word] + .5))
                        * frequencies[idx][word] * 2.2 / (frequencies[idx][word] + length_factor)
                        for word in sorted(hits))
            keyword.append((score, idx))
        if any(contains_exact(row["normalized"], token) for token in exact):
            identifier.append(idx)
    keyword.sort(key=lambda hit: (-hit[0], hit[1]))
    semantic = []
    if vector is not None:
        validate_vector(vector, len(vector))
        if ordered:
            matrix = np.asarray([row["unitVector"] for row in ordered], dtype=np.float64)
            value = np.asarray(vector, dtype=np.float64)
            if matrix.shape[1] != len(value):
                raise ValueError("질의와 문서 벡터 공간이 다릅니다")
            similarity = matrix @ (value / np.linalg.norm(value))
            semantic = sorted((idx for idx, score in enumerate(similarity) if score >= min_cosine),
                              key=lambda idx: (-similarity[idx], idx))
    ranks = defaultdict(list)
    for path in ([idx for _, idx in keyword], identifier, semantic):
        for rank, idx in enumerate(path[:top_k], start=1):
            ranks[idx].append(rank)
    parents = {}
    for idx in sorted(ranks, key=lambda item: (-sum(1 / (RRF_K + rank) for rank in sorted(ranks[item])), item)):
        row = ordered[idx]
        parents.setdefault(_parent_key(row), row)
        if len(parents) == parent_limit:
            break
    return list(parents.values())


def sufficient(query, targets, parents):
    exact = identifiers(query, targets)
    words = {word for word, tag in _analyze(normalize(query)) if tag in NOUNS and len(word) >= 2}
    if not exact and not words:
        return False
    signed = "\n".join(normalize(row["parentBody"]) for row in parents)
    return all(contains_exact(signed, token) for token in exact) and sum(
        word in signed for word in words
    ) >= min(2, len(words))


def search_round(queries, *, parent_limit=MAX_PARENTS, evidence_budget=2688):
    if len(queries) > MAX_REQUIREMENTS:
        raise ValueError("문서 라운드의 질의 상한을 확인해 주세요")
    ranked = []
    location_keys = ("bucket", "objectKey", "revision", "section", "lineFrom", "lineTo")
    for request, vector, candidates, _ in queries:
        try:
            hints = request.get("reviewHints", {})
            words = hints.get("words", [])
            query = " ".join([request["query"], *words])
            hits = rank_parents(candidates, query, vector, request["targets"], parent_limit=parent_limit)
            certified = {tuple(location[name] for name in location_keys) for location in hints.get("locations", [])}
            if certified:
                preferred = [row for row in candidates if tuple(row[name] for name in location_keys) in certified]
                hits = list({_parent_key(row): row for row in [*preferred, *hits]}.values())[:parent_limit]
        except (ValueError, TypeError, KeyError):
            hits = None
        ranked.append(hits)
    selected = {}
    for position in range(parent_limit):
        for parents in ranked:
            if not parents or position >= len(parents) or len(selected) >= parent_limit:
                continue
            row = parents[position]
            key = _parent_key(row)
            if key in selected:
                continue
            # 송신 토큰 상한에서 사용한 UTF-8 보수적 계산을 근거에도 적용합니다.
            cost = len((row["title"] + row["section"] + row["parentBody"]).encode("utf-8"))
            if cost <= evidence_budget:
                selected[key] = row
                evidence_budget -= cost
    results = []
    for (request, vector, _, _), hits in zip(queries, ranked, strict=True):
        parents = [selected[_parent_key(row)] for row in (hits or []) if _parent_key(row) in selected]
        hints = request.get("reviewHints", {})
        preferred = {tuple(location[name] for name in location_keys) for location in hints.get("locations", [])}
        certified = any(tuple(row[name] for name in location_keys) in preferred for row in parents)
        search_ok = sufficient(request["query"], request["targets"], parents) or (hints.get("words") and
            sufficient(" ".join(hints["words"]), request["targets"], parents))
        results.append({"id": request["id"], "parents": parents, "searched": vector is not None,
                        "failed": hits is None, "sufficient": bool(certified or search_ok)})
    return results
