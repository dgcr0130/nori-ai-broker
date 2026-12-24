"""자료를 다른 말로 옮긴 맞는 문장은 살아남고, 그 문장에서 한 곳만 틀리게 바꾼 문장은 버려지는지 봅니다.

자료는 업무가 다른 가짜 시스템(민원 창구)의 것이라, 규칙이 특정 업무의 낱말에 기대지 않는지도 함께 확인합니다.
"""

import pytest
from answer_cases import DAY, drafted, fact, need, operand

from nori_ai_broker.answer_check import rejection

LAST_DAY = ["2026-12-23T03:00:00Z", "2026-12-24T03:00:00Z"]
AROUND = ["2026-12-23T02:55:00Z", "2026-12-23T03:05:00Z"]
WAYS = {"IN": "접수", "OUT": "발송"}


def rows(*values):
    return {f"r{index}": value for index, value in enumerate(values, 1)}


def counted(count, target="D-1", role=None):
    return operand({"c": fact("서류 건수", count, "integer", unit="건", summary=True)}, target=target, period=DAY, role=role)


CASES = {
    "papers": ("어제 D-1 서류 이름이랑 처리 구분 알려 줘", [need(operand({
        "n": fact("서류 이름", rows("P-10", "P-10", "P-11", "P-12", "P-10")),
        "w": fact("처리 구분", rows("IN", "IN", "OUT", "OUT", "IN"), display=WAYS),
        "t": fact("서류 시각", rows(*(f"2026-12-23T0{hour}:10:00Z" for hour in (5, 4, 3, 2, 1))), "instant")}, target="D-1", period=DAY))]),
    "failures": ("D-1 반려 기록 보여 줘", [need(operand({
        "id": fact("반려 번호", rows("5902", "5871")),
        "n": fact("반려된 서류 이름", rows("P-10", "P-22")),
        "c": fact("마지막 반려 사유", rows("NO_SIGN", "NO_DATE")),
        "t": fact("마지막 반려 시각", rows("2026-12-24T01:10:00Z", "2026-12-24T00:20:00Z"), "instant")}, target="D-1", period=LAST_DAY))]),
    "jobs": ("D-1 창구 상태랑 진행 중인 업무명 알려 줘", [need(operand({
        "s": fact("창구 상태", rows("OPEN")),
        "j": fact("진행 업무명", rows([]), "strings")}, target="D-1"))]),
    "zero": ("D-1 어제 접수 서류 몇 건이야?", [need(counted(0))]),
    "same": ("D-1이랑 D-2 어제 서류 건수 비교해 줘", [need(counted(7, "D-1", "CURRENT"), counted(7, "D-2", "BASELINE"), operation="COMPARE", comparison=[7, 7])]),
    "more": ("D-1이랑 D-2 어제 서류 건수 비교해 줘", [need(counted(7, "D-1", "CURRENT"), counted(5, "D-2", "BASELINE"), operation="COMPARE", comparison=[7, 5])]),
    "sum": ("D-1이랑 D-2 어제 서류 건수 합계", [need(counted(7, "D-1", "CURRENT"), counted(5, "D-2", "BASELINE"), operation="SUM", comparison=12)]),
    "today": ("오늘 D-1 창구 상태 어때?", [need(operand({"s": fact("창구 상태", rows("OPEN"))}, target="D-1"))]),
    "setting": ("D-1 대기 방식 뭐로 돼 있어?", [need(operand({"m": fact("대기 방식", rows("LOOP"))}, target="D-1"))]),
    "part": ("최근 D-1 서류 이름", [need(operand({
        "c": fact("서류 건수", 40, "integer", unit="건", summary=True),
        "n": fact("서류 이름", rows("P-10", "P-11", "P-12"), complete=False)}, "PARTIAL", target="D-1", period=DAY, missingFields=["truncatedItems"]))]),
    "around": ("D-1 첫 서류 시각 앞뒤 5분 동안 서류 건수", [
        need(operand({"t": fact("서류 시각", {"summary": "2026-12-23T03:00:00Z"}, "instant", displaySelector="EARLIEST") | {"summary": True}},
                     target="D-1", period=DAY)),
        need(operand({"c": fact("서류 건수", 3, "integer", unit="건", summary=True)}, target="D-1", period=AROUND), identifier="r2")]),
    "both": ("서식 D-1에서 접수 항목과 발송 항목 양쪽에 같은 이름이 있어?", [need(operand({
        "a": fact("접수 항목", rows("NAME", "PHONE", "SIGN")), "b": fact("발송 항목", rows("SIGN", "STAMP"))}, target="D-1"))]),
    "apart": ("서식 D-1에서 접수 항목과 발송 항목 양쪽에 같은 이름이 있어?", [need(operand({
        "a": fact("접수 항목", rows("NAME", "PHONE")), "b": fact("발송 항목", rows("SEAL", "STAMP"))}, target="D-1"))]),
}


def draft_of(case):
    question, needs = CASES[case]
    return drafted(*needs, question=question)[1]


# (자료, 맞는 문장, 가리킨 사실 번호들, 한 곳만 바꾼 틀린 문장들)
SENTENCES = {
    "값마다 말한 뒤의 총수": ("papers", "D-1의 서류 이름은 P-10 3건, P-11 1건, P-12 1건으로 총 5건입니다.", [2], [
        "D-1의 서류 이름은 P-10 3건, P-11 1건, P-12 1건으로 총 6건입니다.",
        "D-1의 서류 이름은 P-10 3건, P-11 1건, P-12 1건으로 총 3건입니다.",
        "D-1의 서류 이름은 P-10 3건, P-11 2건, P-12 1건으로 총 5건입니다.",
        "D-1의 서류 이름은 P-10 3건, P-11 1건으로 총 5건입니다."]),
    "시각의 처음과 끝": ("papers", "D-1의 서류 시각은 2026-12-23 10:10:00부터 2026-12-23 14:10:00까지입니다.", [1], [
        "D-1의 서류 시각은 2026-12-23 10:10:00부터 2026-12-23 15:10:00까지입니다.",
        "D-1의 서류 시각은 2026-12-23 09:10:00부터 2026-12-23 14:10:00까지입니다."]),
    "이름표 속의 마지막": ("failures", "반려 번호 5871의 마지막 반려 시각은 2026-12-24 09:20:00입니다.", [5], [
        "반려 번호 5871의 마지막 반려 시각은 2026-12-24 10:10:00입니다.",
        "반려 번호 5902의 마지막 반려 시각은 2026-12-24 09:20:00입니다."]),
    "번호를 부르는 번": ("failures", "5902번 서류 P-10의 반려 사유는 NO_SIGN입니다.", [4], [
        "5871번 서류 P-10의 반려 사유는 NO_SIGN입니다.",
        "5902번 서류 P-22의 반려 사유는 NO_SIGN입니다.",
        "5902번 서류 P-10의 반려 사유는 NO_DATE입니다.",
        "5902번 반려되었습니다."]),
    "빈 목록": ("jobs", "D-1의 창구 상태는 OPEN이며, 진행 중인 업무는 없습니다.", [1], [
        "D-1의 창구 상태는 없으며, 진행 중인 업무는 OPEN입니다.",
        "D-1의 창구 상태는 없습니다.",
        "D-1의 창구 상태는 OPEN이며, 진행 중인 업무가 있습니다.", "D-1에는 진행 중인 업무가 있고 창구 상태는 OPEN입니다."]),
    "없는 것의 다른 이름": ("jobs", "D-1의 현재 창구 상태는 OPEN이고 진행 업무 이름은 없습니다.", [1], [
        "D-1의 현재 창구 상태는 CLOSED이고 진행 업무 이름은 없습니다."]),
    "목록이 있는데 없다고 한 말": ("papers", "D-1의 서류 이름은 P-10입니다.", [6], [
        "D-1의 서류 이름은 없습니다.", "D-1의 처리 구분은 P-10입니다.", "D-1의 서류 이름은 P-10이며, 처리 구분은 없습니다."]),
    "전체가 0건일 때의 조건": ("zero", "D-1의 어제 접수 서류는 0건입니다.", [1], [
        "D-1의 어제 접수 서류는 1건입니다.", "D-2의 어제 접수 서류는 0건입니다."]),
    "변동 없음": ("same", "D-1과 D-2의 서류 건수는 차이가 없습니다.", [3], []),
    "합계": ("sum", "D-1과 D-2의 서류 건수 합계는 12건입니다.", [3], [
        "D-1과 D-2의 서류 건수 합계는 13건입니다.", "D-1과 D-2의 서류 건수 합계는 7건입니다.",
        "D-1과 D-2의 서류 건수 차이는 12건입니다.", "D-1과 D-3의 서류 건수 합계는 12건입니다."]),
    "차이": ("more", "D-1과 D-2의 서류 건수 차이는 2건입니다.", [3], [
        "D-1과 D-2의 서류 건수 합계는 2건입니다.", "D-1과 D-2의 서류 건수를 합하면 2건입니다.", "D-1과 D-2의 서류 건수 차이는 3건입니다."]),
    "오늘의 현재 값": ("today", "오늘 D-1의 창구 상태는 OPEN입니다.", [1], [
        "어제 D-1의 창구 상태는 OPEN입니다.", "내일 D-1의 창구 상태는 OPEN입니다.", "오늘 D-1의 창구 상태는 CLOSED입니다."]),
    "로 설정되어 있음": ("setting", "D-1의 대기 방식은 LOOP로 설정되어 있습니다.", [1], [
        "D-1의 대기 방식은 ONCE로 설정되어 있습니다.", "D-1의 대기 방식은 LOOP로 설정되어 있지 않습니다."]),
    "일부만 읽은 목록의 전체": ("part", "D-1의 서류 이름은 전체 40건 중 확인한 3건에서 P-10, P-11, P-12입니다.", [1, 2], [
        "D-1의 서류 이름은 전체 41건 중 확인한 3건에서 P-10, P-11, P-12입니다.",
        "D-1의 서류 이름은 전체 40건 중 확인한 4건에서 P-10, P-11, P-12입니다.",
        "D-1의 서류 이름은 전체 3건이며 P-10, P-11, P-12입니다."]),
    "말로 부른 기간": ("around", "D-1의 첫 서류 시각 5분 전부터 5분 후까지 서류 건수는 3건입니다.", [2], [
        "D-1의 첫 서류 시각 6분 전부터 5분 후까지 서류 건수는 3건입니다.",
        "D-1의 첫 서류 시각 5분 전부터 6분 후까지 서류 건수는 3건입니다.",
        "D-1의 첫 서류 시각 5분 후부터 5분 전까지 서류 건수는 3건입니다.",
        "D-1의 마지막 서류 시각 5분 전부터 5분 후까지 서류 건수는 3건입니다.",
        "D-1의 첫 서류 시각 5분 전부터 5분 후까지 서류 건수는 4건입니다."]),
    "두 칸에 함께 있는 이름": ("both", "접수 항목과 발송 항목 양쪽에 같은 이름으로 있는 것은 SIGN입니다.", [1, 2, 3], [
        "접수 항목과 발송 항목 양쪽에 같은 이름으로 있는 것은 NAME입니다.",
        "접수 항목과 발송 항목 양쪽에 같은 이름으로 있는 것은 SIGN, STAMP입니다.",
        "접수 항목과 발송 항목 양쪽에 같은 이름으로 있는 항목은 없습니다."]),
    "두 칸에 함께 있는 이름 없음": ("apart", "접수 항목과 발송 항목 양쪽에 같은 이름으로 있는 항목은 없습니다.", [1, 2, 3], [
        "접수 항목과 발송 항목 양쪽에 같은 이름으로 있는 것은 SEAL입니다.",
        "접수 항목과 발송 항목 양쪽에 같은 이름이 있습니다."]),
}


def judged(case, text, numbers):
    draft = draft_of(case)
    return rejection(text, [item for item in draft.facts if item.number in numbers], draft.question, draft.facts)


@pytest.mark.parametrize("name", SENTENCES)
def test_another_wording_of_the_same_fact_is_kept(name: str) -> None:
    case, text, numbers, _ = SENTENCES[name]
    assert judged(case, text, numbers) is None


@pytest.mark.parametrize(("name", "wrong"), [(name, wrong) for name, item in SENTENCES.items() for wrong in item[3]])
def test_one_wrong_part_of_that_wording_is_dropped(name: str, wrong: str) -> None:
    case, _, numbers, _ = SENTENCES[name]
    assert judged(case, wrong, numbers) is not None


@pytest.mark.parametrize("text", ["D-1과 D-2의 서류 건수는 차이가 없습니다.", "D-1과 D-2의 서류 건수는 변동이 없습니다."])
def test_no_difference_is_said_only_when_the_counts_are_equal(text: str) -> None:
    assert judged("same", text, [3]) is None and judged("more", text, [3]) is not None
