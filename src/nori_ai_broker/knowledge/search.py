from collections import Counter, defaultdict
from functools import lru_cache
from math import isfinite, log
from re import compile, escape, sub
from unicodedata import normalize as unicode_normalize

import numpy as np
from kiwipiepy import Kiwi

MAX_REQUIREMENTS = 4
MAX_ROUNDS = 2
MAX_PARENTS = 24
EVIDENCE_BYTES = 14_000
SUPPLEMENT_LIMIT = {"parents": 6, "bytes": 2_688}  # 조사에 딸린 문서가 로그·추적·코드를 밀어내지 않는 크기입니다
KEYWORD_WEIGHT = .4
IDENTIFIER_WEIGHT = 1.0
MIN_COSINE = .35  # 낱말도 식별자도 맞지 않는 절은 이보다 가까울 때만 찾은 것으로 봅니다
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
    return value in text and compile(r"(?<![a-z0-9_.-])" + escape(value) + r"(?![a-z0-9_.-])").search(text) is not None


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


def _standardized(scores, sections):
    """조각 점수를 절마다 가장 큰 값의 평균 0, 표준편차 1로 맞춥니다. 모든 절이 같으면 절의 점수는 0입니다."""
    best = [max(scores[idx] for idx in rows) for rows in sections]
    if min(best) == max(best):
        return [score - best[0] for score in scores]
    mean, spread = float(np.mean(best)), float(np.std(best))
    return [(score - mean) / spread for score in scores]


def rank_parents(candidates, query, vector, targets=(), *, parent_limit=MAX_PARENTS):
    ordered = sorted(prepare_candidates(candidates) if candidates and "terms" not in candidates[0] else candidates, key=_stable)
    words = set(_terms(query))
    exact = identifiers(query, targets)
    frequencies = [row["terms"] for row in ordered]
    lengths = [row["wordCount"] for row in ordered]
    average = sum(lengths) / len(lengths) if lengths else 0
    counts = Counter(word for freq in frequencies for word in words.intersection(freq))
    keyword, identifier = [0.0] * len(ordered), []
    for idx, row in enumerate(ordered):
        hits = words.intersection(frequencies[idx])
        if hits:
            length_factor = 1.2 * (.25 + .75 * lengths[idx] / average)
            keyword[idx] = sum(log(1 + (len(ordered) - counts[word] + .5) / (counts[word] + .5))
                               * frequencies[idx][word] * 2.2 / (frequencies[idx][word] + length_factor)
                               for word in sorted(hits))
        identifier.append(any(contains_exact(row["normalized"], token) for token in exact))
    similarity = [0.0] * len(ordered)
    if vector is not None:
        validate_vector(vector, len(vector))
        if ordered:
            matrix = np.asarray([row["unitVector"] for row in ordered], dtype=np.float64)
            value = np.asarray(vector, dtype=np.float64)
            if matrix.shape[1] != len(value):
                raise ValueError("질의와 문서 벡터 공간이 다릅니다")
            # 같은 벡터의 계산 오차가 표준화로 커져 순서를 바꾸지 않게 합니다.
            similarity = np.round(matrix @ (value / np.linalg.norm(value)), 12).tolist()
    sections = defaultdict(list)
    for idx, row in enumerate(ordered):
        sections[_parent_key(row)].append(idx)
    if not sections:
        return []
    meaning, wording = _standardized(similarity, sections.values()), _standardized(keyword, sections.values())
    ranked = []
    for rows in sections.values():
        if not any(keyword[idx] or identifier[idx] or similarity[idx] >= MIN_COSINE for idx in rows):
            continue
        score = (max(meaning[idx] for idx in rows) + KEYWORD_WEIGHT * max(wording[idx] for idx in rows)
                 + IDENTIFIER_WEIGHT * any(identifier[idx] for idx in rows))
        closest = max(rows, key=lambda idx: meaning[idx] + KEYWORD_WEIGHT * wording[idx] + IDENTIFIER_WEIGHT * identifier[idx])
        ranked.append((score, ordered[closest]))
    ranked.sort(key=lambda hit: -hit[0])
    return [row for _, row in ranked[:parent_limit]]


def _without_names(query, names):
    """질의에서 조회 대상의 이름을 뺀 글입니다."""
    query = normalize(query)
    for name in sorted(filter(None, map(normalize, names)), key=len, reverse=True):
        query = sub(r"(?<![a-z0-9_-])" + escape(name) + r"(?![a-z0-9_-])", " ", query)
    return query


def sufficient(query, targets, parents, problems=(), subjects=()):
    """찾은 절로 답할 수 있는지입니다. `problems`는 조사에서 확인한 문제를 이르는 값이며, 하나라도 적힌 문서면 그 문제의 문서로 봅니다.

    `subjects`는 질문이 부른 설비·라인 같은 조회 대상입니다. 사용법 문서에는 적히지 않으므로 문서에서 찾지 않습니다.
    """
    called = {normalize(name) for name in subjects}
    exact = identifiers(_without_names(query, subjects), [target for target in targets if normalize(target) not in called])
    words = {word for word, tag in _analyze(normalize(query)) if tag in NOUNS and len(word) >= 2}
    if not exact and not words:
        return False
    signed = "\n".join(normalize(f"{row['title']}\n{row['section']}\n{row['parentBody']}") for row in parents)
    named = (any(contains_exact(signed, normalize(problem)) for problem in problems) if problems
             else all(contains_exact(signed, token) for token in exact))
    return named and sum(
        word in signed for word in words
    ) >= min(2, len(words))


def search_round(queries, *, parent_limit=MAX_PARENTS, evidence_budget=EVIDENCE_BYTES):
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
                # 순위에도 든 절은 승인된 조각이 그대로 대표합니다.
                first = {_parent_key(row): row for row in preferred}
                hits = [*first.values(), *(row for row in hits if _parent_key(row) not in first)][:parent_limit]
        except (ValueError, TypeError, KeyError):
            hits = None
        ranked.append(hits)
    selected, attached = {}, {}
    for position in range(parent_limit):
        for (request, *_), parents in zip(queries, ranked, strict=True):
            if not parents or position >= len(parents):
                continue
            row = parents[position]
            key = _parent_key(row)
            # 송신 토큰 상한에서 사용한 UTF-8 보수적 계산을 근거에도 적용합니다.
            cost = len((row["title"] + row["section"] + row["parentBody"]).encode("utf-8"))
            # 작은 한도는 그 한도를 담은 요청이 함께 쓰며, 다른 요구가 고른 절을 같이 볼 때도 셉니다.
            limit = request.get("evidenceLimit")
            if limit and key not in attached and (
                    len(attached) >= limit["parents"] or sum(attached.values()) + cost > limit["bytes"]):
                continue
            if key not in selected:
                if len(selected) >= parent_limit or cost > evidence_budget:
                    continue
                selected[key] = row
                evidence_budget -= cost
            if limit:
                attached[key] = cost
    results = []
    for (request, vector, _, _), hits in zip(queries, ranked, strict=True):
        available = attached if request.get("evidenceLimit") else selected
        parents = [selected[_parent_key(row)] for row in (hits or []) if _parent_key(row) in available]
        hints = request.get("reviewHints", {})
        preferred = {tuple(location[name] for name in location_keys) for location in hints.get("locations", [])}
        certified = any(tuple(row[name] for name in location_keys) in preferred for row in parents)
        problems = request.get("problems", ())
        search_ok = sufficient(request["query"], request["targets"], parents, problems, request.get("subjects", ())) or (hints.get("words") and
            sufficient(" ".join(hints["words"]), request["targets"], parents, problems))
        results.append({"id": request["id"], "parents": parents, "searched": vector is not None,
                        "failed": hits is None, "sufficient": bool(certified or search_ok)})
    return results
