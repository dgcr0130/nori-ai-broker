"""로그에서 찾을 낱말과 읽을 코드 파일을 질문의 말에서 읽는지, 그대로 조회하고 답하는지 확인합니다."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_prior_times
from classified import context, graph, only, row
from conftest import TC_TOOLS, workflow
from searching import FILE_READ, SEARCHES, SUMMARY, registered, unsearched
from test_prior_times import COMM, reply

from nori_ai_broker import execution
from nori_ai_broker.answers import answer_draft, build_result
from nori_ai_broker.host import _validate_query
from nori_ai_broker.understanding.convert import to_plan
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.reading import build_reading, choices
from nori_ai_broker.understanding.sought import read_file, read_search, sendable
from nori_ai_broker.understanding.types import ContextRef, RefKind, RefTag


TC = workflow("tc")
BARE = unsearched()
ERRORS, SERVICE, EQUIPMENT = SEARCHES["serverErrors"], SEARCHES["serverLogs"], SEARCHES["equipmentLogs"]
LOGS, FILE, CODE = "tc.logs.service", "tc.code.read", "tc.code.search"
GATEWAY, HSMS = "tc-gateway", "HsmsSession.java"
CUT = {"status": "PARTIAL", "missing_fields": ("itemLimit",)}


# 1. 낱말 읽기

@pytest.mark.parametrize(("intent", "names", "question", "words"), [
    # 따옴표
    ("serverLogs", (GATEWAY,), "tc-gateway 로그 중에 “connection refused”가 포함된 줄 보여 줘", ("connection refused",)),
    ("serverLogs", (GATEWAY,), "tc-gateway 로그에서 'heartbeat'를 찾아줘", ("heartbeat",)),
    ("serverLogs", (GATEWAY,), "tc-gateway의 “REDIS” 로그 보여 줘", ("REDIS",)),
    # 들어간·포함된·있는·나오는
    ("serverLogs", (GATEWAY,), "오늘 tc-gateway 로그에서 REDIS가 들어간 줄만 찾아 주세요.", ("REDIS",)),
    ("serverLogs", (), "재시작이 포함된 로그 보여줘", ("재시작",)),
    ("serverErrors", ("tc-business",), "비즈니스 서버 오류 로그에서 timeout이 나오는 줄만", ("timeout",)),
    ("serverLogs", (), "connection refused가 있는 로그 찾아 줘", ("connection refused",)),
    ("serverLogs", (GATEWAY,), "tc-gateway 로그에 GW_READ_TIMEOUT이 있는지 봐 줘", ("GW_READ_TIMEOUT",)),
    # 다른 서비스를 대상으로 말했으면 설비 이름도 찾을 글자입니다
    ("serverLogs", (GATEWAY,), "tc-gateway 로그에서 ETCH-21이 들어간 줄만", ("ETCH-21",)),
    # 검색
    ("serverLogs", (GATEWAY, "게이트웨이"), "게이트웨이 로그를 S6F11로 검색해 줘", ("S6F11",)),
    ("serverLogs", (), "어제 로그를 재접속으로 검색해 줘", ("재접속",)),
    # 관련
    ("serverLogs", (), "Kafka 관련 로그 보여 줘", ("Kafka",)),
    ("serverErrors", (), "REDIS와 관련된 경고 로그가 있어?", ("REDIS",)),
    ("serverLogs", (GATEWAY, "게이트웨이"), "게이트웨이 로그 중에서 REDIS 관련 내용만 보여 줘", ("REDIS",)),
    ("serverLogs", (GATEWAY,), "tc-gateway 로그에서 REDIS를 포함하고 WARN인 줄", ("REDIS",)),
    ("serverLogs", (GATEWAY,), "tc-gateway 로그에 REDIS가 몇 번 나와?", ("REDIS",)),
    ("serverLogs", (), "trace 4bf92f3577b34da6 들어간 로그", ("4bf92f3577b34da6",)),
    # 라는 문구
    ("serverLogs", (), "DEADLOCK이라는 문구가 있는 로그 찾아 줘", ("DEADLOCK",)),
    ("serverLogs", (), "타임아웃이라는 단어가 들어간 로그", ("타임아웃",)),
    ("serverLogs", (), "‘오류’라는 단어가 들어간 로그", ("오류",)),  # 따옴표로 묶었으면 수준이 아니라 글자입니다
    # 둘 이상
    ("serverLogs", (), "REDIS와 timeout이 둘 다 들어간 줄", ("REDIS", "timeout")),
    ("serverLogs", (), "REDIS가 들어가고 timeout도 들어간 로그", ("REDIS", "timeout")),
    # 기록을 가리키는 말 바로 앞에 붙인 영문·숫자 이름
    ("serverLogs", (GATEWAY,), "오늘 tc-gateway REDIS 로그 보여 줘", ("REDIS",)),
    ("serverErrors", (GATEWAY, "gateway"), "gateway의 Kafka 오류 로그", ("Kafka",)),
    ("serverLogs", (), "RedisCommandTimeoutException 로그 있어?", ("RedisCommandTimeoutException",)),
    ("serverLogs", (), "GW_SELF_FENCE_QUIESCED 줄만", ("GW_SELF_FENCE_QUIESCED",)),
    ("serverLogs", ("tc-ui-backend",), "UI backend outbox 로그", ("outbox",)),
    ("serverErrors", (), "DB 오류 있었나요?", ("DB",)),
    ("serverErrors", (), "HSMS WARN 로그", ("HSMS",)),
    ("serverLogs", (), "REDIS 최근 로그 보여 줘", ("REDIS",)),
    ("serverLogs", (), "REDIS timeout 로그", ("REDIS", "timeout")),
    ("serverLogs", (), "REDIS 로그에서 timeout이 들어간 줄", ("REDIS", "timeout")),
    ("serverLogs", (), "“connection refused” 로그 보여 줘", ("connection refused",)),
    ("equipmentLogs", ("PACK-1",), "오늘 PACK-1 S6F11 로그 보여 줘", ("S6F11",)),
    ("serverErrors", (), "NullPointerException 뜬 적 있나요, TC 서버 통틀어서", ("NullPointerException",)),
    # 통신 로그
    ("communications", ("PVD-3",), "PVD-3 통신 로그에서 “ALARM”이 들어간 것만", ("ALARM",)),
    ("communications", ("PVD-3",), "오늘 PVD-3 통신 기록 중 본문에 S6F11이 있는 줄", ("S6F11",)),
])
def test_the_words_to_look_for(intent, names, question, words):
    found = read_search(question, names, (), TC, TC.intents[intent])
    assert found and (found.texts, found.either, found.excluded, found.unread) == (words, False, (), ())


@pytest.mark.parametrize(("question", "words"), [
    ("REDIS나 KAFKA가 들어간 로그", ("REDIS", "KAFKA")),
    ("REDIS, KAFKA 중 하나라도 들어간 로그", ("REDIS", "KAFKA")),
    ("REDIS 또는 KAFKA가 포함된 줄", ("REDIS", "KAFKA")),
    ("REDIS가 들어간 로그와 KAFKA가 들어간 로그 보여 줘", ("REDIS", "KAFKA")),
    ("REDIS와 KAFKA 로그 보여 줘", ("REDIS", "KAFKA")),
    ("REDIS 로그와 KAFKA 로그 보여 줘", ("REDIS", "KAFKA")),
])
def test_one_of_the_words_is_enough(question, words):
    found = read_search(question, (), (), TC, TC.intents["serverLogs"])
    assert found and found.either and found.texts == words


@pytest.mark.parametrize("question", ["REDIS가 들어가지 않은 로그", "REDIS가 들어간 줄은 빼고 로그 보여 줘", "REDIS가 없는 로그", "로그에서 REDIS는 제외하고 보여 줘", "REDIS 로그는 빼고 보여 줘"])
def test_words_that_must_not_be_there(question):
    found = read_search(question, (), (), TC, TC.intents["serverLogs"])
    assert found and (found.texts, found.excluded) == ((), ("REDIS",))


@pytest.mark.parametrize(("intent", "names", "question"), [
    ("serverErrors", (GATEWAY,), "오늘 tc-gateway 오류 로그 보여 줘"),
    ("serverErrors", (), "경고 로그 보여 줘"),
    ("serverErrors", (), "경고가 포함된 로그 보여 줘"),
    ("serverErrors", (), "서버에 오류가 있는 로그만 보여 줘"),
    ("serverLogs", (GATEWAY,), "게이트웨이 로그에서 WARN만 보여 줘"),
    ("communications", ("PVD-3",), "PVD-3 통신 로그 보여 줘"),
    ("communications", ("PVD-3",), "PVD-3 통신 로그에 S6F11이 있나요?"),  # 메시지 이름은 읽은 칸의 값으로 봅니다
    ("serverErrors", (), "예외 이름이 포함된 오류 로그 알려 줘"),
    ("serverErrors", (), "어떤 예외가 나온 로그인지 알려 줘"),
    ("serverLogs", (), "추적 ID가 있는 로그만"),
    ("serverLogs", (), "설비 이름이 들어간 로그"),
    ("equipmentLogs", ("OAK-N10",), "어제 17시부터 18시까지 OAK-N10 관련 서버 경고 문구를 나열해 주세요"),
    ("equipmentLogs", ("INSP-WALNUT",), "INSP-WALNUT 이름이 찍힌 TC 서버 로그를 어느 서비스가 남겼는지까지 볼 수 있을까요?"),
    ("equipmentLogs", ("ETCH-21",), "ETCH-21이 나오는 서버 로그 보여 줘"),
    ("serverLogs", (GATEWAY,), "2026-12-12 10시에 남은 tc-gateway 로그"),
    ("serverLogs", (GATEWAY,), "tc-gateway에 있는 로그 최신순으로 찾아 줘"),
    ("serverLogs", (), "최근 1시간 로그 10건만 보여 줘"),
    ("serverLogs", (), "JSON으로 로그 뽑아 줘"),
    ("serverLogs", (), "지금 남아 있는 로그 보여 줘"),
    ("serverLogs", (), "이상한 점이 있는 로그 알려 줘"),
    ("serverErrors", (), "어제에 대한 오류 로그"),
    ("dlq", ("BRINE-02",), "BRINE-02 데드레터 큐에 어제 들어간 항목들 리스트로 보여 주세요"),
    ("communications", ("EQP-L751",), "EQP-L751의 통신 로그를 보고 출처가 확인되지 않는 행을 포함한 전체 통신 건수를 알 수 있을까요?"),
    ("communications", ("CLEAN-TWILIGHT",), "CLEAN-TWILIGHT 통신 로그 이름을 보여 주고, 내용에 ‘재전송’이라고 적혀 있더라도 기록으로만 표시하는 게 가능한가요?"),
    # 대상·수준·자료 종류·기간을 부르는 말과 꾸미는 말
    ("serverLogs", (), "TC 서버 로그 보여 줘"),
    ("serverLogs", (GATEWAY,), "TC gateway 로그"),
    ("serverLogs", (), "simulator 로그 보여 줘"),
    ("serverLogs", (GATEWAY,), "gateway access 로그"),
    ("serverErrors", (), "WARN/ERROR 로그만"),
    ("serverErrors", (), "비즈니스 서버 에러 문구도 보여줘"),
    ("equipmentLogs", ("PACK-1",), "PACK-1 서버 로그 보여 줘"),
    ("equipmentLogs", ("HOIST-RAVEN",), "HOIST-RAVEN server log, which service + level?"),
    ("serverLogs", (), "최근 24h 로그"),
    ("serverLogs", (), "2026-12-14T01:00Z 이후 로그"),
    ("serverLogs", (), "어제 저녁 로그"),
    ("serverLogs", (), "어제 발생한 로그"),
    ("serverLogs", (GATEWAY,), "tc-gateway 로그 10줄만"),
    ("serverLogs", (), "서버 로그 보여 줄 수 있어?"),
    ("communications", ("PVD-3",), "PVD-3 REDIS 통신 로그"),  # 낱말로 찾는 조회가 없는 자료입니다
    ("connection", ("PVD-3",), "“REDIS”가 들어간 로그"),  # 기간의 기록을 읽는 조회가 아닙니다
])
def test_words_that_are_not_looked_for(intent, names, question):
    assert read_search(question, names, (), TC, TC.intents[intent]) is None


@pytest.mark.parametrize(("question", "unread"), [
    ("오늘 알람 로그 보여 줘", ("알람",)), ("로그인 로그 보여 줘", ("로그인",)), ("REDIS 연결 로그", ("REDIS 연결",)), ("DLQ 로그 보여 줘", ("DLQ",)),
    ("Redis에서 난 로그 보여 줘", ("Redis",)),
])
def test_names_that_are_not_sure_to_be_words(question, unread):
    found = read_search(question, (), (), TC, TC.intents["serverLogs"])
    assert found and (found.words, found.without, found.unread) == ((), (), unread)


def test_a_word_that_is_looked_for_is_not_told_as_left_out():
    found = read_search("알람 로그에서 “알람”이 들어간 줄", (), (), TC, TC.intents["serverLogs"])
    assert found and (found.texts, found.unread) == (("알람",), ())


def test_the_target_of_another_need_is_not_a_word():
    question = "PACK-1과 PACK-2 서버 로그"
    assert read_search(question, ("PACK-1",), ("PACK-2",), TC, TC.intents["equipmentLogs"]) is None


@pytest.mark.parametrize(("words", "fits"), [
    (("ab",), True), (("a",), False), (("x" * 64,), True), (("x" * 65,), False), (("a1", "b2", "c3"), True), (("a1", "b2", "c3", "d4"), False),
    ((" ab",), False), (("a\tb",), False), ((), False),
])
def test_the_form_the_search_accepts(words, fits):
    assert sendable(words) is fits


# 2. 파일 읽기

@pytest.mark.parametrize(("target", "question", "ref"), [
    (None, "GitlabCodeAdapter.java 100~150줄 보여 줘", "GitlabCodeAdapter.java#L100-L150"),
    (None, "HsmsSession.java 100번째 줄부터 150번째 줄까지", "HsmsSession.java#L100-L150"),
    (None, "HsmsSession.java 100줄 근처 코드", "HsmsSession.java#L80-L120"),
    (None, "HsmsSession.java 120줄 앞뒤 10줄", "HsmsSession.java#L110-L130"),
    (None, "HsmsSession.java 10줄 근처", "HsmsSession.java#L1-L30"),
    (None, "HsmsSession.java:88 보여줘", "HsmsSession.java#L88"),
    (None, "HsmsSession.java 처음 50줄", "HsmsSession.java#L1-L50"),
    (None, "src/main/java/com/nori/tc/A.java 코드", "src/main/java/com/nori/tc/A.java"),
    ("application.yml", "nori-tc-gateway 저장소의 application.yml 보여 줘", "nori-tc-gateway:application.yml"),
    (None, "nori-tc-gateway:app/application-prod.yml#L3-L9", "nori-tc-gateway:app/application-prod.yml#L3-L9"),
    ("GatewayChannelHandler", "GatewayChannelHandler 120줄 보여 줘", "GatewayChannelHandler.java#L120"),
    ("com.nori.tc.HsmsSession.connect", "com.nori.tc.HsmsSession.connect 40줄 코드", "com/nori/tc/HsmsSession.java#L40"),
    ("HsmsSession.java#L100-L150", "그 파일 200줄부터 220줄도 보여 줘", "HsmsSession.java#L200-L220"),
])
def test_the_file_to_read(target, question, ref):
    found = read_file(question, target)
    assert found and found.ref == ref


@pytest.mark.parametrize(("target", "question", "ref", "last"), [
    (None, "HsmsSession.java 마지막 50줄 보여 줘", "HsmsSession.java", 50),
    (None, "HsmsSession.java 끝에서 10번째 줄", "HsmsSession.java", 10),
    (None, "HsmsSession.java 맨 아래 30줄만", "HsmsSession.java", 30),
    (None, "HsmsSession.java 마지막 줄", "HsmsSession.java", 1),
    (None, "HsmsSession.java 끝부분 보여 줘", "HsmsSession.java", 40),
    (None, "HsmsSession.java 맨 아래 보여 줘", "HsmsSession.java", 40),
    ("GatewayChannelHandler", "GatewayChannelHandler 마지막 20줄", "GatewayChannelHandler.java", 20),
    ("HsmsSession.java#L100-L150", "그 파일 끝부분도 보여 줘", "HsmsSession.java", 40),
    (None, "HsmsSession.java 100줄부터 끝까지", "HsmsSession.java#L100-L2147483647", None),
    (None, "HsmsSession.java 200줄부터 맨 아래까지", "HsmsSession.java#L200-L2147483647", None),
    (None, "HsmsSession.java 처음부터 끝까지", "HsmsSession.java", None),
    (None, "HsmsSession.java 처음부터 마지막 줄까지", "HsmsSession.java", None),
])
def test_the_lines_counted_from_the_end(target, question, ref, last):
    found = read_file(question, target)
    assert found and (found.ref, found.last) == (ref, last)


@pytest.mark.parametrize(("target", "question"), [
    ("GatewayChannelHandler", "GatewayChannelHandler 코드 보여 줘"),
    ("tc.gateway.hsms", "tc.gateway.hsms 설정 읽는 클래스 파일 경로"),
    ("tc.gateway.hsms", "application.yml에서 tc.gateway.hsms 찾아 줘"),
    ("HsmsSession.java", "HsmsSession.java 어디서 사용돼?"),
    ("redeploy", "redeploy 메서드 120줄"),
    (None, "A.java와 B.java 보여 줘"),
    (None, "../etc/a.yml 보여 줘"),
])
def test_names_that_are_searched_instead(target, question):
    assert read_file(question, target) is None


# 3. 분류 요청은 그대로

def test_the_new_items_change_nothing_the_model_reads():
    for question in ("오늘 tc-gateway 로그에서 REDIS가 들어간 줄만 찾아 주세요.", "GitlabCodeAdapter.java 100~150줄 보여 줘"):
        requests = []
        for registration in (BARE, TC):
            text = analyze_text(question, registration, context().zone, context().reference_time)
            requests.append((choices(text, context()), build_reading(text, context(), registration, ())))
        assert requests[0] == requests[1]


# 4. 등록

def test_the_registered_tools_are_read():
    file = TC.intents["code"].file_read
    assert {intent: (rule.text_search.tool, dict(rule.text_search.summary)) for intent, rule in TC.intents.items() if rule.text_search} == {
        intent: (tool, SUMMARY) for intent, tool in SEARCHES.items()}
    assert (file.tool, file.argument, {role: output.path for role, output in file.outputs.items()}) == (FILE, "file", FILE_READ["fields"])
    assert not any(rule.text_search or rule.file_read for rule in BARE.intents.values())


@pytest.mark.parametrize("change", [
    {"serverErrors": {"textSearch": {"tool": "tc.logs.none", "summary": SUMMARY}}},
    {"serverErrors": {"textSearch": {"tool": EQUIPMENT, "summary": SUMMARY}}},  # 첫 인자가 다릅니다
    {"serverErrors": {"textSearch": {"tool": "tc.logs.errors", "summary": SUMMARY}}},
    {"serverErrors": {"textSearch": {"tool": LOGS, "summary": SUMMARY}}},
    {"serverErrors": {"textSearch": {"tool": ERRORS}}},
    {"serverErrors": {"textSearch": {"tool": ERRORS, "summary": SUMMARY | {"count": "message"}}}},
    {"communications": {"textSearch": {"tool": EQUIPMENT, "summary": SUMMARY}}},  # 주 도구의 출력을 모두 품지 않습니다
    {"connection": {"textSearch": {"tool": EQUIPMENT, "summary": SUMMARY}}},
    {"code": {"fileRead": {"tool": CODE, "fields": FILE_READ["fields"]}}},
    {"code": {"fileRead": {"tool": ERRORS, "fields": FILE_READ["fields"]}}},
    {"code": {"fileRead": FILE_READ | {"fields": FILE_READ["fields"] | {"total": "path"}}}},
    {"code": {"fileRead": {"tool": FILE, "fields": {"path": "path"}}}},
])
def test_wrong_tools_are_rejected(change):
    with pytest.raises(ValueError):
        registered(change)


@pytest.mark.parametrize("schema", ["service:string,from:instant,to:instant,text:string", "service:string,text:strings,from:instant,to:instant",
                                    "service:string,word:string,from:instant,to:instant"])
def test_the_search_takes_the_text_after_the_target(schema):
    with pytest.raises(ValueError):
        registered(tools=TC_TOOLS | {ERRORS: replace(TC_TOOLS[ERRORS], input_schema=schema)})


# 5. 조회와 답

def logs(count, **extra):
    return [{"occurredAt": f"2026-12-14T01:{59 - index // 60:02d}:{59 - index % 60:02d}Z", "service": GATEWAY, "level": "INFO",
             "message": f"REDIS command {index}", **extra} for index in range(count)]


def summed(rows, count=None):
    return [{"total": {"count": count or len(rows), "firstAt": "2026-12-14T00:10:00Z", "lastAt": rows[0]["occurredAt"]}}, *rows]


def ask(monkeypatch, question, intent, answers, *subjects, times=("T1",), calls=None, registration=TC):
    """(답, 결과)입니다. `calls`에는 보낸 인자를 담습니다."""
    looked = execution._call_inputs

    def kept(*given):
        request = looked(*given)
        if calls is not None and request is not None:
            calls.append((request["tool"], request["arguments"]))
        return request

    monkeypatch.setattr(execution, "_call_inputs", kept)
    text, _, built = test_prior_times.ask(monkeypatch, question, answers, row(question, intent, *subjects, times=times), registration=registration)
    monkeypatch.setattr(execution, "_call_inputs", looked)
    return text, built


REDIS = "오늘 tc-gateway 로그에서 REDIS가 들어간 줄만 찾아 주세요."
DAY = {"from": "2026-12-13T15:00:00Z", "to": "2026-12-14T15:00:00Z"}


def test_the_words_are_sent_and_told(monkeypatch):
    calls = []
    text, built = ask(monkeypatch, REDIS, "serverLogs", {SERVICE: reply(SERVICE, GATEWAY, *summed(logs(3)))}, GATEWAY, calls=calls)
    assert calls == [(SERVICE, {"service": GATEWAY, "text": "REDIS", **DAY})] and list(calls[0][1]) == ["service", "text", "from", "to"]
    assert "“REDIS” 낱말이 들어간 서버 로그 3건" in text.split("\n")[0] and built.result_status == "SUCCESS"


def test_nothing_found_is_settled(monkeypatch):
    text, built = ask(monkeypatch, REDIS, "serverLogs", {SERVICE: reply(SERVICE, GATEWAY)}, GATEWAY)
    assert "“REDIS” 낱말이 들어간 서버 로그는 없습니다(0건)." in text and (built.job_status, built.result_status) == ("SUCCEEDED", "EMPTY")


def test_more_rows_than_fit_are_counted_by_the_host(monkeypatch):
    text, built = ask(monkeypatch, REDIS, "serverLogs", {SERVICE: reply(SERVICE, GATEWAY, *summed(logs(99), 523), **CUT)}, GATEWAY)
    assert "“REDIS” 낱말이 들어간 서버 로그는 모두 523건이고, 처음은 2026-12-14 09:10:00, 마지막은 2026-12-14 10:59:59입니다." in text.split("\n")[0]
    assert "일부 자료만 확인했습니다" in text and built.result_status == "PARTIAL"


def test_counting_errors_uses_the_whole_count(monkeypatch):
    question = "오늘 tc-gateway 오류 로그 중 REDIS가 들어간 게 몇 건이야?"
    text, built = ask(monkeypatch, question, "serverErrors", {ERRORS: reply(ERRORS, GATEWAY, *summed(logs(99, level="ERROR"), 523), **CUT)}, GATEWAY)
    assert "“REDIS” 낱말이 들어간 오류 건수는 523건입니다." in text and built.result_status == "SUCCESS"


def test_an_unread_range_is_told_without_a_count(monkeypatch):
    text, built = ask(monkeypatch, REDIS, "serverLogs", {SERVICE: reply(SERVICE, GATEWAY, *logs(2), status="PARTIAL", missing_fields=("retention",))}, GATEWAY)
    assert "모두" not in text and "보관 기간이 지난 자료는 남아 있지 않아 일부 자료만 확인했습니다" in text and built.result_status == "PARTIAL"


def test_nothing_in_an_unread_range_is_not_settled(monkeypatch):
    text, built = ask(monkeypatch, REDIS, "serverLogs", {SERVICE: reply(SERVICE, GATEWAY, status="PARTIAL", missing_fields=("retention",))}, GATEWAY)
    assert "없습니다(0건)" not in text and "확정할 수 없습니다" in text and built.result_status == "PARTIAL"


@pytest.mark.parametrize(("status", "words"), [("DENIED", "권한"), ("SOURCE_UNAVAILABLE", "원천 시스템의 응답을 받지 못해"), ("TIMEOUT", "제한 시간")])
def test_a_failed_search_is_not_an_empty_one(monkeypatch, status, words):
    text, built = ask(monkeypatch, REDIS, "serverLogs", {SERVICE: reply(SERVICE, GATEWAY, status=status)}, GATEWAY)
    assert words in text and "0건" not in text and built.result_status in {"DENIED", "SOURCE_UNAVAILABLE"}


def test_two_words_go_together(monkeypatch):
    calls = []
    question = "오늘 tc-gateway 로그에서 REDIS와 timeout이 둘 다 들어간 줄"
    text, _ = ask(monkeypatch, question, "serverLogs", {SERVICE: reply(SERVICE, GATEWAY)}, GATEWAY, calls=calls)
    assert [given["text"] for _, given in calls] == ["REDIS\ntimeout"] and "“REDIS”·“timeout” 낱말이 모두 들어간" in text


def test_either_word_is_searched_apart(monkeypatch):
    calls = []
    question = "오늘 tc-gateway 로그에서 REDIS나 KAFKA가 들어간 줄"
    text, _ = ask(monkeypatch, question, "serverLogs", {SERVICE: reply(SERVICE, GATEWAY, *summed(logs(2)))}, GATEWAY, calls=calls)
    assert [given["text"] for _, given in calls] == ["REDIS", "KAFKA"]
    assert "“REDIS” 낱말이 들어간" in text and "“KAFKA” 낱말이 들어간" in text and "낱말마다 따로 찾았으므로" in text


@pytest.mark.parametrize("subjects", [(), ("connection refused",)])
def test_a_quoted_text_is_not_an_equipment(monkeypatch, subjects):
    calls = []
    ask(monkeypatch, "오늘 “connection refused”가 들어간 로그 찾아 줘", "serverLogs", {SERVICE: reply(SERVICE, "ALL")}, *subjects, calls=calls)
    assert calls == [(SERVICE, {"service": "ALL", "text": "connection refused", **DAY})]


def test_the_equipment_stays_the_target(monkeypatch):
    calls = []
    question = "오늘 ETCH-21 서버 로그에서 timeout이 들어간 줄만 보여 줘"
    text, _ = ask(monkeypatch, question, "equipmentLogs", {EQUIPMENT: reply(EQUIPMENT, "ETCH-21")}, "ETCH-21", calls=calls)
    assert calls == [(EQUIPMENT, {"eqp": "ETCH-21", "text": "timeout", **DAY})] and "ETCH-21의 “timeout” 낱말이 들어간" in text


def test_a_name_beside_the_logs_is_searched(monkeypatch):
    calls = []
    text, _ = ask(monkeypatch, "오늘 tc-gateway REDIS 로그 보여 줘", "serverLogs", {SERVICE: reply(SERVICE, GATEWAY)}, GATEWAY, calls=calls)
    assert calls == [(SERVICE, {"service": GATEWAY, "text": "REDIS", **DAY})] and "“REDIS” 낱말이 들어간 서버 로그는 없습니다(0건)." in text


@pytest.mark.parametrize(("question", "amount", "levels"), [
    ("오늘 tc-gateway에서 GW_READ_TIMEOUT 오류 로그 보여 줘", "20건", True),
    ("오늘 tc-gateway에서 GW_READ_TIMEOUT 경고 로그 보여 줘", "5건", False),
])
def test_a_code_is_searched_and_the_level_still_counts(monkeypatch, question, amount, levels):
    calls, rows = [], [item | {"level": "WARN" if index < 5 else "ERROR", "eventCode": "GW_READ_TIMEOUT"} for index, item in enumerate(logs(20))]
    text, _ = ask(monkeypatch, question, "serverErrors", {ERRORS: reply(ERRORS, GATEWAY, *summed(rows))}, GATEWAY, calls=calls)
    assert [given["text"] for _, given in calls] == ["GW_READ_TIMEOUT"] and amount in text and ("오류 수준별: 오류 15건, 경고 5건" in text) is levels


def test_rows_not_chosen_by_the_name_say_so(monkeypatch):
    calls = []
    text, _ = ask(monkeypatch, "오늘 tc-gateway 알람 로그 보여 줘", "serverLogs", {LOGS: reply(LOGS, GATEWAY, *logs(2))}, GATEWAY, calls=calls)
    assert calls == [(LOGS, {"service": GATEWAY, **DAY})] and "“알람” 낱말로 거르지는 않았습니다. ‘“알람” 낱말이 들어간 로그’처럼 물어보시면" in text
    text, _ = ask(monkeypatch, "오늘 tc-gateway 로그 보여 줘", "serverLogs", {LOGS: reply(LOGS, GATEWAY, *logs(2))}, GATEWAY)
    assert "거르지는 않았습니다" not in text


# 6. 낱말을 넘길 수 없을 때

FOUR = "오늘 tc-gateway 로그에서 REDIS, beta, gamma, delta가 모두 들어간 줄"


def test_words_the_search_refuses_are_looked_for_in_the_rows(monkeypatch):
    calls, rows = [], [*logs(98), *logs(1, message="redis beta GAMMA delta")]
    text, built = ask(monkeypatch, FOUR, "serverLogs", {LOGS: reply(LOGS, GATEWAY, *rows, **CUT)}, GATEWAY, calls=calls)
    assert calls == [(LOGS, {"service": GATEWAY, **DAY})] and "redis beta GAMMA delta" in text and "REDIS command" not in text
    assert "2~64자 낱말을 3개까지만 받아 먼저 받은 99건 안에서만 골랐습니다" in text and built.result_status == "PARTIAL"


def test_rows_without_the_words_are_not_the_answer(monkeypatch):
    text, built = ask(monkeypatch, FOUR, "serverLogs", {LOGS: reply(LOGS, GATEWAY, *logs(99), **CUT)}, GATEWAY)
    assert "REDIS command" not in text and "그 안에는 없었습니다" in text and "0건)" not in text and built.result_status == "PARTIAL"


def test_all_rows_read_settle_the_words(monkeypatch):
    text, built = ask(monkeypatch, FOUR, "serverLogs", {LOGS: reply(LOGS, GATEWAY, *logs(5))}, GATEWAY)
    assert "없습니다(0건)" in text and "골랐습니다" not in text and built.result_status == "EMPTY"


def test_rows_with_an_unwanted_word_are_left_out(monkeypatch):
    rows = [*logs(2), *logs(1, message="heartbeat ok")]
    text, _ = ask(monkeypatch, "오늘 tc-gateway 로그에서 REDIS가 들어가지 않은 줄", "serverLogs", {LOGS: reply(LOGS, GATEWAY, *rows)}, GATEWAY)
    assert "heartbeat ok" in text and "REDIS command" not in text and "“REDIS” 낱말은 들어가지 않은" in text


ALARM = "오늘 PACK-1 통신 로그에서 “ALARM”이 들어간 것만 보여 줘"
TALKS = [{"messageName": "S5F1", "payload": "alarm on", "occurredAt": "2026-12-14T01:00:00Z"},
         {"messageName": "S1F1", "payload": "are you there", "occurredAt": "2026-12-14T00:59:00Z"}]


def test_messages_are_chosen_by_their_text(monkeypatch):
    rows = [{"total": {"count": 2, "firstAt": TALKS[1]["occurredAt"], "lastAt": TALKS[0]["occurredAt"]}}, *TALKS]
    text, built = ask(monkeypatch, ALARM, "communications", {COMM: reply(COMM, "PACK-1", *rows)}, "PACK-1")
    assert "S5F1" in text and "S1F1" not in text and "“ALARM” 낱말이 들어간" in text and built.result_status == "SUCCESS"


def test_messages_not_all_read_are_told(monkeypatch):
    text, built = ask(monkeypatch, ALARM, "communications", {COMM: reply(COMM, "PACK-1", *TALKS, **CUT)}, "PACK-1")
    assert "S5F1" in text and "이 자료에는 낱말로 찾는 조회가 없어 먼저 받은 2건 안에서만 골랐습니다" in text and built.result_status == "PARTIAL"


def test_a_registration_without_the_search_still_keeps_the_condition(monkeypatch):
    rows = [*logs(1), *logs(2, message="heartbeat ok")]
    text, _ = ask(monkeypatch, REDIS, "serverLogs", {LOGS: reply(LOGS, GATEWAY, *rows, **CUT)}, GATEWAY, registration=BARE)
    assert "REDIS command 0" in text and "heartbeat" not in text and "먼저 받은 3건 안에서만 골랐습니다" in text


# 7. 파일을 읽은 답

def code(start, end, **extra):
    return {"path": f"src/main/java/com/nori/{HSMS}", "repository": "nori-tc-gateway", "commit": "abc123def4567", "startLine": start, "endLine": end,
            "totalLines": 300, "snippet": "\n".join(f"line{index}();" for index in range(start, end + 1)), **extra}


def read(monkeypatch, question, *rows, subjects=(HSMS,), calls=None, **extra):
    return ask(monkeypatch, question, "code", {FILE: reply(FILE, HSMS, *rows, **extra)}, *subjects, times=(), calls=calls)


def test_a_whole_file_is_shown_in_line_order(monkeypatch):
    calls = []
    text, built = read(monkeypatch, "HsmsSession.java 코드 보여 줘", *(code(start, start + 1, totalLines=6) for start in (5, 1, 3)), calls=calls)
    assert calls == [(FILE, {"file": HSMS})] and built.result_status == "SUCCESS"
    assert "nori-tc-gateway 저장소의 src/main/java/com/nori/HsmsSession.java (커밋 abc123def456, 전체 6줄) 1~6줄입니다." in text
    assert [line.strip()[:11] for line in text.split("\n")[1:7]] == [f"{index}: line{index}();" for index in range(1, 7)]


@pytest.mark.parametrize("subjects", [(HSMS,), ()])
def test_the_lines_are_asked_for(monkeypatch, subjects):
    calls = []
    text, built = read(monkeypatch, "HsmsSession.java 100~110줄 코드 보여 줘", code(100, 110), subjects=subjects, calls=calls)
    assert calls == [(FILE, {"file": "HsmsSession.java#L100-L110"})] and "100~110줄입니다" in text and built.result_status == "SUCCESS"


def test_a_class_and_a_line_read_its_file(monkeypatch):
    calls = []
    read(monkeypatch, "HsmsSession 120줄 코드 보여 줘", code(120, 120), subjects=("HsmsSession",), calls=calls)
    assert calls == [(FILE, {"file": "HsmsSession.java#L120"})]


def test_missing_lines_are_named(monkeypatch):
    text, built = read(monkeypatch, "HsmsSession.java 100~110줄 코드 보여 줘", code(108, 110), code(100, 105), status="PARTIAL", missing_fields=("lineLimit",))
    assert "(106~107줄 빠짐)" in text and "106~107줄은 너무 긴 줄이라 보여 드리지 못했습니다" in text and built.result_status == "PARTIAL"
    assert text.index("105: ") < text.index("(106~107줄 빠짐)") < text.index("108: ")


def test_a_long_file_says_where_it_stopped(monkeypatch):
    rows = [code(start, start + 49, snippet="\n".join(["x" * 60] * 50)) for start in range(1, 300, 50)]
    text, built = read(monkeypatch, "HsmsSession.java 코드 보여 줘", *rows)
    assert "~300줄은 답의 길이 제한으로 보여 드리지 못했습니다" in text and "이어서 보시려면 “HsmsSession.java " in text and built.result_status == "PARTIAL"


def test_lines_behind_the_end_are_settled(monkeypatch):
    text, built = read(monkeypatch, "HsmsSession.java 295~310줄 코드 보여 줘", code(295, 300), status="PARTIAL", missing_fields=("lineRange",))
    assert "300줄까지여서 그 뒤의 줄은 없습니다" in text and built.result_status == "SUCCESS"
    text, _ = read(monkeypatch, "HsmsSession.java 500줄 코드 보여 줘", status="EMPTY", missing_fields=("lineRange",))
    assert "500줄보다 짧아 그 줄이 없습니다" in text


def test_the_rest_of_a_file(monkeypatch):
    calls = []
    text, built = read(monkeypatch, "HsmsSession.java 298줄부터 끝까지 코드 보여 줘", code(298, 300), calls=calls, status="PARTIAL", missing_fields=("lineRange",))
    assert calls == [(FILE, {"file": "HsmsSession.java#L298-L2147483647"})]
    assert "298~300줄입니다" in text and "그 뒤의 줄은 없습니다" not in text and built.result_status == "SUCCESS"


class Turns:
    """부를 때마다 다음 결과를 줍니다."""

    def __init__(self, *results):
        self.results = iter(results)

    def stored(self):
        return next(self.results).stored()


LAST = "HsmsSession.java 마지막 5줄 코드 보여 줘"


def test_the_last_lines_are_chosen_from_the_file(monkeypatch):
    calls = []
    text, built = read(monkeypatch, LAST, *(code(start, start + 99) for start in (1, 101, 201)), calls=calls)
    assert calls == [(FILE, {"file": HSMS})] and "296~300줄입니다" in text and "296: line296();" in text and "300: line300();" in text
    assert "295: " not in text and "보여 드리지 못했습니다" not in text and built.result_status == "SUCCESS"


# 줄을 말했거나 파일에 관한 사실만 물은 것이 아니면 본문을 보여 줍니다

@pytest.mark.parametrize("question", [
    "HsmsSession.java 파일 마지막 5줄", "HsmsSession.java 마지막 5줄 보여 줘", "HsmsSession.java 끝에서 5줄만 보여 줘", "HsmsSession.java 296~300줄 위치 알려 줘",
    "HsmsSession.java 296줄부터 300줄까지", "HsmsSession.java 파일 열어 줘", "HsmsSession.java", "HsmsSession.java 내용 알려 줘", "HsmsSession.java 파일 위치와 내용을 보여 줘",
    "nori-tc-gateway 저장소의 HsmsSession.java 보여 줘",
])
def test_the_text_of_a_file_is_shown(monkeypatch, question):
    text, _ = read(monkeypatch, question, code(296, 300))
    assert "300: line300();" in text and "296~300줄입니다" in text


@pytest.mark.parametrize("question", [
    "HsmsSession.java 파일 위치 알려 줘", "HsmsSession.java 어디 있어?", "HsmsSession.java 경로 알려 줘", "HsmsSession.java는 어느 저장소에 있어?", "HsmsSession.java 몇 줄이야?",
])
def test_only_a_fact_about_a_file_is_answered_without_its_text(monkeypatch, question):
    text, _ = read(monkeypatch, question, code(1, 300))
    assert "line1();" not in text and "line300();" not in text and "HsmsSession.java" in text


def test_the_outputs_of_a_name_search_are_left_alone():
    for question in ("ReconnectWorker 위치 알려 줘", "ReconnectWorker 파일 보여 줘", "ReconnectWorker 어디 있어?"):
        need = only(graph(question, TC, row(question, "code", "ReconnectWorker")), "code")
        assert need.file is None and [slot.name for slot in need.outputs] == ["codePath"]


def test_a_file_shorter_than_the_last_lines(monkeypatch):
    text, built = read(monkeypatch, LAST, code(1, 3, totalLines=3))
    assert "1~3줄입니다" in text and built.result_status == "SUCCESS"


def test_a_long_line_before_the_last_lines_is_not_missing(monkeypatch):
    text, built = read(monkeypatch, LAST, code(1, 100), code(150, 300), status="PARTIAL", missing_fields=("lineLimit",))
    assert "너무 긴 줄" not in text and built.result_status == "SUCCESS"
    text, built = read(monkeypatch, LAST, code(1, 297), code(299, 300), status="PARTIAL", missing_fields=("lineLimit",))
    assert "298줄은 너무 긴 줄이라 보여 드리지 못했습니다" in text and built.result_status == "PARTIAL"


@pytest.mark.parametrize(("refused", "second", "words", "status"), [
    (None, reply(FILE, HSMS, code(296, 300)), "296~300줄입니다", "SUCCESS"),
    (None, reply(FILE, HSMS, status="TIMEOUT"), "제한 시간", "SOURCE_UNAVAILABLE"),
    ("CALL_LIMIT", None, "조회할 수 있는 횟수를 넘어", "SOURCE_UNAVAILABLE"),
])
def test_the_end_not_received_is_read_again(monkeypatch, refused, second, words, status):
    sent = []

    async def reserve(_store, _job, _registration, _item, position, request, _waiting):
        sent.append((position, request["arguments"], request["targets"][0]["ref"]))
        return refused

    monkeypatch.setattr(execution, "_reserve_call", reserve)
    answers = {FILE: Turns(reply(FILE, HSMS, code(1, 200), **CUT), *([second] if second else []))}
    text, built = ask(monkeypatch, LAST, "code", answers, HSMS, times=())
    again = f"nori-tc-gateway:src/main/java/com/nori/{HSMS}#L296-L300"
    assert sent == [("0/last", {"file": again}, again)] and "line200();" not in text
    assert words in text and built.result_status == status


def test_the_end_is_kept_when_the_answer_is_too_long(monkeypatch):
    rows = [code(start, start + 49, snippet="\n".join(["x" * 60] * 50)) for start in range(1, 300, 50)]
    text, built = read(monkeypatch, "HsmsSession.java 마지막 250줄 코드 보여 줘", *rows)
    assert "300: xxx" in text and "51~" in text and "답의 길이 제한으로" in text and "이어서 보시려면 “HsmsSession.java 51~" in text and built.result_status == "PARTIAL"


def test_a_line_too_long_to_receive(monkeypatch):
    text, built = read(monkeypatch, "HsmsSession.java 5줄 코드 보여 줘", status="PARTIAL", missing_fields=("lineLimit",))
    assert "HsmsSession.java#L5의 내용은 너무 긴 줄이라 보여 드리지 못했습니다" in text and "0건" not in text and built.result_status == "PARTIAL"


def test_a_file_that_is_not_there(monkeypatch):
    text, built = read(monkeypatch, "HsmsSession.java 코드 보여 줘")
    assert "읽을 수 있는 소스 파일 가운데 HsmsSession.java 파일은 없습니다." in text and "1MiB가 넘는 파일과 비밀이 들 수 있는 이름의 파일은 읽지 않으므로" in text
    assert built.result_status == "EMPTY"
    text, built = read(monkeypatch, "HsmsSession.java 코드 보여 줘", status="EMPTY", missing_fields=("nori-tc-gateway",))
    assert "일부 저장소의 코드를 읽지 못해" in text and "0건" not in text and built.result_status == "PARTIAL"


@pytest.mark.parametrize("status", ["DENIED", "SOURCE_UNAVAILABLE"])
def test_a_file_that_could_not_be_read(monkeypatch, status):
    text, built = read(monkeypatch, "HsmsSession.java 코드 보여 줘", status=status)
    assert "0건" not in text and built.result_status == status


def test_several_files_are_listed_and_asked_about(monkeypatch):
    rows = [{"path": f"{module}/src/main/resources/application.yml", "repository": "nori-tc-gateway", "commit": "abc", "totalLines": 40} for module in ("app", "web")]
    text, built = read(monkeypatch, "application.yml 코드 보여 줘", *rows, subjects=("application.yml",), status="PARTIAL", missing_fields=("ambiguousFile",))
    assert "맞는 파일이 2개입니다" in text and "app/src/main/resources/application.yml" in text and "web/src/main/resources/application.yml" in text
    assert "어느 파일인지" in text and built.result_status == "PARTIAL"


def test_a_secret_line_is_left_out(monkeypatch):
    row_ = code(1, 3, totalLines=3, snippet="first();\npassword=abc12345\nthird();")
    text, _ = read(monkeypatch, "HsmsSession.java 코드 보여 줘", row_)
    assert "abc12345" not in text and "first();" in text and "third();" in text and "2줄은 보호 대상 표기가 있어" in text


@pytest.mark.parametrize("missing", [(), ("publicProjection",)])
def test_a_part_withheld_for_its_secret_is_named(monkeypatch, missing):
    hidden = {key: value for key, value in code(3, 4, totalLines=6).items() if key != "snippet"}
    text, built = read(monkeypatch, "HsmsSession.java 코드 보여 줘", code(1, 2, totalLines=6), hidden, code(5, 6, totalLines=6), status="PARTIAL",
                       missing_fields=missing)
    assert "(3~4줄 빠짐)" in text and "3~4줄은 보호 대상 표기가 있는 부분이라 보여 드리지 못했습니다" in text
    assert "같은 이름의 다른 파일" not in text and "이어서" not in text and built.result_status == "PARTIAL"


def test_lines_of_a_searched_name_are_told(monkeypatch):
    found = {key: value for key, value in code(1, 2).items() if key != "totalLines"}
    text, _ = ask(monkeypatch, "redeploy 메서드 120줄 코드 보여 줘", "code", {CODE: reply(CODE, "redeploy", found)}, "redeploy", times=())
    assert "말씀하신 줄은 골라 읽지 못하고 이름으로 찾은 코드를 보여 드립니다" in text


def test_the_file_read_before_goes_on():
    before = context(ContextRef("h1", RefKind.HISTORY, RefTag.TARGET, "SYMBOL", "HsmsSession.java#L100-L110", None, None, (), (), (), 1))
    question = "그 코드 200줄부터 210줄도 보여 줘"
    need = only(graph(question, TC, row(question, "code", "h1"), approved=before), "code")
    assert need.file and need.file.ref == "HsmsSession.java#L200-L210"


def test_the_plan_can_be_stored():
    plan = to_plan(graph(REDIS, TC, row(REDIS, "serverLogs", GATEWAY, times=("T1",))), TC, {}, {}, {}, test_prior_times.JOB["id"], {})
    assert json.loads(json.dumps(plan))["requirements"][0]["search"] == {"words": ["REDIS"], "either": False, "without": []}
    question = "HsmsSession.java 마지막 5줄 코드 보여 줘"
    plan = to_plan(graph(question, TC, row(question, "code", HSMS, times=())), TC, {}, {}, {}, test_prior_times.JOB["id"], {})
    assert json.loads(json.dumps(plan))["requirements"][0]["file"] == {"ended": True, "last": 5}


# 8. 답을 확정하기 전에 권한을 다시 확인할 때

def rechecked(monkeypatch, question, intent, result, refused, *subjects, times=("T1",)):
    """`refused`가 참인 보호 범위의 권한이 사라진 뒤의 답입니다."""
    planned = to_plan(graph(question, TC, row(question, intent, *subjects, times=times)), TC, {}, {}, {}, test_prior_times.JOB["id"], {})
    for values in planned["requirements"][0]["inputs"]:
        values.update(refScopes=[], refDocuments=[])

    async def call(*_given):
        return result.stored()

    async def decide(_access, *, scopes, **_rest):
        return {scope: "DENY" if refused(scope) else "ALLOW" for scope in scopes}

    monkeypatch.setattr(execution, "_execute_call", call)
    monkeypatch.setattr(execution, "decide_scopes", decide)
    monkeypatch.setattr(execution.ExecutionIdentity, "from_job", lambda _job: SimpleNamespace(permissions=frozenset(), deadline=None))
    job = test_prior_times.JOB | {"owner_system": "TC"}
    store = SimpleNamespace(access=SimpleNamespace(document_sources=lambda _owner: ()))
    gathered = asyncio.run(execution.gather_requirements(store, job, TC, planned, question))
    current = asyncio.run(execution._current_results(store, job, json.loads(json.dumps(gathered))))
    return build_result(current, answer_draft(job, current, TC, question), [])


@pytest.mark.parametrize("lost", [False, True])
def test_the_whole_count_needs_its_own_permission(monkeypatch, lost):
    result = reply(SERVICE, GATEWAY, *summed(logs(99), 523), **CUT)
    built = rechecked(monkeypatch, REDIS, "serverLogs", result, lambda scope: lost and scope.row_id == "summary", GATEWAY)
    assert ("모두 523건" in built.assistant_text) is not lost and "REDIS command 0" in built.assistant_text


@pytest.mark.parametrize("lost", [False, True])
def test_code_that_can_no_longer_be_seen_is_not_missing(monkeypatch, lost):
    result = reply(FILE, HSMS, code(1, 3, totalLines=3))
    built = rechecked(monkeypatch, "HsmsSession.java 코드 보여 줘", "code", result, lambda _scope: lost, HSMS, times=())
    assert ("line1();" in built.assistant_text) is not lost and "0건" not in built.assistant_text


@pytest.mark.parametrize(("question", "intent", "subject", "tool", "times"), [
    ("오늘 tc-gateway 로그에서 REDIS와 timeout이 둘 다 들어간 줄", "serverLogs", GATEWAY, SERVICE, ("T1",)),
    ("HsmsSession.java 100~110줄 코드 보여 줘", "code", HSMS, FILE, ()),
])
def test_the_request_passes_the_check_before_sending(monkeypatch, question, intent, subject, tool, times):
    calls = []
    ask(monkeypatch, question, intent, {tool: reply(tool, subject)}, subject, times=times, calls=calls)
    (sent, arguments), = calls
    target = next(iter(arguments.values()))
    assert sent == tool and _validate_query(TC_TOOLS[tool].input_schema, arguments, [{"type": TC.intents[intent].target_type, "ref": target}]) == target
