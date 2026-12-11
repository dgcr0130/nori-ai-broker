import asyncio
import logging
import re
from collections import defaultdict
from time import monotonic, time_ns
from typing import AsyncIterator, Awaitable, Callable, Sequence
from uuid import UUID

from psycopg import OperationalError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .auth import NANOSECONDS, Actor
from .db import APP_ROLE, DATABASE_ERRORS, BrokerConnection, DatabaseSettings, connection_ready
from .jobs import TERMINAL_EVENTS
from .json_codec import canonical_json
from .wire import ApiProblem

EVENT_FIELDS = {"queuePosition", "toolId", "status", "jobStatus", "errorCode"}
TERMINAL_TYPES = frozenset(TERMINAL_EVENTS.values())
BATCH_SIZE = 16
POLL_SECONDS = 1.0
LOGGER = logging.getLogger(__name__)


class EventNotifications:
    def __init__(self):
        self.waiters: dict[str, set[asyncio.Event]] = defaultdict(set)

    async def listen(self, settings: DatabaseSettings) -> None:
        while True:
            try:
                async with await BrokerConnection.connect(
                    settings.conninfo, autocommit=True, connect_timeout=3, row_factory=dict_row,
                ) as connection:
                    if not await connection_ready(connection, settings, APP_ROLE):
                        raise OperationalError("이벤트 통지 DB의 로그인과 마이그레이션 판본을 확인해 주세요")
                    await connection.execute("LISTEN nori_broker_job_event")
                    async for notification in connection.notifies():
                        for waiter in self.waiters.get(notification.payload, ()):
                            waiter.set()
            except DATABASE_ERRORS:
                LOGGER.warning("이벤트 통지 연결을 다시 시도합니다")
            # 새 연결의 통지 사이에 빠진 기록은 각 스트림이 DB에서 재조회합니다.
            await asyncio.sleep(POLL_SECONDS)


async def validate_cursor(
    pool: AsyncConnectionPool, actor: Actor, job_id: UUID, last_event_id: Sequence[str]
) -> int:
    if len(last_event_id) > 1:
        raise ApiProblem(404)
    cursor = 0
    if last_event_id:
        cursor_text = last_event_id[0]
        if not re.fullmatch(r"\+?[0-9]{1,19}", cursor_text):
            raise ApiProblem(404)
        cursor = int(cursor_text)
        if not 0 < cursor <= 9_223_372_036_854_775_807:
            raise ApiProblem(404)
    async with pool.connection() as db:
        valid = await (await db.execute(
            """
            SELECT 1 FROM broker.job j
            WHERE j.id = %s AND j.owner_system = %s AND j.owner_subject = %s
                AND (%s = 0 OR EXISTS (
                    SELECT 1 FROM broker.job_event e
                    WHERE e.job_id = j.id AND e.id = %s AND NOT e.external_suppressed
                ))
            """,
            (job_id, actor.system_id, actor.subject, cursor, cursor),
        )).fetchone()
    if valid is None:
        raise ApiProblem(404)
    return cursor


async def fetch_event_batch(pool: AsyncConnectionPool, actor: Actor, job_id: UUID, cursor: int) -> list[dict]:
    # Job 상태와 이번 배치를 하나의 스냅샷으로 읽어 마지막 이벤트를 건너뛰지 않습니다.
    async with pool.connection() as db:
        return await (await db.execute(
            """
            SELECT j.terminal_at, e.id, e.seq, e.type, e.payload
            FROM broker.job j LEFT JOIN LATERAL (
                SELECT id, seq, type, payload FROM broker.job_event
                WHERE job_id = j.id AND id > %s AND NOT external_suppressed
                ORDER BY id LIMIT %s
            ) e ON true
            WHERE j.id = %s AND j.owner_system = %s AND j.owner_subject = %s
            ORDER BY e.id
            """,
            (cursor, BATCH_SIZE, job_id, actor.system_id, actor.subject),
        )).fetchall()


async def stream_events(
    poll: Callable[[int], Awaitable[list[dict]]],
    notifications: EventNotifications,
    actor: Actor,
    job_id: UUID,
    cursor: int,
    *,
    clock: Callable[[], int] = time_ns,
    heartbeat: float = 15.0,
) -> AsyncIterator[bytes]:
    job = str(job_id)
    signal = asyncio.Event()
    notifications.waiters[job].add(signal)
    try:
        last_heartbeat = monotonic()
        connected = False
        while clock() < actor.expires_ns:
            signal.clear()
            rows = await poll(cursor)
            if not rows or clock() >= actor.expires_ns:
                return
            if not connected:
                yield b":connected\n\n"
                connected = True
            if rows[0]["id"] is not None:
                for event in rows:
                    if clock() >= actor.expires_ns:
                        return
                    yield _frame(job, event)
                    cursor = event["id"]
                    if event["type"] in TERMINAL_TYPES:
                        return
                continue
            if rows[0]["terminal_at"] is not None:
                return
            if monotonic() - last_heartbeat >= heartbeat and clock() < actor.expires_ns:
                yield b":heartbeat\n\n"
                last_heartbeat = monotonic()
            remaining = (actor.expires_ns - clock()) / NANOSECONDS
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(signal.wait(), min(remaining, POLL_SECONDS, heartbeat))
            except TimeoutError:
                # 통지를 놓치거나 인증 만료에 닿은 경우에도 위 DB·시계 기준으로 돌아갑니다.
                continue
    except (TimeoutError, *DATABASE_ERRORS):
        LOGGER.warning("이벤트 저장소에 연결할 수 없어 스트림을 닫습니다")
    finally:
        waiters = notifications.waiters[job]
        waiters.discard(signal)
        if not waiters:
            del notifications.waiters[job]


def _frame(job_id: str, event: dict) -> bytes:
    payload = {
        key: value for key, value in event["payload"].items()
        if key in EVENT_FIELDS and (value is None or type(value) in {str, int, float})
    }
    payload.update({"type": event["type"], "jobId": job_id, "seq": event["seq"]})
    return (
        f"id:{event['id']}\nevent:{event['type']}\ndata:".encode("ascii")
        + canonical_json(payload) + b"\n\n"
    )
