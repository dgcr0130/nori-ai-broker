import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .json_codec import canonical_json

EMAIL_LOCAL = r"[A-Z0-9.!#$%&'*+/=?^_\x60{|}~-]"
MASK_RULES = tuple(re.compile(pattern, flags=re.ASCII | re.IGNORECASE) for pattern in (
    r"(?:bearer\s+)[A-Za-z0-9._~+/-]+=*",
    # 따옴표로 감싼 키(JSON, 이스케이프된 JSON)의 문자열 값은 공백이 있어도 같은 따옴표가 닫힐 때까지 가리고, 빈 값은 그대로 둡니다.
    r"""(?:api[_-]?key|password|passwd|secret|token)(?:(\\*["'])\s*[:=]\s*\1(?:(?!(?<!\\)\1)[^\r\n])+|(?:\\*["'])?\s*[:=]\s*(?:\\*["'])?(?!\\*["'])[^\s"',;}]+)""",
    # 이메일이 아닌 연속 문자도 한 번에 소비해 같은 구간의 접미사를 다시 검사하지 않습니다.
    rf"{EMAIL_LOCAL}+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+|(?P<unmasked>{EMAIL_LOCAL}+)",
    # 낱말 전체가 소문자 16진수 식별자(추적 ID, 커밋, 지문, UUID)이면 그 안의 숫자를 전화번호로 보지 않습니다.
    r"(?<!\w)(?-i:(?P<unmasked>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|(?=[0-9]{0,63}[a-f])[0-9a-f]{16,64}))(?!\w)"
    r"|(?<!\d)(?:\+82[- .]?)?0?1[016789][- .]?\d{3,4}[- .]?\d{4}(?!\d)",
    r"""(?:표시\s*이름|이름|성명|display[_ -]?name)(?:(\\*["'])\s*[:=]\s*\1(?:(?!(?<!\\)\1)[^\r\n])+|(?:\\*["'])?\s*[:=]\s*(?!\\*["']\\*["'](?:[\s\\,;}\])]|$))[^\s,;]+)""",
    r"(?:AIGW[_-])?SENTINEL[_:-][A-Za-z0-9_@.:-]+",
))
TIME = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2})"
    r"(?::([0-9]{2})(?:\.([0-9]{1,9}))?)?(Z|[+-][0-9]{2}:[0-9]{2})?"
)
ZONE_OFFSET = re.compile(r"([+-])(?:(\d{1,2})|(\d{2}):?(\d{2})(?::?(\d{2}))?)", re.ASCII)
UUID_TEXT = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class ApiProblem(Exception):
    def __init__(self, status: int, body: dict | None = None, retry_after: int | None = None):
        super().__init__("브로커 요청을 처리할 수 없습니다")
        self.status = status
        self.body = body
        self.retry_after = retry_after


def invalid_input() -> ApiProblem:
    return ApiProblem(400, {"message": "요청 입력을 확인해 주세요"})


def identifier(value: str) -> UUID:
    if not UUID_TEXT.fullmatch(value):
        raise ApiProblem(404)
    identifier_value = UUID(value)
    if str(identifier_value) != value:
        raise ApiProblem(404)
    return identifier_value


def is_requirement_id(value: object) -> bool:
    if not isinstance(value, str) or not UUID_TEXT.fullmatch(value):
        return False
    parsed = UUID(value)
    return parsed.version == 5 and str(parsed) == value


def _java_whitespace(char: str) -> bool:
    return char in "\t\n\v\f\r\x1c\x1d\x1e\x1f" or (
        char not in "\u00a0\u2007\u202f" and unicodedata.category(char) in {"Zs", "Zl", "Zp"}
    )


def _normalize_question(value: str) -> str:
    start, end = 0, len(value)
    while start < end and _java_whitespace(value[start]):
        start += 1
    while start < end and _java_whitespace(value[end - 1]):
        end -= 1
    return re.sub(r"\s+", " ", value[start:end], flags=re.ASCII)


def _text(value: object) -> str:
    if not isinstance(value, str) or not value or all(map(_java_whitespace, value)):
        raise invalid_input()
    if "\0" in value or any("\ud800" <= char <= "\udfff" for char in value):
        raise invalid_input()
    return value


def mask_text(value: str) -> str:
    for rule in MASK_RULES:
        value = rule.sub(lambda match: match[0] if match.lastgroup == "unmasked" else "[마스킹]", value)
    if any(match.lastgroup != "unmasked" for rule in MASK_RULES for match in rule.finditer(value)):
        raise ValueError("마스킹 적용을 확인할 수 없습니다")
    return value


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise invalid_input()
    return value


def _fixed_offset(value: str) -> timedelta:
    match = ZONE_OFFSET.fullmatch(value)
    if match is None:
        raise ValueError
    sign, short_hour, hour, minute, second = match.groups()
    hours, minutes, seconds = int(short_hour or hour), int(minute or 0), int(second or 0)
    if hours > 18 or minutes >= 60 or seconds >= 60 or (hours == 18 and (minutes or seconds)):
        raise ValueError
    return timedelta(hours=hours, minutes=minutes, seconds=seconds) * (-1 if sign == "-" else 1)


def _timezone(value: str) -> timezone | ZoneInfo:
    try:
        if value in {"Z", "UTC", "GMT", "UT"}:
            return timezone.utc
        fixed = re.fullmatch(r"(?:UTC|GMT|UT)?([+-].+)", value)
        if fixed:
            return timezone(_fixed_offset(fixed[1]))
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise invalid_input() from None


def _time(value: str, zone: timezone | ZoneInfo) -> tuple[int, int]:
    match = TIME.fullmatch(value)
    if match is None:
        raise invalid_input()
    minutes, seconds, fraction, offset = match.groups()
    try:
        # ISO 연도 0000은 윤년과 요일이 같은 400년 뒤로 옮겨 Python 날짜 범위 안에서 계산합니다.
        year_zero = minutes.startswith("0000")
        base = datetime.fromisoformat(
            ("0400" + minutes[4:] if year_zero else minutes) + ":" + (seconds or "00")
        )
        if offset is not None:
            utc = base.replace(tzinfo=timezone.utc) - (_fixed_offset(offset) if offset != "Z" else timedelta())
        else:
            candidates = {
                aware.astimezone(timezone.utc)
                for fold in (0, 1)
                if (aware := base.replace(tzinfo=zone, fold=fold)).astimezone(timezone.utc)
                    .astimezone(zone).replace(tzinfo=None) == base
            }
            if len(candidates) != 1:
                raise ValueError
            utc = candidates.pop()
        elapsed = utc - EPOCH - (timedelta(days=146097) if year_zero else timedelta())
    except (ValueError, OverflowError):
        raise invalid_input() from None
    return elapsed.days * 86400 + elapsed.seconds, int((fraction or "").ljust(9, "0"))


def _context(value: object) -> dict:
    raw = _object(value)
    timezone_text = _text(raw.get("timezone"))
    zone = _timezone(timezone_text)
    reference = _text(raw.get("referenceTime"))
    _time(reference, zone)
    result = {"timezone": timezone_text, "referenceTime": reference}
    if "timeWindow" in raw:
        window = raw["timeWindow"]
        if window is not None:
            window = _object(window)
            start, end = _text(window.get("from")), _text(window.get("to"))
            if _time(start, zone) >= _time(end, zone):
                raise invalid_input()
            window = {"from": start, "to": end}
        result["timeWindow"] = window
    return result


def _references(value: object, system: str) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise invalid_input()
    result = []
    for item in value:
        raw = _object(item)
        ref_type, ref = _text(raw.get("type")), _text(raw.get("ref"))
        if mask_text(ref_type) != ref_type or mask_text(ref) != ref:
            raise invalid_input()
        if ref.startswith("system://"):
            try:
                uri = urlsplit(ref)
            except ValueError:
                raise invalid_input() from None
            if (uri.netloc != system or not uri.path.startswith("/") or ".." in uri.path
                    or "?" in ref or "#" in ref or any(char.isspace() for char in ref)):
                raise invalid_input()
        result.append({"type": ref_type, "ref": ref})
    return result


def _options(value: object) -> dict:
    raw = _object(value)
    result = {}
    for name in ("allowTools", "allowKnowledge"):
        if name in raw:
            option = raw[name]
            if option is not None and type(option) is not bool:
                raise invalid_input()
            result[name] = option
    return result


@dataclass(frozen=True)
class AdmissionInput:
    path: str
    conversation_id: str | None
    masked_question: str = field(repr=False)
    fields: dict = field(repr=False)
    key_digest: bytes | None = field(repr=False)
    request_digest: bytes = field(repr=False)


def admission_input(
    path: str, body: object, system: str, path_conversation: str | None, idempotency_key: str | None
) -> AdmissionInput:
    raw = _object(body)
    query = _text(raw.get("query"))
    conversation = raw.get("conversationId")
    if conversation is not None:
        conversation = _text(conversation)
        if path_conversation is not None and path_conversation != conversation:
            raise invalid_input()
    selected = path_conversation if path_conversation is not None else conversation
    fields = {}
    for name, parse in (("context", _context), ("options", _options)):
        if name in raw:
            fields[name] = None if raw[name] is None else parse(raw[name])
    if "resourceRefs" in raw:
        fields["resourceRefs"] = None if raw["resourceRefs"] is None else _references(raw["resourceRefs"], system)

    # 키를 미제공한 구판은 허용하며, 저장 원장에는 키와 입력의 지문만 남깁니다.
    key_digest = None if idempotency_key is None else sha256(_text(idempotency_key).encode("utf-8")).digest()
    explicit = {"conversationId": conversation} if "conversationId" in raw else {}
    request_digest = sha256(canonical_json(
        [path, selected, _normalize_question(query), explicit, fields]
    )).digest()
    return AdmissionInput(path, selected, mask_text(query), fields, key_digest, request_digest)
