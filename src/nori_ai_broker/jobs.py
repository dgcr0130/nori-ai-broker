import hmac
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import Enum
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .auth import Actor
from .authorization import (
    AccessDecisionClient, ExecutionIdentity, Purpose, Scope, aggregate, check_read_access, decide_scopes,
    select_source_scopes, source_candidates,
)
from .host import CANONICAL_ROW, Protocol1Client, _credential_live, _instant
from .model_contract import fingerprint
from .knowledge.index import references_current
from .model_change import valid_proposal
from .registration import RegistrationRevision, SHA256
from .runtime import effective_runtime, lock_gate, one
from .scheduler import current_time, owned_job, promote_waiting, release_job_calls, reserve_job_slots
from .wire import AdmissionInput, ApiProblem, identifier, is_requirement_id, mask_text

START_LIMIT = timedelta(seconds=60)
JOB_LIFETIME = timedelta(seconds=180)
REVIEW_LIFETIME = timedelta(seconds=900)  # 코드 검토로 정해진 작업만 접수부터 이만큼입니다
TERMINAL_EVENTS = {
    "SUCCEEDED": "job.completed",
    "PARTIAL": "job.partial",
    "FAILED": "job.failed",
    "CANCELLED": "job.cancelled",
    "TIMED_OUT": "job.failed",
}


PERMISSION_UNAVAILABLE_TEXT = "권한 확인을 일시적으로 할 수 없어 답변하지 못했습니다. 잠시 후 다시 질문해 주세요."
PARTIAL_PERMISSION_TEXT = "권한 확인을 일시적으로 할 수 없는 자료를 제외하고 확인된 자료만 표시합니다."
DENIED_TEXT = "자료를 읽을 권한을 확인해 주세요."


class CommitResult(Enum):
    COMMITTED = "COMMITTED"
    DENIED = "DENIED"
    UNKNOWN = "UNKNOWN"
    STALE = "STALE"

    def __bool__(self):
        raise TypeError("결과 확정 상태는 CommitResult 멤버로 비교해야 합니다")


def access_failure(verdict):
    if verdict == "DENY":
        status, text = "DENIED", DENIED_TEXT
    else:
        status, text = "SOURCE_UNAVAILABLE", PERMISSION_UNAVAILABLE_TEXT
    return Outcome(job_status="FAILED", result_status=status, assistant_text=text,
                   payload={"answer": {"kind": "NO_EVIDENCE", "text": text, "citations": [], "sentences": []}})


def unavailable_outcome():
    text = "업무 시스템 연결을 확인할 수 없어 답변을 완료하지 못했습니다. 잠시 후 다시 질문해 주세요."
    return Outcome(job_status="FAILED", result_status="SOURCE_UNAVAILABLE", assistant_text=text,
                   payload={"answer": {"kind": "NO_EVIDENCE", "text": text, "citations": [], "sentences": []}})


def timestamp(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat().replace("+00:00", "Z")


def _accepted(job: UUID, conversation: UUID, message: UUID, position: int) -> dict:
    return {
        "jobId": str(job),
        "conversationId": str(conversation),
        "messageId": str(message),
        "queuePosition": position,
    }


def job_response(row: dict, job_id: UUID, *, allowed: bool = False) -> dict:
    response = {
        "jobId": str(job_id),
        "jobStatus": row["status"],
        "createdAt": timestamp(row["created_at"]),
        "terminalAt": timestamp(row["terminal_at"]),
    }
    if row["result_dependencies"] != {} and not allowed:
        response["resultAccess"] = "DENIED"
    else:
        response["result"] = row["result"]
    return response


def _confirm_masked(value: object) -> None:
    if isinstance(value, str) and mask_text(value) != value:
        raise ValueError("보호할 답변을 저장할 수 없습니다")
    if isinstance(value, dict):
        for item in value.values():
            _confirm_masked(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            _confirm_masked(item)


def _confirm_document_metadata(items, references, scopes=()):
    if not isinstance(items, list):
        _confirm_masked(items)
        return
    for item in items:
        if isinstance(item, dict) and item.get("sourceType") == "SYSTEM":
            _confirm_system_metadata(item, scopes)
            continue
        if not isinstance(item, dict) or item.get("sourceType") != "DOCUMENT":
            _confirm_masked(item)
            continue
        location = item.get("location")
        if (not isinstance(location, dict)
                or set(location) != {"bucket", "objectKey", "revision", "section", "lineFrom", "lineTo"}
                or not all(isinstance(location[key], str) and location[key] for key in
                           ("bucket", "objectKey", "revision", "section"))
                or not SHA256.fullmatch(location["revision"])
                or type(location["lineFrom"]) is not int or type(location["lineTo"]) is not int
                or not 1 <= location["lineFrom"] <= location["lineTo"]
                or not any(isinstance(ref, dict) and all(location[key] == ref.get(key)
                           for key in ("bucket", "objectKey", "revision")) for ref in references)):
            raise ValueError("문서 위치에 결속된 승인 판본을 확인할 수 없습니다")
        # 파일 지문은 전화번호 모양과 일치해도 원문 인용의 불변 식별자입니다.
        _confirm_masked({key: value for key, value in item.items() if key != "location"})
        _confirm_masked({key: value for key, value in location.items() if key != "revision"})


def _confirm_system_metadata(item, scopes):
    location = item.get("location")
    if not isinstance(location, dict):
        _confirm_masked(item)
        return
    row_key = "ref" if "ref" in location else "rowId"
    row = location.get(row_key)
    fields = location.get("fields") if "fields" in location else [location.get("field")]
    # 불변 해시는 표시 문자열과 달리 원천 행·필드 권한에 결속된 키입니다.
    bound = isinstance(fields, list) and any(scope.get("toolId") == location.get("toolId")
            and (row == "aggregate" or scope.get("rowId") == row and scope.get("fieldId") in fields) for scope in scopes)
    structured = set()
    if bound and isinstance(row, str) and CANONICAL_ROW.fullmatch(row):
        structured.add(row_key)
    if bound and "observedAt" in location:
        _instant(location["observedAt"])
        structured.add("observedAt")
    _confirm_masked({key: value for key, value in item.items() if key != "location"})
    _confirm_masked({key: value for key, value in location.items() if key not in structured})


def _confirm_requirement_ids(items):
    if not isinstance(items, list):
        _confirm_masked(items)
        return
    for item in items:
        if not isinstance(item, dict) or "id" not in item:
            _confirm_masked(item)
            continue
        value = item["id"]
        if not is_requirement_id(value):
            raise ValueError("결과에 결속된 요구 식별자를 확인할 수 없습니다")
        _confirm_masked({key: field for key, field in item.items() if key != "id"})


def _confirm_payload(payload, references, scopes):
    for key, value in payload.items():
        if key == "answer" and isinstance(value, dict):
            _confirm_document_metadata(value.get("citations"), references, scopes)
            _confirm_masked({name: item for name, item in value.items() if name != "citations"})
        elif key == "evidence":
            _confirm_document_metadata(value, references, scopes)
        elif key == "requirements":
            _confirm_requirement_ids(value)
        elif key == "proposal":
            if not valid_proposal(value):
                raise ValueError("변경안을 가리키는 칸을 확인할 수 없습니다")
        else:
            _confirm_masked(value)


@dataclass(frozen=True)
class Outcome:
    job_status: str
    result_status: str | None = None
    error_code: str | None = None
    payload: dict = field(default_factory=dict, repr=False)
    clarification: dict | None = field(default=None, repr=False)
    assistant_text: str | None = field(default=None, repr=False)
    source_dependencies: dict = field(default_factory=dict, repr=False)
    evidence: tuple = field(default_factory=tuple, repr=False)
    diagnostics: tuple = field(default_factory=tuple, repr=False)
    workflow_context: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        allowed_statuses = {
            "SUCCEEDED": {"SUCCESS", "EMPTY", "STALE", "CONFLICT", "OUT_OF_RETENTION", "UNSUPPORTED"},
            "PARTIAL": {"PARTIAL"},
            "FAILED": {"FAILED", "DENIED", "SOURCE_UNAVAILABLE"},
            "CANCELLED": {None},
            "TIMED_OUT": {"TIMEOUT"},
        }
        if self.result_status not in allowed_statuses.get(self.job_status, set()):
            raise ValueError("종결 상태 조합이 잘못되었습니다")
        errors = {
            "FAILED": {
                "QUEUE_TIMEOUT", "WORKER_INTERRUPTED", "LLM_UNAVAILABLE", "PLAN_INVALID",
                "INPUT_BUDGET_EXCEEDED", "RESOURCE_NOT_FOUND", "TIME_WINDOW_REQUIRED", "CONTRACT_INVALID",
            },
            "PARTIAL": {None, "LLM_UNAVAILABLE"},
        }
        if self.error_code not in errors.get(self.result_status, {None}):
            raise ValueError("종결 오류 조합이 잘못되었습니다")
        if self.job_status == "CANCELLED" and (
            self.payload or self.clarification is not None
            or self.assistant_text is not None or self.source_dependencies
        ):
            raise ValueError("취소 결과를 저장할 수 없습니다")
        scopes = self.source_dependencies.get("hostScopes", [])
        _confirm_payload(self.payload, self.source_dependencies.get("documents", []), scopes)
        _confirm_masked(self.clarification)
        _confirm_masked(self.assistant_text)
        _confirm_document_metadata(list(self.evidence), self.source_dependencies.get("documents", []), scopes)

    def response(self) -> dict | None:
        if self.result_status is None:
            return None
        return {
            "status": self.result_status,
            "errorCode": self.error_code,
            "payload": self.payload,
            "clarification": self.clarification,
        }


class JobStore:
    def __init__(self, pool: AsyncConnectionPool, *, phase_one_admission: bool = False,
                 access: AccessDecisionClient | None = None):
        self.pool = pool
        self.attach_access(access)
        self.phase_one_admission = phase_one_admission

    def attach_access(self, access: AccessDecisionClient | None):
        self.access = access
        self.hosts = Protocol1Client(self.pool, access) if access is not None else None

    async def admit_job(
        self, actor: Actor, request: AdmissionInput, registration: RegistrationRevision, request_id: UUID
    ) -> dict:
        if actor.delegation is None:
            raise ValueError("검증된 질문 위임이 필요합니다")
        system = registration.systems[actor.system_id]
        if not system.admission_enabled or not self.access.execution_allowed(actor.system_id, system.revision):
            raise ApiProblem(503, {"error": "INFERENCE_UNAVAILABLE"}, 60)

        async with self.pool.connection() as db, db.transaction():
            # 모든 인스턴스가 유효 운영 revision과 정원을 같은 트랜잭션 순서에서 읽습니다.
            active_revision = await lock_gate(db)
            if request.key_digest is not None:
                prior = await (await db.execute(
                    """
                    SELECT request_digest, job_id, conversation_id, message_id, queue_position
                    FROM broker.admission
                    WHERE owner_system = %s AND owner_subject = %s AND key_digest = %s
                    """,
                    (actor.system_id, actor.subject, request.key_digest),
                )).fetchone()
                if prior is not None:
                    if not hmac.compare_digest(prior["request_digest"], request.request_digest):
                        raise ApiProblem(409, {"error": "IDEMPOTENCY_KEY_CONFLICT"})
                    return _accepted(
                        prior["job_id"], prior["conversation_id"], prior["message_id"], prior["queue_position"]
                    )

            config = await effective_runtime(db, active_revision)
            if config is None:
                if not self.phase_one_admission:
                    raise ApiProblem(503, {"error": "INFERENCE_UNAVAILABLE"}, 60)
                counts = await (await db.execute(
                    """
                    SELECT count(*) AS total, count(*) FILTER (WHERE owner_system = %s) AS system
                    FROM broker.reservation WHERE released_at IS NULL AND slot = 'WAITING'
                    """,
                    (actor.system_id,),
                )).fetchone()
                if counts["total"] >= registration.queue_limit or counts["system"] >= system.queue_limit:
                    raise ApiProblem(503, {"error": "QUEUE_FULL"}, 60)
                position = counts["total"] + 1
            elif actor.system_id not in config.systems:
                raise ApiProblem(503, {"error": "INFERENCE_UNAVAILABLE"}, 60)

            conversation = identifier(request.conversation_id) if request.conversation_id is not None else None
            if conversation is not None:
                existing = await (await db.execute(
                    """
                    SELECT id FROM broker.conversation
                    WHERE id = %s AND owner_system = %s AND owner_subject = %s FOR UPDATE
                    """,
                    (conversation, actor.system_id, actor.subject),
                )).fetchone()
                if existing is None:
                    raise ApiProblem(404)
            now = await current_time(db)
            if config is not None:
                await promote_waiting(db, self, config, now)
            expires = now + JOB_LIFETIME
            if conversation is None:
                conversation = uuid4()
                await self._insert_conversation(db, actor, conversation, now)
            else:
                await db.execute(
                    "UPDATE broker.conversation SET updated_at = %s WHERE id = %s", (now, conversation)
                )

            job, message = uuid4(), uuid4()
            user_message = await (await db.execute(
                """
                INSERT INTO broker.message (id, conversation_id, role, content)
                VALUES (%s, %s, 'user', %s) RETURNING seq
                """, (message, conversation, request.masked_question),
            )).fetchone()
            stored = await (await db.execute(
                """
                INSERT INTO broker.job
                    (id, conversation_id, owner_system, owner_subject, request_message_id, path, request_fields,
                     revision, permission_digest, delegation, created_at, starts_by, expires_at, runtime_revision, admission_order, permission_codes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (job, conversation, actor.system_id, actor.subject, message, request.path, Jsonb(request.fields),
                 system.revision,
                 actor.permission_digest, actor.delegation, now, now + START_LIMIT, expires, active_revision, user_message['seq'],
                 Jsonb(sorted(actor.permissions))),
            )).fetchone()
            if config is not None:
                position = await reserve_job_slots(db, stored, request.masked_question, config, now,
                                                   self.access.workflow(actor.system_id) is not None)
            else:
                await db.execute(
                    "INSERT INTO broker.reservation (job_id, owner_system, reserved_at) VALUES (%s, %s, %s)",
                    (job, actor.system_id, now),
                )
            if request.key_digest is not None:
                await db.execute(
                    """
                    INSERT INTO broker.admission
                        (owner_system, owner_subject, key_digest, request_digest,
                         job_id, conversation_id, message_id, queue_position, accepted_at, expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (actor.system_id, actor.subject, request.key_digest, request.request_digest,
                     job, conversation, message, position, now, expires),
                )
            await append_event(db, job, "job.queued", {"queuePosition": position})
            await db.execute(
                """
                INSERT INTO broker.audit_event (event_type, request_id, owner_system, owner_subject, job_id)
                VALUES ('JOB_ACCEPTED', %s, %s, %s, %s)
                """,
                (request_id, actor.system_id, actor.subject, job),
            )
            return _accepted(job, conversation, message, position)

    async def read_job(self, actor: Actor, job_id: UUID) -> dict:
        return await self.public_result(actor, await self.owned_result(actor, job_id), Purpose.RESULT_READ)

    async def owned_result(self, actor: Actor, job_id: UUID) -> dict:
        async with self.pool.connection() as db:
            row = await (await db.execute(
                """
                SELECT id, owner_system, owner_subject, attempt, revision, status, created_at, terminal_at,
                       result, result_dependencies, conversation_id
                FROM broker.job WHERE id = %s AND owner_system = %s AND owner_subject = %s
                """,
                (job_id, actor.system_id, actor.subject),
            )).fetchone()
            if row is None:
                raise ApiProblem(404)
        return row

    async def public_result(self, actor: Actor, row: dict, purpose: Purpose) -> dict:
        return job_response(row, row["id"], allowed=await self.result_allowed(actor, row, purpose))

    async def result_allowed(self, actor: Actor, row: dict, purpose: Purpose, *, require_all_sources=False) -> bool:
        if row["result_dependencies"] == {}:
            return True
        allowed = False
        if self.access is not None and isinstance(row["result_dependencies"], dict) and row["result_dependencies"]:
            host = self.access.endpoint(actor.system_id)
            if host is not None:
                async with self.pool.connection() as db:
                    enabled = (await _credential_live(db, host) and await one(
                        db, "SELECT 1 FROM broker.runtime_revocation WHERE kind = 'system' AND value = %s",
                        (actor.system_id,),
                    ) is None)
                if enabled:
                    allowed = await check_read_access(self.access, actor, row, purpose, require_all_sources=require_all_sources)
                    if allowed and row["result_dependencies"].get("documents"):
                        async with self.pool.connection() as db, db.transaction():
                            await lock_gate(db)
                            allowed = await references_current(db, actor.system_id,
                                                               row["result_dependencies"]["documents"], actor.permissions)
        return allowed

    async def cancel_job(self, actor: Actor, job_id: UUID, request_id: UUID) -> None:
        async with self.pool.connection() as db, db.transaction():
            await lock_gate(db)
            job = await (await db.execute(
                """
                SELECT id, conversation_id, owner_system, owner_subject, status, attempt, expires_at
                FROM broker.job WHERE id = %s AND owner_system = %s AND owner_subject = %s FOR UPDATE
                """,
                (job_id, actor.system_id, actor.subject),
            )).fetchone()
            if job is None or job["status"] not in ("QUEUED", "RUNNING"):
                raise ApiProblem(404)
            now = (await (await db.execute("SELECT clock_timestamp() AS now")).fetchone())["now"]
            await self._finish(db, job, now, Outcome("CANCELLED"), request_id)

    async def commit_outcome(
        self, job_id: UUID, attempt: int, outcome: Outcome, *,
        worker_id: UUID | None = None, ownership: int | None = None,
    ) -> CommitResult:
        if attempt <= 0 or outcome.job_status in {"CANCELLED", "TIMED_OUT"}:
            raise ValueError("실행 시도와 결과 상태를 확인해 주세요")
        if outcome.source_dependencies:
            approved = await self._approve_result(job_id, attempt, worker_id, ownership, outcome.source_dependencies)
            if approved is not CommitResult.COMMITTED:
                return approved
        async with self.pool.connection() as db, db.transaction():
            await lock_gate(db)
            job = await one(db, "SELECT * FROM broker.job WHERE id = %s FOR UPDATE", (job_id,))
            if job is None or job["status"] != "RUNNING" or job["attempt"] != attempt:
                return CommitResult.STALE
            now = await current_time(db)
            if job["runtime_revision"] is not None and (
                worker_id is None or job["worker_id"] != worker_id or job["ownership"] != ownership
                or job["lease_until"] is None or job["lease_until"] <= now
            ):
                return CommitResult.STALE
            if now >= job["expires_at"]:
                await self._finish(db, job, now, Outcome("TIMED_OUT", "TIMEOUT"))
                return CommitResult.STALE
            if not await references_current(db, job["owner_system"], outcome.source_dependencies.get("documents", []),
                                            set(job["permission_codes"])):
                return CommitResult.DENIED
            await self._finish(db, job, now, outcome)
            return CommitResult.COMMITTED

    async def extend_review(self, job: dict) -> dict | None:
        """코드 검토의 기한으로 늘린 작업의 행입니다. 다시 불러도 같은 기한이고, 작업을 놓쳤으면 None입니다."""
        async with self.pool.connection() as db, db.transaction():
            await lock_gate(db)
            if await owned_job(db, job["id"], job["worker_id"], job["ownership"], await current_time(db)) is None:
                return None
            return await one(db, "UPDATE broker.job SET expires_at = created_at + %s WHERE id = %s RETURNING *", (REVIEW_LIFETIME, job["id"]))

    async def _approve_result(self, job_id, attempt, worker_id, ownership, dependencies):
        if self.access is None:
            return CommitResult.UNKNOWN
        if set(dependencies) - {"hostScopes", "documents", "sources"}:
            return CommitResult.DENIED
        try:
            if not isinstance(dependencies.get("hostScopes", []), list):
                return CommitResult.DENIED
            scopes = [Scope.load(item) for item in dependencies.get("hostScopes", [])]
        except (ValueError, TypeError):
            return CommitResult.DENIED
        async with self.pool.connection() as db, db.transaction():
            job = await owned_job(db, job_id, worker_id, ownership, await current_time(db))
        if job is None or job["attempt"] != attempt:
            return CommitResult.STALE
        identity = ExecutionIdentity.from_job(job)
        host = self.access.host(identity.system_id)
        if host is None or not await self.hosts._live(identity, host):
            return CommitResult.UNKNOWN
        grants = source_candidates(dependencies, identity.permissions)
        if grants is None:
            return CommitResult.DENIED
        verdicts = await decide_scopes(
            self.access, identity=identity, purpose=Purpose.RESULT_COMMIT, expires=identity.deadline,
            scopes=[*scopes, *(scope for group in grants for scope in group)],
        )
        alternatives, source_verdict = select_source_scopes(grants, verdicts)
        verdict = aggregate([source_verdict, *(verdicts[scope] for scope in scopes)])
        if verdict == "DENY":
            return CommitResult.DENIED
        if verdict == "UNKNOWN":
            return CommitResult.UNKNOWN
        if not scopes and not alternatives and (not dependencies.get("sources") or dependencies.get("documents")):
            return CommitResult.DENIED
        return CommitResult.COMMITTED

    def _contract_pending(self, job: dict) -> bool:
        system = job["owner_system"]
        return (self.access is not None and self.access.revision(system) == job["revision"]
                and not self.access.contracts.checked(system))

    async def _finish_cutover_job(self, db, job: dict, now: datetime) -> bool:
        # 신뢰 라벨은 원격 계약 검증 상태와 독립적으로 전환 기준이 됩니다.
        label = self.access.revision(job["owner_system"]) if self.access is not None else None
        if label is None or label == job["revision"]:
            return False
        locked = await one(db, """
            SELECT id, conversation_id, owner_system, owner_subject FROM broker.job
            WHERE id = %s AND revision <> %s AND status IN ('QUEUED','RUNNING') FOR UPDATE
            """, (job["id"], label))
        if locked is not None:
            await db.execute("""
                UPDATE broker.host_query SET state = 'REMOTE_UNKNOWN', ended_at = %s
                WHERE job_id = %s AND state = 'SENDING'
                """, (now, locked["id"]))
            await self._finish(db, locked, now, unavailable_outcome())
        return True

    async def expire_jobs(self, limit: int = 20) -> None:
        async with self.pool.connection() as db, db.transaction():
            await lock_gate(db)
            now = await current_time(db)
            if self.access is not None:
                labels = {key: system.revision for key, system in self.access.registration.systems.items()}
                stale = await (await db.execute("""
                    SELECT j.id, j.owner_system, j.revision FROM broker.job j
                    JOIN jsonb_each_text(%s) AS trusted(system_id, revision) ON trusted.system_id = j.owner_system
                    WHERE j.status IN ('QUEUED','RUNNING') AND j.revision <> trusted.revision
                    ORDER BY j.starts_by, j.id LIMIT %s FOR UPDATE OF j SKIP LOCKED
                    """, (Jsonb(labels), limit))).fetchall()
                for job in stale:
                    await self._finish_cutover_job(db, job, now)
            jobs = await (await db.execute(
                """
                SELECT id, conversation_id, owner_system, owner_subject, status, revision
                FROM broker.job
                WHERE (status = 'QUEUED' AND starts_by <= %s) OR (status = 'RUNNING' AND expires_at <= %s)
                ORDER BY starts_by, id LIMIT %s FOR UPDATE SKIP LOCKED
                """,
                (now, now, limit),
            )).fetchall()
            for job in jobs:
                if await self._finish_cutover_job(db, job, now):
                    continue
                outcome = (
                    Outcome("TIMED_OUT", "TIMEOUT") if job["status"] == "RUNNING"
                    else Outcome("FAILED", "FAILED", "QUEUE_TIMEOUT")
                )
                await self._finish(db, job, now, outcome)

    @staticmethod
    async def _finish(db, job: dict, now: datetime, outcome: Outcome, request_id: UUID | None = None) -> None:
        if outcome.job_status == "FAILED" and outcome.error_code == "LLM_UNAVAILABLE" and not outcome.payload:
            text = "답변 모델을 일시적으로 사용할 수 없어 답변하지 못했습니다. 잠시 후 다시 질문해 주세요."
            outcome = replace(
                outcome,
                payload={"answer": {"kind": "NO_EVIDENCE", "text": text, "citations": [], "sentences": []}},
                assistant_text=text,
            )
        result = outcome.response()
        answer = outcome.payload.get("answer")
        if answer:
            question = await one(db, """
                SELECT m.content, j.request_fields, j.runtime_revision FROM broker.job j
                JOIN broker.message m ON m.id = j.request_message_id WHERE j.id = %s
                """, (job["id"],))
            if question is not None:
                body = {"question": mask_text(question["content"]), "answer": answer,
                        "evidence": list(outcome.evidence), "dependencies": outcome.source_dependencies,
                        "context": question["request_fields"].get("context") or {}, "runtime": question["runtime_revision"],
                        "workflow": outcome.workflow_context}
                digest = fingerprint(body)
                saved = await db.execute("""
                    INSERT INTO broker.answer_snapshot
                        (job_id, owner_system, owner_subject, registration_revision, attempt, body, digest)
                    SELECT id, owner_system, owner_subject, revision, attempt, %s, %s
                    FROM broker.job WHERE id = %s ON CONFLICT DO NOTHING
                    """, (Jsonb(body), digest, job["id"]))
                if saved.rowcount != 1:
                    prior = await one(db, "SELECT digest FROM broker.answer_snapshot WHERE job_id = %s", (job["id"],))
                    if prior != {"digest": digest}:
                        raise ValueError("답변 스냅샷 무결성을 확인할 수 없습니다")
        if outcome.diagnostics:
            await db.execute("INSERT INTO broker.answer_diagnostic VALUES (%s, %s)",
                             (job["id"], Jsonb(outcome.diagnostics)))
        if outcome.job_status in {"CANCELLED", "TIMED_OUT"}:
            await db.execute("""
                UPDATE broker.host_query SET state = 'REMOTE_UNKNOWN', ended_at = %s
                WHERE job_id = %s AND state = 'SENDING'
                """, (now, job["id"]))
        await db.execute(
            """
            UPDATE broker.job SET status = %s, terminal_at = %s, result = %s, result_dependencies = %s,
                   worker_id = NULL, lease_until = NULL
            WHERE id = %s
            """,
            (outcome.job_status, now, Jsonb(result) if result is not None else None,
             Jsonb(outcome.source_dependencies), job["id"]),
        )
        await release_job_calls(db, job['id'], now)
        if outcome.assistant_text is not None:
            await db.execute(
                """
                INSERT INTO broker.message (id, conversation_id, role, content, response_job_id)
                VALUES (%s, %s, 'assistant', %s, %s)
                """,
                (uuid4(), job["conversation_id"], outcome.assistant_text, job["id"]),
            )
        released = await db.execute(
            "UPDATE broker.reservation SET released_at = %s WHERE job_id = %s AND released_at IS NULL",
            (now, job["id"]),
        )
        if released.rowcount != 1:
            raise RuntimeError("Job 정원 반환을 확인할 수 없습니다")
        await append_event(
            db, job["id"], TERMINAL_EVENTS[outcome.job_status],
            {"jobStatus": outcome.job_status, "status": outcome.result_status, "errorCode": outcome.error_code},
        )
        await db.execute(
            """
            INSERT INTO broker.audit_event
                (event_type, request_id, owner_system, owner_subject, job_id, reason)
            VALUES ('JOB_TERMINAL', %s, %s, %s, %s, %s)
            """,
            (request_id, job["owner_system"], job["owner_subject"], job["id"],
             outcome.error_code or outcome.job_status),
        )

    @staticmethod
    async def _insert_conversation(db, actor: Actor, conversation_id: UUID, now: datetime) -> dict:
        return await (await db.execute(
            """
            INSERT INTO broker.conversation (id, owner_system, owner_subject, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id, owner_system, owner_subject, created_at, updated_at, status
            """,
            (conversation_id, actor.system_id, actor.subject, now, now),
        )).fetchone()


async def append_event(db, job_id: UUID, event: str, payload: dict) -> int:
    # 같은 Job의 다음 이벤트가 커밋을 앞지르지 않도록 반드시 Job 행 잠금 뒤 ID를 발급합니다.
    row = await (await db.execute(
        "UPDATE broker.job SET event_seq = event_seq + 1 WHERE id = %s RETURNING event_seq",
        (job_id,),
    )).fetchone()
    saved = await (await db.execute(
        """
        INSERT INTO broker.job_event (job_id, seq, type, payload)
        VALUES (%s, %s, %s, %s) RETURNING id
        """,
        (job_id, row["event_seq"], event, Jsonb(payload)),
    )).fetchone()
    await db.execute("SELECT pg_notify('nori_broker_job_event', %s)", (str(job_id),))
    return saved["id"]
