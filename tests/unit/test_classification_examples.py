from dataclasses import replace

from nori_ai_broker.classification import classify, select_contrast_examples

from conftest import workflow


def test_candidate_examples_are_pairs_and_never_drop_required_context():
    registration = replace(workflow("tc"), contrast_enabled=True)
    question = "EQP-01 연결 상태와 운영 상태, 현재 LOT를 알려 주세요"
    chosen = select_contrast_examples(question, registration, lambda examples: len(examples) <= 2)
    assert [example["intent"] for example in chosen] == ["connection", "operational"]
    assert select_contrast_examples(question, registration, lambda _: False) == []
    assert select_contrast_examples(question, replace(registration, contrast_enabled=False), lambda _: True) == []
    prompt, _ = classify(question, registration, [], [{"question": "이전 질문"}],
                         lambda data: '"examples"' not in data["text"])
    assert question in prompt["text"] and "이전 질문" in prompt["text"] and '"examples"' not in prompt["text"]


def test_equal_score_is_sorted_by_id_and_invalid_pairs_fall_back():
    registration = replace(workflow("tc"), contrast_enabled=True)
    pair = next(iter(registration.contrast_pairs.values()))
    duplicates = {"b": pair, "a": tuple(reversed(pair)), "c": pair}
    chosen = select_contrast_examples(pair[0]["text"], replace(registration, contrast_pairs=duplicates), lambda _: True)
    assert chosen == [*reversed(pair), *pair]
    assert select_contrast_examples(pair[0]["text"], replace(registration, contrast_pairs={"bad": ()}), lambda _: True) == []
