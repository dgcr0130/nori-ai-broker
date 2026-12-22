import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import httpx
from psycopg.types.json import Jsonb

from .authorization import (
    AccessDecisionClient, ExecutionIdentity, Purpose, Scope, approve_use, decide_groups, permission_error, receive_json, request_headers, utc_text,
)
from .json_codec import canonical_json
from .runtime import effective_runtime, lock_gate, one
from .scheduler import current_time, owned_job
from .wire import ApiProblem, _time, mask_text

DATA_STATES = {"SUCCESS", "EMPTY", "PARTIAL", "STALE", "CONFLICT"}
OTHER_STATES = {"OUT_OF_RETENTION", "UNSUPPORTED"}
ENVELOPE = {"version", "systemId", "jobId", "toolId", "status", "observedAt", "data",
            "missingFields", "warnings", "retentionMeta", "errorCode"}
CANONICAL_ROW = re.compile(r"(?:[A-Za-z][A-Za-z0-9_-]{0,63}:){1,4}[0-9a-f]{64}")


@dataclass(frozen=True)
class QueryResult:
    status: str
    items: tuple[dict, ...] = ()
    dependencies: tuple[Scope, ...] = ()
    retention: dict | None = None
    remote_unknown: bool = False
    warnings: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()
    observed_at: str | None = None

    def stored(self):
        return {"status": self.status, "items": list(self.items),
                "scopes": [scope.stored() for scope in self.dependencies], "retention": self.retention,
                "warnings": list(self.warnings), "missingFields": list(self.missing_fields),
                "remoteUnknown": self.remote_unknown, "observedAt": self.observed_at}


class _Stopped(Exception):
    pass


class Protocol1Client:
    def __init__(self, pool, access: AccessDecisionClient):
        self.pool = pool
        self.access = access
        self.slots = {
            system_id: asyncio.BoundedSemaphore(system.host.max_concurrent)
            for system_id, system in access.registration.systems.items() if system.host is not None
        }

    async def query(self, identity: ExecutionIdentity, tool_id: str, arguments: dict,
                    targets: list[dict], boundary: UUID, *, timeout: float = 10,
                    dependency_scopes: tuple[Scope, ...] = (), document_dependencies=()) -> QueryResult:
        host = self.access.host(identity.system_id)
        contract = host.tools.get(tool_id) if host else None
        if not contract or not await self._live(identity, host):
            return QueryResult("SOURCE_UNAVAILABLE")
        try:
            resource = _validate_query(contract.input_schema, arguments, targets, identity.subject)
            deadline = identity.deadline_bound(datetime.now(UTC) + timedelta(seconds=timeout))
            body = canonical_json({
                "version": "1", "systemId": identity.system_id, "jobId": str(identity.job_id), "toolId": tool_id,
                "subject": identity.subject, "delegationId": identity.delegation, "permissionDigest": identity.permission_digest,
                "deadline": utc_text(deadline), "arguments": arguments, "targets": targets,
            })
        except (ValueError, TypeError, OSError, OverflowError, RecursionError):
            return QueryResult("SOURCE_UNAVAILABLE")
        slot = self.slots[identity.system_id]
        try:
            # 한꺼번에 보낸 조회가 정원보다 많으면 앞 조회가 끝날 때까지 기한 안에서 기다립니다.
            async with asyncio.timeout((deadline - datetime.now(UTC)).total_seconds()):
                await slot.acquire()
        except TimeoutError:
            return QueryResult("SOURCE_UNAVAILABLE")
        started = False
        try:
            digest = sha256(body).hexdigest()
            scope = Scope.for_resource(tool_id, resource, contract)
            grant = await approve_use(
                self.access, identity, Purpose.QUERY_SEND, boundary, list(dict.fromkeys((scope, *dependency_scopes))),
                expires=deadline, input_digest=digest,
            )
            if grant.verdict != "ALLOW":
                return QueryResult(permission_error(grant.verdict))

            async def trace(event, _):
                nonlocal started
                if event != "http11.send_request_headers.started":
                    return
                if started or not await self._start(identity, host, tool_id, boundary, digest, deadline,
                                                    grant.decision_id, document_dependencies):
                    raise _Stopped
                started = True

            response = await self._exchange(identity, host, body, deadline, grant.decision_id, trace)
        except (_Stopped, httpx.HTTPError, TimeoutError, ValueError, TypeError, RecursionError):
            if started:
                await self._record(boundary, "REMOTE_UNKNOWN")
            return QueryResult("SOURCE_UNAVAILABLE", remote_unknown=started)
        except asyncio.CancelledError:
            if started:
                await self._record(boundary, "REMOTE_UNKNOWN")
            raise
        finally:
            slot.release()

        if not started:
            return QueryResult("SOURCE_UNAVAILABLE")
        if not await self._live(identity, host):
            await self._record(boundary, "DISCARDED")
            return QueryResult("SOURCE_UNAVAILABLE")
        try:
            decoded = _response(response, identity, tool_id, contract, resource, deadline)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            await self._record(boundary, "DISCARDED")
            return QueryResult("SOURCE_UNAVAILABLE")
        result = await self._filter_fields(identity, deadline, scope, decoded)
        if not await self._live(identity, host) or datetime.now(UTC) >= deadline:
            await self._record(boundary, "DISCARDED")
            return QueryResult("SOURCE_UNAVAILABLE")
        if document_dependencies:
            from .knowledge.index import references_current

            async with self.pool.connection() as db:
                allowed = await references_current(db, identity.system_id, document_dependencies, identity.permissions)
            if not allowed:
                await self._record(boundary, "DISCARDED")
                return QueryResult("DENIED")
        await self._record(boundary, "COMPLETED", result)
        return result

    async def _exchange(self, identity, host, body, expires, decision_id, trace):
        headers = request_headers(host, identity.job_id, identity.subject, identity.delegation)
        headers["X-Nori-AI-Approval"] = str(decision_id)
        task = asyncio.create_task(receive_json(self.access.http, host.query_url, headers, body, expires, trace=trace))
        try:
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=0.05)
                if not done and not await self._live(identity, host):
                    raise _Stopped
            return task.result()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _start(self, identity, host, tool, boundary, digest, deadline, decision_id, document_dependencies=()):
        from .jobs import append_event
        from .knowledge.index import references_current

        async with self.pool.connection() as db, db.transaction():
            config = await effective_runtime(db, await lock_gate(db))
            now = await current_time(db)
            job = await owned_job(db, identity.job_id, identity.worker_id, identity.ownership, now)
            if (job is None or ExecutionIdentity.from_job(job) != identity or now >= deadline
                    or config is None or identity.system_id not in config.systems
                    or self.access.revision(identity.system_id) != identity.revision or not await _credential_live(db, host)
                    or not await references_current(db, identity.system_id, document_dependencies, identity.permissions)):
                return False
            saved = await db.execute("""
                INSERT INTO broker.host_query (boundary_id, job_id, attempt, ownership, tool_id, input_digest, deadline,
                                               approval_id, state)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'SENDING') ON CONFLICT DO NOTHING
                """, (boundary, identity.job_id, identity.attempt, identity.ownership, tool, digest, deadline, decision_id))
            if saved.rowcount == 1:
                await append_event(db, identity.job_id, "tool.started", {"toolId": tool})
            return saved.rowcount == 1

    async def _live(self, identity, host):
        if (datetime.now(UTC) >= identity.deadline
                or not self.access.execution_allowed(identity.system_id, identity.revision)):
            return False
        async with self.pool.connection() as db:
            row = await one(db, """
                SELECT j.* FROM broker.job j
                JOIN broker.admission_gate g ON g.id
                JOIN broker.runtime_revision r ON r.revision = g.runtime_revision
                WHERE j.id = %s AND j.status = 'RUNNING' AND j.lease_until > clock_timestamp()
                  AND j.expires_at > clock_timestamp() AND r.config->'systems' ? j.owner_system
                  AND NOT EXISTS (SELECT 1 FROM broker.runtime_revocation q
                      WHERE q.kind = 'system' AND q.value = j.owner_system)
                """, (identity.job_id,))
            return row is not None and ExecutionIdentity.from_job(row) == identity and await _credential_live(db, host)

    async def _record(self, boundary, state, result=None):
        from .jobs import append_event

        async with self.pool.connection() as db, db.transaction():
            await lock_gate(db)
            row = await one(db, """
                UPDATE broker.host_query SET state = %s, ended_at = clock_timestamp(), result = %s
                WHERE boundary_id = %s AND state = 'SENDING' RETURNING job_id, tool_id
                """, (state, Jsonb(result.stored()) if result else None, boundary))
            if row and result:
                status = "SOURCE_UNAVAILABLE" if result.status == "PERMISSION_UNAVAILABLE" else result.status
                await append_event(db, row["job_id"], "tool.completed", {"toolId": row["tool_id"], "status": status})

    async def _filter_fields(self, identity, deadline, resource, result):
        if result.status not in DATA_STATES | OTHER_STATES:
            return result
        current, *verdicts = await decide_groups(
            self.access, identity=identity, purpose=Purpose.QUERY_RESULT,
            groups=[[resource], *([scope] for scope in result.dependencies)], expires=deadline,
        )
        if current != "ALLOW":
            return QueryResult(permission_error(current))
        if not result.dependencies:
            return QueryResult(result.status, dependencies=(resource,), retention=result.retention,
                               warnings=result.warnings, missing_fields=result.missing_fields, observed_at=result.observed_at)
        allowed = {scope for scope, verdict in zip(result.dependencies, verdicts, strict=True) if verdict == "ALLOW"}
        if len(allowed) == len(result.dependencies):
            return result
        items = []
        for item in result.items:
            projection = {}
            for scope in result.dependencies:
                if scope in allowed and scope.row_id == item["ref"]:
                    _put(projection, scope.field_id, _get(item["values"], scope.field_id))
            if projection:
                items.append({"ref": item["ref"], "values": projection})
        return QueryResult("PARTIAL" if items else permission_error("DENY" if "DENY" in verdicts else "UNKNOWN"), tuple(items),
                           tuple(scope for scope in result.dependencies if scope in allowed), result.retention,
                           warnings=result.warnings + (("PERMISSION_UNAVAILABLE",) if items and "UNKNOWN" in verdicts else ()),
                           missing_fields=result.missing_fields, observed_at=result.observed_at)


async def _credential_live(db, host):
    return await one(db, "SELECT 1 FROM broker.runtime_revocation WHERE kind = 'credential' AND value = %s",
                     (host.credential_ref,)) is None


def _validate_query(schema, arguments, targets, subject=None):
    if schema == "self.v1" and isinstance(subject, str) and arguments == {} and targets == []:
        return f"actor:{subject}"
    fields = _fields(schema)
    if not isinstance(arguments, dict) or arguments.keys() != fields.keys() or not _typed(arguments, fields):
        raise ValueError
    resource = arguments[next(iter(fields))]
    if not isinstance(resource, str) or not resource.strip() or len(resource) > 256 or len(targets) > 16:
        raise ValueError
    if any(not isinstance(item, dict) or item.keys() != {"type", "ref"} or not isinstance(item["type"], str)
           or not item["type"] or len(item["type"]) > 256 or item["ref"] != resource for item in targets):
        raise ValueError
    return resource


def _response(response, identity, tool_id, contract, resource, deadline):
    status, envelope = response
    if not isinstance(envelope, dict) or envelope.keys() != ENVELOPE:
        raise ValueError
    if (envelope["version"], envelope["systemId"], envelope["jobId"], envelope["toolId"]) != (
        "1", identity.system_id, str(identity.job_id), tool_id,
    ):
        raise ValueError
    observed_at = _instant(envelope["observedAt"])
    if not observed_at < _instant(utc_text(deadline)) or observed_at > _instant(utc_text(datetime.now(UTC) + timedelta(seconds=1))):
        raise ValueError
    outcome = envelope["status"]
    if status != 200:
        allowed = {400: "FAILED", 401: "DENIED", 403: "DENIED", 404: "FAILED", 409: "DENIED",
                   429: "SOURCE_UNAVAILABLE", 503: "SOURCE_UNAVAILABLE", 504: "TIMEOUT"}
        if (allowed.get(status) != outcome or envelope["data"] is not None
                or not isinstance(envelope["errorCode"], str)):
            raise ValueError
        if status == 429 and envelope["errorCode"] != "SOURCE_BUSY":
            raise ValueError
        return QueryResult(outcome if outcome in {"DENIED", "TIMEOUT"} else "SOURCE_UNAVAILABLE")
    if outcome not in DATA_STATES | OTHER_STATES or envelope["errorCode"] is not None:
        raise ValueError
    missing, warnings, retention = envelope["missingFields"], envelope["warnings"], envelope["retentionMeta"]
    if not isinstance(missing, list) or len(missing) > 100 or any(not isinstance(field, str) or not field or len(field) > 128 for field in missing):
        raise ValueError
    if warnings not in ([], ["RETENTION_UNVERIFIED"]) or not isinstance(retention, dict) or retention.keys() != {"missingRanges", "unverifiedRanges"}:
        raise ValueError
    for ranges in retention.values():
        if not isinstance(ranges, list) or len(ranges) > 100:
            raise ValueError
        for bounds in ranges:
            if not isinstance(bounds, dict) or bounds.keys() != {"from", "to"} or _instant(bounds["from"]) >= _instant(bounds["to"]):
                raise ValueError

    data = envelope["data"]
    if outcome in OTHER_STATES:
        if data is not None:
            raise ValueError
        return QueryResult(outcome, retention=retention, warnings=tuple(warnings), missing_fields=tuple(missing),
                           observed_at=envelope["observedAt"])
    if not isinstance(data, dict) or data.keys() != {"items"} or not isinstance(data["items"], list) or len(data["items"]) > 100:
        raise ValueError
    if outcome == "SUCCESS" and (not data["items"] or missing or any(retention.values())):
        raise ValueError
    if outcome == "EMPTY" and data["items"]:
        raise ValueError
    schema = _fields(contract.output_schema)
    items = []
    scopes = []
    seen = set()
    fields_omitted = 0
    for item in data["items"]:
        if not isinstance(item, dict) or item.keys() != {"ref", "text", "values"}:
            raise ValueError
        ref = item["ref"]
        if not isinstance(ref, str) or not 0 < len(ref) <= 256 or ref in seen:
            raise ValueError
        if not isinstance(item["text"], str) or not 0 < len(item["text"]) <= 4000:
            raise ValueError
        fields = _flatten(item["values"])
        if not fields or not fields.keys() <= schema.keys():
            raise ValueError
        absent = {name for name in fields if outcome == "PARTIAL" and (name in missing or name.rsplit(".", 1)[-1] in missing)}
        fields_omitted += len(absent)
        fields = {name: value for name, value in fields.items() if name not in absent}
        if not _typed(fields, schema):
            raise ValueError
        projected = {}
        if mask_text(ref) != ref and not CANONICAL_ROW.fullmatch(ref):
            continue
        for name, value in fields.items():
            if (isinstance(value, str) and schema[name] != "instant" and mask_text(value) != value
                    or isinstance(value, list) and any(mask_text(part) != part for part in value)):
                continue
            _put(projected, name, value)
            scopes.append(Scope.for_resource(tool_id, resource, contract, ref, name))
        # 설명 문자열에는 필드 밖의 자료가 들어갈 수 있으므로 소비자에는 검증한 구조만 넘깁니다.
        if projected:
            items.append({"ref": ref, "values": projected})
        seen.add(ref)
    if sum(len(_flatten(item["values"])) for item in items) + fields_omitted != sum(
            len(_flatten(item["values"])) for item in data["items"]):
        outcome = "PARTIAL" if items else "DENIED"
    return QueryResult(outcome, tuple(items), tuple(scopes), retention,
                       warnings=tuple(warnings), missing_fields=tuple(missing), observed_at=envelope["observedAt"])


def _fields(schema):
    fields = dict(field.split(":", 1) for field in schema.split(","))
    if any(kind not in {"string", "strings", "integer", "boolean", "instant"} for kind in fields.values()):
        raise ValueError
    return fields


def _typed(values, schema):
    for field, value in values.items():
        kind = schema.get(field)
        if kind == "instant":
            _instant(value)
        elif kind == "strings":
            if not isinstance(value, list) or len(value) > 100 or any(type(part) is not str or len(part) > 256 for part in value):
                return False
        elif type(value) is not {"string": str, "integer": int, "boolean": bool}.get(kind):
            return False
    return True


def _instant(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z", value):
        raise ValueError
    try:
        return _time(value, UTC)
    except ApiProblem as invalid:
        raise ValueError("업무 응답의 UTC 시각을 확인해 주세요") from invalid


def _flatten(values, parent=""):
    if not isinstance(values, dict) or not values:
        raise ValueError
    result = {}
    for key, value in values.items():
        if "." in key or not key:
            raise ValueError
        name = parent + key
        if isinstance(value, dict):
            result.update(_flatten(value, name + "."))
        else:
            result[name] = value
    return result


def _get(values, field):
    for part in field.split("."):
        values = values[part]
    return values


def _put(values, field, value):
    parts = field.split(".")
    for part in parts[:-1]:
        values = values.setdefault(part, {})
    values[parts[-1]] = value
