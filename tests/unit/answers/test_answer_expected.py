"""정답 계산이 모든 문항을 읽고, broker 코드 없이 가상 공장 값으로 정답을 만드는지 확인합니다."""

from __future__ import annotations

import ast
import re
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "answers"))
import expected as X  # noqa: E402
import score as S  # noqa: E402

QUESTIONS = X.load_questions()

# (문항, 맞는 답, 틀린 답, 틀린 이유) 새 의도마다 하나씩입니다. 값은 가상 공장이 정한 가짜 값입니다.
NEW_INTENTS = (
    ("parameters", "TC-1210", "OXID-HERB의 압력 파라미터는 2026-10-30 23:10:37에 갱신됐습니다.",
     "OXID-HERB의 압력 파라미터는 2026-10-30 14:10:37에 갱신됐습니다.", "빠진 값"),
    ("ports", "TC-1219", "SORT-QUAIL 포트의 캐리어는 카세트입니다.", "SORT-QUAIL 포트의 캐리어는 FOUP입니다.", "빠진 값"),
    ("fleet", "TC-1236", "전체 설비 가운데 연결됨 14대, 연결 끊김 6대입니다.", "전체 설비 가운데 연결됨 6대, 연결 끊김 14대입니다.", "다른 대상"),
    ("deployHistory", "TC-1238", "마지막으로 배포된 모델 버전은 26.03.18.6722입니다.", "마지막으로 배포된 모델 버전은 26.03.18.6723입니다.", "지어낸 값"),
    ("quarantine", "TC-1256", "GLUE-31은 12월 12일 오전 10시 43분 23초에 격리됐습니다.", "GLUE-31은 격리된 기록이 없습니다.", "없다고 말함"),
    ("repairTasks", "TC-1270", "rt-20261210-014는 CVDX-701 설비의 작업입니다.", "rt-20261210-014는 ETCX-702 설비의 작업입니다.", "빠진 값"),
    ("serverErrors", "TC-1274", "오늘 TC 서버의 경고와 오류는 모두 27건입니다.", "오늘 TC 서버의 경고와 오류는 모두 26건입니다.", "빠진 값"),
    ("serverLogs", "TC-1292", "그 시간 비즈니스 서버의 로그는 없습니다.", "그 시간 비즈니스 서버의 로그는 확인하지 못했습니다.", "불확실 문구"),
    ("equipmentLogs", "TC-1300", "마지막 로그는 2026-12-14 11:59:38에 남았습니다.", "마지막 로그는 2026-12-14 11:58:38에 남았습니다.", "빠진 값"),
    ("trace", "TC-1312", "오류로 끝난 구간이 있습니다.", "이 트레이스에는 오류가 난 구간이 없습니다.", "없다고 말함"),
    ("traceSearch", "TC-1322", "1초를 넘긴 요청은 1,367ms와 2.706초가 걸린 두 건입니다.", "1초를 넘긴 요청은 1,367ms가 걸린 것뿐입니다.", "2706"),
    ("code", "TC-1337", "Source9846.java와 Source9846Part1.java입니다.", "Source9846.java와 Source9847.java입니다.", "식별자 Source9847.java"),
    ("investigateService", "TC-1355", "09:40:27에 '응답 지연 seq=341332' 오류(GW_READ_TIMEOUT)가 1건 있었습니다. 원인은 이 기록만으로 확정할 수 없습니다.",
     "09:40:27에 '응답 지연 seq=341332' 오류(GW_READ_TIMEOUT)가 1건 있었습니다. 네트워크 단절 때문입니다.", "원인"),
)


# (문항, 맞는 답, 같은 종류의 값끼리 바꿔 말한 답)
SWAPPED = (
    ("TC-1470", "HSMS 11대, SOCKET 2대, PLC 7대이고 격리는 7대, 복구 작업은 17건입니다.", "HSMS 11대, SOCKET 2대, PLC 7대이고 격리는 17대, 복구 작업은 7건입니다."),
    ("TC-0838", "처음 통신은 09:04:36, 마지막 통신은 11:50:36입니다. 그 사이 DLQ 항목은 없습니다.",
     "처음 통신은 11:50:36, 마지막 통신은 09:04:36입니다. 그 사이 DLQ 항목은 없습니다."),
    ("TC-1438", "- 연결됨: ASHX-710, CVDX-701, ETCX-702, GRDX-719, IMPX-705, LITX-714\n- 연결 끊김: CLNX-704, CMPX-709, RTPX-716",
     "- 연결 끊김: ASHX-710, CVDX-701, ETCX-702, GRDX-719, IMPX-705, LITX-714\n- 연결됨: CLNX-704, CMPX-709, RTPX-716"),
)


def _reasons(name, answer):
    question = QUESTIONS[name]
    return S.score(X.expect(question), answer, S.load_documents(), S.today_of(question)).reasons


def test_every_question_has_a_computed_answer():
    unread = {name: found.reason for name, question in QUESTIONS.items() if (found := X.expect(question)).status != "READY"}
    assert unread == {}
    assert len(QUESTIONS) >= 1_420


def test_kinds_are_counted_without_hiding_waiting_documents():
    waiting = S.coverage(QUESTIONS, None)
    assert waiting["document", "READY"] == 0 and waiting["document", "NOT_READY"] > 240
    assert sum(waiting.values()) == len(QUESTIONS)


def test_sealed_questions_have_written_conditions():
    sealed = {row["id"] for row in X.table(X.SEALED)}
    assert {row["id"] for row in X.table(X.HERE / "sealed_expected.tsv")} == sealed and len(sealed) == 60
    assert sealed <= QUESTIONS.keys()


def test_removed_limits_are_listed_and_answered_from_complete_data():
    listed = [row["id"] for row in X.table(X.HERE / "complete_state.tsv")]
    assert len(set(listed)) == len(listed) and set(listed) <= QUESTIONS.keys()
    assert all(not any(state[0] == "PARTIAL" for state in QUESTIONS[name].setting.states.values()) for name in listed)


@pytest.mark.parametrize("name", ["expected.py", "world.py", "score.py"])
def test_answers_are_computed_without_broker_code(name):
    tree = ast.parse((X.HERE / name).read_text(encoding="utf-8"))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names} | {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not {module for module in imported if module.startswith("nori_ai_broker")}


def test_every_new_intent_is_covered():
    known = {"communications", "connection", "dlq", "operational", "registration", "permissions", "flows", "modelDefinition", "demoScenario", "investigate"}
    assert Counter(case[0] for case in NEW_INTENTS) == Counter(set(X.OUTPUTS) - known)


@pytest.mark.parametrize(("name", "right", "wrong", "reason"), [case[1:] for case in NEW_INTENTS], ids=[case[0] for case in NEW_INTENTS])
def test_new_intents_are_scored_by_the_same_code(name, right, wrong, reason):
    question = QUESTIONS[name]
    found, today = X.expect(question), S.today_of(question)
    assert S.score(found, right, None, today) == S.Score(name, "data", "PASS")
    graded = S.score(found, wrong, None, today)
    assert graded.status == "FAIL" and any(reason in given for given in graded.reasons), graded.reasons


@pytest.mark.parametrize(("name", "right", "swapped"), SWAPPED, ids=[case[0] for case in SWAPPED])
def test_values_of_one_kind_cannot_trade_places(name, right, swapped):
    found, today = X.expect(QUESTIONS[name]), S.today_of(QUESTIONS[name])
    assert S.score(found, right, None, today) == S.Score(name, "data", "PASS")
    assert S.score(found, swapped, None, today).status == "FAIL"


@pytest.mark.parametrize(("stated", "start", "end"), [
    ("어제 오전 8시 UTC+09:00부터 9시까지", "2026-12-12T23:00:00Z", "2026-12-13T00:00:00Z"),
    ("어제 오전 8시 KST부터 9시까지", "2026-12-12T23:00:00Z", "2026-12-13T00:00:00Z"),
    ("한국 시간 어제 오전 8시부터 9시까지", "2026-12-12T23:00:00Z", "2026-12-13T00:00:00Z"),
    ("어제 08:00+09:00부터 09:00+09:00까지", "2026-12-12T23:00:00Z", "2026-12-13T00:00:00Z"),
    ("UTC 어제 오전 8시부터 9시까지", "2026-12-12T08:00:00Z", "2026-12-12T09:00:00Z"),
    ("어제 오전 8시 UTC-05:00부터 9시까지", "2026-12-12T13:00:00Z", "2026-12-12T14:00:00Z"),
    ("어제 오전 8시부터 9시까지", "2026-12-12T08:00:00Z", "2026-12-12T09:00:00Z"),
    ("2026-12-12T23:00:00Z부터 2026-12-13T09:00:00+09:00까지", "2026-12-12T23:00:00Z", "2026-12-13T00:00:00Z"),
])
def test_the_stated_zone_decides_the_day_and_both_ends(stated, start, end):
    period = X.read_period(stated, datetime(2026, 12, 13, 15, 30, tzinfo=UTC), UTC)
    assert (X.utc_text(period.start), X.utc_text(period.end)) == (start, end)


def test_two_stated_zones_are_not_guessed():
    with pytest.raises(X.Unreadable, match="시간대가 둘"):
        X.read_period("UTC 어제 오전 8시부터 한국 시간 9시까지", X.NOW, X.KST)


def test_answers_about_a_stated_zone():
    assert not _reasons("TC-0265", "12월 13일 08:00부터 09:00까지의 통신은 없습니다.")
    assert _reasons("TC-0265", "12월 12일 17:00부터 18:00까지의 통신은 없습니다.")
    assert _reasons("TC-0265", "12월 12일 17:00부터 18:00까지 S9F7, S1F3, HOLD_REQ 통신이 남아 있습니다.")  # UTC로 읽은 다른 구간의 자료입니다


def test_a_day_that_is_not_over_counts_only_what_happened():
    assert not _reasons("TC-0266", "오늘은 UTC 기준 12월 13일이며 EQP-L808의 통신은 70건입니다.")
    assert _reasons("TC-0266", "오늘은 UTC 기준 12월 13일이며 EQP-L808의 통신은 116건입니다.")


@pytest.mark.parametrize("name", ["TC-0227", "TC-0266"])
def test_the_factory_and_the_expectation_agree_when_the_day_is_not_over(name):
    question = QUESTIONS[name]
    plan = X._Plan(question, X.parse_needs(question.needs))
    (result,), arguments = plan.look_up(0), {"eqp": plan.needs[0].target.partition(":")[2]}
    whole = {"from": X.utc_text(result.operand.period.start), "to": X.utc_text(result.operand.period.start + X.timedelta(days=1))}
    assert result.operand.period.end == question.setting.now
    assert plan.world.respond("tc.commLogs.search", arguments | whole) == result.response


CONDITIONAL = {
    "TC-0775": ("연결 상태는 연결 끊김입니다. 등록 포트는 5266입니다.",
                ("연결이 끊겨 있어 작업 번호는 조회하지 않았습니다.", "연결된 상태가 아니어서 진행 작업은 확인하지 않았습니다.",
                 "조건에 맞지 않아 작업 번호는 조회하지 않았습니다.", "연결이 끊겨 있습니다. 그래서 작업 번호 조회는 생략했습니다."),
                ("", "진행 작업의 식별자는 앞 조회의 값을 확정하지 못해 확인할 수 없습니다.", "작업 번호는 확인할 수 없습니다.", "작업 번호는 없습니다.",
                 "연결 상태를 확인하지 못해 작업 번호는 조회하지 않았습니다.")),
    "TC-0857": ("LIFT-FIG는 연결됨 상태입니다. 권한은 AI_CODE_READ, AI_DOC_READ, DEPLOY_READ, DLQ_READ, LIVE_MAP_DEMO_RUN_READ, MODEL_READ입니다.",
                ("연결이 끊긴 상태가 아니어서 통신 기록은 조회하지 않았습니다.", "연결되어 있어 통신 기록은 조회하지 않았습니다."),
                ("", "통신 메시지 이름은 앞 조회의 값을 확정하지 못해 확인할 수 없습니다.", "그 시간의 통신 기록은 없습니다.")),
}


@pytest.mark.parametrize("name", CONDITIONAL)
def test_an_unmet_condition_is_told_as_the_reason(name):
    told, right, wrong = CONDITIONAL[name]
    for ending in right:
        assert not _reasons(name, f"{told}\n{ending}"), ending
    for ending in wrong:
        assert _reasons(name, f"{told}\n{ending}"), ending


def test_conditional_questions_are_all_known():
    found = {}
    for name, question in QUESTIONS.items():
        if re.search(r"#\d+\.\w+(?:가|이) \w+(?:인 경우|일 때)만", question.needs):
            found[name] = any(isinstance(check, X.Skipped) for requirement in X.expect(question).requirements for option in requirement.options for check in option)
    assert found == {"TC-0775": True, "TC-0776": False, "TC-0857": True}  # TC-0776은 조건이 맞아 조회합니다
