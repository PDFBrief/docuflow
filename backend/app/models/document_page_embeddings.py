"""Optional page-summary vectors; importing this module does not create tables."""

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import UUID

from app.models.documents import DocumentVersion
from app.models.vectors import vector_metadata

document_page_embeddings = sa.Table(
    "document_page_embeddings",
    vector_metadata,
    sa.Column("version_id", UUID(as_uuid=True), primary_key=True),
    sa.Column("page_number", sa.Integer, primary_key=True),
    sa.Column("page_text", sa.Text, nullable=False),
    sa.Column("content_hash", sa.String(64), nullable=False),
    sa.Column("summary", sa.Text, nullable=False),
    sa.Column("summary_model", sa.String(128), nullable=False),
    sa.Column("embedding_model", sa.String(128), nullable=False),
    sa.Column("dimensions", sa.Integer, nullable=False),
    sa.Column("embedding", Vector(), nullable=False),
    sa.Column("summary_seconds", sa.Float, nullable=False),
    sa.Column("embedding_seconds", sa.Float, nullable=False),
    sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.Column(
        "updated_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    ),
    sa.ForeignKeyConstraint(
        ["version_id"],
        [DocumentVersion.__table__.c.id],
        ondelete="CASCADE",
        name="fk_document_page_embeddings_version",
    ),
    sa.CheckConstraint("page_number > 0", name="page_number_positive"),
    sa.CheckConstraint("length(trim(page_text)) > 0", name="page_text_not_empty"),
    sa.CheckConstraint("length(trim(summary)) > 0", name="summary_not_empty"),
    sa.CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="content_hash"),
    sa.CheckConstraint("dimensions BETWEEN 1 AND 16000", name="dimensions"),
    sa.CheckConstraint("vector_dims(embedding) = dimensions", name="vector_dimensions"),
    sa.CheckConstraint(
        "summary_seconds >= 0 AND embedding_seconds >= 0", name="durations"
    ),
    comment=(
        "문서 버전·페이지를 복합 기본키로 식별하는 페이지별 LLM 요약 임베딩. "
        "document_blocks 원문을 block_index 순서로 결합해 요약한 결과를 저장."
    ),
)
