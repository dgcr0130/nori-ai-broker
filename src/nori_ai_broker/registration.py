import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec, ed25519, ed448, rsa

from .json_codec import canonical_json, decode_base64url, read_json

SYSTEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
PERMISSION = re.compile(r"[A-Z0-9_]{1,64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
PRIVATE_KEY_FIELDS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth", "k"})


@dataclass(frozen=True)
class ToolContract:
    input_schema: str
    output_schema: str
    required_permissions: frozenset[str]
    enabled: bool

    def digest(self, tool_id: str) -> str:
        wire = "\n".join((tool_id, self.input_schema, self.output_schema, ",".join(sorted(self.required_permissions))))
        return sha256(wire.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class HostRegistration:
    query_url: str
    access_url: str
    credential_ref: str
    token: str = field(repr=False)
    max_concurrent: int
    tools: Mapping[str, ToolContract]


@dataclass(frozen=True)
class SystemRegistration:
    system_id: str
    issuer: str
    token_digest: bytes = field(repr=False)
    actor_keys: Mapping[str, ec.EllipticCurvePublicKey | None] = field(repr=False)
    review_permission: str
    queue_limit: int
    admission_enabled: bool
    host: HostRegistration | None = None


@dataclass(frozen=True)
class RegistrationRevision:
    revision: str
    fingerprint: str
    queue_limit: int
    systems: Mapping[str, SystemRegistration]

    @classmethod
    def from_file(cls, path: Path) -> "RegistrationRevision":
        try:
            return cls._load(path)
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise ValueError("브로커 등록 또는 인입 인증 자격 파일이 잘못되었습니다") from None

    @classmethod
    def _load(cls, path: Path) -> "RegistrationRevision":
        raw = read_json(path.read_bytes())
        if not isinstance(raw, dict) or raw.keys() != {"revision", "queueLimit", "systems"}:
            raise ValueError
        revision = raw["revision"]
        if not isinstance(revision, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", revision):
            raise ValueError
        queue_limit = _queue_limit(raw["queueLimit"])
        if not isinstance(raw["systems"], dict):
            raise ValueError

        systems = {}
        fingerprints = {}
        digests = set()
        host_digests = set()
        for system_id, config in raw["systems"].items():
            if not SYSTEM_ID.fullmatch(system_id) or not isinstance(config, dict):
                raise ValueError
            if config.keys() - {"host"} != {
                "issuer", "serviceTokenSha256File", "actorJwksFile",
                "reviewPermission", "queueLimit", "admissionEnabled",
            }:
                raise ValueError
            issuer, review = config["issuer"], config["reviewPermission"]
            enabled = config["admissionEnabled"]
            if not isinstance(issuer, str) or not issuer.strip():
                raise ValueError
            if not isinstance(review, str) or not PERMISSION.fullmatch(review):
                raise ValueError
            if type(enabled) is not bool:
                raise ValueError
            digest = (path.parent / config["serviceTokenSha256File"]).read_text("utf-8").strip()
            if not SHA256.fullmatch(digest) or digest in digests:
                raise ValueError
            digests.add(digest)
            jwks = read_json((path.parent / config["actorJwksFile"]).read_bytes())
            keys = _actor_keys(jwks)
            system_queue = _queue_limit(config["queueLimit"])
            host = _host(config["host"], path.parent) if "host" in config else None
            systems[system_id] = SystemRegistration(
                system_id, issuer, bytes.fromhex(digest), MappingProxyType(keys), review, system_queue, enabled, host
            )
            fingerprints[system_id] = [issuer, digest, jwks, review, system_queue, enabled]
            if host:
                host_digest = sha256(host.token.encode()).hexdigest()
                if host_digest in host_digests:
                    raise ValueError
                host_digests.add(host_digest)
                fingerprints[system_id].append([
                    host.query_url, host.access_url, host.credential_ref, host_digest,
                    host.max_concurrent, {
                        tool_id: [tool.digest(tool_id), tool.enabled] for tool_id, tool in host.tools.items()
                    },
                ])

        if digests & host_digests:
            raise ValueError
        fingerprint = sha256(canonical_json([queue_limit, fingerprints])).hexdigest()
        return cls(revision, fingerprint, queue_limit, MappingProxyType(systems))


def _host(config: object, parent: Path) -> HostRegistration:
    if not isinstance(config, dict) or config.keys() != {
        "queryUrl", "accessDecisionUrl", "credentialRef", "serviceTokenFile", "maxConcurrent", "tools",
    }:
        raise ValueError
    token = (parent / config["serviceTokenFile"]).read_text("utf-8").strip()
    if not re.fullmatch(r"[!-~]{16,4096}", token):
        raise ValueError
    credential_ref = config["credentialRef"]
    concurrent = config["maxConcurrent"]
    raw_tools = config["tools"]
    if not isinstance(credential_ref, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", credential_ref):
        raise ValueError
    if type(concurrent) is not int or not 1 <= concurrent <= 1024 or not isinstance(raw_tools, dict) or not raw_tools:
        raise ValueError
    tools = {}
    for name, raw in raw_tools.items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name) or not isinstance(raw, dict):
            raise ValueError
        if raw.keys() != {"inputSchema", "outputSchema", "requiredPermissions", "enabled"}:
            raise ValueError
        required = raw["requiredPermissions"]
        schemas = (raw["inputSchema"], raw["outputSchema"])
        if any(not isinstance(schema, str) or not re.fullmatch(r"[A-Za-z0-9_:.,-]{1,4096}", schema) for schema in schemas):
            raise ValueError
        if not isinstance(required, list) or not required or any(
            not isinstance(value, str) or not PERMISSION.fullmatch(value) for value in required
        ) or len(required) != len(set(required)) or type(raw["enabled"]) is not bool:
            raise ValueError
        tools[name] = ToolContract(*schemas, frozenset(required), raw["enabled"])
    return HostRegistration(
        _host_url(config["queryUrl"], "/internal/ai/v1/query"),
        _host_url(config["accessDecisionUrl"], "/internal/ai/v1/access-decisions"),
        credential_ref, token, concurrent, MappingProxyType(tools),
    )


def _host_url(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.isascii() or any(c.isspace() for c in value):
        raise ValueError
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError
    if parsed.path != path or parsed.query or parsed.fragment or parsed.port == 0:
        raise ValueError
    return value


def _queue_limit(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 2_147_483_647:
        raise ValueError
    return value


def _reject_private_fields(value: object) -> None:
    if isinstance(value, dict):
        if value.keys() & PRIVATE_KEY_FIELDS:
            raise ValueError
        for item in value.values():
            _reject_private_fields(item)
    elif isinstance(value, list):
        for item in value:
            _reject_private_fields(item)


def _actor_keys(jwks: object) -> dict[str, ec.EllipticCurvePublicKey | None]:
    _reject_private_fields(jwks)
    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list) or not jwks["keys"]:
        raise ValueError
    keys = {}
    for item in jwks["keys"]:
        kid = item["kid"]
        if not isinstance(kid, str) or not kid.strip() or kid in keys:
            raise ValueError
        keys[kid] = _actor_key(item)
    return keys


def _actor_key(jwk: dict) -> ec.EllipticCurvePublicKey | None:
    kind = jwk["kty"]
    alg = jwk.get("alg")
    supported = None
    if kind == "EC":
        curve, algorithm = {
            "P-256": (ec.SECP256R1(), "ES256"),
            "P-384": (ec.SECP384R1(), "ES384"),
            "P-521": (ec.SECP521R1(), "ES512"),
        }[jwk["crv"]]
        x, y = decode_base64url(jwk["x"]), decode_base64url(jwk["y"])
        if len(x) != (curve.key_size + 7) // 8 or len(y) != len(x):
            raise ValueError
        key = ec.EllipticCurvePublicNumbers(int.from_bytes(x), int.from_bytes(y), curve).public_key()
        algorithms = {algorithm}
        if algorithm == "ES256":
            supported = key
    elif kind == "RSA":
        e, n = (int.from_bytes(decode_base64url(jwk[field])) for field in ("e", "n"))
        rsa.RSAPublicNumbers(e, n).public_key()
        algorithms = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512"}
    elif kind == "OKP":
        key_type = {"Ed25519": ed25519.Ed25519PublicKey, "Ed448": ed448.Ed448PublicKey}[jwk["crv"]]
        key_type.from_public_bytes(decode_base64url(jwk["x"]))
        algorithms = {"EdDSA", "Ed25519", "Ed448"}
    else:
        raise ValueError
    if alg is not None and alg not in algorithms:
        raise ValueError
    return supported
