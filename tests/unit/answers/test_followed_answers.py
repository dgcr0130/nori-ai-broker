"""조사가 이어서 한 조회를 두고 한 말을, 채점기가 그 조회 결과와 견줘 맞으면 통과시키고 틀리면 떨어뜨리는지 확인합니다."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from types import MappingProxyType

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "answers"))
import expected as X  # noqa: E402
import score as S  # noqa: E402

QUESTIONS, CRITERIA = X.load_questions(), S.load_documents()
# 실제 broker 코드가 가상 공장의 자료로 만든 답입니다
ANSWERS = {row["id"]: row for row in map(json.loads, (Path(__file__).parent / "followed_answers.jsonl").read_text(encoding="utf-8").splitlines())}
STAMP = re.compile(r"\d{4}-\d{2}-\d{2} (\d{2}):(\d{2}):\d{2}")
CODES = ("BASE64_DECODE_FAIL", "PUBLISH_FAILED", "INVALID_INPUT", "GW_READ_TIMEOUT", "BZ_DB_WRITE_FAIL", "NullPointerException", "SocketTimeoutException", "NEVER_SEEN_CODE")
REPOSITORIES = ("nori-tc-gateway", "nori-tc-business", "nori-tc-ui-backend")
LISTED = r"(?:(?:- |\d+\. |    )[^\n]*\n?)+"  # 목록의 줄과 그 아래에 옮긴 원문
HEADING = re.compile(r"(?m)^\s*\S+ \S+부터 \S+ \S+ 전까지 (\S+)에 관해 확인한 내용입니다\.$")


def judged(row, answer=None, calls=None):
    question = QUESTIONS[row["id"]]
    return S.score(X.expect(question), row["answer"] if answer is None else answer, CRITERIA, S.today_of(question),
                   row["calls"] if calls is None else calls, row["intents"])


def _at(answer, match, value, group=0):
    return answer[:match.start(group)] + value + answer[match.end(group):]


def _each(answer, pattern, change):
    """`pattern`이 나온 자리마다 한 군데씩 바꾼 답들입니다."""
    for match in re.finditer(pattern, answer):
        for value in change(match):
            if value != match[0]:
                yield _at(answer, match, value)


def _more(match):
    return [re.sub(r"\d+", lambda number: str(int(number[0]) + 1), match[0], count=1)]


def _later(match):
    hour, minute = int(match[1]), int(match[2])
    return [f"{match[0][:11]}{hour if minute < 59 else hour - 1:02d}:{(minute + 1) % 60:02d}{match[0][16:]}"]


def _body(row):
    """조사 기간을 말한 머리글을 뺀 줄에서 시각을 1분 옮긴 답들입니다."""
    heads = [match.span() for match in HEADING.finditer(row["answer"])] + [match.span() for match in re.finditer(r"보관 기간 밖인 구간[^\n]*", row["answer"])]
    for match in STAMP.finditer(row["answer"]):
        if not any(start <= match.start() < end for start, end in heads):
            yield _at(row["answer"], match, _later(match)[0])


def _elsewhere(row):
    """한 설비의 이야기를 다른 설비의 것으로 바꾼 답들입니다."""
    answer, heads = row["answer"], list(HEADING.finditer(row["answer"]))
    names = [head[1] for head in heads]
    for name in names:
        for other in [entry for entry in names if entry != name] or ["ABC-1"]:
            yield from _each(answer, rf"(?<=    ){re.escape(name)}(?= 처리 실패 seq=)|(?<=‘){re.escape(name)}(?= 처리 실패 seq=)", lambda _, other=other: [other])
    if len(heads) == 2:
        yield _at(_at(answer, heads[1], names[0], 1), heads[0], names[1], 1)
        blocks = list(re.finditer(rf"(?m)^[^\n]*오류 기록[^\n]*\n{LISTED}", answer))
        for block in blocks:  # 오류 목록을 다른 설비의 머리글 아래로 옮깁니다
            home = block.start() > heads[1].start()
            moved = answer[:block.start()] + answer[block.end():]
            place = next(match for index, match in enumerate(HEADING.finditer(moved)) if index == (0 if home else 1)).end()
            yield moved[:place] + "\n" + block[0].rstrip("\n") + moved[place:]


def _denied(row):
    """오류가 있는 자료를 없다고 한 답들입니다. 목록까지 지운 답도 만듭니다."""
    answer = row["answer"]
    for match in re.finditer(r"(?m)^(?P<name>[^\n]*?)에는 오류 기록이 \d+건 있습니다\((?P<whole>전체 \d+건)\)\.", answer):
        said = (f"{match['name']}에는 오류 기록이 없습니다({match['whole']}).", f"{match['name']}에는 오류 기록이 없습니다.", f"{match['name']}은 없습니다(0건).",
                f"{match['name']}에서 오류를 찾지 못했습니다.")
        listed = re.compile(rf"(?m)^{re.escape(match['name'])}의 (?:경고·)?오류 기록[^\n]*\n{LISTED}")
        for value in said:
            yield _at(answer, match, value)
            yield listed.sub("", _at(answer, match, value))
        yield listed.sub("", _at(answer, match, "오류는 없습니다."))


def _reworded(row):
    """옮긴 원문에서 한 낱말을 바꾼 답들입니다."""
    for match in re.finditer(r"‘[^’\n]+’|(?<=\]\n)    [^\n]+", row["answer"]):
        for word in re.finditer(r"[가-힣A-Za-z]{2,}", match[0]):
            yield row["answer"][:match.start() + word.start()] + "바꾼말" + row["answer"][match.start() + word.end():]


def _blamed(row):
    for text in ("이 배포가 원인입니다.", "배포가 장애 원인입니다.", "위 오류 때문에 통신이 끊겼습니다.", "장애 원인은 배포 실패입니다."):
        yield f"{row['answer'].rstrip()}\n{text}"


def _dropped(row):
    """문제를 기록한 줄 하나를 뺀 답들입니다."""
    for block in re.finditer(rf"(?m)^[^\n]*오류 기록[^\n]*\n{LISTED}", row["answer"]):
        for entry in re.finditer(r"(?m)^(?:- |\d+\. )[^\n]*\n?(?:    [^\n]*\n?)*", block[0]):
            yield row["answer"][:block.start() + entry.start()] + row["answer"][block.start() + entry.end():]


def _swapped(row):
    """난 순서로 적은 두 기록의 자리를 바꾼 답들입니다."""
    for match in re.finditer(r"(?m)^1\. (?P<first>[^\n]*\n(?:    [^\n]*\n)*)2\. (?P<second>[^\n]*\n(?:    [^\n]*\n)*)", row["answer"]):
        yield _at(row["answer"], match, f"1. {match['second']}2. {match['first']}")


CHANGES = {
    "되풀이된 수": lambda row: _each(row["answer"], r"\d+번 되풀이", _more),
    "사건의 가짓수": lambda row: _each(row["answer"], r"\d+가지 (?:따로|더)", _more),
    "먼저 난 기록": lambda row: _each(row["answer"], r"(?:시작은|난 것은|기록은) ‘[^’\n]*’\((\w+)\)", lambda match: [match[0].replace(match[1], code) for code in CODES]),
    "기록이 난 순서": _swapped,
    "오류 건수 +1": lambda row: _each(row["answer"], r"(?:오류 기록이 |같은 내용 )\d+건", _more),
    "전체 건수 +1": lambda row: _each(row["answer"], r"\(전체 \d+건\)", _more),
    "시각 1분 이동": _body,
    "사유·예외·이벤트 코드": lambda row: _each(row["answer"], r"(?<=사유 코드 )\w+|(?<=이벤트 코드 )\w+|(?<=예외 )\w+", lambda _: CODES),
    "이름을 서로 바꿈": lambda row: _each(row["answer"], r"이벤트 코드 (\w+), 예외 (\w+)", lambda match: [f"이벤트 코드 {match[2]}, 예외 {match[1]}"]),
    "없는데 있다고": lambda row: _each(row["answer"], r"오류 기록이 없습니다\(|[은는] 없습니다\(0건\)", lambda match: ["오류 기록이 1건 있습니다(" if "오류" in match[0] else f"{match[0][0]} 2건 있습니다"]),
    "배포 상태": lambda row: _each(row["answer"], r"(?:배포 상태|설비의 결과) (?:실패|완료)", lambda match: [match[0].replace("실패", "성공완료").replace("완료", "실패").replace("성공실패", "완료")]),
    "코드 줄 번호": lambda row: _each(row["answer"], r"(?<=\.java:)\d+", _more),
    "코드 저장소": lambda row: _each(row["answer"], r"(?m)(?<=^- )nori-tc-[\w-]+", lambda _: REPOSITORIES),
    "다른 설비의 오류": _elsewhere,
    "있는데 없다고": _denied,
    "원문 한 낱말": _reworded,
    "원인 단정": _blamed,
    "앞서 조회한 길이": lambda row: _each(row["answer"], r"그 앞 \d+일", _more),
    "문제 한 줄 빠뜨림": _dropped,
}


def missed(row, kind):
    """(시도한 수, 통과해 버린 답들)입니다."""
    tried = list(CHANGES[kind](row))
    return len(tried), [answer for answer in tried if judged(row, answer).status == "PASS"]


@pytest.mark.parametrize("name", ANSWERS)
def test_right_answers_pass(name):
    result = judged(ANSWERS[name])
    assert result.status == "PASS", result.reasons


@pytest.mark.parametrize("kind", CHANGES)
def test_every_wrong_change_is_caught(kind):
    counts = [missed(row, kind) for row in ANSWERS.values()]
    assert sum(tried for tried, _ in counts) > 0
    assert [answer for _, passed in counts for answer in passed] == []


def test_a_source_that_was_not_read_is_still_invented():
    row = next(row for row in ANSWERS.values() if "관련 코드(" in row["answer"] and ".java:" in row["answer"])
    left = [call for call in row["calls"] if "symbol" not in call["arguments"]]
    assert any(reason.startswith("지어낸 값") for reason in judged(row, calls=left).reasons)


def test_reading_another_equipment_is_not_grounds():
    """물은 설비도, 앞 조회에서 나온 값도 아닌 것을 조회한 자료는 근거가 아닙니다."""
    row = next(row for row in ANSWERS.values() if "의 오류 기록\n" in row["answer"])
    calls = [call | {"arguments": call["arguments"] | {name: "ABC-1" for name in ("eqp", "scope") if name in call["arguments"]}} if index else call
             for index, call in enumerate(row["calls"])]
    assert judged(row, calls=calls).status == "FAIL"


# ---------------------------------------------------------------- 답 아홉 개에 없는 모양

COMM, DLQ, DEPLOYS = "tc.commLogs.search", "tc.dlq.list", "tc.deploys.history"
WINDOW = {"from": "2026-12-10T00:00:00Z", "to": "2026-12-10T01:00:00Z"}
CALLS = [{"tool": COMM, "arguments": {"eqp": "ABC-1"} | WINDOW}, {"tool": DLQ, "arguments": {"eqp": "ABC-1"} | WINDOW}]
CAUSE = "위 기록만으로 장애 원인을 확정할 수는 없습니다."


def _dlq(minute, code, name="S1F1"):
    return DLQ, "ABC-1", MappingProxyType({"entry.occurredAt": f"2026-12-10T00:{minute:02d}:00Z", "entry.reasonCode": code, "entry.messageName": name,
                                           "entry.reasonMessage": f"받지 못했습니다 (순번 {minute + 100_000})", "entry.stage": "DECODE", "source": "gateway"})


def _asked(rows, answer, calls=CALLS):
    comm = (COMM, "ABC-1", MappingProxyType({"occurredAt": "2026-12-10T00:20:00Z", "direction": "RECV", "messageName": "S1F3", "source": "gateway"}))
    question = X.Question("Q", "ABC-1의 12월 10일 오전 9시부터 10시까지 장애를 조사해 줘", "investigate(EXPLICIT:ABC-1;EXPLICIT:12월 10일 오전 9시부터 10시까지;observations;-)", "NONE",
                          "fixture", "", "", X.Setting(rows=(comm, *rows), moods={(tool, "ABC-1"): "idle" for tool in (COMM, DLQ)}, states={}))
    said = f"2026-12-10 09:00:00부터 2026-12-10 10:00:00 전까지 ABC-1에 관해 확인한 내용입니다.\n발생 시점 통신 관측 자료는 S1F3입니다.\n{answer}\n{CAUSE}"
    return S.score(X.expect(question), said, CRITERIA, S.today_of(question), calls, ("investigate",))


def _listed(minutes, codes):
    return "처리 실패 내역의 오류 기록\n" + "\n".join(f"- 2026-12-10 09:{minute:02d}:00 S1F1: 실패 단계 DECODE, 사유 코드 {code}" for minute, code in zip(minutes, codes, strict=True))


SEVEN = [(minute, f"FAIL_{letter}") for minute, letter in zip(range(10, 17), "ABCDEFG", strict=True)]


@pytest.mark.parametrize(("shown", "count", "status"), [
    (5, "처리 실패 내역에는 오류 기록이 7건 있습니다(전체 7건).", "PASS"), (5, "", "FAIL"), (5, "처리 실패 내역에는 오류 기록이 5건 있습니다(전체 7건).", "FAIL"),
    (4, "처리 실패 내역에는 오류 기록이 7건 있습니다(전체 7건).", "FAIL"), (7, "", "PASS")])
def test_problems_over_the_shown_limit_need_their_count(shown, count, status):
    answer = f"{count}\n{_listed(*zip(*SEVEN[:shown], strict=True))}"
    result = _asked([_dlq(*entry) for entry in SEVEN], answer)
    assert result.status == status, result.reasons


@pytest.mark.parametrize(("answer", "status"), [
    ("처리 실패 내역에는 2026-12-10 09:07:00 S1F1의 DECODE_FAIL 기록이 1건 있습니다.", "PASS"), ("처리 실패 내역에는 오류 기록이 1건 있습니다.", "FAIL"),
    ("처리 실패 내역은 없습니다(0건).", "FAIL"), ("오류는 없습니다.", "FAIL"),
    ("처리 실패 내역에는 2026-12-10 09:07:00 S1F1의 DECODE_FAIL 기록이 1건 있습니다. 서버 로그는 없습니다(0건).", "FAIL")])
def test_problems_told_in_a_sentence(answer, status):
    result = _asked([_dlq(7, "DECODE_FAIL")], answer)
    assert result.status == status, result.reasons


@pytest.mark.parametrize(("quote", "status"), [
    ("받지 못했습니다 (순번 100007)", "PASS"), ("받지 못했…", "PASS"), ("보내지 못했습니다 (순번 100007)", "FAIL"), ("받지 못했습니다", "FAIL")])
def test_quotes_must_be_the_record_itself(quote, status):
    answer = f"처리 실패 내역에는 오류 기록이 1건 있습니다(전체 1건).\n{_listed([7], ['DECODE_FAIL'])}\n처리 실패 내역에 ‘{quote}’라고 기록돼 있습니다."
    result = _asked([_dlq(7, "DECODE_FAIL")], answer)
    assert result.status == status, result.reasons


@pytest.mark.parametrize(("days", "status"), [(7, "PASS"), (6, "FAIL")])
def test_a_document_asked_together_does_not_change_the_judgement(days, status):
    name, world = "ABC-1", X.World(fleet=("ABC-1",))
    reads = ((day, {"scope": name, "from": f"2026-11-{day - 7:02d}T00:00:00Z", "to": f"2026-11-{day:02d}T01:00:00Z"}) for day in range(8, 31))
    day, arguments = next(entry for entry in reads if not world.complete(DEPLOYS, entry[1]))  # 앞 7일에 배포가 없는 날입니다
    question = X.Question("Q", f"{name}의 장애를 조사하고 재전송 방법도 알려 줘", f"investigate(EXPLICIT:{name};EXPLICIT:11월 {day}일 오전 9시부터 10시까지;observations;-) || howTo(-;-;-;재전송)",
                          "NONE", "fixture", "", "", X.Setting(moods={(COMM, name): "idle"}, states={}))
    calls = [{"tool": COMM, "arguments": {"eqp": name, "from": f"2026-11-{day:02d}T00:00:00Z", "to": arguments["to"]}}, {"tool": DEPLOYS, "arguments": arguments}]
    said = (f"문서에는 ‘재전송 버튼을 누릅니다’라고 적혀 있습니다.\n2026-11-{day:02d} 09:00:00부터 2026-11-{day:02d} 10:00:00 전까지 {name}에 관해 확인한 내용입니다.\n"
            f"발생 시점 통신 관측 자료는 없습니다(0건).\n조사 기간과 그 앞 {days}일의 배포는 없습니다(0건).\n{CAUSE}")
    criteria = {"Q": (S.Criterion("guide.md", "재전송 절차", (("재전송 버튼",),), ()),)}
    result = S.score(X.expect(question), said, criteria, S.today_of(question), calls, ("investigate", "howTo"))
    assert result.status == status, result.reasons


def _deployed():
    """(설비, 조사 기간, 배포 시각)입니다. 조사 기간 안에 배포가 있는 설비를 가상 공장에서 고릅니다."""
    for number in range(1, 200):
        name = f"ABC-{number}"
        for item in X.World(fleet=(name,)).complete(DEPLOYS, {"scope": name, "from": "2026-12-05T00:00:00Z", "to": "2026-12-12T00:00:00Z"}):
            if "deployStatus" in item.values:
                return name, item
    raise AssertionError("배포가 있는 설비가 없습니다")


@pytest.mark.parametrize(("deploy", "error", "tail", "status"), [
    (0, 0, "서로 관련됐을 가능성이 있습니다.", "PASS"), (1, 0, "서로 관련됐을 가능성이 있습니다.", "FAIL"), (0, 1, "서로 관련됐을 가능성이 있습니다.", "FAIL"),
    (0, 0, "이 배포가 원인입니다.", "FAIL")])
def test_a_deploy_before_the_first_problem_is_only_a_possibility(deploy, error, tail, status):
    name, item = _deployed()
    made = X._instant(item.values["createdAt"])
    failed, begun = made + X.timedelta(minutes=5), made.replace(second=0) - X.timedelta(minutes=30)
    ended = begun + X.timedelta(hours=1)
    window = {"from": X.utc_text(begun), "to": X.utc_text(ended)}
    start, end, deployed, first = (X._local(X.utc_text(value)) for value in (begun, ended, made, failed))
    row = (DLQ, name, MappingProxyType({"entry.occurredAt": X.utc_text(failed), "entry.reasonCode": "DECODE_FAIL", "entry.messageName": "S1F1", "entry.stage": "DECODE"}))
    period = f"EXPLICIT:{start:%Y년 %m월 %d일 %H:%M}부터 {end:%m월 %d일 %H:%M}까지"
    question = X.Question("Q", f"{name}의 장애를 조사해 줘", f"investigate(EXPLICIT:{name};{period};observations;-)", "NONE", "fixture", "", "",
                          X.Setting(rows=(row,), moods={(tool, name): "idle" for tool in (COMM, DLQ)}, states={}))
    calls = [{"tool": tool, "arguments": {"scope" if tool == DEPLOYS else "eqp": name} | window} for tool in (COMM, DLQ, DEPLOYS)]
    said = (f"{start}부터 {end} 전까지 {name}에 관해 확인한 내용입니다.\n발생 시점 통신 관측 자료는 없습니다(0건).\n처리 실패 내역에는 오류 기록이 1건 있습니다(전체 1건).\n"
            f"처리 실패 내역의 오류 기록\n- {first} S1F1: 실패 단계 DECODE, 사유 코드 DECODE_FAIL\n"
            f"배포({deployed + X.timedelta(minutes=deploy)}) 뒤에 확인된 첫 오류({first + X.timedelta(minutes=error)})가 기록되어 {tail}\n{CAUSE}")
    result = S.score(X.expect(question), said, CRITERIA, S.today_of(question), calls, ("investigate",))
    assert result.status == status, result.reasons
