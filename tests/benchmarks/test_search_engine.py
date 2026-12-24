import os
from time import perf_counter, process_time

import pytest

from nori_ai_broker.knowledge.search import (
    IDENTIFIER_WEIGHT, KEYWORD_WEIGHT, MAX_PARENTS, MIN_COSINE, prepare_candidates, rank_parents,
)

from _comparison import _percentile, safe_json, write_json


def fixture_from_environment(variable="NORI_RAG_BENCH_FIXTURE"):
    value = os.getenv(variable)
    if not value:
        pytest.skip(f"{variable}로 승인된 비교 입력을 지정해야 합니다")
    return safe_json(value)


def observations(fixture, semantic=True):
    assert (fixture["parents"], fixture["keywordWeight"], fixture["identifierWeight"], fixture["minCosine"]) == (
        MAX_PARENTS, KEYWORD_WEIGHT, IDENTIFIER_WEIGHT, MIN_COSINE,
    )
    start = perf_counter()
    candidates = []
    for document in fixture["documents"]:
        for parent in document["parents"]:
            for child in parent["children"]:
                candidates.append({
                    "bucket": document["bucket"], "objectKey": document["objectKey"],
                    "revision": document["revision"], "title": document["title"],
                    "permissions": frozenset(document["permissions"]), "section": parent["section"],
                    "parentFrom": parent["lineFrom"], "parentTo": parent["lineTo"], "parentBody": parent["body"],
                    "lineFrom": child["lineFrom"], "lineTo": child["lineTo"], "vector": child["vector"],
                    "input": f"{document['title']} > {parent['section']}\n{child['body']}",
                })
    candidates = prepare_candidates(candidates)
    install = (perf_counter() - start) * 1000

    def query(configuration, rows):
        allowed = set(configuration["permissions"])
        texts = [row for row in rows if row["permissions"] <= allowed]
        vector = configuration["vector"] if semantic else None
        hits = rank_parents(texts, configuration["text"], vector, configuration["targets"])
        targets = {(row["objectKey"], row["section"]) for row in configuration["expected"]}
        found = [(row["objectKey"], row["section"]) for row in hits]
        permitted = all(row["permissions"] <= allowed and row["objectKey"] not in configuration["excludedKeys"] for row in hits)
        return {"id": configuration["id"], "parents": ["\t".join(entry) for entry in found],
                "firstExpected": next((index for index, result in enumerate(found, start=1) if result in targets), 0),
                "allowed": permitted}

    def resident_peak_bytes():
        if os.name != "nt":
            from resource import RUSAGE_SELF, getrusage

            return getrusage(RUSAGE_SELF).ru_maxrss * 1024
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in ("peak", "resident", "pool_paged_peak", "pool_paged",
                                                     "pool_non_paged_peak", "pool_non_paged", "pagefile", "pagefile_peak")
            ]

        current = ctypes.WinDLL("kernel32").GetCurrentProcess
        current.restype = wintypes.HANDLE
        metrics = ctypes.WinDLL("psapi").GetProcessMemoryInfo
        metrics.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
        metrics.restype = wintypes.BOOL
        counters = Counters()
        if not metrics(current(), ctypes.byref(counters), ctypes.sizeof(counters)):
            raise OSError("프로세스 메모리 계측 실패")
        return counters.peak

    for index in range(fixture["warmup"]):
        query(fixture["queries"][index % len(fixture["queries"])], candidates)
    start_cpu = process_time()
    timings = []
    rankings = None
    for _ in range(fixture["repeats"]):
        run = []
        for example in fixture["queries"]:
            started = perf_counter()
            run.append(query(example, candidates))
            timings.append((perf_counter() - started) * 1000)
        assert rankings is None or rankings == run
        rankings = run
    cpu = process_time() - start_cpu
    assert timings and all(item["allowed"] for item in rankings)
    started = perf_counter()
    # 같은 바이트의 새 원천 판본을 게시할 때 메모리 검색 자료를 다시 준비합니다.
    object_key = candidates[0]["objectKey"]
    refreshed = prepare_candidates([row | {"sourceVersion": "next"} if row["objectKey"] == object_key else row
                                    for row in candidates])
    refresh_ms = (perf_counter() - started) * 1000
    assert query(fixture["queries"][0], refreshed) == rankings[0]
    return {"rankings": rankings, "space": fixture["space"], "p95Ms": _percentile(timings),
            "searchCpuSeconds": cpu, "peakResidentBytes": resident_peak_bytes(), "queries": len(timings),
            "installMs": install, "refreshMs": refresh_ms, "refreshScope": "in-memory same-byte source revision",
            "engineCalls": len(timings),
            "queryEmbeddingCallsInEngine": 0, "semantic": semantic}


def test_search_engine_uses_approved_input_and_python_hybrid_paths():
    fixture = fixture_from_environment()
    evidence = observations(fixture)
    if output := os.getenv("NORI_RAG_BENCH_BROKER_EVIDENCE"):
        write_json(output, evidence)
    print(evidence)
