import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from nori_ai_broker import execution
from nori_ai_broker.json_codec import canonical_json
from nori_ai_broker.model_adapter import LangChainChatModel
from nori_ai_broker.model_contract import ModelInputError, ModelProfile, StructuredResponseError, fingerprint
from nori_ai_broker.references import ContractError, resolve_references
from nori_ai_broker.understanding.context import approved_context
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.reading import build_reading, parse_reading
from nori_ai_broker.understanding.types import ApprovedContext, ContextRef, JsonValue, RefKind, RefTag, TextAnalysis

from classified import graph, only, row
from conftest import workflow


def test_approved_references_keep_turn_positions_and_verified_intents():
    # TC-0750, TC-0787, TC-0696, TC-0646의 참조 종류를 한 문맥에서 변환합니다.
    refs: dict[str, dict[str, JsonValue]] = {
        "r1": {"id": "r1", "kind": "REQUEST", "tag": "target", "type": "equipment", "value": "ETC_001"},
        "t1": {"id": "t1", "kind": "REQUEST", "tag": "period", "value": [
            "2026-01-01T09:00:00+09:00", "2026-01-01T00:10:00.000001Z",
        ]},
        "h1": {"id": "h1", "kind": "HISTORY", "tag": "period", "order": 1, "value": [
            "2026-01-01T00:00:00Z", "2026-01-01T00:10:00Z",
        ]},
        "pending": {"id": "pending", "kind": "HISTORY", "tag": "resume", "order": 3,
                    "intent": "connection", "outputs": ["port"], "missing": ["period"], "target": "ETC_002"},
        "a5": {"id": "a5", "kind": "HISTORY", "tag": "answer", "order": 5, "verified": {
            "requirements": [{"intent": "connection"}, {"intent": "registration"}],
            "snapshot": {"text": "이전 답변 원문"},
        }},
    }
    start = datetime(2026, 1, 1, tzinfo=UTC)
    context = approved_context(refs, ZoneInfo("Asia/Seoul"), start)
    assert (context.zone, context.reference_time) == (ZoneInfo("Asia/Seoul"), start)
    assert context.refs == (
        ContextRef("r1", RefKind.REQUEST, RefTag.TARGET, "equipment", "ETC_001", None, None, (), (), (), 0),
        ContextRef("t1", RefKind.REQUEST, RefTag.PERIOD, None, None,
                   (start, start + timedelta(minutes=10, microseconds=1)), None, (), (), (), 0),
        ContextRef("h1", RefKind.HISTORY, RefTag.PERIOD, None, None,
                   (start, start + timedelta(minutes=10)), None, (), (), (), 1),
        ContextRef("pending", RefKind.HISTORY, RefTag.RESUME, None, "ETC_002", None,
                   "connection", ("port",), ("period",), (), 3),
        ContextRef("a5", RefKind.HISTORY, RefTag.ANSWER, None, None, None,
                   None, (), (), ("connection", "registration"), 5),
    )


def test_utc_reference_time_is_normalized():
    local = datetime(2026, 1, 1, 9, tzinfo=timezone(timedelta(hours=9)))
    context = approved_context({}, UTC, local)
    assert context.zone is UTC
    assert context.reference_time == datetime(2026, 1, 1, tzinfo=UTC)


def test_fixed_hour_offset_is_preserved_without_dst():
    fixed = timezone(timedelta(hours=9))
    local = datetime(2026, 1, 1, 9, tzinfo=fixed)
    context = approved_context({}, fixed, local)
    assert context.reference_time == datetime(2026, 1, 1, tzinfo=UTC)
    assert context.zone is fixed


def test_analyze_uses_fixed_offset_for_the_local_date_and_period():
    registration = workflow("header")
    reference = datetime(2026, 12, 15, 21, tzinfo=UTC)
    fields = {"context": {"timezone": "+05:30", "referenceTime": "2026-12-15T21:00:00Z"}}
    _, _, zone, reference_time = resolve_references(fields, registration, reference, lambda *_: ())
    context = approved_context({}, zone, reference_time)

    question = "오늘 09시부터 10시까지 EQP-A1의 통신 건수를 알려줘"
    period = only(graph(question, registration, row(question, "communications", "EQP-A1"), approved=context),
                  "communications").period

    assert context.zone is zone
    assert period.start.value == datetime(2026, 12, 16, 3, 30, tzinfo=UTC)
    assert period.end.value == datetime(2026, 12, 16, 4, 30, tzinfo=UTC)


def test_history_requires_the_stored_turn_position():
    with pytest.raises(ContractError):
        approved_context({"h1": {"id": "h1", "tag": "target", "kind": "HISTORY", "value": "ETC_001"}},
                         UTC, datetime(2026, 1, 1, tzinfo=UTC))


def _classification_profile(**changes: object) -> ModelProfile:
    return ModelProfile.model_construct(**{"role": "classification", "model": "fixture", "prompt": "", "evidence_tokens": 0,
                                           "input_tokens": 11_264, "instruction_tokens": 3_500, "template_token_overhead": 64,
                                           "output_tokens": 1_024, "thinking": False} | changes)


def _analyzed(question: str, admitted: datetime) -> tuple[TextAnalysis, ApprovedContext]:
    registration = workflow("tc")
    context = approved_context({}, ZoneInfo(registration.timezone), admitted)
    return analyze_text(question, registration, context.zone, context.reference_time), context


def _envelope(structured: object) -> bytes:
    return canonical_json({
        "model": "fixture", "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant",
                    "content": canonical_json(structured).decode()}}],
    })


def test_context_request_schema_is_sent_and_used_to_parse_the_reading():
    registration = workflow("tc")
    text, context = _analyzed("안녕하세요", datetime(2026, 1, 1, tzinfo=UTC))
    request = build_reading(text, context, registration, ())
    data = execution._classification_input(request)
    profile = _classification_profile()
    _, body, _ = LangChainChatModel.prepare(profile, data)
    # 모든 분류 호출의 앞부분이 같아야 모델 서버가 계산을 재사용합니다.
    assert body["messages"][0] == {"role": "system", "content": request.instructions}
    assert body["messages"][1]["content"] == request.text
    _, prefixed, _ = LangChainChatModel.prepare(_classification_profile(prompt="분류합니다."), data)
    assert prefixed["messages"][0]["content"] == f"분류합니다.\n\n{request.instructions}"
    schema = body["response_format"]["json_schema"]["schema"]
    assert schema == request.schema
    for changed in ({"schema": {"$ref": "#"}}, {"schema": {"type": "not-a-json-type"}}, {"evidence": "이전 답변"}):
        with pytest.raises(ModelInputError):
            LangChainChatModel.prepare(profile, data | changed)

    raw = {"needs": [{"request": "안녕하세요", "intent": "GENERAL_HELP", "subjects": []}]}
    parsed = LangChainChatModel.parse(profile, _envelope(raw), classification=True, response_schema=schema)
    assert [item.intent for item in parse_reading(parsed["structured"], request)] == ["GENERAL_HELP"]
    with pytest.raises(StructuredResponseError):
        LangChainChatModel.parse(profile, _envelope({"needs": [{"intent": "connection"}]}), classification=True,
                                 response_schema=schema)


def test_input_budget_counts_the_fixed_instructions_as_registered_tokens():
    # 고정 지시문은 등록한 토큰 수로, 질문마다 바뀌는 입력은 바이트 수로 셉니다.
    text, context = _analyzed("안녕하세요", datetime(2026, 1, 1, tzinfo=UTC))
    request = build_reading(text, context, workflow("tc"), ())
    data = execution._classification_input(request)
    changing = len(request.text.encode())
    exact = 3_500 + 64 + changing
    LangChainChatModel.prepare(_classification_profile(input_tokens=exact), data)
    with pytest.raises(ModelInputError):
        LangChainChatModel.prepare(_classification_profile(input_tokens=exact - 1), data)
    with pytest.raises(ModelInputError):
        LangChainChatModel.prepare(_classification_profile(instruction_tokens=0), data)


def test_only_the_writing_input_is_counted_in_letters():
    text = "가나다 abc\n"
    for role in ("classification", "query_embedding", "ingest_embedding", "image"):
        profile = _classification_profile(role=role, prompt="가", instruction_tokens=0, template_token_overhead=0, thinking=False,
                                          output_schema={"type": "object", "properties": {}, "additionalProperties": False})
        exact = len(("가" + text).encode())
        LangChainChatModel.prepare(profile.model_copy(update={"input_tokens": exact}), {"text": text})
        with pytest.raises(ModelInputError):
            LangChainChatModel.prepare(profile.model_copy(update={"input_tokens": exact - 1}), {"text": text})


@pytest.mark.parametrize(("question", "raw", "intents"), [
    ("안녕하세요", {"request": "안녕하세요", "intent": "GENERAL_HELP", "subjects": []}, ["GENERAL_HELP"]),
    ("2026년 11월 7일 08:33부터 08:48까지의 기록을 기준으로, 08:40경 EQP-TEST62가 HSMS 응답은 보내지만 TC에서 설비를 "
     "식별하지 못했다는 신고가 있었는데, 해당 세션의 식별 정보와 실패 시점을 대조해 주시겠어요?",
     {"request": "2026년 11월 ", "intent": "investigate", "subjects": ["EQP-TEST62"]}, ["investigate"]),
])
def test_plan_reconstructs_the_saved_stage_and_rejects_changed_bytes(monkeypatch, question, raw, intents):
    registration = workflow("tc")
    admitted = datetime(2026, 12, 16, tzinfo=UTC)
    text, context = _analyzed(question, admitted)
    profile = _classification_profile()
    request, used = execution._classification_request(text, context, registration, (profile,), ())
    assert used == ()
    stage_input = execution._classification_input(request)
    prepared = {"question": question, "references": {}, "referenceOrder": [], "blocked": {},
                "analysisDigest": fingerprint(request.text)}
    pinned = SimpleNamespace(profiles={"profile": profile},
                             systems={"tc": SimpleNamespace(routes={"classification": ["profile"]})})

    @asynccontextmanager
    async def connection():
        yield object()

    async def runtime(db, revision):
        return pinned

    async def stage(db, job, name):
        return {"input": stage_input}

    async def scopes(*args, **kwargs):
        return {}

    monkeypatch.setattr(execution, "runtime", runtime)
    monkeypatch.setattr(execution, "_stage", stage)
    monkeypatch.setattr(execution, "decide_scopes", scopes)
    monkeypatch.setattr(execution.ExecutionIdentity, "from_job", lambda job: SimpleNamespace(deadline=admitted))
    job = {"request_fields": {}, "created_at": admitted, "owner_system": "tc", "runtime_revision": "runtime", "id": uuid4()}
    store = SimpleNamespace(pool=SimpleNamespace(connection=connection), access=None)

    def planned(answer):
        return asyncio.run(execution.plan_requirements(store, job, registration, prepared, answer))

    assert [item["intent"] for item in planned({"needs": [raw]})["requirements"]] == intents
    # 문서를 판정할 때 쓸 대상의 이름은 부른 것이 있을 때만 계획에 남깁니다.
    assert planned({"needs": [raw]}).get("subjects") == (raw["subjects"] or None)
    # 이전 판의 판정 형식이나 등록되지 않은 의도는 계획으로 쓰지 않습니다.
    for broken in ({"a_verdicts": {}, "b_coverage": {}, "c_points": {}, "d_extra": []},
                   {"needs": [raw | {"intent": "없는 의도"}]}, {"needs": [raw | {"subjects": ["EQP-OTHER"]}]}):
        with pytest.raises(ContractError, match="분류 응답 계약"):
            planned(broken)
    for changed in (stage_input | {"text": stage_input["text"] + " "},
                    stage_input | {"instructions": stage_input["instructions"] + " "},
                    {key: value for key, value in stage_input.items() if key != "instructions"}, []):
        stage_input = changed
        with pytest.raises(ContractError, match="재구성한 입력이 다릅니다"):
            planned({"needs": [raw]})


@pytest.mark.parametrize(("minutes", "expected"), [
    (-5, "2026-01-01T08:55:00.123456789Z"),
    (0, "2026-01-01T09:00:00.123456789Z"),
    (5, "2026-01-01T09:05:00.123456789Z"),
    (6, None),
    (-6, None),
])
def test_selected_uses_signed_minutes_and_preserves_audit_offset(minutes, expected):
    # TC-0838은 두 방향의 이동을 모두 사용합니다.
    binding = {"producerNeed": 0, "output": "instant", "selector": "ONLY", "offsetMinutes": minutes}
    producer = {"id": "need", "revision": "revision", "inputs": [{"facts": {"instant": {
        "values": [{"value": "2026-01-01T09:00:00.123456789Z", "scopes": [], "row": "1"}],
        "complete": True, "completeScopes": [], "source": "tool", "unit": "UTC", "kind": "instant",
    }}}]}
    result = execution._selected(binding, {0: producer}, "", SimpleNamespace(max_offset=5))
    if expected is None:
        assert result is None
    else:
        assert result[0] == expected
        assert result[2]["offset"] == minutes
