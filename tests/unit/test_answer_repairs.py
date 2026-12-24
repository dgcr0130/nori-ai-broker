"""맞는데 버려지던 문장이 살아남고, 그 문장을 틀리게 바꾼 것은 여전히 버려지는지 봅니다. 값과 이름은 모두 가짜입니다."""

import json

import pytest
from answer_cases import DAY, JOB, answered, document, drafted, fact, gathered, need, number, operand
from test_model_sentences import LAST_DAY, changed, cited_by, counted, judged, rows

from nori_ai_broker.answers import CLOSEST_DOCUMENTS, _sent_count, restyled_result, writing_input


def table(question, columns, target="EQP-A", **extra):
    """`columns`는 {이름표: (자료형, 값들, 나머지 선택)}입니다."""
    facts = {f"f{index}": fact(label, rows(*values), kind, **options) for index, (label, (kind, values, options)) in enumerate(columns.items())}
    return question, need(operand(facts, target=target, **extra))


def log(body, question, target="EQP-A"):
    return table(question, {"에러 내용": ("string", [body], {}), "에러 발생 시각": ("instant", ["2026-12-24T01:01:11Z"], {})}, target)


def orders(first, second):
    return table("주문 처리 왜 실패했어?", {
        "에러 내용": ("string", [f"ERROR WorkOrderService - work order rejected orderId=WO-1 cause={first}", f"ERROR WorkOrderService - {second}"], {}),
        "에러 발생 시각": ("instant", ["2026-12-24T00:12:01Z", "2026-12-24T00:15:44Z"], {})})


def reasons(label, *codes):
    return table("DLQ에 왜 쌓였어? 몇 건이야", {label: ("string", codes, {}), "DLQ 발생 시각": (
        "instant", [f"2026-12-23T2{index}:10:00Z" for index in range(len(codes))], {})})


def deploys(*versions):
    return table("최근 배포 이력", {
        "배포 버전": ("string", versions, {}), "배포 결과": ("string", ["S", "F", "S"], {"display": {"S": "성공", "F": "실패"}}),
        "배포 시각": ("instant", ["2026-12-22T05:00:00Z", "2026-12-20T05:00:00Z", "2026-12-01T05:00:00Z"], {})})


def ports():
    return table("포트 상태와 캐리어 상태", {"포트 ID": ("string", ["LP01", "LP02"], {}), "포트 상태": ("string", ["IN_SERVICE", "OUT_OF_SERVICE"], {}),
                                 "캐리어 상태": ("string", ["DOCKED", "EMPTY"], {})})


def spans(*durations, unit="ms", label="구간 걸린 시간", complete=True):
    names = [f"step-{letter}" for letter in "abcdefghijklmnop"[:len(durations)]]
    status = {} if complete else {"status": "PARTIAL", "missingFields": ["truncatedItems"]}
    return table("어디서 느려졌어?", {
        "구간 서비스": ("string", ["tc-gateway" if index % 2 else "tc-business" for index in range(len(durations))], {"complete": complete}),
        "구간 작업 이름": ("string", names, {"complete": complete}), label: ("integer", list(durations), {"unit": unit, "complete": complete})}, **status)


def times(*stamps):
    return table("에러 보여줘", {"에러 발생 시각": ("instant", stamps, {}), "에러 코드": ("string", [f"E{index}" for index in range(len(stamps))], {})})


def compared(left, right, question="EQP-A가 EQP-B보다 통신이 적어?"):
    return question, need(counted(left, "EQP-A", "COMPARAND"), counted(right, "EQP-B", "BASELINE"), operation="COMPARE", comparison=[left, right])


def usage(positive, negative, label="사용 여부"):
    return table(f"{negative} 설비 알려줘", {label: ("string", ["A", "B"], {"display": {"A": positive, "B": negative}}),
                                       "설비 ID 목록": ("strings", [["EQP-1", "EQP-2", "EQP-3"], ["OLD-1", "OLD-2"]], {})})


ERRORS = ("2026-12-24T01:01:11Z", "2026-12-24T01:02:11Z", "2026-12-24T01:03:11Z")
SENTENCES = [
    # 1. 원인 말
    (log("send failed eqp=EQP-A reason=timeout after 3000ms", "메시지 왜 실패했어?"), "EQP-A 메시지는 3000ms 후 타임아웃으로 인해 실패했습니다.", ["timeout"],
     ["EQP-A 메시지는 5000ms 후 타임아웃으로 인해 실패했습니다.", "EQP-A 메시지는 연결 거절로 인해 실패했습니다.", "EQP-A 메시지는 타임아웃으로 인해 성공했습니다."]),
    (log("publish rejected eqp=EQP-A cause=queue full size 128", "발행 왜 실패했어?"), "EQP-A의 발행이 거절된 이유는 대기열이 가득 찼기 때문입니다.", ["queue"],
     ["EQP-A의 발행이 거절된 이유는 권한이 없기 때문입니다.", "EQP-A의 발행이 거절된 이유는 대기열이 비었기 때문입니다."]),
    (log("send failed eqp=EQP-A code 7 retry later", "왜 실패했어?"), "EQP-A의 전송이 실패했습니다.", ["code 7"],
     ["EQP-A의 전송이 코드 7로 인해 실패했습니다.", "EQP-A의 전송 실패 원인은 코드 7입니다.", "EQP-A의 전송 실패 이유는 재시도입니다."]),
    # 2. 원문의 업무 낱말
    (orders("duplicate lot LOT-2291", "connection refused: redis:6379"), "주문 처리 실패 원인은 중복 로트와 연결 거절입니다.", [["cause="], ["refused"]],
     ["주문 처리 실패 원인은 권한 부족과 연결 거절입니다.", "설비 정지 원인은 중복 로트와 연결 거절입니다.", "주문 처리 실패 원인은 중복 로트와 디스크 부족입니다."]),
    (orders("invalid carrier CR-7", "session expired"), "주문 처리 실패 이유는 잘못된 캐리어와 세션 만료입니다.", [["cause="], ["expired"]],
     ["주문 처리 실패 이유는 중복 캐리어와 세션 만료입니다.", "주문 처리 실패 이유는 잘못된 캐리어와 세션 시작입니다."]),
    # 3. 이름표가 이유인 값
    (reasons("DLQ 사유 코드", "PARSE_ERROR", "PARSE_ERROR", "HANDLER_FAILED"), "쌓인 이유는 PARSE_ERROR가 2건, HANDLER_FAILED가 1건입니다.", ["사유 코드별"],
     ["쌓인 이유는 PARSE_ERROR가 1건, HANDLER_FAILED가 2건입니다.", "쌓인 이유는 TIMEOUT이 2건, HANDLER_FAILED가 1건입니다."]),
    (reasons("DLQ 원인 코드", "NO_ROUTE", "NO_ROUTE", "EXPIRED"), "쌓인 원인은 NO_ROUTE가 2건, EXPIRED가 1건입니다.", ["원인 코드별"],
     ["쌓인 원인은 NO_ROUTE가 3건입니다.", "쌓인 원인은 EXPIRED가 2건, NO_ROUTE가 1건입니다."]),
    (reasons("DLQ 처리 단계", "DECODE", "DECODE", "HANDLE"), "처리 단계는 DECODE가 2건, HANDLE이 1건입니다.", ["단계별"],
     ["쌓인 이유는 DECODE가 2건, HANDLE이 1건입니다.", "DECODE 때문에 2건이 쌓였습니다."]),
    # 4. 제 값을 가진 이름표
    (deploys("1.4.2", "1.4.1", "1.3.9"), "가장 최근 배포는 2026-12-22 14:00:00에 버전 1.4.2가 성공했습니다.", ["가장 최근("],
     ["가장 최근 배포는 2026-12-22 14:00:00에 버전 1.4.1이 성공했습니다.", "가장 최근 배포는 2026-12-22 14:00:00에 버전 1.4.2가 실패했습니다.",
      "가장 이른 배포는 2026-12-22 14:00:00에 버전 1.4.2가 성공했습니다."]),
    (deploys("R7", "R6", "R5"), "가장 이른 배포는 2026-12-01 14:00:00에 버전 R5가 성공했습니다.", ["가장 이른("],
     ["가장 최근 배포는 2026-12-01 14:00:00에 버전 R5가 성공했습니다.", "가장 이른 배포는 2026-12-20 14:00:00에 버전 R5가 성공했습니다."]),
    (ports(), "LP01의 포트 상태는 IN_SERVICE이고 캐리어 상태는 DOCKED입니다.", ["포트 ID LP01"],
     ["LP01의 포트 상태는 DOCKED이고 캐리어 상태는 IN_SERVICE입니다.", "LP01의 캐리어 상태는 IN_SERVICE이고 DOCKED 포트입니다.",
      "LP01은 포트 상태가 DOCKED인 포트로 캐리어 상태는 IN_SERVICE입니다.", "LP01은 DOCKED 포트 상태이고 IN_SERVICE 캐리어 상태입니다.", "LP01은 포트가 DOCKED입니다."]),
    (spans(5120, 4890, 35), "tc-business 서비스의 step-a 작업이 5120 ms로 가장 느렸습니다.", ["가장 긴 값"],
     ["tc-business 서비스의 step-c 작업이 5120 ms로 가장 느렸습니다.", "tc-business 서비스의 step-a 작업이 5120 ms로 가장 빨랐습니다.",
      "tc-gateway 서비스의 step-a 작업이 5120 ms로 가장 느렸습니다."]),
    # 5. 처음부터 끝까지
    (times(*ERRORS), "에러는 2026-12-24 10:01:11부터 10:03:11까지 3번 발생했습니다.", ["전체 3건"],
     ["에러는 2026-12-24 10:01:11부터 10:02:11까지 3번 발생했습니다.", "에러는 2026-12-24 10:02:11부터 10:03:11까지 3번 발생했습니다.",
      "에러는 2026-12-24 10:03:11부터 10:01:11까지 3번 발생했습니다.", "에러는 2026-12-24 10:01:11부터 10:03:11까지 2번 발생했습니다."]),
    # 6. 방향만 답한 비교
    (compared(389, 412), "네, EQP-A가 EQP-B보다 통신이 적습니다.", ["더 적"],
     ["아니요, EQP-A가 EQP-B보다 통신이 적습니다.", "네, EQP-A가 EQP-B보다 통신이 많습니다.", "네, EQP-B가 EQP-A보다 통신이 적습니다.", "EQP-A와 EQP-B의 통신이 같습니다."]),
    (compared(9, 4, "EQP-B가 EQP-A보다 통신이 많아?"), "아니요, EQP-B가 EQP-A보다 통신이 적습니다.", ["더 많"],
     ["네, EQP-B가 EQP-A보다 통신이 많습니다.", "네, EQP-B가 EQP-A보다 통신이 적습니다.", "아니요, EQP-A가 EQP-B보다 통신이 적습니다."]),
    # 7. 한쪽을 품은 반대 상태
    (usage("사용", "사용 안 함"), "사용 안 하는 설비는 OLD-1, OLD-2입니다.", ["사용 안 함, 설비"],
     ["사용하는 설비는 OLD-1, OLD-2입니다.", "사용 안 하는 설비는 EQP-1, EQP-2입니다."]),
    (usage("사용", "사용 안 함"), "사용하지 않는 설비는 OLD-1, OLD-2입니다.", ["사용 안 함, 설비"], ["사용 중인 설비는 OLD-1, OLD-2입니다.", "사용 설비는 OLD-1, OLD-2입니다."]),
    (usage("사용", "사용 안 함"), "사용하는 설비는 EQP-1, EQP-2, EQP-3입니다.", ["사용 여부 사용, 설비"],
     ["사용 안 하는 설비는 EQP-1, EQP-2, EQP-3입니다.", "사용하지 않는 설비는 EQP-1, EQP-2, EQP-3입니다."]),
    (usage("등록됨", "등록되지 않음", "등록 상태"), "등록되지 않은 설비는 OLD-1, OLD-2입니다.", ["등록되지 않음, 설비"],
     ["등록된 설비는 OLD-1, OLD-2입니다.", "등록되지 않은 설비는 EQP-1, EQP-2입니다."]),
    (usage("등록됨", "등록되지 않음", "등록 상태"), "등록된 설비는 EQP-1, EQP-2, EQP-3입니다.", ["등록됨, 설비"],
     ["등록되지 않은 설비는 EQP-1, EQP-2, EQP-3입니다.", "등록 안 된 설비는 EQP-1, EQP-2, EQP-3입니다.", "미등록 설비는 EQP-1, EQP-2, EQP-3입니다."]),
    (usage("등록됨", "등록되지 않음", "등록 상태"), "미등록 설비는 OLD-1, OLD-2입니다.", ["등록되지 않음, 설비"],
     ["미등록 설비는 EQP-1, EQP-2입니다.", "등록 설비는 OLD-1, OLD-2입니다."]),
    (table("격리된 설비 알려줘", {"격리 설비 ID": ("string", ["Q-1", "Q-2"], {}), "격리 사유": ("string", ["TIMEOUT", "OVERFLOW"], {}),
                            "격리 상태": ("string", ["HELD", "OPEN"], {})}), "Q-1의 격리 이유는 TIMEOUT입니다.", ["격리 설비 ID Q-1"],
     ["Q-1의 격리 이유는 HELD입니다.", "HELD 때문에 Q-1이 격리되었습니다.", "Q-1의 격리 이유는 OVERFLOW입니다.", "TIMEOUT인 이유는 HELD입니다."]),
    (usage("활성", "비활성", "활성 상태"), "비활성 설비는 OLD-1, OLD-2입니다.", ["비활성, 설비"],
     ["활성 설비는 OLD-1, OLD-2입니다.", "비활성 설비는 EQP-1, EQP-2입니다."]),
    (usage("활성", "비활성", "활성 상태"), "활성 설비는 EQP-1, EQP-2, EQP-3입니다.", ["활성 상태 활성, 설비"],
     ["비활성 설비는 EQP-1, EQP-2, EQP-3입니다.", "활성 설비는 OLD-1, OLD-2입니다."]),
    (usage("정상", "비정상", "점검 결과"), "비정상 설비는 OLD-1, OLD-2입니다.", ["비정상, 설비"],
     ["정상 설비는 OLD-1, OLD-2입니다.", "비정상 설비는 EQP-1, EQP-2, EQP-3입니다."]),
    (usage("연결됨", "연결 안 됨", "연결 상태"), "연결 안 된 설비는 OLD-1, OLD-2입니다.", ["연결 안 됨, 설비"],
     ["연결된 설비는 OLD-1, OLD-2입니다.", "연결되어 있는 설비는 OLD-1, OLD-2입니다.", "연결 중인 설비는 OLD-1, OLD-2입니다."]),
    (usage("연결됨", "연결 안 됨", "연결 상태"), "연결된 설비는 EQP-1, EQP-2, EQP-3입니다.", ["연결됨, 설비"],
     ["연결 안 된 설비는 EQP-1, EQP-2, EQP-3입니다.", "연결되지 않은 설비는 EQP-1, EQP-2, EQP-3입니다."]),
]


@pytest.mark.parametrize(("case", "right", "words", "wrong"), SENTENCES, ids=[str(index) for index in range(len(SENTENCES))])
def test_a_right_sentence_is_kept_and_its_changes_are_dropped(case: tuple, right: str, words: list, wrong: list[str]) -> None:
    question, item = case
    _, draft = drafted(item, question=question)
    cited = cited_by(draft, words)
    assert judged(draft, right, cited) is None
    assert len(wrong) >= 2 and {text for text in wrong if judged(draft, text, cited) is None} == set()


DOCUMENTS = [
    # 8. 조건을 말하는 과거형
    ("비밀번호를 잊어버렸는데 어떻게 해?", "아이디 확인이나 비밀번호 초기화는 운영 관리자에게 직접 요청한다.", "비밀번호를 잊어버렸다면 운영 관리자에게 직접 요청해야 합니다.",
     ["비밀번호 초기화를 운영 관리자에게 직접 요청했습니다.", "비밀번호를 잊어버렸다면 운영 관리자에게 요청하지 않습니다.", "비밀번호를 잊어버렸다면 화면에서 새 계정을 만듭니다."]),
    ("배포가 실패했을 때는?", "배포가 실패하면 이력에서 오류 내용을 확인한다.", "배포가 실패했을 때는 이력에서 오류 내용을 확인합니다.",
     ["배포가 실패해 이력에서 오류 내용을 확인했습니다.", "배포가 실패했을 때는 이력에서 오류 내용을 확인하지 않습니다."]),
    # 9. 단정을 약하게 하는 말
    ("Gateway가 Ready가 아니면 장애야?", "대기 Pod와 실제 장애를 구별한다. Ready 해제만으로 정상 대기라고 단정하지 않는다.",
     "Ready가 아니면 반드시 장애라고 단정할 수 없습니다.",
     ["Ready가 아니면 반드시 장애라고 단정합니다.", "Ready가 아니면 반드시 재시작해야 합니다.", "Ready가 아니면 반드시 Pod를 삭제하지 않아야 합니다."]),
    ("카드가 붉으면 고장이야?", "붉은 카드와 실제 고장을 구분한다. 색만 보고 고장이라고 판단하지 않는다.", "카드가 붉다고 무조건 고장이라고 판단할 수는 없습니다.",
     ["카드가 붉으면 무조건 고장이라고 판단합니다.", "카드가 붉으면 무조건 전원을 꺼야 합니다."]),
]


@pytest.mark.parametrize(("question", "body", "right", "wrong"), DOCUMENTS)
def test_a_right_document_sentence_is_kept(question: str, body: str, right: str, wrong: list[str]) -> None:
    _, draft = drafted(document(body), question=question, document=True)
    assert judged(draft, right, draft.facts) is None
    assert {text for text in wrong if judged(draft, text, draft.facts) is None} == set()


# 10. 가장 크고 작은 행

def texts(case):
    return [item.text for item in drafted(case[1], question=case[0])[1].facts]


def test_the_largest_and_smallest_rows_are_facts() -> None:
    facts = texts(spans(5120, 4890, 35))
    assert "가장 긴 값(구간 걸린 시간 기준): 구간 서비스 tc-business, 구간 작업 이름 step-a, 구간 걸린 시간 5120 ms" in facts
    assert "가장 짧은 값(구간 걸린 시간 기준): 구간 서비스 tc-business, 구간 작업 이름 step-c, 구간 걸린 시간 35 ms" in facts
    assert any(text.startswith("가장 큰 값(구간 건수 기준): ") and text.endswith("구간 건수 9건") for text in texts(spans(9, 4, unit="건", label="구간 건수")))


def test_the_largest_row_is_a_fact_when_the_rows_have_no_name() -> None:
    question, item = table("어디서 느려졌어?", {"구간 작업 이름": ("string", ["send", "send", "poll"], {}), "구간 걸린 시간": ("integer", [7, 90, 30], {"unit": "ms"})})
    results, draft = drafted(item, question=question)
    longest = next(entry for entry in draft.facts if entry.text == "가장 긴 값(구간 걸린 시간 기준): 구간 작업 이름 send, 구간 걸린 시간 90 ms")
    assert judged(draft, "send 작업이 90 ms로 가장 느렸습니다.", [longest]) is None
    assert judged(draft, "send 작업이 7 ms로 가장 느렸습니다.", [longest]) is not None
    assert "- 작업 이름 send, 걸린 시간 90 ms" in answered(results, draft)[0].assistant_text


def test_rows_with_the_same_edge_are_told_together() -> None:
    assert "가장 긴 값(구간 걸린 시간 기준): 90 ms인 구간 2건(step-a, step-c)" in texts(spans(90, 5, 90))
    many = texts(spans(*[90] * 11, 5))
    assert "가장 긴 값(구간 걸린 시간 기준): 90 ms인 구간 11건" in many


@pytest.mark.parametrize("case", [spans(7, 7, 7), spans(9), spans(9, 4, unit="integer"), spans(9, 4, complete=False)],
                         ids=["같은 값", "한 행", "단위 없음", "일부만 읽음"])
def test_no_edge_is_told_without_a_ground(case: tuple) -> None:
    assert not any(text.startswith("가장") for text in texts(case))
    _, draft = drafted(case[1], question=case[0])
    assert judged(draft, "step-a 작업이 가장 느렸습니다.", [draft.facts[-1]]) is not None


RANKED = [
    (spans(5120, 4890, 35), "step-a 작업이 5120 ms로 가장 오래 걸렸습니다.", ["가장 긴"]),
    (spans(5120, 4890, 35), "가장 빠른 작업은 step-c이고 35 ms입니다.", ["가장 짧은"]),
    (spans(5120, 4890, 35), "step-a가 5120 ms로 가장 느렸고, step-c가 35 ms로 가장 빨랐습니다.", [["가장 긴"], ["가장 짧은"]]),
    (spans(90, 5, 90), "step-a와 step-c가 90 ms로 가장 느렸습니다.", ["가장 긴"]),
    (spans(12, 4, 30, unit="건", label="구간 처리 건수"), "처리 건수가 가장 많은 작업은 step-c이고 30건입니다.", ["가장 큰"]),
    (spans(12, 4, 30, unit="대", label="구간 설비 대수"), "설비가 가장 적은 작업은 step-b이고 4대입니다.", ["가장 작은"]),
]


@pytest.mark.parametrize(("case", "right", "words"), RANKED)
def test_a_ranked_sentence_is_kept_and_every_change_is_dropped(case: tuple, right: str, words: list) -> None:
    _, draft = drafted(case[1], question=case[0])
    cited = cited_by(draft, words)
    assert judged(draft, right, cited) is None
    wrong = changed(draft, right, cited)
    for first, second in (("느렸", "빨랐"), ("빠른", "느린"), ("오래 걸렸", "빨리 끝났"), ("많은", "적은"), ("적은", "많은"), ("가장", "두 번째로"), ("step-a와 step-c", "step-a")):
        if first in right:
            wrong[right.replace(first, second)] = "순위"
    assert len(wrong) >= 4 and {text: why for text, why in wrong.items() if judged(draft, text, cited) is None} == {}


def test_a_rank_is_not_taken_from_a_plain_row_or_another_number() -> None:
    _, draft = drafted(spans(5120, 4890, 35)[1], question="제일 오래 걸린 작업 하나만")
    row = draft.facts[number(draft, "step-b", "4890 ms") - 1]
    for text in ("step-b 작업이 4890 ms로 제일 오래 걸렸습니다.", "step-b 작업이 4890 ms로 두 번째로 오래 걸렸습니다."):
        assert judged(draft, text, [row]) is not None
    longest = next(item for item in draft.facts if item.text.startswith("가장 긴"))
    assert judged(draft, "step-a 작업이 5120 ms로 제일 오래 걸렸습니다.", [longest]) is None
    assert judged(draft, "step-b 작업이 4890 ms로 가장 느렸습니다.", [longest, row]) is not None
    question, item = table("라인별 건수", {"라인 이름": ("string", ["L1", "L2"], {}), "에러 건수": ("integer", [9, 2], {"unit": "건"}),
                                     "경고 건수": ("integer", [1, 7], {"unit": "건"})})
    _, draft = drafted(item, question=question)
    errors = next(entry for entry in draft.facts if entry.text.startswith("가장 큰 값(에러"))
    assert judged(draft, "에러가 가장 많은 라인은 L1입니다.", [errors]) is None
    assert judged(draft, "경고가 가장 많은 라인은 L1입니다.", [errors]) is not None


def test_edges_are_sent_before_the_rows_when_the_input_is_short() -> None:
    durations = [1000 + index for index in range(12)]
    _, draft = drafted(spans(*durations)[1], question="어디서 느려졌어?")

    class Small:
        def prepare(self, data):
            if len(data["text"].encode()) > 1500:
                raise ValueError

    sent = json.loads(writing_input(draft, _sent_count(draft, [Small()], ValueError))["text"])["groups"][0]
    assert sent["notSent"] and any(item["text"].startswith("가장 긴 값") and "1011 ms" in item["text"] for item in sent["facts"])


# 11. 없는 것을 부르는 말

@pytest.mark.parametrize(("requested", "others", "expected"), [
    ({"e": "격리 설비 ID"}, {"r": "격리 사유", "t": "격리 시각"}, "EQP-A의 격리 설비는 없습니다(0건)."),
    ({"m": "에러 내용"}, {"t": "에러 발생 시각", "n": "에러 건수"}, "EQP-A의 에러는 없습니다(0건)."),
    ({"r": "격리 사유"}, {"e": "격리 설비 ID"}, "EQP-A의 격리 설비는 없습니다(0건)."),
    ({"i": "설비 등록 IP", "p": "설비 등록 포트"}, {}, "EQP-A의 설비 등록 IP·설비 등록 포트는 없습니다(0건)."),
    ({"t": "데모 실행 생성 시각"}, {"i": "데모 실행 ID", "s": "데모 실행 상태"}, "EQP-A의 데모 실행은 없습니다(0건)."),
    ({"s": "관측 운영 상태"}, {"l": "현재 LOT 상태"}, "EQP-A의 관측 운영 상태는 없습니다(0건)."),
])
def test_what_is_missing_is_named_naturally(requested: dict, others: dict, expected: str) -> None:
    results, draft = drafted(need(operand({}, "EMPTY"), requested=list(requested)), labels=requested | others)
    built, _ = answered(results, draft)
    assert built.assistant_text == expected and built.result_status == "EMPTY"


# 12·13. 문서

GUIDE = ("「등록」 카드에서 설비를 고른다.", "「배포」를 누르고 결과를 확인한다.")
NOTHING = "제공된 자료에는 배포 취소에 대한 정보가 없습니다."


def test_a_document_without_the_answer_is_shown_as_the_closest_one() -> None:
    results, draft = drafted(document(*GUIDE, title="배포 안내"), question="배포 취소는 어떻게 해?", document=True)
    built, reasons = answered(results, draft, (NOTHING, [1, 2]))
    assert reasons == ["NO_ANSWER"] and built.result_status == "PARTIAL"
    assert built.assistant_text == (
        f"{CLOSEST_DOCUMENTS}\n문서에는 ‘{GUIDE[0]}’라고 적혀 있습니다.[1]\n문서에는 ‘{GUIDE[1]}’라고 적혀 있습니다.[2]")
    saved = {"answer": built.payload["answer"], "evidence": [dict(item) for item in built.evidence], "dependencies": built.source_dependencies}
    again = restyled_result(JOB, gathered() | {"restyled": "BRIEF", "restyledSnapshot": saved, "restyledScopes": []})
    assert again.assistant_text == built.assistant_text.replace("\n", " ") and again.result_status == "PARTIAL"


def test_a_short_rewrite_keeps_the_text_that_the_notice_announces() -> None:
    results, draft = drafted(document("\n".join(f"{index}. {body}" for index, body in enumerate(GUIDE, 1))), question="배포 취소는 어떻게 해?", document=True)
    built, _ = answered(results, draft, (NOTHING, [1]))
    assert built.assistant_text.startswith(CLOSEST_DOCUMENTS) and all(body in built.assistant_text for body in GUIDE)
    saved = {"answer": built.payload["answer"], "evidence": [dict(item) for item in built.evidence], "dependencies": built.source_dependencies}
    again = restyled_result(JOB, gathered() | {"restyled": "BRIEF", "restyledSnapshot": saved, "restyledScopes": []})
    assert all(body in again.assistant_text for body in GUIDE)


def test_only_the_nothing_found_sentence_is_left_out_when_another_answers() -> None:
    results, draft = drafted(document(*GUIDE), question="배포 취소는 어떻게 해?", document=True)
    built, _ = answered(results, draft, ("「배포」를 누르고 결과를 확인합니다.", [2]), (NOTHING, [1]))
    assert built.assistant_text == "「배포」를 누르고 결과를 확인합니다.[1]" and built.result_status == "SUCCESS"


def test_a_value_is_still_answered_when_the_document_has_no_answer() -> None:
    from types import SimpleNamespace

    from nori_ai_broker.answers import accepted_sentences, answer_draft, build_result

    value = need(operand({"c": fact("연결 상태", rows("ONLINE"))}))
    guide = document(*GUIDE) | {"id": "r2", "intent": "guide"}
    rules = SimpleNamespace(timezone="Asia/Seoul", aliases={}, intents={
        "sample": SimpleNamespace(outputs={}, target_type="device", document=False, mixed_rows=False, companions=()),
        "guide": SimpleNamespace(outputs={}, target_type=None, document=True, mixed_rows=False)})
    results = gathered(value, guide)
    draft = answer_draft(JOB, results, rules, "EQP-A 상태랑 배포 취소 방법", "2026-12-24T03:00:00Z")
    accepted, _ = accepted_sentences({"sentences": [{"text": "EQP-A의 연결 상태는 ONLINE입니다.", "facts": [1]}, {"text": NOTHING, "facts": [2]}]}, draft, draft)
    built = build_result(results, draft, accepted)
    assert "ONLINE" in built.assistant_text and CLOSEST_DOCUMENTS in built.assistant_text and built.result_status == "PARTIAL"
    assert built.assistant_text.index("ONLINE") < built.assistant_text.index(CLOSEST_DOCUMENTS) < built.assistant_text.index(GUIDE[0])


def test_a_sentence_the_document_itself_says_is_not_a_missing_answer() -> None:
    body = "설비 정보에는 시작 메뉴가 없다."
    built, reasons = answered(*drafted(document(body), question="시작 메뉴 어디 있어?", document=True), ("설비 정보에는 시작 메뉴가 없습니다.", [1]))
    assert reasons == [] and built.result_status == "SUCCESS"


def test_a_quote_stays_where_the_first_dropped_sentence_was() -> None:
    """문장과 인용을 모델이 쓴 순서대로 두므로, 같은 원문으로 쓴 문장이 뒤에 있어도 인용을 뒤로 옮기지 않습니다."""
    body = "「등록」 카드를 누른다. 설비를 체크한다. 「배포」를 누른다."
    results, draft = drafted(document(body), document=True)
    built, reasons = answered(results, draft, ("「삭제」를 누릅니다.", [1]), ("「등록」 카드를 누릅니다.", [1]), ("「초기화」를 누릅니다.", [1]), ("「배포」를 누릅니다.", [1]))
    assert len(reasons) == 2
    assert built.assistant_text == f"문서에는 ‘{body}’라고 적혀 있습니다.\n「등록」 카드를 누릅니다.\n「배포」를 누릅니다.[1]"


# 14. 목록 모양

def test_a_column_has_one_shape_in_a_list() -> None:
    question, item = table("에러 보여줘", {"에러 번호": ("string", ["E1", "E2"], {}), "에러 내용": ("string", ["x" * 200, "connection refused by peer"], {})})
    built, _ = answered(*drafted(item, question=question))
    assert "- E2\n    [내용]\n    connection refused by peer" in built.assistant_text


def test_korean_units_are_attached_and_blank_values_are_named() -> None:
    question, item = table("보여줘", {"라인 이름": ("string", ["L1", "L2", "L3"], {}), "설비 대수": ("integer", [3, 2, 2], {"unit": "대"}),
                                  "응답 시간": ("integer", [35, 40, 45], {"unit": "ms"}), "최근 오류": ("string", ["", "T3 timeout", " "], {})})
    results, draft = drafted(item, question=question)
    built, _ = answered(results, draft)
    assert "- L1: 설비 대수 3대, 응답 시간 35 ms, 최근 오류 값 없음" in built.assistant_text
    facts = [entry.text for entry in draft.facts]
    assert "라인 이름 L1, 설비 대수 3대, 응답 시간 35 ms, 최근 오류 값 없음" in facts
    assert "최근 오류별: T3 timeout 1건(L2), 값 없음 2건(L1, L3) / 전체 3건" in facts
    dropped = {entry.text: reason for entry in draft.facts if (reason := judged(draft, entry.text + "입니다.", [entry]))}
    assert dropped == {}
    first = next(entry for entry in draft.facts if entry.text.startswith("라인 이름 L1"))
    assert judged(draft, "L1에서 최근 오류가 발생했습니다.", [first]) is not None
    assert judged(draft, "L1의 설비 대수는 3대입니다.", [first]) is None


def test_edge_facts_copied_as_sent_are_kept() -> None:
    for case in (spans(5120, 4890, 35), spans(90, 5, 90), spans(9, 4, unit="건", label="구간 건수"), usage("사용", "사용 안 함")):
        _, draft = drafted(case[1], question=case[0])
        assert {entry.text: reason for entry in draft.facts if (reason := judged(draft, entry.text + "입니다.", [entry]))} == {}


# 요구가 여럿인 답의 순서

def _two_needs():
    """풀어 쓸 글이 있는 두 요구입니다."""
    papers = need(operand({"n": fact("서류 이름", rows("P-1", "P-2")), "m": fact("서류 메모", rows("send failed after 3000ms", "send failed after 5000ms")),
                           "t": fact("서류 시각", rows("2026-12-24T01:00:00Z", "2026-12-24T00:00:00Z"), "instant")}, target="D-1"), requested=["n", "m", "t"])
    return papers, need(operand({"s": fact("창구 로그", rows("desk opened by operator"))}, target="D-1"), identifier="r2")


def test_every_need_is_answered_in_the_order_it_was_asked() -> None:
    results, draft = drafted(*_two_needs(), question="D-1 서류 이름이랑 메모, 시각, 창구 로그 알려 줘")
    desk = next(item.number for item in draft.facts if "desk opened" in item.text)
    memo = next(item.number for item in draft.facts if item.row and "P-1" in item.text)
    # 모델이 뒤의 요구를 먼저 써도 질문 순서로 놓고, 목록은 그 요구의 문장 바로 뒤에 둡니다.
    first, second = "P-1은 3000ms 후 전송에 실패했습니다.", "D-1의 창구 로그는 desk opened by operator입니다."
    built, reasons = answered(results, draft, (second, [desk]), (first, [memo]))
    text = built.assistant_text
    assert reasons == [] and text.index(first) < text.index("10:00:00") < text.index(second)
    # 모델 문장이 없는 요구는 서버 문장이 그 자리에 옵니다.
    for sentence in ((second, [desk]), (first, [memo])):
        text = answered(results, draft, sentence)[0].assistant_text
        assert sentence[0] in text and text.index("P-1") < text.index("10:00:00") < text.index("desk opened"), text


def test_a_document_answer_stays_with_its_need() -> None:
    from types import SimpleNamespace

    from nori_ai_broker.answers import accepted_sentences, answer_draft, build_result

    guide = document(*GUIDE) | {"intent": "guide"}
    value = need(operand({"c": fact("연결 상태", rows("ONLINE"))}), identifier="r2")
    rules = SimpleNamespace(timezone="Asia/Seoul", aliases={}, intents={
        "sample": SimpleNamespace(outputs={}, target_type="device", document=False, mixed_rows=False, companions=()),
        "guide": SimpleNamespace(outputs={}, target_type=None, document=True, mixed_rows=False)})
    results = gathered(guide, value)
    draft = answer_draft(JOB, results, rules, "배포 취소 방법이랑 EQP-A 상태", "2026-12-24T03:00:00Z")
    state = next(item.number for item in draft.facts if "ONLINE" in item.text)
    accepted, _ = accepted_sentences({"sentences": [{"text": "EQP-A의 연결 상태는 ONLINE입니다.", "facts": [state]}, {"text": NOTHING, "facts": [1]}]}, draft, draft)
    text = build_result(results, draft, accepted).assistant_text
    assert text.index(CLOSEST_DOCUMENTS) < text.index(GUIDE[0]) < text.index(GUIDE[1]) < text.index("ONLINE")
