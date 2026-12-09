from alembic import op

revision = "0002_model_dispatch"
broker_tables = {
    "runtime_revision", "runtime_change", "runtime_revocation", "model_group", "model_fence",
    "model_identity", "scheduler_turn", "job_stage", "model_call",
}
broker_role_routines = {("protect_model_attempt", ""), ("grant_model_egress", "")}
broker_role_triggers = {("model_call", "protect_model_attempt", "protect_model_attempt", True)}
down_revision = "0001_phase_one"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE broker.runtime_revision (
            revision varchar(128) PRIMARY KEY,
            config jsonb NOT NULL,
            fingerprint varchar(64) NOT NULL,
            evidence jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        ALTER TABLE broker.admission_gate ADD COLUMN runtime_revision varchar(128)
            REFERENCES broker.runtime_revision;
        CREATE TABLE broker.runtime_change (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            revision varchar(128),
            accepted boolean NOT NULL,
            reason text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE broker.runtime_revocation (
            kind text NOT NULL CHECK (kind IN ('system','credential')),
            value text NOT NULL,
            revoked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (kind, value)
        );
        CREATE TABLE broker.model_group (
            id text PRIMARY KEY,
            authority jsonb NOT NULL,
            generation bigint NOT NULL DEFAULT 1 CHECK (generation > 0),
            fencing boolean NOT NULL DEFAULT false,
            user_streak integer NOT NULL DEFAULT 0 CHECK (user_streak >= 0),
            embedding_turn boolean NOT NULL DEFAULT false
        );
        CREATE TABLE broker.model_fence (
            group_id text NOT NULL REFERENCES broker.model_group,
            generation bigint NOT NULL,
            last_accept_at timestamptz NOT NULL,
            effective_at timestamptz NOT NULL,
            proof jsonb NOT NULL,
            PRIMARY KEY (group_id, generation),
            CHECK (last_accept_at <= effective_at)
        );
        CREATE TABLE broker.model_identity (
            kind text NOT NULL CHECK (kind IN ('endpoint', 'pool', 'physical')),
            id text NOT NULL,
            binding jsonb NOT NULL,
            PRIMARY KEY (kind, id),
            UNIQUE (kind, binding)
        );
        CREATE SEQUENCE broker.scheduler_order;
        CREATE TABLE broker.scheduler_turn (
            scope text NOT NULL,
            actor text NOT NULL,
            last_turn bigint NOT NULL,
            PRIMARY KEY (scope, actor)
        );

        ALTER TABLE broker.reservation ADD COLUMN slot text NOT NULL DEFAULT 'WAITING'
            CHECK (slot IN ('RUNNING', 'WAITING'));
        CREATE INDEX reservation_slot ON broker.reservation (slot, owner_system) WHERE released_at IS NULL;
        ALTER TABLE broker.job
            ADD COLUMN runtime_revision varchar(128) REFERENCES broker.runtime_revision,
            ADD COLUMN started_at timestamptz,
            ADD COLUMN admission_order bigint,
            ADD COLUMN worker_id uuid,
            ADD COLUMN ownership bigint NOT NULL DEFAULT 0 CHECK (ownership >= 0),
            ADD COLUMN lease_until timestamptz,
            ADD COLUMN calls_used integer NOT NULL DEFAULT 0 CHECK (calls_used >= 0);

        UPDATE broker.job j SET admission_order = m.seq FROM broker.message m WHERE m.id = j.request_message_id;
        ALTER TABLE broker.job ALTER COLUMN admission_order SET NOT NULL;
        CREATE INDEX job_conversation_dispatch ON broker.job (conversation_id, admission_order)
            WHERE status IN ('QUEUED','RUNNING');
        UPDATE broker.job SET started_at = created_at WHERE status = 'RUNNING';

        CREATE TABLE broker.job_stage (
            job_id uuid NOT NULL REFERENCES broker.job ON DELETE CASCADE,
            stage text NOT NULL,
            role text NOT NULL CHECK (role IN ('local','classification','writing','query_embedding','ingest_embedding','preparation')),
            input jsonb NOT NULL,
            result jsonb,
            state text NOT NULL DEFAULT 'PENDING'
                CHECK (state IN ('PENDING','RUNNING','CONFIRMED','FAILED')),
            PRIMARY KEY (job_id, stage)
        );
        CREATE TABLE broker.model_call (
            call_id uuid NOT NULL,
            attempt integer NOT NULL DEFAULT 1 CHECK (attempt > 0),
            job_id uuid REFERENCES broker.job ON DELETE SET NULL,
            stage text NOT NULL,
            owner_system varchar(64) NOT NULL,
            owner_subject varchar(64),
            revision varchar(128) NOT NULL REFERENCES broker.runtime_revision,
            role text NOT NULL CHECK (role IN ('classification','writing','query_embedding','ingest_embedding','preparation')),
            input jsonb NOT NULL,
            deadline timestamptz NOT NULL,
            state text NOT NULL DEFAULT 'PENDING'
                CHECK (state IN ('PENDING','RESERVED','CONSUMED','UNCERTAIN','COMPLETED','NOT_SENT')),
            profile text,
            endpoint text,
            pool_id text,
            group_id text REFERENCES broker.model_group,
            generation bigint,
            ownership bigint,
            dispatch_until timestamptz,
            payload jsonb,
            digest varchar(64),
            route_reason jsonb,
            reserved_at timestamptz,
            consumed_at timestamptz,
            dispatch_credential text,
            released_at timestamptz,
            receipt jsonb,
            response jsonb,
            error text,
            ordinal bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
            PRIMARY KEY (call_id, attempt),
            CHECK ((reserved_at IS NULL) = (group_id IS NULL))
        );
        CREATE INDEX model_call_job ON broker.model_call (job_id, stage, attempt DESC);
        CREATE INDEX model_call_pending ON broker.model_call (role, ordinal) WHERE state = 'PENDING';
        CREATE INDEX model_call_capacity ON broker.model_call (group_id, pool_id, endpoint)
            WHERE reserved_at IS NOT NULL AND released_at IS NULL;

    """)
    if op.get_context().config.attributes["dedicated_roles"]:
        op.execute("""
            REVOKE UPDATE ON broker.admission_gate FROM nori_broker_app;
            GRANT UPDATE (id) ON broker.admission_gate TO nori_broker_app;
            GRANT SELECT ON broker.runtime_revision, broker.runtime_revocation, broker.model_identity TO nori_broker_app;
            GRANT SELECT, INSERT, UPDATE ON broker.scheduler_turn, broker.job_stage, broker.model_call TO nori_broker_app;
            GRANT SELECT ON broker.model_group TO nori_broker_app;
            GRANT UPDATE (user_streak, embedding_turn) ON broker.model_group TO nori_broker_app;
            GRANT USAGE ON ALL SEQUENCES IN SCHEMA broker TO nori_broker_app;

            REVOKE UPDATE, INSERT ON broker.model_call FROM nori_broker_app;
            GRANT INSERT (call_id, attempt, job_id, stage, owner_system, owner_subject, revision, role, input, deadline)
                ON broker.model_call TO nori_broker_app;
            GRANT UPDATE (state, profile, endpoint, pool_id, group_id, generation, ownership, dispatch_until,
                          payload, digest, route_reason, reserved_at, released_at, error)
                ON broker.model_call TO nori_broker_app;

            CREATE FUNCTION broker.protect_model_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF current_user = 'nori_broker_app' THEN
                    IF NEW.state IN ('CONSUMED','COMPLETED') OR (
                        OLD.state IN ('CONSUMED','UNCERTAIN','COMPLETED') AND (
                            NEW.state <> 'UNCERTAIN' OR NEW.released_at IS DISTINCT FROM OLD.released_at
                            OR ROW(NEW.profile,NEW.endpoint,NEW.pool_id,NEW.group_id,NEW.generation,
                                   NEW.ownership,NEW.payload,NEW.digest,NEW.dispatch_until,NEW.reserved_at)
                            IS DISTINCT FROM
                               ROW(OLD.profile,OLD.endpoint,OLD.pool_id,OLD.group_id,OLD.generation,
                                   OLD.ownership,OLD.payload,OLD.digest,OLD.dispatch_until,OLD.reserved_at)
                        )
                    ) THEN
                        RAISE EXCEPTION '전용 집행기 승인 또는 수신 증거가 필요합니다';
                    END IF;
                END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER protect_model_attempt BEFORE UPDATE ON broker.model_call
                FOR EACH ROW EXECUTE FUNCTION broker.protect_model_attempt();

            CREATE FUNCTION broker.grant_model_egress() RETURNS void
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'nori_broker_egress') THEN
                    GRANT USAGE ON SCHEMA broker TO nori_broker_egress;
                    GRANT SELECT ON broker.alembic_version, broker.runtime_revision, broker.runtime_revocation,
                        broker.job, broker.model_call, broker.model_group, broker.model_fence TO nori_broker_egress;
                    GRANT SELECT, UPDATE (id) ON broker.admission_gate TO nori_broker_egress;
                    GRANT UPDATE (state, consumed_at, dispatch_credential, released_at, receipt, response, error)
                        ON broker.model_call TO nori_broker_egress;
                    GRANT UPDATE (generation, fencing) ON broker.model_group TO nori_broker_egress;
                    GRANT INSERT ON broker.model_fence TO nori_broker_egress;
                END IF;
            END $$;
            REVOKE ALL ON FUNCTION broker.grant_model_egress() FROM PUBLIC;
            SELECT broker.grant_model_egress();
        """)


def downgrade():
    raise RuntimeError("모델 호출·송신 증거 보존을 위해 되돌리기는 배포에서 처리합니다")
