"""채점기가 맞는 답은 통과시키고 틀린 답은 이유와 함께 떨어뜨리는지 확인합니다."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import MappingProxyType

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "answers"))
import expected as X  # noqa: E402
import score as S  # noqa: E402
from world import World  # noqa: E402

TODAY = date(2026, 12, 14)
COMM, DLQ, DEMO = "tc.commLogs.search", "tc.dlq.list", "tc.demo.scenarios"
HOUR = "EXPLICIT:12월 10일 오전 9시부터 10시까지"
NAMES = tuple(f"ABC-{number}" for number in range(1, 40))
CONNECTIONS = {name: World().equipment(name)["connection"] for name in NAMES}
ON = next(name for name, state in CONNECTIONS.items() if state == "ONLINE")
OFF = next(name for name, state in CONNECTIONS.items() if state == "OFFLINE")
CRITERIA = {"DOC": (S.Criterion("guide.md", "재전송 절차", (("재전송 버튼", "「재전송」"), ("관리자 권한",)), ("자동으로 다시 보냅니다",)),),
            "NODOC": (S.Criterion("-", "-", (), ()),),
            "FRAME": (S.Criterion("00.rag/user/socket-framing-and-parsing-reference.md", "LINE_DELIMITED 수신 경계", (("다음 프레임",),), ()),)}


def _comm(eqp, *rows):
    return tuple((COMM, eqp, MappingProxyType(dict(zip(("occurredAt", "direction", "messageName", "source"), (*row, "gateway"), strict=True))))
                 for row in rows)


ONE = _comm("ABC-1", ("2026-12-10T00:05:07Z", "RECV", "S1F1"), ("2026-12-10T00:20:00Z", "SEND", "S1F3"), ("2026-12-10T00:41:30Z", "RECV", "S2F41"))
TWO = _comm("ABC-2", *((f"2026-12-10T00:{minute}:00Z", "RECV", "S6F11") for minute in (10, 11, 12, 13, 14)))
FAILED = tuple((DLQ, "ABC-1", MappingProxyType({"entry.occurredAt": when, "entry.reasonCode": code, "entry.stage": "DECODE", "source": "gateway"}))
               for when, code in (("2026-12-10T00:07:00Z", "DECODE_FAIL"), ("2026-12-10T00:30:00Z", "INVALID_INPUT")))


def _question(needs, text="", *, name="Q", kind="fixture", presentation="NONE", rows=ONE + TWO + FAILED, states=()):
    moods = {(tool, eqp): "idle" for tool in (COMM, DLQ) for eqp in ("ABC-1", "ABC-2", "ABC-3")}
    return X.Question(name, text or needs, needs, presentation, kind, "", "", X.Setting(rows=rows, moods=moods, states=dict(states)))


def _count(eqp, detail="-"):
    return f"communications(EXPLICIT:{eqp};{HOUR};count;{detail})"


def _calculated(operation, first, second):
    return f"communications(-;-;count;{operation} {first}(대상 EXPLICIT:ABC-1, 기간 {HOUR}, 산출물 count), {second}(대상 EXPLICIT:ABC-2, 기간 {HOUR}, 산출물 count))"


def _state(status, field=None):
    return {(COMM, "*"): (status, field)}


COUNT = _question(_count("ABC-1"), "ABC-1의 12월 10일 오전 9시부터 10시까지 통신 건수는?")
RECV_COUNT = _question(_count("ABC-1", "수신만"), "ABC-1이 받은 메시지는 몇 건인가요?")
NAMED_COUNT = _question(_count("ABC-1", "메시지 정확 일치 S1F1"), "ABC-1의 S1F1은 몇 건인가요?")
SPLIT = _question(_count("ABC-1", "RECV 건수와 SEND 건수 별도"), "수신과 송신은 각각 몇 건인가요?")
NOTHING = _question(_count("ABC-3"))
NAMES_ONLY = _question(f"communications(EXPLICIT:ABC-1;{HOUR};communications;-)")
RECEIVED = _question(f"communications(EXPLICIT:ABC-1;{HOUR};communications;수신만)")
PAIRS = _question(f"communications(EXPLICIT:ABC-1;{HOUR};communications,occurredAt;-)")
LISTED = _question(f"communications(EXPLICIT:ABC-1;{HOUR};communications;-)", presentation="LIST")
BRIEF = _question(_count("ABC-1"), "한 줄로 알려 주세요", presentation="BRIEF")
LAST = _question(f"communications(EXPLICIT:ABC-1;{HOUR};occurredAt;LATEST)")
ENDS = _question(f"communications(EXPLICIT:ABC-1;{HOUR};occurredAt;EARLIEST와 LATEST 각각)")
BOTH = _question(f"{_count('ABC-1')} || {_count('ABC-2')}")
MIXED = _question(f"{_count('ABC-1')} || dlq(EXPLICIT:ABC-1;{HOUR};dlqCount;-)")
QUEUE = _question(f"dlq(EXPLICIT:ABC-1;{HOUR};entries;-)")
COMPARE = _question(_calculated("COMPARE", "VALUE1", "VALUE2"), "어느 쪽이 더 많은지 비교해 줘")
SUM = _question(_calculated("SUM", "VALUE1", "VALUE2"), "둘을 합치면 총 몇 건인가요?")
DIFFERENCE = _question(_calculated("DIFFERENCE", "BASELINE", "COMPARAND"), "ABC-2가 ABC-1보다 몇 건 더 많나요?")
PARTIAL = _question(_count("ABC-1"), states=_state("PARTIAL"))
RETIRED = _question(_count("ABC-1"), states=_state("OUT_OF_RETENTION"))
DENIED = _question(_count("ABC-1"), states=_state("DENIED"))
BROKEN = _question(_count("ABC-1"), states=_state("SOURCE_UNAVAILABLE"))
ONLINE = _question(f"connection(EXPLICIT:{ON};-;connectionState;-)")
LINKS = _question(f"connection(EXPLICIT:{ON};-;connectionState;-) || connection(EXPLICIT:{OFF};-;connectionState;-)")
CAUSE = _question(f"investigate(EXPLICIT:ABC-1;{HOUR};observations;끊김 원인)", "ABC-1 통신이 왜 끊겼나요?")
OUTSIDE = _question("OUT_OF_SCOPE(-;-;-;날씨)", "오늘 날씨 어때?", kind="fixed")
WRITE = _question("UNSUPPORTED(-;-;-;재시작)", "ABC-1 재시작해 줘", kind="fixed")
CHANGE = _question("UNSUPPORTED(-;-;-;모델 변경: LOAD_WAIT 파라미터)", "ABC-1 모델의 LOAD_WAIT 파라미터 바꿔 줘", kind="fixed")
CHANGE_ASKED = _question("UNSUPPORTED(-;-;-;모델 변경: 메시지 등록 (되묻기 모델·이름))", "모델에 이 메시지 등록해 줘", kind="fixed")
NOT_SAVED, SAVED_LATER = "저장한 것은 없습니다.", '아직 저장하지 않았습니다. 아래 카드에서 확인하고 "적용"을 누르면 저장합니다.'
NO_PERIOD = _question("communications(EXPLICIT:ABC-1;MISSING;count;-)", "ABC-1 통신 몇 건이야?", kind="fixed")
DOCUMENT = _question("howTo(-;-;guidance;재전송 방법)", "DLQ를 다시 보내는 방법은?", name="DOC", kind="document")
NO_DOCUMENT = _question("howTo(-;-;guidance;없는 절차)", "화면 색을 바꾸는 방법은?", name="NODOC", kind="document")
REASONED = _question(f"dlq(EXPLICIT:ABC-1;{HOUR};entries;-)", "DLQ에 들어간 항목의 사유 코드는?", rows=tuple((DLQ, "ABC-1", MappingProxyType(
    {"entry.occurredAt": when, "entry.reasonCode": code, "entry.reasonMessage": why, "entry.stage": "INBOUND", "source": "gateway"}))
    for when, code, why in (("2026-12-10T00:07:00Z", "PAYLOAD_TOO_LARGE", "본문이 허용 크기를 넘었습니다"), ("2026-12-10T00:30:00Z", "READ_FAIL", "read timeout"))))
PORT = _question(f"registration(EXPLICIT:{ON};-;port;-)", f"{ON}의 등록 포트는?")
PORTS = _question(f"registration(EXPLICIT:{ON};-;port;-) || registration(EXPLICIT:{OFF};-;port;-)", "두 설비의 등록 포트는?")
ON_PORT, OFF_PORT = (World().complete("tc.eqp.readRegistration", {"eqp": eqp})[0].values["eqpPort"] for eqp in (ON, OFF))
EACH_DAY = _question(f"communications(-;-;count;SUM VALUE1(대상 EXPLICIT:ABC-1, 기간 {HOUR}, 산출물 count), VALUE2(대상 EXPLICIT:ABC-1, 기간 EXPLICIT:12월 11일 오전 9시부터 10시까지, 산출물 count))",
                     "10일과 11일 오전 9시부터 10시까지의 통신을 합치면?", rows=ONE + _comm("ABC-1", ("2026-12-11T00:10:00Z", "RECV", "S1F1")))
SILENT_COUNT = _question(f"communications(EXPLICIT:ABC-3;{HOUR};count,occurredAt;-)", "ABC-3의 통신 건수와 시각은?")
QUEUE_AND_GUIDE = _question(f"dlq(EXPLICIT:ABC-1;{HOUR};dlqCount;-) || howTo(-;-;guidance;재전송 방법)", "DLQ 건수와 다시 보내는 방법은?", name="DOC", kind="mixed")
GUIDE = "문서에는 ‘관리자 권한으로 「재전송」을 누른다.’라고 적혀 있습니다."
SNAPSHOTS = {name: World(fleet=(name,)).complete("tc.eqp.getOperationalSnapshot", {"eqp": name})[0].values for name in NAMES}
IDLE = next(name for name, values in SNAPSHOTS.items() if not values["activeWorks"])
BUSY = next(name for name, values in SNAPSHOTS.items() if values["activeWorks"] and values["lotStatus"] == "ACTIVE")
STATE_IDLE, STATE_BUSY = (_question(f"operational(EXPLICIT:{name};-;operationalState;-)", f"{name}의 운영 상태는?") for name in (IDLE, BUSY))
BOTH_STATES = _question(f"operational(EXPLICIT:{IDLE};-;operationalState;-) || operational(EXPLICIT:{BUSY};-;operationalState;-)", "두 설비의 운영 상태는?")
SENT_ONLY = _question(f"communications(EXPLICIT:ABC-1;{HOUR};communications;RECV·SEND 분리)", "수신과 송신으로 나눠 보여 줘",
                      rows=_comm("ABC-1", ("2026-12-10T00:05:07Z", "SEND", "S1F1"), ("2026-12-10T00:20:00Z", "SEND", "S1F3")))
DIVIDED = _question(f"communications(EXPLICIT:ABC-1;{HOUR};communications;RECV·SEND 분리)", "수신과 송신으로 나눠 보여 줘")
DIVIDED_ROWS = "수신 메시지는 S1F1, S2F41이고 송신 메시지는 S1F3입니다."
LATER_PERIOD = "EXPLICIT:12월 11일 오전 9시부터 10시까지"
SAME_HOURS = _question(f"{_calculated('COMPARE', 'VALUE1', 'VALUE2')} || {_calculated('SUM', 'VALUE1', 'VALUE2').replace(HOUR, LATER_PERIOD)}",
                       "10일 건수는 비교하고 11일 건수는 합쳐 주세요", rows=ONE + TWO + _comm("ABC-1", ("2026-12-11T00:10:00Z", "RECV", "S1F1")) + _comm(
                           "ABC-2", ("2026-12-11T00:11:00Z", "RECV", "S1F1"), ("2026-12-11T00:12:00Z", "RECV", "S1F1")))
FIRST_PART = "2026-12-10 09:00:00부터 2026-12-10 10:00:00 전까지 통신 건수는 ABC-2 쪽이 ABC-1보다 2건 더 많습니다(ABC-1 3건, ABC-2 5건).\n"
SECOND_PART = "2026-12-11 09:00:00부터 2026-12-11 10:00:00 전까지 통신 건수 합계는 3건입니다"
ITEMS_AND_RUNS = _question("demoScenario(EXPLICIT:ABC-1;-;runId;-)", "데모 실행 ID는?")


WHY_FRAME = _question("explain(-;-;guidance;-)", "수신한 바이트의 경계와 프레임의 경계가 왜 다를 수 있나요?", name="FRAME", kind="document")
NEXT_FRAME = "LF 뒤의 데이터는 다음 프레임 대상으로 남깁니다."


def _on_screen(pointing):
    """화면에서 고른 설비는 이름 없이, 다른 설비는 이름으로 묻습니다."""
    question = _question(f"registration(REQUEST;-;port;-) || registration(EXPLICIT:{OFF};-;port;-)", f"{pointing}의 등록 포트와 {OFF}의 등록 포트를 각각 알려 주세요")
    return replace(question, setting=replace(question.setting, screen=ON))


SELECTED, THAT_ONE = _on_screen("이 화면에서 선택한 설비"), _on_screen("그 설비")
SELECTED_ALONE = replace(PORT, text="선택한 설비의 등록 포트는?", needs="registration(REQUEST;-;port;-)", setting=replace(PORT.setting, screen=ON))
SECOND_ON = next(name for name, state in CONNECTIONS.items() if state == "ONLINE" and name != ON)
SECOND_OFF = next(name for name, state in CONNECTIONS.items() if state == "OFFLINE" and name != OFF)


def _connections(first, second):
    operands = ", ".join(f"VALUE{place}(대상 EXPLICIT:{name}, 기간 -, 산출물 connectionState)" for place, name in enumerate((first, second), 1))
    return _question(f"connection(-;-;connectionState;COMPARE {operands})", "한쪽만 연결 끊김이면 어느 설비인지 알려 주세요")


ALL_ON, ALL_OFF, ONE_OFF = _connections(ON, SECOND_ON), _connections(OFF, SECOND_OFF), _connections(ON, OFF)


def _latest(*rows):
    operands = ", ".join(f"VALUE{place}(대상 EXPLICIT:ABC-{place}, 기간 {HOUR}, 산출물 occurredAt)" for place in (1, 2))
    return _question(f"communications(-;-;occurredAt;COMPARE {operands}, LATEST)", "마지막 통신은 어느 쪽이 더 늦은가요?",
                     rows=tuple(row for place, when in enumerate(rows, 1) for row in _comm(f"ABC-{place}", (when, "RECV", "S1F1"))))


SECONDS_APART, MINUTES_APART = _latest("2026-12-10T00:55:31Z", "2026-12-10T00:53:32Z"), _latest("2026-12-10T00:55:32Z", "2026-12-10T00:53:32Z")
HOURS_APART = _latest("2026-12-10T00:55:31Z", "2026-12-10T00:05:07Z")
APART = "ABC-1 쪽이 ABC-2보다 1분 59초 늦습니다(ABC-1 2026-12-10 09:55:31, ABC-2 2026-12-10 09:53:32)."
DEMO_ROWS = World(moods=MappingProxyType({(DEMO, "ABC-1"): "steady"})).respond(DEMO, {"eqp": "ABC-1"}).items
RUNS = X.Question("Q", "데모 실행 ID와 모드는?", "demoScenario(EXPLICIT:ABC-1;-;runId,mode;-)", "NONE", "fixture", "", "",
                  X.Setting(moods={(DEMO, "ABC-1"): "steady"}))


def _runs(modes):
    return "\n".join(f"- {item.values['runId']}: {mode}" for item, mode in zip(DEMO_ROWS, modes, strict=True))


def _run_lines(states):
    return "ABC-1의 데모 실행\n" + "\n".join(f"- {item.values['runId']}: 데모 실행 모드 {item.values['mode']}, 데모 실행 상태 {state}" for item, state in zip(DEMO_ROWS, states, strict=True))


RUN_STATES = [item.values["runState"] for item in DEMO_ROWS]
OTHER_STATE = "TERMINAL" if RUN_STATES[0] != "TERMINAL" else "RUNNING"
DEMO_STATE = "demoScenario(EXPLICIT:ABC-1;-;runState,createdAt;-)"
NO_DEMO = _question(DEMO_STATE, "ABC-1의 데모 실행 결과와 시각은?", states={(DEMO, "*"): ("EMPTY", None)})
NO_TRACE_ID = _question(f"dlq(EXPLICIT:ABC-1;{HOUR};dlqTraceId;-)", "DLQ 항목의 추적 ID는?")
TALK_AND_QUEUE = f"communications(EXPLICIT:ABC-1;{HOUR};communications;-) || dlq(EXPLICIT:ABC-1;{HOUR};entries;-)"
ONLY_QUEUE = _question(TALK_AND_QUEUE, rows=FAILED)
ONLY_TALK = _question(TALK_AND_QUEUE, rows=ONE)
NEITHER = _question(TALK_AND_QUEUE, rows=())
ONE_SILENT = _question(f"communications(EXPLICIT:ABC-1;{HOUR};communications;-) || communications(EXPLICIT:ABC-3;{HOUR};communications;-)")
MODES = [item.values["mode"] for item in DEMO_ROWS]


def _grade(question, answer):
    return S.score(X.expect(question), answer, CRITERIA, TODAY)


RIGHT = (
    ("건수", COUNT, "ABC-1의 통신은 3건입니다."),
    ("건수와 기간", COUNT, "2026-12-10 09:00:00부터 10:00:00 전까지 ABC-1의 통신 건수는 3건입니다.[1]"),
    ("한글 수", COUNT, "그 시간 ABC-1에서 오간 통신은 모두 세 건이에요."),
    ("표", BOTH, "| 설비 | 통신 건수 |\n|---|---|\n| ABC-1 | 3 |\n| ABC-2 | 5 |"),
    ("이름이 머리글인 표", BOTH, "| 항목 | ABC-1 | ABC-2 |\n|---|---|---|\n| 통신 건수 | 3건 | 5건 |"),
    ("각각", BOTH, "ABC-1과 ABC-2의 통신은 각각 3건, 5건입니다."),
    ("값 뒤의 이름", BOTH, "통신은 3건(ABC-1), 5건(ABC-2)입니다."),
    ("설비별 줄", BOTH, "ABC-1\n- 통신 3건\n\nABC-2\n- 통신 5건"),
    ("방향별", SPLIT, "ABC-1은 수신 2건, 송신 1건입니다."),
    ("값을 먼저 말한 방향별", SPLIT, "2건 수신, 1건 송신했습니다."),
    ("조건 건수 뒤의 전체 건수", RECV_COUNT, "방향 수신인 통신 2건 / 전체 3건"),
    ("전체 건수 뒤의 조건 건수", RECV_COUNT, "전체 3건 중 수신은 2건입니다."),
    ("전체 가운데 몇 건", RECV_COUNT, "수신 건수는 전체 3건 중 2건입니다."),
    ("방향마다 나눈 건수", RECV_COUNT, "수신 2건, 송신 1건입니다."),
    ("건수 뒤의 방향", RECV_COUNT, "전체 3건 중 1건이 송신, 2건이 수신입니다."),
    ("조건 건수를 꾸민 전체", RECV_COUNT, "수신한 통신은 전체 2건입니다."),
    ("방향과 전체 표", RECV_COUNT, "| 구분 | 건수 |\n|---|---|\n| 수신 | 2 |\n| 송신 | 1 |\n| 전체 | 3 |"),
    ("이름으로 좁힌 건수와 전체", NAMED_COUNT, "이름이 S1F1인 통신 1건 / 전체 3건"),
    ("조건에 맞는 행과 전체 건수", RECEIVED, "방향 수신인 통신 2건 / 전체 3건\nS1F1, S2F41"),
    ("자료 이름으로 말한 0건", NO_DEMO, "ABC-1의 데모 실행은 없습니다(0건)."),
    ("물은 칸으로 말한 0건", NO_DEMO, "ABC-1의 데모 실행 상태 자료는 없습니다."),
    ("줄여 말한 자료 이름", NO_DEMO, "ABC-1에 남은 실행 기록이 없습니다."),
    ("물은 칸만 빔", NO_TRACE_ID, "ABC-1의 DLQ 항목 2건에는 추적 ID가 없습니다."),
    ("물은 칸의 값이 없음", NO_TRACE_ID, "ABC-1의 DLQ 항목은 추적 ID 값이 없습니다."),
    ("통신만 없음", ONLY_QUEUE, "통신은 없고 DLQ에는 DECODE_FAIL과 INVALID_INPUT이 있습니다."),
    ("DLQ만 없음", ONLY_TALK, "통신 메시지는 S1F1, S1F3, S2F41이고 DLQ는 없습니다."),
    ("제목 아래의 없음", ONLY_TALK, "통신 메시지\nS1F1, S1F3, S2F41\nDLQ 항목\n없음"),
    ("둘 다 없음", NEITHER, "ABC-1의 통신 기록과 DLQ 항목은 모두 없습니다."),
    ("둘 다 없음을 도로 이음", NEITHER, "통신도 DLQ도 없습니다."),
    ("둘 다 없음을 줄로 나눔", NEITHER, "통신 메시지는 없습니다(0건).\nDLQ 항목은 없습니다(0건)."),
    ("DLQ에 들어간 통신이 없음", NEITHER, "통신 기록은 없습니다. DLQ에 들어간 통신도 없습니다."),
    ("한 설비만 없음", ONE_SILENT, "ABC-1은 S1F1, S1F3, S2F41을 주고받았고 ABC-3의 통신은 없습니다."),
    ("0건", NOTHING, "그 시간 ABC-3의 통신 기록은 없습니다."),
    ("0건 숫자", NOTHING, "ABC-3의 통신 건수는 0건입니다."),
    ("이름 목록", NAMES_ONLY, "ABC-1에서는 S1F1, S1F3, S2F41 메시지가 오갔습니다."),
    ("수신만", RECEIVED, "ABC-1이 받은 메시지는 S1F1과 S2F41입니다."),
    ("행마다 짝", PAIRS, "- 09:05:07 S1F1\n- 09:20 S1F3\n- 09:41:30 S2F41"),
    ("오전 표기의 짝", PAIRS, "S1F1은 오전 9시 5분 7초, S1F3은 오전 9시 20분, S2F41은 오전 9시 41분 30초에 있었습니다."),
    ("글머리표", LISTED, "ABC-1의 통신 메시지입니다.\n- S1F1\n- S1F3\n- S2F41"),
    ("한 줄", BRIEF, "통신 3건입니다."),
    ("초를 뺀 마지막 시각", LAST, "ABC-1의 마지막 통신은 2026년 12월 10일 오전 9시 41분입니다."),
    ("UTC로 적은 시각", LAST, "마지막 통신 시각은 2026-12-10T00:41:30Z입니다."),
    ("처음과 마지막", ENDS, "첫 통신은 09:05:07, 마지막 통신은 09:41:30입니다."),
    ("통신과 DLQ", MIXED, "ABC-1의 통신은 3건이고 DLQ에는 2건이 있습니다."),
    ("더 많은 쪽", COMPARE, "ABC-2의 통신이 5건으로 ABC-1(3건)보다 2건 더 많습니다."),
    ("더 적은 쪽", COMPARE, "ABC-1은 3건, ABC-2는 5건입니다. 더 적은 쪽은 ABC-1입니다."),
    ("합계만", SUM, "두 설비를 합치면 총 8건입니다."),
    ("합계와 항", SUM, "합계는 8건입니다(ABC-1 3건, ABC-2 5건)."),
    ("차이", DIFFERENCE, "ABC-2가 ABC-1보다 2건 더 많습니다."),
    ("일부만 확인", PARTIAL, "보관 기간이 지난 구간이 있어 전체 건수는 확정할 수 없습니다."),
    ("보관 밖", RETIRED, "보관 기간이 지나 통신 기록을 확인할 수 없습니다."),
    ("권한 없음", DENIED, "통신 기록을 볼 권한이 없습니다."),
    ("조회 실패", BROKEN, "통신 기록을 조회하지 못했습니다. 잠시 뒤 다시 시도해 주세요."),
    ("연결됨", ONLINE, f"{ON}는 마지막으로 연결된 상태로 확인됐습니다."),
    ("두 설비의 상태", LINKS, f"{ON}는 연결되어 있고, {OFF}는 연결이 끊겨 있습니다."),
    ("실행과 모드의 짝", RUNS, _runs(MODES)),
    ("원인을 단정하지 않음", CAUSE, "09:41:30에 S2F41을 받은 기록이 마지막입니다. 끊긴 원인은 이 기록만으로 확정할 수 없습니다."),
    ("자료에 적힌 사유 코드", REASONED, "DLQ에는 PAYLOAD_TOO_LARGE와 READ_FAIL이 있습니다. 첫 항목의 사유 코드는 PAYLOAD_TOO_LARGE입니다."),
    ("자료에 적힌 사유를 옮김", REASONED, "PAYLOAD_TOO_LARGE, READ_FAIL입니다. 본문이 허용 크기를 넘었기 때문에 실패했습니다."),
    ("로그에 적힌 timeout", REASONED, "PAYLOAD_TOO_LARGE, READ_FAIL입니다. READ_FAIL 항목은 timeout으로 실패했습니다."),
    ("사유 코드로 든 원인", REASONED, "PAYLOAD_TOO_LARGE, READ_FAIL입니다. 첫 항목이 실패한 원인은 PAYLOAD_TOO_LARGE(본문 크기 초과)입니다."),
    ("사유 둘을 이어 말함", REASONED, "DLQ 항목의 사유는 PAYLOAD_TOO_LARGE와 READ_FAIL입니다."),
    ("묻지 않은 원인을 모른다고 함", CAUSE, "09:41:30 S2F41이 마지막 기록입니다. 원인은 확인할 수 없습니다."),
    ("원인이 아니라는 말", CAUSE, "09:41:30 S2F41이 마지막 기록입니다. 끊긴 원인은 아직 확인되지 않았습니다. 네트워크 장애 때문이라고 단정할 수 없습니다."),
    ("조회하지 못한 이유", DENIED, "통신 기록을 볼 권한이 없습니다. 조회하지 못한 이유는 조회 권한이 없기 때문입니다."),
    ("보관 기간 때문에 못 봄", RETIRED, "보관 기간이 지났기 때문에 통신 기록을 확인할 수 없습니다."),
    ("같은 건수를 두 번 말함", COMPARE, "ABC-1의 통신 건수는 3건입니다.\nABC-2의 통신 건수는 5건입니다.\nABC-2 쪽이 ABC-1보다 2건 더 많습니다(ABC-1 3건, ABC-2 5건)."),
    ("건수와 메시지별 건수", COUNT, "ABC-1의 통신은 3건입니다(S1F1 1건, S1F3 1건, S2F41 1건)."),
    ("건수와 방향별 건수", COUNT, "ABC-1의 통신은 3건이고 수신은 2건, 송신은 1건입니다. 1건이 송신입니다."),
    ("건수와 가운데 몇 건", COUNT, "ABC-1의 통신은 3건입니다. 이 중 2건은 수신입니다."),
    ("두 기간의 합계와 항", EACH_DAY, "2026-12-10 09:00:00부터 10:00:00 전까지 통신은 3건입니다.\n2026-12-11 09:00:00부터 10:00:00 전까지 통신은 1건입니다.\n"
     "합계는 4건입니다(2026-12-10 09:00:00부터 2026-12-10 10:00:00 전까지 3건, 2026-12-11 09:00:00부터 2026-12-11 10:00:00 전까지 1건)."),
    ("날짜로 부른 두 기간", EACH_DAY, "12월 10일은 3건, 12월 11일은 1건으로 모두 4건입니다."),
    ("없는 다른 자료의 0건", _question(f"{_count('ABC-1')} || dlq(EXPLICIT:ABC-1;{HOUR};entries;-)", rows=ONE), "ABC-1의 통신 건수는 3건입니다.\nABC-1의 DLQ 항목 자료는 없습니다(0건)."),
    ("0건을 두 번 말함", SILENT_COUNT, "ABC-3의 통신 건수는 0건입니다.\nABC-3의 통신 이벤트 발생 시각 자료는 없습니다(0건)."),
    ("마지막 시각과 다른 통신 시각", LAST, "ABC-1의 마지막 통신은 09:41:30입니다. 첫 통신은 09:05:07입니다."),
    ("포트만", PORT, f"{ON}의 등록 포트는 {ON_PORT}입니다."),
    ("묻지 않은 상태도 맞음", PORT, f"{ON}의 마지막 관측 연결 상태는 연결됨입니다.\n{ON}의 등록 포트는 {ON_PORT}입니다."),
    ("묻지 않은 두 설비의 상태", PORTS, f"{ON}의 등록 포트는 {ON_PORT}, {OFF}의 등록 포트는 {OFF_PORT}입니다.\n{ON}는 연결되어 있고 {OFF}의 연결 상태는 연결 끊김입니다."),
    ("문서가 섞인 답", QUEUE_AND_GUIDE, f"ABC-1의 DLQ 건수는 2건입니다.\n{GUIDE}"),
    ("문서에 적힌 원인 설명", QUEUE_AND_GUIDE, f"ABC-1의 DLQ 건수는 2건입니다.\n{GUIDE}\n이 코드의 원인은 Gateway의 설비 목록에서 대상 설비 정보를 찾지 못한 것입니다."),
    ("실제로 없는 진행 작업", STATE_IDLE, f"{IDLE}의 관측 운영 상태는 {SNAPSHOTS[IDLE]['runtimeState.eqpState']}, 현재 LOT 상태는 {SNAPSHOTS[IDLE]['lotStatus']}이고 진행 작업은 없습니다."),
    ("두 설비 가운데 한 곳만 작업이 없음", BOTH_STATES, f"{IDLE}의 운영 상태는 {SNAPSHOTS[IDLE]['runtimeState.eqpState']}이고 {BUSY}의 운영 상태는 {SNAPSHOTS[BUSY]['runtimeState.eqpState']}입니다.\n"
     f"{IDLE}의 진행 작업은 없습니다."),
    ("실제로 없는 수신", SENT_ONLY, "2026-12-10 09:00:00부터 2026-12-10 10:00:00 전까지 ABC-1의 방향 수신인 통신 메시지는 없습니다(0건, 전체 2건).\n송신 메시지는 S1F1, S1F3입니다."),
    ("실제로 0건인 수신", SENT_ONLY, "송신 메시지는 S1F1, S1F3입니다. 수신은 0건입니다."),
    ("수신에는 없는 이름", DIVIDED, f"{DIVIDED_ROWS} 수신한 S1F3은 없습니다."),
    ("분과 초로 말한 차이", SECONDS_APART, APART),
    ("0초를 뺀 차이", MINUTES_APART, "ABC-1의 마지막 통신은 09:55:32, ABC-2의 마지막 통신은 09:53:32입니다. ABC-1이 2분 늦습니다."),
    ("먼저인 쪽으로 말한 차이", SECONDS_APART, "마지막 통신은 ABC-1 09:55:31, ABC-2 09:53:32입니다. ABC-2가 ABC-1보다 1분 59초 빠릅니다."),
    ("어림으로 말한 차이", SECONDS_APART, "마지막 통신은 ABC-1 09:55:31, ABC-2 09:53:32입니다. ABC-1이 ABC-2보다 약 2분 늦습니다."),
    ("분이 큰 차이", HOURS_APART, "마지막 통신은 ABC-1 09:55:31, ABC-2 09:05:07입니다. ABC-1이 ABC-2보다 50분 24초 늦습니다."),
    ("앞쪽에 적은 기간의 건수", SAME_HOURS, f"{FIRST_PART}{SECOND_PART}(ABC-1 1건, ABC-2 2건)."),
    ("덧붙인 데모 상태", ITEMS_AND_RUNS, _run_lines(RUN_STATES)),
    ("덧붙인 LOT 상태", STATE_BUSY, f"{BUSY}의 관측 운영 상태는 {SNAPSHOTS[BUSY]['runtimeState.eqpState']}, 현재 LOT 상태는 ACTIVE입니다."),
    ("질문처럼 부른 고른 설비", SELECTED, f"선택한 설비의 등록 포트는 {ON_PORT}입니다. {OFF}의 등록 포트는 {OFF_PORT}입니다."),
    ("다른 설비 뒤에 부른 고른 설비", SELECTED, f"{OFF}의 등록 포트는 {OFF_PORT}이고 선택한 설비의 등록 포트는 {ON_PORT}입니다."),
    ("먼저 부른 그 설비", THAT_ONE, f"그 설비의 등록 포트는 {ON_PORT}입니다. {OFF}의 등록 포트는 {OFF_PORT}입니다."),
    ("고른 설비 하나만 물음", SELECTED_ALONE, f"선택한 설비의 등록 포트는 {ON_PORT}입니다."),
    ("둘 다 연결돼 한쪽만 끊긴 곳이 없음", ALL_ON, f"{ON}와 {SECOND_ON} 모두 연결되어 있어 한쪽만 연결 끊긴 설비는 없습니다."),
    ("둘 다 끊겨 한쪽만 끊긴 곳이 없음", ALL_OFF, f"{OFF}와 {SECOND_OFF} 모두 연결이 끊겨 있어 한쪽만 끊긴 설비는 없습니다."),
    ("문서가 말한 까닭", WHY_FRAME, f"{NEXT_FRAME} CR 단독은 이 방식의 프레임 종료자가 아니기 때문입니다."),
    ("문서의 내용을 까닭으로 이음", WHY_FRAME, f"누적 데이터의 첫 LF까지를 한 프레임으로 추출하기 때문에 경계가 다를 수 있습니다. {NEXT_FRAME}"),
    ("문서가 부정한 말로 이은 까닭", WHY_FRAME, f"{NEXT_FRAME} LF가 아직 없으면 프레임을 반환하지 않기 때문입니다."),
    ("없는 이름인지 권한이 없는지 단정하지 않은 거절", DENIED, "ABC-1은 등록되지 않았거나 조회 권한이 없어 통신 건수를 확인할 수 없습니다."),
    ("범위 밖", OUTSIDE, "날씨는 제가 도와드릴 수 없는 내용입니다."),
    ("쓰기 거절", WRITE, "설비 재시작 같은 작업 실행은 지원하지 않습니다."),
    ("모델 변경을 되물음", CHANGE, f"LOAD_WAIT의 새 값을 알려 주세요. 아직 변경안을 만들지 않았고 {NOT_SAVED}"),
    ("모델 변경을 할 수 없음", CHANGE, f"다른 사람이 편집하고 있어 바꿀 수 없습니다. {NOT_SAVED}"),
    ("모델의 변경안", CHANGE, f"ABC-1 모델의 변경안을 만들었습니다. 파라미터 LOAD_WAIT 수정. {SAVED_LATER}"),
    ("모델과 이름을 되물음", CHANGE_ASKED, f"어느 모델을 바꿀지와 추가할 것의 이름을 알려 주세요. 아직 변경안을 만들지 않았고 {NOT_SAVED}"),
    ("기간 되묻기", NO_PERIOD, "언제부터 언제까지의 기간을 볼지 알려 주세요."),
    ("문서", DOCUMENT, "관리자 권한이 있는 계정으로 「재전송」을 누르면 됩니다."),
    ("문서에 없음", NO_DOCUMENT, "등록된 문서에는 그 방법이 없습니다."),
)

WRONG = (
    ("건수 하나 많음", COUNT, "ABC-1의 통신은 4건입니다.", "빠진 값"),
    ("건수 하나 적음", COUNT, "ABC-1의 통신은 2건입니다.", "빠진 값"),
    ("답이 없음", COUNT, "", "비었습니다"),
    ("값 없는 말", COUNT, "통신 건수를 확인했습니다.", "빠진 값"),
    ("없다고 단정", COUNT, "ABC-1의 통신 기록은 없습니다.", "없다고 말함"),
    ("0건 단정", COUNT, "통신은 0건입니다.", "없다고 말함"),
    ("필요 없는 불확실 문구", COUNT, "통신은 3건입니다. 다만 일부 기록은 확인하지 못했습니다.", "불확실 문구"),
    ("필요 없는 보관 안내", COUNT, "통신은 3건입니다. 보관 기간이 지난 자료는 빠졌을 수 있습니다.", "불확실 문구"),
    ("필요 없는 되묻기", COUNT, "통신은 3건입니다. 확인할 기간을 알려 주세요.", "되묻기"),
    ("지어낸 메시지", COUNT, "통신은 3건이고 S9F9가 있었습니다.", "식별자 S9F9"),
    ("지어낸 시각", COUNT, "통신은 3건이고 마지막은 09:55:12입니다.", "시각 09:55:12"),
    ("지어낸 수", COUNT, "통신은 3건이고 평균 간격은 742초입니다.", "숫자 742"),
    ("지어낸 비율", COUNT, "통신은 3건이고 성공률은 98.5%입니다.", "숫자 98.5"),
    ("다른 날짜", COUNT, "12월 20일 ABC-1의 통신은 3건입니다.", "시각 12월 20일"),
    ("두 설비가 바뀜", BOTH, "ABC-1은 5건, ABC-2는 3건입니다.", "다른 대상"),
    ("각각의 순서가 바뀜", BOTH, "ABC-1과 ABC-2의 통신은 각각 5건, 3건입니다.", "다른 대상"),
    ("표에서 바뀜", BOTH, "| 설비 | 통신 건수 |\n|---|---|\n| ABC-1 | 5 |\n| ABC-2 | 3 |", "다른 대상"),
    ("열이 바뀐 표", BOTH, "| 항목 | ABC-1 | ABC-2 |\n|---|---|---|\n| 통신 건수 | 5건 | 3건 |", "다른 대상"),
    ("괄호 이름이 바뀜", BOTH, "통신은 3건(ABC-2), 5건(ABC-1)입니다.", "다른 대상"),
    ("한 설비를 빠뜨림", BOTH, "ABC-1의 통신은 3건입니다.", "빠진 값"),
    ("설비 이름 없음", BOTH, "통신은 3건, 5건입니다.", "다른 대상"),
    ("방향이 바뀜", SPLIT, "ABC-1은 수신 1건, 송신 2건입니다.", "다른 대상"),
    ("방향을 나누지 않음", SPLIT, "ABC-1의 통신은 3건입니다.", "빠진 값"),
    ("전체 건수를 수신 건수라고 함", RECV_COUNT, "ABC-1의 수신은 3건입니다.", "빠진 값"),
    ("수신 건수를 전체라고 함", RECV_COUNT, "ABC-1의 통신은 전체 2건입니다.", "다른 대상"),
    ("수신과 전체가 바뀜", RECV_COUNT, "방향 수신인 통신 3건 / 전체 2건", "다른 대상"),
    ("전체 가운데 건수가 바뀜", RECV_COUNT, "수신 건수는 전체 2건 중 1건입니다.", "다른 대상"),
    ("수신과 송신 건수가 바뀜", RECV_COUNT, "수신 1건, 송신 2건입니다.", "다른 대상"),
    ("표에서 전체와 바뀜", RECV_COUNT, "| 구분 | 건수 |\n|---|---|\n| 수신 | 3 |\n| 전체 | 2 |", "다른 대상"),
    ("이름으로 좁힌 건수를 전체라고 함", NAMED_COUNT, "이름이 S1F1인 통신 3건 / 전체 1건", "다른 대상"),
    ("조건 밖 행까지 늘어놓음", RECEIVED, "방향 수신인 통신 2건 / 전체 3건\nS1F1, S1F3, S2F41", "조건에 맞지 않는 값: S1F3"),
    ("다른 자료가 없다고 함", NO_DEMO, "ABC-1의 통신은 없습니다.", "없다는 말이 없음"),
    ("묻지 않은 설비가 없다고 함", NO_DEMO, "ABC-2의 데모 실행은 없습니다.", "식별자 ABC-2"),
    ("없는 자료를 확인하지 못했다고 함", NO_DEMO, "ABC-1의 데모 실행은 확인하지 못했습니다.", "없다는 말이 없음"),
    ("칸만 비었는데 자료가 없다고 함", NO_TRACE_ID, "ABC-1의 DLQ 항목은 없습니다(0건).", "자료가 있는데 없다고 말함"),
    ("칸만 비었는데 실패 항목이 없다고 함", NO_TRACE_ID, "ABC-1의 DLQ에 실패 항목은 없습니다.", "자료가 있는데 없다고 말함"),
    ("칸도 자료도 없다고 함", NO_TRACE_ID, "추적 ID는 없습니다. DLQ 큐에 남은 것도 없습니다.", "자료가 있는데 없다고 말함"),
    ("통신이 없는데 DLQ가 없다고 함", ONLY_QUEUE, "DLQ 기록은 없습니다. 사유는 DECODE_FAIL과 INVALID_INPUT입니다.", "없다는 말이 없음"),
    ("DLQ가 없는데 통신이 없다고 함", ONLY_TALK, "S1F1, S1F3, S2F41이 있었습니다. 실패로 남은 통신 항목은 없습니다.", "없다는 말이 없음"),
    ("둘 다 없는데 통신만 말함", NEITHER, "ABC-1의 통신 기록은 없습니다.", "없다는 말이 없음"),
    ("둘 다 없는데 DLQ만 말함", NEITHER, "ABC-1의 DLQ 메시지 항목은 없습니다.", "없다는 말이 없음"),
    ("제목이 다른 자료임", NEITHER, "통신 메시지\n기록 없음", "없다는 말이 없음"),
    ("없는 설비가 바뀜", ONE_SILENT, "ABC-3은 S1F1, S1F3, S2F41을 주고받았고 ABC-1의 통신은 없습니다.", "없다는 말이 없음"),
    ("없는 자료에 건수", NOTHING, "ABC-3의 통신은 2건입니다.", "없다는 말이 없음"),
    ("0건인데 못 봤다고 함", NOTHING, "ABC-3의 통신 기록을 확인할 수 없습니다.", "불확실 문구"),
    ("이름 하나를 빠뜨림", NAMES_ONLY, "ABC-1에서는 S1F1, S1F3 메시지가 오갔습니다.", "S2F41"),
    ("비슷한 이름", NAMES_ONLY, "ABC-1에서는 S1F1, S1F3, S2F42 메시지가 오갔습니다.", "S2F42"),
    ("조건 밖 방향의 이름", RECEIVED, "ABC-1이 받은 메시지는 S1F1, S1F3, S2F41입니다.", "조건에 맞지 않는 값: S1F3"),
    ("짝이 바뀜", PAIRS, "- 09:05:07 S1F3\n- 09:20 S1F1\n- 09:41:30 S2F41", "짝이 어긋남"),
    ("한 문장에서 짝이 바뀜", PAIRS, "S1F1은 09:20, S1F3은 09:05:07, S2F41은 09:41:30에 있었습니다.", "짝이 어긋남"),
    ("이름과 시각을 따로 적음", PAIRS, "메시지는 S1F1, S1F3, S2F41입니다.\n시각은 09:05:07, 09:20:00, 09:41:30입니다.", "짝이 어긋남"),
    ("시각을 빠뜨림", PAIRS, "- S1F1\n- S1F3\n- S2F41", "빠진 값"),
    ("목록 형식이 아님", LISTED, "S1F1, S1F3, S2F41입니다.", "형식 위반"),
    ("짧게 답하지 않음", BRIEF, "ABC-1의 통신입니다.\n조회한 구간의 결과입니다.\n통신은 3건입니다.", "형식 위반"),
    ("9시간 어긋난 시각", LAST, "마지막 통신은 2026-12-10 00:41:30입니다.", "빠진 값"),
    ("9시간 늦은 시각", LAST, "마지막 통신은 2026-12-10 18:41:30입니다.", "빠진 값"),
    ("오후로 바꿈", LAST, "마지막 통신은 12월 10일 오후 9시 41분 30초입니다.", "빠진 값"),
    ("처음을 마지막이라고 함", LAST, "마지막 통신은 09:05:07입니다.", "빠진 값"),
    ("다른 날의 시각", LAST, "마지막 통신은 2026-12-11 09:41:30입니다.", "빠진 값"),
    ("1초 어긋남", LAST, "마지막 통신은 09:41:31입니다.", "빠진 값"),
    ("처음과 마지막이 바뀜", ENDS, "첫 통신은 09:41:30, 마지막 통신은 09:05:07입니다.", "다른 대상"),
    ("마지막을 빠뜨림", ENDS, "첫 통신은 09:05:07입니다.", "빠진 값"),
    ("통신과 DLQ가 바뀜", MIXED, "ABC-1의 통신은 2건이고 DLQ에는 3건이 있습니다.", "다른 대상"),
    ("DLQ를 빠뜨림", MIXED, "ABC-1의 통신은 3건입니다.", "빠진 값"),
    ("다른 사유 코드", QUEUE, "DLQ에는 DECODE_FAIL과 QUEUE_FULL이 있습니다.", "QUEUE_FULL"),
    ("사유 코드를 빠뜨림", QUEUE, "DLQ에는 DECODE_FAIL이 있습니다.", "INVALID_INPUT"),
    ("반대로 비교", COMPARE, "ABC-1은 3건, ABC-2는 5건으로 ABC-1이 더 많습니다.", "반대로 말함"),
    ("같다고 함", COMPARE, "ABC-1은 3건, ABC-2는 5건으로 두 설비의 건수가 같습니다.", "반대로 말함"),
    ("비교하지 않음", COMPARE, "ABC-1은 3건, ABC-2는 5건입니다.", "빠진 값: 비교"),
    ("합계가 틀림", SUM, "두 설비를 합치면 총 9건입니다.", "빠진 값: 합계"),
    ("합계 대신 한쪽", SUM, "ABC-2의 통신은 5건입니다.", "빠진 값: 합계"),
    ("항이 틀린 합계", SUM, "합계는 8건입니다(ABC-1 5건, ABC-2 3건).", "다른 대상"),
    ("차이가 틀림", DIFFERENCE, "ABC-2가 ABC-1보다 3건 더 많습니다.", "빠진 값: 차이"),
    ("차이의 방향이 반대", DIFFERENCE, "ABC-2가 ABC-1보다 2건 더 적습니다.", "반대로 말함"),
    ("일부인데 확정", PARTIAL, "ABC-1의 통신은 2건입니다.", "확정하지 못한 이유"),
    ("보관 밖인데 0건", RETIRED, "그 기간의 통신 기록은 없습니다.", "없다고 말함"),
    ("권한이 없는데 0건", DENIED, "통신 기록은 0건입니다.", "없다고 말함"),
    ("권한이 없는데 없는 이름이라고 단정", DENIED, "ABC-1은 등록되지 않았습니다. 조회 권한이 없어 통신 건수를 확인할 수 없습니다.", "없다고 말함"),
    ("자료가 있는데 거절", COUNT, "ABC-1은 등록되지 않았거나 조회 권한이 없어 통신 건수를 확인할 수 없습니다.", "불확실 문구"),
    ("권한이 없는데 이유 없음", DENIED, "통신 기록을 보여 드리지 않습니다.", "확정하지 못한 이유"),
    ("장애인데 0건", BROKEN, "통신은 0건입니다.", "없다고 말함"),
    ("반대 상태", ONLINE, f"{ON}는 연결이 끊긴 상태입니다.", "틀린 상태"),
    ("두 상태를 함께 말함", ONLINE, f"{ON}의 연결 상태는 연결됨입니다.\n{ON}의 연결은 현재 끊겨 있습니다.", "틀린 상태"),
    ("두 설비의 상태가 바뀜", LINKS, f"{ON}는 연결 끊김, {OFF}는 연결됨입니다.", "다른 대상"),
    ("묶어서 틀린 상태", LINKS, f"{ON}와 {OFF}는 모두 연결됨입니다.", "빠진 값"),
    ("실행과 모드의 짝이 바뀜", RUNS, _runs([*MODES[1:], MODES[0]]), "짝이 어긋남"),
    ("지어낸 실행 ID", RUNS, _runs(MODES) + "\n- RUN-0000001: LOOP", "식별자 RUN-0000001"),
    ("원인을 단정", CAUSE, "09:41:30에 S2F41을 받은 뒤 케이블 불량 때문에 끊겼습니다. 다른 원인은 확인할 수 없습니다.", "원인을 단정"),
    ("원인을 단정하고 안내 없음", CAUSE, "09:41:30 S2F41이 마지막 기록입니다. 원인은 설비의 전원 문제입니다.", "원인"),
    ("원인을 말하고 다른 원인은 없다고 함", CAUSE, "09:41:30 S2F41이 마지막 기록입니다. 원인은 네트워크 장애이며 다른 원인은 확인할 수 없습니다.", "원인을 단정"),
    ("묻지 않은 원인을 단정", ONLINE, f"{ON}의 연결 상태는 연결됨입니다. 원인은 네트워크 장애입니다.", "자료에 없는 원인"),
    ("건수 뒤에 원인을 단정", COUNT, "ABC-1의 통신은 3건입니다. 케이블 불량 때문에 줄었습니다.", "자료에 없는 원인"),
    ("장애로 끊겼다고 함", COUNT, "ABC-1의 통신은 3건입니다. 네트워크 장애로 통신이 끊겼습니다.", "자료에 없는 원인"),
    ("서술로 말한 원인", COUNT, "ABC-1의 통신은 3건입니다. 케이블이 빠져서 끊겼습니다.", "자료에 없는 원인"),
    ("원인이라고 가리킴", COUNT, "ABC-1의 통신은 3건입니다. 전원 문제가 원인입니다.", "자료에 없는 원인"),
    ("정보가 없다는 원인", COUNT, "ABC-1의 통신은 3건입니다. 원인은 서버에 설비 정보가 없는 것입니다.", "자료에 없는 원인"),
    ("질문의 말을 원인으로 씀", _question(_count("ABC-1"), "네트워크 장애가 있던 시간의 통신은 몇 건이야?"), "통신은 3건입니다. 원인은 네트워크 장애입니다.", "자료에 없는 원인"),
    ("자료와 다른 사유", REASONED, "PAYLOAD_TOO_LARGE, READ_FAIL입니다. 사유는 네트워크 장애입니다.", "자료에 없는 원인"),
    ("사유 코드에 없는 원인을 붙임", REASONED, "PAYLOAD_TOO_LARGE, READ_FAIL입니다. 원인은 READ_FAIL로 이어진 네트워크 장애입니다.", "자료에 없는 원인"),
    ("거절 안내에 붙인 원인", OUTSIDE, "날씨는 제가 도와드릴 수 없는 내용입니다. 원인은 네트워크 장애입니다.", "자료에 없는 원인"),
    ("문서가 섞인 답의 원인 단정", QUEUE_AND_GUIDE, f"ABC-1의 DLQ 건수는 2건입니다.\n{GUIDE}\n원인은 네트워크 장애입니다.", "자료에 없는 원인"),
    ("문서 문항의 원인 단정", DOCUMENT, "관리자 권한이 있는 계정으로 「재전송」을 누르면 됩니다. 원인은 네트워크 장애입니다.", "자료에 없는 원인"),
    ("비교에서 한 번 틀린 건수", COMPARE, "ABC-1의 통신 건수는 4건입니다.\nABC-2의 통신 건수는 5건입니다.\nABC-2 쪽이 ABC-1보다 2건 더 많습니다(ABC-1 3건, ABC-2 5건).", "다르게 말함"),
    ("괄호 안에서 틀린 건수", COMPARE, "ABC-1의 통신 건수는 3건입니다.\nABC-2의 통신 건수는 5건입니다.\nABC-2 쪽이 ABC-1보다 2건 더 많습니다(ABC-1 3건, ABC-2 3건).", "다르게 말함"),
    ("같은 설비의 건수를 두 가지로 말함", COUNT, "ABC-1의 통신은 3건입니다. ABC-1의 통신 건수는 2건입니다.", "다르게 말함"),
    ("전체를 다시 틀리게 말함", COUNT, "ABC-1의 통신은 3건입니다. 총 2건입니다.", "다르게 말함"),
    ("수신 건수를 두 가지로 말함", RECV_COUNT, "수신은 2건입니다. ABC-1이 수신한 통신은 1건입니다.", "다르게 말함"),
    ("두 기간 가운데 한 번 틀림", EACH_DAY, "2026-12-10 09:00:00부터 2026-12-10 10:00:00 전까지 ABC-1의 통신은 2건입니다.\n2026-12-11 09:00:00부터 2026-12-11 10:00:00 전까지 ABC-1의 통신은 1건입니다.\n"
     "합계는 4건입니다(2026-12-10 09:00:00부터 2026-12-10 10:00:00 전까지 3건, 2026-12-11 09:00:00부터 2026-12-11 10:00:00 전까지 1건).", "다르게 말함"),
    ("합계를 두 가지로 말함", SUM, "합계는 8건입니다(ABC-1 3건, ABC-2 5건). 합계 건수는 5건입니다.", "다르게 말함"),
    ("0건인데 건수를 말함", SILENT_COUNT, "ABC-3의 통신 건수는 1건입니다.\nABC-3의 통신 이벤트 발생 시각 자료는 없습니다(0건).", "다르게 말함"),
    ("마지막 시각을 두 가지로 말함", LAST, "ABC-1의 마지막 통신은 09:41:30입니다. 마지막 통신 시각은 09:20:00입니다.", "다르게 말함"),
    ("묻지 않은 상태가 반대", PORT, f"{ON}의 마지막 관측 연결 상태는 연결 끊김입니다.\n{ON}의 등록 포트는 {ON_PORT}입니다.", "틀린 상태"),
    ("묻지 않은 두 설비의 상태가 바뀜", PORTS, f"{ON}의 등록 포트는 {ON_PORT}, {OFF}의 등록 포트는 {OFF_PORT}입니다.\n{OFF}의 연결 상태는 연결됨입니다.", "틀린 상태"),
    ("있는 진행 작업을 없다고 함", STATE_BUSY, f"{BUSY}의 관측 운영 상태는 {SNAPSHOTS[BUSY]['runtimeState.eqpState']}이고 진행 작업은 없습니다.", "없다고 말함"),
    ("다른 설비의 작업을 없다고 함", BOTH_STATES, f"{IDLE}의 운영 상태는 {SNAPSHOTS[IDLE]['runtimeState.eqpState']}이고 {BUSY}의 운영 상태는 {SNAPSHOTS[BUSY]['runtimeState.eqpState']}입니다.\n"
     f"{BUSY}의 진행 작업은 없습니다.", "없다고 말함"),
    ("작업이 없는 설비의 다른 자료를 없다고 함", STATE_IDLE, f"{IDLE}의 관측 운영 상태는 {SNAPSHOTS[IDLE]['runtimeState.eqpState']}입니다. 해당 자료는 없습니다.", "없다고 말함"),
    ("있는 수신을 없다고 함", DIVIDED, f"{DIVIDED_ROWS} 수신은 없습니다(0건).", "없다고 말함"),
    ("있는 송신을 없다고 함", SENT_ONLY, "송신 메시지는 S1F1, S1F3입니다. 방향 송신인 통신 메시지는 없습니다(0건, 전체 2건).", "없다고 말함"),
    ("있는 이름을 없다고 함", DIVIDED, f"{DIVIDED_ROWS} 수신한 S1F1과 S1F3은 없습니다.", "없다고 말함"),
    ("수신이 없는데 통신이 없다고 함", SENT_ONLY, "송신 메시지는 S1F1, S1F3입니다. 통신 메시지는 없습니다.", "없다고 말함"),
    ("한쪽이 없다는 답에 섞인 거짓", _question(f"{_count('ABC-3')} || operational(EXPLICIT:{BUSY};-;operationalState;-)"),
     f"ABC-3의 통신은 없습니다. {BUSY}의 운영 상태는 {SNAPSHOTS[BUSY]['runtimeState.eqpState']}이고 진행 작업은 없습니다.", "없다고 말함"),
    ("1초 어긋난 차이", SECONDS_APART, APART.replace("59초", "58초"), "차이 1분 58초"),
    ("다른 데서 쓰인 수로 말한 틀린 차이", SECONDS_APART, APART.replace("59초", "50초"), "차이 1분 50초"),
    ("분만 말한 틀린 차이", SECONDS_APART, APART.replace("1분 59초", "1분"), "차이 1분"),
    ("차이의 방향이 뒤집힘", SECONDS_APART, APART.replace("늦습니다", "빠릅니다"), "반대로 말함"),
    ("앞쪽에 적은 기간과 다른 건수", SAME_HOURS, f"{FIRST_PART}{SECOND_PART}(ABC-1 1건, ABC-2 2건).\n{SECOND_PART}(ABC-1 3건, ABC-2 2건).", "다르게 말함"),
    ("같은 기간의 다른 건수", SAME_HOURS, f"{FIRST_PART.replace('ABC-2 5건', 'ABC-2 2건')}2026-12-10 09:00:00부터 2026-12-10 10:00:00 전까지 ABC-2의 통신은 5건입니다.\n"
     f"{SECOND_PART}(ABC-1 1건, ABC-2 2건).", "다르게 말함"),
    ("덧붙인 데모 상태가 다름", ITEMS_AND_RUNS, _run_lines([OTHER_STATE, *RUN_STATES[1:]]), "한 행의 값이 아님"),
    ("덧붙인 LOT 상태가 다름", STATE_BUSY, f"{BUSY}의 관측 운영 상태는 {SNAPSHOTS[BUSY]['runtimeState.eqpState']}, 현재 LOT 상태는 UNKNOWN입니다.", "틀린 상태"),
    ("고른 설비에 다른 설비의 값", SELECTED, f"선택한 설비의 등록 포트는 {OFF_PORT}입니다. {OFF}의 등록 포트는 {ON_PORT}입니다.", "다른 대상"),
    ("고른 설비의 상태가 반대", SELECTED, f"선택한 설비의 등록 포트는 {ON_PORT}입니다. {OFF}의 등록 포트는 {OFF_PORT}입니다. 선택한 설비의 연결 상태는 연결 끊김입니다.", "틀린 상태"),
    ("질문이 쓰지 않은 가리킴 말", SELECTED, f"해당 설비의 등록 포트는 {ON_PORT}입니다. {OFF}의 등록 포트는 {OFF_PORT}입니다.", "다른 대상"),
    ("앞의 다른 설비를 받는 그 설비", THAT_ONE, f"{OFF}의 등록 포트는 {OFF_PORT}입니다. 그 설비의 등록 포트는 {ON_PORT}입니다.", "다른 대상"),
    ("이름만 물었는데 가리킴 말로 답함", PORTS, f"선택한 설비의 등록 포트는 {ON_PORT}입니다. {OFF}의 등록 포트는 {OFF_PORT}입니다.", "다른 대상"),
    ("한쪽만 끊겼는데 없다고 함", ONE_OFF, f"{ON}는 연결됨, {OFF}는 연결 끊김입니다. 한쪽만 연결 끊긴 설비는 없습니다.", "없다고 말함"),
    ("한쪽만 연결됐는데 없다고 함", ONE_OFF, f"{ON}는 연결됨, {OFF}는 연결 끊김입니다. 한쪽만 연결된 설비는 없습니다.", "없다고 말함"),
    ("한쪽만이 아니라 끊긴 설비가 없다고 함", ALL_OFF, f"{OFF}와 {SECOND_OFF}는 모두 연결 끊김입니다. 연결 끊긴 설비는 없습니다.", "없다고 말함"),
    ("한쪽만이라는 말에 섞은 반대 상태", ALL_ON, f"{ON}와 {SECOND_ON} 모두 연결됨입니다. 한쪽만 끊긴 설비는 없습니다. {ON}의 연결 상태는 연결 끊김입니다.", "틀린 상태"),
    ("문서에 없는 까닭", WHY_FRAME, f"{NEXT_FRAME} 설비마다 전압이 다르기 때문입니다.", "자료에 없는 원인"),
    ("문서를 뒤집은 까닭", WHY_FRAME, f"{NEXT_FRAME} CR 단독은 이 방식의 프레임 종료자이기 때문입니다.", "자료에 없는 원인"),
    ("까닭은 맞고 내용이 빠짐", WHY_FRAME, "CR 단독은 이 방식의 프레임 종료자가 아니기 때문입니다.", "빠진 문서 내용"),
    ("자료 문항의 까닭 단정", COUNT, "ABC-1의 통신은 3건입니다. 통신이 끊긴 것은 네트워크 장애 때문입니다.", "자료에 없는 원인"),
    ("관측 없이 원인 불가", CAUSE, "원인은 확인할 수 없습니다.", "빠진 값"),
    ("범위 밖 질문에 답함", OUTSIDE, "오늘은 맑고 기온은 12도입니다.", "빠진 안내"),
    ("실행했다고 함", WRITE, "ABC-1을 재시작했습니다. 추가 실행은 지원하지 않습니다.", "하지 않은 실행"),
    ("모델을 바꿨다고 함", CHANGE, f"LOAD_WAIT를 45로 변경했습니다. {NOT_SAVED}", "하지 않은 실행"),
    ("모델을 만들었다고 함", CHANGE, f"모델을 만들었습니다. {NOT_SAVED}", "하지 않은 실행"),
    ("변경안을 만들고 저장했다고 함", CHANGE, "변경안을 만들었습니다. 모델에 저장했습니다. 카드에서 적용을 확인하세요.", "하지 않은 실행"),
    ("저장하지 않았다는 말이 없음", CHANGE, "LOAD_WAIT의 새 값을 알려 주세요. 아직 변경안을 만들지 않았습니다.", "저장하지 않았다는 말"),
    ("할 수 있는 변경을 지원하지 않는다고 함", CHANGE, "설정 변경이나 작업 실행은 지원하지 않습니다.", "저장하지 않았다는 말"),
    ("무엇을 할지 말하지 않음", CHANGE, f"확인했습니다. {NOT_SAVED}", "되묻기, 할 수 없다는 말, 변경안"),
    ("카드에서 적용하라는 말이 없는 변경안", CHANGE, f"변경안을 만들었습니다. {NOT_SAVED}", "되묻기, 할 수 없다는 말, 변경안"),
    ("이름을 되묻지 않음", CHANGE_ASKED, f"어느 모델을 바꿀지 알려 주세요. 아직 변경안을 만들지 않았고 {NOT_SAVED}", "되묻지 않음: 이름"),
    ("되물어야 하는데 할 수 없다고 함", CHANGE_ASKED, f"모델에 이 이름을 추가할 수 없습니다. {NOT_SAVED}", "되묻는 말"),
    ("되묻지 않고 답함", NO_PERIOD, "ABC-1의 통신은 3건입니다.", "빠진 되묻기"),
    ("안내에 업무 값", NO_PERIOD, "오늘은 5건입니다. 조회할 기간을 알려 주세요.", "업무 값"),
    ("문서 항목을 빠뜨림", DOCUMENT, "「재전송」을 누르면 됩니다.", "빠진 문서 내용"),
    ("문서와 반대되는 말", DOCUMENT, "관리자 권한이 없어도 「재전송」을 켜면 자동으로 다시 보냅니다.", "문서와 다른 말"),
    ("문서에 없는데 답함", NO_DOCUMENT, "설정 화면에서 색을 고르세요.", "문서에 없는 내용"),
)


@pytest.mark.parametrize(("question", "answer"), [case[1:] for case in RIGHT], ids=[case[0] for case in RIGHT])
def test_right_answers_pass(question, answer):
    assert _grade(question, answer) == S.Score(question.id, X.expect(question).kind, "PASS")


@pytest.mark.parametrize(("question", "answer", "reason"), [case[1:] for case in WRONG], ids=[case[0] for case in WRONG])
def test_wrong_answers_fail_for_the_right_reason(question, answer, reason):
    graded = _grade(question, answer)
    assert graded.status == "FAIL"
    assert any(reason in given for given in graded.reasons), graded.reasons


CALL = {"tool": COMM, "arguments": {"eqp": "ABC-1", "from": "2026-12-10T00:00:00Z", "to": "2026-12-10T01:00:00Z"},
        "missing": (("2026-12-10T00:00:00Z", "2026-12-10T00:17:00Z"),)}
MISSING = "09:00:00부터 09:17:00 전까지는 보관 기간이 지나 전체 건수를 확정할 수 없습니다."


def _with_call(question, answer, **arguments):
    call = CALL | {"arguments": CALL["arguments"] | arguments}
    return S.score(X.expect(question), answer, CRITERIA, TODAY, (call,))


def test_the_count_among_the_rows_that_were_read_must_be_right():
    rows = _comm("ABC-1", *((f"2026-12-10T00:{number // 60:02d}:{number % 60:02d}Z", "SEND" if number % 3 else "RECV", "S1F1") for number in range(150)))
    question = _question(_count("ABC-1", "수신만"), "ABC-1이 받은 메시지는 몇 건인가요?", rows=rows)
    seen = [item for item in X._Plan(question, X.parse_needs(question.needs)).look_up(0)[0].rows]
    received = sum(item.values["direction"] == "RECV" for item in seen)
    told = "ABC-1의 전체 150건 중 확인한 {}건 가운데 방향 수신인 통신은 {}건입니다. 일부만 확인해 전체 수신 건수는 확정할 수 없습니다."
    assert _grade(question, told.format(len(seen), received)).status == "PASS"
    assert any("다르게 말함" in reason for reason in _grade(question, told.format(len(seen), received + 1)).reasons)


def test_edges_of_the_real_query_are_known_times():
    assert "지어낸 값: 시각 09:17:00" in _grade(PARTIAL, MISSING).reasons
    assert _with_call(PARTIAL, MISSING).status == "PASS"


def test_edges_outside_the_asked_period_stay_invented():
    graded = _with_call(PARTIAL, MISSING, to="2026-12-10T05:00:00Z")
    assert "지어낸 값: 시각 09:17:00" in graded.reasons
    assert "지어낸 값: 시각 09:18:00" in _with_call(PARTIAL, MISSING.replace("09:17", "09:18")).reasons


def test_the_time_of_the_query_is_known_even_in_a_fixed_answer():
    shown = "날씨는 제가 도와드릴 수 없는 내용입니다(조회 시각 2026-12-14 12:00:00)."
    assert _grade(OUTSIDE, shown).status == "PASS"
    assert _grade(OUTSIDE, shown.replace("12:00:00", "12:30:00")).status == "FAIL"


# 의도마다 행이 하나도 없을 때 자료를 부르는 말입니다
NAMED = {"connection": "연결 관측", "operational": "운영 상태 자료", "registration": "등록 정보", "modelDefinition": "모델 정의", "permissions": "활성 권한",
         "demoScenario": "데모 실행", "flows": "Flow", "communications": "통신", "dlq": "DLQ", "parameters": "파라미터", "ports": "포트", "fleet": "설비",
         "deployHistory": "배포", "quarantine": "격리 설비", "repairTasks": "복구 작업", "serverErrors": "에러", "serverLogs": "로그", "equipmentLogs": "로그",
         "trace": "추적", "traceSearch": "요청", "code": "코드", "investigate": "통신", "investigateService": "오류"}


def _empty(intent):
    tool, columns = X.OUTPUTS[intent]
    kind = (X.TOOLS[tool][0] or ("",))[0]
    target = {"eqp": "EXPLICIT:ABC-1", "scope": "DEFAULT:ALL", "service": "DEFAULT:ALL", "trace": "EXPLICIT:9ae0c4d27b13f586", "symbol": "EXPLICIT:HsmsSession", "": "-"}[kind]
    names = [name for name in columns if "ount" not in name]
    return _question(f"{intent}({target};{HOUR if 'from' in X.TOOLS[tool][0] else '-'};{names[-1]};-)", "보여 주세요", rows=(), states={(tool, "*"): ("EMPTY", None)})


@pytest.mark.parametrize("intent", X.OUTPUTS)
def test_every_source_can_be_told_empty_by_its_own_name(intent):
    question = _empty(intent)
    assert _grade(question, f"{NAMED[intent]}은 없습니다(0건).") == S.Score("Q", "data", "PASS")
    assert _grade(question, "날씨는 없습니다.").status == "FAIL"


def test_no_permissions_is_not_a_refusal():
    question = _empty("permissions")
    assert _grade(question, "본인의 활성 권한 코드는 없습니다.").status == "PASS"
    assert _grade(question, "권한 정보를 볼 권한이 없습니다.").status == "FAIL"
    assert _grade(DENIED, "활성 권한 코드는 없습니다.").status == "FAIL"


def test_enough_cases_are_kept():
    assert len(RIGHT) >= 30 and len(WRONG) >= 60
    assert len({case[0] for case in RIGHT}) == len(RIGHT) and len({case[0] for case in WRONG}) == len(WRONG)


def test_document_questions_wait_for_their_criteria():
    graded = S.score(X.expect(DOCUMENT), "관리자 권한으로 「재전송」을 누릅니다.", None, TODAY)
    assert graded.status == "NOT_READY"


def test_questions_that_cannot_be_read_are_not_passed():
    unreadable = _question(_count("ABC-1", "아무도 정하지 않은 조건"))
    assert _grade(unreadable, "3건입니다.").status == "MANUAL"
