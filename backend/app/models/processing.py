import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from app.database import Base
from app.models.common import Timestamps, uuid_pk


class ProcessingJob(Timestamps, Base):
    __tablename__ = "processing_jobs"
    id = uuid_pk()
    owner_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    version_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    stage = sa.Column(sa.String(24), nullable=False)
    pipeline_version = sa.Column(sa.String(128), nullable=False)
    status = sa.Column(sa.String(24), nullable=False, server_default="queued")
    priority = sa.Column(sa.Integer, nullable=False, server_default="0")
    attempt = sa.Column(sa.Integer, nullable=False, server_default="0")
    max_attempts = sa.Column(sa.Integer, nullable=False, server_default="3")
    available_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    locked_by = sa.Column(sa.String(128))
    locked_at = sa.Column(sa.DateTime(timezone=True))
    lease_expires_at = sa.Column(sa.DateTime(timezone=True))
    cancel_requested = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    started_at = sa.Column(sa.DateTime(timezone=True))
    finished_at = sa.Column(sa.DateTime(timezone=True))
    result = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    error_message = sa.Column(sa.Text)
    __table_args__ = (
        sa.UniqueConstraint(
            "version_id",
            "stage",
            "pipeline_version",
            name="uq_processing_jobs_version_stage_pipeline",
        ),
        sa.CheckConstraint(
            "stage IN ('download','extract','ocr','classify','embed','export')",
            name="stage",
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','completed','failed','cancelled')",
            name="status",
        ),
        sa.CheckConstraint(
            "attempt >= 0 AND max_attempts > 0 AND attempt <= max_attempts",
            name="attempts",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR (locked_by IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="running_lease",
        ),
        sa.Index(
            "ix_processing_jobs_ready",
            "priority",
            "available_at",
            postgresql_where=sa.text("status = 'queued'"),
        ),
        sa.Index(
            "ix_processing_jobs_lease",
            "lease_expires_at",
            postgresql_where=sa.text("status = 'running'"),
        ),
        {"comment": "비동기 문서 작업. 중복 방지·재시도·워커 임대·취소·단계별 복구."},
    )


class ProcessingEvent(Base):
    __tablename__ = "processing_events"
    id = sa.Column(sa.BigInteger, sa.Identity(), primary_key=True)
    job_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("processing_jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type = sa.Column(sa.String(64), nullable=False)
    level = sa.Column(sa.String(10), nullable=False, server_default="info")
    message = sa.Column(sa.Text, nullable=False, server_default="")
    event_data = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.CheckConstraint("level IN ('debug','info','warning','error')", name="level"),
        {
            "comment": "작업 진행·오류 로그. 전체 OCR 본문이나 비밀정보를 로그에 복사하지 않음."
        },
    )
