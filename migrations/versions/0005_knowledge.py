from alembic import op

revision = "0005_knowledge"
broker_tables = {
    "rag_state", "rag_object", "rag_document", "rag_rejection", "rag_index", "rag_vector",
    "rag_input", "rag_ingest", "rag_runtime_switch", "rag_job_index", "rag_model_approval",
}
broker_routines = {("publish_rag_runtime", "text")}
down_revision = "0004_workflow"


def upgrade():
    op.execute("""
        ALTER TABLE broker.model_call ADD COLUMN rag_usage jsonb;
        CREATE TABLE broker.rag_state (
            system_id text PRIMARY KEY,
            generation bigint NOT NULL DEFAULT 0,
            active_index uuid,
            policy jsonb NOT NULL,
            registration_revision text NOT NULL
        );
        CREATE TABLE broker.rag_object (
            system_id text NOT NULL REFERENCES broker.rag_state,
            bucket text NOT NULL,
            object_key text NOT NULL,
            official_revision varchar(64),
            official_source_version text,
            acl_revision bigint NOT NULL DEFAULT 1,
            PRIMARY KEY (system_id, bucket, object_key)
        );
        CREATE TABLE broker.rag_document (
            system_id text NOT NULL,
            bucket text NOT NULL,
            object_key text NOT NULL,
            revision varchar(64) NOT NULL CHECK (revision ~ '^[0-9a-f]{64}$'),
            source_version text NOT NULL,
            mask_version text NOT NULL,
            inspection jsonb NOT NULL,
            title text NOT NULL,
            parents jsonb NOT NULL,
            PRIMARY KEY (system_id, bucket, object_key, revision, source_version),
            FOREIGN KEY (system_id, bucket, object_key) REFERENCES broker.rag_object
        );
        CREATE TABLE broker.rag_rejection (
            system_id text NOT NULL,
            bucket text NOT NULL,
            object_key text NOT NULL,
            revision varchar(64),
            source_version text,
            line integer NOT NULL CHECK (line > 0),
            reason text NOT NULL,
            observed_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE broker.rag_index (
            id uuid PRIMARY KEY,
            system_id text NOT NULL REFERENCES broker.rag_state,
            base_generation bigint NOT NULL,
            runtime_revision text NOT NULL,
            space varchar(64) NOT NULL,
            dimension integer NOT NULL CHECK (dimension > 0),
            documents jsonb NOT NULL,
            status text NOT NULL CHECK (status IN ('PENDING','ACTIVE','RETIRED','FAILED')),
            approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            finished_at timestamptz,
            failure text
        );
        CREATE UNIQUE INDEX rag_pending_per_system ON broker.rag_index (system_id) WHERE status = 'PENDING';
        CREATE TABLE broker.rag_vector (
            system_id text NOT NULL REFERENCES broker.rag_state,
            space varchar(64) NOT NULL,
            input_hash varchar(64) NOT NULL,
            vector double precision[] NOT NULL,
            PRIMARY KEY (system_id, space, input_hash)
        );
        CREATE TABLE broker.rag_input (
            index_id uuid NOT NULL REFERENCES broker.rag_index,
            input_hash varchar(64) NOT NULL,
            text_masked text NOT NULL,
            PRIMARY KEY (index_id, input_hash)
        );
        CREATE TABLE broker.rag_ingest (
            call_id uuid PRIMARY KEY,
            index_id uuid NOT NULL REFERENCES broker.rag_index,
            inputs text[] NOT NULL CHECK (cardinality(inputs) > 0),
            completed boolean NOT NULL DEFAULT false
        );
        CREATE TABLE broker.rag_runtime_switch (
            revision text PRIMARY KEY,
            prior_revision text NOT NULL,
            required_systems text[] NOT NULL CHECK (cardinality(required_systems) > 0)
        );
        CREATE TABLE broker.rag_job_index (
            job_id uuid PRIMARY KEY REFERENCES broker.job ON DELETE CASCADE,
            index_id uuid NOT NULL REFERENCES broker.rag_index
        );
        CREATE TABLE broker.rag_model_approval (
            call_id uuid NOT NULL,
            attempt integer NOT NULL,
            generation bigint NOT NULL,
            dependencies jsonb NOT NULL,
            PRIMARY KEY (call_id, attempt),
            FOREIGN KEY (call_id, attempt) REFERENCES broker.workflow_model_approval ON DELETE CASCADE
        );
        CREATE FUNCTION broker.publish_rag_runtime(target text) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE selected broker.rag_runtime_switch%ROWTYPE;
        BEGIN
            SELECT * INTO selected FROM broker.rag_runtime_switch WHERE revision = target;
            IF NOT FOUND OR NOT EXISTS (
                SELECT 1 FROM broker.admission_gate WHERE id AND runtime_revision = selected.prior_revision FOR UPDATE
            ) OR EXISTS (
                SELECT 1 FROM unnest(selected.required_systems) AS requested(system_id)
                WHERE NOT EXISTS (
                    SELECT 1 FROM broker.rag_state s JOIN broker.rag_index i ON i.id = s.active_index
                    WHERE s.system_id = requested.system_id AND i.system_id = s.system_id
                      AND i.status = 'ACTIVE' AND i.runtime_revision = target
                      AND NOT EXISTS (
                        SELECT 1 FROM broker.rag_input p WHERE p.index_id = i.id AND NOT EXISTS (
                            SELECT 1 FROM broker.rag_vector v WHERE
                                (v.system_id, v.space, v.input_hash) = (i.system_id, i.space, p.input_hash)
                        )
                      )
                )
            ) THEN
                RETURN false;
            END IF;
            UPDATE broker.admission_gate SET runtime_revision = target
            WHERE id AND runtime_revision = selected.prior_revision;
            RETURN FOUND;
        END $$;
        REVOKE ALL ON FUNCTION broker.publish_rag_runtime(text) FROM PUBLIC;
    """)
    if op.get_context().config.attributes["dedicated_roles"]:
        op.execute("""
            GRANT EXECUTE ON FUNCTION broker.publish_rag_runtime(text) TO nori_broker_app;
            GRANT SELECT ON broker.rag_state, broker.rag_object, broker.rag_document, broker.rag_index,
                broker.rag_vector, broker.rag_input, broker.rag_ingest, broker.rag_runtime_switch TO nori_broker_app;
            GRANT INSERT, UPDATE ON broker.rag_ingest, broker.rag_vector TO nori_broker_app;
            GRANT UPDATE (generation, active_index) ON broker.rag_state TO nori_broker_app;
            GRANT UPDATE (status, finished_at, failure) ON broker.rag_index TO nori_broker_app;
            GRANT UPDATE (official_revision, official_source_version, acl_revision) ON broker.rag_object TO nori_broker_app;
            GRANT SELECT, INSERT ON broker.rag_job_index, broker.rag_model_approval TO nori_broker_app;
            DO $$
            BEGIN
                IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'nori_broker_egress') THEN
                    GRANT UPDATE (rag_usage) ON broker.model_call TO nori_broker_egress;
                    GRANT SELECT ON broker.rag_state, broker.rag_object, broker.rag_index,
                        broker.rag_job_index, broker.rag_ingest, broker.rag_model_approval TO nori_broker_egress;
                END IF;
            END $$;
        """)


def downgrade():
    raise RuntimeError("문서 판본과 철회 이력 보존을 위해 되돌리기는 배포에서 처리합니다")
