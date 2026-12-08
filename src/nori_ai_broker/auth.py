import hmac
import re
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from time import time_ns
from typing import Callable, Sequence

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

from .json_codec import decode_base64url, read_json
from .registration import PERMISSION, SHA256, RegistrationRevision, SystemRegistration

NANOSECONDS = 1_000_000_000
MIN_INSTANT_NS = -31_557_014_167_219_200 * NANOSECONDS
MAX_INSTANT_NS = 31_556_889_864_403_200 * NANOSECONDS - 1
SUBJECT = re.compile(r"[A-Za-z0-9_-]{1,64}")
DELEGATION = re.compile(r"[A-Za-z0-9_-]{22,128}")
JOB_PATH = re.compile(r"/v1/(?:query|analyses|conversations/[^/]+/messages)")
UNTRUSTED_KEYS = {"jku", "jwk", "x5u"}


class AuthRejected(Exception):
    def __init__(self, reason: str):
        super().__init__("인입 인증이 거절되었습니다")
        self.reason = reason
        self.status = 403 if reason == "SYSTEM_SCOPE_MISMATCH" else 401


@dataclass(frozen=True)
class Actor:
    system_id: str
    subject: str
    permissions: frozenset[str]
    permission_digest: str = field(repr=False)
    expires_ns: int
    delegation: str | None = field(repr=False)
    assertion: str | None = field(default=None, repr=False, compare=False)


def is_job_path(method: str, path: str) -> bool:
    return method == "POST" and JOB_PATH.fullmatch(path) is not None


def verify_service(
    headers: Sequence[str], registration: RegistrationRevision
) -> SystemRegistration:
    if not headers or not headers[0].strip():
        raise AuthRejected("SERVICE_TOKEN_MISSING")
    if len(headers) != 1 or not re.fullmatch(r"Bearer [^\s]+", headers[0], flags=re.ASCII):
        raise AuthRejected("SERVICE_TOKEN_INVALID")
    digest = sha256(headers[0][7:].encode("utf-8")).digest()
    owner = None
    for system in registration.systems.values():
        if hmac.compare_digest(digest, system.token_digest):
            owner = system
    if owner is None:
        raise AuthRejected("SERVICE_TOKEN_INVALID")
    return owner


def assertion_from(headers: Sequence[str], body: object) -> str:
    in_body = isinstance(body, dict) and "contextRef" in body
    if len(headers) > 1 or (headers and in_body):
        raise AuthRejected("ACTOR_ASSERTION_MISSING")
    value = headers[0] if headers else body["contextRef"] if in_body else None
    if not isinstance(value, str) or not value.strip():
        raise AuthRejected("ACTOR_ASSERTION_MISSING")
    return value


def verify_actor(
    assertion: str,
    system: SystemRegistration,
    *,
    job: bool,
    clock: Callable[[], int] = time_ns,
) -> Actor:
    try:
        head, body, signature = assertion.split(".")
        header = read_json(decode_base64url(head))
        if not isinstance(header, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise AuthRejected("SIGNATURE_INVALID") from None

    if header.get("alg") != "ES256":
        raise AuthRejected("ALGORITHM_NOT_ALLOWED")
    if header.keys() & UNTRUSTED_KEYS:
        raise AuthRejected("UNTRUSTED_KEY_REFERENCE")
    if header.get("crit") or header.get("b64", True) is not True:
        raise AuthRejected("SIGNATURE_INVALID")
    kid = header.get("kid")
    if not isinstance(kid, str) or kid not in system.actor_keys:
        raise AuthRejected("UNKNOWN_KID")
    key = system.actor_keys[kid]
    if key is None:
        raise AuthRejected("SIGNATURE_INVALID")
    try:
        raw_signature = decode_base64url(signature)
        if len(raw_signature) != 64:
            raise ValueError
        payload = decode_base64url(body)
        der = utils.encode_dss_signature(int.from_bytes(raw_signature[:32]), int.from_bytes(raw_signature[32:]))
        key.verify(der, f"{head}.{body}".encode("ascii"), ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError):
        raise AuthRejected("SIGNATURE_INVALID") from None

    try:
        claims = read_json(payload, precise_numbers=True)
        if not isinstance(claims, dict):
            raise ValueError
        if not isinstance(claims.get("iat"), Decimal) or not isinstance(claims.get("exp"), Decimal):
            raise ValueError
    except (ValueError, ArithmeticError, RecursionError):
        raise AuthRejected("ASSERTION_TIME_INVALID") from None

    if claims.get("iss") != system.issuer:
        raise AuthRejected("ISSUER_INVALID")
    if claims.get("aud") not in ("ai-gateway", ["ai-gateway"]):
        raise AuthRejected("AUDIENCE_INVALID")
    issued = _numeric_date_ns(claims["iat"])
    expires = _numeric_date_ns(claims["exp"])
    now = clock()
    if not 0 < expires - issued <= 60 * NANOSECONDS:
        raise AuthRejected("ASSERTION_LIFETIME_INVALID")
    if issued > now:
        raise AuthRejected("ASSERTION_TIME_INVALID")
    if now >= expires:
        raise AuthRejected("ASSERTION_EXPIRED")

    subject = claims.get("sub")
    if not isinstance(subject, str) or not SUBJECT.fullmatch(subject):
        raise AuthRejected("SUBJECT_INVALID")
    if claims.get("scope") != "READ":
        raise AuthRejected("READ_SCOPE_INVALID")
    permissions = claims.get("perm")
    if not isinstance(permissions, list) or any(
        not isinstance(value, str) or not PERMISSION.fullmatch(value) for value in permissions
    ):
        raise AuthRejected("PERMISSIONS_INVALID")
    if "pdg" not in claims:
        raise AuthRejected("PDG_MISSING")
    digest = claims["pdg"]
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        raise AuthRejected("PDG_INVALID")
    if system.host is not None and (len(permissions) != len(set(permissions)) or
            sha256("\n".join(sorted(permissions)).encode()).hexdigest() != digest):
        raise AuthRejected("PDG_INVALID")
    delegation = claims.get("dlg")
    if not job and "dlg" in claims:
        raise AuthRejected("DELEGATION_FORBIDDEN")
    if job and (not isinstance(delegation, str) or not DELEGATION.fullmatch(delegation)):
        raise AuthRejected("DELEGATION_INVALID")
    if claims.get("sys") != system.system_id:
        raise AuthRejected("SYSTEM_SCOPE_MISMATCH")
    return Actor(system.system_id, subject, frozenset(permissions), digest, expires, delegation, None if job else assertion)


def _numeric_date_ns(value: Decimal) -> int:
    sign, digits, exponent = value.as_tuple()
    if not any(digits):
        return 0
    # Decimal의 기본 정밀도에 따른 반올림 없이 나노초 정수로 변환합니다.
    shift = exponent + 9
    if shift < 0:
        if -shift >= len(digits) or any(digits[shift:]):
            raise AuthRejected("ASSERTION_TIME_INVALID")
        digits, shift = digits[:shift], 0
    if len(digits) + shift > 26:
        raise AuthRejected("ASSERTION_TIME_INVALID")
    result = int("".join(map(str, digits))) * 10**shift
    result = -result if sign else result
    if not MIN_INSTANT_NS <= result <= MAX_INSTANT_NS:
        raise AuthRejected("ASSERTION_TIME_INVALID")
    return result


def check_body_system(body: object, system_id: str) -> None:
    if not isinstance(body, dict):
        return
    for name in ("system", "originSystem", "targetSystem"):
        if name in body and body[name] != system_id:
            raise AuthRejected("SYSTEM_SCOPE_MISMATCH")
    if "authorizedSystems" in body:
        systems = body["authorizedSystems"]
        if not isinstance(systems, list) or not systems or any(value != system_id for value in systems):
            raise AuthRejected("SYSTEM_SCOPE_MISMATCH")
