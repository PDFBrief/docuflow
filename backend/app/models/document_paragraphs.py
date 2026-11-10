"""Raw overlapping paragraphs, separate from legacy block-level chunks."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB
from pgvector.sqlalchemy import Vector
from app.database import Base
from app.models.common import uuid_pk
from app.models.documents import DocumentVersion, DocumentBlock, EmbeddingModel
from app.models.vectors import vector_metadata


class DocumentParagraph(Base):
    __tablename__ = "document_paragraphs"
    id = uuid_pk()
    version_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    paragraph_index = sa.Column(sa.Integer, nullable=False)
    page_number = sa.Column(sa.Integer)
    content = sa.Column(sa.Text, nullable=False)
    embedding_text = sa.Column(sa.Text, nullable=False)
    input_hash = sa.Column(sa.String(64), nullable=False)
    chunking_signature = sa.Column(sa.String(64), nullable=False)
    context_metadata = sa.Column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    __table_args__ = (
        sa.UniqueConstraint(
            "version_id", "paragraph_index", name="uq_document_paragraphs_version_index"
        ),
        sa.UniqueConstraint(
            "id", "version_id", name="uq_document_paragraphs_id_version"
        ),
        sa.CheckConstraint(
            "paragraph_index >= 0 AND (page_number IS NULL OR page_number > 0)",
            name="position",
        ),
        sa.CheckConstraint(
            "length(trim(content)) > 0 AND length(trim(embedding_text)) > 0",
            name="nonempty",
        ),
        sa.Index("ix_document_paragraphs_version_id", "version_id"),
    )


class DocumentParagraphBlock(Base):
    __tablename__ = "document_paragraph_blocks"
    paragraph_id = sa.Column(UUID(as_uuid=True), primary_key=True)
    block_id = sa.Column(UUID(as_uuid=True), primary_key=True)
    version_id = sa.Column(UUID(as_uuid=True), nullable=False)
    source_order = sa.Column(sa.Integer, primary_key=True)
    source_start = sa.Column(sa.Integer, nullable=False)
    source_end = sa.Column(sa.Integer, nullable=False)
    source_role = sa.Column(sa.String(16), nullable=False)
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["paragraph_id", "version_id"],
            ["document_paragraphs.id", "document_paragraphs.version_id"],
            ondelete="CASCADE",
            name="fk_paragraph_blocks_paragraph_version",
        ),
        sa.ForeignKeyConstraint(
            ["block_id", "version_id"],
            ["document_blocks.id", "document_blocks.version_id"],
            ondelete="CASCADE",
            name="fk_paragraph_blocks_block_version",
        ),
        sa.CheckConstraint(
            "source_order >= 0 AND source_start >= 0 AND source_end > source_start",
            name="source_range",
        ),
        sa.CheckConstraint("source_role IN ('content','context')", name="source_role"),
    )


document_paragraph_embeddings = sa.Table(
    "document_paragraph_embeddings",
    vector_metadata,
    sa.Column("paragraph_id", UUID(as_uuid=True), primary_key=True),
    sa.Column("model_id", sa.String(100), primary_key=True),
    sa.Column("dimensions", sa.Integer, nullable=False),
    sa.Column("input_hash", sa.String(64), nullable=False),
    sa.Column("embedding", Vector(), nullable=False),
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
        ["paragraph_id"],
        [DocumentParagraph.__table__.c.id],
        ondelete="CASCADE",
        name="fk_paragraph_embeddings_paragraph",
    ),
    sa.ForeignKeyConstraint(
        ["model_id", "dimensions"],
        [EmbeddingModel.__table__.c.id, EmbeddingModel.__table__.c.dimensions],
        ondelete="RESTRICT",
        name="fk_paragraph_embeddings_model_dimensions",
    ),
    sa.CheckConstraint(
        "dimensions BETWEEN 1 AND 16000 AND vector_dims(embedding) = dimensions",
        name="vector_dimensions",
    ),
)
