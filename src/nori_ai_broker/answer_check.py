"""작성 모델이 쓴 문장이 가리킨 사실만 말하는지 대조합니다.

문장은 하나씩 판정하며, 하나라도 어긋나면 그 문장을 버립니다. 버린 자리는 서버가 만든 문장이나 목록이 채우므로 값이 빠지지
않습니다. 따라서 확실하지 않은 표현은 통과시키지 않습니다.
"""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from itertools import pairwise

from .wire import mask_text

MASKED = "[마스킹]"
# 원천이 값은 있으나 공개하지 않는다고 보낸 표시와, 답에서 그 자리에 쓰는 말입니다.
UNDISCLOSED = "[비공개]"
UNDISCLOSED_TEXT = "비공개(값은 등록되어 있음)"
CONFIRMED_NONE = "(없음이 확정됨)"
NO_VALUE = "값 없음"
NOTHING = "없음"  # 확인한 목록이 비어 있음
CUT = "…(뒤 생략)"
# 문서 문장의 내용어가 가리킨 조각에 있어야 하는 비율입니다. tests/unit/test_document_sentences.py의 문장으로 쟀을 때 맞는 문장은
# 0.75 이상이고, 다른 검사로 걸리지 않는 틀린 문장은 0.65 이하였습니다.
DOCUMENT_OVERLAP = 0.7


@dataclass(frozen=True)
class Cell:
    label: str
    values: tuple[str, ...]  # 답에 보이는 표기입니다. 목록 자료는 원소마다 하나입니다
    key: bool = False  # 어느 행인지 가리키는 값
    long: bool = False  # 문장에 그대로 옮기지 않는 긴 글
    free: bool = False  # 로그·코드·사유처럼 자유롭게 쓴 글. 풀어 쓸 수 있고 모델에 보낸 만큼만 담습니다
    cut: bool = False  # 모델에 보내느라 뒤를 자른 글
    opposites: tuple[str, ...] = ()  # 같은 산출물에 등록된 다른 표시값
    empty: bool = False  # 확인한 목록이 비어 있음


@dataclass(frozen=True)
class Tally:
    """행을 센 결과 하나입니다. 값이 None이면 전체를 센 것입니다."""

    value: str | None
    count: str
    names: tuple[str, ...] = ()  # 그 값을 가진 행의 이름. 많으면 비어 있습니다


@dataclass(frozen=True)
class Fact:
    number: int
    need: str
    text: str  # 모델에 보내는 글
    support: str  # 문장을 대조하는 글. 자르지 않은 값과 대상·기간·이름표를 담습니다
    evidence: tuple[int, ...] = ()
    scopes: tuple[dict, ...] = field(default=(), repr=False)
    documents: tuple[dict, ...] = field(default=(), repr=False)
    keys: tuple[tuple[str, ...], ...] = ()  # 대상·행을 가리키는 말. 안쪽은 같은 뜻의 여러 표기입니다
    cells: tuple[Cell, ...] = ()
    period: tuple[str, str] | None = None
    counts: frozenset[str] = frozenset()  # 건수로 말할 수 있는 수
    whole: bool = False  # 요청한 범위를 전부 확인한 값
    zero: bool = False  # 없음이 확정된 사실
    caused: bool = False  # 원인 관계가 입증된 사실
    extremes: frozenset[str] = frozenset()  # LATEST, EARLIEST, LARGEST, SMALLEST
    ranked: str = ""  # 가장 크거나 작은 행을 고른 수의 이름표
    rivals: tuple[str, ...] = ()  # 같은 조회에 있는 다른 수의 이름표
    timed: bool = False  # ranked의 단위가 시간이라 길다·느리다로 말하는 수
    order: tuple[str, str, int | None] | None = None  # 견준 두 이름과 앞 값이 큰지(1)·같은지(0)·작은지(-1). 크기가 없으면 None
    calculated: bool = False  # 비교·합계·차이처럼 서버가 계산한 사실
    names: tuple[tuple[str, ...], ...] = ()  # 계산에 쓴 대상. 안쪽은 같은 대상의 여러 표기입니다
    operands: tuple[str, ...] = ()  # names와 같은 순서의 값
    tallies: tuple[Tally, ...] = ()
    total: str | None = None  # tallies가 센 행의 수
    row: bool = False  # 목록의 행 하나를 그대로 옮긴 사실
    single: bool = False  # 행이 하나뿐이거나 골라낸 한 행이라, 이름만 말해도 답이 되는 사실
    current: bool = False  # 기간을 말했지만 현재 값만 있는 사실
    document: bool = False
    conditions: tuple[tuple[tuple[str, ...], bool], ...] = ()  # 문장이 꼭 말해야 하는 조건. (같은 뜻의 표기, 그 값을 뺐는지)입니다
    overall: tuple[str, ...] = ()  # 조건을 견준 모든 행의 수와, 원천이 센 전체 건수
    partial: bool = False  # 일부 행만 읽고 센 사실
    listed: tuple[str, ...] = ()  # 빠짐없이 읽은 칸의 모든 값
    clocked: bool = False  # operands가 시각인 비교
    shared: tuple[tuple[str, ...], tuple[tuple[str, ...], ...]] | None = None  # 견준 목록에 모두 있는 값과, names 순서로 그쪽에만 있는 값
    columns: tuple[tuple[str, tuple[str, ...]], ...] = ()  # 같은 조회에서 빠짐없이 읽은 글자 칸들. (이름표, 모든 값)입니다


_SENTENCE_END = re.compile(r"(?:니다|세요|십시오|까요|[어아여해]요|[에예]요|네요|지요|죠)\.?$")
_QUOTE = re.compile(r"「([^」]*)」|『([^』]*)』|‘([^’]*)’|“([^”]*)”|\"([^\"]*)\"|'([^']*)'")
_WORD = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.\-/:+#@$]*[A-Za-z0-9])?")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_COUNTER = re.compile(r"\s*(?:여\s*)?(?:건|개|대|회|번|명|곳|종|가지|차례)")
_MEASURE = re.compile(r"\s*(?:초|분|시간|일|주|개월|년|퍼센트|%|배|도|원|자)")
_NUMERALS = {"한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10,
             "열한": 11, "열두": 12, "스무": 20}
_NUMERAL = re.compile(r"(?<![가-힣])(열한|열두|다섯|여섯|일곱|여덟|아홉|스무|한|두|세|네|열)\s*(?=(?:건|개|대|회|번|명|곳|종|가지|차례)(?![가-힣]{2}))")
_STAMP = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?(?!\d)")
_CLOCK = re.compile(r"(?<![\d:.])(\d{1,2}):(\d{2})(?::(\d{2}))?(?![\d:])")
_KOREAN_TIME = re.compile(
    r"(?<!\d)(?<!최근 )(?=\d|오전|오후|새벽|아침|낮|저녁|밤)(?:(\d{4})년\s*)?(?:(\d{1,2})월\s*)?(?:(\d{1,2})일(?!\s*(?:간|동안|이내|치))\s*)?"
    r"(?:(?:(오전|오후|새벽|아침|낮|저녁|밤)\s*)?(\d{1,2})시(?!간)(?:\s*(\d{1,2})분)?(?:\s*(\d{1,2})초)?)?"
)
_RELATIVE = re.compile(r"엊그제|그저께|그제|어제|오늘|내일|지난\s*(?:주|달|해|밤)|이번\s*(?:주|달)|어젯밤|간밤|방금|조금\s*전|아까|최근\s*(?=\d)")
_CLAUSE = re.compile(r"(?<!\d),\s*|,\s+|;\s*|(?<=[고며])\s+|(?<=지만)\s+|(?<=는데)\s+|(?<=반면)\s+")
_NEGATION = re.compile(r"없|않|아니|아닙|못\s*[하했합]|불가|미확인|(?<!\d)0\s*(?:건|개|대|회)|한\s*(?:건|개|대|번)도")
_CAUSE = re.compile(r"때문|원인|이유|사유|탓|(?<![가-힣])인(?:해|하여|한)(?![가-힣])|기인|덕분|유발|초래|영향")
_CAUSE_WORDS = frozenset("때문 원인 이유 사유 탓 인하 기인 덕분 유발 초래 영향".split())
_CAUSE_LABEL = re.compile(r"사유|이유|원인")
_TOTAL = re.compile(r"모두|모든|전부|전체|전량|총\s|유일|뿐|항상|매번|빠짐없")
_LATEST = re.compile(r"마지막|최종|최신|최근(?!\s*\d)|가장\s*늦")
_EARLIEST = re.compile(r"최초|처음|(?<![가-힣])첫|맨\s*먼저|가장\s*(?:먼저|이른|이르|빠르|빠른)")
_CALCULATED = re.compile(r"보다|(?<![가-힣])더\s|(?<![가-힣])덜\s|가장(?!\s*(?:최근|늦|먼저|이른|이르|빠르|빠른))|최다|최대|최소|최고|최저|차이|합계|(?<![가-힣])합[치하쳐]"
                         r"|증가|감소|(?<!오)늘[어었]|줄[어었]|초과|미만|이하|(?<!것\s)(?<!것)같습니다|동일|똑같|다릅|다르|평균|비율|퍼센트|%")
_CLAIM = re.compile(r"정상|문제|양호|안정|이상|원활|심각|위험|추정|가능성|아마|것\s*같|듯\s*[하합]|예상|예정|필요")
_LARGER = re.compile(r"많|크|큽|높|초과")
_SMALLER = re.compile(r"적(?=습|은|고|으|어)|작|낮|미만")
_LATER = re.compile(r"늦|나중|뒤에|뒤입|이후")
_TIME_ORDER = frozenset("빠르 늦 먼저 앞서".split())
_EARLIER = re.compile(r"먼저|앞서|앞섰|앞선|앞섭|빠르|빠릅|빨랐|이르|이릅|일찍|이전")
_SAME = re.compile(r"같|동일|똑같")
_DIFFERENT = re.compile(r"다르|다릅|다른")
# 가장 크거나 작은 수를 말하는 말입니다. 앞쪽은 시간에만, 가운데는 시간이 아닌 수에만, 끝은 둘 다에 씁니다.
_LONGEST = re.compile(r"느리|느린|느렸|느립|느려|오래|(?<![가-힣])(?:길[었고며]|깁니|긴(?=\s))|최장")
_MOST = re.compile(r"많|높|최다|최고")
_BIGGEST = re.compile(r"(?<![가-힣])(?:큽|큰(?=\s)|크고|크며|컸)|최대")
_SHORTEST = re.compile(r"빠르|빠른|빨랐|빠릅|짧|최단")
_FEWEST = re.compile(r"(?<![가-힣])적[은었습고]|낮|최저")
_SMALLEST = re.compile(r"(?<![가-힣])작[은았습고]|최소")
_SUPERLATIVE = re.compile(r"가장\s*(?=느리|느린|느렸|느립|느려|오래|길|깁|긴|많|높|큽|큰|크|컸|빠르|빠른|빨랐|빠릅|짧|적|낮|작)\S*|최[장다고대단저소]")
_RANK_WORDS = frozenset("느리 오래 걸리 길 빠르 짧 높 낮 소요".split())
_ORDINAL = re.compile(r"(?:두|세|네|다섯|여섯|일곱|여덟|아홉|열|\d+)\s*(?:번째|위(?![가-힣])|위로|등으로)")
# 앞말의 뜻을 뒤집는 말입니다. "사용 안 함", "등록되지 않음"처럼 다른 등록 값을 품은 값을 구분합니다.
_DENIED_ENDING = re.compile(r"\s*(?:안\s*[함됨]|[하되]지\s*않음)$")
_DENIED = r"\s*(?:을|를|이|가|은|는)?\s*(?:안\s*[하한할함합했해되된될됐됨돼됩]|[하되]지\s*(?:는\s*)?(?:않|못))"
_SCREEN_NAME = re.compile(r"([가-힣A-Za-z0-9_-]+)\s*(?:버튼|메뉴|탭|카드|아이콘|체크박스|입력란|검색란)")
_SOURCE_CLAUSE = re.compile(r"[.,;\n|=]|(?<=[고며])\s+|(?<=지만)\s+|(?<=면)\s+|(?<=[아어해]서)\s+")
# 부정을 견줄 때는 이유와 양보의 절도 나눕니다. "A하지 않으므로 B합니다"의 부정은 A의 것입니다.
_POLARITY_CLAUSE = re.compile(_SOURCE_CLAUSE.pattern + r"|(?<=므로)\s+|(?<=더라도)\s+|(?<=는데)\s+")
_SOURCE_NEGATION = re.compile(r"없|않|아니|아닙|아님|못\s*[하했합]|못하|불가|금지|마세요|마십시오|말고|(?<![가-힣])안\s|피[하한할합해]")
_MODIFIER_NEGATION = re.compile(r"(?:없|않|아닌|못한)(?:는|은|이|던)?\s+(?=[가-힣A-Za-z「])")  # "노드가 없는 빈 곳"처럼 꾸미는 말
# "-었다면", "-었을 때"의 과거형은 조건을 말할 뿐 이미 했다는 말이 아닙니다.
_CONDITION = frozenset("다면 으면 면 거든 더라도 어도 아도".split())
# "반드시 …라고 할 수 없다"의 부사는 단정을 약하게 할 뿐이므로 근거를 따로 찾지 않습니다. "반드시 …하지 않아야 한다"는 강한 말입니다.
_SOFTENED = re.compile(r"(?:반드시|꼭|무조건)(?=[^.,;]*(?:수(?:는|가)?\s*없|지(?:는)?\s*않(?!아야|도록|게)|아닙|아니(?!어야)))")
_PREFIXED = re.compile(r"(?<![가-힣])([비미불])([가-힣]{2})")
# 보고하는 말이라 어느 사실에나 쓸 수 있는 낱말입니다. 상태·원인·평가를 뜻하는 말은 넣지 않습니다.
_REPORTING = frozenset((
    "있 존재 되 하 이 보이 나오 나타나 알리 드리 남 보 받 읽 찾 속하 대하 관하 따르 위하 통하 가지 지나 이루어지 들 가리키 "
    "확인 조회 기록 발생 현재 지금 상태 값 결과 전체 모두 전부 그중 중 가운데 나머지 각 해당 설비 장비 시각 시간 기간 기준 이름 목록 건수 개수 "
    "사이 동안 시간대 실제 구간 범위 항목 내용 정보 자료 포함 표시 관측 질문 요청 대상 다음 아래 위 경우 총 함께 마지막 처음 최초 최근 첫 가장 "
    "원문 행 더 같 다르 많 적 크 작 차이 합계 비교 없 않 아니"
).split())
_NEUTRAL = frozenset("값 버튼 단추 있 되 하 이 보 주 가 오 두 쓰 다음 먼저 이후 이어서 그 뒤 후 전 때 경우 방법 순서 단계 안내 설명 사용 이용 수 것 위하 대하 따르 통하 다시 바로 또 또는 및 문서 섹션 절차 해당 가능".split())


# 화면 안내에서 같은 조작을 가리키는 말들입니다. 삭제·저장·취소처럼 결과가 다른 말은 묶지 않습니다.
_SAME_ACTION = tuple(frozenset(words.split()) for words in (
    "누르 클릭 선택 고르 체크 지정", "열 열리 들어가 이동 진입 접속 펼치 가", "확인 보 살펴보 조회 읽 알아보 찾 찾아보 파악 점검 검색 알",
    "입력 적 쓰 기입 작성 넣 채우 기재", "사용 이용 활용 쓰", "표시 보이 나타나 뜨 나오 표기 보여주", "담 포함 들어가 갖추", "줄이 낮추 줄",
    "나누 구분 구별 분리 분류", "발생 생기 일어나 반복", "바꾸 변경 수정 고치 바뀌", "시작 실행 진행 수행", "맞추 일치 맞", "더하 추가", "끝나 종료 완료 마치 끝내", "만들 생성 만들어지",
    "적용 반영", "알리 안내 통지", "막 제한 차단 막히", "기다리 대기", "설정 정하 지정", "거치 통하 지나", "따르 참고 참조"))
# 어느 절에나 쓸 수 있는, 동작이 아닌 서술어입니다.
_PLAIN_PREDICATES = frozenset("있 없 되 하 이 아니 같 다르 따르 위하 대하 의하 관하 통하 이루어지 구성 해당 가능 필요 좋 많 적 크 작 원하 주 않 말 두 잇 맞추 넘 잊 잊어버리 가지".split())
_COMMON_LABELS = frozenset("발생 현재 전체 기준".split())
# 로그와 코드에 자주 나오는 영문의 뜻입니다. 여기 없는 말은 원문에 있는 것으로 보지 않습니다.
_GLOSSARY = {
    "timeout": "타임아웃 시간 초과", "fail": "실패", "failure": "실패", "error": "에러 오류", "exception": "예외 오류", "send": "전송 송신 보내다",
    "sender": "전송 송신", "receive": "수신 받다", "retry": "재시도", "attempt": "시도", "max": "최대", "maximum": "최대", "min": "최소",
    "minimum": "최소", "connect": "연결 접속", "connection": "연결 접속", "disconnect": "끊김 끊기다 해제", "reconnect": "재연결 재접속",
    "refuse": "거부 거절", "reject": "거부 거절", "deny": "거부", "denied": "거부", "invalid": "잘못되다 유효", "missing": "누락 없다 빠지다",
    "found": "찾다 발견", "duplicate": "중복", "expire": "만료", "queue": "큐 대기열", "offset": "오프셋", "message": "메시지", "handler": "처리기 핸들러",
    "handle": "처리", "process": "처리", "parse": "해석 파싱", "publish": "발행", "consume": "소비", "consumer": "소비자 컨슈머", "producer": "생산자 프로듀서",
    "topic": "토픽", "partition": "파티션", "start": "시작", "stop": "중지 정지", "restart": "재시작", "close": "닫다 종료 닫히다", "open": "열다 열리다",
    "session": "세션", "socket": "소켓", "port": "포트", "host": "호스트", "server": "서버", "client": "클라이언트", "request": "요청", "response": "응답",
    "reply": "응답", "cancel": "취소", "abort": "중단", "complete": "완료", "success": "성공", "succeed": "성공", "wait": "대기 기다리다", "lock": "잠금",
    "limit": "제한 한도", "exceed": "초과 넘다", "full": "가득 차다", "empty": "비다", "null": "널 없다", "delay": "지연", "interval": "간격 주기",
    "interrupt": "중단", "unavailable": "사용 불가", "unknown": "알 수 없다", "validation": "검증", "validate": "검증", "permission": "권한",
    "version": "버전", "load": "불러오다 로드", "save": "저장", "delete": "삭제", "create": "생성", "update": "갱신 수정", "dead": "실패", "letter": "메시지",
    "after": "후 뒤 이후", "before": "전 이전", "drop": "버리다 유실", "skip": "건너뛰다", "warn": "경고", "count": "횟수 건수", "last": "마지막", "first": "첫 처음",
    # 아래는 nori-tc-gateway·business·ui-backend의 로그 문구에서 자주 나온 순서로 채운 말입니다.
    "gateway": "게이트웨이", "business": "비즈니스", "work": "작업", "runtime": "런타임", "task": "작업", "outcome": "결과", "target": "대상",
    "redis": "레디스", "model": "모델", "coordination": "조정", "deploy": "배포", "state": "상태", "operation": "작업 동작", "reason": "사유 이유",
    "command": "명령", "kafka": "카프카", "equipment": "설비 장비", "eqp": "설비 장비", "plugin": "플러그인", "initialize": "초기화", "outbound": "송신 발신",
    "inbound": "수신", "group": "그룹", "action": "동작 조치", "mailbox": "메일박스", "entry": "항목", "route": "경로 라우팅", "property": "속성 설정",
    "lease": "임대", "bind": "바인딩", "unbound": "해제", "status": "상태", "channel": "채널", "context": "컨텍스트", "relay": "중계 전달",
    "source": "원천 출처", "lifecycle": "수명 주기", "cache": "캐시", "active": "활성", "workflow": "워크플로 워크플로우", "trace": "추적", "ready": "준비",
    "component": "구성 요소", "code": "코드", "user": "사용자", "enable": "활성 사용", "disable": "비활성", "defer": "보류 미루다", "already": "이미",
    "payload": "본문 페이로드", "shard": "샤드", "fence": "차단", "unload": "언로드", "transport": "전송", "template": "템플릿", "quarantine": "격리",
    "event": "이벤트", "carrier": "캐리어", "preload": "미리", "executor": "실행기", "type": "유형 형식 타입", "sync": "동기화", "remove": "제거 삭제",
    "profile": "프로파일 프로필", "listener": "리스너", "data": "데이터 자료", "mismatch": "불일치", "match": "일치", "check": "확인 검사",
    "catalog": "카탈로그", "startup": "시작 기동", "shutdown": "종료", "delayed": "지연", "blank": "비다 공백", "apply": "적용", "applied": "적용",
    "overflow": "넘치다 초과", "local": "로컬", "index": "색인 인덱스", "run": "실행", "running": "실행", "execute": "실행", "resolve": "해결 확인",
    "release": "해제", "registry": "레지스트리", "register": "등록", "read": "읽다", "write": "쓰다", "memory": "메모리", "item": "항목", "accept": "수락 접수",
    "security": "보안", "repair": "복구", "record": "기록", "pending": "대기 보류", "ownership": "소유권", "owner": "소유자", "configuration": "설정 구성",
    "compensation": "보상", "transition": "전환", "token": "토큰", "timer": "타이머", "select": "선택", "scheduler": "스케줄러", "scenario": "시나리오",
    "report": "보고", "previous": "이전", "policy": "정책", "lookup": "조회", "ignore": "무시", "fallback": "대체", "end": "종료 끝나다", "commit": "커밋",
    "stale": "오래되다", "consecutive": "연속", "threshold": "임계값 기준", "lot": "로트", "order": "주문", "cannot": "불가",
}
_ENGLISH = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_SEGMENT = re.compile(r"[\n;,{}|]")
_REASON = re.compile(r"(?:reason|cause|caused\s+by|because(?:\s+of)?|due\s+to|사유|이유|원인)\s*[=:]?\s*([^\n;,|]+)", re.IGNORECASE)
# 앞의 일이 뒤의 실패를 일으켰다고 잇는 말입니다.
_CAUSAL_LINK = re.compile(r"(?:으로|로|하여|되어|해서|돼서|아서|어서|여서|져서|나서)\s+(?=(?:\S+\s+){0,3}?\S*(?:실패|오류|에러|거부|거절|중단|종료|끊|취소|못\s*[하했]))")
_SOURCE_DENIAL = re.compile(r"\b(?:not|no|cannot|can't|unable|without|never)\b|없|않|못", re.IGNORECASE)
_SOURCE_TROUBLE = re.compile(r"fail|refus|reject|den(?:y|ied)|miss|invalid|unavail|timeout|null|empty", re.IGNORECASE)
_CONNECTIVE = re.compile(r"(?<=[고며]),?\s+|(?<=지만),?\s+|(?<=는데),?\s+|(?<=반면),?\s+|;\s*|\.\s+")
_OPEN_LIST = re.compile(r"등(?=\s|의|이|을|은|에|$)|포함|비롯")
_HANGUL = re.compile(r"(?=.*[가-힣].*[가-힣])[가-힣 ]+")
_PARTICLE = re.compile(r"값\s*(?:은|는|이|가|을|를|과|와|의|에|에서|에는|에서는|으로|로|도|만|부터|까지)(?![가-힣])")


def _spaced(text: str) -> str:
    return " ".join(text.split())


def _words(text: str) -> frozenset[str]:
    return frozenset(_WORD.findall(re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)))


def _times(text: str) -> list[tuple[str, tuple[int | None, ...], frozenset[int] | None]]:
    """글에 나온 날짜·시각입니다. (원문, (년, 월, 일, 분, 초), 될 수 있는 시)이고 말하지 않은 단위는 None입니다."""
    found = []

    def take(match, year, month, day, hours, minute, second):
        number = [None if part is None else int(part) for part in (year, month, day, minute, second)]
        found.append((match[0].strip(), tuple(number), hours))
        return " " * len(match[0])

    def korean(match):
        year, month, day, half, hour, minute, second = match.groups()
        if not (month or day or hour):
            return match[0]
        hours = None
        if hour is not None:
            hours = {int(hour)}
            if half in {"오전", "아침"}:
                hours = {int(hour) % 12}
            elif half == "오후":
                hours = {int(hour) % 12 + 12}
            elif half:
                hours = {int(hour) % 24, (int(hour) + 12) % 24}
        return take(match, year, month, day, None if hours is None else frozenset(hours), minute, second)

    text = _STAMP.sub(lambda m: take(m, m[1], m[2], m[3], None if m[4] is None else frozenset({int(m[4])}), m[5], m[6]), text)
    text = _CLOCK.sub(lambda m: take(m, None, None, None, frozenset({int(m[1])}), m[2], m[3]), text)
    _KOREAN_TIME.sub(korean, text)
    return found


def _without_times(text: str) -> str:
    for literal, _, _ in sorted(_times(text), key=lambda item: -len(item[0])):
        text = text.replace(literal, " ")
    return text


def _same_time(mention, stamp) -> bool:
    _, parts, hours = mention
    _, known, exact = stamp
    return (all(part is None or part == other for part, other in zip(parts, known, strict=True))
            and (hours is None or exact is not None and bool(hours & exact)))


def _contains(text: str, value: str) -> bool:
    """값이 글에 그대로 나오는지 봅니다. 시각은 일부 단위만 말해도 같은 시각이면 나온 것입니다."""
    if _STAMP.fullmatch(value):
        stamp, = _times(value)
        return any(_same_time(mention, stamp) for mention in _times(text))
    if value in {"예", "아니요"}:
        return re.search(rf"(?<![가-힣]){value}(?=$|[^가-힣]|입니다|이며|이고)", text) is not None
    if _NUMBER.fullmatch(value):
        return value in _words(_without_times(text))
    return re.search(_pattern(value), _spaced(text)) is not None


def _loose(value: str) -> str:
    return r"\s*".join(map(re.escape, value.split()))


def _pattern(value: str) -> str:
    if value == UNDISCLOSED_TEXT:
        return re.escape(UNDISCLOSED_TEXT) + "|비공개"
    if _HANGUL.fullmatch(value):
        # "연결됨"을 "연결되어"로 풀어 쓴 것도 같은 값입니다. "비활성"의 "활성"과 "사용 안 함"의 "사용"은 다른 값입니다.
        if _DENIED_ENDING.search(value):
            return _opposite(value)
        return rf"(?<![비미불]){_opposite(value)}(?!{_DENIED}|지\s*(?:않|못))"
    pattern = re.escape(_spaced(value))
    if value[:1].isascii() and value[:1].isalnum():
        pattern = r"(?<![A-Za-z0-9_.-])" + pattern
    if value[-1:].isascii() and value[-1:].isalnum():
        pattern += r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
    return pattern


def _names(cited: list[Fact]) -> list[str]:
    """대상과 행을 가리키는 말 가운데 숫자가 든 것입니다. 긴 것부터 돌려줍니다."""
    names = {name for fact in cited for group in (*fact.keys, *fact.names) for name in group}
    names |= {name for fact in cited for tally in fact.tallies for name in tally.names}
    names |= {value for fact in cited for cell in fact.cells if cell.key and not cell.free for value in cell.values}
    return sorted((name for name in names if re.search(r"\d", name) and not _NUMBER.fullmatch(name) and not _STAMP.search(name)),
                  key=len, reverse=True)


def _unnamed(text: str, names: Iterable[str]) -> str:
    """이름 속의 숫자를 값이나 건수로 읽지 않도록 이름을 뺍니다."""
    for name in names:
        text = re.sub(_pattern(name), "\ue000", text)
    return text


# 질문이 가리킨 칸과 값

# 낱말 뒤에 붙어도 같은 낱말인 조사와 어미입니다. "완료 보고서"의 "완료 보고"나 "송신기"의 "송신"은 다른 낱말입니다.
_WORD_END = r"(?=$|[^가-힣]|(?:으로|로|은|는|이|가|을|를|과|와|의|에|도|만|이나|나|하고|이랑|랑|하[는여던]|한|된|했|됐|되|돼|이?라[는고]|측|쪽|뿐|까지|부터|마다|보다|별))"
# "LOT 접수라는 서류"의 이름은 "LOT 접수"이지 "접수"가 아닙니다. 앞말에 조사나 꾸미는 어미가 붙었으면 따로 부른 것입니다.
_CALLED = re.compile(r"이?라는")
_LONGER_NAME = re.compile(r"[A-Za-z0-9가-힣]*(?:[A-Za-z0-9]|[가-힣](?<![은는이가을를에의로과와도만서한된인든할]))\s+$")
_LEFT_OUT = re.compile(r"\s*(?:\([^)]*\))?\s*(?:을|를|이|가|은|는)?\s*(?P<between>[가-힣]+\s+)?(?:말고|제외|빼고|뺀|아닌|외에|이외)")
_ALONGSIDE = re.compile(r"\s*(?:\([^)]*\))?\s*(?:과|와|,|·|및|이나|나|하고|이랑|랑)?\s*")
_ASKED_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_ASKED_FOR = re.compile(r"\s*(?:이?라는|이?란(?![가-힣])|(?:이|가|은|는|도)?\s*(?:\S+\s+)?(?:있|포함|등록|부여))")
_PART_OF_NAME = re.compile(r"[`'\"’”]?\s*(?:으로|로)\s*(?:시작|끝)|\s*접두")  # "EQP_READ로 시작하는"은 이름 전체가 아닙니다
_BLANKS = re.compile(r"(?:비어\s*있는|(?<![가-힣])빈|(?:공란|공백)인|값이?\s*없는)\s*(?:\S+\s+)?(?:행|항목|칸|이름|기록|건)")
_ROW_BY_ROW = re.compile(r"각각|따로|빠짐없|항목별|시각별|하나씩|(?:모두|전부)\s*보여")


def _said_in(text: str, value: str) -> list[tuple[int, int]]:
    """값이나 이름표가 낱말로 나온 자리입니다. "송수신"의 "수신"처럼 다른 낱말의 일부이면 세지 않습니다."""
    pattern = _loose(value)
    pattern = (r"(?<![가-힣])" if "가" <= value[0] <= "힣" else r"(?<![A-Za-z0-9_.-])") + pattern
    pattern += _WORD_END if "가" <= value[-1] <= "힣" else r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
    return [match.span() for match in re.finditer(pattern, text, re.IGNORECASE)]


def question_words(question: str, names: Iterable[str]) -> str:
    """질문에서 대상 이름과 기간으로 읽은 부분을 뺀 글입니다."""
    return _RELATIVE.sub(" ", _without_times(_unnamed(question, sorted(names, key=len, reverse=True))))


def row_by_row(text: str) -> bool:
    """행을 하나씩 보여 달라고 했는지입니다."""
    return _ROW_BY_ROW.search(text) is not None


def asks_blanks(text: str) -> bool:
    """값이 빈 행이 있는지 물었는지입니다."""
    return _BLANKS.search(text) is not None


_ONLY_COLUMN = re.compile(r"\s*(?:의\s*)?(?:이름|값|코드|번호|목록)?\s*만(?![가-힣])")
_WITHOUT_COLUMN = re.compile(r"\s*(?:칸|열|항목|값)?\s*(?:을|를|은|는|이|가)?\s*(?:빼|뺀|제외|말고|없이)")
_REGARDLESS = re.compile(r"\s*(?:(?:의|을|를|에|과|와)\s*)?(?:(?:구분|구별|상관|관계|차이)(?:을|를|은|는|이|가)?\s*(?:없이|말고|(?:하지|두지)\s*(?:않|말))|무관|가리지\s*(?:않|말))")
_COLUMN_NOUN = re.compile(r"(?:이름|명|ID|번호|코드|시각|날짜|상태|방향|모드|단계|사유|내용|본문|건수|출처|값|버전)$")

_RECORD_NOUN = re.compile(r"(?:항목|기록|내역|자료|이벤트|건)$")  # 칸이 아니라 행 전체를 부르는 말


def _own_label_words(labels: dict[str, str]) -> dict[str, set[str]]:
    """이름표마다 그 칸만의 낱말입니다."""
    words = {name: {re.sub(r"(?<=[가-힣]{2})의$", "", word) for word in label.split()} for name, label in labels.items()}
    return {name: own - set().union(*(other for key, other in words.items() if key != name)) for name, own in words.items()}


def pointed_labels(text: str, labels: dict[str, str]) -> list[str]:
    """이름표에서 그 칸만의 낱말이 질문에 나온 산출물입니다. "방향 구분 없이"와 "이름은 빼고"는 그 칸을 물은 말이 아닙니다."""
    return [name for name, own in _own_label_words(labels).items()
            if any(not _REGARDLESS.match(text, end) and not _WITHOUT_COLUMN.match(text, end) for word in own for _, end in _said_in(text, word))]


def shown_labels(text: str, labels: dict[str, str], patterns: dict[str, tuple[str, ...]]) -> tuple[bool, list[str]]:
    """"작업 이름만"처럼 부른 칸만 보여 달라고 했는지와, "이름은 빼 주세요"나 "방향 구분 없이"처럼 묻지 않은 산출물입니다.

    `patterns`는 등록에서 그 칸을 부르는 말입니다. "통신 기록만"의 기록이나 "일부 항목만"의 항목처럼 칸이 아니라 행을 부르는 말은 세지 않습니다.
    """
    spans = {(start, end, name) for name, own in _own_label_words(labels).items() for word in own
             for form in ((word, word[:-1] + " 이름") if len(word) > 2 and word.endswith("명") else (word,)) for start, end in _said_in(text, form)}
    spans |= {(*match.span(), name) for name, found in patterns.items() for pattern in found for match in re.finditer(pattern, text, re.IGNORECASE)
              if _COLUMN_NOUN.search(match[0])}
    ordered = sorted(spans)
    dropped: set[tuple[int, int, str]] = set()
    for span in reversed(ordered):
        if _WITHOUT_COLUMN.match(text, span[1]) or _REGARDLESS.match(text, span[1]) or any(_ALONGSIDE.fullmatch(text[span[1]:other[0]]) for other in dropped if other[0] >= span[1]):
            dropped.add(span)
    exact = any(_ONLY_COLUMN.match(text, end) and not _RECORD_NOUN.search(text[start:end]) for start, end, _ in ordered)
    return exact, list(dict.fromkeys(name for _, _, name in ordered if any(name == other[2] for other in dropped)))


_WHEN_EMPTY = re.compile(r"\s*(?:이|가|은|는)?\s*(?:없|비어\s*있)(?:으면|다면)\s[^.?!]*?(?:표시|적어|적고|알려|보여|말해)")


def told_when_empty(text: str, patterns: dict[str, tuple[str, ...]]) -> list[str]:
    """"작업 번호가 없으면 빈 목록으로 표시하고"처럼 값이 없을 때 적을 말까지 정해 준 산출물입니다. 그 칸을 물은 말입니다."""
    return [name for name, found in patterns.items() if any(_WHEN_EMPTY.match(text, match.end()) for pattern in found for match in re.finditer(pattern, text, re.IGNORECASE))]


def asked_values(text: str, columns: dict[str, dict[str, tuple[str, ...]]]) -> tuple[list[dict], str]:
    """질문이 부른 칸의 값입니다. `columns`는 산출물마다 {원래 값: 질문에 나올 수 있는 표기}입니다.

    칸마다 {"output", "values", "excluded"}를 돌려주고, 읽은 부분을 뺀 나머지 글을 함께 돌려줍니다. "송신은 빼고"처럼 뺀 값은
    excluded가 참입니다.
    """
    found = [(start, end, name, raw) for name, values in columns.items() for raw, forms in values.items()
             for form in dict.fromkeys(forms) for start, end in _said_in(text, form)
             if not (_CALLED.match(text, end) and _LONGER_NAME.search(text[:start]))]
    kept: list[tuple[int, int, str, str]] = []
    for item in sorted(found, key=lambda item: item[0] - item[1]):
        if not any(item[0] < other[1] and other[0] < item[1] for other in kept):
            kept.append(item)
    kept.sort()
    left_out = [False] * len(kept)
    for index in reversed(range(len(kept))):
        _, end, name, _ = kept[index]
        following = kept[index + 1] if index + 1 < len(kept) else None
        match = _LEFT_OUT.match(text, end)
        left_out[index] = bool(match) and (following is None or match.end() <= following[0]) or (
            following is not None and following[2] == name and left_out[index + 1] and bool(_ALONGSIDE.fullmatch(text[end:following[0]])))
    filters = []
    for name in dict.fromkeys(item[2] for item in kept):
        chosen = [list(dict.fromkeys(item[3] for item, out in zip(kept, left_out, strict=True) if item[2] == name and out == wanted))
                  for wanted in (False, True)]
        filters.append({"output": name, "values": chosen[0] or chosen[1], "excluded": not chosen[0]})
    for start, end, _, _ in reversed(kept):
        text = text[:start] + "\ue001" + text[end:]
    return filters, text


def asked_names(text: str, vocabulary: frozenset[str]) -> list[str]:
    """질문에 나온 영문·숫자 이름입니다. 등록에 쓰인 업무 용어와, 이름이라고 볼 근거가 없는 영문 낱말은 뺍니다."""
    names = []
    for match in _WORD.finditer(text):
        name = match[0]
        if (not _ASKED_NAME.fullmatch(name) or name.casefold() in vocabulary or mask_text(name) != name
                or _LEFT_OUT.match(text, match.end()) or _PART_OF_NAME.match(text, match.end())):
            continue
        if re.search(r"[\d_]", name) or name.isupper() and len(name) > 2 and _ASKED_FOR.match(text, match.end()):
            names.append(name)
    return list(dict.fromkeys(names))


def _states(text: str, condition: tuple[tuple[str, ...], bool]) -> bool:
    """문장이 조건을 뒤집지 않고 말했는지 봅니다."""
    forms, excluded = condition
    ends = [end for form in dict.fromkeys(forms) for _, end in _said_in(text, form)]
    return bool(ends) and all(bool(_LEFT_OUT.match(text, end)) == excluded for end in ends)


def _without_share(text: str, cited: list[Fact]) -> str:
    """"전체 524건 중 확인한 99건"의 전체는 원천이 센 수이지 모두 확인했다는 말이 아닙니다."""
    known = {number for fact in cited if fact.partial for number in fact.overall}
    return _READ_SHARE.sub(lambda match: " " if match[1] in known else match[0], text)


def _by_condition(text: str, cited: list[Fact]) -> list[tuple[str, list[Fact]]] | None:
    """조건이 다른 사실을 함께 가리킨 문장을 조건마다 나눕니다. 말하지 않은 조건이 있으면 None입니다."""
    groups: dict[tuple, list[Fact]] = {}
    for fact in cited:
        if fact.conditions:
            groups.setdefault(fact.conditions, []).append(fact)
    if len(groups) < 2:
        return [(text, cited)] if all(_states(text, condition) for conditions in groups for condition in conditions) else None
    common = set.intersection(*map(set, groups))
    if not all(_states(text, condition) for condition in common):
        return None
    parts: list[tuple[str, list[Fact], tuple]] = []
    for clause in filter(None, _CLAUSE.split(text)):
        said = [conditions for conditions in groups if all(_states(clause, condition) for condition in conditions if condition not in common)]
        if len(said) > 1 or not said and not parts:
            return None
        if said and not (parts and parts[-1][2] == said[0]):
            parts.append((clause, groups[said[0]], said[0]))
        else:
            parts[-1] = (f"{parts[-1][0]}, {clause}", *parts[-1][1:])
    return [part[:2] for part in parts] if {part[2] for part in parts} == set(groups) else None


_NOTHING_THERE = re.compile(r"(?:(?:존재하지|(?:들어\s*)?있지)\s*않|없|비어\s*있)(습니다|어요|고|으며|는)")
_NOTHING_FORMS = {"습니다": "입니다", "어요": "이에요", "고": "이고", "으며": "이며", "는": "인"}


_THERE = re.compile(r"(?:이|가|도|은|는)\s*(?:있|존재하)(?:습니다|어요|고|으며)|존재(?:합니다|하고|하며)")


def _emptied(text: str, cited: list[Fact]) -> str | None:
    """빈 목록을 확인한 칸이 "없습니다"라고 한 절을 그 칸의 값을 말한 절로 바꿉니다. 빈 칸이 "있습니다"라고 했으면 None입니다."""
    cells = [cell for fact in cited for cell in fact.cells]
    if not any(cell.empty for cell in cells):
        return text
    words = [({re.sub(r"(?<=[가-힣]{2})의$", "", word) for word in cell.label.split()}, cell) for cell in cells]
    filled = set().union(*(own for own, cell in words if not cell.empty)) - _COMMON_LABELS
    empty = set().union(*(own for own, cell in words if cell.empty)) - _COMMON_LABELS
    pieces = re.split(f"({_CLAUSE.pattern})", text)
    for index in range(0, len(pieces), 2):
        piece = pieces[index]
        if any(word in piece for word in empty - filled) and not any(word in piece for word in filled - empty) and not any(
                _contains(piece, value) for cell in cells if not cell.empty and not cell.key for value in cell.values):
            pieces[index] = _NOTHING_THERE.sub(lambda match: NOTHING + _NOTHING_FORMS[match[1]], piece)
            if pieces[index] == piece and _THERE.search(piece + (pieces[index + 1] if index + 1 < len(pieces) else "")):
                return None
    return "".join(pieces)


_ABSENCE = re.compile(r"(?P<head>.*\S)\s*(?:은|는|이|가|도)\s+(?:[가-힣]+\s+){0,2}?(?:없|않|있지\s*않)")
_NAME_TAGS = frozenset({"NNG", "NNP", "NNB", "NR", "SL", "SN", "SH", "XR", "XPN", "XSN"})


def _unlisted(text: str, cited: list[Fact], question: str, facts: list[Fact]) -> bool:
    """질문이 물은 한국어 이름이, 빠짐없이 읽은 칸에 없다고 한 문장인지 봅니다."""
    if any(fact.zero or fact.conditions or not fact.whole or not fact.listed for fact in cited) or len([*filter(None, _CLAUSE.split(text))]) != 1:
        return False
    match = _ABSENCE.match(re.sub("[「」『』‘’“”\"']", "", text))
    if not match:
        return False
    head, called, thing = re.sub(r"이?라는\s", "\ue002", match["head"]).partition("\ue002")
    labels = {re.sub(r"(?<=[가-힣]{2})의$", "", word) for fact in cited for cell in fact.cells for word in cell.label.split()}
    words = head.split()
    if not called:
        # "LOT 접수 작업은"의 작업처럼 이름표를 다시 부른 말은 이름이 아닙니다.
        while words and any(words[-1] in label or label in words[-1] for label in labels):
            words.pop()
    asked, listed = re.sub(r"\s", "", question).casefold(), [re.sub(r"\s", "", value).casefold() for value in cited[0].listed]
    name = next((words[start:] for start in range(len(words)) if re.sub(r"\s", "", "".join(words[start:])).casefold() in asked
                 and all(tag in _NAME_TAGS for _, tag in _analyzed(" ".join(words[start:])))), [])
    joined = "".join(name).casefold()
    if len(joined) < 2 or not _own_words(" ".join(name)) - _lemmas(" ".join(labels)) and not re.search("[A-Za-z]", joined):
        return False
    rest = " ".join(words[:len(words) - len(name)]) + " " + thing
    owners = _label_words(facts)
    held = {cell.label for fact in cited for cell in fact.cells}
    return (not any(joined in value or value in joined for fact in cited for value in map(lambda part: re.sub(r"\s", "", part).casefold(), fact.listed))
            and bool(listed) and not any(_contains(rest, value) for fact in cited for value in fact.listed)
            and not any(word in rest and not found & held for word, found in owners.items()))


# 자유로운 글


_EDGE = r"(?:(?:\S+의\s+)?(?:첫|처음|최초|마지막|최종)\s+(?:[가-힣]+\s+){0,3}?시각(?:\s*\d+\s*(?:초|분|시간)\s*(?:전|후|뒤))?)"
_WINDOW = re.compile(rf"(?P<start>{_EDGE}|(?:\d|오전|오후|새벽|아침|낮|저녁|밤)[^,]{{0,30}}?)\s*부터\s+(?P<end>{_EDGE}|\d+\s*(?:초|분|시간)\s*(?:후|뒤)"
                     r"|(?:\d|오전|오후|새벽|아침|낮|저녁|밤)[^,]{0,30}?)\s*까지")
_EDGE_PARTS = re.compile(r"(?:(?P<owner>\S+)의\s+)?(?P<word>첫|처음|최초|마지막|최종)\s.*?시각\s*(?P<offset>.*)")
_OFFSET = re.compile(r"(\d+)\s*(초|분|시간)\s*(전|후|뒤)")


def _moved(stamp: str, offset: str) -> str:
    """시각에서 "5분 전"만큼 옮긴 시각입니다."""
    if not (match := _OFFSET.fullmatch(offset.strip())):
        return stamp
    distance = timedelta(seconds=int(match[1]) * {"초": 1, "분": 60, "시간": 3600}[match[2]])
    moment = datetime.fromisoformat(stamp)
    return (moment - distance if match[3] == "전" else moment + distance).isoformat(sep=" ")


def _windowed(text: str, cited: list[Fact], facts: list[Fact]) -> str:
    """"첫 통신 시각부터 마지막 통신 시각까지"처럼 다른 사실의 시각으로 말한 기간이 가리킨 사실의 기간과 같으면 그 시각으로 바꿉니다."""
    periods = {fact.period for fact in cited}
    period = next(iter(periods)) if len(periods) == 1 else None
    if period is None:
        return text

    def base(match):
        """말한 시각이 될 수 있는 값입니다. 이름을 대지 않았으면 가리킨 사실과 같은 대상의 것입니다."""
        selector = "LATEST" if match["word"] in {"마지막", "최종"} else "EARLIEST"
        owners = {match["owner"]} if match["owner"] else {name for fact in cited for name in (fact.keys[0] if fact.keys else ())}
        return {value for fact in facts if selector in fact.extremes and fact.keys and owners & set(fact.keys[0])
                for cell in fact.cells for value in cell.values if _STAMP.fullmatch(value)}

    def edge(said, actual, start):
        if match := _EDGE_PARTS.fullmatch(said):
            return any(_moved(value, match["offset"]) == actual for value in base(match))
        if _OFFSET.fullmatch(said):
            opening = _EDGE_PARTS.fullmatch(start)
            return opening is not None and any(_moved(value, said) == actual for value in base(opening))
        return any(_same_time(mention, _times(actual)[0]) for mention in _times(said))

    def shown(match):
        if not _EDGE_PARTS.fullmatch(match["start"]) and not _EDGE_PARTS.fullmatch(match["end"]):
            return match[0]
        right = edge(match["start"], period[0], match["start"]) and edge(match["end"], period[1], match["start"])
        return f"{period[0]}부터 {period[1]}까지" if right else match[0]

    return _WINDOW.sub(shown, text)


_UNCHANGED = re.compile(r"(?:0\s*(?:건|개|대|회|번)으로\s*)?(?:변동|변화|차이)(?:가|이|는|은)?\s*없(습니다|고|으며|어요)|한\s*쪽만\s[^,.]*?없(습니다|고|으며|어요)")
_SAME_FORMS = {"습니다": "같습니다", "고": "같고", "으며": "같으며", "어요": "같아요"}
_SET_TO = re.compile(r"(?:으로|로)\s+(?:설정|지정)되어\s+(?=있)")
_READ_SHARE = re.compile(r"(?:전체|총)\s*(\d+)\s*(?:건|개|대|회)\s*(?:중|가운데)\s*(?=확인한)")


def _restated(text: str, cited: list[Fact]) -> str:
    """같은 뜻의 다른 말을 검사가 아는 말로 바꿉니다. 견준 값이 같을 때만 "변동이 없습니다"를 "같습니다"로 읽습니다."""
    if any(fact.calculated and fact.order and fact.order[2] == 0 for fact in cited):
        text = _UNCHANGED.sub(lambda match: _SAME_FORMS[match[1] or match[2]], text)
    return _SET_TO.sub("값으로 ", text)


def _denies(text: str, cited: list[Fact]) -> bool:
    """부정하는 말이 있는지 봅니다. 서버가 계산한 0건은 부정이 아니라 결과의 값입니다."""
    results = {value for fact in cited if fact.calculated for value in (*fact.operands, *(value for cell in fact.cells for value in cell.values))}
    return _NEGATION.search(re.sub(r"(?<![\d.])0\s*(?:건|개|대|회)", "값", text) if "0" in results else text) is not None


_BOTH = re.compile(r"양쪽|둘\s*다|공통|겹[치쳐칩친]|(?:같은|동일한)\s+\S*이름")
_LISTING = frozenset("제공 사실 양쪽 둘 공통 겹치 동일".split())


def _overlap(text: str, cited: list[Fact], question: str) -> bool | None:
    """한 조회의 두 칸에 함께 있는 이름을 말한 문장이 맞는지 봅니다. 그런 문장이 아니면 None입니다."""
    columns = dict(cited[0].columns)
    if not _BOTH.search(text) or _ONLY_THERE.search(text) or any(fact.columns != cited[0].columns or fact.need != cited[0].need for fact in cited):
        return None
    own = {label: set(label.split()) - {word for other in columns if other != label for word in other.split()} for label in columns}
    named = [label for label, words in own.items() if any(_said_in(text, word) for word in words)]
    if len(named) != 2:
        return None
    shared = set(columns[named[0]]) & set(columns[named[1]])
    said = {value for values in columns.values() for value in values if _contains(text, value)}
    known = _lemmas(question + "\n" + "\n".join(columns)) | _REPORTING | _LISTING
    if said != shared or bool(_NEGATION.search(text)) == bool(shared):
        return False
    bare = text
    for value in sorted(said, key=len, reverse=True):
        bare = re.sub(_pattern(value), "값", bare)
    return all(word in known for word in _content(bare))


def _free(cited: list[Fact]) -> list[str]:
    return [value for fact in cited for cell in fact.cells if cell.free for value in cell.values]


@lru_cache(maxsize=512)
def _gloss(text: str) -> frozenset[str]:
    """영문 낱말의 한국어 뜻과 글에 있는 한국어 낱말입니다. MAX_RETRY처럼 붙여 쓴 이름은 나눠서 봅니다."""
    meanings = set()
    for word in {match.lower() for match in _ENGLISH.findall(text)}:
        forms = (word, word[:-1], word[:-2], word[:-3], word[:-3] + "e", word[:-3] + "y")
        meanings.update(meaning for form in forms if form in _GLOSSARY for meaning in _GLOSSARY[form].split())
    return frozenset(meanings).union(_lemmas(text), *map(_meaning, meanings))


@lru_cache(maxsize=None)
def _meaning(word: str) -> frozenset[str]:
    """맞춤표 낱말의 기본형입니다. 이웃한 말에 따라 다르게 나뉘지 않도록 하나씩 분석합니다."""
    return _lemmas(word)


def _without_quotes(text: str, cited: list[Fact]) -> str:
    """보낸 원문을 그대로 옮긴 부분은 맞는 글이므로 빼고, 모델이 제 말로 쓴 부분만 남깁니다."""
    text = _spaced(text)
    for value in sorted(map(_spaced, _free(cited)), key=len, reverse=True):
        text = text.replace(value + CUT, "원문").replace(value, "원문")
    return text.replace(CONFIRMED_NONE, "") if all(fact.zero for fact in cited) else text


def _without_labels(text: str, cited: list[Fact]) -> str:
    """"격리 사유는 A입니다"의 이름표는 값을 부르는 말이라 원인 말로 보지 않습니다."""
    for label in sorted({cell.label for fact in cited for cell in fact.cells}, key=len, reverse=True):
        text = text.replace(label, "값")
    return text


def _own_words(text: str) -> set[str]:
    """보고하는 말을 뺀 낱말입니다. 형태소 분석이 "타임아웃"을 문맥에 따라 나누기도 하므로 이어진 명사는 붙인 말도 넣습니다."""
    tokens = _analyzed(_plain(text))
    joined = {first + second for (first, tag), (second, after) in pairwise(tokens) if tag in _NOUNS and after in _NOUNS}
    return joined | {word for word, tag in tokens if tag in _CONTENT_TAGS and word not in _REPORTING}


def _free_number(text: str, number: str, cited: list[Fact]) -> bool:
    """원문에서 그 숫자가 있는 토막이 문장의 말과 이어지는지 봅니다."""
    words = _own_words(text)
    return any(re.search(rf"(?<![A-Za-z0-9_.]){re.escape(number)}(?![A-Za-z0-9_.])", segment) and words & _gloss(segment)
               for free in _free(cited) for segment in _SEGMENT.split(free))


def _causes(text: str, cited: list[Fact]) -> bool:
    """원인 말이 근거에 적힌 이유를 가리키는지 봅니다. 이유가 적혀 있지 않으면 원인을 단정할 수 없습니다.

    이름표가 "격리 사유"처럼 이유인 칸의 값과, 원문에서 reason= 뒤에 적힌 말만 이유로 봅니다.
    """
    cells = [cell for fact in cited for cell in fact.cells]
    stated = {value for cell in cells if _CAUSE_LABEL.search(cell.label) and not cell.free for value in cell.values}
    written = [value for cell in cells if _CAUSE_LABEL.search(cell.label) and cell.free for value in cell.values]
    written += [match[1] for free in _free(cited) for match in _REASON.finditer(free)]
    reasons = frozenset().union(*map(_gloss, written))
    quoted = bool(_free(cited)) and all(_CAUSE_LABEL.search(cell.label) for cell in cells if cell.free)
    for match in [*_CAUSE.finditer(text), *(_CAUSAL_LINK.finditer(text) if _free(cited) else ())]:
        before, after = text[:match.start()], text[match.end():]
        # "원인은 A입니다"는 뒤를, "A가 원인입니다"와 "A 때문에"는 앞을 이유로 읽습니다.
        reason = after if _CAUSE_LABEL.fullmatch(match[0]) and not re.match(r"입|이[며고었]|였|으?로|때문", after) else before
        if not reasons & _own_words(reason) and not any(_contains(reason, value) for value in stated) and not (
                quoted and "원문" in reason):
            return False
    return True


def _free_polarity(text: str, cited: list[Fact]) -> bool:
    """원문의 "not connected"를 "연결되었습니다"로, "connected"를 "연결되지 않았습니다"로 뒤집지 않았는지 봅니다."""
    segments = [segment for free in _free(cited) for segment in _SEGMENT.split(free) if segment.strip()]
    for clause in filter(None, _CONNECTIVE.split(text)):
        words = _own_words(clause)
        near = [segment for segment in segments if words & _gloss(segment)]
        if _NEGATION.search(clause):
            if not any(_SOURCE_DENIAL.search(segment) or _SOURCE_TROUBLE.search(segment) for segment in near):
                return False
        elif near and all(_SOURCE_DENIAL.search(segment) and not _SOURCE_TROUBLE.search(segment) for segment in near):
            return False
    return True


def _free_words(text: str, question: str, cited: list[Fact]) -> bool:
    """질문에만 있는 말은 무엇에 관한 것인지 가리킬 때만 씁니다. "부족해?"라는 질문이 부족하다는 근거가 되지는 않습니다."""
    known = frozenset().union(*map(_gloss, _free(cited))) | _lemmas(" ".join(
        [cell.label for fact in cited for cell in fact.cells] + [value for fact in cited for cell in fact.cells if not cell.free for value in cell.values]))
    known |= {"이르"} if any("EARLIEST" in fact.extremes for fact in cited) else frozenset()
    # "주문 처리 실패 원인은 A입니다"의 앞부분은 질문이 물은 일입니다. 원문과 이어지는 말이 하나라도 있으면 질문의 말로 부릅니다.
    asked = next((match for match in re.finditer(r"(?:원인|이유|사유)[은는이가]", text)), None)
    if asked and _own_words(text[:asked.start()]) & known:
        if not set(_content(text[:asked.start()])) <= known | _lemmas(question) | _REPORTING | _CAUSE_WORDS:
            return False
        text = text[asked.end():]
    tokens = _analyzed(_plain(text))
    halves = {index + half for index, ((first, tag), (second, after)) in enumerate(pairwise(tokens))
              if tag in _NOUNS and after in _NOUNS and first + second in known for half in (0, 1)}
    for index, ((word, tag), (_, following)) in enumerate(zip(tokens, [*tokens[1:], ("", "")], strict=True)):
        # 원인 말은 _causes에서 이미 근거를 확인했습니다.
        if tag not in _CONTENT_TAGS or index in halves or word in known or word in _REPORTING or word in _CAUSE_WORDS:
            continue
        if tag not in {"NNG", "NNP"} or not following.startswith("J") or re.search(rf"{re.escape(word)}(?:이|가)\s*(?:발생|났|나)", text):
            return False
    return True


def _shape(text: str) -> str | None:
    if not text.strip() or "\n" in text or "\r" in text or MASKED in text or not _SENTENCE_END.search(text.strip()):
        return "SENTENCE_SHAPE"
    return "PROTECTED_TEXT" if mask_text(text) != text else None


def _literals(text: str, cited: list[Fact], support: str, question: str) -> str | None:
    """따옴표 인용, 시각, 숫자, 식별자가 가리킨 사실에 있는지 봅니다."""
    document = cited[0].document
    original = text
    allowed = _spaced(support) if document else _spaced(support + "\n" + question)
    for match in _QUOTE.finditer(text):
        quoted = _spaced(next(part for part in match.groups() if part is not None))
        if not quoted or quoted not in allowed:
            return "QUOTE"
    text = _unnamed(text, _names(cited))
    stamps = _times(support)
    asked = re.sub(r"\s", "", question)
    spoken = not document and any(fact.period for fact in cited) and not any(fact.current for fact in cited)
    for mention in _times(text):
        if not any(_same_time(mention, stamp) for stamp in stamps) and not (
                spoken and re.sub(r"\s", "", mention[0]) in asked):
            return "TIME"
    for match in _RELATIVE.finditer(text):
        word = re.sub(r"\s", "", match[0])
        # 현재 값은 오늘의 값이기도 합니다. 어제나 내일의 값은 아닙니다.
        today = word == "오늘" and not document and not any(fact.period for fact in cited)
        if word not in re.sub(r"\s", "", support) and not ((spoken or today) and word in asked):
            return "TIME"

    rest = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", _without_times(text))
    known = _words(_without_times(support) + " " + " ".join(cell.label for fact in cited for cell in fact.cells))
    heard = _words(_without_times(question)) if not document else frozenset()
    counts = frozenset().union(*(fact.counts for fact in cited)) if not document else known
    free = _free(cited)
    plain = _words(" ".join(value for fact in cited for cell in fact.cells if not cell.free for value in cell.values)) | counts
    for match in _WORD.finditer(rest):
        word = match[0]
        if _NUMBER.fullmatch(word):
            if _COUNTER.match(rest, match.end()):
                # "5902번"의 번은 세는 말이 아니라 번호를 부르는 말입니다.
                numbered = not document and word in plain and re.match(r"\s*번(?!째)", rest[match.end():])
                if word not in counts and not numbered and not _free_number(original, word, cited):
                    return "NUMBER"
            elif (measure := _MEASURE.match(rest, match.end())) and not re.search(
                    rf"(?<![\d.]){re.escape(word)}\s*{re.escape(measure[0].strip())}", allowed):
                return "NUMBER"
            elif word not in known and word not in heard:
                return "NUMBER"
            elif free and word not in plain and word not in heard and not _free_number(original, word, cited):
                return "NUMBER"
        elif word not in known and not set(word.split("/")) <= known and word != "KST" and not (word.isalpha() and word in heard):
            # 질문에만 나온 설비 ID를 다른 대상의 값에 붙이지 못하도록, 질문에서는 글자로만 된 용어만 가져옵니다.
            if not document or not _echoed(word, match.start(), rest, question, known):
                return "IDENTIFIER"
    for match in _NUMERAL.finditer(rest):
        if re.match(r"(?:건|개|대|번|회)도", rest[match.end():]) and any(fact.zero for fact in cited):
            continue  # "한 건도 없습니다"
        if str(_NUMERALS[match[1]]) not in counts and match[1] not in support and not _free_number(original, str(_NUMERALS[match[1]]), cited):
            return "NUMBER"
    return None


_TOPIC_END = re.compile(r"(?:은|는)(?=\s)|려면|때(?:는|에는)?(?=[\s,])|[하으]면(?=[\s,])|위해서?(?=[\s,])")


def _echoed(name: str, place: int, text: str, question: str, known: frozenset[str]) -> bool:
    """문서에 없는 이름이 질문의 이름을 주제로 되풀이한 것인지 봅니다. 주제 뒤의 결론에 쓴 이름은 문서에 있어야 합니다."""
    topic = _TOPIC_END.search(text)
    clauses = [clause for clause in _SOURCE_CLAUSE.split(question) if clause and name in _words(clause)]
    if topic is None or place >= topic.start() or not clauses:
        return False
    # 문서가 "ORDER_READ"를 설명하는데 "ORDER_WRITE"를 주제로 쓴 문장은 다른 이름의 설명을 옮긴 것입니다.
    parts = set(re.split(r"[_-]", name.casefold()))
    if len(parts) > 1 and any(parts & set(re.split(r"[_-]", other.casefold())) for other in known if re.search(r"[A-Za-z0-9][_-][A-Za-z0-9]", other)):
        return False
    # "A의 메뉴와 B의 메뉴"처럼 문서 밖의 이름이 둘이면 문서가 어느 쪽을 설명하는지 알 수 없습니다.
    # "TC 모델 Flow 이름"처럼 한 주제 안에서 이어 부른 이름들은 하나의 대상입니다.
    if name.isalpha() and any(other.isalpha() and other != name and other not in known and other.isupper() and not _one_topic(name, other, text[:topic.start()])
                              for other in _words(question)):
        return False
    return bool(set(_content(text[:topic.start()])) & set(_content(" ".join(clauses))))


def _one_topic(name: str, other: str, topic: str) -> bool:
    """두 이름이 주제 안에서 "와"나 쉼표로 나란히 놓이지 않고 하나의 대상을 이르는지 봅니다."""
    places = sorted(found.span() for word in (name, other) if (found := re.search(rf"(?<![A-Za-z0-9_-]){re.escape(word)}(?![A-Za-z0-9_-])", topic)))
    return len(places) == 2 and not re.search(r"(?:와|과|랑|하고|및|또는|이나)(?=\s|$)|[,·/]", topic[places[0][1]:places[1][0]])


def _opposite(value: str) -> str:
    """등록 표시값을 풀어 쓴 말까지 찾는 정규식입니다. "연결됨"은 "연결된", "끊김"은 "끊겨", "사용 안 함"은 "사용하지 않는"도 찾습니다."""
    if _HANGUL.fullmatch(value) and (ending := _DENIED_ENDING.search(value)):
        stem = _loose(value[:ending.start()])
        return f"(?:{stem}{_DENIED}|[비미불]{stem})"
    last = value.split()[-1]
    if len(last) >= 2 and last.endswith("됨"):
        return re.escape(last[:-1]) + r"(?:이|가)?\s*(?:되|된|됐|돼|됩|됨)"
    if len(last) >= 2 and unicodedata.normalize("NFD", last[-1]).endswith("ᆷ"):
        return re.escape(last[:-1])
    return re.escape(value)


def _keyed(clause: str, cited: list[Fact]) -> list[Fact]:
    """절이 가리키는 사실입니다. 대상보다 행까지 맞은 사실을 우선합니다."""
    hits = [sum(any(_contains(clause, word) for word in key) for key in fact.keys) for fact in cited]
    best = max(hits)
    chosen = [fact for fact, hit in zip(cited, hits, strict=True) if hit == best] if best else []
    if len({fact.period for fact in cited}) > 1 and (mentions := _times(clause)):
        during = [fact for fact in (chosen or cited) if fact.period and all(
            any(_same_time(mention, _times(edge)[0]) for edge in fact.period) for mention in mentions)]
        chosen = during or chosen
    return chosen


def _label_words(facts: list[Fact]) -> dict[str, frozenset[str]]:
    """어떤 산출물인지 구분해 주는 이름표 낱말입니다. 모든 이름표에 있는 낱말은 뺍니다."""
    labels = {cell.label for fact in facts for cell in fact.cells}
    words = {word for label in labels for word in label.split()} - _COMMON_LABELS
    owners = {word: frozenset(label for label in labels if word in label.split()) for word in words}
    return {word: found for word, found in owners.items() if len(found) < len(labels)}


def _written(word: str, text: str) -> bool:
    """이름표의 낱말이 글에 있는지 봅니다. 값 "ORDER_READ" 속의 ORDER는 이름표를 적은 것이 아닙니다."""
    if word.isascii():
        return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(word)}(?![A-Za-z0-9_-])", text) is not None
    return word in text


def _called(word: str, text: str) -> bool:
    """이름표의 낱말을 불렀는지 봅니다. "작업명"은 "작업"이나 "작업 이름"으로도 부릅니다."""
    return _written(word, text) or len(word) > 2 and word.endswith("명") and word[:-1] in text


def _nearness(label: str, phrase: str) -> float:
    """이름표가 불린 정도입니다. "이름"·"상태"처럼 여러 칸에 쓰는 말은 다른 말의 절반만 칩니다."""
    return sum(0.5 if word in _REPORTING or word in _COMMON_LABELS else 1.0 for word in label.split() if _called(word, phrase))


def _attached(clause: str, cited: list[Fact], labels: dict[str, frozenset[str]]) -> bool:
    """"포트 상태는 DOCKED"처럼 이름표 바로 뒤에 다른 이름표의 값을 붙였는지 봅니다."""
    owners: dict[str, set[str]] = {}
    keys = {cell.label for fact in cited for cell in fact.cells if cell.key}
    for cell in (cell for fact in cited for cell in fact.cells if not cell.free):
        for value in cell.values:
            owners.setdefault(value, set()).add(cell.label)
    for value, found in owners.items():
        if _STAMP.fullmatch(value):
            continue
        for match in re.finditer(_pattern(value), clause):
            unit = _COUNTER.match(clause, match.end()) if _NUMBER.fullmatch(value) else None
            if unit and not any(f"{label} {value}{unit[0].strip()}" in fact.support for fact in cited for label in found):
                continue  # "라인 2건"의 2는 행의 수이지 어느 칸의 값이 아닙니다
            # "EMPTY 포트 상태"처럼 값 바로 뒤에 다른 이름표가 오고 그 이름표의 값은 따라오지 않는지 봅니다.
            rest = clause[match.end():].lstrip()
            follower = next((label for label in {name for names in owners.values() for name in names} - found if rest.startswith(label)), None)
            if follower and not found & keys and not any(follower in holders and re.search(rf"^{re.escape(follower)}\S*\s+(?:{_pattern(own)})", rest)
                                                         for own, holders in owners.items()):
                return True
            word = re.search(r"(\S+?)\s*(?:은|는|이|가|:)?\s*$", clause[:match.start()])
            if not word or word[1] not in labels:
                continue
            # "포트 상태는"은 두 낱말이 함께 한 이름표를 가리킵니다.
            phrase = clause[:word.end(1)]
            named = {label for label in labels[word[1]] if phrase.endswith(label)} or labels[word[1]]
            if named & found:
                continue
            # "모델의 SOCKET 메시지 이름은"은 "통신 메시지 이름"보다 "등록 SOCKET 메시지"를 부른 말입니다.
            start = max((other.end() for own in owners for other in re.finditer(_pattern(own), clause) if other.end() <= match.start()), default=0)
            near = max(_nearness(label, clause[start:match.start()]) for label in found)
            if near and near >= max(_nearness(label, clause[start:match.start()]) for label in named):
                continue
            named = named - keys or named  # "LP01은 포트가"의 LP01은 행의 이름이지 "포트"의 값이 아닙니다
            before = clause[:word.start()].rstrip()
            if not any(named & holders and re.search(rf"(?:{_pattern(own)})\S*$", before) for own, holders in owners.items()):
                return True
    return False


def _binding(text: str, cited: list[Fact], facts: list[Fact]) -> str | None:
    """값이 제 행·제 이름표에 붙어 있는지 절마다 봅니다."""
    labels = _label_words(facts)
    subjects: list[Fact] = []
    for clause in filter(None, _CLAUSE.split(text)):
        subjects = _keyed(clause, cited) or subjects
        numeric = _unnamed(clause, _names(cited))
        present = [(cell.label, value) for fact in cited for cell in fact.cells if not cell.free and not cell.key
                   for value in cell.values if _contains(numeric if _NUMBER.fullmatch(value) else clause, value)]
        named = frozenset().union(*(found for word, found in labels.items() if _called(word, clause)))
        if _attached(clause, cited, labels):
            return "BINDING"
        # 값이 없는 칸을 있는 것처럼 말하지 못합니다.
        blank = {cell.label for fact in (subjects or cited) if not fact.tallies for cell in fact.cells if cell.values == (NO_VALUE,)}
        if NO_VALUE not in clause and any(_written(word, clause) and found <= blank for word, found in labels.items()):
            return "BINDING"
        # 제 값이 같은 절에 있는 이름표는 나머지 값의 이름표가 아닙니다.
        held = {cell.label for fact in cited for cell in fact.cells for value in cell.values if not cell.free and _contains(clause, value)}
        loose = any(_written(word, clause) and not found & held for word, found in labels.items())
        for label, value in dict.fromkeys(present):
            holders = [fact for fact in cited if any(cell.label == label and value in cell.values for cell in fact.cells)]
            for fact in subjects:
                own = [cell for cell in fact.cells if cell.label == label]
                if own and not any(value in cell.values for cell in own):
                    return "BINDING"
            if loose and label not in named and not any(
                    other in named and value in cell_values for other, cell_values in
                    ((cell.label, cell.values) for fact in cited for cell in fact.cells)):
                return "BINDING"
            if not subjects and any(
                    not any(fact in holders for fact in cited if any(cell.label == other and seen in cell.values for cell in fact.cells))
                    for other, seen in present if other != label):
                return "BINDING"
        # 값이 "아니요"나 "등록되지 않음"이면 그 글자는 부정이 아니라 값입니다.
        spoken = clause
        for value in sorted({value for fact in subjects for cell in fact.cells if not cell.free for value in cell.values
                             if _NEGATION.search(value) or _DENIED_ENDING.search(value)}, key=len, reverse=True):
            spoken = re.sub(_pattern(value), "값", spoken)
        if _denies(spoken, cited) and subjects:
            absent = [fact for fact in subjects if fact.zero]
            if not absent or named and not any(cell.label in named for fact in absent for cell in fact.cells):
                return "NEGATION"
        if _TOTAL.search(_without_share(clause, cited)) and any(
                not any(fact.whole and any(value in cell.values for cell in fact.cells) for fact in cited) for _, value in present):
            return "TOTAL"
    return None


# 센 결과


def _tokens(text: str, facts: list[Fact]) -> tuple[str, dict[str, tuple[str, object]]]:
    """값·행 이름·건수를 한 글자 표시로 바꾼 글과 표시의 뜻입니다. 값은 V, 이름은 N, 건수는 C입니다."""
    tallies = [tally for fact in facts for tally in fact.tallies]
    names = {name for tally in tallies for name in tally.names}
    values = {tally.value for tally in tallies if tally.value is not None}
    found: dict[str, tuple[str, object]] = {}

    def mark(kind: str, meaning: object) -> str:
        sign = chr(0xE100 + len(found))
        found[sign] = kind, meaning
        return sign

    text = _unnamed(text, [name for name in _names(facts) if name not in names | values])
    for word in sorted(names | values, key=len, reverse=True):
        kind, meaning = ("V", [tally for tally in tallies if tally.value == word]) if word in values else ("N", word)
        text = re.sub(_pattern(word) + (r"(?!\s*(?:건|개|대|회|번))" if _NUMBER.fullmatch(word) else ""), lambda _: mark(kind, meaning), text)
    text = _without_times(text)
    text = re.sub(rf"(?<![\d.])(\d+)(?={_COUNTER.pattern})", lambda match: mark("C", match[1]), text)
    return _NUMERAL.sub(lambda match: mark("C", str(_NUMERALS[match[1]])), text), found


def _spanned(text: str, facts: list[Fact]) -> str | None:
    """시각을 모두 센 사실에서 "처음부터 끝까지"라고 말한 것을 그 시각들을 모두 적은 것으로 바꿉니다. 양 끝이 아니면 None입니다."""
    mentions = _times(text)
    for start, end in ((start, end) for start in mentions for end in mentions):
        span = f"{re.escape(start[0])}\\s*부터\\s*{re.escape(end[0])}\\s*까지"
        if not re.search(span, text):
            continue
        listed = [tally.names for fact in facts if fact.whole for tally in fact.tallies
                  if tally.value is None and tally.names and all(map(_STAMP.fullmatch, tally.names))]
        if not listed:
            continue
        names = next((names for names in listed if _same_time(start, _times(min(names))[0]) and _same_time(end, _times(max(names))[0])), None)
        if names is None:
            return None
        text = re.sub(span, ", ".join(names), text)
    return text


def _tallied(text: str, cited: list[Fact]) -> str | None:
    """값과 건수, 값과 행 이름의 짝이 센 결과와 같은지 절마다 봅니다."""
    facts = [fact for fact in cited if fact.tallies]
    if not facts:
        return None
    text = _spanned(text, facts)
    if text is None:
        return "BINDING"
    marked, found = _tokens(text, facts)
    totals = {fact.total for fact in facts} | {count for fact in cited if not fact.tallies for count in fact.counts}
    overall = {number for fact in facts for number in fact.overall}
    forms = [form for fact in facts for spoken, _ in fact.conditions for form in spoken]
    others = [fact for fact in cited if not fact.tallies]
    everyone = {name for fact in facts for tally in fact.tallies for name in tally.names}
    said: set[object] = set()

    def elsewhere(value: str) -> bool:
        return any(value in cell.values for fact in others for cell in fact.cells)

    def pair(run: list[list[Tally]], counts: list[str], names: list[str], after: bool, clause: str) -> bool:
        """이어 말한 값들(run)에 붙은 건수와 이름이 맞는지 봅니다."""
        if not counts and not names:
            # 건수 없이 값만 말하면 하나뿐인 것처럼 들리므로, 그 칸의 값을 빠짐없이 말했을 때만 받습니다.
            listed = {tally.value for value in run for tally in value}
            return bool(_OPEN_LIST.search(clause)) or any(listed >= {tally.value for tally in fact.tallies} for fact in facts) or all(
                any(tally.count in totals or elsewhere(tally.value) for tally in value) for value in run)
        if len(run) > 1 and counts and not re.search(r"각|씩", clause):
            return False
        if any(not any(tally.count == count for tally in value) for count in counts for value in run):
            return False
        holders = {name for value in run for tally in value for name in tally.names}
        if any(name not in holders for name in names):
            return False
        # "끊긴 설비는 A입니다"처럼 뒤에 붙인 이름이나 건수와 함께 적은 이름은 빠짐없어야 합니다.
        return not names or not (after or counts) or set(names) == holders or bool(_OPEN_LIST.search(clause))

    previous: list[list[Tally]] | None = None
    for clause in filter(None, _CONNECTIVE.split(marked)):
        signs = [(found[sign][0], found[sign][1], place) for place, sign in enumerate(clause) if sign in found]
        first = next((place for kind, _, place in signs if kind == "V"), None)
        steps = []
        for kind, meaning, place in signs:
            said.add(meaning if kind != "V" else meaning[0].value)
            if kind == "C":
                before, behind = clause[:place], re.sub(_COUNTER.pattern, "", clause[place + 1:], count=1)
                if meaning in overall and (
                        re.search(r"\(\s*전체\s*$", before) or re.match(r"\s*(?:중|가운데|에서)", behind) and (
                            re.search(r"(?:전체|총|확인한)\s*$", before) or not any(_said_in(before, form) for form in forms))):
                    continue  # 조건을 견준 모든 행의 수입니다
                whole = re.match(r"\s*(?:중|가운데|에서)", behind) or re.search(r"/\s*전체\s*$", before) or (
                    first is not None and place < first and meaning in totals and re.search(r"(?:전체|총|모두)\s*$", before))
                # "A 2건, B 1건으로 총 3건"은 센 값을 빠짐없이 말한 뒤의 총수입니다.
                summed = re.search(r"(?:으로|로|하여|해서|해)\s*(?:전체|총|모두|합계)\s*$", before) and any(
                    fact.total == meaning and {tally.value for tally in fact.tallies} <= said for fact in facts)
                if summed:
                    continue
                if whole:
                    if meaning not in totals:
                        return "NUMBER"
                    continue
                before_total = re.search(r"(?:전체|총|모두)\s*$", before) is not None
                meaning = (meaning, before_total)
            steps.append((kind, meaning))
        if not any(kind == "V" for kind, _ in steps):
            counts = [meaning for kind, meaning in steps if kind == "C"]
            names = [meaning for kind, meaning in steps if kind == "N"]
            if any(not (previous and all(any(tally.count == count for tally in value) for value in previous)
                        or count in totals and (not previous or "전체" in clause)) for count, _ in counts):
                return "NUMBER"
            if names and previous:
                if not pair(previous, [], names, True, clause):
                    return "BINDING"
            elif names and set(names) != everyone and not _OPEN_LIST.search(clause) and not all(map(elsewhere, names)):
                return "BINDING"
            continue
        # 값이 여럿이면 "값 → 건수·이름" 또는 "건수·이름 → 값" 가운데 한 가지 순서로만 읽습니다.
        runs: list[tuple[list[list[Tally]], list, list]] = []
        pending: list = []
        for kind, meaning in steps:
            if kind != "V":
                (runs[-1][2] if runs else pending).append((kind, meaning))
            elif runs and not runs[-1][2]:
                runs[-1][0].append(meaning)
            else:
                runs.append(([meaning], [], []))
        if len(runs) == 1:
            runs[0][1].extend(pending)
        elif pending:
            if runs[-1][2]:
                return "BINDING"
            attached = [pending, *(run[2] for run in runs[:-1])]
            runs = [(run[0], attached[index], []) for index, run in enumerate(runs)]
        for run, before_items, after_items in runs:
            counts = [meaning[0] for kind, meaning in (*before_items, *after_items) if kind == "C"]
            names = [meaning for kind, meaning in (*before_items, *after_items) if kind == "N"]
            if not pair(run, counts, names, any(kind == "N" for kind, _ in after_items), clause):
                return "BINDING" if counts or names else "TOTAL"
        previous = runs[-1][0]
    for fact in facts:
        if not said & {fact.total, *(word for tally in fact.tallies for word in (tally.value, tally.count, *tally.names))}:
            return "VALUE_MISSING"
    return None


# 계산


def _clocks(text: str, fact: Fact) -> bool:
    """견준 시각을 제 이름 뒤에 적었는지 봅니다."""
    places = sorted((match.start(), index) for index, group in enumerate(fact.names) for name in group for match in re.finditer(_pattern(name), text))
    start = 0
    for mention in _times(text):
        place = text.find(mention[0], start)
        owner = next((index for position, index in reversed(places) if position < place), None)
        if any(_contains(name, mention[0]) or mention[0] in name for group in fact.names for name in group):
            continue
        if owner is None or not _same_time(mention, _times(fact.operands[owner])[0]):
            return False
        start = place
    return True


_COMMON_TO_ALL = re.compile(r"양쪽|둘\s*다|두\s*(?:곳|쪽|설비|장비|구간|기간)|모두|공통|공통적|똑같이")
_ONLY_THERE = re.compile(r"에만|한쪽|에서만|만\s*있")


def _sharing(text: str, fact: Fact) -> bool:
    """두 목록에 모두 있는 값과 한쪽에만 있는 값을 바르게 말했는지 봅니다."""
    common, apart = fact.shared
    everything = {*common, *(value for values in apart for value in values)}
    if _SAME.search(text) and any(apart) or _DIFFERENT.search(text) and not any(apart) or _LARGER.search(text) or _SMALLER.search(text):
        return False
    # 앞 절의 "A에만"은 이어진 이름들에 함께 붙습니다.
    parts: list[str] = []
    for clause in filter(None, _CLAUSE.split(text)):
        if parts and not _COMMON_TO_ALL.search(clause) and not _ONLY_THERE.search(clause) or parts and not (
                _COMMON_TO_ALL.search(parts[-1]) or _ONLY_THERE.search(parts[-1])):
            parts[-1] += ", " + clause
        else:
            parts.append(clause)
    for part in parts:
        said = {value for value in everything if _contains(part, value)}
        only, both = _ONLY_THERE.search(part), _COMMON_TO_ALL.search(part)
        if not said and not only and not both:
            continue
        if bool(only) == bool(both):
            return False
        if both:
            expected = set(common)
        else:
            named = [index for index, group in enumerate(fact.names) if any(_names_side(part, name) for name in group)]
            if len(named) != 1:
                return False
            expected = set(apart[named[0]])
        if _NEGATION.search(part):
            if expected or said:
                return False
        elif not said or not said <= expected or said != expected and not _OPEN_LIST.search(part):
            return False
    return True


def _names_side(text: str, name: str) -> bool:
    """견준 쪽의 이름이나, 기간으로 부르는 쪽이면 그 기간의 시작 시각을 말했는지 봅니다."""
    if _contains(text, name):
        return True
    edges = _times(name)
    return bool(edges) and any(mention[2] is not None and _same_time(mention, edges[0]) for mention in _times(text))


_SUMMED = re.compile(r"합계|합산|(?<![가-힣])합(?=[은이])|(?<![가-힣])합[치하쳐친한]")


def _computed(text: str, cited: list[Fact], facts: list[Fact]) -> bool:
    """합계라고 했으면 합계를, 차이라고 했으면 차이나 비교를 계산한 사실을 가리켰는지 봅니다."""
    sums = {any(cell.label.endswith(" 합계") for cell in fact.cells) for fact in cited if fact.calculated}
    for label in {cell.label for fact in facts if not fact.calculated for cell in fact.cells}:
        text = text.replace(label, " ")
    return not (_SUMMED.search(text) and True not in sums or "차이" in text and False not in sums)


def _direction(text: str, cited: list[Fact], combined: bool = False) -> bool:
    """견준 두 이름의 값과 크고 작음이 계산과 같은지 봅니다. `combined`는 합계나 차이를 말한 문장입니다."""
    fact = next(fact for fact in cited if fact.calculated)
    if fact.shared:
        return _sharing(text, fact)
    if fact.clocked and not _clocks(text, fact):
        return False
    signs = [chr(0xE010 + index) for index in range(len(fact.names))]
    for name, sign in sorted(((name, sign) for group, sign in zip(fact.names, signs, strict=True) for name in group),
                             key=lambda item: -len(item[0])):
        text = re.sub(_pattern(name), sign, text)
    text = _without_times(text)
    if fact.operands and not fact.clocked:
        rest = text
        for sign, value in zip(signs, fact.operands, strict=True):
            for said in re.finditer(sign + r"[^\ue010-\ue01f\d]{0,15}?(\d+)(?!\d)\s*\S{0,2}\s*(더|많|적|큽|크|작|차이)?", text):
                if said[2] or combined and re.search(r"[\ue010-\ue01f]\s*(?:와|과|,|·|및|하고|이?랑)\s*$", text[:said.start()]):
                    continue  # "A와 B의 합계는" 뒤의 수는 계산한 결과입니다
                if said[1] != value:
                    return False
                rest = rest.replace(said[0], " ", 1)
        # 어느 이름의 값도 아닌 수는 계산한 결과뿐입니다.
        results = {value for cell in fact.cells for value in cell.values} or {"0", *fact.operands}
        if any(number[0] not in results for number in re.finditer(rf"\d+(?={_COUNTER.pattern})", rest)):
            return False
    more, less = (_LATER, _EARLIER) if fact.clocked else (_LARGER, _SMALLER)
    if fact.clocked and (_LARGER.search(text) or _SMALLER.search(text)):
        return False
    if fact.order is None:
        return not (_LARGER.search(text) or _SMALLER.search(text) or _SAME.search(text) or _DIFFERENT.search(text))
    order = fact.order[2]
    if _SAME.search(text):
        return order == 0
    if _DIFFERENT.search(text) and not (more.search(text) or less.search(text)):
        return order != 0
    larger, smaller = more.search(text), less.search(text)
    if not larger and not smaller:
        return True
    if larger and smaller or not order:
        return False
    first, second = (signs[index] for index, _ in sorted(enumerate(fact.names), key=lambda item: fact.order[0] not in item[1]))

    def last(part: str) -> str | None:
        place, sign = max((part.rfind(sign), sign) for sign in (first, second))
        return sign if place >= 0 else None

    if "보다" in text:
        standard = last(text[:text.index("보다")])
        subject = None if standard is None else first if standard == second else second
    else:
        subject = last(text[:(larger or smaller).start()])
    if subject is None:
        return False
    return (order if subject == first else -order) * (1 if larger else -1) > 0


def _ranking(text: str, cited: list[Fact]) -> bool:
    """크기를 말한 절마다 그 방향으로 고른 행만 말하는지 봅니다."""
    ranked = [fact for fact in cited if fact.ranked]
    for clause in filter(None, _CLAUSE.split(text)):
        large = bool(_LONGEST.search(clause) or _MOST.search(clause) or _BIGGEST.search(clause))
        small = bool(_SHORTEST.search(clause) or _FEWEST.search(clause) or _SMALLEST.search(clause))
        if not large and not small:
            continue
        timed, counted = (_LONGEST, _SHORTEST), (_MOST, _FEWEST)
        chosen = [fact for fact in ranked if ("LARGEST" if large else "SMALLEST") in fact.extremes
                  and not any(word.search(clause) for word in (counted if fact.timed else timed))]
        if large and small or not any(_chosen(clause, text, fact, cited) for fact in chosen):
            return False
    return True


def _chosen(clause: str, text: str, fact: Fact, cited: list[Fact]) -> bool:
    own = {value for cell in fact.cells for value in cell.values}
    if any(value not in own and _contains(clause, value) for other in cited for cell in other.cells if not cell.free for value in cell.values):
        return False
    words = set(fact.ranked.split())
    if any(word in clause for label in fact.rivals for word in set(label.split()) - words - _COMMON_LABELS) and not any(
            word in clause for word in words - {word for label in fact.rivals for word in label.split()}):
        return False
    # 같은 값인 행이 여럿이면 빠짐없이 말해야 합니다.
    tied = {value for cell in fact.cells if cell.key and len(cell.values) > 1 for value in cell.values}
    said = {value for value in tied if _contains(text, value)}
    return not said or said == tied or bool(_OPEN_LIST.search(text))


def _reply(text: str, question: str, cited: list[Fact]) -> tuple[str, bool]:
    """비교를 묻는 질문에 앞세운 "네"·"아니요"가 계산과 맞는지 보고, 그 말을 뺀 글을 돌려줍니다."""
    match = re.match(r"(네|예|아니요|아니오)\s*[,.]\s*", text)
    if not match or not any(fact.order and fact.order[2] is not None for fact in cited) or not (_LARGER.search(question) or _SMALLER.search(question)):
        return text, True
    asked = all(any(_contains(question, name) for name in group) for fact in cited for group in fact.names)
    return text[match.end():], asked and (match[1] in {"네", "예"}) == _direction(question, cited)


def _data(text: str, cited: list[Fact], support: str, question: str, facts: list[Fact]) -> str | None:
    # 서버가 계산한 사실은 이름표가 글에만 있습니다.
    labels = _spaced(" ".join([cell.label for fact in cited for cell in fact.cells] + [fact.text for fact in cited if fact.calculated and not fact.cells]))
    text, agreed = _reply(_spaced(text).replace("제일", "가장"), question, cited)
    if not agreed:
        return "CALCULATION"
    if (told := _emptied(text, cited)) is None:
        return "NEGATION"
    text = _restated(told, cited)
    if (together := _overlap(text, cited, question)) is not None:
        return None if together else "BINDING"
    # 다른 사실의 조건을 말했는데 가리킨 사실에 그 값이 없으면, 조건 없이 센 값을 조건에 맞는 것처럼 말한 문장입니다.
    # 전체가 0건이면 어느 조건으로 세어도 0건입니다.
    held = {condition for fact in cited for condition in fact.conditions}
    nothing = all(fact.zero and not fact.conditions and not fact.listed for fact in cited)
    if not nothing and any(_said_in(text, form) and not _said_in(support, form) for fact in facts for condition in fact.conditions
           if condition not in held for form in condition[0]):
        return "CONDITION"
    parts = _by_condition(text, cited)
    if parts is None or any(fact.partial for fact in cited) and "확인한" not in text:
        return "CONDITION"
    if any(fact.zero and fact.listed and any(_contains(text, value) for value in fact.listed) for fact in cited):
        return "NEGATION"  # 없는 이름을 적은 사실로 있는 이름까지 없다고 한 문장입니다
    unlisted = bool(_NEGATION.search(text)) and _unlisted(text, cited, question, facts)
    bare = text
    for value in {value for fact in cited for cell in fact.cells if not cell.free for value in cell.values}:
        if _HANGUL.fullmatch(value) and _DENIED_ENDING.search(value):
            bare = re.sub(f"(?:{_pattern(value)})[가-힣]*", "값", bare)
    for word in sorted({cell.label for fact in cited for cell in fact.cells}
                       | {value for fact in cited for cell in fact.cells if not cell.free for value in cell.values}, key=len, reverse=True):
        if not word.isdigit():
            # 뒤에 남는 조사가 다른 낱말로 풀리지 않게 자리를 둡니다. "사용 안 하는"에서 "사용"만 떼지 않습니다.
            exact = re.escape(_spaced(word))
            bare = re.sub(rf"(?<![비미불]){exact}(?!{_DENIED})" if _HANGUL.fullmatch(word) else exact, "값", bare)
    free = _free(cited)
    meanings = frozenset().union(*map(_gloss, free))

    ranked = any(fact.ranked for fact in cited)
    unranked = _SUPERLATIVE.sub(" ", bare) if ranked else bare

    def stray(pattern: re.Pattern[str]) -> bool:
        """자유로운 글의 뜻으로도 설명되지 않는 표현이 있는지 봅니다. 원문의 timeout이 "초과"를 뒷받침합니다."""
        return any(not (words := set(_content(match[0]))) or not words <= meanings
                   for match in pattern.finditer(_without_share(unranked, cited) if pattern is _TOTAL else unranked))

    if unlisted:
        spoken = _lemmas(support + "\n" + question + "\n" + labels)
        return "UNSUPPORTED_WORD" if any(word not in spoken and word not in _REPORTING for word in _content(bare)) else None
    if _denies(bare, cited) and not any(fact.zero for fact in cited) and not free and not any(fact.shared for fact in cited):
        return "NEGATION"
    if free and not _free_polarity(bare, cited):
        return "NEGATION"
    if not any(fact.caused for fact in cited) and not _causes(_without_labels(text, cited), cited):
        return "CAUSE"
    if stray(_TOTAL):
        if not any(fact.whole for fact in cited):
            return "TOTAL"
        # 여러 조회를 묶어 "모두"라고 하려면 어느 대상들인지 문장에 있어야 합니다.
        if len({fact.evidence for fact in cited}) > 1 and not all(
                any(_contains(text, word) for word in fact.keys[0]) for fact in cited if fact.keys):
            return "TOTAL"
    for pattern, name in ((_LATEST, "LATEST"), (_EARLIEST, "EARLIEST")):
        if stray(pattern) and not pattern.search(labels) and not any(name in fact.extremes for fact in cited):
            return "EXTREME"
    if any(fact.calculated for fact in cited):
        if not _computed(text, cited, facts) or not _direction(
                text if any(fact.shared for fact in cited) else bare, cited, bool(re.search(r"합계|합한|합친|차이", text))):
            return "CALCULATION"
    elif stray(_CALCULATED) or ranked and not _ranking(_without_labels(text, cited), cited):
        return "CALCULATION"
    if any(match[0] not in support for match in _ORDINAL.finditer(bare)):
        return "CALCULATION"  # 두 번째부터의 순위는 서버가 세지 않습니다
    if any(match[0] not in support for match in _CLAIM.finditer(bare)):
        return "UNSUPPORTED_CLAIM"

    for part, own in parts:
        if reason := _tallied(part, own):
            return reason
    numeric = _unnamed(text, _names(cited))
    for fact in cited:
        held = [value for cell in fact.cells if not cell.free for value in cell.values]
        plain = [value for cell in fact.cells if not cell.free and not cell.key for value in cell.values]
        required = held if fact.single or not plain else plain
        if fact.zero:
            if not _NEGATION.search(text):
                return "VALUE_MISSING"
        elif fact.tallies or any(cell.free for cell in fact.cells):
            continue
        elif fact.order and fact.order[2] is not None and any(word.search(bare) for word in (_LARGER, _SMALLER, _SAME, _DIFFERENT)):
            continue  # 어느 쪽이 많은지만 답한 문장입니다. 방향은 위에서 확인했고 수는 서버 문장이 보여 줍니다
        elif required and not any(_contains(numeric if _NUMBER.fullmatch(value) else text, value) for value in required):
            return "VALUE_MISSING"
    held = {value for fact in cited for cell in fact.cells for value in cell.values}
    for opposite in {value for fact in cited for cell in fact.cells for value in cell.opposites} - held:
        if re.search(_pattern(opposite), bare):
            return "OPPOSITE_STATE"
    # "연결 안 됨"인 것을 "연결 중"이라고 할 수 없습니다. 상태의 이름으로 쓴 "연결 상태"는 그대로 둡니다.
    for value in held:
        if _HANGUL.fullmatch(value) and (ending := _DENIED_ENDING.search(value)) and re.search(
                rf"(?<![비미불]){_loose(value[:ending.start()])}(?!{_DENIED}|\s*(?:상태|여부))", bare):
            return "OPPOSITE_STATE"
    reason = _binding(text, cited, facts)
    if reason:
        return reason
    if free and not _free_words(bare, question, cited):
        return "UNSUPPORTED_WORD"
    known = _lemmas(support + "\n" + question + "\n" + labels) | meanings | _CAUSE_WORDS | (_RANK_WORDS if ranked else frozenset())
    known |= _TIME_ORDER if any(fact.clocked for fact in cited) else frozenset()  # 어느 쪽이 먼저인지는 위 _direction에서 확인했습니다
    source = _spaced(support + "\n" + question).casefold()
    # "주고받은"과 "주고받았습니다"처럼 활용에 따라 다르게 나뉘는 말은 근거의 낱말이 문장에 그대로 있으면 그 조각도 같은 말입니다.
    joined = [word for word in known if len(word) >= 2 and word in bare]
    if any(word not in known and word not in _REPORTING and not (len(word) >= 2 and word in source)
           and not any(word in whole for whole in joined) for word in _content(bare)):
        return "UNSUPPORTED_WORD"
    return None


def _analyzed(text: str) -> list[tuple[str, str]]:
    from .knowledge.search import _analyze, normalize

    return [(form, tag.split("-")[0]) for form, tag in _analyze(normalize(text))]


_CONTENT_TAGS = frozenset({"NNG", "NNP", "XR", "VV", "VA", "MAG"})
_NOUNS = frozenset({"NNG", "NNP"})


def _plain(text: str) -> str:
    """따로 대조하는 시각·수·식별자를 "값"으로 바꿔 뒤의 조사와 섞이지 않게 합니다."""
    for literal, _, _ in sorted(_times(text), key=lambda item: -len(item[0])):
        text = text.replace(literal, "값")
    return _PARTICLE.sub(" ", _WORD.sub("값", re.sub(_NUMBER.pattern + _COUNTER.pattern, "값", text)))


def _content(text: str) -> list[str]:
    """뜻을 가진 낱말의 기본형입니다."""
    return [form for form, tag in _analyzed(_plain(text)) if tag in _CONTENT_TAGS]


def _lemmas(text: str) -> frozenset[str]:
    return frozenset(_content(text))


def _unprefixed(text: str, source: str) -> list[str]:
    """원문의 "비활성화"를 "활성화"로 쓴 것처럼 뜻을 뒤집는 앞말이 빠진 말입니다. 앞말까지 붙여 돌려줍니다."""
    return [prefix + word for prefix, word in _PREFIXED.findall(source)
            if re.search(rf"(?<![가-힣]){word}", text) and not re.search(rf"(?<![가-힣]){word}", source)]


def _done(text: str) -> bool:
    """이미 한 일로 말했는지 봅니다."""
    tokens = [*_analyzed(text), ("", ""), ("", "")]
    return any(tag == "EP" and form in {"었", "았", "였"} and following[0] not in _CONDITION
               and not (following[1] == "ETM" and (after[0] in {"때", "경우"} or following[0].startswith("다")))  # "완료됐다는 보고"는 꾸미는 말입니다
               and not (following[0] == "음" and after[0] == "것")  # "반영되었음을 뜻합니다"는 뜻풀이입니다
               for (form, tag), following, after in zip(tokens, tokens[1:], tokens[2:]))


def _last_action(clause: str) -> str | None:
    """절의 마지막 서술어입니다. "삭제한다"는 삭제이고 "누른다"는 누르입니다. 꾸미는 말과 보조 동사는 세지 않습니다."""
    tokens = _analyzed(clause)
    for index in reversed(range(len(tokens))):
        word, tag = tokens[index]
        before = [item for item in tokens[:index] if not item[1].startswith("J")]
        if tag in {"XSV", "XSA"} or tag == "VV" and word in {"하", "되"} and before and before[-1][1] in _NOUNS:
            noun = _joined_noun(before)
            return "되" if noun in {"상태", "것"} else noun
        if tag == "VV" and word in {"하", "되"}:
            continue  # "잠금합니다"처럼 앞의 동사가 동작입니다
        if tag in {"VV", "VA"} and not (word in {"있", "없"} and before and before[-1][1] == "NNB"):
            return word
    return None


def _joined_noun(tokens: list[tuple[str, str]]) -> str | None:
    """끝에 있는 명사입니다. "재시작"과 "초기화"처럼 앞뒤에 붙은 말까지 한 낱말로 봅니다."""
    end = len(tokens)
    start = end - 1
    if end > 1 and tokens[start][1] in {"XSN", "ETN"}:
        start -= 1
    if start > 0 and tokens[start - 1][1] == "XPN":
        start -= 1
    return "".join(word for word, _ in tokens[max(start, 0):end]) or None


_WHY = re.compile(r"왜(?![가-힣])|이유|어째서|무엇\s*때문")
_BECAUSE = re.compile(r"기\s*때문(?:에\s+(?P<effect>.+)|(?:입니다|이에요)\.?$)")
# 뜻풀이의 끝말입니다. 앞에 온 서술어를 문서와 대조합니다.
_MEANING = re.compile(r"\s*(?:상태|것|곳|말)?(?:을|를)?\s*(?:뜻|의미)(?:합니다|하며|하고)|(?<=는)\s+(?:뜻|의미)(?:입니다|이며|이고)|(?:을|를)\s*나타(?:냅니다|내며|내고)")
_SIGNIFYING = re.compile(r"(?:을|를)\s*나타(?:냅니다|내며|내고)")
_SUBJECT = re.compile(r"(?:은|는|이|가)\s")
# "…는 점을 고려해야 합니다"처럼 앞의 사실을 알아 두라는 끝말입니다. 앞의 사실을 문서와 대조합니다.
_NOTED = re.compile(r"(?:(?<=[는은])\s+(?:점|것|사실)|(?<=아님|않음|없음|있음))을?\s*(?:인지|고려|유의|주의|기억)(?:해야\s*합니다|합니다|하세요|하십시오)")
_PURPOSE = re.compile(r"(?:려면|때(?:는|에는)?|위해서?|경우(?:에는|에)?)\s*$")
_USED_FOR = re.compile(r"^(?P<main>.*(?:하기(?=\s+위해)|하여|해))\s+(?:위해서?\s+)?(?:사용|이용|처리)(?:합니다|하며|하고)\.?$")
_BY_WAY = re.compile(r"^(?P<main>.*[가-힣]는)\s+방식으로\s+(?:진행|처리|수행)(?:합니다|하며|하고)\.?$")
_AT_MOST = re.compile(r"(최대\s*\d+\s*[가-힣]+?)만(?=\s)")
_RECIPIENT = re.compile(r"([가-힣]+)에게(?=\s)")
_ONLY = re.compile(r"[가-힣A-Za-z0-9」)]만(?=\s)")
_LIMITED = re.compile(r"만(?=[\s,.을이은으])|뿐|한정|제한|한해")


_WHICH = re.compile(r"(?<![가-힣])(?:어떤|무슨|어느)\s+(?P<asked>[^을를은는이가]*)(?:을|를|이|가)\s+(?P<action>\S+)\s+\S*?(?:인가요|인가|인지|이에요|예요|입니까|일까요|이죠|이야)")


def _framed(text: str, question: str, grounded) -> set[str]:
    """"어떤 조회 기능을 허용하는 코드인가요?"처럼 뜻을 묻는 질문의 틀을 되풀이한 말입니다. 여기서는 조회·기능·허용입니다.

    할 일을 묻는 질문의 서술어는 문서에 있어야 하고, 문서에 없는데 질문만 말한 대상이 남은 문장에는 쓰지 않습니다.
    """
    words = {word for match in _WHICH.finditer(question) for word in (*_content(match["asked"]), _last_action(match["action"])) if word}
    asked = _lemmas(question)
    return words if not any(word in asked and not grounded(word) for word in _content(text)
                            if word not in _NEUTRAL | _REPORTING | words) else set()


def _negated(text: str) -> bool:
    """부정하는 말이 있는지 봅니다. "목록뿐 아니라"는 더한다는 말이지 부정이 아닙니다."""
    return _SOURCE_NEGATION.search(re.sub(r"뿐(?:만)?\s*아니라", " ", text)) is not None


def _reasoned(text: str, support: str, question: str) -> str:
    """왜인지 물은 질문에 "A하기 때문에 B입니다"로 답한 문장에서, B가 질문이 물은 일이면 A만 남깁니다."""
    match = _BECAUSE.search(text)
    if not match or not _WHY.search(question):
        return text
    if effect := match["effect"]:
        asked = next(clause for clause in [*filter(None, _SOURCE_CLAUSE.split(question)), question] if _WHY.search(clause))
        words = {word for word in _content(effect) if word not in _NEUTRAL}
        if not words <= _lemmas(question + "\n" + support) or _negated(effect) != _negated(asked):
            return text
    stem = text[:match.start()]
    return stem + ("라는" if stem.endswith("아니") else "는") + " 것입니다."


def _closed(text: str) -> str:
    """따옴표 안의 마침표에서 글이 나뉘지 않게 합니다."""
    return _QUOTE.sub(lambda match: re.sub(r"[.,;\n|=]", " ", match[0]), text)


def _defined(text: str, support: str) -> bool:
    """"A는 B를 나타냅니다"의 A와 B를 원문의 한 문장이 함께 말하는지 봅니다. 다른 문장의 말을 이어 뜻을 새로 정한 것은 받지 않습니다."""
    for match in _SIGNIFYING.finditer(text):
        head = text[:match.start()]
        topic = max((found.end() for found in _SUBJECT.finditer(head)), default=0)
        clause = max((found.end() for found in _SOURCE_CLAUSE.finditer(head[:topic])), default=0)
        meaning = set(_content(re.split(r",\s", head[topic:])[-1]))
        meaning = meaning - _NEUTRAL - _REPORTING or meaning
        names, subject = _words(head[clause:topic]), set(_content(head[clause:topic])) - _NEUTRAL
        if not any(all(word in known or word in sentence for word in meaning) and names <= _words(sentence)
                   and (names or not subject or any(word in known or word in sentence for word in subject))
                   for sentence in re.split(r"(?<=다)\.|\n", _closed(support)) for known in (_lemmas(sentence),)):
            return False
    return True


def _handed(part: str, support: str, grounded) -> bool:
    """문서가 담당자에게 전달하라고 한 일을 "담당자에게 요청합니다"로 쓴 절인지 봅니다. 맡기는 내용은 모두 문서의 말이어야 합니다."""
    people = set(_RECIPIENT.findall(part))
    return (bool(people) and all(map(grounded, set(_content(part)) - _NEUTRAL - {"요청"}))
            and any("전달" in sentence and people <= set(_RECIPIENT.findall(sentence)) for sentence in re.split(r"[.\n|]", support)))


_DENIED_WORD = re.compile(r"\S+지(?:는|도|를)?\s*(?:않|못\s*[하한할합했]|마|말)\S*")
_DENIED_MODIFIER = re.compile(r"\S+지(?:는|도)?\s*(?:않은|않는|못한|못하는)(?=\s+[가-힣A-Za-z「])")
_LACKING = re.compile(r"(?P<thing>[^\s「」]+?)(?:이|가)\s+없는(?=\s)")


def _affirmed(text: str, source: str) -> bool:
    """문서가 "정해지지 않은 상태"나 "노드가 없는 곳"이라고만 한 것을 "정해진 상태"나 "노드가 있는 곳"으로 뒤집었는지 봅니다."""
    denied = {word for match in _DENIED_MODIFIER.finditer(source) for word in _content(match[0])} - _NEUTRAL
    said = set(_content(_DENIED_WORD.sub(" ", text))) - set(_content(_DENIED_WORD.sub(" ", source)))
    return bool(denied & said) or any(
        (there := re.compile(rf"{re.escape(match['thing'])}(?:이|가)\s+있는(?=\s)")).search(text) and not there.search(source) for match in _LACKING.finditer(source))


def _flipped(text: str, support: str) -> bool:
    """문장의 절마다 가장 가까운 원문의 절과 부정이 어긋나는지 봅니다."""
    def clauses(source, spoken):
        return [(set(_content(part)), _negated(spoken(part)), _negated(_MODIFIER_NEGATION.sub(" ", spoken(part))))
                for part in _POLARITY_CLAUSE.split(source) if part and part.strip()]

    def outside(part):
        return _QUOTE.sub("값", part)

    def kept(match):
        return " " if re.search(re.escape(_spaced(match[0])) + r"\s+(?!것)[가-힣A-Za-z「]", whole) and not re.match(r"\s+것", match.string[match.end():]) else match[0]

    whole = _spaced(support)
    plain, quoting = clauses(support, str), clauses(_closed(support), outside)
    words, pool, action = set(), plain, None
    for part in filter(None, _POLARITY_CLAUSE.split(_closed(text))):
        # "「기록이 없습니다.」가 나옵니다"의 부정은 화면 문구의 것입니다. 문구를 옮긴 절끼리는 문구 밖의 말로 견줍니다.
        quoted = _QUOTE.search(part) is not None
        spoken = outside(part) if quoted else part
        # "존재하지 않는 객체를 거부합니다"처럼 원문의 꾸미는 부정을 그대로 옮겼으면 서술어의 부정만 견줍니다.
        predicate = _DENIED_MODIFIER.sub(kept, spoken)
        negated = _negated(predicate)
        if said := {word for word in _content(part) if word not in _NEUTRAL}:
            words, pool, action = said, quoting if quoted else plain, _last_action(part)
        elif not negated or not re.search(r"다\s*$", part):
            continue  # 낱말 없이 "있지 않습니다"만 남은 끝 절은 앞 절의 부정입니다
        # 겹치는 낱말의 수가 같으면 서술어까지 같은 절이 가깝습니다.
        near = [(len(words & source_words) + (action in source_words) / 2, *others) for source_words, *others in pool]
        closest = max((score for score, *_ in near), default=0)
        if negated and closest < 1:
            return True  # 원문의 어느 절도 말하지 않은 부정입니다
        # 꾸미는 말로만 쓴 부정은 문장에서 줄여도 뜻이 뒤집히지 않으므로 두 쪽을 모두 받습니다.
        if closest >= 1 and all(negated != main and (predicate != spoken or negated != full) for score, full, main in near if score == closest):
            return True
    return False


def _document(text: str, support: str, question: str) -> str | None:
    source = _spaced(support).casefold()
    known, asked = _lemmas(support), _lemmas(question)

    def grounded(word):
        return word in known or len(word) >= 2 and word in source

    text = _reasoned(text, support, question)
    if not _defined(text, support):
        return "PREDICATE"
    text = _MEANING.sub(lambda match: " 것" + ("이며" if match[0].endswith(("며", "고")) else "입니다"), text)
    text = _NOTED.sub(" 것입니다", text)
    # 문서의 "최대 20건"을 "최대 20건만"으로 쓴 것은 같은 말입니다.
    text = _AT_MOST.sub(lambda match: match[1] if _spaced(match[1]).casefold() in source else match[0], text)
    for pattern in (_CAUSE, _TOTAL, _LATEST, _EARLIEST, _CALCULATED, _CLAIM):
        if pattern.search(text) and not pattern.search(support):
            return "UNSUPPORTED_CLAIM"
    if _ONLY.search(text) and not _LIMITED.search(support):
        return "UNSUPPORTED_CLAIM"  # 문서가 한정하지 않은 것을 "이것만"이라고 한 문장입니다
    for match in _SCREEN_NAME.finditer(text):
        # 화면 이름은 원문 표기 그대로여야 합니다. 앞말에 붙은 조사는 떼고 봅니다.
        name = match[1].casefold()
        ending = _analyzed(match[1])[-1][1]
        if name.endswith("는") and ending == "ETM" or ending == "EC":
            continue  # "이름을 찾는 메뉴"의 찾는과 "대상을 관리하며 메뉴"의 관리하며는 메뉴의 이름이 아닙니다
        if name not in source and re.sub(r"(?:에서|으로|의|은|는|이|가|을|를|에|로|과|와|한|할|된|하는)$", "", name) not in source:
            return "SCREEN_NAME"
    if _done(text) and not _done(support):
        return "PAST_ACTION"  # 안내할 절차를 이미 실행한 것처럼 쓴 문장입니다
    framed = _framed(text, question, grounded)
    spoken = {word for word in framed | _REPORTING if word in asked and not grounded(word)} | _NEUTRAL
    words = [word for word in _content(re.sub(r"(?<=수)(?:는|가)?\s*없", " 있", _SOFTENED.sub(" ", text))) if word not in spoken]
    if not words or sum(map(grounded, words)) < DOCUMENT_OVERLAP * len(words):
        return "DOCUMENT_OVERLAP"
    for part in filter(None, _SOURCE_CLAUSE.split(text)):
        used = _USED_FOR.match(part.strip()) or _BY_WAY.match(part.strip())
        action = _last_action(used["main"] if used else part)
        # "실행을 보려면"의 목적은 질문을 되풀이한 말입니다. 할 일은 그 뒤에 옵니다.
        topic = _TOPIC_END.search(part)
        echoed = _PURPOSE.search(part) or topic and _last_action(part[topic.end():]) is None  # "옮겨졌다는 보고는"도 질문이 부른 말입니다
        if action in framed or echoed and (action in asked or any(action in same and same & asked for same in _SAME_ACTION)):
            continue
        if action == "요청" and _handed(part, support, grounded):
            continue
        if action and action not in _PLAIN_PREDICATES and not grounded(action) and not any(action in same and same & known for same in _SAME_ACTION):
            return "PREDICATE"  # 문서에 없는 동작을 하거나 일어난다고 쓴 문장입니다
    # 원문에 "확인"과 "미확인"이 다 있으면 "미확인"만 쓴 문장은 뒤집은 것이 아닙니다.
    unsaid = _unprefixed(support, text)
    if _affirmed(text, support) or _unprefixed(text, support) or any(word not in support for word in unsaid):
        return "NEGATION"
    # "확인하지 못한 원인은 미확인으로 구별한다"의 조건은 문장이나 질문에 있어야 합니다.
    if not _negated(text) and not _negated(question) and any(
            all(_DENIED_MODIFIER.search(part) for part in _SOURCE_CLAUSE.split(support) if part and word in part) for word in unsaid):
        return "NEGATION"
    if "보다" not in text and any(word in text for word in re.findall(r"([가-힣]{2,})보다", support)):
        return "NEGATION"  # "새 명령보다 결과 확인을 먼저"에서 뒤로 미룬 쪽을 권한 문장입니다
    return "NEGATION" if _flipped(text, support) else None


def rejection(text: str, cited: list[Fact], question: str, facts: list[Fact]) -> str | None:
    """문장을 버릴 이유입니다. 가리킨 사실만으로 입증되면 None입니다. `facts`는 이번 답의 사실 전체입니다."""
    if reason := _shape(text):
        return reason
    if not cited or len({fact.document for fact in cited}) != 1:
        return "FACT_REFERENCE"
    support = "\n".join(fact.support for fact in cited)
    text = _without_quotes(text, cited)
    if not cited[0].document:
        text = _windowed(text, cited, facts)
    if reason := _literals(text, cited, support, question):
        return reason
    if cited[0].document:
        # 장애 원인을 조사한 자료에 덧붙인 문서로는 이유를 잇지 않습니다.
        researched = any(fact.need == cited[0].need and not fact.document for fact in facts)
        return _document(text, support, "" if researched else question)
    return _data(text, cited, support, question, facts)


def traceable(text: str, support: str, question: str) -> bool:
    """「」 안의 이름이 모두 문서에 있고 숫자가 모두 문서나 질문에 있는지 봅니다. 이름은 띄어쓰기와 대소문자를 가리지 않습니다."""
    def flat(part):
        return "".join(part.split()).casefold()

    def numbers(part):
        return set(re.findall(r"\d+(?:\.\d+)*", re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", part)))

    source = flat(support)
    return all(flat(name) in source for name in re.findall(r"「([^」]*)」", text)) and numbers(text) <= numbers(f"{support}\n{question}")


def covers(text: str, values: tuple[str, ...]) -> bool:
    return all(_contains(text, value) for value in values)
