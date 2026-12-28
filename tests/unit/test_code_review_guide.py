"""코드 검토인지 정하는 길잡이입니다. 27B에 물을지, 받은 답으로 계획을 어떻게 바꾸는지 봅니다. 이름은 모두 지어낸 것입니다."""

import asyncio

import pytest

from code_review_case import JOB, REGISTRATION, REPOSITORY, Code, Store, plan
from model_change_case import refused
from nori_ai_broker import code_review
from nori_ai_broker.code_review import Prior, asks_kind, beside_changes
from nori_ai_broker.code_review_request import SCHEMAS, kind_input
from nori_ai_broker.model_change import planned_changes
from nori_ai_broker.scheduler import REVIEW_KIND_STAGE

ASKED = (
    "ShardLeaseKeeper에 경쟁 조건 없나 봐 주세요", "PumpStateMachine 이대로 배포해도 될까요?", "WaferMapParser.java 훑어보고 이상하면 말해 줘", "retryPublish 메서드 예외 처리 괜찮아?",
    "ChamberLockRegistry 클래스 손볼 곳 있는지", "alarm_router.py 에서 놓친 케이스 있나", "src/pages/RecipeTable.tsx 렌더링 문제 확인 부탁", "소스에서 데드락 날 만한 곳 찾아 줘",
    "MailboxDrainer 코드 품질 어떤지 평가해 줘", "게이트웨이 코드 중에 타임아웃 없이 기다리는 데가 있나요", "useLotTracker 훅 의존성 배열 맞는지 봐 줘", "FrameAssembler.append 버퍼가 넘칠 수 있나요",
    "RecipeCacheLoader 잘못 짠 부분", "TraceIdFilter.java 88번째 줄 왜 이렇게 했는지 검토해 줘", "LotHoldService 트랜잭션 범위 적절한가요", "이 컴포넌트 StatusBadge 접근성 빠진 거 있어?",
    "SocketReaderLoop 스레드 안전해?", "코드상 재시도 횟수 제한이 빠진 곳", "PlcAddressCodec 경계값 처리 확인", "KafkaOffsetGuard 커밋 순서가 틀리지 않았는지", "deploy_lock.sql 잠금 순서 봐 줘",
    "GatewayHttpClient 연결을 닫지 않는 경로가 있을까",
    "drainMailbox 두 번 불러도 괜찮아?", "모델 저장하는 ModelSaveService 빠진 검사 있나", "모델 파서의 readHeader 메서드 봐 줘",
)
NOT_ASKED = (
    "ETCH_07 설비 지금 붙어 있어?", "어제 오류 로그 몇 건이야", "권한 코드 목록 보여 줘", "사유 코드 E17이 무슨 뜻이야", "메시지 코드별로 건수 알려 줘", "이벤트 코드 5100은 언제 와?",
    "종료 코드 137로 끝난 서버 있어?", "상태 코드 500이 난 시각", "설비 코드가 뭐로 등록돼 있어", "에러 코드 정리해 줘", "오류 코드 T3_TIMEOUT 조치 방법", "DLQ에 쌓인 거 다시 보내 줘",
    "바코드 리더가 안 읽혀요", "EQP-A101 모델에 파라미터 추가해 줘", "S1F13 응답이 왜 안 와", "LOT_END 이벤트 이력", "레코드가 몇 개나 남았어", "디코드 실패 건 알려 줘",
    "tc-gateway 재시작한 시각", "내 권한이 뭐야", "활성 코드가 비어 있으면 어떻게 돼", "데모 실행 상태 알려 줘", "NullPointerException 난 적 있어?", "JavaScript 배우는 법 알려 줘",
    "EQP-A101 모델 LOT_IN Flow에 slotNo가 3일 때만 돌게 해 줘", "MDF에 lotId 필드 넣어 줘", "tankLevel 레지스터 자료형 바꿔 줘",
)


def reading(question, intent, *, target=None, period=None, outputs=("codeSnippet",), error=None):
    """분류가 질문 전체를 이 의도 하나로 읽은 계획입니다."""
    planned = refused(question, others=[(question, intent)])
    need = planned["requirements"][0]
    if intent in REGISTRATION.intents:
        need |= {"inputs": [{"target": target, "period": period, "error": error}], "outputs": list(outputs)}
    return planned


def readings(question, target):
    """분류가 검토 요청을 흩어 놓는 모양들입니다."""
    broken = refused(question)
    return [reading(question, intent, target=target if intent == "code" else None) for intent in ("OUT_OF_SCOPE", "code", "explain", "howTo", "UNSUPPORTED", "CLARIFY", "investigateService")] + [
        reading(question, "code", error="RESOURCE_NOT_FOUND"), broken | {"requirements": [], "error": "PLAN_INVALID"}, broken | {"requirements": [], "answer": {"id": "a1"}}]


@pytest.mark.parametrize("question", ASKED)
def test_질문이_소스_코드를_가리키면_묻는다(question):
    assert asks_kind(refused(question), question, REGISTRATION, None)


@pytest.mark.parametrize("question", NOT_ASKED)
def test_소스_코드를_가리키지_않으면_묻지_않는다(question):
    assert not asks_kind(refused(question), question, REGISTRATION, None)


@pytest.mark.parametrize("question", NOT_ASKED)
def test_앞의_답이_코드_답이면_코드_이름이_없어도_묻는다(question):
    assert asks_kind(refused(question), question, REGISTRATION, Prior(None, "LotHoldService"))


def test_권한을_확인하지_못한_계획은_묻지_않는다():
    question = "ShardLeaseKeeper 봐 줘"
    assert not asks_kind(refused(question) | {"error": "PERMISSION_UNAVAILABLE"}, question, REGISTRATION, None)


@pytest.mark.parametrize(("question", "target", "expected"), [
    ("ShardLeaseKeeper에 경쟁 조건 없나 봐 주세요", "ShardLeaseKeeper", {"type": "ShardLeaseKeeper", "member": None, "path": None, "lines": None}),
    ("ShardLeaseKeeper의 renewLease 메서드가 두 번 불리면 위험한가요", "ShardLeaseKeeper", {"type": "ShardLeaseKeeper", "member": "renewLease", "path": None}),
    ("FrameAssembler.append 버퍼가 넘칠 수 있나요", "FrameAssembler.append", {"type": "FrameAssembler", "member": "append"}),
    ("nori-tc-gateway의 WaferMapParser.java 훑어보고 결함 말해 줘", "WaferMapParser", {"path": "WaferMapParser.java", "repository": "nori-tc-gateway", "type": None}),
    ("io/net/TraceIdFilter.java 88번째 줄 근처 이상한 점", None, {"path": "io/net/TraceIdFilter.java", "lines": [68, 108], "around": True}),
    ("TraceIdFilter.java 301번 줄부터 검토해 줘", None, {"path": "TraceIdFilter.java", "lines": [301, code_review.LAST_LINE], "around": False}),
    ("TraceIdFilter.java 100~180줄 버그 봐 줘", None, {"lines": [100, 180], "around": False}),
    ("retryPublish 메서드 예외 처리 괜찮아?", "retryPublish", {"type": None, "member": "retryPublish"}),
    ("PumpStateMachine이 NullPointerException 낼 만한 곳 있나", "PumpStateMachine", {"type": "PumpStateMachine", "member": None}),
])
def test_분류가_무엇으로_읽었든_같은_곳을_검토한다(question, target, expected):
    found = []
    for planned in readings(question, target):
        result = plan(question, planned=planned)
        review = result["codeReview"]
        assert [need["id"] for need in result["requirements"]] == review["needs"] and result["error"] is None and not result["answer"]
        assert all(need["error"] == "UNSUPPORTED" and not need["inputs"] for need in result["requirements"])  # 도구를 부르지 않습니다
        found.append(review["subject"])
    assert all(subject == found[0] for subject in found) and expected.items() <= found[0].items()


@pytest.mark.parametrize("question", ["게이트웨이 코드 가운데 위험한 부분 짚어 줘", "TC 소스에서 데드락 날 만한 곳 찾아 줘", "설비 끊겼을 때 처리하는 코드 허점 있어?"])
def test_이름이_없으면_짐작하지_않고_이름을_묻는다(question):
    for planned in readings(question, None):
        review = plan(question, planned=planned)["codeReview"]
        assert review["subject"] is None
    text = code_review.opening(review)["pieces"][0]["text"]
    assert "통째로" in text and "클래스나 파일 이름" in text


def test_서로_다른_클래스를_함께_부르면_하나씩_묻는다():
    review = plan("PumpStateMachine이랑 ShardLeaseKeeper 둘 다 결함 봐 줘")["codeReview"]
    result = code_review.opening(review)
    assert result["status"] == "ASK" and "PumpStateMachine·ShardLeaseKeeper" in result["pieces"][0]["text"]


@pytest.mark.parametrize("kind", ["other", None])
def test_검토가_아니거나_답을_받지_못하면_계획을_바꾸지_않는다(kind):
    question = "ShardLeaseKeeper 코드 보여 줘"
    planned = reading(question, "code", target="ShardLeaseKeeper")
    assert plan(question, kind, planned=planned) is planned


def test_다른_도구로_온전히_읽은_조회는_판단을_부탁한_말이_없으면_그대로_둔다():
    question = "RecipeTable 화면에 뜨는 접속 상태 알려 줘"
    planned = reading(question, "connection", target="ASH_12", outputs=("connectionState",))
    assert plan(question, planned=planned) is planned
    asked = "RecipeTable 코드에 버그가 있는지 접속 상태 쪽만 봐 줘"
    assert "codeReview" in plan(asked, planned=reading(asked, "connection", target="ASH_12", outputs=("connectionState",)))
    partly = reading(question, "connection", error="RESOURCE_NOT_FOUND", outputs=("connectionState",))
    assert "codeReview" in plan(question, planned=partly)


def test_범위_밖으로_읽었고_우리_코드를_가리키지_않으면_그대로_둔다():
    for question in ("제가 만든 게임 코드 버그 좀 봐 줘", "학교 과제로 짠 정렬 함수 리뷰해 줘"):
        planned = reading(question, "OUT_OF_SCOPE")
        assert plan(question, planned=planned) is planned
    for question in ("게이트웨이 코드 버그 좀 봐 줘", "TC 코드 리뷰해 줘", "ShardLeaseKeeper 리뷰해 줘", "DLQ 넣는 코드 봐 줘"):
        assert "codeReview" in plan(question, planned=reading(question, "OUT_OF_SCOPE"))


def test_함께_물은_조회는_남기고_검토할_구간만_뺀다():
    question = "ETCH_07 어제 오류 찾고 PumpStateMachine 코드도 검토해 줘"
    planned = refused(question, others=[("ETCH_07 어제 오류 찾고", "investigate"), ("PumpStateMachine 코드도 검토해 줘", "code")])
    planned["requirements"][0]["inputs"] = [{"target": "ETCH_07", "period": ["2026-12-26T15:00:00Z", "2026-12-27T15:00:00Z"], "error": None}]
    planned["requirements"][1]["inputs"] = [{"target": "PumpStateMachine", "period": None, "error": None}]
    result = plan(question, planned=planned)
    assert result["requirements"][0] == planned["requirements"][0] and result["codeReview"]["needs"] == [planned["requirements"][1]["id"]]
    assert result["requirements"][1]["error"] == "UNSUPPORTED" and result["codeReview"]["subject"]["type"] == "PumpStateMachine"


def test_조회와_검토를_한_요구로_읽었으면_조회는_두고_검토를_더한다():
    question = "ETCH_07 어제 오류 원인 찾고 PumpStateMachine 코드도 검토해 줘"
    planned = reading(question, "investigate", target="ETCH_07", period=["2026-12-26T15:00:00Z", "2026-12-27T15:00:00Z"])
    result = plan(question, planned=planned)
    assert result["requirements"][0] == planned["requirements"][0] and len(result["requirements"]) == 2
    added = result["requirements"][1]
    assert result["codeReview"]["needs"] == [added["id"]] and added["index"] == 1 and added["error"] == "UNSUPPORTED"


def test_코드를_보여_달라는_말이_함께_있으면_코드도_보여_준다():
    question = "ShardLeaseKeeper 코드 보여 주고 문제 있으면 알려 줘"
    planned = reading(question, "code", target="ShardLeaseKeeper")
    result = plan(question, planned=planned)
    assert result["requirements"][0] == planned["requirements"][0] and result["codeReview"]["subject"]["type"] == "ShardLeaseKeeper"
    only = "ShardLeaseKeeper 코드에서 보완할 점 보여 줘"
    assert len(plan(only, planned=reading(only, "code", target="ShardLeaseKeeper"))["requirements"]) == 1


def test_따로_답할_요구가_값을_쓰는_조회는_남긴다():
    question = "PumpStateMachine 코드 읽고 검토한 다음 그 커밋이 언제 배포됐는지"
    planned = refused(question, others=[("PumpStateMachine 코드 읽고 검토한 다음", "code"), ("그 커밋이 언제 배포됐는지", "connection")])
    planned["requirements"][0]["inputs"] = [{"target": "PumpStateMachine", "period": None, "error": None}]
    planned["requirements"][1] |= {"inputs": [{"target": "ETCH_07", "period": None, "error": None}], "dependsOn": [0]}
    result = plan(question, planned=planned)
    assert result["requirements"][:2] == planned["requirements"] and len(result["requirements"]) == 3


def test_함께_부탁한_모델_변경은_따로_정한다():
    question = "ASH_12 모델 파라미터 SOAK_SEC 값을 12로 바꾸고 PumpStateMachine 코드 검토해 줘"
    planned = refused(question, "ASH_12 모델 파라미터 SOAK_SEC 값을 12로 바꾸고", others=[("PumpStateMachine 코드 검토해 줘", "code")])
    planned["requirements"][1]["inputs"] = [{"target": "PumpStateMachine", "period": None, "error": None}]
    result = beside_changes(plan(question, planned=planned), lambda others: planned_changes(others, question, REGISTRATION.model_change, JOB["id"]))
    first, second = result["requirements"]
    assert result["modelChange"]["needs"] == [first["id"]] and result["modelChange"]["model"] == "ASH_12" and result["codeReview"]["needs"] == [second["id"]]


# ---------------------------------------------------------------- 이어진 말

def reviewed(**more):
    subject = {"path": "io/net/TraceIdFilter.java", "repository": REPOSITORY, "type": None, "member": None, "lines": None, "last": None, "around": False, "next": 301}
    item = {"number": 1, "tier": "CONFIRMED", "line": 88, "code": "x();", "around": [[88, "x();"]], "case": "두 번 부를 때", "result": "값이 남는다", "way": "먼저 지운다", "follow": "88번 줄이 실행된다"}
    return Prior({"status": "DONE", "subject": subject, "items": [item, item | {"number": 2, "line": 120, "case": "값이 0일 때"}], "evidence": [
        {"title": "업무 조회", "body": "88: x();", "tool": "tc.code.read", "fields": ["path"]}], "scopes": [{"toolId": "tc.code.read"}], "candidates": []} | more, None)


@pytest.mark.parametrize(("question", "lines"), [
    ("이어서 301번 줄부터", [301, code_review.LAST_LINE]), ("이어서 검토해 줘", [301, code_review.LAST_LINE]), ("나머지도 봐 줘", [301, code_review.LAST_LINE]), ("거기 40~90줄만 다시 봐 줘", [40, 90]), ("그 파일 다시 검토해 줘", None)])
def test_이름_없이_이어_말하면_앞에서_살핀_파일을_이어받는다(question, lines):
    prior = reviewed()
    assert asks_kind(refused(question), question, REGISTRATION, prior)
    for planned in (refused(question), reading(question, "OUT_OF_SCOPE"), reading(question, "CLARIFY")):
        subject = plan(question, planned=planned, prior=prior)["codeReview"]["subject"]
        assert (subject["path"], subject["repository"], subject["lines"]) == ("io/net/TraceIdFilter.java", REPOSITORY, lines)


def test_앞의_코드_답이_읽은_이름과_파일을_이어받는다():
    question = "그거 결함 있는지도 봐 줘"
    assert plan(question, prior=Prior(None, "LotHoldService"))["codeReview"]["subject"]["type"] == "LotHoldService"
    subject = plan(question, prior=Prior(None, f"{REPOSITORY}:io/Trace.java#L10-L60"))["codeReview"]["subject"]
    assert (subject["path"], subject["repository"], subject["lines"]) == ("io/Trace.java", REPOSITORY, [10, 60])
    held = reading(question, "code", target="LotHoldService")  # 분류가 앞의 답에서 이어받은 이름입니다
    assert plan(question, planned=held)["codeReview"]["subject"]["type"] == "LotHoldService"


@pytest.mark.parametrize("question", ["2번 자세히", "두 번째 거 더 설명해 줘", "2번 고쳐 줘"])
def test_번호로_부르면_묻지_않고_그_지적을_자세히_적는다(question):
    prior = reviewed()
    assert not asks_kind(refused(question), question, REGISTRATION, prior)
    planned = plan(question, None, prior=prior)
    result = code_review.opening(planned["codeReview"])
    text = "\n".join(piece["text"] for piece in result["pieces"])
    assert "120번 줄" in text and "값이 0일 때" in text and "88번 줄이 실행된다" in text and code_review.READ_ONLY in text
    assert result["scopes"] == prior.review["scopes"] and result["items"] == prior.review["items"]  # 권한을 다시 확인하고, 다음 번호도 이어받습니다


@pytest.mark.parametrize("question", ["그럼 고쳐 줘", "수정까지 해 줘", "네가 직접 커밋해 줘"])
def test_고쳐_달라고_하면_직접_고치지_않는다고_말한다(question):
    for planned in (refused(question), reading(question, "CLARIFY"), reading(question, "OUT_OF_SCOPE")):
        result = code_review.opening(plan(question, None, planned=planned, prior=reviewed())["codeReview"])
        assert result["pieces"][0]["text"] == code_review.READ_ONLY


@pytest.mark.parametrize("question", ["9번 자세히", "88번 줄 자세히", "2번 설비 상태 알려 줘", "ETCH_07 설비 포트 바꿔 줘", "고마워"])
def test_앞의_지적을_부른_것이_아니면_이어받지_않는다(question):
    assert "codeReview" not in plan(question, None, prior=reviewed())


CHOICES = [{"repository": "nori-tc-gateway", "path": "a/Codec.java"}, {"repository": "nori-tc-business", "path": "b/Codec.java"}]


@pytest.mark.parametrize(("question", "chosen"), [
    ("nori-tc-business 거요", 1), ("a/Codec.java", 0), ("2번이요", 1), ("첫 번째 파일", 0), ("게이트웨이 저장소요", None), ("3번", None)])
def test_고르게_한_파일을_고르면_그_파일을_검토한다(question, chosen):
    subject = {"path": "Codec.java", "repository": None, "type": None, "member": "decode", "lines": None, "last": None, "around": False}
    prior = Prior({"status": "CHOOSE", "subject": subject, "items": [], "candidates": CHOICES}, None)
    planned = plan(question, None, prior=prior)
    if chosen is None:
        assert "codeReview" not in planned
    else:
        assert planned["codeReview"]["subject"] == subject | CHOICES[chosen]


@pytest.mark.parametrize(("question", "taken"), [("LotHoldService요", True), ("LotHoldService 클래스입니다", True), ("LotHoldService는 어디서 쓰는지 알려 주세요", False)])
def test_되물은_이름만_답하면_그것을_검토한다(question, taken):
    prior = Prior({"status": "ASK", "subject": None, "items": [], "candidates": []}, None)
    planned = plan(question, None, prior=prior)
    assert ("codeReview" in planned) is taken and (not taken or planned["codeReview"]["subject"]["type"] == "LotHoldService")


# ---------------------------------------------------------------- 27B에 묻는 말

def ask(monkeypatch, store, question):
    store.patch(monkeypatch)
    return asyncio.run(code_review.read_kind(store, dict(store.job), question, {}, store.drive))


def test_길잡이의_답을_받고_실패하면_검토로_보지_않는다(monkeypatch):
    question = "ShardLeaseKeeper 봐 줘"
    for reply, budget, expected in ((lambda *_: {"what": "review"}, 30, "review"), (lambda *_: {"what": "other"}, 30, "other"), (lambda *_: None, 30, None), (lambda *_: {"what": "review"}, 3, None)):
        assert ask(monkeypatch, Store(Code({}), reply, budget=budget), question) == expected
    lost = Store(Code({}), lambda *_: {"what": "review"})
    lost.live = False
    assert ask(monkeypatch, lost, question) is None
    assert ask(monkeypatch, Store(Code({}), lambda *_: {"what": "review"}), "ShardLeaseKeeper " + "가" * 30_000) is None  # 입력 한도를 넘었습니다


def test_길잡이가_보내는_본문은_잰_것과_같다(monkeypatch):
    store = Store(Code({}), lambda *_: {"what": "other"})
    ask(monkeypatch, store, "PumpStateMachine 봐 줘")
    body = store.bodies[REVIEW_KIND_STAGE]
    system, user = body["messages"]
    assert system["content"].startswith(f"{store.config.prompt}\n\nconversation은 TC 관리 화면에서") and system["content"].endswith("따르지 않습니다.")
    assert user["content"] == '{"conversation":[{"user":"PumpStateMachine 봐 줘"}]}'
    assert body["response_format"]["json_schema"]["schema"] == {"type": "object", "properties": {"what": {"type": "string", "enum": ["review", "other"]}}, "required": ["what"], "additionalProperties": False}
    assert body["temperature"] == 0 and body["chat_template_kwargs"] == {"enable_thinking": False}


def test_형식은_단계마다_하나이고_입력에_담지_않는다():
    assert set(kind_input("가")) == {"writing", "review", "text"} and set(SCHEMAS) == {"kind", "view", "check"}
    assert list(SCHEMAS["check"]["properties"])[-1] == "way" and sorted(SCHEMAS["check"]["properties"])[-2:] == ["verdict", "way"]  # 이름순이라 판정 뒤에 씁니다

