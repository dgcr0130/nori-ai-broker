"""질문에 맞춰 풀어 쓴 문서 문장입니다. 맞는 문장은 살아남고, 한 곳만 틀리게 바꾼 문장은 버려지는지 봅니다.

문서와 이름은 모두 가짜 시스템(민원 창구)의 것입니다.
"""

import pytest

from nori_ai_broker.answer_check import Fact, rejection

FORM = "FORM_READ는 접수 서류의 조회를 허용한다."
SENT = "「반려함」 메뉴에서 서류를 골라 「다시 접수」를 누른다. 같은 서류가 두 번 접수될 수 있으므로 처리 여부를 먼저 확인한다."
STATE = "「보류」는 담당자가 정해지지 않은 상태다. 접수가 실패한 것이 아니다."
UNSEEN = "「확인 지연」은 처리 결과가 아직 확인되지 않은 경우다. 결과를 다시 조회한다."
BOTH = "확인된 서류와 미확인 서류를 나누어 표시한다."

# 이름: (문서, 질문, 맞는 문장, 한 곳만 바꾼 틀린 문장들)
SENTENCES = {
    "질문의 이름을 주제로": (SENT, "P-10 서류를 다시 접수하려면 어떻게 해?", "P-10 서류를 다시 접수하려면 「반려함」 메뉴에서 「다시 접수」를 누릅니다.", [
        "「반려함」 메뉴에서 P-10을 누릅니다.",
        "P-99 서류를 다시 접수하려면 「반려함」 메뉴에서 「다시 접수」를 누릅니다.",
        "P-10 서류를 다시 접수하려면 「접수함」 메뉴에서 「다시 접수」를 누릅니다.",
        "P-10 서류를 다시 접수하려면 「반려함」 메뉴에서 「다시 접수」를 누르지 않습니다."]),
    "뜻풀이": (STATE, "보류는 무슨 뜻이야?", "「보류」는 담당자가 정해지지 않은 상태를 뜻합니다.", [
        "「보류」는 담당자가 정해진 상태를 뜻합니다.", "「보류」는 접수가 실패한 상태를 뜻합니다.", "「보류」는 담당자가 퇴근한 상태를 뜻합니다.",
        "「보류」는 담당자가 정해진 상태입니다."]),
    "없는 것의 뜻풀이": ("「공석」은 담당자가 없는 창구다.", "공석이 뭐야?", "「공석」은 담당자가 없는 창구를 뜻합니다.", [
        "「공석」은 담당자가 있는 창구를 뜻합니다."]),
    "코드의 뜻": (FORM, "FORM_READ는 어떤 조회 기능을 허용하는 코드인가요?", "FORM_READ는 접수 서류의 조회를 허용하는 코드입니다.", [
        "FORM_READ는 접수 서류의 삭제를 허용하는 코드입니다.", "FORM_WRITE는 접수 서류의 조회를 허용하는 코드입니다.",
        "FORM_READ는 접수 서류의 조회를 막는 코드입니다."]),
    "왜라고 물은 답": (SENT, "다시 접수하기 전에 처리 여부를 왜 확인해?", "같은 서류가 두 번 접수될 수 있기 때문에 처리 여부를 먼저 확인합니다.", [
        "같은 서류가 두 번 접수될 수 없기 때문에 처리 여부를 먼저 확인합니다.",
        "담당자가 바뀔 수 있기 때문에 처리 여부를 먼저 확인합니다.",
        "같은 서류가 두 번 접수될 수 있기 때문에 처리 여부를 확인하지 않습니다."]),
    "문서에 있는 미확인": (BOTH, "서류는 어떻게 표시돼?", "확인된 서류와 미확인 서류를 나누어 표시합니다.", [
        "확인된 서류와 미확인 서류를 나누어 표시하지 않습니다."]),
}


def judged(source, question, text):
    fact = Fact(1, "r1", source, source, document=True, whole=True)
    return rejection(text, [fact], question, [fact])


@pytest.mark.parametrize("name", SENTENCES)
def test_a_sentence_that_answers_the_question_is_kept(name: str) -> None:
    source, question, text, _ = SENTENCES[name]
    assert judged(source, question, text) is None


@pytest.mark.parametrize(("name", "wrong"), [(name, wrong) for name, item in SENTENCES.items() for wrong in item[3]])
def test_one_wrong_part_of_the_answer_is_dropped(name: str, wrong: str) -> None:
    source, question, _, _ = SENTENCES[name]
    assert judged(source, question, wrong) is not None


def test_a_condition_of_the_document_is_in_the_sentence_or_the_question() -> None:
    source = "사유는 확인한 서류와 잇고, 아직 확인하지 못한 사유는 미확인으로 적는다."
    text = "사유를 미확인으로 적습니다."
    assert judged(source, "사유가 확인되지 않은 서류는 어떻게 넘겨?", text) is None
    assert judged(source, "서류의 사유는 어떻게 적어?", text) is not None
    assert judged(source, "서류의 사유는 어떻게 적어?", "아직 확인하지 못한 사유는 미확인으로 적습니다.") is None


def test_a_reason_is_given_only_when_the_question_asks_why() -> None:
    text = "같은 서류가 두 번 접수될 수 있기 때문에 처리 여부를 먼저 확인합니다."
    assert judged(SENT, "다시 접수하는 방법 알려 줘", text) is not None


def test_a_limit_the_document_does_not_set_is_dropped() -> None:
    question = "FORM_READ는 어떤 조회를 허용하나요?"
    assert judged(FORM, question, "FORM_READ는 접수 서류의 조회를 허용합니다.") is None
    assert judged(FORM, question, "FORM_READ는 접수 서류의 조회만 허용합니다.") is not None
    assert judged("FORM_READ는 접수 서류의 조회만 허용한다.", question, "FORM_READ는 접수 서류의 조회만 허용합니다.") is None


def test_unconfirmed_is_not_said_when_the_document_says_confirmed() -> None:
    assert judged("확인된 서류를 표시한다.", "서류는 어떻게 표시돼?", "미확인된 서류를 표시합니다.") is not None
