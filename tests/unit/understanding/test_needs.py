"""모델이 적은 요구를 서버가 정리하고 세는 규칙을 확인합니다."""

import pytest
from classified import REFERENCE, SEOUL, context, row
from conftest import workflow

from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.needs import CountedNeed, ReadNeed, locate, settle
from nori_ai_broker.understanding.types import OperationKind


TC = workflow("tc")
COMM = "communications"


def counted(question: str, *rows: ReadNeed, system: str = "tc") -> list[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    registration = workflow(system)
    text = analyze_text(question, registration, SEOUL, REFERENCE)
    return [(need.intent, need.subjects, need.times) for need in settle(text, context(), rows, registration)]


def located(question: str, *requests: str) -> list[str | None]:
    return [item.span and item.span.text(question)
            for item in locate(question, tuple(ReadNeed(text, None, COMM, ()) for text in requests))]


def test_request_runs_until_the_next_one_starts() -> None:
    question = "EQP-A1의 등록 IP, 현재 LOT를 보여 주고 DLQ 화면은 어디인지 알려 줘"
    assert located(question, "EQP-A1의 등록 IP", "현재 LOT", "DLQ 화면은 어디인지 알려 줘") == [
        "EQP-A1의 등록 IP", "현재 LOT를 보여 주고", "DLQ 화면은 어디인지 알려 줘",
    ]


@pytest.mark.parametrize("request_text", [
    "2026 년 11 월 4 일 DLQ 항목",  # 모델이 숫자 뒤를 띄어 적은 실제 답(TC-0691)
    "2026년 11월 4일 DLQ 목록을 알려 달라는 말",  # 뒷부분을 바꿔 적어도 앞부분으로 찾습니다
])
def test_location_ignores_spacing_and_a_changed_tail(request_text: str) -> None:
    question = "EQP-A1의 등록 IP와 2026년 11월 4일 DLQ 항목을 보여 줘"
    assert located(question, "EQP-A1의 등록 IP", request_text)[1] == "2026년 11월 4일 DLQ 항목을 보여 줘"


def test_unknown_request_has_no_location() -> None:
    assert located("EQP-A1의 등록 IP를 보여 줘", "없는 문장입니다") == [None]


def test_same_name_is_found_at_the_start_of_the_next_clause() -> None:
    question = "DIE-A1의 현재 LOT를 보고, DLQ가 DIE-A1에 있으면 알려 주고, DIE-A1의 등록 포트도 보여 줘"
    assert located(question, "DIE-A1의 현재", "DLQ가", "DIE-A1")[2] == "DIE-A1의 등록 포트도 보여 줘"


def test_one_phrase_may_hold_two_features() -> None:
    question = "EQP-A1의 연결 상태와 현재 LOT"
    assert located(question, question, question) == [question, question]


def test_needs_keep_the_order_of_the_question() -> None:
    # 모델이 첫 구절의 다른 기능을 맨 뒤에 덧붙인 실제 답입니다(TC-0728). 원문에 없는 구절은 앞 요구 뒤에 남습니다.
    question = "EQP-A1의 마지막 연결과 등록 IP를 확인하고, 데모의 실행 상태도 알려 줘"
    first, second = "EQP-A1의 마지막 연결과 등록 IP를 확인하고", "데모의 실행 상태도 알려 줘"
    answer = (row(first, "connection", "EQP-A1"), row("없는 문장입니다", "howTo"), row(second, "demoScenario", "EQP-A1"),
              row(first, "registration", "EQP-A1"))
    assert [intent for intent, _, _ in counted(question, *answer)] == ["connection", "howTo", "registration", "demoScenario"]


@pytest.mark.parametrize(("question", "answer", "expected"), [
    # 기능 낱말이 들어 있어도 범위 밖으로 읽은 요구는 그대로 둡니다.
    ("EQP-A1에 걸린 LOT 수율이 몇 퍼센트야?", row("EQP-A1에 걸린", "OUT_OF_SCOPE", "EQP-A1"), [("OUT_OF_SCOPE", ("EQP-A1",), ())]),
    ("그 설비 연결 상태 좀", row("그 설비 연결 상태", "CLARIFY"), [("connection", (), ())]),
    # 기능 낱말이 배경으로만 쓰였으면 되돌리지 않습니다.
    ("연결 상태와 상관없이 봐 줘", row("연결 상태와 상관없이", "CLARIFY"), [("CLARIFY", (), ())]),
    ("그거 해 줘", row("그거 해 줘", "CLARIFY"), [("CLARIFY", (), ())]),
    # 하지 말라는 말은 실행 요청이 아닙니다(TC-1149).
    ("설정은 바꾸지 말아 주세요", row("설정은 바꾸지", "UNSUPPORTED"), []),
    ("설정을 바꿔 주세요", row("설정을 바꿔", "UNSUPPORTED"), [("UNSUPPORTED", (), ())]),
    # 앞의 행동만 하지 말라고 한 요청은 그대로 실행 요청입니다(TC-1058).
    ("배치를 검토하지 말고 지금 저장해 줘", row("배치를 검토하지", "UNSUPPORTED"), [("UNSUPPORTED", (), ())]),
    ("어제까지 마지막으로 배포한 모델을 되돌려 줘", row("어제까지 마지막으로", "UNSUPPORTED"), [("UNSUPPORTED", (), ())]),
])
def test_misread_feature_is_restored(question: str, answer: ReadNeed,
                                     expected: list[tuple[str, tuple[str, ...], tuple[str, ...]]]) -> None:
    assert counted(question, answer) == expected


def test_feature_left_out_of_a_phrase_is_added() -> None:
    question = "EQP-A1의 연결 상태와 현재 LOT를 보여 줘"
    assert counted(question, row(question, "connection", "EQP-A1")) == [
        ("connection", ("EQP-A1",), ()), ("operational", ("EQP-A1",), ()),
    ]
    question = "EQP-A1 연결 상태랑 등록 IP, 현재 LOT 한꺼번에 보여 줘"
    assert [intent for intent, _, _ in counted(question, row(question, "connection", "EQP-A1"))] == [
        "connection", "registration", "operational",
    ]


@pytest.mark.parametrize(("question", "intent"), [
    ("EQP-A1의 연결 상태와 상관없이 현재 LOT를 보여 줘", "operational"),  # TC-0775
    ("EQP-A1의 현재 LOT 대신 모델 Flow 작업명을 보여 줘", "flows"),  # TC-0809
    ("EQP-A1의 모델 Flow에서 JOB_READY에 연결된 작업 이름을 알려 줘", "flows"),  # TC-0151
    ("내 권한 코드를 보여 주고 연결 상태를 확인하는 방법을 알려 줘", "permissions"),  # TC-0832
    ("제 권한으로 데모 실행 상태를 볼 수 있나요", "permissions"),
    ("내 권한에 통신 로그 조회도 들어 있어?", "permissions"),
    # 다른 기능 낱말이 그 조회의 조건이나 배경입니다.
    ("EQP-A1 DLQ에 빠진 수신 메시지가 몇 건이야?", "dlq"),
    ("EQP-A1 통신 로그에서 LOT 번호가 들어간 메시지만 보여 줘", COMM),
    ("EQP-A1 운영 상태와 달리 등록 정보는 옛날 값인 것 같은데 등록 정보 보여 줘", "registration"),
])
def test_feature_named_without_a_request_is_not_added(question: str, intent: str) -> None:
    subjects = () if intent == "permissions" else ("EQP-A1",)
    assert counted(question, row(question, intent, *subjects)) == [(intent, subjects, ())]


@pytest.mark.parametrize(("first", "second", "expected"), [
    ("EQP-A1의 접속 여부는 따로 보고", "등록 IP를 알려 줘", ["registration"]),  # TC-0071
    ("EQP-A1의 마지막 연결 상태 말고", "등록 IP를 알려 줘", ["registration"]),  # TC-0022
    ("EQP-A1의 연결 상태는 빼고", "등록 IP를 알려 줘", ["registration"]),  # TC-0847
    ("EQP-A1의 연결 상태 말고도", "등록 IP도 알려 줘", ["connection", "registration"]),
    ("EQP-A1의 연결 상태를 대신 확인하고", "등록 IP도 알려 줘", ["connection", "registration"]),
    ("EQP-A1의 연결 상태는 따로 보고 싶고", "등록 IP도 알려 줘", ["connection", "registration"]),
    ("EQP-A1의 연결 상태는 바꾸지 말고 확인만 하고", "등록 IP도 알려 줘", ["connection", "registration"]),
    ("EQP-A1의 연결 상태를 따로 보고 어느 쪽이 먼저인지 알려 주고", "등록 IP도 알려 줘", ["connection", "registration"]),
    ("EQP-A1의 연결 상태에서 색 빼고 알려 주고", "등록 IP도 알려 줘", ["connection", "registration"]),
])
def test_feature_the_user_leaves_out_is_not_a_need(first: str, second: str, expected: list[str]) -> None:
    rows = (row(first, "connection", "EQP-A1"), row(second, "registration", "EQP-A1"))
    assert [intent for intent, _, _ in counted(f"{first}, {second}", *rows)] == expected


@pytest.mark.parametrize(("question", "condition"), [
    ("EQP-A1이 마지막 관측에서 연결됨으로 확인되면 현재 LOT를 보여 줘", "연결됨으로 확인되면"),  # TC-0775
    ("EQP-A1의 연결이 끊긴 것으로 확인되면 현재 LOT를 보여 줘", "연결이 끊긴 것으로 확인되면"),  # TC-0857
])
def test_value_used_as_a_condition_is_read_first(question: str, condition: str) -> None:
    assert counted(question, row(question, "operational", "EQP-A1")) == [
        ("connection", ("EQP-A1",), ()), ("operational", ("EQP-A1",), ()),
    ]
    # 이미 읽은 조회는 다시 더하지 않습니다.
    rows = (row(question, "connection", "EQP-A1"), row(condition, "operational", "EQP-A1"))
    assert [intent for intent, _, _ in counted(question, *rows)] == ["connection", "operational"]


@pytest.mark.parametrize(("question", "intent", "expected"), [
    ("연결이 끊겨 있으면 어떤 화면에서 확인하나요?", "howTo", ["howTo"]),
    ("설비 연결이 끊겨 있으면 운영자는 무엇부터 점검해야 하나요?", "adminHowTo", ["adminHowTo"]),
    ("EQP-A1이 연결됨으로 표시되면 통신도 정상이라는 뜻인가요?", "explain", ["explain"]),
    ("연결이 끊겨 있으면 다시 연결해 주세요", "UNSUPPORTED", ["connection", "UNSUPPORTED"]),  # TC-0894
])
def test_condition_in_a_guidance_question_is_not_read(question: str, intent: str, expected: list[str]) -> None:
    assert [name for name, _, _ in counted(question, row(question, intent))] == expected


@pytest.mark.parametrize(("last", "intent", "kept"), [
    # 앞 요구의 답을 보여 주는 방식입니다(TC-0691, TC-0737, TC-0650).
    ("교대 메모에 붙이도록 정리해 주시겠어요?", "OUT_OF_SCOPE", False),
    ("순서대로 볼 수 있나요?", "OUT_OF_SCOPE", False),
    ("이번에 확인한 내용만 글머리표로 보여 주시겠어요?", "OUT_OF_SCOPE", False),
    ("그 결과를 메일로 보내 주시겠어요?", "OUT_OF_SCOPE", True),
    # 앞 항목들을 한데 가리킨 말입니다(TC-0864). 차이를 묻는 말은 설명 요구입니다.
    ("두 항목을 어디까지 볼 수 있나요?", "explain", False),
    ("두 항목의 차이를 설명해 주시겠어요?", "explain", True),
    ("두 값은 어느 화면에서 볼 수 있나요?", "howTo", True),
    ("두 값이 다르면 무엇을 믿어야 하나요?", "explain", True),
])
def test_words_about_the_earlier_answer_are_not_a_need(last: str, intent: str, kept: bool) -> None:
    question = f"EQP-A1의 등록 IP와 연결 상태가 궁금해요. {last}"
    first = "EQP-A1의 등록 IP와 연결 상태가 궁금해요"
    rows = (row(first, "registration", "EQP-A1"), row(first, "connection", "EQP-A1"), row(last, intent))
    assert [name for name, _, _ in counted(question, *rows)] == ["registration", "connection", *([intent] if kept else [])]
    # 질문이 그 말뿐이면 그대로 둡니다.
    assert [name for name, _, _ in counted(last, row(last, intent))] == [intent]


@pytest.mark.parametrize(("background", "intent", "kept"), [
    # 다음 요구의 배경만 적은 구절입니다(TC-0078, TC-0091, TC-0160, TC-0849).
    ("EQP-A1의 모델 정의에 S1F1이 있더라도", "modelDefinition", False),
    ("외부 시스템의 발생 기록은 따로 볼 테니", "OUT_OF_SCOPE", False),
    ("시뮬레이터 실행 목록을 보기 전에", "demoScenario", False),
    ("EQP-A1이 데모에 포함됐는지보다", "demoScenario", False),
    # 같은 구절에서 이미 부탁했으면 요구입니다.
    ("EQP-A1의 모델 정의를 보여 주시고 값을 바꾸기 전에", "modelDefinition", True),
])
def test_clause_that_only_sets_the_scene_is_not_a_need(background: str, intent: str, kept: bool) -> None:
    question = f"{background} EQP-A1의 등록 포트를 확인해 줘"
    rows = (row(background, intent), row("EQP-A1의 등록 포트를", "registration", "EQP-A1"))
    assert [name for name, _, _ in counted(question, *rows)] == [*([intent] if kept else []), "registration"]
    # 요구가 그 구절뿐이면 그대로 둡니다.
    assert [name for name, _, _ in counted(background, row(background, intent))] == [intent]


def test_explanation_with_a_period_is_the_read_it_names() -> None:
    # 문서 설명은 기간을 받지 않습니다(TC-0207).
    question = "EQP-A1의 어제 통신 기록이 일부만 보인다면 최초 통신 시각을 확정할 수 있는지도 알려 줘"
    rows = (row("EQP-A1의 어제", COMM, "EQP-A1", times=("T1",)), row("최초 통신 시각", "explain", "EQP-A1", times=("T1",)))
    assert counted(question, *rows) == [(COMM, ("EQP-A1",), ("T1",))]


@pytest.mark.parametrize(("question", "intents", "expected"), [
    # 조사는 그 구절의 조회와 설명을 함께 다룹니다(TC-0574, TC-0559).
    ("오늘 EQP-A1의 격리 표시가 남은 이유를 DLQ와 대조해 구별해 줘", ("investigate", "dlq", "explain"), ["investigate"]),
    ("오늘 EQP-A1의 장애 원인을 조사하고 DLQ 항목도 보여 주고 재연결 방법을 알려 줘", ("investigate", "dlq", "howTo"),
     ["investigate", "dlq", "howTo"]),
    ("오늘 EQP-A1의 장애 원인과 그 시간 DLQ 항목을 함께 정리해 줘", ("investigate", "dlq"), ["investigate", "dlq"]),
    # 조사와 함께 적었어도 직접 바꿔 달라는 요구는 남습니다.
    ("오늘 EQP-A1의 장애 원인을 조사하고 설정을 고쳐 줘", ("investigate", "UNSUPPORTED"), ["investigate", "UNSUPPORTED"]),
    # 지난 조회를 가리킨 말은 요구가 아닙니다(TC-0854).
    ("방금 통신 건수를 봤던 것과 같은 기간으로 EQP-A1의 DLQ를 볼 수 있나요", ("dlq", COMM), ["dlq"]),
    # 방법이나 뜻을 묻지 않는 안내는 조회의 말투입니다(TC-0227). 화면 경로를 묻는 안내는 남습니다(TC-0816).
    ("EQP-A1의 오늘 통신 건수를 확정할 수 있는지 확인해 줘", ("explain", COMM), [COMM]),
    ("EQP-A1의 연결을 확인하는 화면 경로와 실제 연결 상태를 알려 줘", ("howTo", "connection"), ["howTo", "connection"]),
    ("EQP-A1 등록 포트 값이랑 그걸 고치려면 뭘 눌러야 하는지 알려 줘", ("registration", "howTo"), ["registration", "howTo"]),
    ("EQP-A1 운영 상태가 RUN이라는데 지금 값이랑 RUN이 무슨 말인지 알려 줘", ("operational", "explain"),
     ["operational", "explain"]),
    ("어제 EQP-A1 통신 장애 원인이랑 DLQ 건수 좀 봐 줘", ("investigate", "dlq"), ["investigate", "dlq"]),
])
def test_one_phrase_read_as_several_needs_keeps_the_real_ones(question: str, intents: tuple[str, ...], expected: list[str]) -> None:
    rows = tuple(row(question, intent, "EQP-A1") for intent in intents)
    assert [intent for intent, _, _ in counted(question, *rows)] == expected


def test_each_target_and_period_is_one_need() -> None:
    question = "EQP-A1과 EQP-A2의 통신 건수를 어제와 오늘 따로 보여 줘"
    assert counted(question, row(question, COMM, "EQP-A1", "EQP-A2", times=("T1", "T2"))) == [
        (COMM, ("EQP-A1",), ("T1",)), (COMM, ("EQP-A1",), ("T2",)),
        (COMM, ("EQP-A2",), ("T1",)), (COMM, ("EQP-A2",), ("T2",)),
    ]


def test_same_target_and_period_is_counted_once() -> None:
    question = "EQP-A1의 어제 통신 건수를 보여 주고 마지막 통신 시각도 알려 줘"
    rows = (row("EQP-A1의 어제", COMM, "EQP-A1"), row("마지막 통신 시각", COMM, "EQP-A1"))
    assert counted(question, *rows) == [(COMM, ("EQP-A1",), ())]


def test_period_is_ignored_for_features_without_one() -> None:
    question = "어제와 오늘 EQP-A1의 연결 상태"
    assert counted(question, row(question, "connection", "EQP-A1", times=("T1", "T2"))) == [("connection", ("EQP-A1",), ())]


def test_target_is_ignored_for_features_without_one() -> None:
    # 권한 코드를 설비 이름으로 적은 실제 답입니다(TC-0108). 내 권한 조회는 대상을 받지 않습니다.
    question = "제 권한 목록에서 EQP_READ나 DLQ_READ 중 부여된 코드만 보여 줘"
    assert counted(question, row("제 권한 목록에서", "permissions", "EQP_READ", "DLQ_READ")) == [("permissions", (), ())]


def test_period_from_an_earlier_result_replaces_the_named_one() -> None:
    question = "어제 EQP-A1의 마지막 통신 시각을 찾고 그때부터 DLQ를 보여 줘"
    rows = (row("어제 EQP-A1의", COMM, "EQP-A1", times=("T1",)), row("그때부터 DLQ", "dlq", "EQP-A1", times=("T1", "앞결과")))
    assert counted(question, *rows) == [(COMM, ("EQP-A1",), ("T1",)), ("dlq", ("EQP-A1",), ("앞결과",))]


def test_earlier_read_in_the_same_row_is_its_own_need() -> None:
    # 앞 조회와 그 결과로 정하는 뒤 조회를 한 항목에 적은 답입니다(TC-0784).
    question = "오늘 EQP-A1의 마지막 통신 시각을 찾고 그 뒤 10분 동안 통신 건수를 세 줘"
    assert counted(question, row(question, COMM, "EQP-A1", times=("T1", "앞결과"))) == [
        (COMM, ("EQP-A1",), ("T1",)), (COMM, ("EQP-A1",), ("앞결과",)),
    ]
    # 다른 대상이라도 앞에서 이미 읽은 기간은 앞결과의 기준일 뿐입니다.
    question = "EQP-A1이 오늘 마지막으로 통신한 시각 뒤에 EQP-A2 DLQ에 쌓인 거 보여 줘"
    rows = (row("EQP-A1이 오늘", COMM, "EQP-A1", times=("T1",)), row("EQP-A2 DLQ에", "dlq", "EQP-A2", times=("T1", "앞결과")))
    assert counted(question, *rows) == [(COMM, ("EQP-A1",), ("T1",)), ("dlq", ("EQP-A2",), ("앞결과",))]


def settled(question: str, *rows: ReadNeed) -> tuple[CountedNeed, ...]:
    return settle(analyze_text(question, TC, SEOUL, REFERENCE), context(), rows, TC)


@pytest.mark.parametrize(("calc", "kind"), [("비교", OperationKind.COMPARE), ("합계", OperationKind.SUM),
                                             ("차이", OperationKind.DIFFERENCE)])
def test_registered_calculation_is_one_need_with_its_operands(calc: str, kind: OperationKind) -> None:
    question = f"EQP-A1과 EQP-A2의 어제 통신 건수를 {calc}해 줘"
    need, = settled(question, row(question, COMM, "EQP-A1", "EQP-A2", calc=calc))
    assert need.source.calculation == kind
    assert need.operands == {("EQP-A1", None), ("EQP-A2", None)}


def test_calculation_absorbs_the_values_it_uses() -> None:
    # TC-0244: 각 건수와 그 합계는 요구 하나입니다.
    question = "EQP-A1과 EQP-A2의 어제 통신 건수를 각각 보여 주고 합계도 알려 줘"
    rows = (row("EQP-A1과 EQP-A2의", COMM, "EQP-A1", "EQP-A2"), row("합계도 알려 줘", COMM, "EQP-A1", "EQP-A2", calc="합계"))
    need, = settled(question, *rows)
    assert need.operands == {("EQP-A1", None), ("EQP-A2", None)}
    # 계산이 먼저 적히고 각 값이 뒤에 다시 적혀도 하나입니다.
    assert len(settled(question, *reversed(rows))) == 1


def test_difference_from_a_new_period_keeps_the_earlier_needs() -> None:
    # TC-0784: 앞 결과 뒤 10분의 건수와, 아직 읽지 않은 기준 구간의 차이입니다.
    question = "어제 EQP-A1의 마지막 통신 시각을 찾고 그 뒤 10분 통신 건수를 세고 13시부터 10분과 몇 건 차이인지 알려 줘"
    rows = (row("어제 EQP-A1의", COMM, "EQP-A1", times=("T1",)), row("그 뒤 10분", COMM, "EQP-A1", times=("앞결과",)),
            row("13시부터 10분과", COMM, "EQP-A1", times=("T2",), calc="차이"))
    needs = settled(question, *rows)
    assert [need.times for need in needs] == [("T1",), ("앞결과",), ("T2",)]
    assert [bool(need.operands) for need in needs] == [False, False, True]


def test_calculation_between_different_units_is_out_of_scope() -> None:
    # TC-0237: 시각에서 건수를 뺄 수 없습니다.
    question = "어제 EQP-A1의 마지막 통신 시각과 EQP-A2의 통신 건수를 보여 주고 두 값을 빼 줘"
    rows = (row("어제 EQP-A1의", COMM, "EQP-A1"), row("EQP-A2의 통신 건수", COMM, "EQP-A2"),
            row("두 값을 빼 줘", COMM, "EQP-A1", "EQP-A2", calc="차이"))
    expected = [(COMM, ("EQP-A1",), ()), (COMM, ("EQP-A2",), ()), ("OUT_OF_SCOPE", (), ())]
    assert counted(question, *rows) == expected
    # 두 대상을 한 항목에 적은 답도 대상마다 물은 값을 봅니다.
    together = row("어제 EQP-A1의 마지막 통신 시각과 EQP-A2의 통신 건수를 보여 주고", COMM, "EQP-A1", "EQP-A2")
    assert counted(question, together, rows[-1]) == expected


@pytest.mark.parametrize("calc", ["합계", "차이"])
def test_unregistered_calculation_is_out_of_scope(calc: str) -> None:
    question = f"EQP-A1과 EQP-A2의 등록 포트 {calc}를 구해 줘"
    assert counted(question, row(question, "registration", "EQP-A1", "EQP-A2", calc=calc)) == [("OUT_OF_SCOPE", (), ())]


def test_unregistered_comparison_reads_each_value() -> None:
    question = "EQP-A1과 EQP-A2의 등록 포트를 비교해 줘"
    assert counted(question, row(question, "registration", "EQP-A1", "EQP-A2", calc="비교")) == [
        ("registration", ("EQP-A1",), ()), ("registration", ("EQP-A2",), ()),
    ]
    # 다른 시스템은 그 시스템에 등록된 계산만 씁니다.
    question = "DEVICE-A와 DEVICE-B의 어제 통신 건수를 비교해 줘"
    assert counted(question, row(question, COMM, "DEVICE-A", "DEVICE-B", calc="비교"), system="header") == [
        (COMM, ("DEVICE-A", "DEVICE-B"), ()),
    ]


@pytest.mark.parametrize("intent", ["OUT_OF_SCOPE", "UNSUPPORTED"])
def test_consecutive_refusals_are_one_need(intent: str) -> None:
    question = "가계부에 식비를 더하고 달력에 일정을 넣어 줘"
    need, = settled(question, row("가계부에 식비를", intent), row("달력에 일정을", intent))
    assert need.intent == intent
    assert need.source.span is not None and need.source.span.text(question) == question
    # 사이에 다른 요구가 있으면 각각 답합니다.
    question = "가계부에 식비를 더하고 EQP-A1의 등록 IP를 보여 준 뒤 달력에 일정을 넣어 줘"
    rows = (row("가계부에 식비를", intent), row("EQP-A1의 등록", "registration", "EQP-A1"), row("달력에 일정을", intent))
    assert [need.intent for need in settled(question, *rows)] == [intent, "registration", intent]


@pytest.mark.parametrize(("first", "second", "expected"), [
    # 앞 구절에 이름만 있으면 한 번 물은 것입니다(TC-0360, TC-0637).
    ("데모 시나리오와", "모델에 정의한 Flow는 각각 무엇을 기술하나요?", ["explain"]),
    ("모델의 메시지 정의 화면과", "통신 로그 화면에서 각각 무엇을 볼 수 있는지 알려 줘", ["explain"]),
    # 앞 구절에서 이미 물었으면 따로 셉니다.
    ("데모를 실행하는 방법과", "모델 Flow를 여는 메뉴를 알려 줘", ["explain", "explain"]),
    ("상태값이 무슨 뜻인지와", "모델 Flow를 여는 메뉴를 알려 줘", ["explain", "explain"]),
])
def test_two_names_in_one_question_are_one_need(first: str, second: str, expected: list[str]) -> None:
    rows = (row(first, "explain"), row(second, "explain"))
    assert [intent for intent, _, _ in counted(f"{first} {second}", *rows)] == expected


def test_documents_with_different_topics_stay_separate() -> None:
    # TC-0730, TC-0821
    question = "DLQ 화면을 여는 방법과 배포를 되돌리는 방법을 알려 줘"
    rows = (row("DLQ 화면을 여는", "howTo"), row("배포를 되돌리는", "howTo"))
    assert [need.intent for need in settled(question, *rows)] == ["howTo", "howTo"]
