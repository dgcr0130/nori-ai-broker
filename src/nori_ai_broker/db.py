import asyncio
import logging
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from .registration import RegistrationRevision

DATABASE_ERRORS = (psycopg.Error, PoolTimeout)
API_DB_SECONDS = 3
API_SYSTEM_CONNECTIONS = 6
api_system = ContextVar[str | None]("api_system", default=None)
SCHEMA_VERSION = "0007_system_revision"
LOGGER = logging.getLogger(__name__)
APP_ROLE = "nori_broker_app"
MIGRATOR_ROLE = "nori_broker_migrator"
GATEWAY_DATABASE = "nori_ai_gateway"
GATEWAY_HOST = "192.168.0.150"
GATEWAY_PORT = 15432
IDENTITY_SQL = "SELECT current_database() AS db, current_user AS role, session_user AS login"
VERSION_SQL = "SELECT version_num FROM broker.alembic_version"

# 드라이버의 연결·롤백 진단에는 사용자나 DSN이 포함될 수 있습니다.
for _driver_logger in ("psycopg", "psycopg.debug"):
    logging.getLogger(_driver_logger).addFilter(lambda record: False)


@dataclass(frozen=True)
class DatabaseSettings:
    conninfo: str = field(repr=False)
    name: str = "nori_ai_broker"
    gateway_user: str | None = field(default=None, repr=False)

    def identity(self, dedicated_role: str) -> tuple[str, str, str]:
        role = self.gateway_user if self.gateway_user is not None else dedicated_role
        return self.name, role, role


def database_settings(conninfo: str | None = None) -> DatabaseSettings:
    profile = os.getenv("NORI_BROKER_DATABASE_PROFILE", "dedicated")
    direct = os.getenv("NORI_BROKER_DATABASE_URL")
    file = os.getenv("NORI_BROKER_DATABASE_URL_FILE")
    try:
        if profile == "gateway":
            if conninfo is not None or direct is not None or file is not None:
                raise ValueError
            user = os.environ["AI_GATEWAY_DB_USER"]
            password = os.environ["AI_GATEWAY_DB_PASSWORD"]
            if not user.strip() or not password or "\0" in user or "\0" in password:
                raise ValueError
            return DatabaseSettings(
                make_conninfo(
                    host=GATEWAY_HOST, hostaddr=GATEWAY_HOST, port=GATEWAY_PORT,
                    dbname=GATEWAY_DATABASE, user=user, password=password,
                ),
                GATEWAY_DATABASE,
                user,
            )
        if profile != "dedicated":
            raise ValueError
        if conninfo is None:
            if bool(direct) == bool(file):
                raise ValueError
            conninfo = direct if direct else Path(file).read_text("utf-8").strip()
        if not conninfo:
            raise ValueError
        parameters = conninfo_to_dict(conninfo)
        if parameters.get("dbname", os.getenv("PGDATABASE")) == GATEWAY_DATABASE or any(
            GATEWAY_HOST in parameters.get(key, os.getenv(key.upper(), "")).split(",")
            for key in ("host", "hostaddr")
        ):
            raise ValueError
        return DatabaseSettings(conninfo)
    except (KeyError, OSError, ValueError, psycopg.Error):
        raise ValueError("브로커 DB 연결 설정을 확인해 주세요") from None


def database_url() -> str:
    return database_settings().conninfo


class BrokerConnection(psycopg.AsyncConnection):
    def __repr__(self) -> str:
        return f"<{type(self).__name__} {'closed' if self.closed else 'open'}>"

    @classmethod
    async def connect(cls, conninfo="", **kwargs):
        # 연결 실패 시 libpq가 응답에 넣은 로그인 이름을 풀의 로그로 전달하지 않습니다.
        try:
            return await super().connect(conninfo, **kwargs)
        except psycopg.Error:
            raise psycopg.OperationalError("브로커 DB 연결에 실패했습니다") from None


class BrokerPool(AsyncConnectionPool):
    def __init__(self, settings: DatabaseSettings):
        self.settings = settings
        self._api_connections: dict[str, asyncio.Semaphore] = {}
        super().__init__(
            settings.conninfo,
            connection_class=BrokerConnection,
            kwargs={
                "autocommit": True,
                "row_factory": dict_row,
                "connect_timeout": 3,
                "options": "-c timezone=UTC -c statement_timeout=5000 -c search_path=pg_catalog,pg_temp",
            },
            min_size=1,
            max_size=12,
            max_waiting=64,
            timeout=3,
            open=False,
        )

    def limit_api_connections(self, systems: frozenset[str]) -> None:
        self._api_connections = {system: asyncio.Semaphore(API_SYSTEM_CONNECTIONS) for system in systems}

    @asynccontextmanager
    async def connection(self, timeout: float | None = None):
        slots = self._api_connections.get(api_system.get())
        if slots is None:
            async with super().connection(timeout) as connection:
                yield connection
            return
        # 롤백과 풀 반환이 끝나기 전에는 같은 시스템에 여유 자리를 내주지 않습니다.
        async with slots, super().connection(timeout) as connection:
            yield connection


def open_pool(conninfo: str | None = None) -> BrokerPool:
    return BrokerPool(database_settings(conninfo))


async def connection_ready(connection, settings: DatabaseSettings, role: str) -> bool:
    identity = await (await connection.execute(IDENTITY_SQL)).fetchone()
    if identity is None or (identity["db"], identity["role"], identity["login"]) != settings.identity(role):
        return False
    versions = await (await connection.execute(VERSION_SQL)).fetchall()
    return versions == [{"version_num": SCHEMA_VERSION}]


async def database_ready(pool: BrokerPool, role: str = APP_ROLE) -> bool:
    try:
        async with pool.connection() as connection:
            return await connection_ready(connection, pool.settings, role)
    except DATABASE_ERRORS:
        return False


async def ensure_system_revisions(db_or_pool, registration: RegistrationRevision) -> frozenset[str]:
    if isinstance(db_or_pool, AsyncConnectionPool):
        async with db_or_pool.connection() as db, db.transaction():
            return await ensure_system_revisions(db, registration)
    trusted = set()
    for system_id, system in sorted(registration.systems.items()):
        await db_or_pool.execute(
            """
            INSERT INTO broker.system_revision (system_id, revision, fingerprint)
            VALUES (%s, %s, %s) ON CONFLICT (system_id, revision) DO NOTHING
            """,
            (system_id, system.revision, system.fingerprint),
        )
        row = await (await db_or_pool.execute(
            "SELECT fingerprint FROM broker.system_revision WHERE system_id = %s AND revision = %s",
            (system_id, system.revision),
        )).fetchone()
        if row["fingerprint"] == system.fingerprint:
            trusted.add(system_id)
        else:
            LOGGER.error("system=%s reason=FINGERPRINT_MISMATCH", system_id)
    return frozenset(trusted)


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
