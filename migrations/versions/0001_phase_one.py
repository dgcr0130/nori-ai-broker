from alembic import op

revision = "0001_phase_one"
broker_tables = {
    "registration_revision", "admission_gate", "conversation", "message", "job", "reservation",
    "admission", "job_event", "audit_event",
}
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE broker.registration_revision (
            revision varchar(128) PRIMARY KEY,
            fingerprint varchar(64) NOT NULL
        );

        CREATE TABLE broker.admission_gate (
            id boolean PRIMARY KEY CHECK (id)
        );
        INSERT INTO broker.admission_gate (id) VALUES (true);

        CREATE TABLE broker.conversation (
            id uuid PRIMARY KEY,
            owner_system varchar(64) NOT NULL,
            owner_subject varchar(64) NOT NULL,
            created_at timestamptz NOT NULL,
            updated_at timestamptz NOT NULL,
            status text NOT NULL DEFAULT 'ACTIVE' CHECK (status = 'ACTIVE'),
            UNIQUE (id, owner_system, owner_subject)
        );
        CREATE INDEX conversation_owner_page
            ON broker.conversation (owner_system, owner_subject, updated_at DESC, id DESC);

        CREATE TABLE broker.message (
            id uuid PRIMARY KEY,
            conversation_id uuid NOT NULL REFERENCES broker.conversation ON DELETE CASCADE,
            seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
            role text NOT NULL CHECK (role IN ('user', 'assistant')),
            content text NOT NULL,
            response_job_id uuid UNIQUE,
            UNIQUE (id, conversation_id),
            CHECK ((role = 'assistant') = (response_job_id IS NOT NULL))
        );
        CREATE INDEX message_conversation_order ON broker.message (conversation_id, seq);

        CREATE TABLE broker.job (
            id uuid PRIMARY KEY,
            conversation_id uuid NOT NULL,
            owner_system varchar(64) NOT NULL,
            owner_subject varchar(64) NOT NULL,
            request_message_id uuid NOT NULL UNIQUE,
            path text NOT NULL,
            request_fields jsonb NOT NULL,
            revision varchar(128) NOT NULL REFERENCES broker.registration_revision,
            permission_digest varchar(64) NOT NULL,
            delegation varchar(128) NOT NULL,
            status text NOT NULL DEFAULT 'QUEUED'
                CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'PARTIAL', 'FAILED', 'CANCELLED', 'TIMED_OUT')),
            attempt bigint NOT NULL DEFAULT 0 CHECK (attempt >= 0),
            event_seq bigint NOT NULL DEFAULT 0 CHECK (event_seq >= 0),
            created_at timestamptz NOT NULL,
            starts_by timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            terminal_at timestamptz,
            result jsonb,
            result_dependencies jsonb NOT NULL DEFAULT '{}',
            UNIQUE (id, conversation_id),
            UNIQUE (id, owner_system),
            FOREIGN KEY (conversation_id, owner_system, owner_subject)
                REFERENCES broker.conversation (id, owner_system, owner_subject) ON DELETE CASCADE,
            FOREIGN KEY (request_message_id, conversation_id)
                REFERENCES broker.message (id, conversation_id) DEFERRABLE INITIALLY DEFERRED,
            CHECK (created_at < starts_by AND starts_by <= expires_at),
            CHECK ((status IN ('QUEUED', 'RUNNING')) = (terminal_at IS NULL)),
            CHECK ((status IN ('QUEUED', 'RUNNING', 'CANCELLED')) = (result IS NULL))
        );
        CREATE INDEX job_conversation_active ON broker.job (conversation_id)
            WHERE status IN ('QUEUED', 'RUNNING');
        CREATE INDEX job_queued_due ON broker.job (starts_by, id) WHERE status = 'QUEUED';
        CREATE INDEX job_running_due ON broker.job (expires_at, id) WHERE status = 'RUNNING';

        ALTER TABLE broker.message ADD CONSTRAINT message_response_job
            FOREIGN KEY (response_job_id, conversation_id)
            REFERENCES broker.job (id, conversation_id) DEFERRABLE INITIALLY DEFERRED;

        CREATE TABLE broker.reservation (
            job_id uuid PRIMARY KEY,
            owner_system varchar(64) NOT NULL,
            reserved_at timestamptz NOT NULL,
            released_at timestamptz,
            FOREIGN KEY (job_id, owner_system) REFERENCES broker.job (id, owner_system) ON DELETE CASCADE,
            CHECK (released_at IS NULL OR reserved_at <= released_at)
        );
        CREATE INDEX reservation_active ON broker.reservation (owner_system) WHERE released_at IS NULL;

        -- 대화 삭제 중이나 삭제 뒤에도 이미 사용한 키의 재접수를 막습니다.
        CREATE TABLE broker.admission (
            owner_system varchar(64) NOT NULL,
            owner_subject varchar(64) NOT NULL,
            key_digest bytea NOT NULL,
            request_digest bytea NOT NULL,
            job_id uuid NOT NULL UNIQUE,
            conversation_id uuid NOT NULL,
            message_id uuid NOT NULL,
            queue_position integer NOT NULL CHECK (queue_position > 0),
            accepted_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            PRIMARY KEY (owner_system, owner_subject, key_digest)
        );

        CREATE TABLE broker.job_event (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            job_id uuid NOT NULL REFERENCES broker.job ON DELETE CASCADE,
            seq bigint NOT NULL,
            type text NOT NULL CHECK (type IN
                ('job.queued', 'job.started', 'tool.started', 'tool.completed',
                 'job.completed', 'job.partial', 'job.failed', 'job.cancelled')),
            payload jsonb NOT NULL,
            external_suppressed boolean NOT NULL DEFAULT false,
            UNIQUE (job_id, seq)
        );
        CREATE INDEX job_event_replay ON broker.job_event (job_id, id);

        CREATE TABLE broker.audit_event (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            event_type text NOT NULL CHECK (event_type IN ('AUTH_REJECTED','API_REQUEST','JOB_ACCEPTED','JOB_TERMINAL')),
            request_id uuid,
            owner_system varchar(64),
            owner_subject varchar(64),
            job_id uuid,
            reason text,
            http_status integer CHECK (http_status IS NULL OR http_status IN (401, 403)),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );

        REVOKE ALL ON SCHEMA broker FROM PUBLIC;
    """)
    if op.get_context().config.attributes["dedicated_roles"]:
        op.execute("""
            GRANT USAGE ON SCHEMA broker TO nori_broker_app;
            GRANT SELECT ON broker.alembic_version TO nori_broker_app;
            GRANT SELECT, INSERT ON broker.registration_revision, broker.admission TO nori_broker_app;
            GRANT SELECT, UPDATE ON broker.admission_gate TO nori_broker_app;
            GRANT SELECT, INSERT, UPDATE, DELETE ON broker.conversation TO nori_broker_app;
            GRANT SELECT, INSERT ON broker.message, broker.job_event TO nori_broker_app;
            GRANT SELECT, INSERT, UPDATE ON broker.job, broker.reservation TO nori_broker_app;
            GRANT INSERT ON broker.audit_event TO nori_broker_app;
            GRANT USAGE ON ALL SEQUENCES IN SCHEMA broker TO nori_broker_app;
        """)


def downgrade():
    raise RuntimeError("접수·감사 기록 보존을 위해 되돌리기는 배포에서 처리합니다")
