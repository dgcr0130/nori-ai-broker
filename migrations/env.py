import psycopg
from alembic import context
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import URL

from nori_ai_broker.db import IDENTITY_SQL, MIGRATOR_ROLE, VERSION_SQL, database_settings


def check_gateway_schema(connection, owner):
    problem = "기존 broker 스키마의 소유자와 Alembic 판본을 확인해 주세요"
    schema = connection.exec_driver_sql("""
        SELECT oid, pg_get_userbyid(nspowner) AS owner
        FROM pg_namespace WHERE nspname = 'broker'
    """).one_or_none()
    if schema is None:
        return False
    if schema.owner != owner:
        raise RuntimeError(problem)

    # 사용자 정의 자료형이나 함수만 있는 경우도 빈 스키마로 처리하지 않습니다.
    if not connection.exec_driver_sql("""
        SELECT EXISTS (SELECT FROM pg_depend
            WHERE refclassid = 'pg_namespace'::regclass AND refobjid = %s)
    """, (schema.oid,)).scalar_one():
        return True
    relations = connection.exec_driver_sql("""
        SELECT relname, relkind, pg_get_userbyid(relowner), relpersistence
        FROM pg_class WHERE relnamespace = %s
    """, (schema.oid,)).all()
    tables = {name for name, kind, _, _ in relations if kind == "r"}
    if "alembic_version" not in tables or any(
        kind not in {"r", "i", "S"} or relation_owner != owner or persistence != "p"
        for _, kind, relation_owner, persistence in relations
    ):
        raise RuntimeError(problem)
    if not connection.exec_driver_sql("""
        SELECT EXISTS (
            SELECT FROM pg_attribute a JOIN pg_constraint c ON c.conrelid = a.attrelid
            WHERE a.attrelid = 'broker.alembic_version'::regclass AND a.attname = 'version_num'
                AND format_type(a.atttypid, a.atttypmod) = 'character varying(32)'
                AND a.attnotnull AND c.contype = 'p' AND c.conkey = ARRAY[a.attnum]
        )
    """).scalar_one():
        raise RuntimeError(problem)
    versions = connection.exec_driver_sql(VERSION_SQL).scalars().all()
    if len(versions) != 1:
        raise RuntimeError(problem)
    scripts = ScriptDirectory.from_config(context.config)
    expected = {"alembic_version"}
    routines = set()
    role_routines = set()
    triggers = set()
    role_triggers = set()
    # 현재 판본까지 적용한 브로커 테이블이 실제로 존재하는지 확인합니다.
    for script in reversed(list(scripts.walk_revisions())):
        module = script.module
        expected.update(module.broker_tables)
        routines.update(getattr(module, "broker_routines", ()))
        role_routines.update(getattr(module, "broker_role_routines", ()))
        triggers.update(getattr(module, "broker_triggers", ()))
        role_triggers.update(getattr(module, "broker_role_triggers", ()))
        if script.revision == versions[0] and tables == expected:
            # 이전 전용 프로필이 만든 동일 판본의 역할 보호 객체도 확인합니다.
            actual_routines = set(connection.exec_driver_sql("""
                SELECT proname, oidvectortypes(proargtypes), prokind, pg_get_userbyid(proowner)
                FROM pg_proc WHERE pronamespace = %s
            """, (schema.oid,)).all())
            actual_triggers = set(connection.exec_driver_sql("""
                SELECT c.relname, t.tgname, p.proname, p.pronamespace = c.relnamespace
                FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
                    JOIN pg_proc p ON p.oid = t.tgfoid
                WHERE c.relnamespace = %s AND NOT t.tgisinternal
            """, (schema.oid,)).all())
            shared = ({(name, args, "f", owner) for name, args in routines}, triggers)
            dedicated = (
                shared[0] | {(name, args, "f", owner) for name, args in role_routines},
                triggers | role_triggers,
            )
            if (actual_routines, actual_triggers) not in (shared, dedicated):
                raise RuntimeError(problem)
            if connection.exec_driver_sql("""
                SELECT EXISTS (
                    SELECT FROM pg_depend d
                    WHERE d.refclassid = 'pg_namespace'::regclass AND d.refobjid = %(schema)s
                        AND d.classid NOT IN ('pg_class'::regclass, 'pg_type'::regclass, 'pg_proc'::regclass,
                                              'pg_constraint'::regclass)
                    UNION ALL
                    SELECT FROM pg_type t WHERE t.typnamespace = %(schema)s AND t.typrelid = 0
                        AND NOT EXISTS (
                            SELECT FROM pg_type composite WHERE composite.typarray = t.oid AND composite.typrelid <> 0
                        )
                    UNION ALL
                    SELECT FROM pg_inherits i JOIN pg_class parent ON parent.oid = i.inhparent
                        JOIN pg_class child ON child.oid = i.inhrelid
                    WHERE %(schema)s IN (parent.relnamespace, child.relnamespace)
                    UNION ALL
                    SELECT FROM pg_constraint fk JOIN pg_class source ON source.oid = fk.conrelid
                        JOIN pg_class target ON target.oid = fk.confrelid
                    WHERE %(schema)s IN (source.relnamespace, target.relnamespace)
                        AND source.relnamespace <> target.relnamespace AND fk.contype = 'f'
                    UNION ALL
                    SELECT FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class WHERE c.relnamespace = %(schema)s
                )
            """, {"schema": schema.oid}).scalar_one():
                raise RuntimeError(problem)
            return True
        if script.revision == versions[0]:
            break
    raise RuntimeError(problem)

if context.is_offline_mode():
    raise RuntimeError("권한과 대상 DB를 확인하려면 온라인 마이그레이션이 필요합니다")

database = database_settings()


def connect():
    try:
        return psycopg.connect(
            database.conninfo, connect_timeout=5, options="-c search_path=pg_catalog,pg_temp",
        )
    except psycopg.Error:
        raise RuntimeError("마이그레이션용 브로커 DB 연결에 실패했습니다") from None


engine = create_engine(
    URL.create("postgresql+psycopg"),
    creator=connect,
    poolclass=pool.NullPool,
    hide_parameters=True,
)

with engine.connect() as connection:
    with connection.begin():
        identity = connection.exec_driver_sql(IDENTITY_SQL).one()
        if tuple(identity) != database.identity(MIGRATOR_ROLE):
            raise RuntimeError("브로커 마이그레이션의 대상 DB와 로그인 신원을 확인해 주세요")
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(814126445)")
        if database.gateway_user is None:
            connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS broker")
        elif not check_gateway_schema(connection, database.gateway_user):
            connection.exec_driver_sql("CREATE SCHEMA broker")
        context.config.attributes["dedicated_roles"] = database.gateway_user is None
        context.configure(connection=connection, version_table_schema="broker")
        context.run_migrations()

engine.dispose()
