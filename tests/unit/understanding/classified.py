"""모델이 읽은 요구를 넣어 서버의 셈과 칸 채우기를 함께 확인하는 시험 도우미입니다."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from nori_ai_broker.registration import WorkflowRegistration
from nori_ai_broker.understanding.graph import build_graph
from nori_ai_broker.understanding.mentions import analyze_text
from nori_ai_broker.understanding.needs import CALCULATIONS, ReadNeed, settle
from nori_ai_broker.understanding.reading import REQUEST_LENGTH, choices
from nori_ai_broker.understanding.types import ApprovedContext, ContextRef, Need, RequirementGraph


SEOUL = ZoneInfo("Asia/Seoul")
REFERENCE = datetime(2026, 12, 14, 3, 0, tzinfo=UTC)


def context(*refs: ContextRef) -> ApprovedContext:
    return ApprovedContext(refs, SEOUL, REFERENCE)


def row(request: str, intent: str, *subjects: str, times: tuple[str, ...] = (), calc: str = "없음") -> ReadNeed:
    """모델 응답 한 줄입니다. 모델은 요구의 앞 열 글자만 적습니다."""
    return ReadNeed(request[:REQUEST_LENGTH], None, intent, subjects, times, CALCULATIONS[calc])


def graph(question: str, registration: WorkflowRegistration, *rows: ReadNeed,
          approved: ApprovedContext | None = None) -> RequirementGraph:
    assert all(item.text in question for item in rows)
    approved = approved or context()
    text = analyze_text(question, registration, approved.zone, approved.reference_time)
    return build_graph(text, approved, settle(text, approved, rows, registration), choices(text, approved), registration)


def only(result: RequirementGraph, intent: str) -> Need:
    need, = (item for item in result.needs if item.intent == intent)
    return need
