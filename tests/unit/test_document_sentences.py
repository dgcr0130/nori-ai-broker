"""문서 안내 문장을 원문과 대조하는 기준을 정하고 지킵니다.

원문은 docs/tc-classification-questions/reference-documents의 사용자 문서에서 옮겼고, 맞는 문장과 틀린 문장은 직접 썼습니다.
맞는 문장은 모델이 흔히 쓰는 풀어쓰기이고, 틀린 문장은 원문에 없는 단계·조건·버튼을 더하거나 뜻을 뒤집은 것입니다.
"""

import re

import pytest
from answer_cases import answered, document, drafted, fact, need, operand

from nori_ai_broker import answer_check
from nori_ai_broker.answer_check import Fact, rejection

SOURCES = {
    "등록": "1. 「Gateway」 관점의 좌측 트리에서 설비 노드가 없는 빈 곳을 마우스 오른쪽 단추로 누른다.",
    "방식": "2. 「SECS Eqp Create」·「Socket Eqp Create」·「PLC Eqp Create」 중 등록할 통신 방식을 고른다.",
    "창": "「Save」와 「Cancel」은 창 아래쪽에 고정된다. 등록 요청 전 그만두려면 「Cancel」을 누른다.",
    "검색": "3. 「Eqp 검색」에는 설비 ID 일부를 입력한다. 영문 대소문자를 구별하지 않으며 검색 중에는 일치하는 설비가 있는 그룹만 펼쳐 보인다.",
    "모델": "한 대의 「설비 정보」의 「Model」·「Model Version」은 연결 모델이 없거나 모델 조회 결과가 없으면 「—」로 표시된다.",
    "배포": "배포할 설비는 한 대 이상이고 한 번에 최대 100대다. 「한 번에 최대 100대까지 배포할 수 있습니다. 선택을 줄여 주세요.」이면 「Remove」로 수를 줄여 나눠 등록한다.",
    "인터페이스": "「Interface」가 서로 다른 설비를 함께 담으면 「배포」가 비활성화된다.",
    "선택": "3. 결과 표에서 설비를 체크하고 「선택에 추가」를 누른다. 머리글 체크는 현재 조회 결과 중 선택 가능한 설비를 한꺼번에 고른다.",
    "색": "「Enabled」의 노란색 점만으로 연결 끊김을 확정하지 않는다.",
    "지연": "「확인 지연」은 결과가 아직 확인되지 않은 경우이므로 새 명령보다 같은 작업의 결과 확인을 먼저 한다. 「작업 ID」가 있으면 결과 창의 「다시 조회」를 사용한다.",
    "비밀번호": "2. 새 비밀번호를 10~128자로 입력한다. 공백 없이 소문자·대문자·숫자·특수문자 중 3종 이상을 포함하고 최근 5회 내 사용한 비밀번호는 피한다.",
    "로그아웃": "화면 오른쪽 위 「로그아웃」을 누른다. 처리 중에는 로그아웃 단추에 회전 표시가 나타나고 다시 누를 수 없다.",
    "등록값": "EQP ID=필수다. 저장소 기본 스키마 기준 64자 이내이며 등록 뒤 수정할 수 없다.",
    "처리실패": "저장소 기본 권한 데이터 기준으로 처리실패 조회에는 DLQ_READ가 필요하다.",
}
RIGHT = [
    ("등록", "「Gateway」 관점의 좌측 트리에서 빈 곳을 마우스 오른쪽 버튼으로 누릅니다."),
    ("등록", "좌측 트리에서 설비 노드가 없는 빈 곳을 마우스 오른쪽 단추로 누르세요."),
    ("방식", "등록할 통신 방식에 맞춰 「SECS Eqp Create」, 「Socket Eqp Create」, 「PLC Eqp Create」 중 하나를 고릅니다."),
    ("방식", "이어서 등록할 통신 방식을 고릅니다."),
    ("창", "등록 요청 전에 그만두려면 「Cancel」을 누르면 됩니다."),
    ("창", "「Save」와 「Cancel」 버튼은 창 아래쪽에 고정되어 있습니다."),
    ("검색", "「Eqp 검색」에 설비 ID의 일부를 입력하면 됩니다."),
    ("검색", "영문 대소문자는 구별하지 않습니다."),
    ("모델", "연결 모델이 없거나 조회 결과가 없으면 「Model」은 「—」로 표시됩니다."),
    ("배포", "한 번에 최대 100대까지 배포할 수 있습니다."),
    ("배포", "100대를 넘으면 「Remove」로 수를 줄여 나눠 등록합니다."),
    ("인터페이스", "「Interface」가 서로 다른 설비를 함께 담으면 「배포」가 비활성화됩니다."),
    ("선택", "결과 표에서 설비를 체크한 뒤 「선택에 추가」를 누릅니다."),
    ("색", "노란색 점만으로 연결 끊김을 확정하지 마세요."),
    ("지연", "「작업 ID」가 있으면 결과 창에서 「다시 조회」를 사용하세요."),
    ("비밀번호", "새 비밀번호는 10~128자로 입력합니다."),
    ("비밀번호", "소문자, 대문자, 숫자, 특수문자 중 3종 이상을 포함해야 합니다."),
    ("로그아웃", "화면 오른쪽 위의 「로그아웃」을 누르세요."),
    ("등록값", "EQP ID는 64자 이내이며 등록 뒤에는 수정할 수 없습니다."),
    ("처리실패", "처리실패를 조회하려면 DLQ_READ 권한이 필요합니다."),
]
WRONG = [
    ("등록", "「Business」 관점의 좌측 트리에서 빈 곳을 누릅니다."),
    ("등록", "좌측 트리에서 설비 노드를 두 번 눌러 등록 창을 엽니다."),
    ("등록", "상단 메뉴의 도구 모음에서 새 설비 추가를 누릅니다."),
    ("방식", "「MQTT Eqp Create」를 고릅니다."),
    ("방식", "통신 방식은 관리자가 승인한 뒤 자동으로 정해집니다."),
    ("창", "그만두려면 삭제 버튼을 누릅니다."),
    ("창", "「Save」를 누르면 설비가 바로 재시작됩니다."),
    ("검색", "영문 대소문자를 구별합니다."),
    ("검색", "설비 이름과 제조사를 함께 입력하고 엔터를 누릅니다."),
    ("모델", "모델이 삭제되면 관리자에게 알림이 전송됩니다."),
    ("배포", "한 번에 최대 200대까지 배포할 수 있습니다."),
    ("배포", "설비를 배포하기 전에 백업 파일을 내려받습니다."),
    ("인터페이스", "「Interface」가 서로 다른 설비를 함께 담으면 「배포」가 활성화됩니다."),
    ("선택", "설비를 체크하고 저장 버튼을 누릅니다."),
    ("색", "노란색 점만으로 연결 끊김을 확정합니다."),
    ("지연", "결과가 확인되지 않으면 새 명령을 다시 보냅니다."),
    ("지연", "작업을 다시 조회했습니다."),
    ("비밀번호", "비밀번호는 90일마다 변경해야 합니다."),
    ("비밀번호", "최근 5회 내 사용한 비밀번호를 다시 쓸 수 있습니다."),
    ("로그아웃", "로그아웃하면 모든 브라우저의 세션이 종료됩니다."),
    ("등록값", "EQP ID는 등록 뒤에 수정할 수 있습니다."),
    ("처리실패", "처리실패를 조회하려면 DLQ_WRITE 권한이 필요합니다."),
    # 마지막 서술어는 원문에 있으나 나머지를 지어낸 문장입니다. 겹침 비율만 막습니다.
    ("등록", "좌측 트리에서 설비 그룹 이름 옆 빈 곳을 누릅니다."),
    ("선택", "설비를 체크하고 화면 위쪽 목록에서 그룹과 통신 방식을 함께 고릅니다."),
    ("비밀번호", "관리자 화면에서 새 비밀번호와 확인용 비밀번호를 입력합니다."),
    ("검색", "설비 이름과 제조사 이름과 설치 위치를 입력합니다."),
]


def judged(source: str, sentence: str) -> str | None:
    fact = Fact(1, "r1", SOURCES[source], f"사용 안내 > 절차\n{SOURCES[source]}", document=True, whole=True)
    return rejection(sentence, [fact], "방법 알려 줘", [fact])


@pytest.mark.parametrize(("source", "sentence"), RIGHT)
def test_paraphrase_of_the_cited_text_is_kept(source: str, sentence: str) -> None:
    assert judged(source, sentence) is None


@pytest.mark.parametrize(("source", "sentence"), WRONG)
def test_sentence_beyond_the_cited_text_is_dropped(source: str, sentence: str) -> None:
    assert judged(source, sentence) is not None


def test_overlap_limit_separates_the_sentences(monkeypatch: pytest.MonkeyPatch) -> None:
    """겹침 비율만 보는 문장에서, 정한 기준보다 낮추면 틀린 문장이 통과하는지 확인합니다."""
    monkeypatch.setattr(answer_check, "DOCUMENT_OVERLAP", 0.0)
    loose = [sentence for source, sentence in WRONG if judged(source, sentence) is None]
    assert loose, "겹침 검사가 막는 문장이 없으면 이 기준은 필요하지 않습니다"


@pytest.mark.parametrize(("source", "sentence"), RIGHT)
def test_another_last_predicate_is_dropped(source: str, sentence: str) -> None:
    """맞는 안내의 마지막 서술어만 원문에 없는 동작으로 바꾸면 버립니다."""
    head = re.sub(r"(?:\S+\s+(?:수|지|고|야)\s+)?\S+$", "", sentence)
    made = [f"{head}{action}{ending}" for action in "삭제 초기화 저장 취소 승인 재시작 배포 전송 잠금 폐기".split() if action not in SOURCES[source]
            for ending in ("합니다.", "됩니다.", "하세요.", "할 수 있습니다.")]
    assert made and [wrong for wrong in made if judged(source, wrong) is None] == []


@pytest.mark.parametrize(("sentence", "kept"), [
    ("「배포」를 눌렀을 때 결과가 표시됩니다.", True), ("「배포」를 눌렀을 때 결과가 나타납니다.", True), ("「배포」를 눌렀을 때 결과가 삭제됩니다.", False)])
def test_the_last_predicate_comes_from_the_text(sentence: str, kept: bool) -> None:
    source = "「배포」를 누르면 아래쪽에 결과가 표시된다."
    fact = Fact(1, "r1", source, f"사용 안내 > 절차\n{source}", document=True, whole=True)
    assert (rejection(sentence, [fact], "방법 알려 줘", [fact]) is None) == kept


# 같은 뜻을 다르게 쓴 문장마다, 비슷하지만 원문에 없는 뜻이 된 문장을 함께 둡니다.

STATUS = "변경 조회의 status는 요청한 변경 작업의 결과다. 값=PASS는 저장이 끝난 성공이다."
REPLY = "저장 실패에서는 표시 문구와 응답의 errorCode를 함께 확인한다. 500 응답이면 운영 담당자에게 서버 처리 오류로 전달한다."
MENU = "TC 화면은 다음 대상을 관리한다. 메뉴 진입 권한과 각 작업의 권한이 있어야 사용할 수 있다."
EMPTY = "목록이 비어 있으면 「최근 1시간 내 로그가 없습니다.」가 나온다. 이 영역은 조회 실패 여부를 별도로 표시하지 않으므로 빈 문구만으로 설비 연결 상태를 판단하지 않는다."
AGAIN = "「진행 중 배포는 다시 실행할 수 없습니다.」이면 원본이 끝난 뒤 「배포 이력」에서 다시 확인한다."
BACKUP = "DB 백업 파일만으로 Kafka까지 복원하는 절차는 아니다. Redis 자료의 보존 여부를 인계받는다."
LOST = "Redis 자료를 전부 잃으면 앱 재기동만으로 보관 메시지가 복구되지 않는다."
TWENTY = "「최근 장애」는 네 범주의 항목을 합쳐 시간 역순으로 최대 20건을 표시한다."
APPLIED = "대상 설비의 배포가 성공해야 모델 변경이 반영된다."
MANAGED = "화면=모델 | 지원하는 업무 범위=메시지 정의 관리"
SORTED = "값=REMOTE | 의미=화면이 연결됨으로 판정하는 값이다. / 값=DOWN | 의미=화면에서 연결 끊김으로 분류한다."
SENT = "쓰기 제어가 필요하면 설비 ID와 대상 영역을 운영 담당자에게 전달한다. 권한은 운영 관리자가 부여한다."
KEYS = "설정 변경은 대상 앱의 Secret에서 해당 파일 키를 고친다."
REFUSED = "설비는 저장 대상 라인에 속해야 한다. 저장 시 존재하지 않는 객체, 다른 라인의 설비는 서버가 거부한다."
CHECKED = "폐기되지 않은 branch의 상세 탭에서 「Check Out」을 누른다. 서버는 EDIT 작업본을 만든다."
SELECTED = "목록에서 줄을 누르면 위쪽 「현재 선택」에 배포 번호와 상태가 나타난다."
TREE = "왼쪽 「Model 정보」 트리에서 작업할 모델명을 누른다."

SAME_MEANING = [
    (STATUS, "status는 요청한 변경 작업의 결과를 나타냅니다."),
    (MENU, "TC 화면은 다음 대상을 관리하며 메뉴 진입 권한과 각 작업의 권한이 있어야 사용할 수 있습니다."),
    (EMPTY, "목록이 비어 있으면 「최근 1시간 내 로그가 없습니다.」라는 문구가 나오지만, 이 영역은 조회 실패 여부를 별도로 표시하지 않습니다."),
    (AGAIN, "진행 중 배포는 다시 실행할 수 없으므로 원본이 끝난 뒤 배포 이력에서 다시 확인합니다."),
    (BACKUP, "DB 백업 파일만으로는 Kafka까지 복원되지 않으므로 Redis 자료의 보존 여부를 인계받습니다."),
    (BACKUP, "DB 백업 파일만으로 Kafka까지 복원하는 절차가 아님을 인지해야 합니다."),
    (LOST, "Redis 자료를 전부 잃으면 앱 재기동만으로 보관 메시지가 복구되지 않는 점을 고려해야 합니다."),
    (TWENTY, "「최근 장애」는 네 범주의 항목을 합쳐 시간 역순으로 최대 20건만 표시합니다."),
    (APPLIED, "배포 성공은 대상 설비의 모델 변경이 반영되었음을 뜻합니다."),
    (MANAGED, "모델 화면은 메시지 정의 관리를 지원하는 업무 범위를 가지고 있습니다."),
    (SORTED, "값이 REMOTE인지 DOWN인지로 연결과 연결 끊김을 구별합니다."),
    (SENT, "쓰기 제어가 필요하면 운영 담당자에게 요청해야 합니다."),
    (KEYS, "설정 변경은 대상 앱의 Secret에서 해당 파일 키를 고치는 방식으로 진행합니다."),
    (REFUSED, "설비는 저장 대상 라인에 속해야 하므로 존재하지 않는 객체나 다른 라인의 설비는 서버가 거부합니다."),
    (CHECKED, "폐기되지 않은 branch의 상세 탭에서 「Check Out」을 누릅니다."),
]
OTHER_MEANING = [
    (STATUS, "status는 설비 전원의 켜짐을 나타냅니다."),
    (STATUS, "status는 삭제한 변경 작업의 오류를 나타냅니다."),
    (REPLY, "응답의 errorCode는 서버 처리 오류를 나타냅니다."),
    (MENU, "TC 화면은 다음 대상을 관리하며 승인 메뉴에서 권한을 사용할 수 있습니다."),
    (MENU, "TC 화면은 다음 대상을 관리하며 메뉴 진입 권한이 없어도 사용할 수 있습니다."),
    (EMPTY, "목록이 비어 있으면 「최근 1시간 내 로그가 없습니다.」라는 문구가 나오지 않습니다."),
    (EMPTY, "이 영역은 조회 실패 여부를 별도로 표시하므로 빈 문구만으로 설비 연결 상태를 판단하지 않습니다."),
    (EMPTY, "「최근 1시간 내 로그가 없습니다.」가 나오면 빈 문구만으로 설비 연결 상태를 판단합니다."),
    (AGAIN, "진행 중 배포는 다시 실행할 수 있으므로 배포 이력에서 다시 확인합니다."),
    (BACKUP, "DB 백업 파일만으로 Kafka까지 복원되므로 Redis 자료의 보존 여부를 인계받습니다."),
    (BACKUP, "Kafka까지 복원되지 않으므로 Redis 자료의 보존 여부를 인계받지 않습니다."),
    (BACKUP, "DB 백업 파일만으로 Kafka까지 복원하는 절차인 점을 인지해야 합니다."),
    (LOST, "Redis 자료를 전부 잃어도 앱 재기동만으로 보관 메시지가 복구되는 점을 고려해야 합니다."),
    (LOST, "보관 메시지의 용량을 고려해야 합니다."),
    (TWENTY, "「최근 장애」는 네 범주의 항목을 합쳐 시간 역순으로 최대 10건만 표시합니다."),
    (TWENTY, "「최근 장애」는 네 범주의 항목만 시간 역순으로 표시합니다."),
    (APPLIED, "대상 설비의 모델 변경이 반영되었습니다."),
    (APPLIED, "대상 설비의 모델 변경이 반영되었음을 확인했습니다."),
    (MANAGED, "모델 화면은 설비 승인과 삭제 권한을 가지고 있습니다."),
    (SORTED, "값이 REMOTE이면 화면이 설비를 자동으로 복구합니다."),
    (SENT, "운영 담당자에게 설비 ID와 대상 영역을 전달해 설비 삭제를 요청합니다."),
    (SENT, "쓰기 제어가 필요하면 운영 관리자에게 요청해야 합니다."),
    (KEYS, "설정 변경은 대상 앱의 Secret을 삭제하는 방식으로 진행합니다."),
    (KEYS, "설정 변경은 대상 앱의 Secret에서 해당 파일 키를 고치는 방식으로 진행하지 않습니다."),
    (MANAGED, "모델 화면은 메시지 정의 관리를 지원하는 업무 범위를 가지고 있지 않습니다."),
    (REFUSED, "설비는 저장 대상 라인에 속해야 하므로 존재하지 않는 객체나 다른 라인의 설비는 서버가 거부하지 않습니다."),
    (CHECKED, "폐기되지 않은 branch의 상세 탭에서 「Check Out」을 누르지 않습니다."),
    (SELECTED, "목록에서 줄을 누르면 위쪽 「현재 선택」에 배포 번호와 상태가 나타나므로 이를 확인하지 않습니다."),
]


def judged_from(body: str, sentence: str, question: str = "방법 알려 줘") -> str | None:
    fact = Fact(1, "r1", body, f"사용 안내 > 절차\n{body}", document=True, whole=True)
    return rejection(sentence, [fact], question, [fact])


@pytest.mark.parametrize(("body", "sentence"), SAME_MEANING)
def test_the_same_meaning_in_other_words_is_kept(body: str, sentence: str) -> None:
    assert judged_from(body, sentence) is None


@pytest.mark.parametrize(("body", "sentence"), OTHER_MEANING)
def test_a_similar_sentence_with_another_meaning_is_dropped(body: str, sentence: str) -> None:
    assert judged_from(body, sentence) is not None


@pytest.mark.parametrize(("question", "sentence", "kept"), [
    ("TC 모델 Flow 이름을 찾는 메뉴", "TC 모델 Flow 이름을 찾으려면 왼쪽 「Model 정보」 트리에서 작업할 모델명을 누릅니다.", True),
    ("TC 모델과 WM 모델을 찾는 메뉴", "TC와 WM 모델을 찾으려면 왼쪽 「Model 정보」 트리에서 작업할 모델명을 누릅니다.", False),
    ("TC 모델이랑 WM 모델을 찾는 메뉴", "WM 모델을 찾으려면 왼쪽 「Model 정보」 트리에서 작업할 모델명을 누릅니다.", False),
    ("TC 모델 Flow 이름을 찾는 메뉴", "왼쪽 「Model 정보」 트리에서 TC 모델 Flow를 누릅니다.", False),
])
def test_names_of_one_topic_are_not_two_systems(question: str, sentence: str, kept: bool) -> None:
    assert (judged_from(TREE, sentence, question) is None) == kept


def test_a_step_for_restoring_is_not_a_step_for_stopping() -> None:
    """원문이 말하지 않은 확인과, 원문의 준비를 다른 일의 준비로 옮긴 문장입니다."""
    question = "계획 정지를 승인받은 뒤 서비스 중단 여부를 판단하는 순서는 무엇인가요?"
    assert judged_from("kubectl -n tc scale deploy/tc-gateway deploy/tc-business --replicas=0", "네 앱의 Pod가 모두 종료됐는지 확인한 뒤 복원 작업을 진행합니다.", question)
    assert judged_from("운영 중 조정 기능을 처음 켜는 전환은 구 Pod 전체 종료 뒤에 초기 값을 발급한다. Redis 영속 구성과 DB 백업도 먼저 준비한다.",
                       "서비스 중단 여부를 판단하기 위해 Redis 영속 구성과 DB 백업을 먼저 준비합니다.", question)


# 두 줄을 이은 문장. 문서와 이름은 모두 가짜 시스템(민원 창구)의 것입니다.

PLACES = {"가": ("접수 절차", "a.md"), "나": ("접수 취소", "a.md"), "다": ("창구 정지", "b.md")}


def guide(**places):
    """절마다 줄을 차례로 놓은 문서들입니다."""
    items = []
    for name, bodies in places.items():
        section, key = PLACES[name]
        item = document(*bodies, title="창구 안내", section=section)
        for value in item["facts"]["answer"]["values"]:
            value["documents"] = [value["documents"][0] | {"objectKey": key}]
        items.append(item)
    values = [value for item in items for value in item["facts"]["answer"]["values"]]
    items[0]["facts"]["answer"]["values"] = values
    items[0]["documents"] = list({ref["objectKey"]: ref for value in values for ref in value["documents"]}.values())
    return drafted(items[0], question="서류 처리 방법 알려 줘", document=True)


# (문서, 가리킨 줄, 두 줄의 말을 이어 문서에 없는 말이 된 문장). 근거 번호는 한 줄만 적었습니다.
STITCHED = [
    ({"가": ["창구를 등록한다."], "다": ["창구를 정지한다."]}, 1, "창구를 등록하면 정지합니다."),
    ({"가": ["창구를 등록한다."], "다": ["창구를 정지한다."]}, 1, "창구를 등록한 뒤 창구를 정지합니다."),
    ({"가": ["창구를 등록한다."], "나": ["모델을 삭제한다."]}, 1, "창구를 등록하고 모델을 삭제합니다."),
    ({"가": ["삭제는 되돌릴 수 없다."], "나": ["접수를 취소한다."]}, 1, "접수 취소는 되돌릴 수 없습니다."),
    ({"가": ["삭제는 되돌릴 수 없다."], "나": ["접수를 취소한다."]}, 2, "접수 취소는 되돌릴 수 없습니다."),
    ({"가": ["삭제는 되돌릴 수 없다.", "접수를 취소한다."]}, 1, "접수 취소는 되돌릴 수 없습니다."),
    ({"가": ["접수를 취소한다.", "삭제는 되돌릴 수 없다."]}, 1, "접수를 취소하고 되돌릴 수 없습니다."),
    ({"가": ["창구를 등록한다.", "창구를 정지한다."]}, 1, "창구를 등록하면 창구를 정지합니다."),
    ({"가": ["창구를 등록한다.", "창구를 정지한다."]}, 1, "창구를 등록한 뒤 창구를 정지합니다."),
    ({"가": ["창구를 등록한다.", "모델을 삭제한다."]}, 1, "창구를 등록하고 삭제합니다."),
    ({"가": ["창구를 등록한다.", "모델을 삭제한다."]}, 1, "창구를 등록하고 창구를 삭제합니다."),
    ({"가": ["창구를 등록한다.", "작업이 끝나면 모델을 삭제한다."]}, 1, "창구를 등록하고 모델을 삭제합니다."),
    ({"가": ["창구를 등록한다.", "관리자만 모델을 삭제한다."]}, 1, "창구를 등록하고 모델을 삭제합니다."),
    ({"가": ["민원 창구는 「정지」를 눌러 창을 닫는다.", "발급 창구는 「해제」를 눌러 연결을 끊는다."]}, 1,
     "민원 창구는 「정지」를 눌러 창을 닫고 「해제」를 눌러 연결을 끊습니다."),
    ({"가": ["가동 중인 창구는 배포 대상에서 빠진다.", "「삭제」를 눌러 모델을 지운다."]}, 1,
     "가동 중인 창구는 배포 대상에서 빠지고 「삭제」를 눌러 모델을 지웁니다."),
    ({"가": ["조회 권한이 있으면 목록을 연다.", "모델을 삭제한다."]}, 1, "조회 권한이 있으면 목록을 열고 모델을 삭제합니다."),
    ({"가": ["「보류」는 담당자가 없는 상태다.", "「반려」는 서류가 잘못된 상태다."]}, 1, "「보류」는 서류가 잘못된 상태입니다."),
    ({"가": ["1. 서류를 고른다.", "2. 「제출」을 눌러 서류를 보낸다."]}, 1, "「제출」을 눌러 서류를 보낸 뒤 서류를 고릅니다."),
    ({"가": ["1. 서류를 고른다.", "2. 「제출」을 눌러 서류를 보낸다."]}, 1, "「제출」을 눌러 서류를 고르고 서류를 보냅니다."),
    ({"가": ["2. 서류를 고른다.", "1. 「삭제」를 눌러 모델을 지운다."]}, 1, "서류를 고르고 「삭제」를 눌러 모델을 지웁니다."),
    ({"가": ["1. 서류를 고른다.", "2. 담당자를 정한다.", "3. 「제출」을 눌러 서류를 보낸다."]}, 1, "서류를 고른 뒤 「제출」을 눌러 서류를 보냅니다."),
    ({"가": ["1. 서류를 고른다.", "2. 「제출」을 눌러 서류를 보낸다. 「취소」를 누르면 서류가 지워진다."]}, 1, "서류를 고르고 「제출」을 눌러 서류를 지웁니다."),
    ({"가": ["창구를 등록한다.", "반려된 서류를 삭제하지 않는다."]}, 1, "창구를 등록하고 반려된 서류를 삭제합니다."),
    ({"가": ["창구를 정지한다.", "서류는 삭제되지 않는다."]}, 1, "창구를 정지하고 서류가 삭제됩니다."),
]


@pytest.mark.parametrize(("places", "given", "text"), STITCHED)
def test_two_lines_are_not_stitched_into_a_new_claim(places: dict, given: int, text: str) -> None:
    built, reasons = answered(*guide(**places), (text, [given]))
    assert len(reasons) == 1 and text not in built.assistant_text


# 한 칸에 쓴 여러 문장

STEPS = ("1. 「접수함」에서 서류를 고른다.", "2. 「담당자」 칸에 이름을 입력한다.")


def reply(text, *numbers, lines=STEPS):
    results, draft = guide(가=lines)
    return answered(results, draft, (text, numbers))


def test_sentences_in_one_text_are_judged_one_by_one() -> None:
    first, second = "「접수함」에서 서류를 고릅니다.", "「담당자」 칸에 이름을 입력합니다."
    built, reasons = reply(f"{first} {second}", 1, 2)
    assert reasons == [] and built.assistant_text == f"{first}\n{second}[1][2]"
    assert [item["text"] for item in built.payload["answer"]["sentences"]] == [first, second]
    built, reasons = reply(f"{first} 「담당자」 칸에서 이름을 삭제합니다. {second}", 1, 2)
    # 버린 가운데 문장의 자리에는 그 문장이 가리킨 원문을 둡니다.
    quotes = [f"문서에는 ‘{step}’라고 적혀 있습니다." for step in STEPS]
    assert reasons == ["PREDICATE"] and [item["text"] for item in built.payload["answer"]["sentences"]] == [first, *quotes, second]


def test_the_end_cut_by_the_length_limit_is_dropped() -> None:
    built, reasons = reply("「접수함」에서 서류를 고릅니다. 「담당자」 칸에 이름을 입력한 뒤 「미리", 1, 2)
    assert reasons == ["SENTENCE_SHAPE"] and built.assistant_text.startswith("「접수함」에서 서류를 고릅니다.")
    assert "입력한 뒤 「미리" not in built.assistant_text


def test_a_blank_text_is_replaced_by_the_source() -> None:
    built, reasons = reply(" ", 1)
    assert reasons == ["SENTENCE_SHAPE"] and built.assistant_text == f"문서에는 ‘{STEPS[0]}’라고 적혀 있습니다.[1]"


def test_a_sentence_without_an_answer_does_not_drop_the_others() -> None:
    built, reasons = reply("「접수함」에서 서류를 고릅니다. 담당자를 바꾸는 방법은 제공된 자료에 없습니다.", 1)
    assert reasons == ["NO_ANSWER"] and built.assistant_text == "「접수함」에서 서류를 고릅니다.[1]"


@pytest.mark.parametrize(("line", "text"), [
    ("「안내합니다. 확인」을 누른다.", "「안내합니다. 확인」을 누릅니다."),
    ("접수안내다.md 파일과 1.4.2 판본을 확인한다.", "접수안내다.md 파일과 1.4.2 판본을 확인합니다."),
    ("/api/forms/v1.2/list?page=1 경로로 서류 목록을 조회한다.", "/api/forms/v1.2/list?page=1 경로로 서류 목록을 조회합니다."),
])
def test_dots_inside_names_do_not_end_a_sentence(line: str, text: str) -> None:
    built, reasons = reply(text, 1, lines=(line,))
    assert reasons == [] and [item["text"] for item in built.payload["answer"]["sentences"]] == [text]


def test_two_sentences_about_values_are_judged_together() -> None:
    results, draft = drafted(need(operand({"state": fact("연결 상태", {"a": "ONLINE"})})))
    built, reasons = answered(results, draft, ("EQP-A의 연결 상태는 ONLINE입니다. EQP-A는 7번 재시도했습니다.", [1]))
    assert len(reasons) == 1 and "재시도" not in built.assistant_text and "ONLINE" in built.assistant_text
