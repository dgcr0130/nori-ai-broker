import argparse
import asyncio
import hmac
import json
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
from .scheduler import PRECEDENT_QUERY_STAGE, current_time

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
            if (row["input"].get("classification") is True or row["input"].get("writing") is True
                    or row["stage"] == PRECEDENT_QUERY_STAGE):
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
        if not received <= ended <= reported or (fence is not None and received > fence["last_accept_at"]):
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
        # 분류와 확인, 변경 요청 읽기, 코드 검토의 응답 스키마는 답 쓰기의 것과 다릅니다.
        own_schema = (classification or call["input"].get("check") is True or call["input"].get("proposal") is True
                      or call["input"].get("review") is not None)
        result = await invoke_approved_model(profile, ApprovedModelCall(
            call_id=call["call_id"], receive=receive, classification=classification,
            writing=call["input"].get("writing") is True,
            items=tuple(payload["body"].get("input", ())),
            response_schema=payload["body"]["response_format"]["json_schema"]["schema"] if own_schema else None,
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
        row = await one(db, """
            SELECT state, released_at FROM broker.model_call WHERE call_id = %s AND attempt = %s FOR UPDATE
            """, (call["call_id"], call["attempt"]),
        )
        if row["state"] == "UNCERTAIN":
            # Job 종결로 보류된 호출은 수신기가 받은 호출의 종료 증거만으로 세대 차단 없이 한 번 반환합니다.
            fence = await one(db, "SELECT * FROM broker.model_fence WHERE group_id = %s AND generation = %s",
                              (call["group_id"], generation))
            try:
                terminal = _terminal(proof, call["authority"].controller_key, call, now, fence)
            except (ValueError, OverflowError):
                return
            if row["released_at"] is None and terminal["state"] == "ended":
                await db.execute("""
                    UPDATE broker.model_call SET state = 'COMPLETED', receipt = %s, response = NULL,
                        error = coalesce(error, 'LLM_UNAVAILABLE'), released_at = %s
                    WHERE call_id = %s AND attempt = %s AND state = 'UNCERTAIN' AND released_at IS NULL
                    """, (Jsonb(proof), now, call["call_id"], call["attempt"]),
                )
            return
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


async def record_termination(pool, group_id: str, approval: Approval, proof: dict) -> str:
    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        now = await current_time(db)
        call = await reconcile_call(db, approval.call_id, approval.attempt)
        generation = approval.generation
        if call is None or call["group_id"] != group_id or Approval.from_row(call) != approval:
            return "PROOF_INVALID"
        if call["released_at"] is not None:
            return "ALREADY_RELEASED"
        if call["state"] != "UNCERTAIN":
            return "PROOF_INVALID"
        group = await one(db, "SELECT * FROM broker.model_group WHERE id = %s", (group_id,))
        fence = await one(
            db, "SELECT * FROM broker.model_fence WHERE group_id = %s AND generation = %s", (group_id, generation),
        )
        controller_key = group["authority"]["controller_key"]
        try:
            claimed = verify_proof(controller_key, proof, {"kind": "terminal", "sealed": True, **_binding(call)})
        except ValueError:
            return "PROOF_INVALID"
        # 수신하지 않은 호출의 미시작은 그 세대의 독립 차단이 기록된 경우에만 입증됩니다.
        if claimed.get("state") == "not_started" and (
            fence is None or not group["fencing"] or group["generation"] != generation
        ):
            return "FENCE_UNRECORDED"
        try:
            terminal = _terminal(proof, controller_key, call, now, fence)
        except (ValueError, OverflowError):
            return "PROOF_INVALID"
        state = "NOT_SENT" if terminal["state"] == "not_started" else "COMPLETED"
        saved = await db.execute("""
            UPDATE broker.model_call SET state = %s, receipt = %s, released_at = %s,
                error = coalesce(error, 'LLM_UNAVAILABLE')
            WHERE call_id = %s AND attempt = %s AND state = 'UNCERTAIN' AND released_at IS NULL
            """, (state, Jsonb(proof), now, approval.call_id, approval.attempt),
        )
        return "RELEASED" if saved.rowcount == 1 else "ALREADY_RELEASED"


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


async def reconcile_received(pool, remote, secrets, group_id: str) -> dict:
    async with pool.connection() as db:
        group = await one(db, "SELECT authority FROM broker.model_group WHERE id = %s", (group_id,))
        if group is None:
            raise LookupError("대사할 물리 그룹이 등록되어 있지 않습니다")
        calls = await (await db.execute("""
            SELECT * FROM broker.model_call
            WHERE group_id = %s AND state = 'UNCERTAIN' AND released_at IS NULL ORDER BY consumed_at
            """, (group_id,),
        )).fetchall()
    released, outcomes = 0, {}
    for call in calls:
        approval = Approval.from_row(call)
        key = approval.call_id, approval.attempt
        try:
            proof = await _control(
                remote, secrets, group["authority"], "POST",
                f"/nori-control/v1/groups/{group_id}/calls/{approval.call_id}/{approval.attempt}", _binding(call),
            )
        except httpx.HTTPStatusError as failure:
            status = failure.response.status_code
            outcomes[key] = {409: ("pending", None), 404: ("unknown", None)}.get(status, ("error", str(status)))
            continue
        except (OSError, ValueError, httpx.HTTPError, TimeoutError, RecursionError) as failure:
            outcomes[key] = "error", type(failure).__name__
            continue
        recorded = await record_termination(pool, group_id, approval, proof)
        if recorded == "RELEASED":
            released += 1
        elif recorded == "PROOF_INVALID":
            outcomes[key] = "rejected", "PROOF_INVALID"
        elif recorded == "FENCE_UNRECORDED":
            outcomes[key] = "fence_unrecorded", None

    return await _reconcile_summary(pool, group_id, outcomes, released)


async def _reconcile_summary(pool, group_id, outcomes, released):
    async with pool.connection() as db:
        now = await current_time(db)
        state = await one(db, "SELECT generation, fencing FROM broker.model_group WHERE id = %s", (group_id,))
        remaining = await (await db.execute("""
            SELECT call_id, attempt, generation, owner_system, consumed_at FROM broker.model_call
            WHERE group_id = %s AND state = 'UNCERTAIN' AND released_at IS NULL ORDER BY consumed_at
            """, (group_id,),
        )).fetchall()
        # 집행기 역할은 reservation을 읽을 수 없어 모델 정원을 기다리는 호출을 model_call에서 셉니다.
        waiting = await (await db.execute("""
            SELECT owner_system, count(*) AS calls FROM broker.model_call
            WHERE state = 'PENDING' AND deadline > %s GROUP BY owner_system
            """, (now,),
        )).fetchall()
    held = []
    for call in remaining:
        key = call["call_id"], call["attempt"]
        if key not in outcomes:
            continue
        receiver, reason = outcomes[key]
        entry = {
            "callId": str(call["call_id"]), "attempt": call["attempt"], "generation": call["generation"],
            "system": call["owner_system"], "ageSeconds": int((now - call["consumed_at"]).total_seconds()),
            "receiver": receiver,
        }
        if reason is not None:
            entry["reason"] = reason
        held.append(entry)
    return {
        "group": group_id, "generation": state["generation"], "fencing": state["fencing"],
        "released": released, "held": held,
        "pendingCallsBySystem": {entry["system"]: 0 for entry in held} | {
            row["owner_system"]: row["calls"] for row in waiting
        },
    }


async def _fence_state(pool, group_id: str) -> tuple[int, bool] | None:
    async with pool.connection() as db:
        state = await one(db, "SELECT generation, fencing FROM broker.model_group WHERE id = %s", (group_id,))
    return (state["generation"], state["fencing"]) if state is not None else None


async def fence_pool(pool, remote, secrets, group_id: str, expected: tuple[int, bool], *, automatic=False) -> str:
    observed = await _fence_state(pool, group_id)
    if observed is None:
        return "INCOMPLETE"
    if observed != expected:
        return "NOTHING_TO_DO"
    try:
        await reconcile_received(pool, remote, secrets, group_id)
    except LookupError:
        return "INCOMPLETE"
    async with pool.connection() as db, db.transaction():
        await lock_gate(db)
        now = await current_time(db)
        group = await one(db, "SELECT * FROM broker.model_group WHERE id = %s", (group_id,))
        if group is None:
            return "INCOMPLETE"
        generation = group["generation"]
        # 대사 중 수동 실행이 새 세대를 열었으면 새 세대의 호출을 건드리지 않습니다.
        if (generation, group["fencing"]) != expected:
            return "NOTHING_TO_DO"
        held_states = ["UNCERTAIN"] if automatic else ["CONSUMED", "UNCERTAIN"]
        if not group["fencing"] and not await one(db, """
            SELECT 1 FROM broker.model_call WHERE group_id = %s AND generation = %s
              AND state = ANY(%s) AND released_at IS NULL LIMIT 1
            """, (group_id, generation, held_states),
        ):
            return "NOTHING_TO_DO"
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
                return "INCOMPLETE"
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
        return "INCOMPLETE"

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
        return "COMPLETED" if reopened.rowcount == 1 else "INCOMPLETE"


async def _auto_fence_status(pool, summary, unknown_after, sender_keys):
    held = summary["held"]
    resuming = summary["fencing"] or any(entry["receiver"] == "fence_unrecorded" for entry in held)
    if not resuming:
        if not held:
            return "NOT_NEEDED"
        if any(entry["receiver"] != "unknown" for entry in held):
            return "WAITING_PENDING"
        if max(entry["ageSeconds"] for entry in held) < unknown_after:
            return "TOO_EARLY"

    group_id, generation = summary["group"], summary["generation"]
    async with pool.connection() as db:
        active = await one(db, "SELECT runtime_revision FROM broker.admission_gate WHERE id")
        config = await runtime(db, active["runtime_revision"])
        required = {
            f"{endpoint.credential}.{generation + 1}"
            for endpoint in config.endpoints.values() if config.pools[endpoint.pool].group == group_id
        } if config is not None else set()
        if not required or not required <= sender_keys:
            return "NEXT_GENERATION_MISSING"
        if not resuming and not await one(db, """
            SELECT 1 FROM broker.model_call
            WHERE group_id = %s AND generation = %s AND state = 'COMPLETED' AND released_at IS NOT NULL
              AND receipt #>> '{body,state}' = 'ended'
            LIMIT 1
            """, (group_id, generation),
        ):
            return "NO_SUCCESS_IN_GENERATION"
    return None


async def _reconcile_and_fence(pool, remote, secrets, group_id, unknown_after, sender_keys):
    summary = await reconcile_received(pool, remote, secrets, group_id)
    status = await _auto_fence_status(pool, summary, unknown_after, sender_keys)
    if status is None:
        expected = (summary["generation"], summary["fencing"])
        result = await fence_pool(pool, remote, secrets, group_id, expected, automatic=True)
        status = "NOT_NEEDED" if result == "NOTHING_TO_DO" else result
        outcomes = {
            (UUID(entry["callId"]), entry["attempt"]): (entry["receiver"], entry.get("reason"))
            for entry in summary["held"]
        }
        summary = await _reconcile_summary(pool, group_id, outcomes, summary["released"])
        summary["released"] += len(outcomes) - len(summary["held"])
    return {**summary, "fence": status}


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
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fence", help="독립 수신 제어와 대사할 물리 그룹 ID")
    mode.add_argument("--reconcile", help="수신 증거로 보류 호출을 반환할 물리 그룹 ID")
    parser.add_argument("--alert-after", type=int, help="경보로 드러낼 남은 보류의 나이(초)")
    parser.add_argument("--fence-unknown-after", type=int, help="미수신 보류의 세대 교체 기준 나이(초)")
    parser.add_argument("--sender-keys", help="집행기에 장착한 송신 키 이름 목록(쉼표 구분)")
    args = parser.parse_args()
    options = (args.alert_after, args.fence_unknown_after, args.sender_keys)
    if args.reconcile is None and any(value is not None for value in options):
        parser.error("대사 옵션은 --reconcile과 함께 사용해 주세요")
    if args.reconcile is not None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", args.reconcile):
            raise SystemExit("물리 그룹 ID 형식을 확인해 주세요")
        if args.alert_after is None or args.alert_after < 1 or (
            args.fence_unknown_after is None or args.fence_unknown_after < 1
        ):
            parser.error("--reconcile에는 1 이상의 --alert-after와 --fence-unknown-after가 필요합니다")
        sender_keys = set(args.sender_keys.split(",")) if args.sender_keys is not None else set()
        if not sender_keys or any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.[1-9][0-9]{0,18}", key) for key in sender_keys
        ):
            parser.error("--reconcile의 --sender-keys에 송신 키 이름을 쉼표로 구분해 주세요")

        async def reconcile():
            control_secrets = CredentialFiles(Path(os.environ["NORI_BROKER_MODEL_SECRET_DIR"]))
            async with open_pool() as pool, http_client(_environment_verify()) as remote:
                if not await database_ready(pool, EGRESS_ROLE):
                    return None
                return await _reconcile_and_fence(
                    pool, remote, control_secrets, args.reconcile, args.fence_unknown_after, sender_keys,
                )

        try:
            summary = asyncio.run(reconcile(), loop_factory=asyncio.SelectorEventLoop)
        except KeyError:
            raise SystemExit("독립 수신 제어 자격의 디렉터리를 확인해 주세요") from None
        except DATABASE_ERRORS:
            raise SystemExit("모델 집행기 DB에 연결할 수 없습니다") from None
        except (LookupError, OSError, ValueError) as failure:
            raise SystemExit(str(failure)) from None
        if summary is None:
            raise SystemExit("모델 집행기 DB의 로그인과 마이그레이션 판본을 확인해 주세요")
        held = summary["held"]
        alerts = [code for code, raised in (
            ("RECEIVER_REJECTED", any(entry["receiver"] == "rejected" for entry in held)),
            ("RECEIVER_ERROR", any(entry["receiver"] == "error" for entry in held)),
            ("STALE_HOLD", any(entry["ageSeconds"] > args.alert_after for entry in held)),
            ("FENCE_STOPPED", summary["fence"] in {"NEXT_GENERATION_MISSING", "NO_SUCCESS_IN_GENERATION", "INCOMPLETE"}),
            ("FENCING_ACTIVE", summary["fencing"]),
        ) if raised]
        print(json.dumps({**summary, "alerts": alerts}, ensure_ascii=False, separators=(",", ":")))
        if alerts:
            raise SystemExit(1)
        return
    if args.fence is not None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", args.fence):
            raise SystemExit("물리 그룹 ID 형식을 확인해 주세요")

        async def fence():
            control_secrets = CredentialFiles(Path(os.environ["NORI_BROKER_MODEL_SECRET_DIR"]))
            async with open_pool() as pool, http_client(_environment_verify()) as remote:
                if not await database_ready(pool, EGRESS_ROLE):
                    return "INCOMPLETE"
                expected = await _fence_state(pool, args.fence)
                if expected is None:
                    return "INCOMPLETE"
                return await fence_pool(pool, remote, control_secrets, args.fence, expected)

        try:
            reconciled = asyncio.run(fence(), loop_factory=asyncio.SelectorEventLoop)
        except KeyError:
            raise SystemExit("독립 수신 제어 자격의 디렉터리를 확인해 주세요") from None
        if reconciled == "INCOMPLETE":
            raise SystemExit("독립 차단 또는 원격 종료 대사가 아직 완료되지 않았습니다")
        return

    config = uvicorn.Config(
        create_app, factory=True, host="0.0.0.0", port=8001,
        access_log=False, proxy_headers=False, timeout_graceful_shutdown=10,
    )
    asyncio.run(uvicorn.Server(config).serve(), loop_factory=asyncio.SelectorEventLoop)


if __name__ == "__main__":
    main()
