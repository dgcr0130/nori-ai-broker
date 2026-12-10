import asyncio
import json
import logging
import os
import secrets
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Event

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from conftest import LiveBroker, LiveEgress, classification, need, wait_for
from nori_ai_broker import db as broker_db
from nori_ai_broker.events import EventNotifications
from nori_ai_broker.runtime import activate_runtime, revoke_runtime
from nori_ai_broker.worker import run as run_worker
from test_host_protocol1 import current_headers, run_host
from test_workflow import hosted, runtime as workflow_runtime, submit

pytestmark = pytest.mark.postgres
GATEWAY_SCHEMAS = ("gw", "kn", "gw_flyway")


@dataclass(frozen=True)
class GatewayDatabase:
    owner: psycopg.Connection = field(repr=False)
    admin_dsn: str = field(repr=False)


@pytest.fixture
def clean_settings(monkeypatch):
    for name in (
        "NORI_BROKER_DATABASE_PROFILE", "NORI_BROKER_DATABASE_URL", "NORI_BROKER_DATABASE_URL_FILE",
        "AI_GATEWAY_DB_USER", "AI_GATEWAY_DB_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def gateway_database(clean_settings, monkeypatch):
    admin_dsn = os.getenv("NORI_BROKER_TEST_GATEWAY_ADMIN_DSN")
    if admin_dsn is None:
        pytest.skip("별도 루프백의 공유 DB 시험 PostgreSQL 관리 DSN이 필요합니다")
    parameters = conninfo_to_dict(admin_dsn)
    assert parameters.get("host") == "127.0.0.1" and parameters.get("hostaddr", "127.0.0.1") == "127.0.0.1"
    assert parameters.get("dbname") == "postgres"
    user = "gateway 시험 " + secrets.token_hex(8)
    password = secrets.token_urlsafe(24) + " 'a=\\b"
    monkeypatch.setenv("NORI_BROKER_DATABASE_PROFILE", "gateway")
    monkeypatch.setenv("AI_GATEWAY_DB_USER", user)
    monkeypatch.setenv("AI_GATEWAY_DB_PASSWORD", password)
    monkeypatch.setattr(broker_db, "GATEWAY_HOST", "127.0.0.1")
    monkeypatch.setattr(broker_db, "GATEWAY_PORT", int(parameters["port"]))

    with psycopg.connect(admin_dsn, autocommit=True, row_factory=dict_row) as admin:
        assert admin.execute(
            "SELECT 1 FROM pg_database WHERE datname = 'nori_ai_gateway'"
        ).fetchone() is None
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(user), sql.Literal(password)))
        try:
            admin.execute(sql.SQL("CREATE DATABASE nori_ai_gateway OWNER {}").format(sql.Identifier(user)))
            try:
                with psycopg.connect(broker_db.database_url(), autocommit=True, row_factory=dict_row) as connection:
                    for schema in GATEWAY_SCHEMAS:
                        table = sql.Identifier(schema, "fixture")
                        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
                        connection.execute(sql.SQL("CREATE TABLE {}(id int PRIMARY KEY, value text NOT NULL)").format(table))
                        connection.execute(sql.SQL("INSERT INTO {} VALUES (1, %s)").format(table), (schema,))
                        connection.execute(sql.SQL("CREATE VIEW {} AS SELECT value FROM {}").format(
                            sql.Identifier(schema, "fixture_view"), table,
                        ))
                    yield GatewayDatabase(connection, admin_dsn)
            finally:
                admin.execute("DROP DATABASE nori_ai_gateway")
        finally:
            admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(user)))


def _migrate(version="head"):
    command.upgrade(Config("alembic.ini"), version)


def _gateway_fingerprints(connection):
    definition = connection.execute("""
        SELECT n.nspname, c.relname, c.relkind, COALESCE(pg_get_viewdef(c.oid), '') AS view,
               a.attname, format_type(a.atttypid, a.atttypmod) AS type, a.attnotnull,
               (SELECT array_agg(pg_get_constraintdef(co.oid) ORDER BY co.conname)
                FROM pg_constraint co WHERE co.conrelid = c.oid) AS constraints
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        WHERE n.nspname = ANY(%s) ORDER BY n.nspname, c.relname, a.attnum
    """, (list(GATEWAY_SCHEMAS),)).fetchall()
    rows = {
        schema: connection.execute(sql.SQL("SELECT * FROM {} ORDER BY id").format(
            sql.Identifier(schema, "fixture"),
        )).fetchall()
        for schema in GATEWAY_SCHEMAS
    }
    return tuple(sha256(json.dumps(value, sort_keys=True).encode()).hexdigest() for value in (definition, rows))


@pytest.fixture
def gateway_registration(registration_files, signers):
    with run_host() as host:
        yield hosted(registration_files, signers[0], host, "tc")


def test_gateway_profile_migrates_and_runs_all_services(
    gateway_database, gateway_registration, registration_files, receiver, signers, tmp_path, monkeypatch,
):
    owner = gateway_database.owner
    registration = gateway_registration
    assert not owner.execute("""
        SELECT 1 FROM pg_roles WHERE rolname IN ('nori_broker_app', 'nori_broker_egress', 'nori_broker_migrator')
    """).fetchall()
    before = _gateway_fingerprints(owner)
    owner.execute("CREATE SCHEMA broker")
    _migrate("0002_model_dispatch")
    _migrate()
    _migrate()
    assert owner.execute(broker_db.VERSION_SQL).fetchall() == [{"version_num": broker_db.SCHEMA_VERSION}]

    async def configure(config):
        async with broker_db.open_pool() as pool, httpx.AsyncClient(trust_env=False) as http:
            assert not await activate_runtime(pool, http, config, {}, registration)
            assert await activate_runtime(pool, http, config, receiver.evidence(config), registration)

    async def revoke():
        async with broker_db.open_pool() as pool:
            await revoke_runtime(pool, "system", "system-b")

    worker_health = tmp_path / "health"
    signer = signers[0]
    permissions = ["EQP_READ"]
    question = "안녕하세요"
    receiver.structured = lambda _: classification(need(question, "GENERAL_HELP", [], action="HELP"))
    with (
        LiveBroker(None, registration, secrets.token_bytes(32), 0.1, None, phase_one_admission=False) as api,
        LiveEgress(None, receiver) as egress,
    ):
        assert api.client.get("/health/ready").status_code == 200
        assert egress.client.get("/health/ready").status_code == 204
        assert egress.client.post("/internal/model/v1/dispatch", json={}).status_code == 403
        assert egress.client.post("/internal/model/v1/dispatch", headers={
            "Authorization": f"Bearer {egress.credential}",
        }, json={"call_id": "abcd4f74-57a0-484f-9438-6ca425286973", "attempt": 1,
                 "ownership": 1, "generation": 1, "digest": "0" * 64}).status_code == 409
        api.run(configure(workflow_runtime(receiver, registration)))

        worker_token = tmp_path / "worker-token"
        worker_token.write_text(egress.credential, encoding="utf-8")
        monkeypatch.setenv("NORI_BROKER_EGRESS_URL", egress.url)
        monkeypatch.setenv("NORI_BROKER_EGRESS_TOKEN_FILE", str(worker_token))
        monkeypatch.setenv("NORI_BROKER_REGISTRATION_FILE", str(registration_files[0]))
        # 시험 워커는 API의 보조 스레드에서 실행하고 종료는 시험이 맡습니다.
        monkeypatch.setattr(api.loop, "add_signal_handler", lambda *_: None)
        stopped = Event()

        async def run():
            try:
                await run_worker(worker_health)
            finally:
                stopped.set()

        worker = asyncio.run_coroutine_threadsafe(run(), api.loop)
        try:
            ready = worker_health / "ready"
            wait_for(lambda: ready.is_file() or worker.done(), seconds=15)
            if worker.done():
                worker.result()
            assert ready.is_file()
            job_id = submit(api, signer, {"query": question}, permissions)["jobId"]

            def completed():
                row = owner.execute("SELECT terminal_at FROM broker.job WHERE id = %s", (job_id,)).fetchone()
                return row["terminal_at"] is not None

            wait_for(completed, seconds=15)
            with api.client.stream(
                "GET", f"/v1/analyses/{job_id}/events", headers=current_headers(signer, "reader", permissions),
            ) as events:
                assert events.status_code == 200
                assert "event:job.completed" in events.read().decode("utf-8")
            assert owner.execute(
                "SELECT state, released_at IS NOT NULL AS released FROM broker.model_call WHERE job_id = %s", (job_id,),
            ).fetchall() == [{"state": "COMPLETED", "released": True}]
            assert len(receiver.accepted) == 1
            api.run(revoke())
        finally:
            worker.cancel()
            assert stopped.wait(8)

    assert owner.execute("SELECT kind, value FROM broker.runtime_revocation").fetchall() == [
        {"kind": "system", "value": "system-b"},
    ]
    _migrate()
    assert _gateway_fingerprints(owner) == before


@pytest.mark.parametrize("existing", ["owner", "untagged", "unknown", "forged"])
def test_gateway_migration_keeps_unrecognized_schema(gateway_database, existing):
    owner = gateway_database.owner
    if existing == "owner":
        with psycopg.connect(
            make_conninfo(gateway_database.admin_dsn, dbname="nori_ai_gateway"), autocommit=True,
        ) as admin:
            admin.execute("CREATE SCHEMA broker")
    else:
        owner.execute("CREATE SCHEMA broker")
        if existing == "untagged":
            owner.execute("CREATE TYPE broker.foreign_type AS ENUM ('preserved')")
        else:
            owner.execute("CREATE TABLE broker.alembic_version (version_num varchar(32) PRIMARY KEY)")
            owner.execute("INSERT INTO broker.alembic_version VALUES (%s)", (
                "future_unknown" if existing == "unknown" else "0001_phase_one",
            ))
    with pytest.raises(RuntimeError, match="기존 broker 스키마"):
        _migrate()
    assert owner.execute("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'broker' AND c.relname = 'admission_gate'
    """).fetchone() is None


@pytest.mark.parametrize("wrong", ["database", "login", "version"])
def test_gateway_database_checks_block_migration_readiness_and_activation(
    gateway_database, wrong, registration, monkeypatch,
):
    owner = gateway_database.owner
    _migrate()
    if wrong == "version":
        owner.execute("UPDATE broker.alembic_version SET version_num = 'future_unknown'")
    else:
        def mismatched_connection(**parameters):
            if wrong == "database":
                return make_conninfo(**(parameters | {"dbname": "postgres"}))
            return make_conninfo(gateway_database.admin_dsn, dbname="nori_ai_gateway")

        monkeypatch.setattr(broker_db, "make_conninfo", mismatched_connection)
    pattern = "기존 broker 스키마" if wrong == "version" else "대상 DB와 로그인 신원"
    with pytest.raises(RuntimeError, match=pattern):
        _migrate()

    async def check():
        async with broker_db.open_pool() as pool, httpx.AsyncClient(trust_env=False) as http:
            assert not await broker_db.database_ready(pool)
            with pytest.raises(PermissionError, match="DB 로그인과 마이그레이션 판본"):
                await activate_runtime(pool, http, {}, {}, registration)
            with pytest.raises(PermissionError, match="DB 로그인과 마이그레이션 판본"):
                await revoke_runtime(pool, "system", "system-a")

    asyncio.run(check(), loop_factory=asyncio.SelectorEventLoop)
    assert owner.execute("SELECT count(*) AS n FROM broker.runtime_change").fetchone() == {"n": 0}
    assert owner.execute("SELECT count(*) AS n FROM broker.runtime_revocation").fetchone() == {"n": 0}


def test_known_gateway_revision_still_rejects_extra_objects_and_cross_schema_edges(gateway_database):
    owner = gateway_database.owner
    _migrate()
    changes = (
        ("CREATE FUNCTION broker.other() RETURNS int LANGUAGE sql AS 'SELECT 1'", "DROP FUNCTION broker.other()"),
        ("CREATE VIEW broker.other AS SELECT 1", "DROP VIEW broker.other"),
        ('CREATE COLLATION broker.other FROM "C"', "DROP COLLATION broker.other"),
        ("ALTER TABLE gw.fixture ADD CONSTRAINT outside_broker FOREIGN KEY (id) REFERENCES broker.runtime_change(id)",
         "ALTER TABLE gw.fixture DROP CONSTRAINT outside_broker"),
    )
    owner.execute("TRUNCATE gw.fixture")
    for ddl, undo in changes:
        owner.execute(ddl)
        with pytest.raises(RuntimeError, match="기존 broker 스키마"):
            _migrate()
        owner.execute(undo)
    _migrate()


def test_db_connection_failures_do_not_log_gateway_credentials(gateway_database, monkeypatch, caplog):
    missing_role = "unknown fixture user " + secrets.token_hex(8)
    password = secrets.token_urlsafe(32)
    monkeypatch.setenv("AI_GATEWAY_DB_USER", missing_role)
    monkeypatch.setenv("AI_GATEWAY_DB_PASSWORD", password)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(RuntimeError, match="마이그레이션용 브로커 DB 연결에 실패했습니다"):
        _migrate()

    async def check():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(EventNotifications().listen(broker_db.database_settings()), timeout=1)

    asyncio.run(check(), loop_factory=asyncio.SelectorEventLoop)
    assert "이벤트 통지 연결을 다시 시도합니다" in caplog.text
    assert missing_role not in caplog.text and password not in caplog.text


def test_gateway_configuration_requires_two_secret_keys_and_rejects_dedicated_dsn(
    clean_settings, monkeypatch, tmp_path,
):
    field = "NORI_BROKER_DATABASE_URL_FILE"
    monkeypatch.setenv(field, str(tmp_path / "missing-secret"))
    with pytest.raises(ValueError, match="브로커 DB 연결 설정"):
        broker_db.database_url()

    monkeypatch.setenv("NORI_BROKER_DATABASE_PROFILE", "gateway")
    monkeypatch.setenv("AI_GATEWAY_DB_USER", "시험 계정")
    monkeypatch.setenv("AI_GATEWAY_DB_PASSWORD", "a 'b' \\ c")
    with pytest.raises(ValueError, match="브로커 DB 연결 설정"):
        broker_db.database_url()
    monkeypatch.delenv(field)
    monkeypatch.setenv("NORI_BROKER_DATABASE_URL", "")
    with pytest.raises(ValueError, match="브로커 DB 연결 설정"):
        broker_db.database_url()
    monkeypatch.delenv("NORI_BROKER_DATABASE_URL")

    assert conninfo_to_dict(broker_db.database_url()) == {
        "host": "192.168.0.150", "hostaddr": "192.168.0.150", "port": "15432",
        "dbname": "nori_ai_gateway", "user": "시험 계정", "password": "a 'b' \\ c",
    }
    monkeypatch.delenv("AI_GATEWAY_DB_PASSWORD")
    with pytest.raises(ValueError, match="브로커 DB 연결 설정"):
        broker_db.database_url()
    monkeypatch.setenv("NORI_BROKER_DATABASE_PROFILE", "dedicated")
    for dsn in (
        "host=127.0.0.1 dbname=nori_ai_gateway",
        "host=192.168.0.150 port=15432 dbname=nori_ai_broker",
        "host=localhost hostaddr=192.168.0.150 dbname=nori_ai_broker",
    ):
        with pytest.raises(ValueError, match="브로커 DB 연결 설정"):
            broker_db.open_pool(dsn)
