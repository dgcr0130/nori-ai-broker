from alembic import op

revision = "0007_system_revision"
broker_tables = {"system_revision"}
down_revision = "0006_answers"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE broker.system_revision (
            system_id varchar(64) NOT NULL,
            revision varchar(128) NOT NULL,
            fingerprint varchar(64) NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (system_id, revision)
        );
        -- 기존 Job 라벨을 유지해 저장 결과와 이력을 보존합니다.
        INSERT INTO broker.system_revision (system_id, revision, fingerprint)
        SELECT DISTINCT j.owner_system, j.revision, r.fingerprint
          FROM broker.job j JOIN broker.registration_revision r ON r.revision = j.revision;
        ALTER TABLE broker.job DROP CONSTRAINT job_revision_fkey;
        ALTER TABLE broker.job ADD CONSTRAINT job_system_revision_fkey
            FOREIGN KEY (owner_system, revision) REFERENCES broker.system_revision (system_id, revision);
    """)
    if op.get_context().config.attributes["dedicated_roles"]:
        op.execute("""
            GRANT SELECT, INSERT ON broker.system_revision TO nori_broker_app;
            GRANT SELECT ON broker.model_fence TO nori_broker_app;
        """)


def downgrade():
    raise RuntimeError("시스템별 등록 판본 이력 보존을 위해 되돌리기는 배포에서 처리합니다")
