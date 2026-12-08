import os

from _comparison import write_json
from test_search_engine import fixture_from_environment, observations


def test_retrieval_channels_reuse_acl_corpus_and_query_schedule():
    fixture = fixture_from_environment()
    lexical = observations(fixture, semantic=False)
    hybrid = observations(fixture)
    assert lexical["engineCalls"] == hybrid["engineCalls"]
    assert {row["id"] for row in lexical["rankings"]} == {row["id"] for row in hybrid["rankings"]}
    evidence = {"keywordAndIdentifier": lexical, "keywordIdentifierAndSemantic": hybrid,
                "hybridEmbedding": fixture["embedding"]["metrics"]["query"]}
    if output := os.getenv("NORI_RAG_BENCH_CHANNEL_EVIDENCE"):
        write_json(output, evidence)
    print(evidence)
