import os
from pathlib import Path
from uuid import UUID

from psycopg import Error
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from .registration import RegistrationRevision

DATABASE_ERRORS = (Error, PoolTimeout)
SCHEMA_VERSION = "0002_model_dispatch"


def database_url() -> str:
    direct = os.getenv("NORI_BROKER_DATABASE_URL")
    file = os.getenv("NORI_BROKER_DATABASE_URL_FILE")
    try:
        if bool(direct) == bool(file):
            raise ValueError
        value = direct if direct else Path(file).read_text("utf-8").strip()
        if not value:
            raise ValueError
        return value
    except (OSError, ValueError):
        raise ValueError("브로커 DB 연결 설정을 확인해 주세요") from None


def open_pool(conninfo: str) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        conninfo,
        kwargs={
            "autocommit": True,
            "row_factory": dict_row,
            "connect_timeout": 3,
            "options": "-c timezone=UTC -c statement_timeout=5000",
        },
        min_size=1,
        max_size=12,
        max_waiting=64,
        timeout=3,
        open=False,
    )


async def database_ready(pool: AsyncConnectionPool, role: str = "nori_broker_app") -> bool:
    try:
        async with pool.connection() as connection:
            identity = await (await connection.execute(
                "SELECT current_database() AS db, current_user AS role"
            )).fetchone()
            if identity != {"db": "nori_ai_broker", "role": role}:
                return False
            row = await (await connection.execute(
                "SELECT version_num FROM broker.alembic_version"
            )).fetchone()
            return row == {"version_num": SCHEMA_VERSION}
    except DATABASE_ERRORS:
        return False


async def ensure_revision(pool: AsyncConnectionPool, registration: RegistrationRevision) -> None:
    async with pool.connection() as connection, connection.transaction():
        await connection.execute(
            """
            INSERT INTO broker.registration_revision (revision, fingerprint)
            VALUES (%s, %s) ON CONFLICT (revision) DO NOTHING
            """,
            (registration.revision, registration.fingerprint),
        )
        row = await (await connection.execute(
            "SELECT fingerprint FROM broker.registration_revision WHERE revision = %s",
            (registration.revision,),
        )).fetchone()
        if row["fingerprint"] != registration.fingerprint:
            raise ValueError("같은 등록 revision의 설정이 변경되었습니다")


async def write_audit(
    pool: AsyncConnectionPool,
    event_type: str,
    request_id: UUID,
    *,
    system: str | None = None,
    subject: str | None = None,
    reason: str | None = None,
    http_status: int | None = None,
) -> None:
    async with pool.connection() as connection, connection.transaction():
        await connection.execute(
            """
            INSERT INTO broker.audit_event
                (event_type, request_id, owner_system, owner_subject, reason, http_status)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (event_type, request_id, system, subject, reason, http_status),
        )
