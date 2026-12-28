"""코드 검토의 읽기, 27B 단계와 답입니다. 저장소, 클래스와 파일은 모두 지어낸 것입니다."""

import json
import re
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from code_review_case import JOB, READ, REGISTRATION, REPOSITORY, SEARCH, START, Code, Store, finding, plan, run, text_of, verdict
from nori_ai_broker import code_review
from nori_ai_broker.code_review import LINES, MAY_MISS, _groups, _opposed
from nori_ai_broker.code_review_request import LABELS, LENGTHS, VIEWS

PATH = "io/link/LinkKeeper.java"
KEEPER = """package com.sample.link;

import com.sample.store.SlotStore;

class LinkKeeper {
    private final SlotStore store;

    void open(String name) {
        Slot slot = store.take(name);
        slot.mark();
        start(slot);
    }

    void close(String name) {
        store.drop(name);
        stop(name);
    }

    void renew(Slot slot) {
        slot.touch();
    }
}
"""
STORE = """package com.sample.store;

class SlotStore {
    Slot take(String name) {
        return slots.get(name);
    }

    void drop(String name) {
        slots.remove(name);
    }
}
"""
CALLER = """package com.sample.app;

class LinkRunner {
    void run(LinkKeeper keeper) {
        keeper.open("a");
    }
}
"""
FILES = {(REPOSITORY, PATH): KEEPER, (REPOSITORY, "store/SlotStore.java"): STORE, (REPOSITORY, "app/LinkRunner.java"): CALLER}
ORDER = list(VIEWS)


def replies(views=None, checks=None):
    """`views`는 관점의 지적, `checks`는 지적한 줄의 판정입니다. 값이 None이면 응답을 받지 못한 것입니다."""
    views, checks = views or {}, checks or {}

    def reply(name, text, _body):
        stage = name.removeprefix("code-review.")
        if stage in VIEWS:
            found = views.get(stage, [])
            return None if found is None else {"checks": found}
        at = int(text.rpartition("확인할 지적: ")[2].partition("번 줄")[0])
        return checks.get(at, verdict())

    return reply


def reviewing(monkeypatch, question="LinkKeeper 검토해 줘", views=None, checks=None, files=FILES, prior=None, refused=None, closed=(), **options):
    store = Store(Code(files, refused=refused, closed=closed), replies(views, checks), **options)
    return run(monkeypatch, plan(question, prior=prior), store), store


def long_file(methods, size=20):
    """메서드마다 `size`줄인 파일입니다."""
    body = "\n".join(f"    void step{number}() {{\n" + "\n".join(f"        run({number}, {line});" for line in range(size - 3)) + "\n    }\n" for number in range(methods))
    return f"package com.sample.link;\n\nclass LongTask {{\n{body}}}\n"


# ---------------------------------------------------------------- 읽기

@pytest.mark.parametrize(("question", "first", "last", "label"), [
    ("LinkKeeper 검토해 줘", 5, 22, "LinkKeeper"), ("LinkKeeper.java 검토해 줘", 5, 22, "LinkKeeper"), ("LinkKeeper의 close 메서드 봐 줘", 14, 17, "LinkKeeper.close"),
    ("LinkKeeper.renew 괜찮아?", 19, 21, "LinkKeeper.renew"), ("LinkKeeper.java 8~12줄 봐 줘", 8, 12, "LinkKeeper"), ("LinkKeeper.java 14번 줄부터 검토해 줘", 14, 22, "LinkKeeper")])
def test_말한_범위를_실제_줄_번호로_살핀다(monkeypatch, question, first, last, label):
    result, store = reviewing(monkeypatch, question)
    text = store.stages["code-review.fail"]["input"]["text"]
    lines = KEEPER.split("\n")
    shown = "\n".join(f"{number} {lines[number - 1]}" for number in range(first, last + 1))
    head = f"검토할 코드: {PATH}\n대상: {label}\n{shown}"
    assert text.startswith(head) and text[len(head):len(head) + 2] == "\n\n" and f"{first}~{last}줄에서 {label} 코드" in text_of(result)
    assert store.asked == ORDER and result["status"] == "DONE"


def test_이름만_부른_메서드는_선언된_파일에서_찾는다(monkeypatch):
    result, _ = reviewing(monkeypatch, "renew 메서드 결함 있어?")
    assert result["subject"]["path"] == PATH and "19~21줄" in text_of(result)


def test_이름이_여러_파일에_있으면_고르게_하고_27B를_부르지_않는다(monkeypatch):
    files = FILES | {("nori-tc-business", "jobs/LinkKeeper.java"): KEEPER}
    result, store = reviewing(monkeypatch, files=files)
    text = text_of(result)
    assert result["status"] == "CHOOSE" and not store.asked and PATH in text and "jobs/LinkKeeper.java" in text and "2개" in text
    chosen = plan("2번", None, prior=code_review.Prior(result, None))
    again = run(monkeypatch, chosen, Store(Code(files), replies()))
    assert again["status"] == "DONE" and [again["subject"]["repository"], again["subject"]["path"]] == list(result["candidates"][1].values())
    named, _ = reviewing(monkeypatch, "nori-tc-business의 LinkKeeper.java 검토해 줘", files=files)
    assert named["subject"]["repository"] == "nori-tc-business"


def test_없는_이름과_없는_메서드와_없는_줄을_구분해_말한다(monkeypatch):
    for question, expected in (("MissingKeeper 검토해 줘", "MissingKeeper의 선언을 찾지 못했습니다"), ("Nothing.java 검토해 줘", "Nothing.java의 선언을 찾지 못했습니다"),
                               ("LinkKeeper.vanish 봐 줘", "vanish의 선언을 찾지 못했습니다"), ("LinkKeeper.java 900번 줄부터 검토해 줘", "22줄까지여서 900줄이 없습니다")):
        result, store = reviewing(monkeypatch, question)
        assert result["status"] == "NOT_FOUND" and expected in text_of(result) and not store.asked


@pytest.mark.parametrize(("status", "expected"), [("DENIED", "권한이 없어"), ("PERMISSION_UNAVAILABLE", "권한을 확인하지 못해"), ("SOURCE_UNAVAILABLE", "읽지 못해"), ("CALL_LIMIT", "조회 횟수")])
def test_권한_거절과_원천_장애를_구분한다(monkeypatch, status, expected):
    for question, tool in (("LinkKeeper 검토해 줘", SEARCH), ("LinkKeeper.java 검토해 줘", READ)):
        result, store = reviewing(monkeypatch, question, refused={tool: status})
        assert result["status"] == ("DENIED" if status == "DENIED" else "FAILED") and expected in text_of(result) and not store.asked


def test_코드_권한이_없으면_읽지도_기한을_늘리지도_않는다(monkeypatch):
    result, store = reviewing(monkeypatch, job=JOB | {"permission_codes": []})
    assert result["status"] == "DENIED" and not store.code.calls and store.job["expires_at"] == JOB["expires_at"]


def test_300줄을_넘으면_메서드의_끝까지만_살피고_다음_줄을_알린다(monkeypatch):
    files = {(REPOSITORY, "io/LongTask.java"): long_file(30)}
    result, store = reviewing(monkeypatch, "LongTask.java 검토해 줘", files=files)
    text, lines = text_of(result), files[REPOSITORY, "io/LongTask.java"].split("\n")
    last = result["subject"]["next"] - 1
    assert last <= 2 + LINES and lines[last - 1] == "    }" and f"3~{last}줄에서" in text and f'"LongTask.java {last + 1}번 줄부터 검토해 줘"' in text
    assert f"\n{last} " in store.stages["code-review.fail"]["input"]["text"] and f"\n{last + 1} " not in store.stages["code-review.fail"]["input"]["text"]
    # 답이 보여 준 예로 이어 물으면 그다음 줄부터 살핍니다.
    for question in (f"LongTask.java {last + 1}번 줄부터 검토해 줘", "이어서 검토해 줘"):
        following, _ = reviewing(monkeypatch, question, files=files, prior=code_review.Prior(result, None))
        assert f"{last + 1}~" in text_of(following) or f"{last + 2}~" in text_of(following)


def test_입력_한도를_넘는_코드는_메서드의_끝에서_줄인다(monkeypatch):
    files = {(REPOSITORY, "io/LongTask.java"): long_file(14).replace("run(", "runWithVeryLongDescriptiveNameForMeasuringTheInputLimitOfTheModel(\"가나다라마바사아자차카타파하\", ")}
    result, _ = reviewing(monkeypatch, "LongTask.java 검토해 줘", files=files)
    last = result["subject"]["next"] - 1
    assert result["status"] == "DONE" and last < 280 and files[REPOSITORY, "io/LongTask.java"].split("\n")[last - 1] == "    }"


def test_참고_코드에_부르는_정의와_부르는_곳을_붙이고_시험_파일은_뺀다(monkeypatch):
    files = FILES | {(REPOSITORY, "src/test/java/LinkKeeperTest.java"): "class LinkKeeperTest {\n    void opens() {\n        new LinkKeeper().open();\n    }\n}\n"}
    result, store = reviewing(monkeypatch, files=files)
    text = store.stages["code-review.fail"]["input"]["text"]
    assert "참고 코드: store/SlotStore.java\n" in text and "참고 코드: app/LinkRunner.java\n" in text and "LinkKeeperTest" not in text
    assert {item["title"] for item in result["evidence"]} == {f"업무 조회 · {REPOSITORY} 저장소의 {PATH}", "업무 조회 · store/SlotStore.java", "업무 조회 · app/LinkRunner.java"}
    assert len([call for call in store.code.calls if call[0] == SEARCH]) <= 1 + code_review.SEARCHES
    alone, _ = reviewing(monkeypatch, files={(REPOSITORY, PATH): KEEPER})
    assert alone["status"] == "DONE" and "참고 코드" not in text_of(alone)


def test_비공개_줄은_그대로_비공개로_보내고_그_줄의_지적은_뺀다(monkeypatch):
    views = {"value": [finding(10)], "race": [finding(5)]}
    result, store = reviewing(monkeypatch, "LinkKeeper.java 검토해 줘", files={(REPOSITORY, PATH): KEEPER}, views=views, closed={10})
    sent = store.stages["code-review.fail"]["input"]["text"]
    assert result["status"] == "DONE" and "\n10 [비공개]\n" in sent and "slot.mark" not in sent + json.dumps(result, ensure_ascii=False)
    assert not result["items"] and result["partial"] and "살피지 못했습니다" in text_of(result)


def test_가려진_조각만_비공개로_두고_나머지를_살핀다(monkeypatch):
    text = long_file(12)
    result, store = reviewing(monkeypatch, "LongTask.java 검토해 줘", files={(REPOSITORY, "io/LongTask.java"): text}, views={"value": [finding(130), finding(10)]}, closed={130})
    sent = store.stages["code-review.fail"]["input"]["text"]
    assert "\n130 [비공개]\n" in sent and f"\n10 {text.split("\n")[9]}\n" in sent and text.split("\n")[129].strip() not in sent and result["partial"]
    assert [item["line"] for item in result["items"]] == [10] and "보호할 값이 있거나" in text_of(result)


def test_가린_값이_든_줄도_다른_줄과_똑같이_살핀다(monkeypatch):
    """운영은 조각에서 가릴 부분만 `[마스킹]`으로 바꿔 줍니다."""
    secret = "zz-fake-value-1234"
    lines = [
        "export async function sendSlot(name: string) {", f"  const password = '{secret}';", "  const csrfToken = await getCsrfToken();", "  const slot = findSlot(name);",
        "  if (slot === null) {", "    return null;", "  }", "  const answer = await post('/slots', slot, csrfToken);", "  slot.sent = true;", "  store.save(slot);", "  notify(slot);",
        "  return answer;", "}"]
    masked = {2: "  const [마스킹]';", 3: "  const csrf[마스킹] getCsrfToken();"}
    views = {"fail": [finding(3, "받지 못할 때"), finding(11, "알리지 못할 때")], "value": [finding(2, "값이 바뀔 때")], "race": [finding(3, "두 번 누를 때")]}
    result, store = reviewing(monkeypatch, "slotApi.ts 검토해 줘", files={("nori-tc-ui-front", "src/api/slotApi.ts"): "\n".join(lines) + "\n"}, views=views)
    shown = "\n".join(f"{number} {masked.get(number, line)}" for number, line in enumerate(lines, 1))
    assert store.asked == [*ORDER, "check/1", "check/2", "check/3", "check/4"]
    for name in store.asked:
        assert f"\n{shown}\n\n" in store.bodies[f"code-review.{name}"]["messages"][1]["content"]
    text, outcome = text_of(result), code_review.combined(None, result, JOB["id"])
    assert result["status"] == "DONE" and not result["partial"] and "살피지 못했습니다" not in text and "[비공개]" not in text
    assert [(item["tier"], item["line"], item["code"]) for item in result["items"]] == [("CONFIRMED", 3, masked[3]), ("LOOK", 11, lines[10])]
    assert f"1. 3번 줄\n    3: {masked[3]}\n- 상황: " in text
    assert f"    2: {masked[2]}\n    3: {masked[3]}\n" in outcome.evidence[0]["maskedText"] and "[비공개]" not in outcome.evidence[0]["maskedText"]
    everything = json.dumps([store.bodies, result, outcome.payload, outcome.evidence], ensure_ascii=False, default=str)
    assert secret not in everything + text and "csrfToken = " not in everything


# ---------------------------------------------------------------- 단계

def test_관점은_차례로_묻고_잘못이라고_한_지적만_확인한다(monkeypatch):
    views = {"fail": [finding(9), finding(15, wrong=False)], "race": [finding(16)]}
    result, store = reviewing(monkeypatch, views=views)
    assert store.asked == [*ORDER, "check/1", "check/2"]
    text = store.stages["code-review.check/1"]["input"]["text"]
    assert text.endswith("\n\n확인할 지적: 9번 줄. 값이 비었을 때 처리가 멈춘다") and text.rpartition("\n\n")[0] == store.stages["code-review.fail"]["input"]["text"].rpartition("\n\n")[0]
    assert store.job["expires_at"] == START + timedelta(seconds=900) and [item["line"] for item in result["items"]] == [9, 16]


def test_끝난_검토는_다시_하지_않고_끊긴_검토는_남은_단계만_한다(monkeypatch):
    views = {"fail": [finding(9)], "race": [finding(16)]}
    whole, done = reviewing(monkeypatch, views=views)
    planned = plan("LinkKeeper 검토해 줘")
    done.bodies.clear()
    assert run(monkeypatch, planned, done) == whole and not done.bodies

    class Stopped(Exception):
        pass

    for stop in (*(f"code-review.{view}" for view in ORDER), "code-review.check/1", "code-review.check/2"):
        answer = replies(views)

        def reply(name, text, body, stop=stop):
            if name == stop:
                raise Stopped
            return answer(name, text, body)

        store = Store(Code(FILES), reply)
        with pytest.raises(Stopped):
            run(monkeypatch, planned, store)
        calls, sent = len(store.code.calls), set(store.bodies)
        store.answered = answer
        store.bodies.clear()
        assert run(monkeypatch, planned, store) == whole
        assert set(store.bodies) & sent == {stop} and len(store.code.calls) == calls  # 끝난 단계와 도구는 다시 부르지 않습니다


def test_작업을_놓치면_결과를_남기지_않는다(monkeypatch):
    store = Store(Code(FILES), replies())

    def reply(name, text, body):
        if name == "code-review.order":
            store.live = False
        return {"checks": []}

    store.answered = reply
    assert run(monkeypatch, plan("LinkKeeper 검토해 줘"), store) is None
    assert code_review.RESULT_STAGE not in store.stages and "code-review.value" not in store.stages


def test_시간이_모자라면_나온_지적의_확인을_먼저_하고_못_본_관점을_적는다(monkeypatch):
    views = {view: [finding(9 + index)] for index, view in enumerate(ORDER)}
    result, store = reviewing(monkeypatch, views=views, seconds=130)
    text = text_of(result)
    asked = [name for name in store.asked if name in VIEWS]
    assert 0 < len(asked) < 6 and "check/1" in store.asked and result["partial"] and store.now < START + timedelta(seconds=900)
    assert "끝까지 보지 못한 관점이 있습니다: " + ", ".join(LABELS[view] for view in ORDER if view not in asked) in text


def test_호출이_모자라도_나온_지적을_확인할_몫을_남긴다(monkeypatch):
    views = {"fail": [finding(9), finding(12)], "order": [finding(15)]}
    for budget in range(5, 16):
        result, store = reviewing(monkeypatch, views=views, budget=budget)
        asked = [name for name in store.asked if name in VIEWS]
        checks, found = len(store.asked) - len(asked), sum(len(views.get(view, ())) for view in asked)
        assert store.job["calls_used"] <= budget and checks >= 1 and (checks == found or f"{found - checks}건은 맞는지 확인하지 못해" in text_of(result))
        assert checks == found or budget - 3 < 2 + found  # 지적의 수를 모르고 보낸 마지막 관점의 것만 남을 수 있습니다
        assert budget < 12 or len(asked) == 6 and checks == 3
    none, store = reviewing(monkeypatch, views=views, budget=4)
    assert none["status"] == "FAILED" and not store.asked


def test_확인하지_못한_지적은_내용을_보이지_않고_수만_적는다(monkeypatch):
    views = {"fail": [finding(9, case="처음 상황"), finding(20, case="다른 상황")]}
    result, store = reviewing(monkeypatch, views=views, checks={20: None})
    text = text_of(result)
    assert "처음 상황" in text and "다른 상황" not in text and "1건은 맞는지 확인하지 못해" in text and result["partial"]


def test_확인은_여덟_건까지이고_두_관점이_짚은_자리부터_한다(monkeypatch):
    lines = "\n".join(["package com.sample;", "", "class Wide {", *(f"    int a{number} = {number};" for number in range(4, 200)), "}"]) + "\n"
    views = {view: [finding(10 + 60 * place + 10 * index) for place in range(3)] for index, view in enumerate(ORDER[:5])} | {"missing": [finding(172)]}
    result, store = reviewing(monkeypatch, "Wide.java 검토해 줘", files={(REPOSITORY, "Wide.java"): lines}, views=views)
    checked = [stage["input"]["text"].rpartition("지적: ")[2].partition("번")[0] for name, stage in store.stages.items() if "check/" in name]
    assert len(checked) == 8 and set(checked[:2]) == {"170", "172"} and "8건은 맞는지 확인하지 못해" in text_of(result)


def test_일부가_실패하면_나머지로_답하고_모두_실패하면_검토하지_못했다고_한다(monkeypatch):
    result, _ = reviewing(monkeypatch, views={"fail": None, "race": [finding(9)]})
    text = text_of(result)
    assert result["status"] == "DONE" and "관점 5개" in text and "끝까지 보지 못한 관점이 있습니다: 실패 처리." in text and [item["line"] for item in result["items"]] == [9]
    failed, store = reviewing(monkeypatch, views=dict.fromkeys(ORDER))
    outcome = code_review.combined(None, failed, JOB["id"])
    assert store.asked == ORDER and "검토하지 못했습니다" in outcome.assistant_text and outcome.job_status == "FAILED" and "결함을 확인하지 못했습니다" not in outcome.assistant_text


# ---------------------------------------------------------------- 답

def test_두_관점이_짚은_것과_하나만_짚은_것과_보완점을_나눠_적는다(monkeypatch):
    views = {"fail": [finding(9, "이름이 없을 때", "빈 슬롯을 쓴다")], "value": [finding(10, "없는 이름으로 부를 때", "슬롯이 없는데 표시하려다 멈추고 뒤가 실행되지 않는다")],
             "order": [finding(15, "멈추다 실패할 때", "등록만 지워진다")], "limit": [finding(21, "자주 부를 때", "느리다")], "missing": [finding(18, "막힌 상황", "안 보여야 한다")]}
    result, _ = reviewing(monkeypatch, views=views, checks={21: verdict("MINOR", "모아서 부른다"), 18: verdict("BLOCKED", "")})
    text = text_of(result)
    assert [(item["number"], item["tier"], item["line"]) for item in result["items"]] == [(1, "CONFIRMED", 10), (2, "LOOK", 15), (3, "IMPROVE", 21)]
    order = [text.index(part) for part in ("살폈습니다", "먼저 확인해 볼 곳 1건\n두 관점 이상에서 나온 지적입니다. 맞지 않을 수 있으니 코드로 확인해 주세요.\n1. 10번 줄", "    10:         slot.mark();", "\n확인해 볼 곳 1건\n2. 15번 줄", "보완하면 좋은 점 1건", "3. 21번 줄", MAY_MISS)]
    assert order == sorted(order) and "이름이 없을 때" not in text and "막힌 상황" not in text and "- 고치는 방법: 모아서 부른다" in text
    assert "커밋 0123456789ab" in text and REPOSITORY in text and text.count("맞지 않을 수 있으니") == 1


@pytest.mark.parametrize(("views", "checks", "tiers", "heading"), [
    ({"fail": [finding(9)], "value": [finding(10)]}, {}, ["CONFIRMED"], "먼저 확인해 볼 곳 1건\n두 관점 이상에서 나온 지적입니다. 맞지 않을 수 있으니 코드로 확인해 주세요.\n1. "),
    ({"fail": [finding(9), finding(20)]}, {}, ["LOOK", "LOOK"], "\n확인해 볼 곳 2건\n맞지 않을 수 있으니 코드로 확인해 주세요.\n1. "),
    ({"fail": [finding(9), finding(20)]}, {20: verdict("MINOR")}, ["LOOK", "IMPROVE"], "\n확인해 볼 곳 1건\n맞지 않을 수 있으니 코드로 확인해 주세요.\n1. "),
    ({"fail": [finding(9)]}, {9: verdict("MINOR")}, ["IMPROVE"], "보완하면 좋은 점 1건\n1. ")])
def test_맞지_않을_수_있다는_말은_맨_앞의_제목_밑에_한_번만_적는다(monkeypatch, views, checks, tiers, heading):
    result, _ = reviewing(monkeypatch, views=views, checks=checks)
    text, unsure = text_of(result), any(tier != "IMPROVE" for tier in tiers)
    assert [item["tier"] for item in result["items"]] == tiers and heading in text and text.count("맞지 않을 수 있으니") == unsure
    assert text.count("두 관점 이상에서") == ("CONFIRMED" in tiers) and "확인된 결함" not in text


@pytest.mark.parametrize("name", ["BLOCKED", "UNPROVEN", "INTENDED"])
def test_확인을_통과하지_못한_지적은_보이지_않는다(monkeypatch, name):
    result, _ = reviewing(monkeypatch, views={"fail": [finding(9, "숨길 상황")]}, checks={9: verdict(name, "")})
    text = text_of(result)
    assert "숨길 상황" not in text and "결함을 확인하지 못했습니다. 결함이 없다는 뜻은 아닙니다." in text and text.count(MAY_MISS) == 1 and "지적" not in text


def test_서로_반대로_말한_지적은_먼저_확인할_곳으로_올리지_않는다(monkeypatch):
    views = {"value": [finding(9, "slot이 null일 때", "NullPointerException이 난다")], "race": [finding(10, "slot이 null이 아닐 때", "두 번 표시한다")]}
    result, _ = reviewing(monkeypatch, views=views)
    assert [item["tier"] for item in result["items"]] == ["LOOK"]
    same = [finding(9, "slot이 null일 때", "멈춘다"), finding(10, "take가 null을 돌려줄 때", "멈춘다")]
    assert not _opposed(*same) and not _opposed(same[0], finding(9, "두 번 부를 때", "남는다")) and _opposed(finding(1, "목록이 비어 있을 때"), finding(2, "목록이 비어 있지 않을 때"))


def test_같은_관점이_같은_자리를_두_번_짚어도_먼저_확인할_곳이_아니다(monkeypatch):
    result, _ = reviewing(monkeypatch, views={"fail": [finding(9), finding(10)]})
    assert [item["tier"] for item in result["items"]] == ["LOOK"]


def test_다섯_줄_안의_지적만_묶는다():
    assert [[item["at"] for item in group] for group in _groups([finding(at) for at in (30, 10, 15, 16, 20)])] == [[10, 15], [16, 20], [30]]


def test_검토한_줄_밖을_짚은_지적은_뺀다(monkeypatch):
    result, store = reviewing(monkeypatch, "LinkKeeper의 close 메서드 봐 줘", views={"fail": [finding(9), finding(400), finding(15)]})
    assert [item["line"] for item in result["items"]] == [15] and store.asked.count("check/2") == 0


def test_27B가_비공개_값을_적으면_그_글은_보이지_않는다(monkeypatch):
    fake = "password=zz-fake-value-1234"
    result, _ = reviewing(monkeypatch, views={"fail": [finding(9, f"{fake} 로 부를 때")]}, checks={9: verdict(way=f"{fake} 를 지운다")})
    assert "zz-fake-value-1234" not in text_of(result) and "보호할 값이 들어 있어" in text_of(result)


def test_길이_한도에_걸려_끊긴_글은_끊긴_것을_알_수_있다(monkeypatch):
    long = "처리가 멈춘다 " * 40
    whole, cut = f"{long[:LENGTHS['case'] - 1]}.", long[:LENGTHS["result"] - 1] + "처"
    result, _ = reviewing(monkeypatch, views={"fail": [finding(9, whole, cut)]}, checks={9: verdict(way=long[:LENGTHS["way"] - 1] + "멈", follow=long[:LENGTHS["follow"] - 1] + "멈")})
    detail = run(monkeypatch, plan("1번 자세히", None, prior=code_review.Prior(json.loads(json.dumps(result)), None)), Store(Code(FILES)))
    for text, count in ((text_of(result), 2), (text_of(detail), 3)):
        lines = [line.partition(": ")[2] for line in text.split("\n") if line.startswith("- ")]
        assert lines[0] == whole and len(lines) == count + 1 and all(re.fullmatch(r"(?:처리가 |멈춘다 )*(?:처리가|멈춘다)…(?:\[1\])?", line) for line in lines[1:])


def test_이어서_번호를_부르면_저장한_지적을_자세히_적고_27B를_부르지_않는다(monkeypatch):
    result, _ = reviewing(monkeypatch, views={"fail": [finding(9, "이름이 없을 때")]}, checks={9: verdict(follow="9번 줄이 null을 받는다")})
    store = Store(Code(FILES))
    prior = code_review.Prior(json.loads(json.dumps(result)), None)
    detail = run(monkeypatch, plan("1번 자세히", None, prior=prior), store)
    text = text_of(detail)
    assert not store.bodies and not store.code.calls and "9번 줄이 null을 받는다" in text and "이름이 없을 때" in text and code_review.READ_ONLY in text
    fixed = run(monkeypatch, plan("그럼 고쳐 줘", None, prior=code_review.Prior(detail, None)), Store(Code(FILES)))
    assert code_review.READ_ONLY in text_of(fixed)


def test_함께_물은_답_뒤에_붙이고_인용_번호를_잇는다(monkeypatch):
    from nori_ai_broker.jobs import Outcome

    result, _ = reviewing(monkeypatch, views={"fail": [finding(9)]})
    alone = code_review.combined(None, result, JOB["id"])
    citation = alone.payload["answer"]["citations"][0] | {"evidenceId": "other", "number": 1}
    base = Outcome("SUCCEEDED", "SUCCESS", None)
    base = replace(base, assistant_text="함께 물은 답입니다. [1]", payload={"answer": {"kind": "ANSWER", "citations": [citation], "sentences": []}, "blocks": []})
    joined = code_review.combined(base, result, JOB["id"])
    numbers = [item["number"] for item in joined.payload["answer"]["citations"]]
    assert joined.assistant_text.startswith("함께 물은 답입니다. [1]\n\n") and numbers == list(range(1, len(result["evidence"]) + 2))
    assert "살폈습니다.[2]" in joined.assistant_text and len({item["evidenceId"] for item in joined.payload["answer"]["citations"]}) == len(numbers)


def test_권한이_바뀌면_검토한_결과를_보이지_않는다(monkeypatch):
    result, _ = reviewing(monkeypatch, views={"fail": [finding(9, "숨길 상황")]})
    hidden = code_review.withheld(result | {"requirements": []})
    assert "숨길 상황" not in json.dumps(hidden, ensure_ascii=False) and not hidden["evidence"] and "보여 드릴 수 없습니다" in text_of(hidden)


def test_다른_문서_답을_함께_쓰면_그_호출을_남긴다(monkeypatch):
    planned = plan("LinkKeeper 검토해 줘")
    document = next(name for name, rule in REGISTRATION.intents.items() if rule.document)
    planned = planned | {"requirements": [*planned["requirements"], {"id": "x", "index": 1, "intent": document, "inputs": [], "missingOutputs": []}]}
    store = Store(Code(FILES), replies(), budget=3 + 7)
    result = run(monkeypatch, planned, store)
    assert store.asked == ORDER[:4] and result["partial"]


# ---------------------------------------------------------------- 요청 본문

@pytest.mark.parametrize("data", [
    {"writing": True, "text": "가"}, {"writing": True, "review": "else", "text": "가"}, {"writing": True, "review": "else", "guide": True, "text": "가"}, {"writing": True, "review": "view", "check": True, "text": "가"},
    {"writing": True, "review": ["view"], "text": "가"}, {"writing": True, "review": "view", "schema": {}, "text": "가"}, {"review": "view", "text": "가"}])
def test_검토_표시는_다른_일과_함께_쓰거나_모르는_단계일_수_없다(data):
    from nori_ai_broker.model_contract import ModelInputError

    with pytest.raises(ModelInputError):
        Store(Code({})).config.prepare(data)


def test_코드가_앞이고_관점이_맨_뒤라_앞부분이_모든_단계에서_같다(monkeypatch):
    _, store = reviewing(monkeypatch, views={"fail": [finding(9)]})
    texts = [store.bodies[f"code-review.{view}"]["messages"][1]["content"] for view in ORDER]
    heads = {text.partition("\n\n살필 관점: ")[0] for text in texts}
    assert len(heads) == 1 and [text.partition("\n\n살필 관점: ")[2] for text in texts] == list(VIEWS.values())
    schemas = {json.dumps(store.bodies[f"code-review.{view}"]["response_format"], sort_keys=True) for view in ORDER}
    assert len(schemas) == 1 and store.bodies["code-review.check/1"]["messages"][1]["content"].startswith(heads.pop())


# ---------------------------------------------------------------- 기한과 차례

def test_위임의_상한은_늘어도_일반_작업은_작업의_기한이_먼저_끝난다():
    from nori_ai_broker.authorization import DELEGATION_SECONDS, ExecutionIdentity
    from nori_ai_broker.jobs import JOB_LIFETIME, REVIEW_LIFETIME
    from nori_ai_broker.json_codec import encode_base64url

    at = START.replace(microsecond=0)
    delegation = encode_base64url(bytes([1]) + int(at.timestamp()).to_bytes(8, signed=True) + bytes(80))
    names = ExecutionIdentity.__dataclass_fields__
    for lifetime in (JOB_LIFETIME, REVIEW_LIFETIME):
        identity = ExecutionIdentity(**{name: None for name in names} | {"delegation": delegation, "deadline": at + lifetime})
        assert identity.deadline_bound() == at + lifetime
    longer = ExecutionIdentity(**{name: None for name in names} | {"delegation": delegation, "deadline": at + timedelta(hours=1)})
    assert longer.deadline_bound() == at + REVIEW_LIFETIME
    assert timedelta(seconds=DELEGATION_SECONDS) == REVIEW_LIFETIME > JOB_LIFETIME


def test_검토_단계는_답_없이도_작업을_이어_가고_뒤에_답을_확정할_시간을_남긴다():
    from nori_ai_broker.scheduler import ANSWER_WAITS, REVIEW_CHECK_SECONDS, REVIEW_KIND_STAGE, REVIEW_STAGES, REVIEW_VIEW_SECONDS, REVIEW_VIEW_STAGES, WRITING_WAIT_SECONDS, optional_stage

    assert all(optional_stage(stage) for stage in {*REVIEW_STAGES, REVIEW_KIND_STAGE}) and REVIEW_VIEW_STAGES == tuple(f"code-review.{view}" for view in VIEWS)
    assert {ANSWER_WAITS[stage] - WRITING_WAIT_SECONDS for stage in REVIEW_STAGES} == {REVIEW_VIEW_SECONDS, REVIEW_CHECK_SECONDS}


@pytest.mark.parametrize(("stage", "waiting", "expected"), [
    ("code-review.order", [("question", "TC", "classification")], True), ("code-review.check/2", [("question", "ITSM", "answer.write")], True),
    ("code-review.order", [], False), ("code-review.order", [("other", "TC", "code-review.fail")], False), ("code-review.order", [("self", "TC", "answer.write")], False),
    ("classification", [("question", "TC", "classification")], False), ("code-review.kind", [("question", "TC", "classification")], False)])
def test_검토의_다음_호출은_기다리는_다른_질문_뒤에_나간다(monkeypatch, stage, waiting, expected):
    import asyncio

    from nori_ai_broker import model_gateway

    rows = [{"job_id": job, "owner_system": system, "stage": name, "slot": "RUNNING", "revision": 1} for job, system, name in waiting]

    class Db:
        async def execute(self, *_):
            async def fetchall():
                return rows
            return SimpleNamespace(fetchall=fetchall)

    monkeypatch.setattr(model_gateway, "_candidates", lambda *_: [("p", "e", "pool", "gpu", None, None, 1, None)])
    monkeypatch.setattr(model_gateway, "_capacity", lambda *_: ((0,), (1,)))
    call = {"call_id": "c", "job_id": "self", "owner_system": "TC", "stage": stage}
    assert asyncio.run(model_gateway._question_waits(Db(), call, "gpu", SimpleNamespace(revision=1), START, {})) is expected
