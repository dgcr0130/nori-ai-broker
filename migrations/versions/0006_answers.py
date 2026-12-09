from alembic import op

revision = "0006_answers"
broker_tables = {
    "answer_snapshot", "answer_diagnostic", "answer_feedback", "answer_review",
    "answer_review_artifact",
}
broker_routines = {("revoke_review_artifacts", ""), ("read_job_audit", "uuid, text, text")}
broker_triggers = {("rag_object", "revoke_review_artifacts", "revoke_review_artifacts", True)}
down_revision = "0005_knowledge"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE broker.answer_snapshot (
            job_id uuid PRIMARY KEY,
            owner_system text NOT NULL,
            owner_subject text NOT NULL,
            registration_revision text NOT NULL,
            attempt integer NOT NULL,
            body jsonb NOT NULL,
            digest text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE TABLE broker.answer_diagnostic (
            job_id uuid PRIMARY KEY REFERENCES broker.job(id) ON DELETE CASCADE,
            detail jsonb NOT NULL
        );
        CREATE TABLE broker.answer_feedback (
            id uuid PRIMARY KEY,
            job_id uuid NOT NULL UNIQUE REFERENCES broker.answer_snapshot(job_id),
            rating text NOT NULL CHECK (rating IN ('UP','DOWN')),
            comment text NOT NULL,
            state text NOT NULL CHECK (state IN ('OPEN','RESOLVED','REJECTED')),
            version integer NOT NULL CHECK (version >= 1),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX answer_feedback_list ON broker.answer_feedback (state, created_at, id);
        CREATE TABLE broker.answer_review (
            feedback_id uuid NOT NULL REFERENCES broker.answer_feedback(id),
            version integer NOT NULL,
            reviewer text NOT NULL,
            cause text NOT NULL CHECK (cause IN ('DOCUMENT','RETRIEVAL','ANSWER','REJECT')),
            action jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (feedback_id, version)
        );
        CREATE TABLE broker.answer_review_artifact (
            feedback_id uuid NOT NULL,
            version integer NOT NULL,
            active boolean NOT NULL,
            documents jsonb NOT NULL,
            host_scopes jsonb NOT NULL,
            question_case jsonb NOT NULL,
            verified_answer jsonb,
            terms jsonb,
            PRIMARY KEY (feedback_id, version),
            FOREIGN KEY (feedback_id, version) REFERENCES broker.answer_review(feedback_id, version)
        );
        CREATE UNIQUE INDEX answer_review_artifact_active ON broker.answer_review_artifact (feedback_id) WHERE active;
        CREATE FUNCTION broker.revoke_review_artifacts() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, broker AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND NEW.official_revision IS NOT DISTINCT FROM OLD.official_revision
                    AND NEW.acl_revision IS NOT DISTINCT FROM OLD.acl_revision THEN
                RETURN NULL;
            END IF;
            UPDATE broker.answer_review_artifact r SET active = false
            FROM broker.answer_feedback f, broker.answer_snapshot s
            WHERE f.id = r.feedback_id AND s.job_id = f.job_id AND s.owner_system = OLD.system_id AND r.active
                AND r.documents @> jsonb_build_array(jsonb_build_object(
                    'bucket', OLD.bucket, 'objectKey', OLD.object_key,
                    'revision', OLD.official_revision, 'aclRevision', OLD.acl_revision));
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION broker.revoke_review_artifacts() FROM PUBLIC;
        CREATE TRIGGER revoke_review_artifacts AFTER UPDATE OF official_revision, acl_revision OR DELETE ON broker.rag_object
        FOR EACH ROW EXECUTE FUNCTION broker.revoke_review_artifacts();
        ALTER TABLE broker.audit_event DROP CONSTRAINT audit_event_event_type_check;
        ALTER TABLE broker.audit_event ADD CHECK (event_type IN (
            'AUTH_REJECTED', 'API_REQUEST', 'JOB_ACCEPTED', 'JOB_TERMINAL', 'REVIEW_RESOLVED'
        ));
        CREATE FUNCTION broker.read_job_audit(requested_job uuid, requested_system text, requested_subject text)
        RETURNS TABLE (event_type text, created_at timestamptz, status text, error text)
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, broker AS $$
            SELECT a.event_type, a.created_at, j.status::text, j.result->>'errorCode'
            FROM broker.audit_event a JOIN broker.job j ON a.job_id = j.id
            WHERE j.id = requested_job AND j.owner_system = requested_system AND j.owner_subject = requested_subject
              AND a.owner_system = j.owner_system AND a.owner_subject = j.owner_subject
              AND a.created_at > clock_timestamp() - interval '90 days'
              AND a.event_type IN ('JOB_ACCEPTED','JOB_TERMINAL')
            ORDER BY a.id
        $$;
        REVOKE ALL ON FUNCTION broker.read_job_audit(uuid, text, text) FROM PUBLIC;
    """)
    if op.get_context().config.attributes["dedicated_roles"]:
        op.execute("""
            GRANT EXECUTE ON FUNCTION broker.read_job_audit(uuid, text, text) TO nori_broker_app;
            GRANT SELECT, INSERT ON broker.answer_snapshot, broker.answer_review, broker.answer_diagnostic TO nori_broker_app;
            GRANT SELECT, INSERT, UPDATE ON broker.answer_feedback, broker.answer_review_artifact TO nori_broker_app;
        """)


def downgrade():
    raise RuntimeError("답변·검토 이력을 보존하는 배포 절차가 필요합니다")
