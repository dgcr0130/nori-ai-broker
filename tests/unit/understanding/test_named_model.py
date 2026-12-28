"""모델 이름으로 물은 답에 어느 버전의 값인지 적는지 질문부터 답까지 확인합니다. 이름과 값은 지어낸 것입니다."""

import pytest
from classified import row
from test_prior_times import TC, ask, reply

from nori_ai_broker.host import QueryResult

MODEL, FLOWS = "tc.model.read", "tc.model.flows"
NAME, EQP = "OVEN_31", "PACK-1"


def defined(target: str, version: str = "26.03.06.6730") -> QueryResult:
    head = {"modelName": NAME, "modelVersion": version, "status": "OPERATE", "maker": "NORI"}
    return reply(MODEL, target, head, *(head | {"row": {"paramName": name, "paramValue": value}} for name, value in (("PURGE_SEC", "20"), ("VENT_WAIT", "3000"))))


def told(monkeypatch: pytest.MonkeyPatch, question: str, target: str, answers: dict[str, QueryResult], intent: str = "modelDefinition"):
    text, _, built = ask(monkeypatch, question, answers, row(question, intent, target))
    return text, built


@pytest.mark.parametrize(("version", "said"), [("EDIT", "OVEN_31 모델의 편집본을 조회했습니다."), ("26.03.06.6730", "OVEN_31 모델의 26.03.06.6730 버전을 조회했습니다.")])
def test_the_version_is_told_when_asked_by_the_model_name(monkeypatch: pytest.MonkeyPatch, version: str, said: str) -> None:
    for question in ("OVEN_31 모델 파라미터 보여 줘", "OVEN_31 모델 파라미터 이름과 값 보여 줘"):
        text, built = told(monkeypatch, question, NAME, {MODEL: defined(NAME, version)})
        assert text.count(said) == 1 and "PURGE_SEC" in text and built.result_status == "SUCCESS"


def test_an_equipment_answer_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    text, _ = told(monkeypatch, "PACK-1 모델 파라미터 보여 줘", EQP, {MODEL: defined(EQP)})
    assert "PURGE_SEC" in text and "26.03.06" not in text and "조회했습니다" not in text


def test_a_version_already_in_the_answer_is_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    text, _ = told(monkeypatch, "OVEN_31 모델 정의 버전 알려 줘", NAME, {MODEL: defined(NAME)})
    assert text.count("26.03.06.6730") == 1 and "버전을 조회했습니다" not in text


def test_flows_do_not_tell_a_version(monkeypatch: pytest.MonkeyPatch) -> None:
    flow = reply(FLOWS, NAME, {"identity": {"workflowName": "SAVE_PUMP", "messageName": "PUMP_REP"}})
    text, _ = told(monkeypatch, "OVEN_31 모델 Flow 보여 줘", NAME, {FLOWS: flow}, "flows")
    assert "SAVE_PUMP" in text and "버전" not in text and "편집본" not in text


@pytest.mark.parametrize("result", [QueryResult("EMPTY"), QueryResult("RESOURCE_NOT_FOUND"), QueryResult("DENIED")])
def test_a_model_without_an_answer_is_not_called_equipment(monkeypatch: pytest.MonkeyPatch, result: QueryResult) -> None:
    text, _ = told(monkeypatch, "OVEN_31 모델 파라미터 보여 줘", NAME, {MODEL: result})
    assert ("OVEN_31" in text) == (result.status != "RESOURCE_NOT_FOUND") and "설비" not in text and "버전을 조회했습니다" not in text
