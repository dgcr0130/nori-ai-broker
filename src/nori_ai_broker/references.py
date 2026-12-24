import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from zoneinfo import ZoneInfo

from .registration import WorkflowRegistration
from .wire import EPOCH, _time, _timezone


# 끝을 담지 않는 조회 구간에 시각 하나를 넣을 때의 나노초 길이입니다. 마이크로초까지만 가리는 원천에서도 구간이 비지 않습니다.
MOMENT = 1_000


class ContractError(ValueError):
    pass


def _canonical_time(value: tuple[int, int]) -> str:
    seconds, nanos = value
    day = EPOCH + timedelta(seconds=seconds)
    fraction = f".{nanos:09d}".rstrip("0") if nanos else ""
    return day.isoformat(timespec="seconds")[:-6] + fraction + "Z"


def _valid_window(period: list[str] | tuple[str, str] | None, max_minutes: int) -> bool:
    if period is None:
        return True
    first, last = (_time(value, UTC) for value in period)
    return first < last and (last[0] - first[0]) * 10**9 + last[1] - first[1] <= max_minutes * 60 * 10**9


def resolve_references[T](
    fields: Mapping[str, object], registration: WorkflowRegistration, admitted: datetime,
    authorize: Callable[[str, str], T],
) -> tuple[dict[tuple[str, str], T | None], tuple[str, str] | None, timezone | ZoneInfo, datetime]:
    """비동기 호스트 승인 전에 이번 요청의 후보와 고정 기간을 만듭니다."""
    # 요청 필드는 wire 검증을 거쳐 저장됩니다.
    context = cast(Mapping[str, str | dict[str, str] | None], fields.get("context") or {})
    zone = _timezone(cast(str, context.get("timezone", registration.timezone)))
    seconds, nanos = _time(cast(str, context["referenceTime"]), zone) if context else (None, 0)
    reference = admitted if seconds is None else EPOCH + timedelta(seconds=seconds, microseconds=nanos // 1000)
    candidates = {}
    for item in cast(list[dict[str, str]], fields.get("resourceRefs") or []):
        target_type, value = item["type"], registration.canonical(item["type"], item["ref"])
        pattern = registration.reference_patterns.get(target_type)
        if pattern is None:
            continue
        candidates[(target_type, value)] = authorize(target_type, value) if re.fullmatch(pattern, value, flags=re.I) else None
    window = cast(dict[str, str] | None, context.get("timeWindow"))
    period = (_canonical_time(_time(window["from"], zone)), _canonical_time(_time(window["to"], zone))) if window else None
    return candidates, period, zone, reference
