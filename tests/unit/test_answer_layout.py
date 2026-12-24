"""답과 모델 입력의 모양입니다. 묶음 사실, 원문을 푼 문장, 비공개 값, 제목, 근거 번호, 회수된 권한, 작성 대기를 봅니다."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from answer_cases import DAY, JOB, answered, drafted, fact, gathered, need, number, operand, registration, scope
from test_answer_writing import LABELS, compose
from test_model_sentences import CASES, LINK, draft_of, judged, rows, sent_error

from nori_ai_broker import answers, execution, scheduler
from nori_ai_broker.answers import restyled_result, writing_input
from nori_ai_broker.wire import mask_text


def made(case, *sentences):
    """`sentences`는 (문장, 사실 글에 있는 낱말들)입니다. (답 글, 결과, 버린 이유)를 돌려줍니다."""
    question, needs, options = CASES[case]
    results, draft = drafted(*needs, question=question, **options)
    built, reasons = answered(results, draft, *[(text, [number(draft, *words)]) for text, words in sentences])
    return built.assistant_text, built, reasons


# 보내는 사실

def test_values_of_one_field_are_one_fact_with_names() -> None:
    assert [item.text for item in draft_of("fleet").facts] == [
        "설비 전체 6건: CMP_001, ETCH-07, CVD-12, PHOTO_3, CLN_003, IMP-01",
        "연결 상태별: 연결됨 4건(CMP_001, CVD-12, CLN_003, IMP-01), 연결 끊김 2건(ETCH-07, PHOTO_3) / 전체 6건"]


def test_a_partly_read_list_is_never_called_whole() -> None:
    draft = draft_of("part")
    fact_, = draft.facts
    assert fact_.text.startswith("확인한 12건 중 통신 메시지 이름별: ") and "전체" not in fact_.text
    assert judged(draft, "CMP_001의 통신 메시지는 전체 12건입니다.", [fact_]) is not None
    assert judged(draft, "CMP_001의 통신 메시지 이름은 S6F11입니다.", [fact_]) is not None


def test_a_count_without_rows_adds_no_other_total() -> None:
    assert [item.text for item in draft_of("none").facts] == ["통신 건수 0건 (없음이 확정됨)"]
    assert [item.text for item in draft_of("last").facts] == ["마지막 에러 발생 시각 2026-12-24 10:03:11"]


def test_more_than_ten_names_are_left_to_the_list() -> None:
    names = rows(*(f"EQP-{index}" for index in range(12)))
    states = rows(*["CONNECTED", "DISCONNECTED"] * 6)
    _, draft = drafted(need(operand({"e": fact("설비 ID", names), "s": fact("연결 상태", states, display=LINK)})))
    assert draft.facts[0].text == "설비 전체 12건" and "연결됨 6건(EQP-0, EQP-2" in draft.facts[1].text


def test_a_default_period_of_whole_days_is_told_in_days() -> None:
    text, _, _ = made("deploys")
    assert "기간을 말씀하지 않아 최근 30일(2026-11-24 12:00:00부터 2026-12-24 12:00:00 전까지)을 조회했습니다." in text
    assert "최근 30일" in json.loads(writing_input(draft_of("deploys"))["text"])["groups"][0]["about"]
    assert "최근 24시간" in made("errors")[0]


@pytest.mark.parametrize(("case", "text", "words"), [
    ("deploys", "배포는 30일에 있었으며 전체 3건입니다.", ["배포 전체"]),
    ("fleet", "연결 끊긴 설비는 ETCH-07입니다.", ["연결 상태별"]),
    ("fleet", "연결 끊긴 설비는 CMP_001, PHOTO_3 2대입니다.", ["연결 상태별"]),
    ("fleet", "연결된 설비는 2대, 연결 끊긴 설비는 4대입니다.", ["연결 상태별"]),
    ("fleet", "ETCH-07은 연결되어 있습니다.", ["연결 상태별"]),
    ("fleet", "모든 설비가 연결되어 있습니다.", ["연결 상태별"]),
    ("params", "파라미터는 전체 4건이며 125입니다.", ["전체 4건"]),
    ("messages", "S1F1은 3번 수신되었습니다.", ["이름별"]),
    ("compare", "CMP_001은 389건, ETCH-07은 412건입니다.", ["더 많"]),
    ("options", "AUTO_RECONNECT는 사용 중입니다.", ["AUTO_RECONNECT, 사용 여부"]),
])
def test_wrong_pairs_are_dropped(case: str, text: str, words: list[str]) -> None:
    draft = draft_of(case)
    assert judged(draft, text, [draft.facts[number(draft, *words) - 1]]) is not None


# 원문을 푼 문장

LOG = "2026-12-24 10:01:11 WARN disk check of eqp=CMP_001 returned status 7"


@pytest.mark.parametrize(("body", "question", "text"), [
    # 원문에 이유가 없으면 질문이 이유를 물어도 단정하지 못합니다.
    (LOG, "CMP_001 왜 실패했어?", "CMP_001은 상태 7 때문에 실패했습니다."),
    ("send failed eqp=CMP_001 code=7 retry later", "CMP_001 왜 실패했어?", "CMP_001은 코드 7로 인해 전송에 실패했습니다."),
    # 질문에만 있는 말은 근거가 아닙니다.
    (LOG, "CMP_001 디스크 부족해?", "CMP_001의 디스크가 부족합니다."),
    ("send failed eqp=CMP_001 reason=timeout after 3000ms", "디스크 부족 때문이야?", "CMP_001은 디스크 부족으로 전송에 실패했습니다."),
    # 원문의 사실과 어긋난 말입니다.
    ("send failed eqp=CMP_001 reason=timeout after 3000ms", "CMP_001 로그", "CMP_001의 전송이 3번 실패했습니다."),
    ("send failed eqp=CMP_001 reason=timeout after 3000ms", "CMP_001 로그", "CMP_001은 연결 거부로 전송에 실패했습니다."),
    ("eqp=CMP_001 is not connected to host 10", "CMP_001 로그", "CMP_001은 호스트에 연결되었습니다."),
    ("eqp=CMP_001 connected to host 10 port 5000", "CMP_001 로그", "CMP_001은 호스트에 연결되지 않았습니다."),
    ("eqp=CMP_001 connected to host 10 port 5000", "CMP_001 로그", "CMP_001은 정상적으로 연결되었습니다."),
    ("while (attempts < MAX_RETRY) send(m); int MAX_RETRY = 3;", "재시도 몇 번 해?", "재시도하지 않고 3번 중단합니다."),
])
def test_a_reading_the_source_does_not_say_is_dropped(body: str, question: str, text: str) -> None:
    item = need(operand({"m": fact("에러 내용", rows(body)), "t": fact("에러 발생 시각", rows("2026-12-24T01:01:11Z"), "instant")}, target="CMP_001"))
    results, draft = drafted(item, question=question)
    built, reasons = answered(results, draft, (text, [1]))
    assert len(reasons) == 1 and text not in built.assistant_text and body in built.assistant_text


def test_a_reading_of_the_source_is_answered_with_the_source() -> None:
    text = "CMP_001 메시지는 3000ms 후 타임아웃이 발생하여 실패했습니다."
    answer, _, reasons = made("why", (text, ["reason=timeout"]))
    assert reasons == [] and answer.startswith(text) and "    send failed eqp=CMP_001 reason=timeout after 3000ms" in answer


def test_the_source_of_a_row_cut_from_the_list_is_added() -> None:
    bodies = [f"send failed eqp=CMP_{index:03d} reason=timeout after {index}ms at step {index} " + "x" * 200 for index in range(60)]
    item = need(operand({"m": fact("에러 내용", rows(*bodies)), "e": fact("에러 번호", rows(*range(60)), "integer")}))
    results, draft = drafted(item, question="에러 로그 보여줘")
    cited = next(entry for entry in draft.facts if "CMP_059" in entry.text)
    text = "CMP_059의 전송이 타임아웃으로 실패했습니다."
    built, reasons = answered(results, draft, (text, [cited.number]))
    assert reasons == [] and built.assistant_text.startswith(text) and bodies[59] in built.assistant_text
    assert bodies[59] not in answered(results, draft)[0].assistant_text


# 되풀이한 문장

def failed(index):
    """에러 로그 한 행을 풀어 쓴 문장과, 그 행의 사실을 찾을 낱말입니다."""
    return f"CMP_00{index}의 전송이 타임아웃으로 실패했습니다.", [f"[kafka-{index}]"]


def told_errors(*sentences, question="에러 로그 보여줘"):
    """이름이 있는 에러 네 행으로 답합니다. (결과, 버린 이유)를 돌려줍니다."""
    item = need(operand({"n": fact("에러 번호", rows("ERR-1", "ERR-2", "ERR-3", "ERR-4")), "m": fact("에러 내용", rows(*map(sent_error, range(1, 5)))),
                         "t": fact("에러 발생 시각", rows(*(f"2026-12-24T01:0{index}:11.123Z" for index in range(1, 5))), "instant")}))
    results, draft = drafted(item, question=question)
    return answered(results, draft, *((text, [next(entry.number for entry in draft.facts if entry.row == ("가장" not in words[0]) and all(
        word in entry.text for word in words))]) for text, words in sentences))


def test_a_row_sentence_is_left_out_when_a_group_sentence_answers() -> None:
    latest = ("가장 최근 에러는 CMP_004의 전송이 타임아웃으로 실패한 것입니다.", ["가장 최근", "[kafka-4]"])
    built, reasons = told_errors(latest, failed(1), failed(2))
    text = built.assistant_text
    assert reasons == [] and latest[0] in text and failed(1)[0] not in text and failed(2)[0] not in text and sent_error(1).split("\n")[0] in text
    # 고른 행의 문장이 없거나, 하나만 또는 모든 행을 풀어 썼으면 남깁니다.
    for kept in ([failed(1), failed(2)], [latest, failed(1)], [latest, *map(failed, range(1, 5))]):
        built, reasons = told_errors(*kept)
        assert reasons == [] and all(sentence in built.assistant_text for sentence, _ in kept)


def test_a_row_the_question_names_is_still_told() -> None:
    latest = ("가장 최근 에러는 CMP_004의 전송이 타임아웃으로 실패한 것입니다.", ["가장 최근", "[kafka-4]"])
    built, reasons = told_errors(latest, failed(1), failed(2), question="ERR-2 에러 로그랑 마지막 에러 보여줘")
    assert reasons == [] and failed(2)[0] in built.assistant_text and failed(1)[0] not in built.assistant_text


# 값만 말한 문장

@pytest.mark.parametrize(("case", "text", "words"), [
    ("ports", "포트 상태는 IN_SERVICE 3건, OUT_OF_SERVICE 1건입니다.", ["포트 상태별"]),
    ("ports", "포트 ID LP02는 OUT_OF_SERVICE 상태입니다.", ["포트 ID LP02"]),
    ("compare", "CMP_001의 통신 건수가 ETCH-07보다 23건 더 많습니다.", ["더 많"]),
    ("errors", "에러 건수는 4건입니다.", ["에러 건수"]),
])
def test_a_sentence_of_values_alone_is_left_to_the_server(case: str, text: str, words: list[str]) -> None:
    answer, _, reasons = made(case, (text, words))
    # 맞는 문장이므로 어긋난 문장과 다른 이유로 남깁니다.
    assert judged(draft_of(case), text, [draft_of(case).facts[number(draft_of(case), *words) - 1]]) is None
    assert reasons == ["SERVER_ANSWERED"] and answer == made(case)[0]


def test_a_sentence_of_a_source_may_say_values_too() -> None:
    question, needs, options = CASES["errors"]
    results, draft = drafted(*needs, question=question, **options)
    text = "에러는 4건이며, 가장 최근 에러는 CMP_004의 전송이 타임아웃으로 실패한 것입니다."
    built, reasons = answered(results, draft, (text, [number(draft, "에러 건수"), number(draft, "가장 최근(")]))
    assert reasons == [] and text in built.assistant_text


# 비공개 값

def test_an_undisclosed_row_is_shown_without_making_the_answer_partial() -> None:
    text, built, _ = made("params")
    draft = draft_of("params")
    kept = repr((built.payload, built.evidence, writing_input(draft)))
    assert "password — 파라미터 값 비공개(값은 등록되어 있음), 현재 적용 여부 아니요" in text and built.result_status == "SUCCESS"
    assert "표시하지 않아" not in text and "비공개(값은 등록되어 있음)" in kept and "[비공개]" not in text
    assert mask_text(text) == text and "[마스킹]" not in kept


@pytest.mark.parametrize("secret", ["abcd1234!", "user@example.com", "010-1234-5678"])
def test_a_real_secret_is_still_hidden(secret: str) -> None:
    item = need(operand({"n": fact("파라미터 이름", rows("PRESSURE_MAX", "password")), "v": fact("파라미터 값", rows("125", secret))}))
    results, draft = drafted(item, question="파라미터 값 알려줘")
    built, _ = answered(results, draft)
    assert secret not in repr((built.assistant_text, built.payload, built.evidence, writing_input(draft)))
    assert built.result_status == "PARTIAL" and "보호 대상 표기가 있는 1건" in built.assistant_text


# 제목과 근거 번호

@pytest.mark.parametrize(("case", "title"), [("params", "CMP_001의 파라미터 4건"), ("ports", "CMP_001의 포트 4건"), ("fleet", "전체 설비 6건")])
def test_a_list_title_names_what_is_listed(case: str, title: str) -> None:
    assert made(case)[0].splitlines()[0] == title


def test_the_same_reference_is_written_once_after_the_last_sentence() -> None:
    first, second = "CMP_001의 전송이 타임아웃으로 실패했습니다.", "CMP_002의 전송이 타임아웃으로 실패했습니다."
    results, draft = drafted(need(*(operand({"m": fact("에러 내용", {f"e{index}": sent_error(index)})}, target=f"CMP_00{index}") for index in (1, 2))),
                             question="CMP_001이랑 CMP_002 에러 로그 보여줘")
    built, reasons = answered(results, draft, (first, [number(draft, "[kafka-1]")]), (second, [number(draft, "[kafka-2]")]))
    assert reasons == [] and f"{first}[1] {second}[2]" in built.assistant_text
    built, reasons = told_errors(("가장 최근 에러는 CMP_004의 전송이 타임아웃으로 실패한 것입니다.", ["가장 최근("]),
                                 ("가장 이른 에러는 CMP_001의 전송이 타임아웃으로 실패한 것입니다.", ["가장 이른("]))
    text = built.assistant_text
    assert reasons == [] and text.count("[1]") == 1 and text.endswith("[1]")
    assert [sentence["citations"] for sentence in built.payload["answer"]["sentences"]] == [[1]] * len(built.payload["answer"]["sentences"])
    saved = {"answer": built.payload["answer"], "evidence": [dict(item) for item in built.evidence], "dependencies": built.source_dependencies}
    for form in ("LIST", "BRIEF", "RESTYLE"):
        again = restyled_result(JOB, gathered() | {"restyled": form, "restyledSnapshot": saved, "restyledScopes": []})
        assert again.assistant_text.count("[1]") == 1 and again.assistant_text.endswith("[1]")
        assert all(sentence["citations"] for sentence in again.payload["answer"]["sentences"])


# 앞 조회의 값으로 정한 대상

def bound(**extra):
    """`EQP-HIDDEN`이라는 이름과 기간은 앞 조회의 `binding` 값에서 나왔습니다."""
    period = ["2026-12-20T01:02:03Z", "2026-12-21T01:02:03Z"]
    return need(operand({"id": fact("실행 ID", rows("run-1"))}, target="EQP-HIDDEN", period=period, inputScopes=[scope("binding", "name")],
                        bindings={"target": {"value": "EQP-HIDDEN"}}, **extra),
                identifier="00000000-0000-5000-8000-000000000001", confirmedPeriod=period)


@pytest.mark.parametrize(("verdict", "reason"), [("DENY", "조회 권한이 없어"), ("UNKNOWN", "권한 확인을 일시적으로 할 수 없어")])
def test_a_name_from_a_revoked_value_is_nowhere(monkeypatch: pytest.MonkeyPatch, verdict: str, reason: str) -> None:
    async def decide(*_: object, scopes, **__: object) -> dict:
        return {item: verdict if item.row_id == "binding" else "ALLOW" for item in scopes}

    monkeypatch.setattr(execution, "decide_scopes", decide)
    job = JOB | {"owner_system": "tc", "owner_subject": "u", "attempt": 1, "ownership": 1, "worker_id": JOB["id"], "revision": "r",
                 "expires_at": datetime.now(UTC), "delegation": "", "permission_digest": "", "permission_codes": ["READ"]}
    seen = need(operand({"id": fact("실행 ID", rows("run-9"))}), identifier="00000000-0000-5000-8000-000000000002")
    before = gathered(*(item | {"permissions": ["READ"], "sources": []} for item in (seen, bound())))
    current = asyncio.run(execution._current_results(SimpleNamespace(access=None), job, before))
    draft = answers.answer_draft(job, current, registration(LABELS), "앞에서 찾은 설비의 실행 보여줘", "2026-12-24T03:00:00Z")
    built, _ = answered(current, draft)
    kept = repr((current, writing_input(draft), built))
    assert "EQP-HIDDEN" not in kept and "2026-12-20" not in kept and "10:02:03" not in kept
    assert "run-9" in built.assistant_text and f"실행 ID 값은 {reason} 확인할 수 없습니다" in built.assistant_text


def test_a_heading_from_an_earlier_value_needs_its_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = need(operand({}, "EMPTY", target="EQP-HIDDEN", period=DAY, inputScopes=[scope("binding", "name")]), requested=["state"],
                 identifier="r2") | {"sources": ["second"]}
    # 풀어 쓸 글이 있어야 모델에 보냅니다.
    log = need(operand({"memo": fact("실행 로그", {"r1": "send failed after 3000ms"})}, period=DAY))
    results = gathered(log | {"sources": ["first"]}, empty)
    _, sent = compose(monkeypatch, results, registration(LABELS), {"structured": {}})
    (scopes, _, sources, data), = sent
    assert "EQP-HIDDEN" in data["text"] and ("binding", "name") in {(item["rowId"], item["fieldId"]) for item in scopes}
    assert sources == ["first", "second"]


# 작성 차례를 기다리다 만료되는 작업

@pytest.mark.parametrize(("stage", "left", "ready", "failed"), [
    ("answer.write", scheduler.WRITING_WAIT_SECONDS, True, True),
    ("answer.write", scheduler.WRITING_WAIT_SECONDS + 1, False, False),
    ("answer.check", scheduler.CHECK_WAIT_SECONDS, True, True),
    ("answer.check", scheduler.CHECK_WAIT_SECONDS + 1, False, False),
    ("classification", 1, False, False),
])
def test_waiting_for_the_writer_ends_before_the_job_expires(monkeypatch: pytest.MonkeyPatch, stage: str, left: int, ready: bool, failed: bool) -> None:
    saved, retired = [], []

    async def one(_db: object, query: str, _values: tuple) -> dict | None:
        return None if "SELECT 1" in query else {"state": "PENDING"}

    async def calls(*_: object) -> list:
        return [{"stage": stage, "state": "PENDING", "endpoint": None}]

    async def wait(*_: object) -> str:
        return "WAITING"

    async def retire(_db: object, call: dict, _now: object) -> None:
        retired.append(call["stage"])

    async def execute(_query: str, values: tuple) -> None:
        saved.append((values[0].obj, values[2]))

    for name, value in (("one", one), ("latest_calls", calls), ("reserve_call", wait), ("retire_call", retire)):
        monkeypatch.setattr(scheduler, name, value)
    now = datetime(2026, 12, 24, 3, tzinfo=UTC)
    job = {"id": UUID(int=1), "expires_at": now + timedelta(seconds=left)}
    assert asyncio.run(scheduler.reserve_stages(SimpleNamespace(execute=execute), job, SimpleNamespace(endpoints={}), now)) == (ready, None)
    assert (saved, retired) == (([({"error": "LLM_UNAVAILABLE"}, stage)], [stage]) if failed else ([], []))
    assert scheduler.WRITING_WAIT_SECONDS > answers.FINISH_SECONDS
    # 실제 확인에서 가장 오래 걸린 21.8초를 다 써도 답을 확정할 시간이 남아야 합니다.
    assert scheduler.CHECK_WAIT_SECONDS >= answers.FINISH_SECONDS + 21.8
