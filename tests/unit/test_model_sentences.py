"""27B가 실제로 쓴 문장과, 보낸 사실을 그대로 옮긴 문장이 살아남고 그 변형은 모두 버려지는지 봅니다.

문장은 실제 응답이고 조회 값과 이름은 모두 가짜입니다. 변형은 숫자, 다른 행이나 대상의 값, 반대 상태, 비교 방향을 바꿔 자동으로 만듭니다.
"""

import re

import pytest
from answer_cases import DAY, drafted, fact, need, operand

from nori_ai_broker.answer_check import rejection

LAST_DAY = ["2026-12-23T03:00:00Z", "2026-12-24T03:00:00Z"]
LINK = {"CONNECTED": "연결됨", "DISCONNECTED": "연결 끊김"}


def rows(*values):
    return {f"r{index}": value for index, value in enumerate(values, 1)}


def sent_error(index):
    return (f"2026-12-24 10:0{index}:11.123 ERROR [kafka-{index}] c.n.t.GatewayMessageHandler - send failed eqp=CMP_00{index} "
            "reason=timeout after 3000ms\n\tat com.nori.tc.gateway.Sender.send(Sender.java:88)")


def counted(count, target, role=None):
    return operand({"c": fact("통신 건수", count, "integer", unit="건", summary=True)}, target=target, period=DAY, role=role)


MESSAGES = ["S6F11", "S1F1", "S2F41", "S6F12"] * 3
CASES = {
    "demo": ("CMP_001 데모 실행들 상태 어떻게 돼?", [need(operand({
        "id": fact("데모 실행 ID", rows("run-a5a8a854", "run-77bc0012", "run-0f3d99e1", "run-c1d2aa07", "run-90ab44fe")),
        "st": fact("데모 실행 상태", rows("CANCELED", "COMPLETED", "CANCELED", "RUNNING", "COMPLETED")),
        "at": fact("데모 실행 생성 시각", rows(*(f"2026-12-2{day}T04:46:55Z" for day in range(5))), "instant")}, target="CMP_001"))], {}),
    "link": ("CMP_001 지금 연결돼 있나요?", [need(operand({
        "c": fact("연결 상태", rows("DISCONNECTED"), display=LINK),
        "l": fact("마지막 통신 시각", rows("2026-12-24T02:41:10Z"), "instant")}, target="CMP_001"))], {}),
    "errors": ("게이트웨이 에러 로그 보여줘", [need(operand({
        "n": fact("에러 건수", 4, "integer", unit="건", summary=True),
        "m": fact("에러 내용", rows(*map(sent_error, range(1, 5)))),
        "t": fact("에러 발생 시각", rows(*(f"2026-12-24T01:0{index}:11.123Z" for index in range(1, 5))), "instant")},
        target="tc-gateway", period=LAST_DAY, periodSource="DEFAULT"))], {"aliases": {"tc-gateway": ["게이트웨이"]}}),
    "no-errors": ("비즈니스 서버 어제 에러 있었어?", [need(operand({}, "EMPTY", target="tc-business", period=DAY), requested=["m"])],
                  {"labels": {"m": "에러 내용"}, "aliases": {"tc-business": ["비즈니스 서버"]}}),
    "why": ("CMP_001 메시지 왜 실패했어?", [need(operand({
        "m": fact("에러 내용", rows("send failed eqp=CMP_001 reason=timeout after 3000ms")),
        "t": fact("에러 발생 시각", rows("2026-12-24T01:01:11Z"), "instant")}, target="CMP_001", period=LAST_DAY))], {}),
    "messages": ("어제 CMP_001이 주고받은 통신 메시지 이름이랑 방향 알려줘", [need(operand({
        "m": fact("통신 메시지 이름", rows(*MESSAGES)),
        "d": fact("통신 방향", rows(*["RECEIVED", "SENT", "SENT", "SENT"] * 3), display={"RECEIVED": "수신", "SENT": "송신"}),
        "t": fact("통신 발생 시각", rows(*(f"2026-12-23T0{index % 9}:10:0{index % 9}Z" for index in range(12))), "instant")},
        target="CMP_001", period=DAY))], {}),
    "part": ("최근 10일 CMP_001 통신 메시지 이름", [need(operand({"m": fact("통신 메시지 이름", rows(*MESSAGES), complete=False)}, "PARTIAL",
        target="CMP_001", period=DAY, missingFields=["truncatedItems"]))], {}),
    "params": ("CMP_001 파라미터 뭐뭐 있고 값은?", [need(operand({
        "n": fact("파라미터 이름", rows("PRESSURE_MAX", "TEMP_SETPOINT", "GAS_FLOW", "password")),
        "v": fact("파라미터 값", rows("125", "350", "40 sccm", "[비공개]")),
        "a": fact("현재 적용 여부", rows(True, True, True, False), "boolean")}, target="CMP_001"))], {}),
    "param": ("CMP_001 PRESSURE_MAX 값 몇이야", [need(operand({
        "n": fact("파라미터 이름", rows("PRESSURE_MAX")), "v": fact("파라미터 값", rows("125"))}, target="CMP_001"))], {}),
    "ports": ("CMP_001 포트 상태 알려줘", [need(operand({
        "n": fact("포트 ID", rows("LP01", "LP02", "UP01", "UP02")),
        "s": fact("포트 상태", rows("IN_SERVICE", "OUT_OF_SERVICE", "IN_SERVICE", "IN_SERVICE")),
        "c": fact("캐리어 상태", rows("DOCKED", "EMPTY", "EMPTY"))}, target="CMP_001"))], {}),
    "fleet": ("지금 연결 끊긴 설비 몇 대야? 목록도", [need(operand({
        "e": fact("설비 ID", rows("CMP_001", "ETCH-07", "CVD-12", "PHOTO_3", "CLN_003", "IMP-01")),
        "s": fact("연결 상태", rows("CONNECTED", "DISCONNECTED", "CONNECTED", "DISCONNECTED", "CONNECTED", "CONNECTED"), display=LINK)},
        target="ALL"))], {"aliases": {"ALL": ["전체 설비"]}}),
    "names": ("등록된 설비 이름 알려줘", [need(operand({"e": fact("설비 이름", rows("CMP_001", "ETCH-07", "CVD-12"))}, target="ALL"))],
              {"aliases": {"ALL": ["전체 설비"]}}),
    "compare": ("CMP_001이랑 ETCH-07 어제 통신 건수 비교해줘", [need(
        counted(412, "CMP_001", "CURRENT"), counted(389, "ETCH-07", "BASELINE"), operation="COMPARE", comparison=[412, 389])], {}),
    "sum": ("CMP_001이랑 ETCH-07 어제 통신 건수 합계", [need(
        counted(412, "CMP_001", "CURRENT"), counted(389, "ETCH-07", "BASELINE"), operation="SUM", comparison=801)], {}),
    "difference": ("CMP_001이랑 ETCH-07 어제 통신 건수 차이", [need(
        counted(412, "CMP_001", "CURRENT"), counted(389, "ETCH-07", "BASELINE"), operation="DIFFERENCE", comparison=23)], {}),
    "last": ("CMP_001 마지막 에러 언제 났어?", [need(operand({
        "t": fact("에러 발생 시각", {"summary": "2026-12-24T01:03:11Z"}, "instant", displaySelector="LATEST",
                  matched={"value": 17, "scopes": []}) | {"summary": True}}, target="CMP_001", period=LAST_DAY))], {}),
    "none": ("어제 CMP_001 통신 몇 건이야?", [need(counted(0, "CMP_001"))], {}),
    "unset": ("SOCK_01 T3 타임아웃 얼마로 돼 있어?", [need(operand({}, target="SOCK_01"), requested=["x"])], {"labels": {"x": "HSMS T3 타임아웃"}}),
    "deploys": ("CMP_001 최근 배포 이력", [need(operand({
        "v": fact("배포 버전", rows("1.4.2", "1.4.1", "1.3.9")),
        "s": fact("배포 결과", rows("SUCCESS", "FAILED", "SUCCESS"), display={"SUCCESS": "성공", "FAILED": "실패"}),
        "t": fact("배포 시각", rows("2026-12-22T05:00:00Z", "2026-12-20T05:00:00Z", "2026-12-01T05:00:00Z"), "instant")},
        target="CMP_001", period=["2026-11-24T03:00:00Z", "2026-12-24T03:00:00Z"], periodSource="DEFAULT"))], {}),
    "code": ("GatewayMessageHandler 소스에서 재시도 몇 번 해?", [need(operand({
        "p": fact("소스 파일 경로", rows("gateway/src/main/java/com/nori/tc/gateway/GatewayMessageHandler.java")),
        "s": fact("소스 코드 내용", rows("while (attempts < MAX_RETRY) {\n  try { sender.send(m); return; }\n"
                                   "  catch (TimeoutException ex) { attempts++; }\n}\nprivate static final int MAX_RETRY = 3;"))},
        target="GatewayMessageHandler"))], {}),
    "options": ("CMP_001 자동 재연결 켜져 있어?", [need(operand({
        "n": fact("설정 이름", rows("AUTO_RECONNECT", "KEEP_ALIVE")), "v": fact("사용 여부", rows(False, True), "boolean")},
        target="CMP_001"))], {}),
}


def draft_of(case):
    question, needs, options = CASES[case]
    return drafted(*needs, question=question, **options)[1]


def cited_by(draft, words):
    """글에 낱말이 모두 있는 첫 사실들입니다. 여러 사실을 가리키면 낱말 묶음을 여러 개 줍니다."""
    groups = [words] if isinstance(words[0], str) else words
    return [next(item for item in draft.facts if all(word in item.text for word in group)) for group in groups]


def judged(draft, text, cited):
    return rejection(text, cited, draft.question, draft.facts)


@pytest.mark.parametrize("case", CASES)
def test_a_fact_copied_as_it_was_sent_is_kept(case: str) -> None:
    draft = draft_of(case)
    assert draft.facts
    dropped = {item.text: reason for item in draft.facts if (reason := judged(draft, " ".join(item.text.split()) + "입니다.", [item]))}
    assert dropped == {}


RIGHT = [
    ("demo", "데모 실행 전체 5건 중 상태 CANCELED 2건입니다.", ["상태별"]),
    ("demo", "데모 실행 전체 5건 중 상태 COMPLETED 2건입니다.", ["상태별"]),
    ("demo", "데모 실행 전체 5건 중 상태 RUNNING 1건입니다.", ["상태별"]),
    ("demo", "CMP_001의 데모 실행은 CANCELED 2건, COMPLETED 2건, RUNNING 1건입니다.", ["상태별"]),
    ("link", "CMP_001은 지금 연결이 끊긴 상태입니다.", ["연결 끊김"]),
    ("errors", "최근 24시간 동안 게이트웨이 에러는 총 4건 발생했습니다.", [["에러 건수"], ["에러 전체"]]),
    ("errors", "CMP_001 장비는 2026-12-24 10:01:11에 3000ms 초과 타임아웃으로 전송 실패 에러가 발생했습니다.", ["kafka-1"]),
    ("errors", "CMP_002 장비는 2026-12-24 10:02:11에 3000ms 초과 타임아웃으로 전송 실패 에러가 발생했습니다.", ["kafka-2"]),
    ("why", "CMP_001 메시지는 3000ms 후 타임아웃이 발생하여 실패했습니다.", ["reason=timeout"]),
    ("messages", "어제 CMP_001은 통신 메시지 이름 S6F11을 3번 주고받았습니다.", ["이름별"]),
    ("part", "CMP_001의 통신 메시지 이름은 S6F11, S1F1, S2F41, S6F12입니다.", ["이름별"]),
    ("params", "CMP_001 파라미터는 PRESSURE_MAX, TEMP_SETPOINT, GAS_FLOW, password 4건입니다.", ["전체 4건"]),
    ("params", "PRESSURE_MAX 값은 125입니다.", ["PRESSURE_MAX, 파라미터 값"]),
    ("params", "GAS_FLOW 값은 40 sccm입니다.", ["GAS_FLOW, 파라미터 값"]),
    ("params", "password 값은 비공개입니다.", ["password, 파라미터 값"]),
    ("param", "CMP_001의 PRESSURE_MAX 값은 125입니다.", ["PRESSURE_MAX"]),
    ("ports", "CMP_001 포트 상태는 IN_SERVICE 3건, OUT_OF_SERVICE 1건입니다.", ["포트 상태별"]),
    ("ports", "포트 ID LP02는 OUT_OF_SERVICE 상태입니다.", ["포트 ID LP02"]),
    ("fleet", "지금 연결 끊긴 설비는 2대입니다.", ["상태별"]),
    ("fleet", "지금 연결 끊긴 설비는 2대이며, ETCH-07과 PHOTO_3입니다.", ["상태별"]),
    ("fleet", "설비 ID ETCH-07는 연결 상태가 연결 끊김입니다.", ["상태별"]),
    ("compare", "ETCH-07의 통신 건수는 389건입니다.", ["통신 건수 389건"]),
    ("compare", "CMP_001의 통신 건수가 ETCH-07보다 23건 더 많습니다.", ["더 많"]),
    ("compare", "CMP_001은 412건, ETCH-07은 389건으로 CMP_001이 23건 더 많습니다.", ["더 많"]),
    ("last", "마지막 에러 발생 시각은 2026-12-24 10:03:11입니다.", ["마지막"]),
    ("deploys", "CMP_001의 최근 30일 동안 배포 전체 3건이 있습니다.", ["배포 전체"]),
    ("deploys", "전체 3건 중 배포 결과 성공 2건입니다.", ["결과별"]),
    ("deploys", "전체 3건 중 배포 결과 실패 1건입니다.", ["결과별"]),
    ("deploys", "가장 최근 배포는 배포 버전 1.4.2, 배포 결과 성공, 배포 시각 2026-12-22 14:00:00입니다.", ["가장 최근("]),
    ("code", "GatewayMessageHandler 소스에서는 최대 3 번까지 재시도합니다.", ["MAX_RETRY"]),
]


@pytest.mark.parametrize(("case", "text", "words"), RIGHT)
def test_right_model_sentence_is_kept(case: str, text: str, words: list) -> None:
    draft = draft_of(case)
    assert judged(draft, text, cited_by(draft, words)) is None


def swapped(text, first, second):
    return text.replace(first, "\0").replace(second, first).replace("\0", second)


OPPOSITES = [("더 많", "더 적"), ("초과", "미만"), ("실패", "성공"), ("성공", "실패"), ("끊긴", "연결된"), ("끊김", "정상"), ("최근", "이른"),
             ("마지막", "첫"), ("타임아웃", "연결 거부"), ("재시도합니다", "재시도하지 않습니다"), ("발생했습니다", "발생하지 않았습니다"),
             ("주고받았습니다", "주고받지 못했습니다"), ("비공개", "공개"), ("입니다", "이 아닙니다"), ("있습니다", "없습니다")]


def changed(draft, text, cited):
    """맞는 문장에서 한 곳만 바꾼 틀린 문장들입니다. 바꿔도 맞는 말이 되는 조합은 만들지 않습니다."""
    made = {}
    for digits in re.finditer(r"\d+", text):
        made[f"{text[:digits.start()]}{int(digits[0]) + 1:0{len(digits[0])}d}{text[digits.end():]}"] = "숫자"
    tallies = [tally for item in cited for tally in item.tallies]
    # 건수가 같은 다른 값의 이름이 된 문장은 맞는 말입니다.
    for tally, other in ((tally, other) for tally in tallies for other in tallies):
        if tally.value and other.value and tally.count == other.count:
            made.pop(text.replace(tally.value, other.value), None)
    own = {(cell.label, value) for item in cited for cell in item.cells for value in cell.values}
    for label, value in own:
        for item in draft.facts:
            for cell in item.cells:
                if cell.label != label or cell.free:
                    continue
                for other in {*cell.values, *cell.opposites} - {known for name, known in own if name == label}:
                    if value in text:
                        made[text.replace(value, other)] = "다른 행의 값"
    for tally in tallies:
        for other in tallies:
            if tally.value and other.value and tally.value in text and tally.count != other.count and tally.count + "건" in text:
                made[swapped(text, tally.value, other.value)] = "다른 값의 건수"
            for name, stranger in ((name, stranger) for name in tally.names for stranger in other.names):
                if tally.value and other.value and tally is not other and name in text and stranger not in text:
                    made[text.replace(name, stranger)] = "다른 값의 이름"
    # 같은 묶음의 이름은 한 대상의 정식 이름과 별칭입니다.
    targets = {group for item in draft.facts for group in (*item.keys[:1], *item.names)}
    for group, others in ((group, others) for group in targets for others in targets if group != others):
        for target in group:
            if target in text:
                made[swapped(text, target, others[0])] = "다른 대상"
    for word, other in OPPOSITES:
        if word in text:
            made[text.replace(word, other)] = "반대 말"
    made.pop(text, None)
    return made


@pytest.mark.parametrize(("case", "text", "words"), RIGHT)
def test_every_change_of_a_right_sentence_is_dropped(case: str, text: str, words: list) -> None:
    draft = draft_of(case)
    cited = cited_by(draft, words)
    made = changed(draft, text, cited)
    assert made
    assert {wrong: why for wrong, why in made.items() if judged(draft, wrong, cited) is None} == {}
