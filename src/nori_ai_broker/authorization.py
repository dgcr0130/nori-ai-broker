import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from time import time_ns
from unicodedata import category
from uuid import UUID, uuid4

import httpx

from .auth import Actor
from .contracts import ContractRegistry, TOOL_ID
from .json_codec import canonical_json, decode_base64url, read_json
from .registration import HostRegistration, PERMISSION, RegistrationRevision, SHA256

MAX_REQUEST = 64 * 1024
MAX_DECISION_REQUEST = 512 * 1024
MAX_DECISION_SCOPES = 256
ENVELOPE_RESERVE = 48 * 1024
LOGGER = logging.getLogger(__name__)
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


# 호스트가 만든 위임의 유효 시간입니다. 가장 긴 작업(코드 검토)에 맞춘 상한이고, 다른 작업은 작업의 기한이 먼저 끝납니다.
DELEGATION_SECONDS = 900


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
        delegated = datetime.fromtimestamp(int.from_bytes(raw[1:9], signed=True) + DELEGATION_SECONDS, UTC)
        return min(self.deadline, delegated, *limits)


def aggregate(verdicts):
    values = set(verdicts)
    if "DENY" in values:
        return "DENY"
    return "UNKNOWN" if "UNKNOWN" in values else "ALLOW"


def permission_error(verdict):
    return {"DENY": "DENIED", "UNKNOWN": "PERMISSION_UNAVAILABLE"}[verdict]


@dataclass(frozen=True)
class Decision:
    verdicts: tuple[str, ...] = ("UNKNOWN",)
    decision_id: UUID | None = None
    policy_revision: int = 0

    @property
    def verdict(self):
        return aggregate(self.verdicts) if self.verdicts else "UNKNOWN"


def decision_body(*, system_id, subject, job_id, purpose, boundary, attempt, expires, scopes, input_digest,
                  pdg, delegation=None, assertion=None):
    return canonical_json({
        "version": "2", "systemId": system_id, "subject": subject, "jobId": str(job_id),
        "purpose": purpose.value, "boundaryId": str(boundary), "attempt": attempt, "expiresAt": utc_text(expires),
        "scopes": [scope.wire() for scope in scopes], "inputDigest": input_digest,
        "permissionDigest": pdg, "delegationId": delegation, "actorAssertion": assertion,
    })


def _checked_decision(bound, payload, expires, now):
    if not isinstance(payload, dict) or payload.keys() != bound.keys() | {"verdicts", "decisionId", "policyRevision"}:
        raise ValueError
    if now >= expires or canonical_json({key: payload[key] for key in bound}) != canonical_json(bound):
        raise ValueError
    revision, decision, verdicts = payload["policyRevision"], payload["decisionId"], payload["verdicts"]
    if (type(revision) is not int or not 0 <= revision < 2 ** 63
            or (revision == 0) != (decision is None)
            or not isinstance(verdicts, list) or len(verdicts) != len(bound["scopes"])
            or any(verdict not in ("ALLOW", "DENY", "UNKNOWN") for verdict in verdicts)
            or revision == 0 and "ALLOW" in verdicts):
        raise ValueError
    identifier = UUID(decision) if decision is not None else None
    if identifier is not None and str(identifier) != decision:
        raise ValueError
    return Decision(tuple(verdicts), identifier, revision)


def parse_decision(bound, status, payload, expires, *, now=None):
    if status == 200:
        try:
            return _checked_decision(bound, payload, expires, now if now is not None else datetime.now(UTC))
        except (ValueError, TypeError, AttributeError, RecursionError, OverflowError):
            pass
    return Decision(("UNKNOWN",) * len(bound["scopes"]))

async def receive_json(client, url, headers, body, expires, *, trace=None,
                       max_request=MAX_REQUEST, allow_error_status=False):
    if len(body) > max_request:
        raise ValueError("내부 요청이 허용 크기를 초과했습니다")
    remaining = (expires - datetime.now(UTC)).total_seconds()
    if remaining <= 0:
        raise TimeoutError
    async with asyncio.timeout(remaining), client.stream(
        "POST", url, headers=headers | {"Accept-Encoding": "identity", "Content-Type": "application/json"},
        content=body, timeout=httpx.Timeout(remaining, connect=min(remaining, 2)),
        extensions={"trace": trace} if trace else None,
    ) as response:
        if allow_error_status and response.status_code != 200:
            return response.status_code, None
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
    def __init__(self, http: httpx.AsyncClient, registration: RegistrationRevision, contracts: ContractRegistry,
                 *, pool=None):
        self.http = http
        self.registration = registration
        self.contracts = contracts
        self.pool = pool

    def endpoint(self, system_id) -> HostRegistration | None:
        system = self.registration.systems.get(system_id)
        return system.host if system else None

    def host(self, system_id) -> HostRegistration | None:
        system = self.contracts.get(system_id)
        return system.host if system else None

    def revision(self, system_id) -> str | None:
        system = self.registration.systems.get(system_id)
        return system.revision if system else None

    def workflow(self, system_id):
        system = self.contracts.get(system_id)
        return system.workflow if system else None

    def document_sources(self, system_id):
        system = self.contracts.get(system_id)
        return system.sources if system else ()

    def review_permission(self, system_id) -> str | None:
        system = self.contracts.get(system_id)
        return system.review_permission if system else None

    def execution_allowed(self, system_id, revision) -> bool:
        return self.revision(system_id) == revision and self.contracts.get(system_id) is not None

    async def decide(self, *, system_id, subject, job_id, purpose, boundary, attempt, expires,
                     pdg, permissions, scopes, delegation=None, assertion=None, input_digest=None):
        def warning(reason):
            LOGGER.warning("system=%s job=%s purpose=%s reason=%s scopes=%d",
                           system_id, job_id, purpose, reason, len(scopes))

        def unknown(reason):
            warning(reason)
            return Decision(("UNKNOWN",) * len(scopes))

        source = self.host(system_id) if purpose.uses_delegation else self.endpoint(system_id)
        if source is None:
            return unknown("SYSTEM_CLOSED")
        if self.pool is not None:
            async with self.pool.connection() as db:
                revoked = await (await db.execute("""
                    SELECT 1 FROM broker.runtime_revocation
                    WHERE (kind = 'system' AND value = %s) OR (kind = 'credential' AND value = %s)
                    LIMIT 1
                    """, (system_id, source.credential_ref))).fetchone()
            if revoked is not None:
                return unknown("SYSTEM_CLOSED")
        if (type(attempt) is not int or not 1 <= attempt < 2 ** 31 or not 1 <= len(scopes) <= MAX_DECISION_SCOPES
                or len(set(scopes)) != len(scopes)
                or purpose.uses_delegation != (delegation is not None)
                or purpose.uses_delegation == (assertion is not None)
                or purpose.sends != (isinstance(input_digest, str) and SHA256.fullmatch(input_digest) is not None)
                or not purpose.sends and input_digest is not None
                or not SHA256.fullmatch(pdg) or sha256("\n".join(sorted(permissions)).encode()).hexdigest() != pdg):
            return unknown("REQUEST_INVALID")
        now = datetime.now(UTC)
        if not now < expires <= now + MAX_WAIT:
            return unknown("DEADLINE")

        verdicts = [None] * len(scopes)
        remote = {}
        invalid = stale = False
        for index, scope in enumerate(scopes):
            if not _scope_valid(scope) or (
                    purpose == Purpose.QUERY_SEND and index == 0
                    and (scope.row_id is not None or scope.tool_id.startswith("document."))):
                invalid = True
                verdicts[index] = "DENY"
            elif not scope.required_permissions <= permissions:
                verdicts[index] = "DENY"
            elif purpose.uses_delegation and (
                    (tool := source.tools.get(scope.tool_id)) is None or tool.digest(scope.tool_id) != scope.contract_digest
                    or tool.required_permissions != scope.required_permissions):
                stale = True
                verdicts[index] = "UNKNOWN"
            else:
                remote.setdefault(canonical_json(scope.wire()), (scope, []))[1].append(index)
        if invalid:
            warning("REQUEST_INVALID")
        if stale:
            warning("CONTRACT_STALE")
        if purpose.sends and any(value is not None for value in verdicts):
            local = aggregate(value for value in verdicts if value is not None)
            return Decision((local,) * len(scopes))
        if not remote:
            return Decision(tuple(verdicts))

        outbound = [scope for scope, _ in remote.values()]
        try:
            body = decision_body(system_id=system_id, subject=subject, job_id=job_id, purpose=purpose,
                                 boundary=boundary, attempt=attempt, expires=expires, scopes=outbound,
                                 input_digest=input_digest, pdg=pdg, delegation=delegation, assertion=assertion)
            bound = read_json(body)
            del bound["delegationId"], bound["actorAssertion"]
            if len(body) > MAX_DECISION_REQUEST:
                warning("REQUEST_TOO_LARGE")
                decision = Decision(("UNKNOWN",) * len(outbound))
            else:
                status, payload = await receive_json(
                    self.http, source.access_url, request_headers(source, job_id, subject, delegation),
                    body, expires, max_request=MAX_DECISION_REQUEST, allow_error_status=True,
                )
                if status != 200:
                    warning("HOST_STATUS")
                    decision = Decision(("UNKNOWN",) * len(outbound))
                else:
                    decision = _checked_decision(bound, payload, expires, datetime.now(UTC))
        except (TimeoutError, httpx.TimeoutException):
            warning("DEADLINE")
            decision = Decision(("UNKNOWN",) * len(outbound))
        except httpx.HTTPError:
            warning("HOST_UNREACHABLE")
            decision = Decision(("UNKNOWN",) * len(outbound))
        except (ValueError, TypeError, AttributeError, RecursionError, OverflowError):
            warning("RESPONSE_INVALID")
            decision = Decision(("UNKNOWN",) * len(outbound))
        for (_, indices), verdict in zip(remote.values(), decision.verdicts, strict=True):
            for index in indices:
                verdicts[index] = verdict
        return Decision(tuple(verdicts), decision.decision_id, decision.policy_revision)

def _scope_valid(scope):
    if (not isinstance(scope.tool_id, str) or not TOOL_ID.fullmatch(scope.tool_id)
            or not isinstance(scope.contract_digest, str) or not SHA256.fullmatch(scope.contract_digest)):
        return False
    if not isinstance(scope.resource_id, str) or not 0 < len(scope.resource_id) <= 256:
        return False
    if scope.row_id is not None and (not isinstance(scope.row_id, str) or not 0 < len(scope.row_id) <= 256):
        return False
    if scope.field_id is not None and (
            scope.row_id is None or not isinstance(scope.field_id, str) or not TOOL_ID.fullmatch(scope.field_id)):
        return False
    return all(value is None or all(category(char) != "Cc" for char in value)
               for value in (scope.resource_id, scope.row_id))


async def approve_use(client, identity: ExecutionIdentity, purpose: Purpose, boundary: UUID, scopes: list[Scope],
                      *, expires: datetime, input_digest: str | None = None):
    unknown = Decision(("UNKNOWN",) * len(scopes)) if scopes else Decision()
    if not purpose.uses_delegation or not scopes:
        return unknown
    try:
        expires = identity.deadline_bound(expires, datetime.now(UTC) + MAX_WAIT)
    except (ValueError, OverflowError, OSError):
        return unknown
    return await client.decide(
        system_id=identity.system_id, subject=identity.subject, job_id=identity.job_id,
        purpose=purpose, boundary=boundary, attempt=identity.attempt, expires=expires, pdg=identity.permission_digest,
        permissions=identity.permissions, scopes=scopes, delegation=identity.delegation, input_digest=input_digest,
    )


async def _scope_batches(scopes, decide):
    results = {}
    chunk, size = [], 0
    for scope in dict.fromkeys(scopes):
        try:
            length = len(canonical_json(scope.wire())) + 1
        except (TypeError, ValueError, OverflowError, RecursionError):
            results[scope] = "DENY"
            continue
        if chunk and (len(chunk) == MAX_DECISION_SCOPES or size + length > MAX_DECISION_REQUEST - ENVELOPE_RESERVE):
            decision = await decide(chunk)
            results.update(zip(chunk, decision.verdicts, strict=True))
            chunk, size = [], 0
        chunk.append(scope)
        size += length
    if chunk:
        decision = await decide(chunk)
        results.update(zip(chunk, decision.verdicts, strict=True))
    return results


async def decide_scopes(client, *, identity: ExecutionIdentity, purpose, scopes, expires):
    if purpose.sends or not purpose.uses_delegation:
        raise ValueError("이 판정 목적은 실행 범위 묶음에 사용할 수 없습니다")
    return await _scope_batches(scopes, lambda chunk: approve_use(
        client, identity, purpose, uuid4(), chunk, expires=expires,
    ))


async def decide_groups(client, *, identity: ExecutionIdentity, purpose, groups: list[list[Scope]], expires):
    results = await decide_scopes(client, identity=identity, purpose=purpose,
                                  scopes=(scope for group in groups for scope in group), expires=expires)
    return [aggregate(results[scope] for scope in group) for group in groups]


async def _read_scopes(client, *, actor: Actor, job: dict, purpose, scopes):
    scopes = tuple(scopes)
    if (purpose.uses_delegation or actor.delegation is not None or not actor.assertion or time_ns() >= actor.expires_ns
            or (job["owner_system"], job["owner_subject"]) != (actor.system_id, actor.subject)):
        return dict.fromkeys(scopes, "UNKNOWN")
    expires = min(datetime.now(UTC) + timedelta(seconds=5),
                  datetime.fromtimestamp(actor.expires_ns // 1_000_000_000, UTC)
                  + timedelta(microseconds=(actor.expires_ns % 1_000_000_000) // 1000))
    return await _scope_batches(scopes, lambda chunk: client.decide(
        system_id=actor.system_id, subject=actor.subject, job_id=job["id"], purpose=purpose,
        boundary=uuid4(), attempt=max(job["attempt"], 1), expires=expires, pdg=actor.permission_digest,
        permissions=actor.permissions, scopes=chunk, assertion=actor.assertion,
    ))


async def read_groups(client, *, actor: Actor, job: dict, purpose, groups: list[list[Scope]]):
    results = await _read_scopes(client, actor=actor, job=job, purpose=purpose,
                                 scopes=(scope for group in groups for scope in group))
    return [aggregate(results[scope] for scope in group) for group in groups]


async def check_read_access(client, actor: Actor, job: dict, purpose: Purpose, *, require_all_sources=False):
    if (purpose.uses_delegation or actor.delegation is not None or not actor.assertion or time_ns() >= actor.expires_ns
            or (job["owner_system"], job["owner_subject"]) != (actor.system_id, actor.subject)):
        return False
    try:
        dependencies = job["result_dependencies"]
        if (not isinstance(dependencies, dict) or set(dependencies) - {"hostScopes", "documents", "sources"}
                or not isinstance(dependencies.get("hostScopes", []), list)
                or not isinstance(dependencies.get("documents", []), list)):
            return False
        scopes = [Scope.load(item) for item in dependencies.get("hostScopes", [])]
        grants = source_candidates(dependencies, actor.permissions, require_all=require_all_sources)
    except (ValueError, AttributeError, TypeError, OverflowError):
        return False
    if grants is None:
        return False
    verdicts = await _read_scopes(client, actor=actor, job=job, purpose=purpose,
                                  scopes=[*scopes, *(scope for group in grants for scope in group)])
    alternatives, source_verdict = select_source_scopes(grants, verdicts, require_all=require_all_sources)
    verdict = aggregate([source_verdict, *(verdicts[scope] for scope in scopes)])
    if verdict == "UNKNOWN":
        LOGGER.info("system=%s job=%s purpose=%s reason=read_access_unknown", actor.system_id, job["id"], purpose)
    if not scopes and not alternatives and verdict == "ALLOW":
        return bool(dependencies.get("sources")) and not dependencies.get("documents")
    return verdict == "ALLOW"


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


def source_candidates(dependencies, permissions, *, require_all=False):
    if not source_permissions_allowed(dependencies, permissions, require_all=require_all):
        return None
    groups = []
    for source in dependencies.get("sources", []):
        if "grants" not in source:
            continue
        grants = source["grants"]
        if not isinstance(grants, dict) or set(grants) != set(source["permissions"]):
            return None
        group = []
        for code in source["permissions"]:
            if code not in permissions:
                continue
            try:
                scope = Scope.load(grants[code])
            except (ValueError, TypeError):
                return None
            if scope.required_permissions != {code}:
                return None
            group.append(scope)
        groups.append(group)
    return groups


def select_source_scopes(groups, verdicts, *, require_all=False):
    if groups is None:
        return [], "DENY"
    selected = []
    failures = []
    for group in groups:
        allowed = [scope for scope in group if verdicts[scope] == "ALLOW"]
        if allowed and (not require_all or len(allowed) == len(group)):
            selected.extend(allowed if require_all else allowed[:1])
        else:
            failures.append(aggregate(verdicts[scope] for scope in group) if group else "DENY")
    return selected, aggregate(failures)


async def active_source_scopes(dependencies, permissions, decide, *, require_all=False):
    groups = source_candidates(dependencies, permissions, require_all=require_all)
    if groups is None:
        return [], "DENY"
    verdicts = await decide([scope for group in groups for scope in group])
    return select_source_scopes(groups, verdicts, require_all=require_all)
