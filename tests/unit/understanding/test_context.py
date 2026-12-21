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
from nori_ai_broker.understanding.candidates import analyze
from nori_ai_broker.understanding.context import approved_context
from nori_ai_broker.understanding.model_io import POLICY, build_request, parse_verdict
from nori_ai_broker.understanding.slot_period import resolve_period
from nori_ai_broker.understanding.types import ContextRef, DecisionType, JsonValue, RefKind, RefTag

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

    analysis = analyze("오늘 09시부터 10시까지 EQP-A1의 통신 건수를 알려줘", registration, context, frozenset(DecisionType))
    drafts = tuple(candidate.draft for candidate in analysis.candidates)
    draft, = (draft for draft in drafts if draft.intent == "communications")
    period = resolve_period(draft, drafts, analysis.text, context, registration, {}).slot

    assert context.zone is zone
    assert period.start.value == datetime(2026, 12, 16, 3, 30, tzinfo=UTC)
    assert period.end.value == datetime(2026, 12, 16, 4, 30, tzinfo=UTC)


def test_history_requires_the_stored_turn_position():
    with pytest.raises(ContractError):
        approved_context({"h1": {"id": "h1", "tag": "target", "kind": "HISTORY", "value": "ETC_001"}},
                         UTC, datetime(2026, 1, 1, tzinfo=UTC))


def test_context_request_schema_is_sent_and_used_to_parse_the_verdict():
    registration = workflow("tc")
    context = approved_context({}, UTC, datetime(2026, 1, 1, tzinfo=UTC))
    analysis = analyze("안녕하세요", registration, context, frozenset(DecisionType))
    request = build_request(analysis, registration, lambda _: True)
    data = execution._classification_input(request)
    profile = _classification_profile()
    _, body, _ = LangChainChatModel.prepare(profile, data)
    assert body["messages"][0]["content"] == f"분류합니다.\n\n{POLICY}"
    assert body["messages"][1]["content"] == request.text
    assert body["messages"][1]["content"].startswith("질문: «안녕하세요»\n")
    schema = body["response_format"]["json_schema"]["schema"]
    assert schema == request.schema
    with pytest.raises(ModelInputError):
        LangChainChatModel.prepare(profile, data | {"schema": {"$ref": "#"}})
    with pytest.raises(ModelInputError):
        LangChainChatModel.prepare(profile, data | {"schema": {"type": "not-a-json-type"}})
    with pytest.raises(ModelInputError):
        LangChainChatModel.prepare(profile, data | {"evidence": "이전 답변"})

    raw = {"a_verdicts": {}, "b_coverage": {"U01": {"b_choice": "GENERAL_HELP", "c_outputs": []}},
           "c_points": {}, "d_extra": []}

    def envelope(structured: object) -> bytes:
        return canonical_json({
            "model": "fixture", "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant",
                        "content": canonical_json(structured).decode()}}],
        })

    parsed = LangChainChatModel.parse(profile, envelope(raw), classification=True, response_schema=schema)
    assert parse_verdict(parsed["structured"], analysis, registration).coverage[0].choice == "GENERAL_HELP"
    with pytest.raises(StructuredResponseError):
        LangChainChatModel.parse(profile, envelope({"needs": []}), classification=True, response_schema=schema)


def _classification_profile() -> ModelProfile:
    return ModelProfile.model_construct(role="classification", model="fixture", prompt="분류합니다.",
                                        evidence_tokens=0, input_tokens=24_000, template_token_overhead=0,
                                        output_tokens=512, thinking=False)


def test_plan_rejects_changed_stage_bytes_and_old_verdict(monkeypatch):
    registration = workflow("tc")
    admitted = datetime(2026, 1, 1, tzinfo=UTC)
    question = "안녕하세요"
    context = approved_context({}, ZoneInfo(registration.timezone), admitted)
    analysis = analyze(question, registration, context, frozenset(DecisionType))
    profile = _classification_profile()

    def fits(request) -> bool:
        try:
            profile.prepare(execution._classification_input(request))
        except ModelInputError:
            return False
        return True

    request = build_request(analysis, registration, fits)
    stage_input = execution._classification_input(request)
    prepared = {"question": question, "references": {}, "referenceOrder": [],
                "analysisDigest": fingerprint(request.text)}
    pinned = SimpleNamespace(profiles={"profile": profile},
                             systems={"system": SimpleNamespace(routes={"classification": ["profile"]})})

    @asynccontextmanager
    async def connection():
        yield object()

    async def runtime(db, revision):
        return pinned

    async def stage(db, job, name):
        return {"input": stage_input}

    monkeypatch.setattr(execution, "runtime", runtime)
    monkeypatch.setattr(execution, "_stage", stage)
    job = {"request_fields": {}, "created_at": admitted, "owner_system": "system", "runtime_revision": "runtime"}
    store = SimpleNamespace(pool=SimpleNamespace(connection=connection))
    with pytest.raises(ContractError, match="분류 판정 계약"):
        asyncio.run(execution.plan_requirements(store, job, registration, prepared, {"needs": []}))
    stage_input["text"] += " "
    with pytest.raises(ContractError, match="재구성한 입력이 다릅니다"):
        asyncio.run(execution.plan_requirements(store, job, registration, prepared, {"needs": []}))
    old_document = {"question": question, "candidates": {}, "uncovered": {}}
    stage_input["text"] = canonical_json(old_document).decode()
    old_preparation = prepared | {"analysisDigest": fingerprint(old_document)}
    with pytest.raises(ContractError, match="재구성한 입력이 다릅니다"):
        asyncio.run(execution.plan_requirements(store, job, registration, old_preparation, {"needs": []}))


@pytest.mark.parametrize("typed", [False, True])
def test_incident_plan_reconstructs_saved_stage_and_uses_its_schema(monkeypatch, typed):
    registration = workflow("tc")
    admitted = datetime(2026, 12, 16, tzinfo=UTC)
    question = ("2026년 11월 7일 08:33부터 08:48까지의 기록을 기준으로, "
                "08:40경 EQP-TEST62가 HSMS 응답은 보내지만 TC에서 설비를 식별하지 못했다는 신고가 있었는데, "
                "해당 세션의 식별 정보와 실패 시점을 대조해 주시겠어요?")
    context = approved_context({}, ZoneInfo(registration.timezone), admitted)
    analysis = analyze(question, registration, context, frozenset(DecisionType))
    profile = _classification_profile()
    flat_request = execution._classification_request(analysis, registration, (profile,))
    typed_request = execution._classification_request(analysis, registration, (profile,), owner_system="tc")
    assert typed_request != flat_request
    request = typed_request if typed else flat_request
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
    flat = {"a_verdicts": {}, "b_coverage": {"U01": {"b_choice": "investigate", "c_outputs": []}}, "c_points": {}, "d_extra": []}
    variant = flat | {"b_coverage": {"U01": {"a_scope": "TC", "b_purpose": "INVESTIGATE", "c_read_intent": "NONE", "d_outputs": []}}}
    plan = asyncio.run(execution.plan_requirements(store, job, registration, prepared, variant if typed else flat))
    assert [item["intent"] for item in plan["requirements"]] == ["investigate"]
    with pytest.raises(ContractError, match="분류 판정 계약"):
        asyncio.run(execution.plan_requirements(store, job, registration, prepared, flat if typed else variant))
    stage_input["text"] += " "
    with pytest.raises(ContractError, match="재구성한 입력이 다릅니다"):
        asyncio.run(execution.plan_requirements(store, job, registration, prepared, variant if typed else flat))
    stage_input = []
    with pytest.raises(ContractError, match="재구성한 입력이 다릅니다"):
        asyncio.run(execution.plan_requirements(store, job, registration, prepared, variant if typed else flat))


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
