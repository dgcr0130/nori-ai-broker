"""모델이 같은 조회를 두 줄로 나눠 적어도 뒤 구절에서 물은 것이 남는지 질문부터 답까지 확인합니다."""

from dataclasses import replace

import pytest
from classified import graph, row
from test_prior_times import DLQ, MINE, TC, ask, reply

from nori_ai_broker.host import QueryResult
from nori_ai_broker.registration import OutputRule
from nori_ai_broker.understanding.needs import ReadNeed


COMM, LINK, IP = "tc.commLogs.search", "tc.eqp.getConnectionState", "tc.eqp.readRegistration"
STATE, MODEL = "tc.eqp.getOperationalSnapshot", "tc.model.read"
SUMMARY = {"count": "total.count", "first": "total.firstAt", "last": "total.lastAt"}
COMMS, QUEUE = TC.intents["communications"], TC.intents["dlq"]
FULL = replace(TC, intents=TC.intents | {
    "communications": replace(COMMS, summary=SUMMARY, companions=("communications", "occurredAt", "direction"), outputs=COMMS.outputs | {
        "count": replace(COMMS.outputs["count"], description="통신 건수"),
        "direction": OutputRule("direction", "string", "string", "multiple", frozenset(), "complete", "방향", ("방향",), {"RECV": "수신", "SEND": "송신"})}),
    "dlq": replace(QUEUE, outputs=QUEUE.outputs | {
        "dlqCount": OutputRule(None, "integer", "건", "single", frozenset(), "count", "DLQ 건수", (r"건수|몇\s*(?:건|개)|개수",)),
        "entries": replace(QUEUE.outputs["entries"], matches=(r"DLQ|데드\s*레터|항목",))})})
DAY = ("2026-12-12T15:00:00Z", "2026-12-13T15:00:00Z")
TOTAL = {"total": {"count": 4, "firstAt": "2026-12-13T00:10:00Z", "lastAt": "2026-12-13T05:20:00Z"}}
EVENTS = [("2026-12-13T05:20:00Z", "SEND", "S2F41"), ("2026-12-13T04:00:00Z", "RECV", "S6F11"),
          ("2026-12-13T02:00:00Z", "RECV", "S1F1"), ("2026-12-13T00:10:00Z", "SEND", "S1F13")]
LAST_TIME, FIRST_TIME = "마지막 통신 이벤트 발생 시각은 2026-12-13 14:20:00입니다", "첫 통신 이벤트 발생 시각은 2026-12-13 09:10:00입니다"


def answers() -> dict[str, QueryResult]:
    return {
        COMM: reply(COMM, "PACK-1", TOTAL, *({"occurredAt": time, "direction": direction, "messageName": name} for time, direction, name in EVENTS)),
        DLQ: reply(DLQ, "PACK-1", {"entry": {"reasonCode": "QUEUE_FULL", "occurredAt": "2026-12-13T05:25:00Z"}},
                   {"entry": {"reasonCode": "DECODE_FAIL", "occurredAt": "2026-12-13T05:22:00Z"}}),
        MINE: reply(MINE, "actor:self", {"permissionCodes": ["EQP_READ", "MODEL_READ"]}),
        IP: reply(IP, "PACK-1", {"eqpIp": "10.20.30.40", "eqpPort": 5000}),
        STATE: reply(STATE, "PACK-1", {"runtimeState": {"eqpState": "RUN"}, "lotStatus": "ACTIVE", "activeWorks": ["WORK-7"]}),
        MODEL: reply(MODEL, "PACK-1", {"row": {"secsMsgName": "S1F3"}}, {"row": {"socketMsgName": "STOP_CMD"}}, {"row": {"mesMsgName": "LOT_REPORT"}}),
        LINK: reply(LINK, "PACK-1", {"runtimeState": {"connectionState": "ONLINE"}}),
    }


def rows(question: str, intent: str, *starts: str, subjects: tuple[str, ...] = ("PACK-1",), times: tuple[str, ...] = ()) -> tuple[ReadNeed, ...]:
    assert all(start in question for start in starts)
    return tuple(row(question[question.index(start):], intent, *subjects, times=times) for start in starts)


def shape(question: str, *read: ReadNeed) -> list[tuple[str, str | None, list[str], list[str]]]:
    return [(need.intent, need.target.value, [slot.name for slot in need.outputs], sorted(slot.value.value for slot in need.selectors))
            for need in graph(question, FULL, *read).needs]


# 합칠 수 있는 구절: 한 줄로 읽은 것과 같은 요구, 조회 한 번, 같은 답

@pytest.mark.parametrize(("question", "intent", "starts", "times", "outputs"), [
    ("PACK-1의 등록 IP는 뭐고, 포트는 몇 번이에요?", "registration", ("PACK-1", "포트는"), (), ["ip", "port"]),
    ("PACK-1의 등록 IP를 알려 주세요. 그리고 포트도 확인해 주세요.", "registration", ("PACK-1", "그리고 포트"), (), ["ip", "port"]),
    ("PACK-1의 등록 포트 알려 주고, 등록 정보도 전부 보여 줘", "registration", ("PACK-1", "등록 정보"), (), ["ip", "port"]),
    ("PACK-1의 LOT 상태 알려 주고, 진행 작업 번호는 뭐예요?", "operational", ("PACK-1", "진행 작업"), (), ["lotStatus", "activeWorks"]),
    ("PACK-1의 운영 상태가 궁금하고, 지금 LOT 상태도 알려 줘", "operational", ("PACK-1", "지금 LOT"), (), ["operationalState", "lotStatus"]),
    ("PACK-1의 MES 메시지 이름은 어떤 것들이고, SOCKET 정의는 비어 있나요?", "modelDefinition", ("PACK-1", "SOCKET"), (), ["socketMessage", "mesMessage"]),
    ("PACK-1 모델의 SECS 메시지 알려 주고, SOCKET 메시지도 알려 주고, MES 메시지도 알려 줘", "modelDefinition",
     ("PACK-1", "SOCKET", "MES"), (), ["secsMessage", "socketMessage", "mesMessage"]),
    ("어제 PACK-1의 마지막 통신 시각 알려 주고, 통신 건수도 알려 줘", "communications", ("어제 PACK-1", "통신 건수도"), ("T1",), ["occurredAt", "count"]),
    ("어제 PACK-1의 첫 통신 시각 알려 주고, 마지막 통신 시각도 알려 줘", "communications", ("어제 PACK-1", "마지막 통신"), ("T1",), ["occurredAt"]),
    ("어제 PACK-1의 마지막 통신 시각을 알려 주고, 그때 메시지 이름도 알려 줘", "communications", ("어제 PACK-1", "그때"), ("T1",), ["communications", "occurredAt"]),
    ("어제 PACK-1의 통신 기록을 보여 주고, 수신만 부탁해요", "communications", ("어제 PACK-1", "수신만"), ("T1",), ["communications"]),
    ("어제 PACK-1의 DLQ 항목 보여 주고, 몇 건인지도 알려 줘", "dlq", ("어제 PACK-1", "몇 건"), ("T1",), ["entries", "dlqCount"]),
    ("제 권한에 EQP_READ가 있는지 보고, DLQ_READ도 있는지 봐 줘", "permissions", ("제 권한에", "DLQ_READ도"), (), ["permissionCodes"]),
])
def test_two_rows_read_like_one(monkeypatch: pytest.MonkeyPatch, question: str, intent: str, starts: tuple[str, ...], times: tuple[str, ...], outputs: list[str]) -> None:
    subjects = () if intent == "permissions" else ("PACK-1",)
    one, two = (rows(question, intent, *found, subjects=subjects, times=times) for found in (starts[:1], starts))
    assert shape(question, *two) == shape(question, *one) and [need[2] for need in shape(question, *two)] == [outputs]
    results = [ask(monkeypatch, question, answers(), *found, registration=FULL)[:2] for found in (one, two)]
    assert results[0] == results[1] and len(results[1][1]) == 1


@pytest.mark.parametrize(("question", "intent", "starts", "times", "told"), [
    ("PACK-1의 등록 IP는 뭐고, 포트는 몇 번이에요?", "registration", ("PACK-1", "포트는"), (), ("10.20.30.40", "5000")),
    ("PACK-1의 LOT 상태 알려 주고, 진행 작업 번호는 뭐예요?", "operational", ("PACK-1", "진행 작업"), (), ("ACTIVE", "WORK-7")),
    ("PACK-1의 MES 메시지 이름은 어떤 것들이고, SOCKET 정의는 비어 있나요?", "modelDefinition", ("PACK-1", "SOCKET"), (), ("LOT_REPORT", "STOP_CMD")),
    ("어제 PACK-1의 마지막 통신 시각 알려 주고, 통신 건수도 알려 줘", "communications", ("어제 PACK-1", "통신 건수도"), ("T1",), (LAST_TIME, "통신 건수는 4건")),
    ("어제 PACK-1의 첫 통신 시각 알려 주고, 마지막 통신 시각도 알려 줘", "communications", ("어제 PACK-1", "마지막 통신"), ("T1",), (FIRST_TIME, LAST_TIME)),
    ("어제 PACK-1에서 몇 건 통신했고, 마지막 시각은 언제예요?", "communications", ("어제 PACK-1", "마지막 시각"), ("T1",), ("4건", LAST_TIME)),
    ("어제 PACK-1의 DLQ 항목 보여 주고, 몇 건인지도 알려 줘", "dlq", ("어제 PACK-1", "몇 건"), ("T1",), ("QUEUE_FULL", "DECODE_FAIL", "2건")),
    ("제 권한에 EQP_READ가 있는지 보고, DLQ_READ도 있는지 봐 줘", "permissions", ("제 권한에", "DLQ_READ도"), (), ("DLQ_READ는 없습니다",)),
])
def test_the_later_phrase_is_answered(monkeypatch: pytest.MonkeyPatch, question: str, intent: str, starts: tuple[str, ...], times: tuple[str, ...], told: tuple[str, ...]) -> None:
    read = rows(question, intent, *starts, subjects=() if intent == "permissions" else ("PACK-1",), times=times)
    text, sent, _ = ask(monkeypatch, question, answers(), *read, registration=FULL)
    assert len(sent) == 1 and all(value in text for value in told), text


# 합치면 뜻이 섞이는 구절: 요구를 나눕니다

@pytest.mark.parametrize(("question", "later", "told"), [
    ("어제 PACK-1의 마지막 통신 시각 알려 주고, 그중 수신 건수도 알려 줘", "그중", (LAST_TIME, "방향 수신인 통신은 2건입니다(전체 4건)")),
    ("어제 PACK-1의 첫 통신 시각이랑 마지막 메시지 이름을 알려 줘", "마지막 메시지", (FIRST_TIME, "14:20:00입니다(통신 메시지 이름 S2F41)")),
    ("어제 PACK-1의 마지막 통신 시각을 알려 주고, 메시지 이름도 전부 보여 줘", "메시지 이름도", (LAST_TIME, "S2F41", "S6F11", "S1F1", "S1F13")),
    ("어제 PACK-1의 통신 건수 알려 주고, 수신 건수도 따로 알려 줘", "수신 건수도", ("통신 건수는 4건입니다", "수신인 통신은 2건입니다")),
    ("어제 PACK-1의 수신 건수 알려 주고, S6F11 건수도 알려 줘", "S6F11", ("방향 수신인 통신은 2건입니다", "S6F11인 통신은 1건입니다")),
])
def test_different_choices_stay_apart(monkeypatch: pytest.MonkeyPatch, question: str, later: str, told: tuple[str, ...]) -> None:
    text, sent, _ = ask(monkeypatch, question, answers(), *rows(question, "communications", "어제 PACK-1", later, times=("T1",)), registration=FULL)
    assert sent == [(COMM, *DAY)] * 2 and all(value in text for value in told), text


def test_a_condition_holds_only_its_own_phrase() -> None:
    question = "PACK-1의 등록 IP를 알려 주세요. 연결이 끊겨 있으면 포트도 알려 주세요."
    needs = graph(question, TC, *rows(question, "registration", "PACK-1", "연결이 끊겨")).needs
    assert [(need.intent, [slot.name for slot in need.outputs], len(need.conditions)) for need in needs] == [
        ("registration", ["ip"], 0), ("connection", ["connectionState"], 0), ("registration", ["port"], 1)]


# 되풀이만 한 구절: 앞 줄만 읽은 것과 같습니다

@pytest.mark.parametrize(("question", "intent", "later", "times"), [
    ("PACK-1의 등록 IP를 알려 주세요. IP가 꼭 필요합니다.", "registration", "IP가 꼭", ()),
    ("PACK-1의 등록 IP를 알려 주세요. 빨리 확인해 주세요.", "registration", "빨리", ()),
    ("어제 PACK-1의 통신 건수를 알려 주고, 꼭 확인해 줘", "communications", "꼭 확인", ("T1",)),
    ("어제 PACK-1의 마지막 통신 시각을 알려 주세요. 마지막 통신 시각만 있으면 됩니다.", "communications", "마지막 통신 시각만", ("T1",)),
    ("어제 PACK-1의 DLQ 항목을 보여 주세요. 부탁드려요.", "dlq", "부탁", ("T1",)),
])
def test_a_plain_repeat_changes_nothing(question: str, intent: str, later: str, times: tuple[str, ...]) -> None:
    first, second = rows(question, intent, question[:6], later, times=times)
    whole = graph(question, FULL, first, second).needs
    # 뒤 구절에 항목이 없다고 기본 항목이 붙지 않습니다. 구간은 첫 줄까지입니다.
    alone = graph(question[:question.index(later)].rstrip(" ,"), FULL, first).needs
    assert len(whole) == 1 and (whole[0].outputs, len(whole[0].selectors), whole[0].span) == (alone[0].outputs, len(alone[0].selectors), alone[0].span)


def test_a_condition_said_in_passing_is_not_an_item() -> None:
    # TC-0207
    question = "PACK-1의 오늘 오전 6시부터 7시까지 통신 기록이 부분적으로만 보인다면 최초 통신 시각을 확정할 수 있는지도 알려 주실래요?"
    assert shape(question, *rows(question, "communications", "PACK-1", "최초 통신", times=("T1",))) == [("communications", "PACK-1", ["occurredAt"], ["EARLIEST"])]


# 다른 요구가 끼거나 대상·계산·앞 결과가 있는 줄

def test_an_unrelated_need_in_between_stays_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "PACK-1의 등록 IP 알려 주고, PACK-2 연결 상태도 봐 주고, PACK-1 포트도 알려 줘"
    first, later = rows(question, "registration", "PACK-1의", "PACK-1 포트도")
    text, sent, _ = ask(monkeypatch, question, answers(), first, row("PACK-2 연결", "connection", "PACK-2"), later)
    assert [tool for tool, _, _ in sent] == [IP, LINK] and "10.20.30.40" in text and "5000" in text


def test_names_in_between_are_not_borrowed(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "제 권한에 EQP_READ가 있는지 보고, PACK-1의 어제 통신에 S9F9가 있는지 보고, DLQ_READ도 제 권한에 있는지 봐 줘"
    text, sent, _ = ask(monkeypatch, question, answers(), row("제 권한에", "permissions"), row("PACK-1의 어제", "communications", "PACK-1", times=("T1",)),
                        row("DLQ_READ도", "permissions"), registration=FULL)
    lines = [line for line in text.splitlines() if "없습니다" in line]
    assert len(sent) == 2 and len(lines) == 2 and "DLQ_READ는" in lines[0] and "S9F9는" in lines[1]


@pytest.mark.parametrize(("subjects", "later", "expected"), [
    (("PACK-1", "PACK-2"), "포트도", [["ip", "port"], ["ip", "port"]]),
    (("PACK-1",), "PACK-1은", [["ip", "port"], ["ip"]]),
])
def test_each_target_gets_what_was_asked_of_it(subjects: tuple[str, ...], later: str, expected: list[list[str]]) -> None:
    question = "PACK-1과 PACK-2의 등록 IP를 알려 주고, " + ("PACK-1은 포트도 알려 줘" if len(subjects) == 1 else "포트도 알려 줘")
    needs = shape(question, *rows(question, "registration", "PACK-1과", subjects=("PACK-1", "PACK-2")), *rows(question, "registration", later, subjects=subjects))
    assert [(target, outputs) for _, target, outputs, _ in needs] == list(zip(("PACK-1", "PACK-2"), expected, strict=True))


def test_a_comparison_answers_the_other_item_too(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 PACK-1과 PACK-2의 통신 건수를 비교해 주고, 마지막 통신 시각도 알려 줘"
    both = ("PACK-1", "PACK-2")
    text, sent, _ = ask(monkeypatch, question, answers(), row(question, "communications", *both, times=("T1",), calc="비교"),
                        row("마지막 통신 시각도", "communications", *both, times=("T1",)), registration=FULL)
    assert len(sent) == 4 and "통신 건수는 서로 같습니다" in text and text.count(LAST_TIME) == 2


def test_a_comparison_repeated_as_counts_is_one_need(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 PACK-1과 PACK-2의 통신 건수를 비교해 주고, 각각 건수도 알려 줘"
    both = ("PACK-1", "PACK-2")
    _, sent, _ = ask(monkeypatch, question, answers(), row(question, "communications", *both, times=("T1",), calc="비교"),
                     row("각각 건수도", "communications", *both, times=("T1",)), registration=FULL)
    assert len(sent) == 2


def test_a_sum_keeps_what_it_does_not_add_up() -> None:
    question = "어제 PACK-1의 통신 건수와 첫 통신 시각을 알려 주고, PACK-2 통신 건수도 알려 주고, 두 건수를 합쳐 줘"
    needs = graph(question, FULL, row(question, "communications", "PACK-1", times=("T1",)), row("PACK-2 통신", "communications", "PACK-2", times=("T1",)),
                  row("두 건수를", "communications", "PACK-1", "PACK-2", times=("T1",), calc="합계")).needs
    assert [([slot.name for slot in need.outputs], need.operation is not None) for need in needs] == [(["occurredAt", "count"], False), (["count"], True)]


def test_the_time_for_the_next_query_comes_with_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 PACK-1의 마지막 통신 시각을 알려 주고, 건수도 알려 주고, 그 시각부터 10분 동안의 DLQ를 보여 줘"
    text, sent, _ = ask(monkeypatch, question, answers(), *rows(question, "communications", "어제 PACK-1", "건수도", times=("T1",)),
                        row("그 시각부터", "dlq", "PACK-1", times=("앞결과",)), registration=FULL)
    assert sent == [(COMM, *DAY), (DLQ, "2026-12-13T05:20:00Z", "2026-12-13T05:30:00Z")] and LAST_TIME in text and "통신 건수는 4건" in text


@pytest.mark.parametrize("chosen", [(), ("앞결과",)])
def test_another_window_is_another_need(monkeypatch: pytest.MonkeyPatch, chosen: tuple[str, ...]) -> None:
    # N256
    question = "어제 PACK-1의 첫 통신 시각을 찾아 주세요. 그 시각부터 30분 동안의 통신 건수와, 같은 30분 구간에 쌓인 DLQ 항목도 보고 싶어요."
    read = (row("어제 PACK-1", "communications", "PACK-1", times=("T1",)), row("그 시각부터 30", "communications", "PACK-1", times=chosen),
            row("같은 30분", "dlq", "PACK-1", times=("앞결과",)))
    assert [[slot.name for slot in need.outputs] for need in graph(question, FULL, *read).needs] == [["occurredAt"], ["count"], ["entries"]]
    text, sent, _ = ask(monkeypatch, question, answers(), *read, registration=FULL)
    window = ("2026-12-13T00:10:00Z", "2026-12-13T00:40:00Z")
    assert sent == [(COMM, *DAY), (COMM, *window), (DLQ, *window)] and FIRST_TIME in text and "QUEUE_FULL" in text


def test_the_limit_of_four_needs_still_holds() -> None:
    question = ("PACK-1의 등록 IP와 연결 상태, 운영 상태를 알려 주고, 어제 마지막 통신 시각을 알려 주고, 그중 수신 건수도 알려 줘")
    base = (row("PACK-1의 등록", "registration", "PACK-1"), row("연결 상태", "connection", "PACK-1"), row("운영 상태", "operational", "PACK-1"),
            row("어제 마지막", "communications", "PACK-1", times=("T1",)))
    assert len(graph(question, FULL, *base).needs) == 4
    result = graph(question, FULL, *base, row("그중 수신", "communications", "PACK-1", times=("T1",)))
    assert result.needs == () and result.overflow is not None and "그중 수신" in result.overflow.text(question)
