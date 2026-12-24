"""문서 안내 문장을 원문과 대조하는 기준을 정하고 지킵니다.

원문은 docs/tc-classification-questions/reference-documents의 사용자 문서에서 옮겼고, 맞는 문장과 틀린 문장은 직접 썼습니다.
맞는 문장은 모델이 흔히 쓰는 풀어쓰기이고, 틀린 문장은 원문에 없는 단계·조건·버튼을 더하거나 뜻을 뒤집은 것입니다.
"""

import re

import pytest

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
