from functools import partial

import psycopg
from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import URL

from nori_ai_broker.db import database_url

if context.is_offline_mode():
    raise RuntimeError("권한과 대상 DB를 확인하려면 온라인 마이그레이션이 필요합니다")

engine = create_engine(
    URL.create("postgresql+psycopg"),
    creator=partial(psycopg.connect, database_url(), connect_timeout=5),
    poolclass=pool.NullPool,
    hide_parameters=True,
)

with engine.connect() as connection:
    with connection.begin():
        identity = connection.exec_driver_sql("SELECT current_database(), current_user").one()
        if tuple(identity) != ("nori_ai_broker", "nori_broker_migrator"):
            raise RuntimeError("브로커 전용 DB와 마이그레이션 역할이 필요합니다")
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(814126445)")
        connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS broker")
        context.configure(connection=connection, version_table_schema="broker")
        context.run_migrations()

engine.dispose()
