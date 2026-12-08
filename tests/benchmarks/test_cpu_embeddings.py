import os

from _comparison import write_json
from test_search_engine import fixture_from_environment, observations


def _without_vectors(fixture):
    return (
        [doc | {"parents": [parent | {"children": [{key: value for key, value in child.items() if key != "vector"}
                                                   for child in parent["children"]]} for parent in doc["parents"]]}
         for doc in fixture["documents"]],
        [{key: value for key, value in query.items() if key != "vector"} for query in fixture["queries"]],
    )


def test_cpu_model_cost_and_quality_each_uses_its_own_immutable_embedding_space():
    existing = fixture_from_environment("NORI_RAG_BENCH_CPU_EXISTING")
    candidate = fixture_from_environment("NORI_RAG_BENCH_CPU_CANDIDATE")
    assert existing["space"] != candidate["space"]
    assert _without_vectors(existing) == _without_vectors(candidate)
    assert (existing["warmup"], existing["repeats"], existing["embedding"]["batchSize"]) == (
        candidate["warmup"], candidate["repeats"], candidate["embedding"]["batchSize"],
    )
    for fixture in (existing, candidate):
        assert fixture["embedding"]["metrics"]["ingest"]["calls"] > 0
        assert fixture["embedding"]["metrics"]["update"]["calls"] > 0
        assert fixture["embedding"]["metrics"]["query"]["calls"] == fixture["repeats"] * len(fixture["queries"])
    evidence = {"existing": {"search": observations(existing), "embedding": existing["embedding"]},
                "candidate": {"search": observations(candidate), "embedding": candidate["embedding"]}}
    if output := os.getenv("NORI_RAG_BENCH_CPU_EVIDENCE"):
        write_json(output, evidence)
    print(evidence)
