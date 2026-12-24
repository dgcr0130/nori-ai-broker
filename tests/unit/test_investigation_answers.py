"""이어서 조사한 결과로 만든 답입니다. 확인된 문제, 이어진 근거, 기록이 말하는 원인, 확인하지 못한 단계의 순서와 표현을 봅니다."""

import asyncio
import json

import pytest
from investigation_case import BODY, DEPLOYS, FROM, JOB, LOGS, STACK, Host, answer, follow_ups, investigate, load, need_item, raw, recheck, reply, trace

from nori_ai_broker import execution
from nori_ai_broker.answers import accepted_sentences, build_result, writing_input
from nori_ai_broker.host import QueryResult

RULES = load()
UNPROVEN = "위 기록만으로 장애 원인을 확정할 수는 없습니다."
UNKNOWN = "장애 원인은 확인할 수 없습니다. 확인된 관측만 보여 드립니다."


def asked(monkeypatch, rules=RULES, **answers):
    need = investigate(monkeypatch, Host(rules, **answers))
    draft, built = answer(rules, need)
    return need, draft, built


def in_order(text, *words):
    places = [text.index(word) for word in words]
    assert places == sorted(places), text


def test_an_answer_goes_from_the_problem_to_its_evidence(monkeypatch):
    _, _, built = asked(monkeypatch)
    text = built.assistant_text
    in_order(text, "2026-12-01 09:00:00부터 2026-12-01 10:00:00 전까지 B-1에 관해 확인한 내용입니다.", "서버 로그에는 오류 기록이 2건 있습니다(전체 3건).",
             "- 2026-12-01 09:30:00 lab-gate: 수준 오류, 이벤트 코드 POOL_EMPTY, 예외 IllegalStateException (같은 내용 2건, 2026-12-01 09:20:00부터 2026-12-01 09:30:00까지)",
             "처리 구간 보내기, 결과 오류, 오류 내용 응답이 없습니다", "통신 기록은 HELLO입니다.", "관련 코드(com.nori.lab.Pool.take)\n- lab-gate src/com/nori/lab/Pool.java:42",
             "첫 오류(2026-12-01 09:20:00) 직전의 배포\n- 2026-12-01 05:00:00 R-2: 배포 상태 완료",
             "서버 로그에 ‘Caused by: java.net.SocketTimeoutException: 응답이 없습니다’라고 기록돼 있습니다.", UNPROVEN)
    assert "R-1" not in text and "가능성" not in text and "STARTED" not in text  # 직전이 아닌 배포와 오류가 아닌 기록입니다
    assert trace(9) not in text and built.result_status == "PARTIAL"


@pytest.mark.parametrize(("name", "answers", "said"), [
    ("GATE_STATE_LOST", {}, "이 기간에 조사한 자료에는 GATE_STATE_LOST 기록이 없습니다."),
    ("OutOfMemoryError", {}, "이 기간에 조사한 자료에는 OutOfMemoryError 기록이 없습니다."),
    ("GATE_STATE_LOST", {"logs": QueryResult("DENIED", (), ())}, "확인한 자료에서 GATE_STATE_LOST 기록을 찾지 못했습니다."),
    ("IllegalStateException", {}, None),
])
def test_a_named_cause_that_was_not_recorded_is_told(monkeypatch, name, answers, said):
    host, question = Host(RULES, **answers), f"B-1에서 {name}가 난 장애 원인을 조사해 줘"
    monkeypatch.setattr(execution, "_execute_call", host.call)
    monkeypatch.setattr(execution, "_reserve_call", host.reserve)
    need = asyncio.run(execution._execute_need(None, JOB, RULES, need_item(RULES), {}, question))
    text = answer(RULES, need, question=question)[1].assistant_text
    assert said in text if said else "찾지 못했습니다" not in text and f"{name} 기록이 없습니다" not in text


@pytest.mark.parametrize(("cause", "logs", "said", "unknown", "status"), [
    ("OBS-1", [], "OBS-1(2026-12-01 09:01:00) 관측이 OBS-2(2026-12-01 09:05:00) 관측의 원인입니다.", None, "SUCCESS"),
    ("OBS-1", QueryResult("DENIED", (), ()), "관측의 원인입니다.", None, "PARTIAL"),
    (None, [], "관측보다 먼저 발생했습니다.", UNKNOWN, "PARTIAL"),
    (None, LOGS, "관측보다 먼저 발생했습니다.", UNPROVEN, "PARTIAL"),
])
def test_a_recorded_cause_is_not_called_unknown(monkeypatch, cause, logs, said, unknown, status):
    need = investigate(monkeypatch, Host(RULES, logs=logs, deploys=[]))
    main = need["inputs"][0]

    def event(observation, minute, before):
        record = {"observation": observation, "target": "B-1", "incident": "I-1", "time": f"2026-12-01T00:{minute}:00Z", "causeObservation": before}
        return {"record": record, "paths": {name: name for name in record}, "tool": "lab.talk", "row": observation, "scopes": main["scopes"][:1]}

    main["eventRecords"] = [event("OBS-1", "01", None), event("OBS-2", "05", cause)]
    built = answer(RULES, need)[1]
    assert built.assistant_text.count(said) == 1 and built.result_status == status, built.assistant_text
    assert [notice for notice in (UNKNOWN, UNPROVEN) if notice in built.assistant_text] == ([unknown] if unknown else [])
    if unknown:
        in_order(built.assistant_text, said, unknown)


def test_only_the_main_reading_is_reported_beside_the_answer(monkeypatch):
    report, = asked(monkeypatch)[2].payload["requirements"]
    assert report["observations"] == {"names": ["HELLO"]}


def stored(value):
    """DB(jsonb)에 저장했다 읽은 것처럼 객체의 칸을 길이와 글자 순으로 바꿉니다."""
    if isinstance(value, dict):
        return {name: stored(value[name]) for name in sorted(value, key=lambda name: (len(name.encode()), name.encode()))}
    return [stored(item) for item in value] if isinstance(value, (list, tuple)) else value


def test_an_answer_does_not_depend_on_the_stored_order_of_columns(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    saved = stored(need)
    assert [list(operand["facts"]) for operand in saved["inputs"]] != [list(operand["facts"]) for operand in need["inputs"]]
    (draft, built), (kept, answered) = answer(RULES, need), answer(RULES, saved)
    assert answered.assistant_text == built.assistant_text and "- lab-gate src/com/nori/lab/Pool.java:42" in built.assistant_text
    assert writing_input(kept) == writing_input(draft)


def test_code_is_cut_around_the_line_of_the_failure(monkeypatch):
    text = asked(monkeypatch)[2].assistant_text
    assert "line39();" in text and "line45();" in text and "line38();" not in text and "line46();" not in text
    # 예외 줄에 닿는 조각을 앞에 둡니다.
    pieces = [{"repository": "lab-gate", "path": "src/com/nori/lab/Other.java", "line": 1, "body": BODY},
              {"repository": "lab-gate", "path": "src/com/nori/lab/Pool.java", "line": 30, "body": BODY}]
    text = asked(monkeypatch, code={"com.nori.lab.Pool.take": pieces})[2].assistant_text
    in_order(text, "Pool.java:42", "Other.java:1")


@pytest.mark.parametrize(("deployed", "whole", "said"), [
    ("2026-12-01T00:05:00Z", True, True), ("2026-12-01T00:25:00Z", True, False), ("2026-11-30T23:00:00Z", True, False), ("2026-12-01T00:05:00Z", False, False)])
def test_a_possibility_needs_every_record_between_the_deploy_and_the_first_error(monkeypatch, deployed, whole, said):
    logs = LOGS if whole else reply("lab.logs", "B-1", LOGS, "PARTIAL", missing_fields=("truncatedItems",))
    text = asked(monkeypatch, logs=logs, deploys=[{"name": "R-3", "status": "DONE", "at": deployed}])[2].assistant_text
    line = "뒤에 확인된 첫 오류(2026-12-01 09:20:00)가 기록되어 서로 관련됐을 가능성이 있습니다."
    assert (line in text) == said, text
    assert ("가능성" in text) == said and UNPROVEN in text


def test_nothing_wrong_says_what_was_read_and_when(monkeypatch):
    fine = [LOGS[0]]
    _, draft, built = asked(monkeypatch, logs=fine, deploys=[])
    text = built.assistant_text
    in_order(text, "2026-12-01 09:00:00부터 2026-12-01 10:00:00 전까지 B-1에 관해", "통신 기록은 HELLO입니다.", "서버 로그에는 오류 기록이 없습니다(전체 1건).",
             "조사 기간과 그 앞 1일의 배포는 없습니다(0건).", UNKNOWN)
    assert "처리 추적" not in text and "관련 코드" not in text  # 이어 볼 오류가 없었던 단계입니다
    _, _, empty = asked(monkeypatch, talk=[], logs=[], deploys=[])
    assert empty.result_status == "EMPTY" and "서버 로그는 없습니다(0건)." in empty.assistant_text


def test_a_partial_read_never_says_there_was_none(monkeypatch):
    logs = reply("lab.logs", "B-1", [LOGS[0]], "PARTIAL", missing_fields=("truncatedItems",))
    text = asked(monkeypatch, logs=logs)[2].assistant_text
    assert "서버 로그는 확인한 1건 가운데 오류 기록을 찾지 못했습니다." in text and "오류 기록이 없습니다" not in text
    assert "서버 로그는 한 번에 100건까지만 받을 수 있어 일부만 확인했습니다." in text


def test_errors_are_answered_even_without_main_records(monkeypatch):
    _, _, built = asked(monkeypatch, talk=[])
    in_order(built.assistant_text, "서버 로그에는 오류 기록이 2건 있습니다", "통신 기록은 없습니다(0건).", UNPROVEN)
    _, _, built = asked(monkeypatch, talk=QueryResult("DENIED"))
    assert "서버 로그에는 오류 기록이 2건 있습니다" in built.assistant_text and "조회 권한이 없어" in built.assistant_text
    assert built.result_status == "PARTIAL"


@pytest.mark.parametrize(("failure", "reason"), [("DENIED", "조회 권한이 없어"), ("SOURCE_UNAVAILABLE", "원천 시스템의 응답을 받지 못해"),
                                                ("TIMEOUT", "조회가 제한 시간 안에 끝나지 않아")])
def test_an_unread_step_is_named_with_its_reason(monkeypatch, failure, reason):
    text = asked(monkeypatch, logs=reply("lab.logs", "B-1", status=failure))[2].assistant_text
    assert f"서버 로그는 {reason} 확인하지 못했습니다." in text and "처리 추적·관련 코드는 앞 조회의 값을 확정하지 못해 조회하지 못했습니다." in text
    assert "오류 기록" not in text and "서버 로그는 없습니다" not in text


def test_a_denied_step_does_not_tell_whether_there_was_data(monkeypatch):
    texts = {asked(monkeypatch, deploys=found)[2].assistant_text for found in (reply("lab.deploys", "B-1", status="DENIED"),
                                                                             reply("lab.deploys", "B-1", DEPLOYS, status="DENIED"))}
    text, = texts
    assert "배포는 조회 권한이 없어 확인하지 못했습니다." in text and "R-2" not in text


def test_steps_left_by_the_limits_are_told(monkeypatch):
    text = asked(monkeypatch, load(raw(tools=4)))[2].assistant_text
    assert "처리 추적은 한 질문에서 조회할 수 있는 횟수를 넘어 더 조회하지 못했습니다." in text
    assert "관련 코드는 한 질문에서 조회할 수 있는 횟수를 넘어 조회하지 못했습니다." in text
    host = Host(RULES)
    host.refusals = {"lab.trace": "TIME_LIMIT", "lab.code": "TIME_LIMIT"}
    text = answer(RULES, investigate(monkeypatch, host))[1].assistant_text
    assert "처리 추적·관련 코드는 답을 쓸 시간을 남겨야 해서 조회하지 못했습니다." in text


def test_a_step_revoked_after_reading_is_not_in_the_answer(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    _, built = answer(RULES, recheck(monkeypatch, need, lambda scope: scope.tool_id == "lab.logs"))
    text = built.assistant_text
    assert "서버 로그는 조회 권한이 없어 확인하지 못했습니다." in text and "통신 기록은 HELLO입니다." in text
    assert not any(word in text + repr(built.evidence) for word in ("POOL_EMPTY", "Pool.java", trace(1), "연결 풀", "2건"))


def test_two_targets_keep_the_same_words_for_each(monkeypatch):
    needs = [investigate(monkeypatch, Host(RULES, logs=[], deploys=[]), need_item(RULES, index=index, target=target)) for index, target in ((1, "B-1"), (2, "B-2"))]
    text = answer(RULES, *needs, question="B-1과 B-2 장애 원인을 조사해 줘")[1].assistant_text
    first, second = text.split("B-2에 관해")
    assert all("서버 로그는 없습니다(0건)." in part and "배포는 없습니다(0건)." in part and UNKNOWN in part for part in (first, second))


def test_steps_are_grouped_by_name_and_errors_come_first_for_the_model(monkeypatch):
    logs = [LOGS[0] | {"at": f"2026-12-01T00:{number:02d}:00Z"} for number in range(40, 59)] + LOGS[1:]
    _, draft, _ = asked(monkeypatch, logs=logs)
    groups = json.loads(writing_input(draft)["text"])["groups"]
    assert [group["about"].split(" · ")[0] for group in groups] == ["서버 로그", "처리 추적", "처리 추적", "B-1", "관련 코드", "관련 코드", "배포"]
    assert all("INFO" not in item["text"] and "수준 정보" not in item["text"] for item in groups[0]["facts"])
    # 다 보낼 수 없으면 단계마다 앞의 것부터 고르게 남깁니다.
    few = json.loads(writing_input(draft, 7)["text"])["groups"]
    assert [len(group["facts"]) for group in few] == [1] * 7 and "오류 기록 2건" in few[0]["facts"][0]["text"]


def test_long_logs_do_not_push_other_steps_out(monkeypatch):
    stack = STACK + "".join(f"\n\tat org.frame.Deep{number}.call(Deep{number}.java:{number})" for number in range(300))
    _, draft, _ = asked(monkeypatch, logs=[LOGS[1] | {"text": stack, "event": f"E_{number}", "trace": trace(number)} for number in range(9)])
    assert len(writing_input(draft)["text"].encode()) < 7212


@pytest.mark.parametrize(("text", "words", "kept"), [
    ("서비스 lab-gate의 이벤트 코드는 POOL_EMPTY, 예외는 IllegalStateException입니다.", ["POOL_EMPTY"], True), ("장애 원인은 연결 풀 고갈입니다.", ["POOL_EMPTY"], False),
    ("B-1의 장애 원인은 POOL_EMPTY입니다.", ["POOL_EMPTY"], False), ("R-2 배포로 인해 POOL_EMPTY 오류가 발생했습니다.", ["R-2", "POOL_EMPTY"], False),
    ("R-2 배포가 원인일 가능성이 있습니다.", ["R-2"], False), ("장애는 R-2 배포와 관련됐을 가능성이 있습니다.", ["R-2"], False)])
def test_the_model_cannot_name_a_cause(monkeypatch, text, words, kept):
    need, draft, _ = asked(monkeypatch)
    numbers = [next(item.number for item in draft.facts if word in item.text) for word in words]
    accepted, _ = accepted_sentences({"sentences": [{"text": text, "facts": numbers}]}, draft, draft)
    built = build_result({"error": None, "requirements": [need | {"investigation": True}], "hasFacts": True}, draft, accepted)
    assert (text in built.assistant_text) == kept and "서버 로그의 오류 기록\n" in built.assistant_text


def test_registered_problems_of_the_main_read_are_told_the_same_way(monkeypatch):
    rules = load(raw(follow_ups()[3:], problem={"names": []}))
    text = asked(monkeypatch, rules, talk=[{"name": "ALARM", "at": FROM}])[2].assistant_text
    in_order(text, "통신 기록에는 오류 기록이 1건 있습니다(전체 1건).", "ALARM", "배포")


def test_document_guides_follow_what_was_found(monkeypatch):
    need = investigate(monkeypatch, Host(RULES))
    body = "연결 풀의 크기를 확인하고 다시 시작합니다."
    reference = {"bucket": "docs", "objectKey": "guide.md", "revision": "a" * 64, "aclRevision": "1"}
    parent = reference | {"title": "운영 안내", "section": "연결 절차", "lineFrom": 1, "lineTo": 1, "body": body}
    need |= {"supplement": {"error": None, "parents": [parent], "documents": [reference], "scopes": need["inputs"][0]["scopes"][:1]}}
    draft, built = answer(RULES, need)
    in_order(built.assistant_text, "서버 로그에는 오류 기록이", "라고 기록돼 있습니다.", UNPROVEN, body)
    number = next(item.number for item in draft.facts if item.document)
    accepted, reasons = accepted_sentences({"sentences": [{"text": "연결 풀의 크기를 확인하고 다시 시작합니다.", "facts": [number]}]}, draft, draft)
    assert reasons == []
    gathered = {"error": None, "requirements": [need | {"investigation": True}], "hasFacts": True}
    in_order(build_result(gathered, draft, accepted).assistant_text, "서버 로그에는 오류 기록이", UNPROVEN, body)
