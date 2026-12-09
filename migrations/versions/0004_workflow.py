from alembic import op

revision = "0004_workflow"
broker_tables = {"workflow_model_approval"}
down_revision = "0003_host_access"


def upgrade():
    op.execute("""
        CREATE TABLE broker.workflow_model_approval (
            call_id uuid NOT NULL,
            attempt integer NOT NULL,
            ownership bigint NOT NULL,
            input_digest varchar(64) NOT NULL CHECK (input_digest ~ '^[0-9a-f]{64}$'),
            scopes_digest varchar(64) NOT NULL CHECK (scopes_digest ~ '^[0-9a-f]{64}$'),
            expires_at timestamptz NOT NULL,
            decision_id uuid,
            policy_revision bigint,
            approved boolean NOT NULL DEFAULT false,
            PRIMARY KEY (call_id, attempt),
            FOREIGN KEY (call_id, attempt) REFERENCES broker.model_call ON DELETE CASCADE,
            CHECK ((decision_id IS NULL) = (policy_revision IS NULL)),
            CHECK (decision_id IS NULL OR approved)
        );
        ALTER TABLE broker.host_query ADD COLUMN result jsonb;
    """)
    if op.get_context().config.attributes["dedicated_roles"]:
        op.execute("""
            GRANT SELECT, INSERT ON broker.workflow_model_approval TO nori_broker_app;
            GRANT UPDATE (decision_id, policy_revision, approved) ON broker.workflow_model_approval TO nori_broker_app;
            DO $$
            BEGIN
                IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'nori_broker_egress') THEN
                    GRANT SELECT ON broker.workflow_model_approval TO nori_broker_egress;
                END IF;
            END $$;
            GRANT UPDATE (result) ON broker.host_query TO nori_broker_app;
        """)


def downgrade():
    op.execute("ALTER TABLE broker.host_query DROP COLUMN result; DROP TABLE broker.workflow_model_approval")
