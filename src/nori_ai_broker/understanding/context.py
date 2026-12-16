from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo

from ..references import ContractError
from ..wire import EPOCH, _time
from .types import ApprovedContext, ContextRef, JsonValue, RefKind, RefTag


def _instant(value: str, zone: ZoneInfo | timezone) -> datetime:
    seconds, nanos = _time(value, zone)
    return EPOCH + timedelta(seconds=seconds, microseconds=nanos // 1000)


def _period(value: JsonValue, zone: ZoneInfo | timezone) -> tuple[datetime, datetime] | None:
    if value is None:
        return None
    if isinstance(value, list) and len(value) == 2:
        start, end = value
        if isinstance(start, str) and isinstance(end, str):
            return _instant(start, zone), _instant(end, zone)
    raise ContractError("승인된 기간 참조에 시작과 끝이 필요합니다")


def _names(value: JsonValue) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(cast(list[str], value))
    raise ContractError("승인 참조의 이름 목록을 확인할 수 없습니다")


def _answer_intents(value: JsonValue) -> tuple[str, ...]:
    requirements = value.get("requirements") if isinstance(value, dict) else None
    if not isinstance(requirements, list):
        raise ContractError("검증된 답변의 요구를 확인할 수 없습니다")
    return _names([item.get("intent") if isinstance(item, dict) else None for item in requirements])


def _context_ref(key: str, row: Mapping[str, JsonValue], zone: ZoneInfo | timezone) -> ContextRef:
    tag, kind = row.get("tag"), row.get("kind")
    if not isinstance(tag, str) or tag not in RefTag or not isinstance(kind, str) or kind not in RefKind:
        raise ContractError("승인 참조의 종류를 확인할 수 없습니다")
    order = 0 if kind == RefKind.REQUEST else row.get("order")
    if row.get("id") != key or type(order) is not int or kind == RefKind.HISTORY and order < 1:
        raise ContractError("승인 참조의 ID와 이력 위치를 확인할 수 없습니다")
    target = row.get("value") if tag == RefTag.TARGET else row.get("target")
    target_type, intent = row.get("type"), row.get("intent")
    return ContextRef(
        id=key, kind=RefKind(kind), tag=RefTag(tag),
        target_type=target_type if isinstance(target_type, str) else None,
        target=target if isinstance(target, str) else None,
        period=_period(row.get("value") if tag == RefTag.PERIOD else row.get("period"), zone),
        intent=intent if isinstance(intent, str) else None,
        outputs=_names(row.get("outputs")), missing=_names(row.get("missing")),
        answer_intents=_answer_intents(row.get("verified")) if tag == RefTag.ANSWER else (), order=order,
    )


def approved_context(
    references: Mapping[str, Mapping[str, JsonValue]], zone: ZoneInfo | timezone, reference_time: datetime,
) -> ApprovedContext:
    """승인된 저장 참조와 시각만 분류 문맥으로 옮깁니다."""
    if reference_time.utcoffset() is None:
        raise ContractError("분류 기준 시각에 시간대가 필요합니다")
    return ApprovedContext(tuple(_context_ref(ref_id, row, zone) for ref_id, row in references.items()),
                           zone, reference_time.astimezone(UTC))
