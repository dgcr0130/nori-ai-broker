"""서버가 버린 문서 문장을 모델에 한 번 더 확인하는 단계입니다."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from answer_cases import JOB, document, gathered
from test_answer_verification import _profile
from test_answer_writing import LOGS, ONE_LOG, Database, compose, finish, guided_rules, other_scope, runs

from nori_ai_broker import answers, scheduler, worker, workflow
from nori_ai_broker.answers import (
    CHECK_PROMPT, accepted_sentences, check_input, cited_pieces, fitted_check, sent_facts, sentences_to_check, supported_sentences,
)
from nori_ai_broker.model_adapter import LangChainChatModel
from nori_ai_broker.model_contract import ModelInputError, StructuredResponseError
from nori_ai_broker.model_gateway import Approval

STEPS = ("1. 「등록」 카드를 누른다.", "2. 결과 표에서 설비를 체크하고 「선택에 추가」를 누른다. 최대 20대까지 고른다.", "3. 「배포」를 누른다.")
QUESTION = "설비 3대를 어떻게 배포하나요?"
RIGHT = "「배포」를 누릅니다."
DOUBTED = "「선택에 추가」로 설비를 담아 둡니다."  # 규칙은 버리지만 이름은 모두 문서에 있습니다
OTHER = "「등록」을 거쳐 설비를 모읍니다."
TITLE = "[운영 안내 > 연결 절차] "


def guide(*bodies, identifier="r2"):
    return document(*bodies or STEPS) | {"id": identifier, "intent": "guide"}


def drafted(*needs):
    return answers.answer_draft(JOB, gathered(*needs or (guide(),)), guided_rules(), QUESTION)


def reply(*sentences):
    return {"sentences": [{"text": text, "facts": numbers} for text, numbers in sentences]}


def asked(draft, *sentences):
    return sentences_to_check(reply(*sentences), draft, sent_facts(draft, None))


def asking(draft, *sentences):
    """모델이 쓴 문장들에서 다시 물을 문장과 함께 보낼 조각입니다."""
    return asked(draft, *sentences), cited_pieces(reply(*sentences), draft)


# 1. 다시 물을 문장

@pytest.mark.parametrize(("text", "place", "reason"), [
    (DOUBTED, 2, "PREDICATE"),
    (OTHER, 1, "DOCUMENT_OVERLAP"),
    ("설비를 체크하지 않고 「선택에 추가」를 누릅니다.", 2, "NEGATION"),
    ("「배포」를 눌렀습니다.", 3, "PAST_ACTION"),
    ("「배 포」를 눌러 마무리합니다.", 3, "QUOTE"),  # 이름은 띄어쓰기를 가리지 않습니다
    ("설비 3대를 묶어 둡니다.", 2, "NUMBER"),  # 숫자는 질문에 있어도 됩니다
])
def test_a_dropped_document_sentence_is_asked_again(text: str, place: int, reason: str) -> None:
    draft = drafted()
    assert accepted_sentences(reply((text, [place])), draft, draft)[1][0]["reason"] == reason
    assert [(item.place, item.text) for item in asked(draft, (RIGHT, [3]), (text, [place]))] == [(1, text)]


@pytest.mark.parametrize(("text", "place", "reason"), [
    ("「삭제」를 누릅니다.", 2, "QUOTE"),  # 문서에 없는 이름
    ("설비를 30대까지 고릅니다.", 2, "NUMBER"),  # 문서에도 질문에도 없는 숫자
    ("설비를 2.0대까지 고릅니다.", 2, "NUMBER"),
    ("자료에 명시되어 있지 않습니다.", 1, "NO_ANSWER"),
    ("담당자는 test@example.com입니다.", 1, "PROTECTED_TEXT"),
    ("담당자는 [마스킹]입니다.", 1, "SENTENCE_SHAPE"),
    (DOUBTED, 99, "FACT_REFERENCE"),
])
def test_a_sentence_that_cannot_be_right_is_not_asked(text: str, place: int, reason: str) -> None:
    draft = drafted()
    assert accepted_sentences(reply((text, [place])), draft, draft)[1][0]["reason"] == reason
    assert asked(draft, (text, [place])) == []


def test_only_document_sentences_of_a_readable_reply_are_asked() -> None:
    draft = drafted(ONE_LOG | {"id": "r1"}, guide())
    log = next(fact.number for fact in draft.facts if LOGS["r1"] in fact.text)
    step = next(fact.number for fact in draft.facts if "선택에 추가" in fact.text)
    assert asked(draft, ("전송이 성공했습니다.", [log]), (DOUBTED, [log, step])) == []
    assert [item.text for item in asked(draft, (DOUBTED, [step]))] == [DOUBTED]
    assert sentences_to_check({"sentences": []}, draft, draft.facts) == sentences_to_check("깨진 응답", draft, draft.facts) == []


def test_names_must_be_in_the_pieces_that_were_sent() -> None:
    draft = drafted()
    raw = reply(("「배포」로 설비를 모읍니다.", [1]))
    assert len(sentences_to_check(raw, draft, draft.facts)) == 1 and sentences_to_check(raw, draft, draft.facts[:2]) == []


# 2. 보내는 입력

def test_the_request_has_the_measured_shape() -> None:
    draft = drafted()
    # 다시 묻지 않는 문장이 가리킨 조각도 응답에 나온 순서대로 한 번씩 보냅니다.
    data = check_input(draft, *asking(draft, (DOUBTED, [2]), (RIGHT, [3]), (OTHER, [1, 2])))
    assert data.keys() == {"writing", "check", "text"} and data["writing"] is data["check"] is True
    assert json.loads(data["text"]) == {"documents": [TITLE + STEPS[1], TITLE + STEPS[2], TITLE + STEPS[0]],
                                        "sentences": [{"id": 1, "text": DOUBTED}, {"id": 2, "text": OTHER}]}
    _, body, _ = _profile().prepare(data)
    assert body["messages"] == [{"role": "system", "content": f"{_profile().prompt}\n\n{CHECK_PROMPT}"}, {"role": "user", "content": data["text"]}]
    assert body["temperature"] == 0 and body["response_format"]["json_schema"] == {"name": "writing", "strict": True, "schema": {
        "type": "object", "additionalProperties": False, "required": ["verdicts"], "properties": {"verdicts": {
            "type": "array", "minItems": 2, "maxItems": 2, "items": {
                "type": "object", "additionalProperties": False, "required": ["id", "supported"],
                "properties": {"id": {"type": "integer", "enum": [1, 2]}, "supported": {"type": "boolean"}}}}}}}


@pytest.mark.parametrize("changed", [
    {"guide": True}, {"text": "{"}, {"text": '{"documents":[],"sentences":[{"id":1,"text":"가"}]}'},
    {"text": '{"documents":["가"],"sentences":[]}'}, {"text": '{"documents":["가"],"sentences":[{"id":2,"text":"가"}]}'},
    {"text": '{"documents":["가"],"sentences":[{"id":1}]}'}, {"text": '["가"]'}, {"writing": False},
])
def test_a_broken_check_input_is_refused(changed: dict) -> None:
    data = {"writing": True, "check": True, "text": '{"documents":["가"],"sentences":[{"id":1,"text":"가"}]}'}
    _profile().prepare(data)
    with pytest.raises(ModelInputError):
        _profile().prepare(data | changed)


def test_only_pieces_of_documents_are_sent_once() -> None:
    draft = answers.answer_draft(JOB, gathered(ONE_LOG | {"id": "r1"}, guide(STEPS[0], STEPS[0], STEPS[1])), guided_rules(), QUESTION)
    log, first, same, last = (fact.number for fact in draft.facts)
    pieces = cited_pieces(reply((RIGHT, [log, last]), (OTHER, [same, first, last, 99])), draft)
    assert [fact.number for fact in pieces] == [last, same, first]
    assert json.loads(check_input(draft, [], pieces)["text"])["documents"] == [TITLE + STEPS[1], TITLE + STEPS[0]]


def test_the_limit_leaves_out_unneeded_pieces_and_then_the_last_sentences() -> None:
    from nori_ai_broker.model_adapter import _writing_size

    draft = drafted(guide(*STEPS, "4. 「확인」 화면에서 결과를 본다."))
    items, pieces = asking(draft, (RIGHT, [3]), (DOUBTED, [2]), ("「확인」 화면에서 결과를 봅니다.", [4]), (OTHER, [1]))
    three, two, four, one = pieces
    assert [item.text for item in items] == [DOUBTED, OTHER]
    # 다시 물을 문장이 가리키지 않은 조각(4, 3)을 뒤에서부터 덜고, 그다음 뒤 문장과 그 문장만 가리킨 조각(1)을 뺍니다.
    for sentences, kept in ((items, pieces), (items, [three, two, one]), (items, [two, one]), (items[:1], [two]), ([], [])):
        limit = _writing_size(check_input(draft, sentences, kept)["text"]) if sentences else 10
        assert fitted_check(draft, items, pieces, [_profile(evidence_tokens=limit)], ModelInputError) == (sentences, kept)
    assert fitted_check(draft, [], [], [_profile()], ModelInputError) == ([], [])


# 3. 응답

def test_only_a_clear_yes_supports_a_sentence() -> None:
    draft = drafted()
    items = asked(draft, (DOUBTED, [2]), (OTHER, [1]))

    def said(*verdicts):
        return {text for _, text in supported_sentences({"verdicts": [{"id": number, "supported": value} for number, value in verdicts]}, items)}

    assert said((1, True), (2, True)) == {DOUBTED, OTHER}
    assert said((1, True), (2, False)) == {DOUBTED} and said((2, True), (2, True)) == {OTHER}
    assert said((1, True), (1, False)) == set() and said((1, True)) == set() and said((1, True), (3, True)) == set()
    for broken in (None, {}, "깨진 응답", {"verdicts": [{"id": 1, "supported": "예"}, {"id": 2, "supported": True}]}):
        assert supported_sentences(broken, items) == frozenset()


def test_a_reply_is_read_by_the_schema_that_was_sent() -> None:
    draft = drafted()
    _, body, _ = _profile().prepare(check_input(draft, *asking(draft, (DOUBTED, [2]))))
    schema = body["response_format"]["json_schema"]["schema"]

    def read(content):
        raw = json.dumps({"model": "chat-model", "choices": [{"message": {"role": "assistant", "content": json.dumps(content)}, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 3, "completion_tokens": 4}}).encode()
        return LangChainChatModel.parse(_profile(), raw, writing=True, response_schema=schema)

    right = {"verdicts": [{"id": 1, "supported": True}]}
    assert read(right) == {"structured": right}
    for broken in ({"verdicts": [{"id": 2, "supported": True}]}, {"verdicts": []}, reply((RIGHT, [3]))):
        with pytest.raises(StructuredResponseError):
            read(broken)


# 4. 답에 싣기

def test_a_supported_sentence_keeps_its_place_and_leaves_no_diagnostic() -> None:
    draft = drafted()
    raw = reply((DOUBTED, [2]), (RIGHT, [3]), (OTHER, [1]))
    accepted, rejected = accepted_sentences(raw, draft, draft, frozenset({(0, DOUBTED)}))
    assert [text for text, _ in accepted] == [DOUBTED, RIGHT, f"문서에는 ‘{STEPS[0]}’라고 적혀 있습니다."]
    assert [item["text"] for item in rejected] == [OTHER]
    # 다른 칸에 쓴 같은 문장은 확인한 문장이 아닙니다.
    assert accepted_sentences(raw, draft, draft, frozenset({(1, DOUBTED)}))[1][0]["text"] == DOUBTED


def test_a_supported_sentence_of_a_lost_fact_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    before, draft = gathered(guide()), drafted()
    after = gathered(document(*STEPS) | {"id": "r2", "intent": "guide"})
    other_scope(after["requirements"][0]["facts"]["answer"]["values"][1])
    result = {"structured": reply((DOUBTED, [2]), (OTHER, [1])), "supported": frozenset({(0, DOUBTED), (1, OTHER)})}
    first, second = finish(monkeypatch, before, after, result, draft, guided_rules())
    assert DOUBTED in first.assistant_text and OTHER in first.assistant_text and first.diagnostics == ()
    assert DOUBTED not in second.assistant_text and OTHER in second.assistant_text


# 5. 단계

WRITTEN = {"structured": reply((RIGHT, [3]), (DOUBTED, [2]))}
YES = {"structured": {"verdicts": [{"id": 1, "supported": True}]}}


def composed(monkeypatch, **options):
    return compose(monkeypatch, gathered(guide()), guided_rules(), WRITTEN, question=QUESTION, **options)


def test_the_check_is_sent_with_the_rights_of_every_piece(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, third = (guide(STEPS[place], identifier=name) | {"sources": [name]} for place, name in ((2, "r1"), (1, "r2"), (0, "r3")))
    other_scope(second["facts"]["answer"]["values"][0])
    (_, draft, result), sent = compose(monkeypatch, gathered(first, second, third), guided_rules(),
                                       {"structured": reply((RIGHT, [1]), (DOUBTED, [2]))}, question=QUESTION, check=YES)
    written, checked = sent
    assert result["supported"] == {(1, DOUBTED)} and result["checked"] == draft.facts[:2] and checked[3]["check"] is True
    # 묻는 문장의 조각뿐 아니라 함께 보내는 조각의 권한도 확인하며, 어느 문장도 가리키지 않은 조각은 보내지 않습니다.
    assert [scope["requiredPermissions"] for scope in checked[0]] == [["READ"], ["ADMIN_READ"]] and len(written[0]) == 2
    assert [ref["objectKey"] for ref in checked[1]] == ["guide.md"] and (written[2], checked[2]) == (["r1", "r2", "r3"], ["r1", "r2"])


def test_a_check_seen_with_a_lost_piece_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """근거가 있다고 한 판정은 함께 보낸 조각을 모두 본 것이라, 그 가운데 하나라도 볼 수 없게 되면 되살린 문장을 싣지 않습니다."""
    (current, draft, result), _ = composed(monkeypatch, check=YES)
    lost = gathered(guide())
    other_scope(lost["requirements"][0]["facts"]["answer"]["values"][2])
    first, second = finish(monkeypatch, current, lost, result, draft, guided_rules())
    assert DOUBTED in first.assistant_text and DOUBTED not in second.assistant_text and STEPS[1] in second.assistant_text
    # 보내지 않은 조각의 권한은 판정과 상관이 없습니다.
    other = gathered(guide())
    other_scope(other["requirements"][0]["facts"]["answer"]["values"][0])
    assert DOUBTED in finish(monkeypatch, current, other, result, draft, guided_rules())[1].assistant_text


@pytest.mark.parametrize(("options", "calls"), [
    ({}, 1),  # 호출 예산이 없어 단계를 세우지 못했습니다
    ({"check": YES, "left": scheduler.CHECK_WAIT_SECONDS - 1}, 1),
    ({"check": YES, "evidence_tokens": 10}, 0),
    ({"check": {"error": "LLM_UNAVAILABLE", "model": {"diagnostic": {"reason": "OUTPUT_TRUNCATED"}}}}, 2),
    ({"check": {"error": "DENIED"}}, 2),
    ({"check": {"structured": {"verdicts": [{"id": 1, "supported": False}]}}}, 2),
    ({"check": {"structured": {"verdicts": []}}}, 2),
])
def test_without_a_check_the_answer_is_the_same_as_before(monkeypatch: pytest.MonkeyPatch, options: dict, calls: int) -> None:
    (current, draft, result), sent = composed(monkeypatch, **options)
    assert len(sent) == calls and not result.get("supported")
    if calls:
        assert result["structured"] == WRITTEN["structured"]
        first, _ = finish(monkeypatch, current, current, result, draft, guided_rules())
        assert (first.job_status, first.result_status, first.error_code) == ("SUCCEEDED", "SUCCESS", None)
        assert first.assistant_text == f"{RIGHT}[2]\n문서에는 ‘{STEPS[1]}’라고 적혀 있습니다.[1]"
        assert [item["reason"] for item in first.diagnostics] == ["PREDICATE"]


def test_the_check_starts_while_there_is_time(monkeypatch: pytest.MonkeyPatch) -> None:
    (current, draft, result), sent = composed(monkeypatch, check=YES, left=scheduler.CHECK_WAIT_SECONDS)
    first, _ = finish(monkeypatch, current, current, result, draft, guided_rules())
    assert len(sent) == 2 and first.assistant_text == f"{RIGHT}[2]\n{DOUBTED}[1]" and first.diagnostics == ()


def test_nothing_to_ask_makes_no_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    stages: dict = {}
    (_, _, result), sent = compose(monkeypatch, gathered(guide()), guided_rules(), {"structured": reply((RIGHT, [3]))}, question=QUESTION,
                                   check=YES, saved=stages)
    assert len(sent) == 1 and stages.keys() == {"answer.write"} and "supported" not in result


def test_a_saved_check_is_used_again_only_for_the_same_input(monkeypatch: pytest.MonkeyPatch) -> None:
    stages: dict = {}
    composed(monkeypatch, check=YES, saved=stages)
    # 다시 시작했을 때는 남은 시간이 모자라도 저장한 결과를 씁니다.
    (_, _, result), sent = composed(monkeypatch, check=YES, saved=stages, left=1)
    assert sent == [] and result["supported"] == {(1, DOUBTED)}
    stages["answer.check"]["input"] = {"writing": True, "check": True, "text": "다른 입력"}
    (_, _, result), sent = composed(monkeypatch, check=YES, saved=stages)
    assert sent == [] and result == WRITTEN


def test_values_alone_never_reach_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    (_, _, result), sent = compose(monkeypatch, gathered(runs()), guided_rules(), WRITTEN, check=YES)
    assert result is None and sent == []


# 6. 단계의 차례와 시간

NOW = datetime(2026, 12, 24, 3, tzinfo=UTC)


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    async def fetchall(self):
        return self.rows


def stepped(monkeypatch, stage, state, left, *, ready=True, allow_yield=True):
    """모델 단계 하나가 남은 작업에서 `next_step`이 정한 다음 일과, 실패로 적은 단계와, 거둔 호출입니다."""
    failed, retired = [], []
    call = {"stage": stage, "state": state, "call_id": UUID(int=2), "attempt": 1, "ownership": 1, "generation": 1, "digest": "d", "profile": "w"}
    job = {"id": UUID(int=1), "owner_system": "tc", "ownership": 1, "runtime_revision": "r", "expires_at": NOW + timedelta(seconds=left)}

    def given(value):
        async def answer(*_: object, **__: object) -> object:
            return value
        return answer

    async def save(_db: object, _job: object, name: str, result: dict, *, failed: bool, noted: list = failed) -> None:
        noted.append((name, result, failed))

    async def retire(_db: object, row: dict, _now: object) -> None:
        retired.append(row["stage"])

    class Rows(Database):
        async def execute(self, *_: object) -> Cursor:
            return Cursor([{"stage": stage, "role": "writing"}])

    config = SimpleNamespace(systems={"tc": None}, profiles={"w": SimpleNamespace(timeout_seconds=180)})
    for name, value in (("lock_gate", given(None)), ("effective_runtime", given(config)), ("runtime", given(config)), ("current_time", given(NOW)),
                        ("owned_job", given(job)), ("reserve_stages", given((ready, None))), ("latest_calls", given([call])), ("_save", save),
                        ("retire_call", retire)):
        monkeypatch.setattr(workflow, name, value)
    state = {"job_id": job["id"], "worker_id": UUID(int=3), "ownership": 1}
    return asyncio.run(workflow.next_step(SimpleNamespace(pool=Rows()), state, writing=True, allow_yield=allow_yield)), failed, retired


GAVE_UP = {"error": "LLM_UNAVAILABLE"}


@pytest.mark.parametrize(("stage", "left", "timeout"), [
    ("answer.write", scheduler.WRITING_WAIT_SECONDS, scheduler.WRITING_WAIT_SECONDS - answers.FINISH_SECONDS),
    ("answer.write", scheduler.WRITING_WAIT_SECONDS - 1, None),
    # 운영에서 이만큼 남았을 때 보낸 작성은 모두 답에 쓰이지 못했습니다(2026-12-25).
    *(("answer.write", left, None) for left in (35, 34, 26, 22, 13)),
    ("answer.check", scheduler.CHECK_WAIT_SECONDS, scheduler.CHECK_WAIT_SECONDS - answers.FINISH_SECONDS),
    ("answer.check", scheduler.CHECK_WAIT_SECONDS - 1, None),
])
def test_a_reserved_call_is_sent_only_with_enough_time(monkeypatch: pytest.MonkeyPatch, stage: str, left: int, timeout: int | None) -> None:
    step, failed, retired = stepped(monkeypatch, stage, "RESERVED", left)
    if timeout is None:
        assert (step, failed, retired) == ({"approval": None}, [(stage, GAVE_UP, True)], [stage])
    else:
        assert isinstance(step["approval"], Approval) and step["timeout"] == timeout and step["stage"] == stage and failed == retired == []


@pytest.mark.parametrize("stage", ["answer.write", "answer.check"])
def test_a_lost_answer_call_fails_only_its_stage(monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    assert stepped(monkeypatch, stage, "UNCERTAIN", 100) == ({"approval": None}, [(stage, GAVE_UP, True)], [])


def test_waiting_for_the_check_keeps_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    assert stepped(monkeypatch, "answer.check", "PENDING", 100, ready=False, allow_yield=False) == ({"approval": None, "waiting": True}, [], [])


@pytest.mark.parametrize(("stage", "claimed"), [("answer.check", True), ("answer.write", True), ("classification", False)])
def test_a_worker_stopped_while_writing_or_checking_does_not_lose_the_answer(monkeypatch: pytest.MonkeyPatch, stage: str, claimed: bool) -> None:
    retired, finished = [], []
    job = {"id": UUID(int=1), "owner_system": "tc", "runtime_revision": "r", "expires_at": NOW + timedelta(seconds=100), "started_at": NOW}

    def given(value):
        async def answer(*_: object, **__: object) -> object:
            return value
        return answer

    async def retire(_db: object, row: dict, _now: object) -> None:
        retired.append(row["stage"])

    async def end(_db: object, _job: object, _now: object, outcome: object) -> None:
        finished.append(outcome.error_code)

    class Rows(Database):
        async def execute(self, *_: object) -> Cursor:
            return Cursor([job])

    config = SimpleNamespace(systems={"tc": None})
    call = {"stage": stage, "state": "CONSUMED", "ownership": 1}
    for name, value in (("lock_gate", given(None)), ("effective_runtime", given(config)), ("current_time", given(NOW)), ("promote_waiting", given(None)),
                        ("latest_calls", given([call])), ("retire_call", retire), ("reserve_stages", given((True, None))), ("one", given(job))):
        monkeypatch.setattr(worker, name, value)
    store = SimpleNamespace(pool=Rows(), access=None, _finish_cutover_job=given(False), _contract_pending=lambda _job: False, _finish=end)
    assert (asyncio.run(worker.claim_job(store, UUID(int=3))) is not None) is claimed
    assert (retired, finished) == (([stage], []) if claimed else ([], ["WORKER_INTERRUPTED"]))
