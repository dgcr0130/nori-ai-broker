import base64
import json
import re
from decimal import Decimal
from typing import Any


def read_json(data: bytes, *, precise_numbers: bool = False) -> Any:
    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("중복 JSON 키입니다")
            result[key] = value
        return result

    def invalid_number(_: str) -> None:
        raise ValueError("유효하지 않은 JSON 숫자입니다")

    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=unique_keys,
        parse_constant=invalid_number,
        parse_float=Decimal if precise_numbers else float,
        parse_int=Decimal if precise_numbers else int,
    )


def canonical_json(data: Any) -> bytes:
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def decode_base64url(value: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Base64URL 입력이 잘못되었습니다")
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def encode_base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")
