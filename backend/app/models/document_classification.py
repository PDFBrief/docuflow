"""Optional display-only classification, independent of document readiness and vectors."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB
from app.database import Base


class DocumentClassificationRun(Base):
    __tablename__ = 'document_classification_runs'
    version_id = sa.Column(UUID(as_uuid=True), sa.ForeignKey('document_versions.id', ondelete='CASCADE'), primary_key=True)
    signature = sa.Column(sa.String(64), nullable=False)
    status = sa.Column(sa.String(20), nullable=False)
    result = sa.Column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    error = sa.Column(sa.Text)
