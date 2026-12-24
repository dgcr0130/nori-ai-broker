"""일상 말투로 말한 행의 조건, 처음·마지막, 함께 물은 수를 운영 등록 파일(tc.yaml)로 확인합니다."""

import re

import pytest
from classified import REFERENCE, SEOUL, row
from conftest import workflow
from test_prior_times import COMM, reply
from test_tc_new_features import DEPLOYS, ERRORS, FLEET, ask, deploy

from nori_ai_broker.answers import plain_label
from nori_ai_broker.execution import _same_label
from nori_ai_broker.registration import _value_aliases
from nori_ai_broker.understanding.asked import (
    ValueColumn, _row_noun, asked_edges, asked_filters, counted_apart, crossed_filters, row_nouns, time_words, value_columns, value_names,
)
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.types import ConditionTerm, MentionType

TC = workflow("tc")
LOGS, PARAMETERS, QUARANTINE, TRACES = "tc.logs.service", "tc.eqp.readParameters", "tc.eqp.quarantine", "tc.traces.search"


# 값을 부르는 말: 등록의 모든 칸과 값

# 사람이 쓰지 않거나 다른 뜻이 되는 조합과 그 이유입니다.
NOT_SAID = {
    ("registration", "linkTestEnabled"): "설비 하나의 등록 정보 한 행이라 이 값으로 행을 고르지 않는다",
    ("registration", "heartbeatEnabled"): "설비 하나의 등록 정보 한 행이라 이 값으로 행을 고르지 않는다",
    ("registration", "keepAliveEnabled"): "설비 하나의 등록 정보 한 행이라 이 값으로 행을 고르지 않는다",
}
# "오류 로그 몇 건"의 "오류"는 수준이 아니라 그 조회의 행을 통틀어 부르는 말이다. "오류만", "오류인 로그"는 수준이다.
ROW_WORD = {("serverErrors", "errorLevel", "오류"): ("몇", "있어", "빼고")}


def _and(word: str) -> str:
    return f"{word}{'이랑' if (ord(word[-1]) - 0xAC00) % 28 else '랑'}" if "가" <= word[-1] <= "힣" else f"{word}랑"


def _calls(column: ValueColumn, word: str) -> bool:
    return any(pattern.fullmatch(word) for patterns in column.words.values() for pattern in patterns)


def _cases():
    for intent, rule in TC.intents.items():
        names = [name for name in value_names(rule) if rule.outputs[name].display_values or rule.outputs[name].kind == "boolean"] if rule.action == "READ" else []
        columns = value_columns(rule, names)
        shown = {name: list(dict.fromkeys(plain_label(label) for label in rule.outputs[name].display_values.values())) for name in names}
        for name in names:
            output = rule.outputs[name]
            if (intent, name) in NOT_SAID:
                continue
            thing = _row_noun(rule, output) or "것"
            unit = "대" if thing == "설비" else "건"
            if output.kind == "boolean":
                stem = output.description.removesuffix(" 여부")
                for word, value in ((f"{stem}된", True), (f"{stem} 안 된", False)):
                    for question in (f"{word} {thing}", f"{word} {thing} 몇 {unit}야", f"{word} {thing} 있어?", f"{word} 것만 보여 줘"):
                        yield intent, name, question, {value}, False
                    yield intent, name, f"{word} 것 빼고 보여 줘", {value}, True
                continue
            for place, word in enumerate(shown[name]):
                raws = {raw for raw, label in output.display_values.items() if plain_label(label) == word}
                # 두 칸이 같은 낱말을 값으로 쓰면 앞선 칸의 것이므로, 뒤 칸은 칸을 불러야 고를 수 있다.
                shared = any(_calls(columns[other], word) for other in names[:names.index(name)])
                called = f"{output.description}{'이' if (ord(output.description[-1]) - 0xAC00) % 28 else '가'} " if shared else ""
                questions = {f"{called}{word}인 {thing}": False, f"{called}{word}인 {thing} 몇 {unit}야": False, f"{called}{word}인 {thing} 있어?": False,
                             f"{called}{word}인 것만 보여 줘": False, f"{called}{word}인 것 빼고 보여 줘": True}
                if not shared:
                    questions |= {f"{word} {thing} 몇 {unit}야": False, f"{word} {thing} 있어?": False, f"{word}만 보여 줘": False, f"{word} 빼고 보여 줘": True}
                for question, excluded in questions.items():
                    if not any(part in question for part in ROW_WORD.get((intent, name, word), ())):
                        yield intent, name, question, raws, excluded
                other = shown[name][(place + 1) % len(shown[name])]
                if not shared and other != word and not any(_calls(columns[before], other) for before in names[:names.index(name)]):
                    both = raws | {raw for raw, label in output.display_values.items() if plain_label(label) == other}
                    yield intent, name, f"{_and(word)} {other}만 보여 줘", both, False


CASES = list(_cases())


def test_the_table_covers_every_registered_state() -> None:
    covered = {(intent, name) for intent, name, *_ in CASES} | set(NOT_SAID)
    states = {(intent, name) for intent, rule in TC.intents.items() if rule.action == "READ" for name, output in rule.outputs.items()
              if output.path is not None and (output.display_values or output.kind == "boolean")}
    assert covered == states and len(CASES) > 600


@pytest.mark.parametrize("intent", sorted({case[0] for case in CASES}))
def test_every_registered_value_selects_its_rows(intent: str) -> None:
    rule = TC.intents[intent]
    columns, nouns, times = value_columns(rule, value_names(rule)), row_nouns(rule), time_words(rule)
    wrong = []
    for _, name, question, raws, excluded in (case for case in CASES if case[0] == intent):
        found = [(entry["output"], set(_same_label(rule.outputs[entry["output"]], entry["values"], question)), entry["excluded"])
                 for entry in asked_filters(question, columns, nouns, times)[0]]
        if found != [(name, raws, excluded)]:
            wrong.append((question, found))
    assert wrong == []


def test_every_other_name_of_a_value_selects_it() -> None:
    """등록에 적은 다른 이름은 어느 것이나 그 값 하나를 부릅니다."""
    wrong = []
    for intent, rule in TC.intents.items():
        columns = value_columns(rule, value_names(rule))
        for name, output in rule.outputs.items():
            for raw, patterns in output.value_aliases.items():
                assert patterns and all(re.compile(pattern.replace("{target}", "설비")) for pattern in patterns), (intent, name, raw)
                assert raw in columns[name].words
                wrong += [] if output.display_values or raw in (True, False) else [(intent, name, raw)]
    assert wrong == []


@pytest.mark.parametrize(("intent", "question", "output", "values", "excluded"), [
    # 로그 수준
    ("serverLogs", "게이트웨이 에러 로그만 보여 줘", "logLevel", {"ERROR"}, False),
    ("serverLogs", "warn 로그 있어?", "logLevel", {"WARN"}, False),
    ("serverLogs", "warning만 골라 줘", "logLevel", {"WARN"}, False),
    ("equipmentLogs", "서버 로그에 에러가 있었어?", "eqpLogLevel", {"ERROR"}, False),
    ("equipmentLogs", "경고랑 에러만", "eqpLogLevel", {"WARN", "ERROR"}, False),
    ("equipmentLogs", "error 몇 건이야", "eqpLogLevel", {"ERROR"}, False),
    # 설비 현황
    ("fleet", "PLC 설비는 몇 대고 어떤 것들이야?", "interfaceSummary", {"PLC"}, False),
    ("fleet", "SECS 장비가 몇 대야", "interfaceSummary", {"SECS"}, False),
    ("fleet", "비활성 설비 몇 대?", "useSummary", {"DISABLED"}, False),
    ("fleet", "운영 상태가 일시 정지인 설비 있어?", "stateSummary", {"PAUSE"}, False),
    ("fleet", "일시정지된 설비 이름", "stateSummary", {"PAUSE"}, False),
    ("fleet", "정지된 설비 이름", "stateSummary", {"DOWN"}, False),
    # 배포와 복구
    ("deployHistory", "진행 중인 배포 있어?", "deployStatus", {"RUNNING"}, False),
    ("deployHistory", "완료 안 된 배포 있어?", "deployStatus", {"COMPLETED"}, True),
    ("deployHistory", "완료되지 않은 배포", "deployStatus", {"COMPLETED"}, True),
    ("deployHistory", "배포 중에 롤백된 설비 있어?", "deployTargetStatus", {"ROLLED_BACK"}, False),
    ("deployHistory", "배포에 실패한 설비", "deployTargetStatus", {"FAILED"}, False),
    ("deployHistory", "실패한 배포", "deployStatus", {"FAILED"}, False),
    ("repairTasks", "복구 작업 중에 JAR 다시 불러오기인 것만", "repairAction", {"JAR_RELOAD"}, False),
    ("repairTasks", "설비 내리기 조치만 보여 줘", "repairAction", {"RUNTIME_DELETE"}, False),
    # 요청 결과
    ("traceSearch", "성공한 요청은 몇 건이야", "tracedStatus", {"OK", "UNSET"}, False),
    ("traceSearch", "오류 없는 요청만", "tracedStatus", {"ERROR"}, True),
    # 방향은 TC 쪽에서 본 것이다
    ("communications", "TC가 받은 메시지 몇 건?", "direction", {"RECV"}, False),
    ("communications", "\ue000가 보낸 메시지만 보여 줘", "direction", {"RECV"}, False),
    ("communications", "이 설비에서 실제로 받은 메시지", "direction", {"RECV"}, False),
    ("communications", "\ue000에 TC가 보낸 메시지만", "direction", {"SEND"}, False),
    ("communications", "\ue000가 받은 메시지", "direction", {"SEND"}, False),
    ("parameters", "아직 안 먹은 것만 골라 줘", "currentlyApplied", {False}, False),
    ("parameters", "적용 안 된 파라미터는 빼고", "currentlyApplied", {False}, True),
])
def test_everyday_words_select_the_rows(intent: str, question: str, output: str, values: set, excluded: bool) -> None:
    rule = TC.intents[intent]
    found, _, _ = asked_filters(question, value_columns(rule, value_names(rule)), row_nouns(rule), time_words(rule))
    assert [(entry["output"], set(_same_label(rule.outputs[entry["output"]], entry["values"], question)), entry["excluded"]) for entry in found] == [(output, values, excluded)]


@pytest.mark.parametrize(("intent", "question"), [
    ("communications", "보낸 메시지를 보여 줘"),  # 누가 보냈는지 말하지 않았다
    ("communications", "TC와 \ue000가 주고받은 메시지"),
    ("communications", "TC가 보낸 메시지에 응답이 없던 때의 기록"),
    ("serverLogs", "로그 상세 내용 보여 줘"),
    ("serverLogs", "로그 정보 좀 줘"),
    ("serverLogs", "에러 나기 직전 로그 보여 줘"),
    ("deployHistory", "배포 완료 시각 알려 줘"),
    ("deployHistory", "마지막 배포가 실패면 배포 오류 내용 알려 줘"),
    ("deployHistory", "배포 완료 여부를 알려 줘"),
    ("serverErrors", "오류 로그 몇 건이야"),
    ("fleet", "가동률 알려 줘"),
])
def test_words_that_are_not_a_condition(intent: str, question: str) -> None:
    rule = TC.intents[intent]
    assert asked_filters(question, value_columns(rule, value_names(rule)), row_nouns(rule), time_words(rule))[0] == []


@pytest.mark.parametrize("aliases", [{"NOPE": ["없는 값"]}, {"OFFLINE": []}, {"OFFLINE": ["("]}, {}, ["오프라인"]])
def test_an_alias_must_name_a_registered_value(aliases: object) -> None:
    with pytest.raises((ValueError, re.error)):
        _value_aliases(aliases, "string", {"OFFLINE": "연결 끊김"})


# 처음과 마지막

@pytest.mark.parametrize(("intent", "question", "edges"), [
    ("serverErrors", "처음 난 에러가 뭐야", ["EARLIEST"]),
    ("serverErrors", "처음 난 에러 시각이랑 마지막 에러 시각", ["EARLIEST", "LATEST"]),
    ("serverLogs", "서버 로그 마지막 것 하나만", ["LATEST"]),
    ("serverLogs", "마지막 \ue001 로그 뭐야", ["LATEST"]),
    ("serverLogs", "맨 처음 로그", ["EARLIEST"]),
    ("repairTasks", "가장 오래된 복구 작업이 뭐야?", ["EARLIEST"]),
    ("quarantine", "격리된 지 가장 오래된 설비는?", ["EARLIEST"]),
    ("quarantine", "가장 최근에 격리된 설비", ["LATEST"]),
    ("repairTasks", "가장 최근에 만들어진 복구 작업", ["LATEST"]),
    ("traceSearch", "제일 최근 요청 하나만", ["LATEST"]),
    ("deployHistory", "첫 배포랑 마지막 배포", ["EARLIEST", "LATEST"]),
    ("communications", "\ue000가 마지막으로 \ue001 메시지 뭐야", ["LATEST"]),
    ("deployHistory", "최근 배포 보여 줘", []),
    ("traceSearch", "최근 요청들", []),
    ("serverErrors", "첫 오류 시각부터 10분 동안의 로그", []),
    ("communications", "마지막 메시지 한 건만이 아니라 전부", []),
    ("serverLogs", "처음 거 말고 다 보여 줘", []),
])
def test_edges_said_of_the_rows(intent: str, question: str, edges: list) -> None:
    assert asked_edges(question, TC.intents[intent]) == edges


def errors(*moments: str) -> dict:
    return reply(ERRORS, "tc-gateway", *({"occurredAt": moment, "service": "tc-gateway", "level": "ERROR", "message": f"오류 {index}", "eventCode": f"GW_{index}_X"}
                                         for index, moment in enumerate(moments)))


def test_the_first_and_the_last_are_both_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "오늘 게이트웨이에서 처음 난 에러 시각이랑 마지막 에러 시각"
    answers = {ERRORS: errors("2026-12-14T01:30:00Z", "2026-12-14T01:20:00Z", "2026-12-14T01:10:00Z")}
    text, _ = ask(monkeypatch, question, answers, row(question, "serverErrors", "tc-gateway", times=("T1",)))
    assert "10:10:00" in text and "10:30:00" in text and "10:20:00" not in text


def test_the_oldest_row_is_picked(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "격리된 지 가장 오래된 설비는?"
    rows = [{"eqpId": f"ETCH-{day}", "reasonCode": "INVALID_INPUT", "quarantinedAt": f"2026-12-{day:02}T01:00:00Z"} for day in (9, 7, 8)]
    text, _ = ask(monkeypatch, question, {QUARANTINE: reply(QUARANTINE, "ALL", *rows)}, row(question, "quarantine", "ALL"))
    assert "ETCH-7" in text and "ETCH-8" not in text and "ETCH-9" not in text


def test_the_last_of_the_matching_rows_is_picked(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "오늘 게이트웨이 마지막 에러 로그 뭐야"
    rows = [{"occurredAt": f"2026-12-14T01:0{minute}:00Z", "service": "tc-gateway", "level": level, "message": f"기록{minute}"}
            for minute, level in ((4, "INFO"), (3, "ERROR"), (2, "ERROR"), (1, "INFO"))]
    text, _ = ask(monkeypatch, question, {LOGS: reply(LOGS, "tc-gateway", *rows)}, row(question, "serverLogs", "tc-gateway", times=("T1",)))
    assert "기록3" in text and not any(f"기록{minute}" in text for minute in (1, 2, 4))


# 함께 물은 것

def groups(**held: dict) -> list:
    return [{"total": {"count": 4}}, *({group: {"state": state, "count": len(names), "eqpIds": names}} for group, states in held.items() for state, names in states.items())]


ROWS = groups(byEqpState={"RUN": ["E-1", "E-2"], "DOWN": ["E-3", "E-4"]}, byConnection={"ONLINE": ["E-1", "E-3"], "OFFLINE": ["E-2", "E-4"]})


@pytest.mark.parametrize(("question", "shown", "hidden"), [
    ("설비 총 몇 대고 가동 중인 건 몇 대, 멈춘 건 몇 대?", ("전체 설비 수는 4대", "E-1, E-2", "E-3, E-4"), ("연결",)),
    ("설비 몇 대고 그중 연결 끊긴 건 몇 대야?", ("전체 설비 수는 4대", "E-2, E-4"), ("E-1", "E-3")),
    ("연결 끊긴 설비 몇 대야?", ("E-2, E-4",), ("전체 설비 수는", "E-1")),
    ("전체 설비 대수랑 멈춘 설비 대수", ("전체 설비 수는 4대", "E-3, E-4"), ("E-1",)),
    ("설비 몇 대 있고 다 연결돼 있어?", ("전체 설비 수 4대", "연결됨", "E-1, E-3", "연결 끊김", "E-2, E-4"), ("가동",)),
    ("가동 중인데 연결 끊긴 설비 있어?", ("설비 1대", "E-2"), ("E-1", "E-3", "E-4")),
    ("연결 끊긴 것 중에 정지 아닌 설비", ("설비 1대", "E-2"), ("E-1", "E-3", "E-4")),
    ("가동 중인 설비는 몇 대고 연결 끊긴 설비는 몇 대야?", ("E-1, E-2", "E-2, E-4"), ("없습니다",)),
])
def test_counts_and_conditions_asked_together(monkeypatch: pytest.MonkeyPatch, question: str, shown: tuple, hidden: tuple) -> None:
    text, _ = ask(monkeypatch, question, {FLEET: reply(FLEET, "ALL", *ROWS)}, row(question, "fleet", "ALL"))
    assert all(part in text for part in shown) and not any(part in text for part in hidden), text


@pytest.mark.parametrize("question", ["가동 중인데 연결 끊긴 설비 있어?", "가동 중인데 연결 끊긴 설비 이름만 알려 줘"])
def test_groups_received_in_many_pieces_still_cross(monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    running, cut = [f"E-{number:03}" for number in range(40)], [f"E-{number:03}" for number in range(39, 60)]
    rows = [{"total": {"count": 60}}, *({group: {"state": state, "eqpIds": [name], **({"count": len(names)} if place == 0 else {})}}
                                        for group, state, names in (("byEqpState", "RUN", running), ("byConnection", "OFFLINE", cut)) for place, name in enumerate(names))]
    text, _ = ask(monkeypatch, question, {FLEET: reply(FLEET, "ALL", *rows)}, row(question, "fleet", "ALL"))
    assert "설비 1대" in text and "E-039" in text and "E-038" not in text and "E-040" not in text


def test_conditions_on_other_groups_are_both_or_each() -> None:
    rule = TC.intents["fleet"]
    def crossed(question: str) -> str | None:
        filters, _, rest = asked_filters(question, value_columns(rule, value_names(rule)), row_nouns(rule), time_words(rule))
        return crossed_filters(rest, rule, filters)
    assert crossed("가동 중인 HSMS 설비") == "BOTH" and crossed("연결은 됐는데 대기 중인 장비") == "BOTH"
    assert crossed("PLC는 몇 대, 멈춘 건 몇 대야") == "EACH" and crossed("연결 끊긴 설비랑 정비 중인 설비") == "EACH"
    assert crossed("가동 중이거나 대기 중인 설비") is None


def test_a_total_asked_with_its_condition_is_not_counted_apart() -> None:
    rule = TC.intents["fleet"]
    for question in ("연결 끊긴 설비 몇 대야", "소켓을 사용하는 설비 몇 대야"):
        filters, _, rest = asked_filters(question, value_columns(rule, value_names(rule)), row_nouns(rule), time_words(rule))
        assert filters and counted_apart(rest, rule, ["totalCount"], filters) == []


def test_a_line_that_is_not_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "MAIN_LINE의 전체 설비 수 알려 줘"
    text, _ = ask(monkeypatch, question, {FLEET: reply(FLEET, "MAIN_LINE")}, row(question, "fleet", "MAIN_LINE"))
    assert "MAIN_LINE에 등록된 설비가 없습니다(0대)" in text


def target(key: int, eqp: str, status: str) -> dict:
    return {"deployKey": key, "target": {"eqpId": eqp, "status": status}}


DEPLOYED = [deploy(2, "2026-12-13T03:00:00Z", total=2) | {"deployStatus": "FAILED"}, target(2, "E-1", "FAILED"), target(2, "E-2", "COMPLETED"),
            deploy(1, "2026-12-13T02:00:00Z"), target(1, "E-3", "COMPLETED")]


@pytest.mark.parametrize(("question", "shown", "hidden"), [
    ("어제 실패한 배포의 대상 설비별 결과", ("배포-2", "E-1", "E-2", "배포 상태 실패인 배포 1건"), ("E-3", "배포-1", "값은 없습니다")),
    ("어제 배포에 실패한 설비 있어?", ("E-1", "배포-2", "설비별 결과 실패인 대상 설비 1건"), ("E-2", "E-3", "값은 없습니다")),
    ("어제 실패한 배포에서 완료된 설비", ("E-2", "배포-2"), ("E-1", "E-3")),
    ("어제 진행 중인 배포 있어?", ("없습니다(0건",), ("배포-1", "배포-2")),
])
def test_deploys_and_their_equipment(monkeypatch: pytest.MonkeyPatch, question: str, shown: tuple, hidden: tuple) -> None:
    text, _ = ask(monkeypatch, question, {DEPLOYS: reply(DEPLOYS, "ALL", *DEPLOYED)}, row(question, "deployHistory", "ALL", times=("T1",)))
    assert all(part in text for part in shown) and not any(part in text for part in hidden), text


@pytest.mark.parametrize("total", [1, 9])
def test_errors_are_not_denied_when_the_targets_were_cut(monkeypatch: pytest.MonkeyPatch, total: int) -> None:
    question = "어제 완료된 배포의 배포 오류 내용 알려 줘"
    rows = deploy(1, "2026-12-13T02:00:00Z", total=total), target(1, "E-3", "COMPLETED")
    text, _ = ask(monkeypatch, question, {DEPLOYS: reply(DEPLOYS, "ALL", *rows)}, row(question, "deployHistory", "ALL", times=("T1",)))
    assert "배포-1" in text and ("배포 오류 값은 없습니다" in text) == (total == 1), text


# 이름표

def test_the_condition_does_not_name_the_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "오늘 게이트웨이 로그에서 디버그 빼고 로그 수준 보여 줘"
    rows = [{"occurredAt": f"2026-12-14T01:0{index}:00Z", "service": "tc-gateway", "level": level, "message": f"기록{index}"} for index, level in enumerate(("DEBUG", "INFO"))]
    text, _ = ask(monkeypatch, question, {LOGS: reply(LOGS, "tc-gateway", *rows)}, row(question, "serverLogs", "tc-gateway", times=("T1",)))
    assert "로그 수준 디버그를 제외한 서버 로그 1건" in text and "제외한 로그 수준" not in text


def test_a_name_belongs_to_the_part_that_said_it(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "ETCH-21 현재 LOT ID, 설비 파라미터 GAS_FLOW 값 알려 줘"
    answers = {"tc.eqp.getOperationalSnapshot": reply("tc.eqp.getOperationalSnapshot", "ETCH-21", {"runtimeState": {"lotId": "LOT34337"}}),
               PARAMETERS: reply(PARAMETERS, "ETCH-21", {"paramName": "SOAK_TIME", "paramValue": "3", "currentlyApplied": True})}
    text, _ = ask(monkeypatch, question, answers, row(question, "operational", "ETCH-21"), row("설비 파라미터 GAS_FLOW 값 알려 줘", "parameters", "ETCH-21"))
    assert text.count("GAS_FLOW") >= 1 and not re.search(r"LOT[^\n]*GAS_FLOW는 없습니다", text), text


# 조건절이 부르는 조회

@pytest.mark.parametrize(("question", "output", "value"), [
    ("어제 등록한 배포가 아직 대기 중이면 취소해 주세요.", ("deployHistory", "deployStatus"), "READY"),
    ("배포가 완료되면 알려 주세요", ("deployHistory", "deployStatus"), "COMPLETED"),
    ("마지막 배포가 진행 중이면 멈춰 주세요", ("deployHistory", "deployStatus"), "RUNNING"),
    ("설비별 결과가 실패이면 되돌려 주세요", ("deployHistory", "deployTargetStatus"), "FAILED"),
    ("모델 상태가 개발이면 운영으로 올려 주세요", ("registration", "modelStatus"), "DEVELOP"),
    ("요청 결과가 오류이면 다시 보내 주세요", ("traceSearch", "tracedStatus"), "ERROR"),
    ("제어 모드가 리모트이면 로컬로 바꿔 주세요", ("operational", "controlState"), "REMOTE"),
    ("통신 방식이 PLC이면 HSMS로 바꿔 주세요", ("registration", "commInterface"), "PLC"),
    ("조치가 JAR 다시 불러오기이면 실행해 주세요", ("repairTasks", "repairAction"), "JAR_RELOAD"),
    ("연결됨으로 확인되면 메시지를 보내 주세요", ("connection", "connectionState"), "ONLINE"),
    ("연결이 끊겨 있으면 다시 연결해 주세요", ("connection", "connectionState"), "OFFLINE"),
    # 어느 조회의 값인지 정해지지 않는다
    ("ETCH-01이 사용 중지이면 다시 사용으로 바꿔 주세요", None, None),
    ("처리 결과가 정상이면 다음 단계로 넘겨 주세요", None, None),
    ("설비가 정비 중이면 메일로 알려 주세요", None, None),
    ("설비가 정지 상태이면 가동시켜 주세요", None, None),
    ("작업이 완료되면 저에게 메일 주세요", None, None),
    ("승인이 완료되면 진행해 주세요", None, None),
    ("정상이면 넘어가 주세요", None, None),
    ("오류가 나면 문자로 알려 주세요", None, None),
    ("로그 수준이 디버그이면 정보로 낮춰 주세요", None, None),
    ("복구 작업이 남아 있으면 모두 처리해 주세요", None, None),
    ("ETCX-702가 격리 상태이면 해제해 주세요", None, None),
    ("포트가 비어 있으면 캐리어를 올려 주세요", None, None),
    ("LOT이 종료이면 다음 LOT을 시작해 주세요", None, None),
])
def test_a_condition_names_a_read_only_when_its_owner_is_known(question: str, output: tuple | None, value: str | None) -> None:
    terms = [item.payload for item in analyze_text(question, TC, SEOUL, REFERENCE).of_type(MentionType.CONDITION) if isinstance(item.payload, ConditionTerm)]
    assert [(term.output, term.value) for term in terms] == [(output, value)]


def test_communications_said_by_the_equipment(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "어제 PACK-1이 보낸 메시지만 보여 줘"
    rows = [{"messageName": name, "occurredAt": f"2026-12-13T01:0{index}:00Z", "direction": way} for index, (name, way) in enumerate((("S2F41", "SEND"), ("S6F11", "RECV")))]
    text, _ = ask(monkeypatch, question, {COMM: reply(COMM, "PACK-1", *rows)}, row(question, "communications", "PACK-1", times=("T1",)))
    assert "S6F11" in text and "S2F41" not in text and "1건(전체 2건)" in text
