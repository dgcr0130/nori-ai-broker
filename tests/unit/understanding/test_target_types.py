"""대상 유형이 여럿인 등록에서 별칭, 기본 대상, 유형이 섞인 질문을 확인합니다."""

import json
from uuid import UUID

import pytest
from classified import REFERENCE, SEOUL, context, graph, row
from wide import load, raw

from nori_ai_broker.model_contract import fingerprint
from nori_ai_broker.understanding.convert import to_plan
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.needs import ReadNeed
from nori_ai_broker.understanding.reading import build_reading, parse_reading
from nori_ai_broker.understanding.types import (
    ContextRef, JsonValue, MentionType, NeedKind, OperandRole, RefKind, RefTag, SlotStatus, Source, TargetKind, TargetTerm,
)


WIDE = load(raw())
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
JOB = UUID("448eee92-fc4b-47dc-81ca-5ede888f6c94")
Slot = tuple[str, str | None, Source, SlotStatus]


def targets(question: str) -> list[tuple[str, str | None, str]]:
    """(유형, 값, 원문)입니다."""
    text = analyze_text(question, WIDE, SEOUL, REFERENCE)
    return [(mention.payload.target_type, mention.payload.value, mention.span.text(question))
            for mention in text.of_type(MentionType.TARGET) if isinstance(mention.payload, TargetTerm)]


def reference(value: str, kind: RefKind = RefKind.REQUEST, target_type: str = "EQP") -> ContextRef:
    return ContextRef("r1" if kind == RefKind.REQUEST else "h1", kind, RefTag.TARGET, target_type, value, None, None,
                      (), (), (), 0 if kind == RefKind.REQUEST else 1)


def slots(question: str, *rows: ReadNeed, refs: tuple[ContextRef, ...] = ()) -> list[Slot]:
    built = graph(question, WIDE, *rows, approved=context(*refs))
    return [(need.intent, need.target.value, need.target.source, need.target.status) for need in built.needs]


def default(intent: str, value: str) -> Slot:
    return intent, value, Source.DEFAULT, SlotStatus.FIXED


def named(intent: str, value: str) -> Slot:
    return intent, value, Source.EXPLICIT, SlotStatus.FIXED


def unresolved(intent: str) -> Slot:
    return intent, None, Source.NONE, SlotStatus.UNRESOLVED


# 1. 별칭

@pytest.mark.parametrize(("question", "written"), [
    ("게이트웨이 에러 로그", "게이트웨이"), ("게이트웨이의 에러 로그", "게이트웨이"), ("게이트웨이에서는 에러가 있었나요?", "게이트웨이"),
    ("에러가 난 곳은 게이트웨이인가요?", "게이트웨이"), ("GATEWAY에서 난 에러", "GATEWAY"), ("tc gateway의 에러", "tc gateway"),
    ("TC-GATEWAY 에러 로그", "TC-GATEWAY"), ("에러 로그(gateway)", "gateway"), ("“게이트웨이” 에러 로그", "게이트웨이"),
])
def test_alias_is_read_as_the_registered_name(question: str, written: str) -> None:
    assert targets(question) == [("SERVICE", "tc-gateway", written)]


@pytest.mark.parametrize("question", [
    "ai-gateway-config 에러 로그", "gateway-config 에러 로그", "gateway.log 에러", "com.gateway 에러", "mygateway 에러", "gateways 에러",
    "게이트웨이로그", "신게이트웨이 에러",
])
def test_part_of_another_word_is_not_an_alias(question: str) -> None:
    assert all(kind != "SERVICE" for kind, *_ in targets(question))


def test_longer_expression_wins_and_one_place_is_one_mention() -> None:
    value = raw()
    value["identifiers"]["SERVICE"]["explicit"] = r"(?<![\w-])(?:tc-(?:gateway|business)|gateway)(?![\w-])"
    value["identifiers"]["SERVICE"]["aliases"] = {"tc-gateway": ["gateway"], "tc-business": ["gateway business"]}
    text = analyze_text("gateway business 에러와 gateway 에러", load(value), SEOUL, REFERENCE)
    assert [mention.payload.value for mention in text.of_type(MentionType.TARGET)] == ["tc-business", "tc-gateway"]


def test_registered_name_is_not_also_an_equipment() -> None:
    # 설비 정규식은 "tc-gateway"와 "게이트웨이랑"도 읽습니다.
    assert targets("tc-gateway 상태") == [("SERVICE", "tc-gateway", "tc-gateway")]
    assert targets("게이트웨이랑 설비 상태") == [("SERVICE", "tc-gateway", "게이트웨이")]
    # 바로 뒤에 설비라고 적었으면 설비 이름일 수도 있습니다.
    assert set(targets("게이트웨이 설비 상태")) == {("EQP", "게이트웨이", "게이트웨이"), ("SERVICE", "tc-gateway", "게이트웨이")}


@pytest.mark.parametrize(("question", "expected"), [
    (f"추적 ID {TRACE}의 처리 흐름", ("TRACE", TRACE, TRACE)),
    ("EqpStateService 클래스의 소스 위치", ("SYMBOL", "EqpStateService", "EqpStateService")),
    ("ETC_004 에러 로그와 연결 상태", ("EQP", "ETC_004", "ETC_004")),
    ("전체 라인 현황", ("LINE", "ALL", "전체 라인")),
])
def test_each_type_keeps_its_own_identifier(question: str, expected: tuple[str, str, str]) -> None:
    assert targets(question) == [expected]


def test_reference_words_belong_to_their_type() -> None:
    def kinds(question: str) -> list[tuple[TargetKind, str]]:
        text = analyze_text(question, WIDE, SEOUL, REFERENCE)
        return [(mention.payload.kind, mention.payload.target_type) for mention in text.of_type(MentionType.TARGET)]

    assert kinds("그 설비 상태") == [(TargetKind.ANAPHOR, "EQP")]
    assert kinds("그 서비스 에러") == [(TargetKind.ANAPHOR, "SERVICE")]
    assert kinds("선택한 라인 현황") == [(TargetKind.REQUEST, "LINE")]
    assert kinds("에러 로그 서비스별로") == []


def test_classification_uses_registered_names() -> None:
    question = "게이트웨이와 TC Gateway, 백엔드의 에러 로그와 ETC_004 상태"
    text = analyze_text(question, WIDE, SEOUL, REFERENCE)
    request = build_reading(text, context(), WIDE, ())
    names = ["tc-gateway", "tc-ui-backend", "ETC_004"]
    assert json.loads(request.text)["subjectCandidates"] == names
    properties = request.schema["properties"]["needs"]["items"]["properties"]
    assert properties["subjects"]["items"] == {"enum": names}
    answer = {"request": "게이트웨이와", "intent": "errors", "subjects": ["tc-gateway"]}
    answer |= {name: [] if name == "times" else "없음" for name in ("times", "calc") if name in properties}
    assert parse_reading({"needs": [answer]}, request)[0].subjects == ("tc-gateway",)


def plan(question: str, *rows: ReadNeed, blocked: dict[str, list[str]] | None = None) -> list[dict[str, JsonValue]]:
    built = graph(question, WIDE, *rows)
    result = to_plan(built, WIDE, {}, blocked or {}, {}, JOB, {})
    return [values for item in result["requirements"] for values in item["inputs"]]


def test_blocked_registered_name_is_denied_for_its_alias() -> None:
    question = "오늘 게이트웨이의 에러 로그"
    reading = row(question, "errors", "tc-gateway")
    allowed, = plan(question, reading)
    assert (allowed["target"], allowed["error"], "targetSource" in allowed) == ("tc-gateway", None, False)
    denied, = plan(question, reading, blocked={"SERVICE": [fingerprint("tc-gateway")]})
    assert (denied["target"], denied["error"]) == (None, "DENIED")


def test_values_of_different_units_are_told_apart_by_the_written_name() -> None:
    value = raw()
    value["intents"]["errors"]["outputs"]["time"] = {
        "path": "occurredAt", "kind": "instant", "unit": "instant", "cardinality": "multiple", "selectors": [],
        "evidence": "row", "description": "에러 시각", "matches": ["시각"]}
    question = "오늘 게이트웨이의 에러 시각과 백엔드의 에러 건수를 보여 주고 둘의 차이도 알려 줘"
    result = graph(question, load(value), row(question, "errors", "tc-gateway", "tc-ui-backend"),
                   row("둘의 차이도", "errors", "tc-gateway", "tc-ui-backend", calc="차이"))
    assert [need.intent for need in result.needs] == ["errors", "errors", "OUT_OF_SCOPE"]


# 2. 기본 대상

@pytest.mark.parametrize(("question", "intent", "value"), [
    ("오늘 에러 로그 보여 줘", "errors", "tc-business"), ("격리된 설비 보여 줘", "quarantine", "ALL"), ("현황 보여 줘", "overview", "ALL"),
    ("2026-11-25 10:30 라인 현황 보여 줘", "overview", "ALL"),
])
def test_default_target_is_used_when_no_target_is_named(question: str, intent: str, value: str) -> None:
    assert slots(question, row(question, intent)) == [default(intent, value)]


@pytest.mark.parametrize(("question", "intent"), [
    ("그 설비 격리됐어?", "quarantine"), ("이 설비 격리됐어?", "quarantine"), ("아까 말한 장비 격리 사유", "quarantine"),
    ("화면에서 고른 설비 격리됐어?", "quarantine"), ("직전에 조회한 설비 격리됐어?", "quarantine"), ("거기 격리 사유 알려 줘", "quarantine"),
    ("설비는 아직 못 골랐는데 격리 사유를 보여 줘", "quarantine"),
    ("C109 설비 격리됐어?", "quarantine"),  # 등록 형식이 아니어도 대상을 말한 것입니다
    ("그 서비스 에러 로그 보여 줘", "errors"), ("방금 조회한 서비스의 에러 로그", "errors"),
    ("그 라인 현황 보여 줘", "overview"), ("3번 라인 현황 보여 줘", "overview"), ("A라인 현황 보여 줘", "overview"),
    ("그 설비 현황 보여 줘", "overview"),
])
def test_default_target_does_not_replace_an_unresolved_reference(question: str, intent: str) -> None:
    assert slots(question, row(question, intent)) == [unresolved(intent)]


def test_default_target_does_not_settle_two_named_targets() -> None:
    question = "게이트웨이랑 백엔드 에러 로그"
    assert slots(question, row(question, "errors")) == [unresolved("errors")]


def test_named_target_comes_before_the_default() -> None:
    # 앞 문장의 대상을 잇지 못했어도 질문이 대상을 말했으므로 기본 대상으로 바꾸지 않고 확인합니다.
    question = "게이트웨이가 이상해. 에러 로그 보여 줘"
    assert slots(question, row("에러 로그 보여", "errors", "tc-gateway")) == [named("errors", "tc-gateway")]
    assert slots(question, row("에러 로그 보여", "errors")) == [unresolved("errors")]


def test_screen_selection_is_used_only_when_the_question_points_at_it() -> None:
    screen = (reference("EQP-NOW"),)
    question = "격리된 설비 보여 줘"
    for reading in (row(question, "quarantine"), row(question, "quarantine", "EQP-NOW")):
        assert slots(question, reading, refs=screen) == [default("quarantine", "ALL")]
    for question in ("화면에서 고른 설비 격리됐어?", "그 설비 격리됐어?"):
        assert slots(question, row(question, "quarantine"), refs=screen) == [
            ("quarantine", "EQP-NOW", Source.REQUEST, SlotStatus.FIXED)]
    question = "이 설비 격리됐어?"
    assert slots(question, row(question, "quarantine", "EQP-NOW"), refs=screen) == [
        ("quarantine", "EQP-NOW", Source.REQUEST, SlotStatus.CHOSEN)]


def test_resumed_need_keeps_its_confirmed_target() -> None:
    question = "앞에서 못 끝낸 격리 조회를 이어서 보여 줘"

    def pending(target: str | None, *missing: str) -> ContextRef:
        return ContextRef("pending", RefKind.HISTORY, RefTag.RESUME, None, target, None, "quarantine", ("reason",), missing, (), 1)

    assert slots(question, row(question, "quarantine"), refs=(pending("ETC_004", "outputs"),)) == [
        ("quarantine", "ETC_004", Source.HISTORY, SlotStatus.FIXED)]
    # 대상을 되물은 요구를 대상 없이 이어받으면 기본 대상으로 바꾸지 않습니다.
    assert slots(question, row(question, "quarantine"), refs=(pending(None, "target"),)) == [unresolved("quarantine")]


def test_intent_without_a_default_still_asks() -> None:
    assert slots("상태 보여 줘", row("상태 보여 줘", "connection")) == [unresolved("connection")]


def test_plan_records_the_default_and_checks_its_approval() -> None:
    question = "오늘 에러 로그 보여 줘"
    used, = plan(question, row(question, "errors"))
    assert (used["target"], used["error"], used["targetSource"]) == ("tc-business", None, "DEFAULT")
    denied, = plan(question, row(question, "errors"), blocked={"SERVICE": [fingerprint("tc-business")]})
    assert (denied["target"], denied["error"]) == (None, "DENIED")


def test_default_target_is_calculated_over_two_periods() -> None:
    question = "오늘 에러 건수가 어제 에러 건수보다 얼마나 늘었는지 차이를 알려 줘"
    built = graph(question, WIDE, row(question, "errors", times=("T1", "T2"), calc="차이"))
    need, = built.needs
    assert need.kind == NeedKind.OPERATION and need.operation is not None
    assert [(item.role, item.target.value, item.target.source) for item in need.operation.operands] == [
        (OperandRole.BASELINE, "tc-business", Source.DEFAULT), (OperandRole.COMPARAND, "tc-business", Source.DEFAULT)]
    starts = [item.period.start.value for item in need.operation.operands]
    assert None not in starts and starts[0] < starts[1]
    assert [values["targetSource"] for values in plan(question, row(question, "errors", times=("T1", "T2"), calc="차이"))] == [
        "DEFAULT", "DEFAULT"]


def test_calculation_over_an_unresolved_reference_still_asks() -> None:
    question = "그 서비스의 오늘 에러 건수와 어제 에러 건수를 비교해 줘"
    values = plan(question, row(question, "errors", times=("T1", "T2"), calc="비교"))
    assert values and all(item["target"] is None and item["error"] == "RESOURCE_NOT_FOUND" for item in values)


# 3. 유형이 다른 대상

def test_each_need_takes_the_target_of_its_type() -> None:
    question = "ETC_004 상태랑 게이트웨이 에러 로그 보여 줘"
    expected = [named("connection", "ETC_004"), named("errors", "tc-gateway")]
    both = ("ETC_004", "tc-gateway")
    assert slots(question, row(question, "connection", *both), row(question, "errors", *both)) == expected
    assert slots(question, row(question, "connection", "ETC_004"), row("게이트웨이 에러", "errors", "tc-gateway")) == expected


def test_only_other_types_fall_back_to_the_default() -> None:
    question = "ETC_004 상태랑 오늘 에러 로그 보여 줘"
    for reading in (row("오늘 에러 로그", "errors", "ETC_004"), row("오늘 에러 로그", "errors"), row(question, "errors", "ETC_004")):
        assert slots(question, row(question, "connection", "ETC_004"), reading) == [
            named("connection", "ETC_004"), default("errors", "tc-business")]


def test_only_other_types_without_a_default_need_confirmation() -> None:
    question = "ETC_004 실행 로그 보여 줘"
    for reading in (row(question, "serviceLogs", "ETC_004"), row(question, "serviceLogs")):
        assert slots(question, reading) == [("serviceLogs", None, Source.NONE, SlotStatus.INVALID)]


def test_selected_equipment_does_not_become_the_service() -> None:
    question = "화면에서 고른 설비 상태와 에러 로그 보여 줘"
    assert slots(question, row(question, "connection", "EQP-NOW"), row(question, "errors", "EQP-NOW"),
                 refs=(reference("EQP-NOW"),)) == [
        ("connection", "EQP-NOW", Source.REQUEST, SlotStatus.FIXED), default("errors", "tc-business")]


def test_chosen_context_target_is_used_beside_another_type() -> None:
    question = "게이트웨이 에러 로그와 연결 상태"
    assert slots(question, row(question, "errors", "tc-gateway"), row("연결 상태", "connection", "EQP-NOW"),
                 refs=(reference("EQP-NOW"),)) == [
        named("errors", "tc-gateway"), ("connection", "EQP-NOW", Source.REQUEST, SlotStatus.CHOSEN)]


def test_trace_and_symbol_targets_reach_their_needs() -> None:
    question = f"추적 ID {TRACE}의 처리 흐름과 EqpStateService 소스 위치"
    names = (TRACE, "EqpStateService")
    assert slots(question, row(question, "trace", *names), row(question, "code", *names)) == [
        named("trace", TRACE), named("code", "EqpStateService")]
