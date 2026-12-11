import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from time import time_ns
from uuid import UUID, uuid4

import httpx

from .auth import Actor
from .json_codec import canonical_json, decode_base64url, read_json
from .registration import HostRegistration, PERMISSION, RegistrationRevision, SHA256

MAX_REQUEST = 64 * 1024
MAX_RESPONSE = 1024 * 1024
MAX_WAIT = timedelta(seconds=30)


class Purpose(StrEnum):
    QUERY_SEND = "QUERY_SEND"
    QUERY_RESULT = "QUERY_RESULT"
    MODEL_SEND = "MODEL_SEND"
    RESULT_COMMIT = "RESULT_COMMIT"
    HISTORY_USE = "HISTORY_USE"
    RESULT_READ = "RESULT_READ"
    HISTORY_READ = "HISTORY_READ"
    EVIDENCE_READ = "EVIDENCE_READ"
    EXPORT_READ = "EXPORT_READ"
    AUDIT_READ = "AUDIT_READ"
    REVIEW_READ = "REVIEW_READ"

    @property
    def sends(self):
        return self in (self.QUERY_SEND, self.MODEL_SEND)

    @property
    def uses_delegation(self):
        return self.sends or self in (self.QUERY_RESULT, self.RESULT_COMMIT, self.HISTORY_USE)


@dataclass(frozen=True)
class Scope:
    tool_id: str
    resource_id: str
    row_id: str | None
    field_id: str | None
    contract_digest: str
    required_permissions: frozenset[str]

    @classmethod
    def for_resource(cls, tool_id, resource_id, contract, row_id=None, field_id=None):
        return cls(tool_id, resource_id, row_id, field_id, contract.digest(tool_id), contract.required_permissions)

    @classmethod
    def load(cls, value):
        if not isinstance(value, dict) or value.keys() != {
            "toolId", "resourceId", "rowId", "fieldId", "contractDigest", "requiredPermissions",
        } or not isinstance(value["requiredPermissions"], list):
            raise ValueError("저장된 보호 범위를 확인해 주세요")
        if any(not isinstance(value[key], str) for key in ("toolId", "resourceId", "contractDigest")) or any(
            value[key] is not None and not isinstance(value[key], str) for key in ("rowId", "fieldId")
        ) or any(not isinstance(code, str) for code in value["requiredPermissions"]):
            raise ValueError("저장된 보호 범위를 확인해 주세요")
        return cls(value["toolId"], value["resourceId"], value["rowId"], value["fieldId"],
                   value["contractDigest"], frozenset(value["requiredPermissions"]))

    def wire(self):
        return {
            "toolId": self.tool_id, "resourceId": self.resource_id, "rowId": self.row_id,
            "fieldId": self.field_id, "contractDigest": self.contract_digest,
        }

    def stored(self):
        return self.wire() | {"requiredPermissions": sorted(self.required_permissions)}


@dataclass(frozen=True)
class ExecutionIdentity:
    system_id: str
    subject: str
    job_id: UUID
    attempt: int
    ownership: int
    worker_id: UUID
    revision: str
    deadline: datetime
    delegation: str = field(repr=False)
    permission_digest: str = field(repr=False)
    permissions: frozenset[str]

    @classmethod
    def from_job(cls, row):
        return cls(row["owner_system"], row["owner_subject"], row["id"], row["attempt"], row["ownership"],
                   row["worker_id"], row["revision"], row["expires_at"], row["delegation"],
                   row["permission_digest"], frozenset(row["permission_codes"]))

    def deadline_bound(self, *limits: datetime) -> datetime:
        # 위임의 시작 시각은 기한을 앞당기는 데만 사용합니다. HMAC과 실제 만료는 호스트가 검증합니다.
        raw = decode_base64url(self.delegation)
        if len(raw) != 89 or raw[0] != 1:
            raise ValueError("위임 형식을 확인해 주세요")
        delegated = datetime.fromtimestamp(int.from_bytes(raw[1:9], signed=True) + 180, UTC)
        return min(self.deadline, delegated, *limits)


@dataclass(frozen=True)
class Decision:
    verdict: str = "UNKNOWN"
    decision_id: UUID | None = None
    policy_revision: int = 0


async def receive_json(client, url, headers, body, expires, *, trace=None):
    if len(body) > MAX_REQUEST:
        raise ValueError("내부 요청이 허용 크기를 초과했습니다")
    remaining = (expires - datetime.now(UTC)).total_seconds()
    if remaining <= 0:
        raise TimeoutError
    async with asyncio.timeout(remaining), client.stream(
        "POST", url, headers=headers | {"Accept-Encoding": "identity", "Content-Type": "application/json"},
        content=body, timeout=httpx.Timeout(remaining, connect=min(remaining, 2)),
        extensions={"trace": trace} if trace else None,
    ) as response:
        if response.headers.get("content-type", "").partition(";")[0].lower() != "application/json":
            raise ValueError("내부 응답 형식이 잘못되었습니다")
        if response.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("내부 응답 인코딩이 잘못되었습니다")
        data = bytearray()
        async for chunk in response.aiter_raw():
            if len(data) + len(chunk) > MAX_RESPONSE:
                raise ValueError("내부 응답이 허용 크기를 초과했습니다")
            data.extend(chunk)
        return response.status_code, read_json(data)


def utc_text(instant: datetime):
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def request_headers(host, system_job, subject, delegation=None):
    headers = {"Authorization": f"Bearer {host.token}", "X-Request-Id": str(system_job), "X-Actor-Subject": subject}
    if delegation is not None:
        headers["X-Delegation-Id"] = delegation
    return headers


class AccessDecisionClient:
    def __init__(self, http: httpx.AsyncClient, registration: RegistrationRevision):
        self.http = http
        self.registration = registration

    def host(self, system_id, revision) -> HostRegistration | None:
        system = self.registration.systems.get(system_id)
        return system.host if system and self.registration.revision == revision else None

    async def decide(self, *, system_id, subject, job_id, revision, purpose, boundary, attempt, expires,
                     pdg, permissions, scopes, delegation=None, assertion=None, input_digest=None):
        source = self.host(system_id, revision)
        if source is None or type(attempt) is not int or not 1 <= attempt < 2 ** 31:
            return Decision()
        if not scopes or len(scopes) > 256 or len(set(scopes)) != len(scopes):
            return Decision()
        if purpose.uses_delegation != (delegation is not None and assertion is None):
            return Decision()
        if not purpose.uses_delegation and (assertion is None or delegation is not None):
            return Decision()
        if purpose.sends != (isinstance(input_digest, str) and SHA256.fullmatch(input_digest) is not None):
            return Decision()
        if not purpose.sends and input_digest is not None:
            return Decision()
        if not SHA256.fullmatch(pdg) or sha256("\n".join(sorted(permissions)).encode()).hexdigest() != pdg:
            return Decision()
        for scope in scopes:
            tool = source.tools.get(scope.tool_id)
            if not tool or not tool.enabled or tool.digest(scope.tool_id) != scope.contract_digest:
                return Decision()
            if tool.required_permissions != scope.required_permissions or not tool.required_permissions <= permissions:
                return Decision("DENY")
            if not _scope_valid(scope):
                return Decision()
        now = datetime.now(UTC)
        if not now < expires <= now + MAX_WAIT:
            return Decision()
        bound = {
            "version": "1", "systemId": system_id, "subject": subject, "jobId": str(job_id),
            "registrationRevision": revision, "purpose": purpose.value, "boundaryId": str(boundary),
            "attempt": attempt, "expiresAt": utc_text(expires), "scopes": [scope.wire() for scope in scopes],
            "inputDigest": input_digest, "permissionDigest": pdg,
        }
        try:
            status, payload = await receive_json(
                self.http, source.access_url, request_headers(source, job_id, subject, delegation),
                canonical_json(bound | {"delegationId": delegation, "actorAssertion": assertion}), expires,
            )
            if status != 200 or not isinstance(payload, dict):
                return Decision()
            if payload.keys() != bound.keys() | {"verdict", "decisionId", "policyRevision"}:
                return Decision()
            echoed = {key: payload[key] for key in bound}
            if canonical_json(echoed) != canonical_json(bound) or datetime.now(UTC) >= expires:
                return Decision()
            if payload["verdict"] not in ("ALLOW", "DENY"):
                return Decision()
            decision = UUID(payload["decisionId"])
            policy = payload["policyRevision"]
            if str(decision) != payload["decisionId"] or type(policy) is not int or not 0 < policy < 2 ** 63:
                return Decision()
            return Decision(payload["verdict"], decision, policy)
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, AttributeError, RecursionError):
            return Decision()


def _scope_valid(scope):
    if not isinstance(scope.resource_id, str) or not 0 < len(scope.resource_id) <= 256:
        return False
    if scope.row_id is not None and (not isinstance(scope.row_id, str) or not 0 < len(scope.row_id) <= 256):
        return False
    if scope.field_id is not None and (scope.row_id is None or not isinstance(scope.field_id, str)):
        return False
    return all(value is None or all(ord(c) >= 32 and ord(c) != 127 for c in value)
               for value in (scope.resource_id, scope.row_id, scope.field_id))


async def approve_use(client, identity: ExecutionIdentity, purpose: Purpose, boundary: UUID, scopes: list[Scope],
                      *, expires: datetime, input_digest: str | None = None):
    if not purpose.uses_delegation:
        return Decision()
    try:
        expires = identity.deadline_bound(expires, datetime.now(UTC) + MAX_WAIT)
    except (ValueError, OverflowError, OSError):
        return Decision()
    return await client.decide(
        system_id=identity.system_id, subject=identity.subject, job_id=identity.job_id, revision=identity.revision,
        purpose=purpose, boundary=boundary, attempt=identity.attempt, expires=expires, pdg=identity.permission_digest,
        permissions=identity.permissions, scopes=scopes, delegation=identity.delegation, input_digest=input_digest,
    )


async def check_read_access(client, actor: Actor, job: dict, purpose: Purpose, *, require_all_sources=False):
    if purpose.uses_delegation or actor.delegation is not None or not actor.assertion or time_ns() >= actor.expires_ns:
        return False
    if (job["owner_system"], job["owner_subject"]) != (actor.system_id, actor.subject):
        return False
    try:
        dependencies = job["result_dependencies"]
        if (not isinstance(dependencies, dict) or set(dependencies) - {"hostScopes", "documents", "sources"}
                or not isinstance(dependencies.get("hostScopes", []), list)
                or not isinstance(dependencies.get("documents", []), list)
                or not source_permissions_allowed(dependencies, actor.permissions, require_all=require_all_sources)):
            return False
        scopes = [Scope.load(item) for item in dependencies.get("hostScopes", [])]
        # 현재 단언의 유효기간 안에서 보고 이전 Job의 위임은 전달하지 않습니다.
        now = datetime.now(UTC)
        expires = min(now + timedelta(seconds=5), datetime.fromtimestamp(actor.expires_ns // 1_000_000_000, UTC)
                      + timedelta(microseconds=(actor.expires_ns % 1_000_000_000) // 1000))
    except (ValueError, AttributeError, TypeError, OverflowError):
        return False
    alternatives = await active_source_scopes(dependencies, actor.permissions, lambda scope: client.decide(
        system_id=actor.system_id, subject=actor.subject, job_id=job["id"], revision=job["revision"], purpose=purpose,
        boundary=uuid4(), attempt=max(job["attempt"], 1), expires=expires, pdg=actor.permission_digest,
        permissions=actor.permissions, scopes=[scope], assertion=actor.assertion,
    ), require_all=require_all_sources)
    if alternatives is None:
        return False
    scopes = list(dict.fromkeys(scopes + alternatives))
    if not scopes:
        return bool(dependencies.get("sources")) and not dependencies.get("documents")
    checked = await client.decide(
        system_id=actor.system_id, subject=actor.subject, job_id=job["id"], revision=job["revision"],
        purpose=purpose, boundary=uuid4(), attempt=max(job["attempt"], 1), expires=expires,
        pdg=actor.permission_digest, permissions=actor.permissions, scopes=scopes, assertion=actor.assertion,
    )
    return checked.verdict == "ALLOW"


def source_permissions_allowed(dependencies, permissions, *, require_all=False):
    sources = dependencies.get("sources", [])
    if not isinstance(sources, list):
        return False
    for source in sources:
        if not isinstance(source, dict) or set(source) not in ({"permissions"}, {"permissions", "grants"}):
            return False
        required = source["permissions"]
        if not isinstance(required, list) or any(not isinstance(code, str) or not PERMISSION.fullmatch(code) for code in required):
            return False
        if required and (not set(required) <= permissions if require_all else not set(required).intersection(permissions)):
            return False
    return True


async def active_source_scopes(dependencies, permissions, decide, *, require_all=False):
    if not source_permissions_allowed(dependencies, permissions, require_all=require_all):
        return None
    authorized = []
    for source in dependencies.get("sources", []):
        if "grants" not in source:
            continue
        grants = source["grants"]
        if not isinstance(grants, dict) or set(grants) != set(source["permissions"]):
            return None
        active = []
        for code in source["permissions"]:
            if code not in permissions:
                continue
            try:
                scope = Scope.load(grants[code])
            except (ValueError, TypeError):
                return None
            if scope.required_permissions != {code}:
                return None
            if (await decide(scope)).verdict == "ALLOW":
                active.append(scope)
                if not require_all:
                    break
            elif require_all:
                return None
        if not active:
            return None
        authorized.extend(active)
    return authorized
