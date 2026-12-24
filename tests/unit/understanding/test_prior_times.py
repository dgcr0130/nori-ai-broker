"""앞 조회의 시각으로 정하는 기간과, 되묻지 않아도 되는 요구를 질문부터 답까지 확인합니다."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID

import pytest
from classified import graph, only, row
from conftest import TC_TOOLS, workflow

from nori_ai_broker import execution
from nori_ai_broker.answers import answer_draft, build_result
from nori_ai_broker.authorization import Scope
from nori_ai_broker.host import QueryResult
from nori_ai_broker.understanding.convert import to_plan
from nori_ai_broker.understanding.needs import ReadNeed
from nori_ai_broker.understanding.types import Dependency, Selector, SlotStatus


TC = workflow("tc")
SUMMED = replace(TC, intents=TC.intents | {"communications": replace(
    TC.intents["communications"], summary={"count": "total.count", "first": "total.firstAt", "last": "total.lastAt"})})
JOB = {"id": UUID(int=9), "revision": "rev"}
COMM, DLQ, MINE = "tc.commLogs.search", "tc.dlq.list", "tc.auth.myPermissions"
ASK = execution.CLARIFICATION_QUESTION
FIRST, LAST = "2026-12-13T00:10:00.250Z", "2026-12-13T05:20:30.125Z"  # 어제 09:10:00.250, 14:20:30.125


def reply(tool: str, resource: str, *rows: dict, status: str | None = None, **extra: object) -> QueryResult:
    def paths(values: dict, before: str = "") -> list[str]:
        return [path for name, value in values.items()
                for path in (paths(value, f"{before}{name}.") if isinstance(value, dict) else [before + name])]

    items = tuple({"ref": "summary" if "total" in values else f"row:{index}", "values": values} for index, values in enumerate(rows))
    scopes = tuple(Scope.for_resource(tool, resource, TC_TOOLS[tool], item["ref"], path) for item in items for path in paths(item["values"]))
    return QueryResult(status or ("SUCCESS" if rows else "EMPTY"), items, scopes or (Scope.for_resource(tool, resource, TC_TOOLS[tool]),), **extra)


def comms(*times: str) -> QueryResult:
    return reply(COMM, "PACK-1", *({"messageName": "S1F1", "occurredAt": time} for time in times))


def dlq(*rows: tuple[str, str]) -> QueryResult:
    return reply(DLQ, "PACK-1", *({"entry": {"reasonCode": code, "occurredAt": time}} for time, code in rows))


def ask(monkeypatch: pytest.MonkeyPatch, question: str, answers: dict[str, QueryResult], *rows: ReadNeed,
        registration=TC) -> tuple[str, list[tuple[str, str | None, str | None]], object]:
    """(답, 보낸 조회의 도구와 기간, 결과)입니다."""
    planned = to_plan(graph(question, registration, *rows), registration, {}, {}, {}, JOB["id"], {})
    for item in planned["requirements"]:
        for values in item["inputs"]:
            values.update(refScopes=[], refDocuments=[])
    sent = []

    async def call(_store, _job, _registration, _item, _position, request):
        sent.append((request["tool"], request["arguments"].get("from"), request["arguments"].get("to")))
        return answers[request["tool"]].stored()

    monkeypatch.setattr(execution, "_execute_call", call)
    job = JOB | {"owner_system": "TC"}
    store = SimpleNamespace(access=SimpleNamespace(document_sources=lambda _owner: ()))
    gathered = asyncio.run(execution.gather_requirements(store, job, registration, planned, question))
    built = build_result(gathered, answer_draft(job, gathered, registration, question, "2026-12-14T03:00:00Z"), [])
    return built.assistant_text, sent, built


def follow(question: str, first: str, second: str, target: str = "PACK-1", other: str = "PACK-1", intent: str = "dlq") -> tuple[ReadNeed, ...]:
    assert first in question and second in question
    return row(first, "communications", target, times=("T1",)), row(second, intent, other, times=("앞결과",))


# 1. 앞 결과의 시각부터 정한 시각까지

@pytest.mark.parametrize(("question", "second", "selector", "end"), [
    ("어제 PACK-1의 마지막 통신 시각부터 오늘 오전 10시까지 PACK-1의 DLQ 보여 줘", "마지막 통신 시각부터", Selector.LATEST, "2026-12-14T01:00:00Z"),
    ("어제 PACK-1의 첫 통신 시각부터 어제 오후 3시까지 들어온 DLQ를 알려 주세요", "첫 통신 시각부터", Selector.EARLIEST, "2026-12-13T06:00:00Z"),
    ("어제 PACK-1이 처음 통신한 시각을 찾고 그때부터 같은 날 한국 시간 오후 1시까지 DLQ를 봐 줘", "그때부터 같은", Selector.EARLIEST, "2026-12-13T04:00:00Z"),
    ("어제 PACK-1이 처음 통신한 시각을 찾고 그때부터 같은 날 UTC 04시까지 DLQ를 봐 줘", "그때부터 같은", Selector.EARLIEST, "2026-12-13T04:00:00Z"),
    ("어제 PACK-1이 처음 통신한 시각을 찾고 그때부터 그날 한국 시간 저녁 6시까지 DLQ를 봐 줘", "그때부터 그날", Selector.EARLIEST, "2026-12-13T09:00:00Z"),
    ("어제 PACK-1이 처음 통신한 시각을 확인하고, 그때부터 같은 날 한국 시간 오후 2시까지 DLQ를 봐 줘", "그때부터 같은", Selector.EARLIEST, "2026-12-13T05:00:00Z"),
    ("어제 PACK-1이 처음 통신한 시각을 찾고 그때부터 12월 14일 UTC 02시까지 DLQ를 봐 줘", "그때부터 12", Selector.EARLIEST, "2026-12-14T02:00:00Z"),
])
def test_period_from_a_found_time_to_a_written_time(monkeypatch: pytest.MonkeyPatch, question: str, second: str, selector: Selector, end: str) -> None:
    text, sent, _ = ask(monkeypatch, question, {COMM: comms(LAST, FIRST), DLQ: dlq(("2026-12-13T05:30:00Z", "QUEUE_FULL"))},
                        *follow(question, "어제 PACK-1", second))
    assert sent == [(COMM, "2026-12-12T15:00:00Z", "2026-12-13T15:00:00Z"), (DLQ, FIRST if selector == Selector.EARLIEST else LAST, end)]
    assert "QUEUE_FULL" in text and ASK not in text


@pytest.mark.parametrize(("question", "second", "start"), [
    ("어제 PACK-1의 마지막 통신 시각을 확인하고, 어제 오전 9시부터 그 시각까지 DLQ를 보여 줘", "어제 오전 9", "2026-12-13T00:00:00Z"),
    ("어제 PACK-1의 마지막 통신 시각을 확인하고, 같은 날 UTC 03시부터 그때까지 DLQ를 보여 줘", "같은 날 UTC", "2026-12-13T03:00:00Z"),
])
def test_period_from_a_written_time_to_a_found_time(monkeypatch: pytest.MonkeyPatch, question: str, second: str, start: str) -> None:
    _, sent, _ = ask(monkeypatch, question, {COMM: comms(LAST, FIRST), DLQ: dlq()}, *follow(question, "어제 PACK-1", second))
    assert sent[1] == (DLQ, start, LAST)


@pytest.mark.parametrize(("intent", "words"), [("dlq", "DLQ를"), ("communications", "통신 건수를")])
def test_the_found_time_belongs_to_the_other_target(intent: str, words: str) -> None:
    question = f"어제 PACK-1의 마지막 통신 시각부터 오늘 오전 9시까지 PACK-2의 {words} 알려 줘"
    first, second = graph(question, TC, *follow(question, "어제 PACK-1", "마지막 통신 시각부터", other="PACK-2", intent=intent)).needs
    assert (first.target.value, [slot.name for slot in first.outputs]) == ("PACK-1", ["occurredAt"])
    assert second.target.value == "PACK-2" and second.period.start.dependency == Dependency("n1", "occurredAt", Selector.LATEST, 0)


def test_a_time_named_twice_stays_with_the_need_that_found_it() -> None:
    # TC-0838
    question = ("PACK-1이 12월 10일 오전 9시부터 10시 사이에 처음 통신한 시각과 오전 11시부터 정오 사이에 마지막으로 통신한 시각을 알려 주세요. "
                "첫 시각의 5분 전부터 마지막 시각의 5분 후까지 DLQ도 볼 수 있을까요?")
    needs = graph(question, TC, row("PACK-1이 12", "communications", "PACK-1", times=("T1",)),
                  row("오전 11시부터 정", "communications", "PACK-1", times=("T2",)), row("첫 시각의 5분", "dlq", "PACK-1", times=("앞결과",))).needs
    assert (needs[2].period.start.dependency, needs[2].period.end.dependency) == (
        Dependency("n1", "occurredAt", Selector.EARLIEST, -5), Dependency("n2", "occurredAt", Selector.LATEST, 5))


CUT = {"status": "PARTIAL", "missing_fields": ("truncatedItems",)}
FROM_LAST = "어제 PACK-1의 마지막 통신 시각부터 오늘 오전 10시까지 PACK-1의 DLQ 보여 줘"


def test_summary_gives_the_time_of_a_cut_list(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"messageName": "S1F1", "occurredAt": "2026-12-13T04:00:00Z"}]
    total = {"total": {"count": 150, "firstAt": FIRST, "lastAt": LAST}}
    needs = follow(FROM_LAST, "어제 PACK-1", "마지막 통신 시각부터")
    text, sent, _ = ask(monkeypatch, FROM_LAST, {COMM: reply(COMM, "PACK-1", total, *rows, **CUT), DLQ: dlq()}, *needs, registration=SUMMED)
    assert sent[1][1] == LAST and "2026-12-13 14:20:30" in text
    text, sent, _ = ask(monkeypatch, FROM_LAST, {COMM: reply(COMM, "PACK-1", *rows, **CUT), DLQ: dlq()}, *needs, registration=SUMMED)
    assert len(sent) == 1 and "확정하지 못해" in text


@pytest.mark.parametrize("answer", [comms(), QueryResult("SOURCE_UNAVAILABLE"), QueryResult("DENIED")])
def test_no_found_time_means_no_second_query(monkeypatch: pytest.MonkeyPatch, answer: QueryResult) -> None:
    text, sent, _ = ask(monkeypatch, FROM_LAST, {COMM: answer}, *follow(FROM_LAST, "어제 PACK-1", "마지막 통신 시각부터"))
    assert [tool for tool, _, _ in sent] == [COMM] and "앞 조회의 값을 확정하지 못해" in text


@pytest.mark.parametrize(("question", "second", "reason"), [
    ("어제 PACK-1의 마지막 통신 시각부터 어제 오전 10시까지 DLQ를 보여 줘", "마지막 통신 시각부터",
     "조회 시작 시각이 끝 시각(2026-12-13 10:00:00)보다 늦은 2026-12-13 14:20:30.125"),
    ("어제 PACK-1의 마지막 통신 시각부터 12월 12일 오전 10시까지 DLQ를 보여 줘", "마지막 통신 시각부터",
     "조회 시작 시각이 끝 시각(2026-12-12 10:00:00)보다 늦은 2026-12-13 14:20:30.125"),
    ("어제 PACK-1의 첫 통신 시각을 찾고 어제 오후 1시부터 그 시각까지 DLQ를 보여 줘", "어제 오후 1시",
     "조회 시작 시각이 끝 시각(2026-12-13 09:10:00.250)보다 늦은 2026-12-13 13:00:00"),
    ("어제 PACK-1의 마지막 통신 시각부터 2026-12-13T14:20:30.125+09:00까지 DLQ를 보여 줘", "마지막 통신 시각부터",
     "조회 시작 시각이 끝 시각과 같은 2026-12-13 14:20:30.125"),
])
def test_reversed_period_is_not_queried_and_says_why(monkeypatch: pytest.MonkeyPatch, question: str, second: str, reason: str) -> None:
    text, sent, built = ask(monkeypatch, question, {COMM: comms(LAST, FIRST)}, *follow(question, "어제 PACK-1", second))
    assert [tool for tool, _, _ in sent] == [COMM]
    assert reason in text and "DLQ 항목은 조회하지 않았습니다." in text and ASK not in text and built.clarification is None


def test_unsaid_afternoon_is_asked_instead_of_called_reversed(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 오후 1시~5시 사이에 PACK-1이 마지막으로 통신한 시각을 확인하고, 그 시각부터 5시까지 DLQ를 알려 줘"
    text, sent, _ = ask(monkeypatch, question, {COMM: comms(LAST)}, *follow(question, "어제 오후 1시", "그 시각부터 5시"))
    assert len(sent) == 1 and ASK in text and "조회 시작 시각이" not in text


def test_period_longer_than_the_limit_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "10월 1일 PACK-1의 첫 통신 시각부터 어제 오전 9시까지 DLQ를 보여 줘"
    text, sent, _ = ask(monkeypatch, question, {COMM: comms("2026-10-01T03:00:00Z")}, *follow(question, "10월 1일", "첫 통신 시각부터"))
    assert len(sent) == 1 and ASK in text and "확정하지 못해" not in text


# 2. 앞 결과의 시각과 같은 시각

SAME = [
    ("어제 PACK-1의 마지막 통신 시각을 알려 주고, 그 시각과 발생 시각이 정확히 같은 DLQ 항목이 있으면 보여 줘", "그 시각과 발생"),
    ("어제 PACK-1의 마지막 통신 시각을 알려 주고, 같은 시각에 발생한 DLQ가 있으면 보여 줘", "같은 시각에"),
    ("어제 PACK-1이 마지막으로 통신한 시각을 찾아 주세요. 발생 시각이 그 시각과 일치하는 DLQ만 골라 주세요.", "발생 시각이 그"),
    ("어제 PACK-1의 마지막 통신 시각을 확인해 주시고 그때와 동일한 시각에 쌓인 DLQ도 확인해 주세요", "그때와 동일한"),
    ("어제 PACK-1의 마지막 통신 시각과 같은 시각의 DLQ가 있나요?", "마지막 통신 시각과"),
]


@pytest.mark.parametrize(("question", "second"), SAME)
def test_only_the_same_time_is_queried(monkeypatch: pytest.MonkeyPatch, question: str, second: str) -> None:
    needs = follow(question, "어제 PACK-1", second)
    text, sent, built = ask(monkeypatch, question, {COMM: comms(LAST, FIRST), DLQ: dlq((LAST, "QUEUE_FULL"))}, *needs)
    assert sent[1:] == [(DLQ, LAST, "2026-12-13T05:20:30.125001Z")]
    assert "2026-12-13 14:20:30.125에 PACK-1의 DLQ 항목은 QUEUE_FULL" in text and built.clarification is None
    text, _, _ = ask(monkeypatch, question, {COMM: comms(LAST, FIRST), DLQ: dlq()}, *needs)
    assert "2026-12-13 14:20:30.125에 PACK-1의 DLQ 항목은 없습니다(0건)." in text


def test_same_time_at_the_end_of_a_second(monkeypatch: pytest.MonkeyPatch) -> None:
    question, second = SAME[0]
    _, sent, _ = ask(monkeypatch, question, {COMM: comms("2026-12-13T05:20:30.999999Z"), DLQ: dlq()}, *follow(question, "어제 PACK-1", second))
    assert sent[1] == (DLQ, "2026-12-13T05:20:30.999999Z", "2026-12-13T05:20:31Z")


@pytest.mark.parametrize("words", ["그 시각과 같은 시각 이후의 DLQ를", "그 시각과 발생 시각이 같은 항목은 빼고 DLQ를", "그 시각과 비슷한 때의 DLQ를", "그 시각의 DLQ를"])
def test_other_relations_to_the_time_are_still_asked(monkeypatch: pytest.MonkeyPatch, words: str) -> None:
    question = f"어제 PACK-1의 마지막 통신 시각을 알려 주고 {words} 보여 줘"
    text, sent, _ = ask(monkeypatch, question, {COMM: comms(LAST, FIRST)}, *follow(question, "어제 PACK-1", words[:9]))
    assert len(sent) == 1 and ASK in text


def test_same_day_is_not_the_same_time(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 PACK-1의 마지막 통신 시각을 알려 주고 그 시각과 같은 날의 DLQ를 보여 줘"
    _, sent, _ = ask(monkeypatch, question, {COMM: comms(LAST, FIRST), DLQ: dlq()}, *follow(question, "어제 PACK-1", "그 시각과 같은"))
    assert sent[1] == (DLQ, "2026-12-12T15:00:00Z", "2026-12-13T15:00:00Z")


def test_two_found_times_leave_the_same_time_open(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 PACK-1의 첫 통신 시각과 마지막 통신 시각을 알려 주고 그 시각과 발생 시각이 같은 DLQ를 보여 줘"
    text, sent, _ = ask(monkeypatch, question, {COMM: comms(LAST, FIRST)}, *follow(question, "어제 PACK-1", "그 시각과 발생"))
    assert len(sent) == 1 and ASK in text


# 3. 대상이 없는 의도에 붙은 이름

@pytest.mark.parametrize(("question", "subjects", "missing"), [
    ("제 권한 목록을 확인하고 싶은데, EQP_READ나 DLQ_READ 중 부여된 코드만 보여 주실래요?", ("EQP_READ", "DLQ_READ"), ["DLQ_READ"]),
    ("DLQ_READ나 COMM_LOG_READ 가운데 저한테 부여된 것만 보여 주세요", ("DLQ_READ", "COMM_LOG_READ"), ["COMM_LOG_READ", "DLQ_READ"]),
    ("EQP_READ랑 MODEL_READ 둘 다 지금 저한테 부여돼 있어요?", ("EQP_READ", "MODEL_READ"), []),
    ("로그인한 제 계정에 DLQ_READ가 실제로 있나요?", ("DLQ_READ",), ["DLQ_READ"]),
    ("내 계정에 설비 조회 권한이 있는지 봐 줘", ("계정에",), []),
])
def test_names_beside_a_targetless_need_are_answered(monkeypatch: pytest.MonkeyPatch, question: str, subjects: tuple[str, ...], missing: list[str]) -> None:
    mine = reply(MINE, "actor:self", {"permissionCodes": ["EQP_READ", "MODEL_READ"]})
    text, sent, built = ask(monkeypatch, question, {MINE: mine}, row(question, "permissions", *subjects))
    assert [tool for tool, _, _ in sent] == [MINE] and built.clarification is None
    assert "EQP_READ" in text and "MODEL_READ" in text
    codes = ("DLQ_READ", "COMM_LOG_READ", "EQP_READ", "MODEL_READ")
    line = next((line for line in text.splitlines() if "없습니다" in line), "")
    # 있는 이름도 함께 물었으면 한 문장에서 있다고 먼저 말합니다.
    there, _, absent = line.rpartition("있고 ")
    assert sorted(name for name in codes if name in absent) == missing
    assert [name for name in codes if name in there] == [name for name in codes if missing and name in subjects and name not in missing]


def test_targetless_need_beside_a_target(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "본인 권한 코드 목록에 EQP_READ도 있나요? PACK-1의 연결 상태도 봐 주세요."
    result = graph(question, TC, row(question, "permissions", "EQP_READ"), row("PACK-1의 연결", "connection", "PACK-1"))
    assert only(result, "permissions").target.status == SlotStatus.ABSENT and only(result, "connection").target.value == "PACK-1"


# 4. 되묻는 말과 함께 하는 안내

REFUSED, OUTSIDE = execution.UNSUPPORTED_TEXT, execution.OUT_OF_SCOPE_TEXT


@pytest.mark.parametrize(("question", "rows", "notices"), [
    ("PACK-1의 DLQ를 10시쯤부터 확인하고, 발견되는 항목은 재전송해 주세요.",
     (row("PACK-1의 DLQ", "dlq", "PACK-1"), row("발견되는 항목은", "UNSUPPORTED")), [REFUSED]),
    ("DLQ 항목을 오후 2~3시만 보여 주고, 내일 서울 날씨도 알려 줘.", (row("DLQ 항목을", "dlq"), row("내일 서울 날씨", "OUT_OF_SCOPE")), [OUTSIDE]),
    ("통신 장애 원인을 조사해 주고 설비 모델은 삭제해 주세요. 점심 메뉴도 추천해 줘.",
     (row("통신 장애 원인", "investigate"), row("설비 모델은", "UNSUPPORTED"), row("점심 메뉴도", "OUT_OF_SCOPE")), [REFUSED, OUTSIDE]),
    ("DLQ 항목을 오후 2~3시만 보여 줘.", (row("DLQ 항목을", "dlq"),), []),
])
def test_clarification_keeps_the_refusals(monkeypatch: pytest.MonkeyPatch, question: str, rows: tuple[ReadNeed, ...], notices: list[str]) -> None:
    text, sent, built = ask(monkeypatch, question, {}, *rows)
    assert not sent and text == "\n".join([ASK, *notices]) and built.clarification is not None
    assert built.payload["answer"]["text"] == text
