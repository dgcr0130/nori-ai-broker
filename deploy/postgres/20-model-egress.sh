#!/bin/sh
set -eu

# 1단계 DB에는 관리자가 이 스크립트를 2단계 마이그레이션 전에 실행합니다.
NORI_BROKER_EGRESS_INIT_PASSWORD=
secret_file="${NORI_BROKER_EGRESS_PASSWORD_FILE:-/run/secrets/model-egress-password}"
if [ -r "$secret_file" ]; then
    NORI_BROKER_EGRESS_INIT_PASSWORD="$(cat "$secret_file")"
fi
export NORI_BROKER_EGRESS_INIT_PASSWORD
psql --no-psqlrc --set ON_ERROR_STOP=1 --username "${POSTGRES_USER:-postgres}" --dbname nori_ai_broker <<'SQL'
\getenv egress_password NORI_BROKER_EGRESS_INIT_PASSWORD
SET password_encryption = 'scram-sha-256';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nori_broker_egress') THEN
        CREATE ROLE nori_broker_egress NOLOGIN NOSUPERUSER NOINHERIT NOCREATEDB NOCREATEROLE;
    END IF;
END $$;
SELECT length(:'egress_password') >= 32 AS set_password \gset
\if :set_password
ALTER ROLE nori_broker_egress LOGIN PASSWORD :'egress_password';
\endif
GRANT CONNECT ON DATABASE nori_ai_broker TO nori_broker_egress;
SELECT to_regprocedure('broker.grant_model_egress()') IS NOT NULL AS has_dispatch_schema \gset
\if :has_dispatch_schema
SELECT broker.grant_model_egress();
\endif
SELECT to_regclass('broker.workflow_model_approval') IS NOT NULL AS has_workflow_schema \gset
\if :has_workflow_schema
GRANT SELECT ON broker.workflow_model_approval TO nori_broker_egress;
\endif
SELECT to_regclass('broker.rag_model_approval') IS NOT NULL AS has_knowledge_schema \gset
\if :has_knowledge_schema
GRANT UPDATE (rag_usage) ON broker.model_call TO nori_broker_egress;
GRANT SELECT ON broker.rag_state, broker.rag_object, broker.rag_index,
    broker.rag_job_index, broker.rag_ingest, broker.rag_model_approval TO nori_broker_egress;
\endif
SQL
unset NORI_BROKER_EGRESS_INIT_PASSWORD
