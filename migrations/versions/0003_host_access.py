from alembic import op

revision = "0003_host_access"
broker_tables = {"host_query"}
down_revision = "0002_model_dispatch"


def upgrade():
    op.execute("""
        ALTER TABLE broker.job ADD COLUMN permission_codes jsonb NOT NULL DEFAULT '[]';
        CREATE TABLE broker.host_query (
            boundary_id uuid PRIMARY KEY,
            job_id uuid NOT NULL REFERENCES broker.job(id) ON DELETE CASCADE,
            attempt integer NOT NULL CHECK (attempt > 0),
            ownership bigint NOT NULL,
            tool_id varchar(128) NOT NULL,
            input_digest varchar(64) NOT NULL CHECK (input_digest ~ '^[0-9a-f]{64}$'),
            deadline timestamptz NOT NULL,
            approval_id uuid NOT NULL,
            state varchar(16) NOT NULL CHECK (state IN ('SENDING','COMPLETED','DISCARDED','REMOTE_UNKNOWN')),
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            ended_at timestamptz
        );
    """)
    if op.get_context().config.attributes["dedicated_roles"]:
        op.execute("""
            GRANT SELECT, INSERT ON broker.host_query TO nori_broker_app;
            GRANT UPDATE (state, ended_at) ON broker.host_query TO nori_broker_app;
        """)


def downgrade():
    op.execute("DROP TABLE broker.host_query; ALTER TABLE broker.job DROP COLUMN permission_codes")
