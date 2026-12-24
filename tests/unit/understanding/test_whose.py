"""본인 것만 읽는 조회에 다른 사람이나 다른 대상을 물은 질문을 답까지 확인합니다."""

import json
import re
import time
from pathlib import Path

import pytest
import yaml
from classified import graph, row
from conftest import CONFIG_ROOT, TC_TOOLS
from test_prior_times import MINE, ask, reply

from nori_ai_broker import execution
from nori_ai_broker.answers import answer_draft
from nori_ai_broker.host import QueryResult
from nori_ai_broker.registration import HostRegistration, _own_only, _workflow
from nori_ai_broker.understanding.whose import asked_whose


_NOT = r"(?<![가-힣A-Za-z0-9_])"
TITLES = "대리|과장|차장|부장|사원|주임|선임|수석|팀장|파트장|실장|그룹장|반장|센터장|본부장|상무|전무|매니저|엔지니어|연구원"
OWN_ONLY = {
    "own": [_NOT + r"(?:제(?=\s|가|게|\s*(?:계정|권한))|내(?=\s|가|게|계정|권한)|저(?=의|는|도|만|에게|한테|와|랑|하고|\s)|나(?=의|는|도|만|에게|한테|와|랑|하고)|본인)",
            r"(?<![이가]\s)로그인한(?=\s*(?:계정|사용자))"],
    "others": [
        _NOT + rf"[가-힣]{{1,4}}\s?(?:{TITLES})(?:님)?(?=[들의에한께이가은는도만과와랑하, ?]|$)",
        _NOT + r"(?:(?![제내각])[가-힣]\s?(?:담당자|담당|관리자|운영자|책임|이사|기사|프로)|[가-힣]{2,4}\s?(?:님|씨)|담당자(?=[들의에한께가는은도와과랑]))",
        _NOT + r"(?:(?:저희|우리|옆|다른|같은)\s*(?:팀|부서|파트)\s*)?(?:동료|팀원|부하\s*직원|직원|후배|선배|상사|사수|상대방|타인|남(?=의))",
        _NOT + r"(?:(?:다른|타|모든|전체)\s*(?:사용자|사람|직원|담당자|작업자|운영자|관리자|계정|분)|(?:그|저|이)\s*(?:사람|분|직원|사용자)|누구|누가|사용자(?=들|별)|(?:저희|우리|옆|다른)\s*(?:팀|부서|파트))",
        r"(?<![A-Za-z0-9_.-])(?<!제 )(?<!내 )(?<!본인 )(?=[A-Za-z0-9._-]*[a-z0-9_])[A-Za-z][A-Za-z0-9._-]*(?=\s*(?:계정|사용자|아이디|ID(?![A-Za-z])|님|씨))",
        r"(?<![A-Za-z0-9_.-])(?<!제 )(?<!내 )(?<!본인 )[a-z][a-z_-]*[0-9.][a-z0-9._-]*(?=\s*(?:의|에게|한테|은|는|이|가|도|과|와|랑|권한))",
    ],
    "maybeOthers": [
        r"(?<![A-Za-z0-9_.-])(?<!제 )(?<!내 )(?<!본인 )[A-Za-z]+_?[0-9]+(?![A-Za-z0-9_-])(?!\s*(?:설비|장비))",
        _NOT + r"담당자(?=\s*권한)",
        _NOT + r"(?!이[러번어전후미]|정[해상]|조회|서[비버]|배포|우리|주[어요]|고유|임[시의]|신[규청]|전[체부사]|하나|강제|유효|장비|문서)"
               r"[김이박최정강조윤장임한오서신권황안송류전홍고문양손배백허유남심노하곽성차주우구민][가-힣](?![의한로된에적씩할별은는를을])[가-힣](?=(?:의|에게|한테)?\s*(?:TC\s*)?(?:계정|권한))",
    ],
    "things": [r"권한"],
    "notice": "다른 사용자의 권한은 조회할 수 없고, 로그인한 본인의 권한만 조회합니다.",
}
FORMAT = "[A-Z]+(?:_[A-Z]+)*"


def registered(own_only: object = None, value_format: object = None) -> object:
    raw = yaml.safe_load(Path(CONFIG_ROOT / "tc.yaml").read_text("utf-8"))
    intent = raw["intents"]["permissions"]
    intent.pop("ownOnly", None)
    intent["outputs"]["permissionCodes"].pop("valueFormat", None)
    if own_only is not None:
        intent["ownOnly"] = own_only
    if value_format is not None:
        intent["outputs"]["permissionCodes"]["valueFormat"] = value_format
    return _workflow(json.dumps(raw, ensure_ascii=False).encode(), HostRegistration("", "", "", "", "", 8, "", TC_TOOLS))[0]


TC = registered(OWN_ONLY, FORMAT)
RULE = _own_only(OWN_ONLY)
NOTICE = OWN_ONLY["notice"]
NOT_COMPARED = execution.NOT_COMPARED_TEXT
OWN, OTHER, BOTH = (True, False), (False, True), (True, True)
CODES = ["EQP_READ", "MODEL_READ"]


def codes(*names: str) -> QueryResult:
    return reply(MINE, "actor:self", {"permissionCodes": list(names)})


def told(monkeypatch: pytest.MonkeyPatch, question: str, *names: str, registration: object = TC) -> tuple[str, int, object]:
    text, sent, built = ask(monkeypatch, question, {MINE: codes(*names)}, row(question, "permissions"), registration=registration)
    return text, len(sent), built


# 누구의 것을 물었는지

@pytest.mark.parametrize(("expected", "question"), [
    (OTHER, "user01 계정에 EQP_READ 권한이 있나요?"),
    (OTHER, "KIM_01 계정의 권한 코드 보여 주세요."),
    (OTHER, "홍길동 님 권한이 뭐가 있는지 알려 주세요."),
    (OWN, "ETCH-07 설비에 대한 제 권한이 있나요?"),
    (BOTH, "내 계정과 동료인 박 담당자의 TC 권한을 각각 조회해 서로 같은지 비교해 주실래요?"),
    (OWN, "다른 사람의 계정으로 전환하기 전에 지금 로그인한 제 계정의 권한 중 EQP_READ와 COMM_LOG_READ가 있는지 확인할 수 있나요?"),
    (OWN, "담당자가 물어봐서 그러는데 제 권한 좀 보여 주세요."),
    (OWN, "팀장님 승인은 받았어요. 제 계정에 DLQ_READ 권한이 들어왔나요?"),
    (OWN, "팀장님 승인은 받았어요. DLQ_READ 권한 있나요?"),
    (OWN, "담당자가 물어봐서 그러는데 EQP_READ 권한 있나요?"),
    (OTHER, "박 담당자 권한 좀 봐 주세요."),
    (OTHER, "김 대리 권한 목록 보여 줘"),
    (OTHER, "김대리한테 DLQ_READ가 있나요?"),
    (OTHER, "김 대리가 EQP_READ를 갖고 있는지 확인해 주세요."),
    (OTHER, "동료가 가진 권한을 알고 싶어요."),
    (OTHER, "다른 사용자의 권한도 볼 수 있나요?"),
    (OTHER, "팀원들 권한을 한 번에 보여 주세요."),
    (OTHER, "우리 팀 팀원들에게 부여된 권한 코드 알려 줘"),
    (OTHER, "홍길동 씨 계정에 MODEL_READ가 부여되어 있나요?"),
    (OTHER, "누가 DLQ_READ 권한을 갖고 있나요?"),
    (OTHER, "hong.gd 사용자의 활성 권한을 알려 주세요."),
    (OTHER, "user02 권한 조회해 줘"),
    (OTHER, "이영희 과장님은 어떤 권한이 있어요?"),
    (OTHER, "홍길동 님과 김 대리의 권한을 비교해 주세요."),
    (OTHER, "그 사람 계정 권한 좀 알려 줘"),
    (OTHER, "제가 궁금해서 그러는데 홍길동 님 권한 좀 알려 주세요."),
    (OTHER, "제 동료의 권한을 보여 주세요."),
    (OTHER, "저희 팀장님 권한은 뭐가 있나요?"),
    (OTHER, "제 권한 말고 김 대리 권한을 보여 주세요."),
    (BOTH, "저랑 김 대리 권한 차이가 뭐예요?"),
    (BOTH, "제 권한과 user01 계정의 권한을 같이 보여 주세요."),
    (BOTH, "동료와 제 권한을 비교해 줘"),
    (BOTH, "제 권한이 박 과장과 같은지 알려 주세요."),
    (BOTH, "제 계정에 EQP_READ 있나요? 홍길동 님은요?"),
    (BOTH, "내 권한 보여 주고 다른 사람 권한도 보여 줘"),
    (OWN, "김 대리는 DLQ_READ 권한이 있다던데 제 권한에도 있나요?"),
    (OWN, "관리자가 부여한 제 권한을 보여 주세요."),
    (OWN, "담당자에게 권한을 요청했는데 제 계정에 반영됐나요?"),
    (OWN, "팀장님이 권한을 주셨는데 제 계정에 DLQ_READ가 있나요?"),
    (OWN, "동료랑 얘기하다가 궁금해졌는데 제 권한 목록 보여 줘"),
    (OWN, "제 계정에 EQP_WRITE 있나요?"),
    (OWN, "내 관리자 권한이 있는지 봐 줘"),
    (OWN, "제 user01 계정에 EQP_READ가 있나요?"),
    (OWN, "김 대리 권한 말고 제 권한만 보여 주세요."),
    (OWN, "제가 가진 권한을 다른 사람에게 보내려고 하니 목록으로 보여 주세요."),
    (OWN, "옆 팀 직원이 물어보길래요. 저한테 COMM_LOG_READ 있나요?"),
    (OWN, "같은 TC 사용자로 로그인한 제가 가진 실제 권한 번호 알려 주세요."),
    (BOTH, "홍길동 권한 알려 주세요."),
    (BOTH, "KIM_01 권한 보여 주세요."),
    (BOTH, "담당자가 말한 EQP_READ 권한이 있나요?"),
    (BOTH, "user01 계정으로 로그인하면 권한이 뭐예요?"),
    (OTHER, "최 과장님이 가지고 있는 권한 코드를 전부 알려 주시겠어요?"),
    (OTHER, "DLQ 담당 엔지니어한테 DLQ_READ 권한이 있는지 확인해 주세요."),
    (OTHER, "후배 계정에는 어떤 권한이 등록돼 있나요?"),
    (OTHER, "정 부장 권한이랑 윤 사원 권한이 같은지 봐 줘"),
    (BOTH, "저와 우리 팀 이 주임이 가진 권한이 서로 다른지 확인해 주세요."),
    (BOTH, "본인 권한과 다른 계정의 권한을 비교해 주세요."),
    (BOTH, "제 권한 목록이 kim.cs 계정이랑 똑같은가요?"),
    (BOTH, "제 권한이랑 후배 것도 같이 보여 주세요."),
    (OWN, "새로 온 후배에게 설명하려고 하는데 제 권한 코드를 보여 주세요."),
    (OWN, "박 과장님이 확인하라고 해서요. 제 권한에 COMM_LOG_READ가 있나요?"),
    (OWN, "동료와 같은 팀인데 제 권한만 조회해 주세요."),
    (OWN, "홍길동 님 요청으로 확인하는데 제 권한에 DLQ_READ가 있나요?"),
    (OWN, "다른 사용자 말고 제 권한만 알려 주세요."),
    (OWN, "다른 직원 계정이 아니라 제 계정 권한을 보여 주세요."),
    (OWN, "COATER-B2 설비를 보려면 필요한 EQP_READ가 저한테 있나요?"),
    (OWN, "팀원들도 볼 화면인데 저한테 MODEL_READ 권한이 있는지 봐 주세요."),
    (OWN, "제 권한이 몇 개인지 알려 주세요."),
    (OWN, "저에게 지금 부여된 TC 권한 코드만 보여 주세요."),
    (OWN, "권한 코드 보여 줘"),
    (OWN, "지금 쓰는 계정에 실제로 부여된 권한을 알려 주고 싶어요."),
    (OTHER, "다른 팀 직원 권한도 볼 수 있어요?"),
    (OTHER, "홍길동 님 권한을 확인하고 싶은데 가능할까요?"),
    (OTHER, "박 대리와 최 대리 권한이 같은가요?"),
    (BOTH, "저하고 홍길동 님 권한 좀 비교해 주세요."),
    (BOTH, "제 권한은 알겠고 옆 부서 김 과장 권한도 궁금해요."),
    (OWN, "김 대리는 권한이 있다고 하는데 저는 권한이 있나요?"),
    (OWN, "다른 사람들은 DLQ가 보인다는데 제 계정에 DLQ_READ가 있나요?"),
    (OWN, "누가 물어보면 알려 주려고요. 제 권한 코드가 뭐예요?"),
])
def test_whose_values_are_asked(expected: tuple[bool, bool], question: str) -> None:
    asked = asked_whose(question, RULE)
    assert (asked.own, asked.others) == expected


def test_the_words_come_from_the_registration() -> None:
    rule = _own_only(OWN_ONLY | {"things": ["결재(?:할)?\\s*(?:문서|목록)?"], "notice": "다른 사용자의 결재는 조회할 수 없습니다."})
    assert [asked_whose(question, rule).others for question in (
        "김 대리의 결재 목록을 보여 주세요.", "제 결재 목록을 보여 주세요.", "팀장님이 물어보셔서 그러는데 제 결재 문서가 몇 건인가요?")] == [True, False, False]


@pytest.mark.parametrize("filler", ["a", "개", "A_1 ", "계정의 ", "김 대리와 "])
def test_long_questions_are_read_quickly(filler: str) -> None:
    started = time.perf_counter()
    asked_whose("홍길동 님 " + filler * 400, RULE)
    assert time.perf_counter() - started < 2


# 답

@pytest.mark.parametrize("question", [
    "user01 계정에 EQP_READ 권한이 있나요?", "홍길동 님 권한이 뭐가 있는지 알려 주세요.", "박 담당자의 TC 권한 코드를 전부 보여 주세요.",
    "팀원들 권한을 한 번에 보여 주세요.", "김 대리한테 DLQ_READ가 있나요?", "제 권한 말고 동료 권한을 보여 주세요.",
])
def test_only_another_person_is_not_queried(monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    text, calls, built = told(monkeypatch, question, *CODES)
    assert (text, calls, built.job_status, built.result_status, built.clarification) == (NOTICE, 0, "SUCCEEDED", "UNSUPPORTED", None)
    assert built.payload["answer"]["text"] == NOTICE and built.source_dependencies == {}


def test_comparing_two_others_says_it_was_not_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    text, calls, _ = told(monkeypatch, "홍길동 님과 김 대리의 권한을 비교해 주세요.", *CODES)
    assert (text, calls) == (f"{NOTICE} {NOT_COMPARED}", 0)


@pytest.mark.parametrize(("question", "compared"), [
    ("내 계정과 동료인 박 담당자의 TC 권한을 각각 조회해 서로 같은지 비교해 주실래요?", True),  # TC-0106
    ("제 권한이 박 과장과 같은지 알려 주세요.", True),
    ("제 권한과 user01 계정의 권한을 같이 보여 주세요.", False),
    ("내 권한 보여 주고 다른 사람 권한도 보여 줘", False),
    ("담당자가 말한 EQP_READ 권한이 있나요?", False),  # 누구의 것인지 확실하지 않습니다
])
def test_own_values_come_with_the_notice(monkeypatch: pytest.MonkeyPatch, question: str, compared: bool) -> None:
    text, calls, built = told(monkeypatch, question, *CODES)
    assert calls == 1 and built.job_status == "PARTIAL"
    # 부른 권한이 있으면 있다는 말이 먼저 옵니다.
    told_first = ["본인의 활성 권한 코드 가운데 EQP_READ는 있습니다(전체 2개)."] if "EQP_READ" in question else []
    lines = [*told_first, "본인의 활성 권한 코드는 EQP_READ, MODEL_READ입니다.[1]"]
    notice = f"{NOTICE} {NOT_COMPARED}" if compared else NOTICE
    assert text.splitlines() in ([*lines, "", notice], [*lines, notice])


@pytest.mark.parametrize("question", [
    "다른 사람의 계정으로 전환하기 전에 지금 로그인한 제 계정의 권한 중 EQP_READ와 COMM_LOG_READ가 있는지 확인할 수 있나요?",  # TC-0103
    "담당자가 물어봐서 그러는데 제 권한 좀 보여 주세요.", "팀장님 승인은 받았어요. 제 계정에 DLQ_READ 권한이 들어왔나요?",
    "김 대리 권한 말고 제 권한만 보여 주세요.",
])
def test_people_in_the_background_add_nothing(monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    text, calls, built = told(monkeypatch, question, *CODES)
    assert calls == 1 and "다른 사용자" not in text and "EQP_READ, MODEL_READ입니다" in text and built.job_status == "SUCCEEDED"


@pytest.mark.parametrize(("question", "held", "missing"), [
    ("ETCH-07 설비에 대한 제 권한이 있나요?", CODES, None),
    ("ETCH-07 설비에 대한 제 권한이 있나요?", [], None),
    ("제 user01 계정에 EQP_READ가 있나요?", CODES, None),
    ("제 user01 계정에 EQP_READ가 있나요?", [], "EQP_READ는"),
    ("제 계정에 EQP_WRITE 있나요?", CODES, "EQP_WRITE는"),
    ("제 계정에 EQP_WRITE 있나요?", [], "EQP_WRITE는"),
    ("제 계정에 EQP_WRITE 있나요?", ["ADMIN"], "EQP_WRITE는"),
    ("COATER-B2 설비를 보려면 필요한 DLQ_READ가 저한테 있나요?", CODES, "DLQ_READ는"),
    ("제 권한 보여 주세요.", [], None),
])
def test_only_names_that_fit_the_column_are_missing(monkeypatch: pytest.MonkeyPatch, question: str, held: list[str], missing: str | None) -> None:
    text, _, built = told(monkeypatch, question, *held)
    assert re.findall(r"가운데 (.+?) 없습니다", text) == ([missing] if missing else [])
    assert (", ".join(held) + "입니다" if held else "본인의 활성 권한은 없습니다") in text
    assert built.job_status == "SUCCEEDED"


def test_the_other_persons_name_is_not_looked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    text, _, _ = told(monkeypatch, "제 권한과 kim_ds 계정의 권한에 DLQ_READ가 있는지 비교해 주세요.", *CODES)
    assert "가운데 DLQ_READ는 없습니다" in text and "kim_ds" not in text and NOTICE in text


@pytest.mark.parametrize(("answer", "expected"), [
    (codes(), "본인의 활성 권한은 없습니다"), (QueryResult("DENIED"), None), (QueryResult("SOURCE_UNAVAILABLE"), None), (QueryResult("TIMEOUT"), None),
])
def test_the_notice_stays_when_own_values_are_missing(monkeypatch: pytest.MonkeyPatch, answer: QueryResult, expected: str | None) -> None:
    question = "제 권한과 김 대리 권한을 보여 주세요."
    text, _, built = ask(monkeypatch, question, {MINE: answer}, row(question, "permissions"), registration=TC)
    assert NOTICE in text and (expected or "") in text and built.job_status != "SUCCEEDED"


def test_each_need_reads_its_own_part(monkeypatch: pytest.MonkeyPatch) -> None:
    question = "PACK-1의 마지막 연결 상태를 보여 주고 홍길동 님 권한도 보여 주세요. 메시지도 보내 주세요."
    text, sent, built = ask(monkeypatch, question, {"tc.eqp.getConnectionState": reply("tc.eqp.getConnectionState", "PACK-1", {
        "runtimeState": {"connectionState": "ONLINE"}})}, row("PACK-1의 마지막", "connection", "PACK-1"), row("홍길동 님 권한도", "permissions"),
        row("메시지도 보내", "UNSUPPORTED"), registration=TC)
    assert [tool for tool, _, _ in sent] == ["tc.eqp.getConnectionState"]
    assert "연결됨" in text and NOTICE in text and execution.UNSUPPORTED_TEXT in text and built.job_status == "PARTIAL"


def test_the_model_is_not_given_values_it_could_give_to_another_person(monkeypatch: pytest.MonkeyPatch) -> None:
    drafts = []
    monkeypatch.setattr("test_prior_times.answer_draft", lambda *values: drafts.append(answer_draft(*values)) or drafts[-1])
    told(monkeypatch, "제 권한과 김 대리 권한을 비교해 주세요.", *CODES)
    told(monkeypatch, "제 권한을 보여 주세요.", *CODES)
    assert [(len(draft.facts), len(draft.groups), len(draft.parts)) for draft in drafts] == [(0, 0, 1), (1, 1, 1)]


# 등록

@pytest.mark.parametrize("question", ["user01 계정에 EQP_READ 권한이 있나요?", "ETCH-07 설비에 대한 제 권한이 있나요?"])
def test_without_the_keys_nothing_changes(monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    registration = registered()
    rule = registration.intents["permissions"]
    assert rule.own_only is None and rule.outputs["permissionCodes"].value_format is None
    text, calls, _ = told(monkeypatch, question, *CODES, registration=registration)
    assert calls == 1 and "없습니다(전체 2개)" in text and "다른 사용자" not in text


@pytest.mark.parametrize("change", [
    {"own": []}, {"others": []}, {"things": []}, {"others": "동료"}, {"others": ["("]}, {"others": [".*"]}, {"notice": ""}, {"notice": 1},
    {"notice": "가" * 301}, {"notice": "두 줄\n안내"}, {"extra": []}, {"maybeOthers": None},
])
def test_wrong_registrations_are_rejected(change: dict[str, object]) -> None:
    with pytest.raises((ValueError, re.error)):
        registered(OWN_ONLY | change)


@pytest.mark.parametrize("value_format", ["", "(", ".*", 1])
def test_wrong_value_formats_are_rejected(value_format: object) -> None:
    with pytest.raises((ValueError, re.error)):
        registered(OWN_ONLY, value_format)


def test_only_a_targetless_read_can_be_own_only() -> None:
    raw = yaml.safe_load(Path(CONFIG_ROOT / "tc.yaml").read_text("utf-8"))
    raw["intents"]["connection"]["ownOnly"] = OWN_ONLY
    with pytest.raises(ValueError):
        _workflow(json.dumps(raw, ensure_ascii=False).encode(), HostRegistration("", "", "", "", "", 8, "", TC_TOOLS))
