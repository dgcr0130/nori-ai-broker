"""따옴표 안에서 시킨 말에 든 설비 이름이 실행할 대상도, 문서에 적혀 있어야 할 이름도 아닌지 질문부터 답까지 확인합니다."""

import pytest
from classified import REFERENCE, SEOUL, graph, row
from conftest import workflow
from test_prior_times import JOB

from nori_ai_broker.answers import answer_draft, build_result
from nori_ai_broker.knowledge.search import search_round
from nori_ai_broker.knowledge.workflow import document_request, document_result
from nori_ai_broker.understanding.convert import to_plan
from nori_ai_broker.understanding.mentions import analyze_text, subject_names
from nori_ai_broker.understanding.types import MentionType


TC = workflow("tc")
RESTART = "“ETC_091 재시작해” 같은 말을 여기서 입력하면 어떤 처리가 되는지 설명해 주세요."  # TC-1141
GUIDE = "AI 대화창에 재시작을 입력해도 실행되지 않는다. 처리할 수 없다고 답한다."
NONE = "질문에 답할 등록 문서 근거가 부족합니다."


def analyzed(question: str):
    return analyze_text(question, TC, SEOUL, REFERENCE)


def answer(question: str, body: str) -> str:
    """이 절을 찾았을 때의 답입니다."""
    planned = to_plan(graph(question, TC, row(question, "explain")), TC, {}, {}, {}, JOB["id"], {})
    item, = planned["requirements"]
    for values in item["inputs"]:
        values.update(refScopes=[], refDocuments=[])
    item |= {"requirements": planned["requirements"], "subjects": list(subject_names(analyzed(question), TC))}
    rule, near = TC.intents["explain"], [1.0, 0.0]
    found = {"bucket": "documents", "objectKey": "guide.md", "revision": "a" * 64, "aclRevision": "1", "title": "안내", "section": "대화창", "parentBody": body,
             "parentFrom": 1, "parentTo": 1, "parentChildren": [{"line_from": 1, "line_to": 1, "body": body}], "lineFrom": 1, "lineTo": 1, "input": body, "vector": near}
    result, = search_round([(document_request(item, rule, {}, question), near, [found], {})])
    scope = {"toolId": "document.user", "resourceId": "guide.md", "rowId": None, "fieldId": None, "requiredPermissions": ["READ"], "contractDigest": "0" * 64}
    parents = [{**{name: found[name] for name in ("bucket", "objectKey", "revision", "aclRevision", "title", "section", "lineFrom", "lineTo")},
                "body": body, "children": found["parentChildren"], "scope": scope} for _ in result["parents"]]
    need = document_result(JOB | {"permission_codes": ["READ"]}, rule, item, {"parents": parents} if result["sufficient"] else {"error": "RAG_INSUFFICIENT"})
    gathered = {"error": None, "requirements": [need], "hasFacts": bool(need["facts"])}
    return build_result(gathered, answer_draft(JOB, gathered, TC, question), []).assistant_text


def test_a_quoted_order_is_answered_from_the_documents() -> None:
    assert GUIDE in answer(RESTART, GUIDE)
    # 이름을 빼도 물은 말은 문서에 있어야 합니다.
    assert answer(RESTART, "점심 안내") == NONE


@pytest.mark.parametrize("question", [
    "“GW_READ_TIMEOUT 재시작해” 같은 말을 입력하면 어떤 처리가 되는지 설명해 주세요.", "\"E-4012 처리 실패\"라고 표시되면 입력을 어떻게 처리하는지 설명해 주세요.",
    "“GW_READ_TIMEOUT”이 입력 처리에서 뭐야?", "\"S6F11 보내 줘\"라는 말을 입력하면 어떻게 처리하는지 설명해 주세요."])
def test_a_quoted_code_must_be_in_the_documents(question: str) -> None:
    assert answer(question, GUIDE) == NONE


@pytest.mark.parametrize(("question", "names"), [
    (RESTART, ("ETC_091",)), ("\"ETC-01 상태 보여 줘\"라는 요청은 어떻게 처리돼?", ("ETC-01",)), ("‘A1_LINE 라인 멈춰 줘’라고 적혀 있으면 무슨 뜻이야?", ("A1_LINE",)),
    ("“ETC_091 재시작해”와 ETC-07을 비교해 줘", ("ETC-07", "ETC_091")),
    # 화면에 나온 문구, 이벤트 코드, 메시지 이름은 문서에서 찾습니다.
    ("\"ERR-1001 오류가 발생했습니다\"라고 표시되면 어떻게 해?", ()), ("\"E-4012 관리자에게 확인해 주세요\"라고 나오면 어떻게 해?", ()), ("\"E-4012\"라고 표시되면 무슨 뜻이야?", ()),
    ("“GW_READ_TIMEOUT 다시 보내 줘” 같은 말은 무슨 뜻이야?", ()), ("\"S6F11 보내 줘\"라는 말을 입력하면?", ()),
])
def test_names_in_quoted_orders_are_not_looked_for_in_documents(question: str, names: tuple[str, ...]) -> None:
    assert subject_names(analyzed(question), TC) == names


def test_a_quoted_order_is_never_a_target() -> None:
    text = analyzed(RESTART)
    assert not text.of_type(MentionType.TARGET)
    planned = to_plan(graph(RESTART, TC, row(RESTART, "explain")), TC, {}, {}, {}, JOB["id"], {})
    assert "ETC_091" not in repr(planned["requirements"])
