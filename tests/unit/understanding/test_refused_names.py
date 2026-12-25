"""조회가 거절됐을 때, 이름을 잘못 적었을 수도 있는 대상과 그럴 수 없는 대상을 답에서 어떻게 말하는지 질문부터 답까지 확인합니다."""

import pytest
from classified import row
from conftest import workflow
from test_prior_times import COMM, DLQ, JOB, comms, reply
from test_prior_times import ask as asked
from test_summary_facts import recheck

from nori_ai_broker import execution
from nori_ai_broker.answers import answer_draft
from nori_ai_broker.host import QueryResult
from nori_ai_broker.understanding.mentions import may_be_unregistered


TC, HEADER = workflow("tc"), workflow("header")
LINK = "tc.eqp.getConnectionState"
UNSURE, REFUSED = "등록되지 않았거나 조회 권한이 없어", "자료를 읽을 권한을 확인해 주세요."


class Refusing(dict):
    """준비한 응답이 없는 조회는 모두 거절합니다."""

    def __missing__(self, _tool: str) -> QueryResult:
        return QueryResult("DENIED")


def ask(monkeypatch: pytest.MonkeyPatch, question: str, *rows: object, registration=TC, **answers: QueryResult):
    text, _, built = asked(monkeypatch, question, Refusing({{"link": LINK, "dlq": DLQ, "comm": COMM}[name]: value for name, value in answers.items()}),
                           *rows, registration=registration)
    return text, built


@pytest.mark.parametrize(("question", "intent", "subject", "times", "said"), [
    ("MOVE-BETA의 진행 작업을 알려 줘", "operational", "MOVE-BETA", (), f"MOVE-BETA는 {UNSURE} 진행 작업의 식별자를 확인할 수 없습니다."),
    ("EQP-R311의 등록 IP 알려 줘", "registration", "EQP-R311", (), f"EQP-R311은 {UNSURE} 설비 등록 IP 값을 확인할 수 없습니다."),
    ("어제 PACK-1의 통신 건수 몇 건이야?", "communications", "PACK-1", ("T1",), f"PACK-1은 {UNSURE} 통신 건수를 확인할 수 없습니다."),
    ("P9_LINE 라인 설비 현황 알려 줘", "fleet", "P9_LINE", (), f"P9_LINE는 {UNSURE} "),
    ("MOVE-BETA에 배포한 이력 보여 줘", "deployHistory", "MOVE-BETA", (), f"MOVE-BETA는 {UNSURE} 배포 "),
])
def test_a_refused_name_may_be_unregistered(monkeypatch, question, intent, subject, times, said) -> None:
    text, built = ask(monkeypatch, question, row(question, intent, subject, times=times))
    assert text.startswith(said) and REFUSED not in text
    # 화면은 payload의 글을 그대로 보여 줍니다. 상태 값은 그대로입니다.
    assert (built.job_status, built.result_status, built.error_code) == ("FAILED", "DENIED", None)
    assert built.payload["answer"] == {"kind": "NO_EVIDENCE", "text": text, "citations": [], "sentences": []}


@pytest.mark.parametrize(("question", "intent", "subjects"), [
    ("내 권한 보여 줘", "permissions", ()), ("오늘 tc-gateway 오류 로그 보여 줘", "serverErrors", ("tc-gateway",)), ("전체 설비 현황 알려 줘", "fleet", ("ALL",)),
    ("추적 4bf92f3577b34da6a3ce929d0e0e4736의 구간 보여 줘", "trace", ("4bf92f3577b34da6a3ce929d0e0e4736",)), ("HsmsSession 코드 보여 줘", "code", ("HsmsSession",)),
])
def test_other_refusals_are_told_as_before(monkeypatch, question, intent, subjects) -> None:
    text, built = ask(monkeypatch, question, row(question, intent, *subjects, times=("T1",) if intent == "serverErrors" else ()))
    assert text == REFUSED and built.result_status == "DENIED"


def test_another_system_uses_its_own_registration(monkeypatch) -> None:
    question = "어제 DEVICE-01의 통신 건수 알려 줘"
    text, _ = ask(monkeypatch, question, row(question, "communications", "DEVICE-01", times=("T1",)), registration=HEADER)
    assert text.startswith(f"DEVICE-01은 {UNSURE} ")


BOTH = "MOVE-BETA의 연결 상태와 어제 DLQ를 알려 줘"


def both() -> tuple:
    return row("MOVE-BETA의 연결", "connection", "MOVE-BETA"), row("어제 DLQ", "dlq", "MOVE-BETA", times=("T1",))


def test_a_name_that_was_read_is_registered(monkeypatch) -> None:
    text, built = ask(monkeypatch, BOTH, *both(), link=reply(LINK, "MOVE-BETA", {"runtimeState": {"connectionState": "ONLINE"}}))
    assert "연결됨" in text and "MOVE-BETA의 DLQ 항목은 조회 권한이 없어 확인할 수 없습니다." in text and "등록되지" not in text
    assert built.result_status == "PARTIAL"
    text, _ = ask(monkeypatch, BOTH, *both())
    assert text.count(f"MOVE-BETA는 {UNSURE} ") == 2


def test_each_refusal_keeps_its_own_reason(monkeypatch) -> None:
    question = "MOVE-BETA의 연결 상태와 내 권한 알려 줘"
    text, _ = ask(monkeypatch, question, row("MOVE-BETA의 연결", "connection", "MOVE-BETA"), row("내 권한", "permissions"))
    assert text == f"MOVE-BETA는 {UNSURE} 마지막 관측 연결 상태를 확인할 수 없습니다.\n본인의 활성 권한 코드는 조회 권한이 없어 확인할 수 없습니다."
    question = "MOVE-BETA의 연결 상태 알려 주고 오늘 점심 메뉴도 알려 줘"
    text, built = ask(monkeypatch, question, row("MOVE-BETA의 연결", "connection", "MOVE-BETA"), row("오늘 점심", "OUT_OF_SCOPE"))
    assert text.startswith(f"MOVE-BETA는 {UNSURE} ") and execution.OUT_OF_SCOPE_TEXT in text and built.result_status == "DENIED"


def test_one_of_two_names(monkeypatch) -> None:
    question = "MOVE-BETA와 PACK-1의 연결 상태 알려 줘"
    found = reply(LINK, "PACK-1", {"runtimeState": {"connectionState": "ONLINE"}})

    async def call(_store, _job, _registration, _item, _position, request):
        return (found if request["target"] == "PACK-1" else QueryResult("DENIED")).stored()

    original = monkeypatch.setattr

    def keep(target, name, value, **extra):
        original(target, name, call if name == "_execute_call" else value, **extra)

    monkeypatch.setattr = keep
    text, built = ask(monkeypatch, question, row(question, "connection", "MOVE-BETA", "PACK-1"))
    assert "PACK-1의 마지막 관측 연결 상태는 연결됨입니다." in text and f"MOVE-BETA는 {UNSURE} 마지막 관측 연결 상태를 확인할 수 없습니다." in text
    assert built.result_status == "PARTIAL"


@pytest.mark.parametrize(("target_type", "value", "unsure"), [
    ("EQP", "MOVE-BETA", True), ("EQP_SCOPE", "MOVE-BETA", True), ("EQP_SCOPE", "ALL", False), ("LINE", "P9_LINE", True), ("LINE", "ALL", False),
    ("SERVICE", "tc-gateway", False), ("TRACE", "4bf92f3577b34da6", False), ("SYMBOL", "HsmsSession", False), (None, None, False), ("EQP", None, False),
])
def test_only_names_that_a_system_registers_may_be_missing(target_type, value, unsure) -> None:
    assert may_be_unregistered(target_type, value, TC) is unsure


def test_a_target_revoked_after_reading_was_registered(monkeypatch) -> None:
    kept = []
    original = execution._execute_need

    async def keep(*args):
        kept.append(await original(*args))
        return kept[-1]

    monkeypatch.setattr(execution, "_execute_need", keep)
    question = "어제 PACK-1의 통신 메시지 이름 보여 줘"
    ask(monkeypatch, question, row(question, "communications", "PACK-1", times=("T1",)), comm=comms("2026-12-13T01:00:00Z"))
    current = recheck(monkeypatch, kept[0], "messageName", "occurredAt")
    gathered = {"error": None, "requirements": [current], "hasFacts": False}
    draft = answer_draft(JOB, gathered, TC, question)
    assert current["inputs"][0]["status"] == "DENIED" and not draft.unsure
    assert any("조회 권한이 없어" in notice for notice in draft.notices) and not any("등록되지" in notice for notice in draft.notices)
