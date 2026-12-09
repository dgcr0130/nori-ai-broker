import argparse
import asyncio
import hmac
import logging
import os
import re
import ssl
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from psycopg.types.json import Jsonb

from .db import DATABASE_ERRORS, database_ready, open_pool
from .json_codec import decode_base64url, read_json
from .knowledge.index import references_current
from .model_adapter import ApprovedModelCall, invoke_approved_model
from .model_contract import (
    RESPONSE_LIMIT, ModelInputError, ModelResponseError, StructuredResponseError, canonical, fingerprint, proof_time,
    read_bearer, verify_proof,
)
from .model_gateway import Approval, http_client, reconcile_call
from .runtime import call_allowed, effective_runtime, lock_gate, one, runtime
from .scheduler import current_time

LOGGER = logging.getLogger(__name__)
APPROVAL_LIMIT = 2048
CLOCK_SKEW = timedelta(seconds=5)
EGRESS_ROLE = "nori_broker_egress"


@dataclass(frozen=True)
class CredentialFiles:
    directory: Path

    def read(self, name: str) -> str:
        return read_bearer(self.directory / name)


@dataclass(frozen=True)
class Secrets(CredentialFiles):
    internal: str = field(repr=False)

    @classmethod
    def from_environment(cls):
        try:
            directory = Path(os.environ["NORI_BROKER_MODEL_SECRET_DIR"])
            internal = read_bearer(Path(os.environ["NORI_BROKER_EGRESS_TOKEN_FILE"]))
            return cls(directory, internal)
        except (KeyError, OSError, ValueError):
            raise ValueError("전용 모델 집행기의 자격 설정을 확인해 주세요") from None

def _environment_verify():
    path = os.getenv("NORI_BROKER_MODEL_CA_FILE")
    return ssl.create_default_context(cafile=path) if path else True


async def consume_dispatch(pool, approval: Approval, secrets: Secrets) -> dict | None:
    async with pool.connection() as db, db.transaction():
        current = await effective_runtime(db, await lock_gate(db))
        now = await current_time(db)
        row = await reconcile_call(db, approval.call_id, approval.attempt)
        if (
            row is None or row["state"] != "RESERVED" or row["deadline"] <= now
            or row["ownership"] != approval.ownership or row["generation"] != approval.generation
            or not hmac.compare_digest(row["digest"], approval.digest)
            or fingerprint(row["payload"]) != approval.digest
            or current is None or row["owner_system"] not in current.systems
            or row["endpoint"] not in current.endpoints or row["group_id"] not in current.groups
        ):
            return None
        group = await one(db, "SELECT generation, fencing FROM broker.model_group WHERE id = %s",
                          (row["group_id"],))
        if group["fencing"] or group["generation"] != approval.generation:
            return None
        if row["job_id"] is not None:
            job = await one(db, """
                SELECT 1 FROM broker.job WHERE id = %s AND status = 'RUNNING' AND ownership = %s
                  AND worker_id IS NOT NULL AND lease_until > %s AND expires_at > %s
                """, (row["job_id"], approval.ownership, now, now),
            )
            if job is None:
                return None
            if row["input"].get("classification") is True or row["input"].get("writing") is True:
                grant = await one(db, """
                    SELECT 1 FROM broker.workflow_model_approval
                    WHERE call_id = %s AND attempt = %s AND ownership = %s
                      AND input_digest = %s AND approved AND expires_at > %s
                    """, (approval.call_id, approval.attempt, approval.ownership, approval.digest, now))
                if grant is None:
                    return None
        elif row["owner_subject"] is not None or row["dispatch_until"] is None or row["dispatch_until"] <= now:
            return None
        if not await _rag_live(db, row):
            return None
        pinned = current if row["revision"] == current.revision else await runtime(db, row["revision"])
        profile = pinned.profiles[row["profile"]]
        try:
            path, body, _ = profile.prepare(row["input"])
        except ModelInputError:
            return None
        if (
            row["profile"] not in pinned.systems[row["owner_system"]].routes.get(row["role"], [])
            or profile.endpoint != row["endpoint"] or row["payload"] != {"path": path, "body": body}
        ):
            return None
        destination = current.endpoints[row["endpoint"]]
        try:
            token = secrets.read(f"{destination.credential}.{approval.generation}")
        except (OSError, ValueError):
            return None
        saved = await db.execute("""
            UPDATE broker.model_call SET state = 'CONSUMED', consumed_at = %s, dispatch_credential = %s
            WHERE call_id = %s AND attempt = %s AND state = 'RESERVED'
            """, (now, destination.credential, approval.call_id, approval.attempt),
        )
        if saved.rowcount != 1:
            return None
        return {
            **row, "authority": current.groups[row["group_id"]],
            "destination": destination, "model_profile": profile, "consumed_at": now,
            "dispatch_credential": destination.credential, "model_token": token,
        }


async def _rag_live(db, call):
    if call["role"] == "ingest_embedding":
        bound = await one(db, """
            SELECT i.status, i.base_generation, s.generation FROM broker.rag_ingest b
            JOIN broker.rag_index i ON i.id = b.index_id JOIN broker.rag_state s USING (system_id)
            WHERE b.call_id = %s
            """, (call["call_id"],))
        return bound is None or bound["status"] == "PENDING" and bound["base_generation"] == bound["generation"]
    is_query = call["stage"].startswith("rag.query/")
    if not is_query and call["input"].get("classification") is not True:
        return True
    binding = await one(db, "SELECT 1 FROM broker.rag_model_approval WHERE call_id = %s AND attempt = %s",
                        (call["call_id"], call["attempt"]))
    if binding is None:
        return not is_query
    approved = await one(db, """
        SELECT a.dependencies, s.generation, j.permission_codes
        FROM broker.rag_model_approval a JOIN broker.workflow_model_approval w USING (call_id, attempt)
        JOIN broker.job j ON j.id = %s JOIN broker.rag_state s ON s.system_id = j.owner_system
        WHERE a.call_id = %s AND a.attempt = %s AND a.generation = %s AND w.ownership = %s
          AND w.input_digest = %s AND w.approved AND w.decision_id IS NOT NULL AND w.expires_at > clock_timestamp()
        """, (call["job_id"], call["call_id"], call["attempt"], call["generation"], call["ownership"], call["digest"]))
    if not approved or approved["generation"] != approved["dependencies"]["policyGeneration"]:
        return False
    return await references_current(db, call["owner_system"], approved["dependencies"]["documents"],
                                    set(approved["permission_codes"]))


def _binding(call) -> dict:
    return {
        "group": call["group_id"], "generation": call["generation"],
        "sender": f"{call['group_id']}:{call['generation']}",
        "call_id": str(call["call_id"]), "attempt": call["attempt"],
        "ownership": call["ownership"], "digest": call["digest"],
        "deadline": call["deadline"].isoformat(),
    }


def _terminal(proof, public_key, call, now, fence=None):
    body = verify_proof(public_key, proof, {"kind": "terminal", "sealed": True, **_binding(call)})
    reported = proof_time(body.get("observed_at"))
    if reported > now + CLOCK_SKEW:
        raise ValueError("수신 증거의 시각이 미래입니다")
    if body.get("state") == "ended":
        try:
            received, ended = proof_time(body.get("received_at")), proof_time(body.get("ended_at"))
        except (ValueError, OverflowError):
            raise ValueError("실제 수신과 종료의 시각이 필요합니다") from None
        if (
            received < call["consumed_at"] - CLOCK_SKEW or not received <= ended <= reported
            or (fence is not None and received > fence["last_accept_at"])
        ):
            raise ValueError("수신·종료 증거 순서를 확인할 수 없습니다")
        return body
    if (
        body.get("state") != "not_started" or fence is None
        or reported < fence["effective_at"] or body.get("received_at") is not None
    ):
        raise ValueError("차단 이후의 미시작 증거가 필요합니다")
    return body


async def _read_limited(response, maximum=RESPONSE_LIMIT):
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=65536):
        body.extend(chunk)
        if len(body) > maximum:
            raise ModelResponseError("모델 응답 크기 한도를 넘었습니다")
    return bytes(body)


async def _send_model(pool, remote, call):
    generation = call["generation"]
    profile = call["model_profile"]
    payload = call["payload"]
    proof, result, error = None, None, "LLM_UNAVAILABLE"
    started = False
    receiver_status = None
    usage = None

    async def receive() -> bytes:
        nonlocal proof, receiver_status, started, usage
        # 승인된 경로와 본문만 집행하며 어댑터가 재호출해도 같은 승인을 다시 송신하지 않습니다.
        if started:
            raise ModelResponseError("이미 집행한 모델 송신 승인입니다")
        async with pool.connection() as db, db.transaction():
            await lock_gate(db)
            if not await _rag_live(db, call):
                raise ModelResponseError("문서 송신 승인 범위가 변경되었습니다")
        started = True
        headers = {
            "Authorization": f"Bearer {call['model_token']}", "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            "X-Nori-Group": call["group_id"], "X-Nori-Generation": str(generation),
            "X-Nori-Call": str(call["call_id"]), "X-Nori-Attempt": str(call["attempt"]),
            "X-Nori-Ownership": str(call["ownership"]), "X-Nori-Digest": call["digest"],
            "X-Nori-Deadline": call["deadline"].isoformat(),
        }
        remaining = (call["deadline"] - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise TimeoutError
        total = min(remaining, profile.timeout_seconds)
        async with asyncio.timeout(total):
            async with remote.stream(
                "POST", call["destination"].url + payload["path"], headers=headers,
                content=canonical(payload["body"]), timeout=httpx.Timeout(total, connect=min(total, 2.0)),
            ) as response:
                receiver_status = response.status_code
                signed = response.headers.get("X-Nori-Terminal")
                if signed and len(signed) <= 8192:
                    proof = read_json(decode_base64url(signed))
                if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                    raise ModelResponseError("모델 응답 상태 또는 인코딩을 확인해 주세요")
                raw = await _read_limited(response)
                body = proof.get("body") if isinstance(proof, dict) else None
                if not isinstance(body, dict) or body.get("response_sha256") != sha256(raw).hexdigest():
                    raise ValueError("응답 본문의 수신 증거가 필요합니다")
                if profile.embedding:
                    usage = read_json(raw).get("usage")
                return raw

    try:
        classification = call["input"].get("classification") is True
        result = await invoke_approved_model(profile, ApprovedModelCall(
            call_id=call["call_id"], receive=receive, classification=classification,
            writing=call["input"].get("writing") is True,
            items=tuple(payload["body"].get("input", ())),
            response_schema=payload["body"]["response_format"]["json_schema"]["schema"] if classification else None,
        ))
        error = None
    except StructuredResponseError as invalid:
        result, error = {"structured": invalid.structured}, "CONTRACT_INVALID"
        if invalid.diagnostic is not None:
            result = {"diagnostic": invalid.diagnostic}
    except (OSError, ValueError, httpx.HTTPError, TimeoutError, RecursionError) as failure:
        # 송신 승인 이후의 통신 장애는 종료의 증거가 될 수 없습니다.
        LOGGER.warning(
            "모델 수신기 응답 미확인 call_id=%s attempt=%s group=%s receiver_status=%s error_type=%s",
            call["call_id"], call["attempt"], call["group_id"], receiver_status, type(failure).__name__,
        )
        result = None

    async with pool.connection() as db, db.transaction():
        current = await effective_runtime(db, await lock_gate(db))
        now = await current_time(db)
        if not await call_allowed(db, current, call) or not await _rag_live(db, call):
            result, error = None, "LLM_UNAVAILABLE"
        group = await one(db, "SELECT fencing, generation FROM broker.model_group WHERE id = %s",
                          (call["group_id"],))
        try:
            if group["fencing"] or group["generation"] != generation:
                raise ValueError
            terminal = _terminal(proof, call["authority"].controller_key, call, now)
            if terminal["state"] != "ended":
                raise ValueError
        except (ValueError, OverflowError):
            await db.execute("""
                UPDATE broker.model_call SET state = 'UNCERTAIN', error = 'LLM_UNAVAILABLE'
                WHERE call_id = %s AND attempt = %s AND state = 'CONSUMED' AND released_at IS NULL
                """, (call["call_id"], call["attempt"]),
            )
        else:
            await db.execute("""
                UPDATE broker.model_call SET state = 'COMPLETED', receipt = %s, response = %s, error = %s,
                                             released_at = %s, rag_usage = %s
                WHERE call_id = %s AND attempt = %s AND state = 'CONSUMED' AND released_at IS NULL
                """, (Jsonb(proof), Jsonb(result) if result is not None else None, error, now,
                      Jsonb({"prompt_tokens": usage["prompt_tokens"]}) if profile.embedding and not error else None,
                      call["call_id"], call["attempt"]),
            )


async def record_fence(pool, group_id: str, generation: int, proof: dict) -> bool:
    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        now = await current_time(db)
        group = await one(db, "SELECT * FROM broker.model_group WHERE id = %s", (group_id,))
        if group is None or group["generation"] != generation or not group["fencing"]:
            return False
        try:
            body = verify_proof(group["authority"]["controller_key"], proof, {
                "kind": "fence", "group": group_id, "generation": generation,
                "sender": f"{group_id}:{generation}", "new_connections_blocked": True,
                "existing_connections_blocked": True, "queued_sends_blocked": True,
            })
            cut, last = proof_time(body.get("effective_at")), proof_time(body.get("last_accept_at"))
            if not last <= cut <= now + CLOCK_SKEW:
                raise ValueError
        except (ValueError, OverflowError):
            return False
        await db.execute("""
            INSERT INTO broker.model_fence (group_id, generation, last_accept_at, effective_at, proof)
            VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, (group_id, generation, last, cut, Jsonb(proof)),
        )
        saved = await one(db, """SELECT proof FROM broker.model_fence WHERE group_id = %s AND generation = %s""",
                          (group_id, generation))
        return saved["proof"] == proof


async def record_termination(pool, group_id: str, approval: Approval, proof: dict) -> bool:
    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        now = await current_time(db)
        call = await reconcile_call(db, approval.call_id, approval.attempt)
        generation = approval.generation
        if (
            call is None or call["state"] != "UNCERTAIN" or call["released_at"] is not None
            or call["group_id"] != group_id or Approval.from_row(call) != approval
        ):
            return False
        group = await one(db, "SELECT * FROM broker.model_group WHERE id = %s", (group_id,))
        fence = await one(
            db, "SELECT * FROM broker.model_fence WHERE group_id = %s AND generation = %s", (group_id, generation),
        )
        if fence is None or not group["fencing"] or group["generation"] != generation:
            return False
        try:
            terminal = _terminal(proof, group["authority"]["controller_key"], call, now, fence)
        except (ValueError, OverflowError):
            return False
        state = "NOT_SENT" if terminal["state"] == "not_started" else "COMPLETED"
        saved = await db.execute("""
            UPDATE broker.model_call SET state = %s, receipt = %s, released_at = %s
            WHERE call_id = %s AND attempt = %s AND state = 'UNCERTAIN' AND released_at IS NULL
            """, (state, Jsonb(proof), now, approval.call_id, approval.attempt),
        )
        return saved.rowcount == 1


async def _control(remote, secrets, authority, method, path, body=None):
    credential = secrets.read(authority["control_credential"])
    timeout = httpx.Timeout(5, connect=2)
    async with asyncio.timeout(5):
        async with remote.stream(
            method, authority["control_url"] + path, json=body,
            headers={"Authorization": f"Bearer {credential}"}, timeout=timeout,
        ) as response:
            response.raise_for_status()
            return read_json(await _read_limited(response, maximum=8192))


async def fence_pool(pool, remote, secrets, group_id: str) -> bool:
    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        now = await current_time(db)
        group = await one(db, "SELECT * FROM broker.model_group WHERE id = %s", (group_id,))
        if group is None:
            return False
        generation = group["generation"]
        if not group["fencing"] and not await one(db, """
            SELECT 1 FROM broker.model_call WHERE group_id = %s AND generation = %s
              AND state IN ('CONSUMED','UNCERTAIN') AND released_at IS NULL LIMIT 1
            """, (group_id, generation),
        ):
            return False
        await db.execute("UPDATE broker.model_group SET fencing = true WHERE id = %s", (group_id,))
        await db.execute("""
            UPDATE broker.model_call SET state = 'NOT_SENT', released_at = %s
            WHERE group_id = %s AND generation = %s AND state = 'RESERVED'
            """, (now, group_id, generation),
        )
        await db.execute("""
            UPDATE broker.model_call SET state = 'UNCERTAIN', error = 'WORKER_INTERRUPTED'
            WHERE group_id = %s AND generation = %s AND state = 'CONSUMED'
            """, (group_id, generation),
        )
        fence = await one(db, "SELECT proof FROM broker.model_fence WHERE group_id = %s AND generation = %s",
                          (group_id, generation))
    prefix = f"/nori-control/v1/groups/{group_id}"
    authority = group["authority"]
    try:
        if fence is None:
            proof = await _control(remote, secrets, authority, "POST", f"{prefix}/fence", {"generation": generation})
            if not await record_fence(pool, group_id, generation, proof):
                return False
        async with pool.connection() as db:
            calls = await (await db.execute("""
                SELECT * FROM broker.model_call
                WHERE group_id = %s AND generation = %s AND state = 'UNCERTAIN' AND released_at IS NULL
                """, (group_id, generation),
            )).fetchall()
        for call in calls:
            approval = Approval.from_row(call)
            try:
                proof = await _control(
                    remote, secrets, authority, "POST", f"{prefix}/calls/{approval.call_id}/{approval.attempt}",
                    _binding(call),
                )
                await record_termination(pool, group_id, approval, proof)
            except (OSError, ValueError, httpx.HTTPError, TimeoutError, RecursionError):
                continue
    except (OSError, ValueError, httpx.HTTPError, TimeoutError, RecursionError):
        return False

    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        # 독립 차단의 효력과 모든 보류 호출별 종료가 확인된 때에만 새 송신 세대를 엽니다.
        reopened = await db.execute("""
            UPDATE broker.model_group g SET generation = generation + 1, fencing = false
            WHERE g.id = %s AND g.generation = %s AND g.fencing
              AND EXISTS (SELECT 1 FROM broker.model_fence f WHERE f.group_id = g.id AND f.generation = g.generation)
              AND NOT EXISTS (SELECT 1 FROM broker.model_call c
                  WHERE c.group_id = g.id AND c.generation = g.generation AND c.released_at IS NULL)
            """, (group_id, generation),
        )
        return reopened.rowcount == 1


def _approval(raw) -> Approval:
    if not isinstance(raw, dict) or set(raw) != {"call_id", "attempt", "ownership", "generation", "digest"}:
        raise ValueError
    if any(type(raw[key]) is not int or not 0 < raw[key] < 2**63 for key in ("attempt", "ownership", "generation")):
        raise ValueError
    if not isinstance(raw["digest"], str) or not re.fullmatch("[a-f0-9]{64}", raw["digest"]):
        raise ValueError
    if not isinstance(raw["call_id"], str):
        raise ValueError
    return Approval(UUID(raw["call_id"]), raw["attempt"], raw["ownership"], raw["generation"], raw["digest"])


def create_app(*, conninfo=None, secrets=None, verify=None):
    secrets = Secrets.from_environment() if secrets is None else secrets
    verify = _environment_verify() if verify is None else verify

    @asynccontextmanager
    async def lifespan(app):
        async with open_pool(conninfo) as pool, http_client(verify) as remote:
            if not await database_ready(pool, EGRESS_ROLE):
                raise RuntimeError("모델 집행기 DB의 로그인과 마이그레이션 판본을 확인해 주세요")
            app.state.pool, app.state.remote = pool, remote
            yield

    app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    @app.get("/health/ready")
    async def readiness():
        return Response(status_code=204 if await database_ready(app.state.pool, EGRESS_ROLE) else 503)

    @app.post("/internal/model/v1/dispatch")
    async def send(request: Request):
        headers = request.headers.getlist("Authorization")
        if len(headers) != 1 or not hmac.compare_digest(
            headers[0].encode("utf-8"), f"Bearer {secrets.internal}".encode("utf-8"),
        ):
            return Response(status_code=403)
        raw = bytearray()
        async for piece in request.stream():
            raw.extend(piece)
            if len(raw) > APPROVAL_LIMIT:
                return Response(status_code=413)
        try:
            approval = _approval(read_json(raw))
        except (ValueError, RecursionError):
            return Response(status_code=400)
        try:
            call = await consume_dispatch(app.state.pool, approval, secrets)
            if call is None:
                return Response(status_code=409)
            await _send_model(app.state.pool, app.state.remote, call)
        except DATABASE_ERRORS:
            return Response(status_code=503)
        return Response(status_code=204)

    return app


def main():
    parser = argparse.ArgumentParser(description="전용 모델 송신 서비스")
    parser.add_argument("--fence", help="독립 수신 제어와 대사할 물리 그룹 ID")
    args = parser.parse_args()
    if args.fence is not None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", args.fence):
            raise SystemExit("물리 그룹 ID 형식을 확인해 주세요")

        async def fence():
            control_secrets = CredentialFiles(Path(os.environ["NORI_BROKER_MODEL_SECRET_DIR"]))
            async with open_pool() as pool, http_client(_environment_verify()) as remote:
                if not await database_ready(pool, EGRESS_ROLE):
                    return False
                return await fence_pool(pool, remote, control_secrets, args.fence)

        try:
            reconciled = asyncio.run(fence(), loop_factory=asyncio.SelectorEventLoop)
        except KeyError:
            raise SystemExit("독립 수신 제어 자격의 디렉터리를 확인해 주세요") from None
        if not reconciled:
            raise SystemExit("독립 차단 또는 원격 종료 대사가 아직 완료되지 않았습니다")
        return

    config = uvicorn.Config(
        create_app, factory=True, host="0.0.0.0", port=8001,
        access_log=False, proxy_headers=False, timeout_graceful_shutdown=10,
    )
    asyncio.run(uvicorn.Server(config).serve(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
