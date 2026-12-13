from dataclasses import replace

from nori_ai_broker.classification import classify, select_contrast_examples
from nori_ai_broker.planning import expectations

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


def test_demo_scenario_examples():
    registration = workflow("tc")
    for question in ("설비 ETC_001 데모 실행 기록을 보여 주세요", "설비 ETC_001 시뮬레이터 상태를 알려 주세요"):
        predicted = {item["intent"] for item in expectations(question, registration)}
        assert "demoScenario" in predicted and "flows" not in predicted
    predicted = {item["intent"] for item in expectations("설비 ETC_001 모델 Flow 목록을 보여 주세요", registration)}
    assert "flows" in predicted and "demoScenario" not in predicted


def test_tc_contrast_pairs_loaded():
    pairs = workflow("tc").contrast_pairs
    assert len(pairs) == 5
    assert [item["intent"] for item in pairs["demoFlows"]] == ["demoScenario", "flows"]
    assert [item["intent"] for item in pairs["howToAdminHowTo"]] == ["howTo", "adminHowTo"]
