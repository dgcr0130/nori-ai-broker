import hmac
from datetime import datetime
from uuid import UUID, uuid4

from .auth import Actor
from .authorization import Purpose
from .jobs import JobStore, timestamp
from .runtime import lock_gate
from .json_codec import decode_base64url, encode_base64url
from .wire import ApiProblem, invalid_input


def _view(row: dict) -> dict:
    return {
        "id": str(row["id"]),
        "ownerSystem": row["owner_system"],
        "ownerActorRef": row["owner_subject"],
        "createdAt": timestamp(row["created_at"]),
        "updatedAt": timestamp(row["updated_at"]),
        "status": row["status"],
    }


class Conversations:
    def __init__(self, jobs: JobStore, cursor_key: bytes):
        self.jobs = jobs
        self.cursor_key = cursor_key

    async def create(self, actor: Actor) -> dict:
        async with self.jobs.pool.connection() as db, db.transaction():
            now = (await (await db.execute("SELECT clock_timestamp() AS now")).fetchone())["now"]
            row = await self.jobs._insert_conversation(db, actor, uuid4(), now)
            return _view(row)

    async def list(self, actor: Actor, cursor: str, limit: int) -> dict:
        if not 1 <= limit <= 100:
            raise invalid_input()
        time, row_id = self._decode(actor, cursor) if cursor else (None, None)
        async with self.jobs.pool.connection() as db:
            rows = await (await db.execute(
                """
                SELECT c.id, c.created_at, c.updated_at, c.status,
                    (SELECT left(m.content, 100) FROM broker.message m
                     WHERE m.conversation_id = c.id AND m.role = 'user' ORDER BY m.seq LIMIT 1) AS title
                FROM broker.conversation c
                WHERE c.owner_system = %s AND c.owner_subject = %s
                    AND (%s::timestamptz IS NULL OR (c.updated_at, c.id) < (%s, %s))
                ORDER BY c.updated_at DESC, c.id DESC LIMIT %s
                """,
                (actor.system_id, actor.subject, time, time, row_id, limit + 1),
            )).fetchall()
        items = [{
            "id": str(row["id"]), "title": row["title"],
            "createdAt": timestamp(row["created_at"]), "updatedAt": timestamp(row["updated_at"]),
            "status": row["status"],
        } for row in rows[:limit]]
        if len(rows) > limit:
            last = items[-1]
            payload = (last["updatedAt"] + "\n" + last["id"]).encode("utf-8")
            after = f"{encode_base64url(payload)}.{encode_base64url(self._sign(actor, payload))}"
        else:
            after = None
        return {"items": items, "nextAfter": after}

    async def read(self, actor: Actor, conversation_id: UUID) -> dict:
        async with self.jobs.pool.connection() as db, db.transaction():
            await db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            conversation = await (await db.execute(
                """
                SELECT id, owner_system, owner_subject, created_at, updated_at, status
                FROM broker.conversation WHERE id = %s AND owner_system = %s AND owner_subject = %s
                """,
                (conversation_id, actor.system_id, actor.subject),
            )).fetchone()
            if conversation is None:
                raise ApiProblem(404)
            rows = await (await db.execute(
                """
                SELECT m.id AS message_id, m.role, m.content, m.response_job_id,
                       j.id, j.owner_system, j.owner_subject, j.attempt, j.revision,
                       j.status, j.created_at, j.terminal_at, j.result, j.result_dependencies
                FROM broker.message m LEFT JOIN broker.job j ON j.id = m.response_job_id
                WHERE m.conversation_id = %s ORDER BY m.seq
                """,
                (conversation_id,),
            )).fetchall()
        messages = [{
            "messageId": str(row["message_id"]),
            "role": row["role"],
            "content": await self.jobs.public_result(actor, row, Purpose.HISTORY_READ)
            if row["response_job_id"] else row["content"],
        } for row in rows]
        return {"conversation": _view(conversation), "messages": messages}

    async def delete(self, actor: Actor, conversation_id: UUID) -> None:
        async with self.jobs.pool.connection() as db, db.transaction():
            await lock_gate(db)
            conversation = await (await db.execute(
                """
                SELECT id FROM broker.conversation
                WHERE id = %s AND owner_system = %s AND owner_subject = %s FOR UPDATE
                """,
                (conversation_id, actor.system_id, actor.subject),
            )).fetchone()
            if conversation is None:
                raise ApiProblem(404)
            active = await (await db.execute(
                "SELECT 1 FROM broker.job WHERE conversation_id = %s AND status IN ('QUEUED', 'RUNNING') LIMIT 1",
                (conversation_id,),
            )).fetchone()
            if active is not None:
                raise ApiProblem(409, {"errorCode": "CONVERSATION_ACTIVE"})
            await db.execute("DELETE FROM broker.conversation WHERE id = %s", (conversation_id,))

    def _decode(self, actor: Actor, cursor: str) -> tuple[datetime, UUID]:
        try:
            if len(cursor) > 1024:
                raise ValueError
            encoded, signature = cursor.split(".")
            payload = decode_base64url(encoded)
            if not hmac.compare_digest(decode_base64url(signature), self._sign(actor, payload)):
                raise ValueError
            timestamp_text, row_id = payload.decode("utf-8").split("\n")
            return datetime.fromisoformat(timestamp_text), UUID(row_id)
        except ValueError:
            raise invalid_input() from None

    def _sign(self, actor: Actor, payload: bytes) -> bytes:
        scope = f"{actor.system_id}\n{actor.subject}\n".encode("utf-8")
        return hmac.digest(self.cursor_key, scope + payload, "sha256")
