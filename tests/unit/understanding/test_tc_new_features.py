"""운영 등록 파일(tc.yaml)의 새 조회를 처음 보는 문장으로 계획과 답까지 확인합니다."""

import json

import pytest
from classified import REFERENCE, SEOUL, graph, only, row
from conftest import workflow
from searching import unsearched
import test_prior_times
from test_prior_times import COMM, DLQ, comms, dlq, reply

from nori_ai_broker.understanding.asked import asked_filters, row_nouns, time_words, value_columns, value_names
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.reading import instructions
from nori_ai_broker.understanding.types import (
    ConditionTerm, IntentTerm, MentionType, OffsetStatus, OutputTerm, SlotStatus, Source, TargetTerm, ValueTerm,
)
from nori_ai_broker.understanding.whose import asked_whose


TC = workflow("tc")
DEPLOYS, FLEET, PORTS, ERRORS = "tc.deploys.history", "tc.eqp.overview", "tc.eqp.readPorts", "tc.logs.errors"
DAY = ("2026-12-12T15:00:00Z", "2026-12-13T15:00:00Z")


def ask(monkeypatch: pytest.MonkeyPatch, question: str, answers: dict, *rows) -> tuple[str, list]:
    text, sent, _ = test_prior_times.ask(monkeypatch, question, answers, *rows, registration=TC)
    return text, sent


def explicit(question: str) -> set[tuple[str, str]]:
    return {(item.payload.target_type, item.payload.value) for item in analyze_text(question, TC, SEOUL, REFERENCE).of_type(MentionType.TARGET)
            if isinstance(item.payload, TargetTerm) and item.payload.value}


def test_the_registered_instructions_fit_the_model() -> None:
    assert len(instructions(TC).encode()) <= 26_000


# 대상 유형

@pytest.mark.parametrize(("question", "intent", "subject", "outputs"), [
    ("ETCH-21 파라미터 가운데 MAX_WAIT_SEC에 지금 뭐라고 적혀 있어?", "parameters", "ETCH-21", {"paramName"}),
    ("PVD-3 압력 관련 파라미터 최근에 바뀐 게 언제야?", "parameters", "PVD-3", {"paramUpdatedAt"}),
    ("CVD-08 2번 포트 캐리어 ID 뭐야", "ports", "CVD-08", {"portId", "portCarrierId"}),
    ("DIFF_A 라인 설비들 현황 어때?", "fleet", "DIFF_A", {"stateSummary"}),
    ("P2_LINE 장비 현황 한 번에 보여 줘", "fleet", "P2_LINE", {"connectionSummary"}),
    ("ETCH-21에 모델 언제 내려보냈어?", "deployHistory", "ETCH-21", {"deployModel"}),
    ("ETCH-21 왜 격리됐는지 알려 줘", "quarantine", "ETCH-21", {"quarantineReason"}),
    ("PVD-3 repair task 언제 생겼어?", "repairTasks", "PVD-3", {"repairCreatedAt"}),
    ("게이트웨이 경고 로그 몇 건이나 쌓였나요?", "serverErrors", "tc-gateway", {"errorCount"}),
    ("화면 백엔드 access 로그 좀 볼게", "serverLogs", "tc-ui-backend", {"logMessage"}),
    ("CVD-08 처리하면서 난 서버 에러 로그 있나", "equipmentLogs", "CVD-08", {"eqpLogMessage"}),
    ("추적 4bf92f3577b34da6a3ce929d0e0e4736의 구간별 소요 시간", "trace", "4bf92f3577b34da6a3ce929d0e0e4736", {"spanDuration"}),
    ("비즈니스 요청 가운데 2초 이상 걸린 호출 뽑아 줄래", "traceSearch", "tc-business", {"tracedDuration"}),
    ("EquipmentRuntimeSpec 소스 어디 있어?", "code", "EquipmentRuntimeSpec", {"codePath"}),
    ("비즈니스 서버가 왜 에러를 뱉는지 파헤쳐 줘", "investigateService", "tc-business", {"serviceObservations"}),
])
def test_unseen_questions_reach_the_named_target(question: str, intent: str, subject: str, outputs: set[str]) -> None:
    need = only(graph(question, TC, row(question, intent, subject)), intent)
    assert (need.target.value, need.target.source) == (subject, Source.EXPLICIT)
    assert outputs <= {slot.name for slot in need.outputs}


@pytest.mark.parametrize(("question", "intent"), [
    ("현장 설비 중에 다운된 장비 목록 줘", "fleet"), ("지난주에 배포를 제일 많이 돌린 날은?", "deployHistory"), ("지금 격리돼 있는 장비 있어?", "quarantine"),
    ("오늘 격리로 넘어간 설비 수 좀 세어 줘", "quarantine"), ("수동 조치가 필요한 복구 작업만 골라 줘", "repairTasks"),
    ("SocketTimeoutException 오늘 났었어?", "serverErrors"), ("오늘 오전에 실패한 호출 목록", "traceSearch"),
    ("서버 전반에 예외가 늘었는데 이유가 뭐죠", "investigateService"),
])
def test_everything_is_read_when_nothing_is_named(question: str, intent: str) -> None:
    need = only(graph(question, TC, row(question, intent, "ALL")), intent)
    assert (need.target.value, need.target.source) == ("ALL", Source.DEFAULT)


@pytest.mark.parametrize(("question", "types"), [
    ("ETCH-21과 P2_LINE 중 어디 이야기인가요", {"P2_LINE": "LINE", "ETCH-21": "EQP"}),
    ("ETCH-01 라인은 어디야", {"ETCH-01": "EQP"}),
    ("SocketTimeoutException이 나는 코드 보여 줘", {"SocketTimeoutException": "SYMBOL"}),
])
def test_names_belong_to_their_type(question: str, types: dict[str, str]) -> None:
    found = explicit(question)
    assert all((kind, name) in found for name, kind in types.items())


@pytest.mark.parametrize(("question", "value"), [
    ("상태가 PARTIAL_FAILED인 배포 목록을 보여 줘", "PARTIAL_FAILED"), ("COAT_12의 Gateway DLQ 보여 줘", "tc-gateway"),
    ("오늘 격리로 넘어간 설비 알려 줘", "넘어간"),
])
def test_values_and_modifiers_are_not_equipment(question: str, value: str) -> None:
    assert ("EQP", value) not in explicit(question) and ("EQP_SCOPE", value) not in explicit(question)


def test_an_equipment_name_carries_over_to_the_wider_type() -> None:
    question = "ETCH-21 연결 상태를 보여 주고 최근 배포도 알려 줘"
    result = graph(question, TC, row("ETCH-21 연결", "connection", "ETCH-21"), row("최근 배포도", "deployHistory", "ETCH-21"))
    assert [need.target.value for need in result.needs] == ["ETCH-21", "ETCH-21"]


# 낱말과 조건

def test_an_intent_nobody_named_does_not_take_words() -> None:
    # "마지막 통신"은 통신을 부른 말이라, 같은 자리의 "시각"을 부르지 않은 의도로 읽지 않습니다.
    text = analyze_text("ETCH-21의 마지막 통신 시각을 알려 줘", TC, SEOUL, REFERENCE)
    assert {name for item in text.of_type(MentionType.INTENT) if isinstance(item.payload, IntentTerm) for name in item.payload.intents} == {"communications"}
    owned = [item.payload.outputs for item in text.of_type(MentionType.OUTPUT) if isinstance(item.payload, OutputTerm)]
    assert (("communications", "occurredAt"),) in owned


@pytest.mark.parametrize(("question", "output", "value"), [
    ("ETCH-21의 연결이 끊긴 것으로 확인되면 현재 LOT를 보여 줘", ("connection", "connectionState"), "OFFLINE"),
    ("ETCH-21이 연결됨으로 나오면 통신 기록을 보여 줘", ("connection", "connectionState"), "ONLINE"),
])
def test_a_condition_belongs_to_the_value_next_to_it(question: str, output: tuple[str, str], value: str) -> None:
    condition, = analyze_text(question, TC, SEOUL, REFERENCE).of_type(MentionType.CONDITION)
    assert condition.payload == ConditionTerm(False, output, value)


@pytest.mark.parametrize("question", ["ETCH-21의 운영 관측값을 볼 수 없으면 알려 줘", "HSMS 메시지와 업무 메시지를 구별하면 무엇을 알 수 있나요?"])
def test_a_value_far_from_the_condition_is_not_its_value(question: str) -> None:
    assert not any(item.payload.output for item in analyze_text(question, TC, SEOUL, REFERENCE).of_type(MentionType.CONDITION))


@pytest.mark.parametrize(("words", "minutes"), [("1시간 전부터", -60), ("1시간 30분 전부터", -90), ("20분 전부터", -20)])
def test_hours_count_as_minutes(words: str, minutes: int) -> None:
    text = analyze_text(f"어제 ETCH-21의 마지막 통신 시각을 찾고 그 시각 {words} 그 시각까지 DLQ를 보여 줘", TC, SEOUL, REFERENCE)
    offsets = [item.payload.offset_minutes for item in text.of_type(MentionType.VALUE)
               if isinstance(item.payload, ValueTerm) and item.payload.offset_status not in {OffsetStatus.NONE}]
    assert offsets == [minutes]


def test_a_duration_is_not_a_period() -> None:
    question = "게이트웨이 요청 중 1초 넘게 걸린 것만 보여 줘"
    need = only(graph(question, TC, row(question, "traceSearch", "tc-gateway")), "traceSearch")
    assert need.period.start.status == SlotStatus.FIXED and need.period.end.value == REFERENCE
    assert (need.period.end.value - need.period.start.value).total_seconds() == 3600


CUT_LINK = {"OFFLINE", "ENDED", "DISCONNECTED"}  # 모두 "연결 끊김"으로 보입니다


@pytest.mark.parametrize(("text", "filters", "which"), [
    ("연결 끊긴 설비만 보여 줘", [("connectionSummary", CUT_LINK, False)], []),
    ("연결 안 끊긴 설비만 보여 줘", [("connectionSummary", CUT_LINK, True)], []),
    ("연결이 끊기지 않은 설비만 보여 줘", [("connectionSummary", CUT_LINK, True)], []),
    ("적용 안 된 값만 보여 줘", [("currentlyApplied", {False}, False)], []),
    ("미적용 파라미터를 보여 줘", [("currentlyApplied", {False}, False)], []),
    ("적용 안 된 파라미터는 빼고 보여 줘", [("currentlyApplied", {False}, True)], []),
    ("FOUP인지 카세트인지 알려 줘", [], ["carrierType"]),
    ("상태를 알려 줘", [], []),
    ("사용 중지된 설비 알려 줘", [("useSummary", {"DISABLED"}, False)], []),
    ("사용 중인 설비 알려 줘", [("useSummary", {"ENABLED"}, False)], []),
    ("멈춘 설비와 놀고 있는 설비", [("stateSummary", {"DOWN", "IDLE"}, False)], []),
    ("에러로 끝난 요청만 보여 줘", [("tracedStatus", {"ERROR"}, False)], []),
])
def test_conditions_and_questions_about_a_value_differ(text: str, filters: list, which: list) -> None:
    owner = {name: intent for intent in ("fleet", "parameters", "ports", "traceSearch") for name in value_names(TC.intents[intent])}
    rule = TC.intents[owner[[*(name for name, _, _ in filters), *which, "tracedStatus"][0]]]
    found, asked, _ = asked_filters(text, value_columns(rule, value_names(rule)), row_nouns(rule), time_words(rule))
    assert [(entry["output"], set(entry["values"]), entry["excluded"]) for entry in found] == filters and asked == which


@pytest.mark.parametrize(("text", "filters"), [
    ("서버 쪽 오류는 모두 몇 건이야", []), ("오류 로그를 보여 줘", []), ("오류 수준별로 몇 건이야", []), ("오류 로그의 오류 수준이 뭐야", []),
    ("오류만 몇 건이야", [(["ERROR"], False)]), ("오류 수준 로그 몇 건이야", [(["ERROR"], False)]), ("ERROR 로그 몇 건이야", [(["ERROR"], False)]),
    ("경고랑 오류가 각각 몇 건이야", [(["WARN", "ERROR"], False)]), ("경고는 빼고 보여 줘", [(["WARN"], True)]),
])
def test_the_word_for_the_rows_is_not_a_condition(text: str, filters: list) -> None:
    rule = TC.intents["serverErrors"]
    found, _, _ = asked_filters(text, value_columns(rule, ["errorLevel"]), row_nouns(rule), time_words(rule))
    assert [(entry["values"], entry["excluded"]) for entry in found] == filters


# 답

def deploy(key: int, started: str, total: int = 1, **extra: object) -> dict:
    return {"deployKey": key, "deployName": f"배포-{key}", "deployStatus": "COMPLETED", "startedAt": started, "createdAt": started,
            "targets": {"total": total, "completed": total, "failed": 0}} | extra


def target(key: int, eqp: str) -> dict:
    return {"deployKey": key, "target": {"eqpId": eqp, "status": "COMPLETED"}}


def test_a_deploy_that_crosses_the_edge_of_the_period_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 배포 이력을 시작 시각과 종료 시각까지 보여 줘"
    rows = deploy(1, "2026-12-13T14:50:00Z", finishedAt="2026-12-13T15:20:00Z"), target(1, "ETCH-21")
    text, sent = ask(monkeypatch, question, {DEPLOYS: reply(DEPLOYS, "ALL", *rows)}, row(question, "deployHistory", "ALL", times=("T1",)))
    assert sent == [(DEPLOYS, *DAY)] and "배포-1" in text
    assert "일부만" not in text and "확인하지 못" not in text


def test_a_communication_outside_the_period_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 PACK-1의 통신 시각을 보여 줘"
    text, _ = ask(monkeypatch, question, {COMM: comms("2026-12-14T01:00:00Z")}, row(question, "communications", "PACK-1", times=("T1",)))
    assert "12-14 10:00" not in text


def test_targets_left_out_by_the_source_are_not_called_all(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 배포한 대상 설비를 모두 보여 줘"
    def told(total: int) -> str:
        rows = deploy(1, "2026-12-13T02:00:00Z", total=total), target(1, "ETCH-21"), target(1, "ETCH-22")
        return ask(monkeypatch, question, {DEPLOYS: reply(DEPLOYS, "ALL", *rows)}, row(question, "deployHistory", "ALL", times=("T1",)))[0]
    whole, cut = told(2), told(12)
    assert "ETCH-22" in whole and "ETCH-22" in cut and whole != cut
    assert "일부" in cut and "일부" not in whole


@pytest.mark.parametrize("targets", [1, 3, 40])
def test_deployed_equipment_is_not_counted_as_deploys(monkeypatch: pytest.MonkeyPatch, targets: int) -> None:
    question = "어제 배포 건수 알려 줘"
    rows = [item for key, started in ((2, "2026-12-13T03:00:00Z"), (1, "2026-12-13T02:00:00Z"))
            for item in (deploy(key, started, total=targets), *(target(key, f"ETCH-{number}") for number in range(targets)))]
    text, _ = ask(monkeypatch, question, {DEPLOYS: reply(DEPLOYS, "ALL", *rows)}, row(question, "deployHistory", "ALL", times=("T1",)))
    assert "배포 이름 2건" in text and f"{len(rows)}건" not in text and f"배포-1 {targets + 1}건" not in text


def test_every_source_value_of_a_state_is_grouped(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "지금 연결 끊긴 설비 몇 대야?"
    rows = [{"total": {"count": 4}}, *({"byConnection": {"state": state, "count": 1, "eqpIds": [eqp]}} for state, eqp in
                                       (("OFFLINE", "E-1"), ("ENDED", "E-2"), ("ONLINE", "E-3"), ("DISCONNECTED", "E-4")))]
    text, _ = ask(monkeypatch, question, {FLEET: reply(FLEET, "ALL", *rows)}, row(question, "fleet", "ALL"))
    assert all(name in text for name in ("E-1", "E-2", "E-4")) and "E-3" not in text and "모두 3대" in text


def test_a_group_received_in_pieces_is_counted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "지금 연결 끊긴 설비 몇 대야?"
    rows = [{"total": {"count": 4}}, {"byConnection": {"state": "OFFLINE", "count": 3, "eqpIds": ["E-1", "E-2"]}},
            {"byConnection": {"state": "OFFLINE", "eqpIds": ["E-3"]}}, {"byConnection": {"state": "ONLINE", "count": 1, "eqpIds": ["E-4"]}}]
    text, _ = ask(monkeypatch, question, {FLEET: reply(FLEET, "ALL", *rows)}, row(question, "fleet", "ALL"))
    assert "모두 3대" in text and "E-3" in text and "E-4" not in text and "2건" not in text


@pytest.mark.parametrize(("question", "own", "others"), [
    ("야간 근무자들 권한 보여 줘", False, True), ("kim's 권한 보여 줘", False, True), ("my permissions and kim's permissions", True, True),
    ("내 권한 보여 줘", True, False),
])
def test_whose_permission_is_asked(question: str, own: bool, others: bool) -> None:
    found = asked_whose(question, TC.intents["permissions"].own_only)
    assert (found.own, found.others) == (own, others)


def test_groups_are_not_counted_as_equipment(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "연결 상태별로 몇 대씩 있어?"
    rows = [{"total": {"count": 4}}, *({"byConnection": {"state": state, "count": len(eqp), "eqpIds": eqp}} for state, eqp in
                                       (("OFFLINE", ["E-1", "E-2"]), ("ENDED", ["E-3"]), ("ONLINE", ["E-4"])))]
    text, _ = ask(monkeypatch, question, {FLEET: reply(FLEET, "ALL", *rows)}, row(question, "fleet", "ALL"))
    assert "연결됨" in text and "3대" in text and "1대" in text and "3건" not in text


def test_a_numbered_port_selects_its_row(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "CVD-08 2번 포트에 놓인 캐리어 알려 줘"
    rows = [{"portId": str(number), "portState": "LOADED", "carrierId": f"CAR-{number}"} for number in (1, 2)]
    text, _ = ask(monkeypatch, question, {PORTS: reply(PORTS, "CVD-08", *rows)}, row(question, "ports", "CVD-08"))
    assert "CAR-2" in text and "CAR-1" not in text


@pytest.mark.parametrize(("question", "shown", "hidden"), [
    ("오늘 서버에서 난 NullPointerException만 보여 줘", "NullPointerException", "TimeoutException"),
])
def test_a_joined_name_selects_its_rows(monkeypatch: pytest.MonkeyPatch, question: str, shown: str, hidden: str) -> None:
    # 낱말로 찾는 조회가 없을 때 받은 행을 칸의 값으로 거르는 것을 봅니다. 있을 때는 test_sought.py가 봅니다.
    monkeypatch.setattr("test_tc_new_features.TC", unsearched())
    rows = [{"occurredAt": f"2026-12-14T01:0{index}:00Z", "service": "tc-gateway", "level": "ERROR", "message": f"오류 {index}", "exceptionType": name}
            for index, name in enumerate(("TimeoutException", "NullPointerException"))]
    text, _ = ask(monkeypatch, question, {ERRORS: reply(ERRORS, "ALL", *rows)}, row(question, "serverErrors", "ALL", times=("T1",)))
    assert shown in text and "1건(전체 2건)" in text and hidden not in text


def test_an_empty_list_names_the_record_not_its_time(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 PACK-1의 DLQ 항목과 실패 시각을 보여 줘"
    text, _ = ask(monkeypatch, question, {DLQ: dlq()}, row(question, "dlq", "PACK-1", times=("T1",)))
    assert "DLQ 항목은 없습니다(0건)" in text


def test_the_registration_names_no_internal_field() -> None:
    labels = json.dumps([output.description for rule in TC.intents.values() for output in rule.outputs.values()], ensure_ascii=False)
    assert not any(name in labels for name in ("malformedRows", "byConnection", "byEqpState", "eqpId", "total.count"))
