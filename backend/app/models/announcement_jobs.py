import sqlalchemy as sa
from app.database import Base


class AnnouncementEmbeddingJob(Base):
    __tablename__ = "announcement_embedding_jobs"
    announcement_id = sa.Column(
        sa.String(64),
        sa.ForeignKey("announcements.id", ondelete="CASCADE"),
        primary_key=True,
    )
    model_id = sa.Column(
        sa.String(100),
        sa.ForeignKey("embedding_models.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    content = sa.Column(sa.Text, nullable=False)
    content_hash = sa.Column(sa.String(64), nullable=False)
    status = sa.Column(sa.String(16), nullable=False, server_default="queued")
    attempts = sa.Column(sa.Integer, nullable=False, server_default="0")
    available_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    updated_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    error_message = sa.Column(sa.Text)
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('queued','running','completed','failed')", name="status"
        ),
        sa.CheckConstraint("attempts BETWEEN 0 AND 3", name="attempts"),
        sa.CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="content_hash"),
        sa.Index("ix_announcement_embedding_jobs_ready", "status", "available_at"),
    )
