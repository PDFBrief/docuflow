"""Versioned company-information A and its source-level searchable vectors."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from pgvector.sqlalchemy import Vector
from app.database import Base
from app.models.common import Timestamps, uuid_pk


class CompanyInformationDocument(Timestamps, Base):
    __tablename__ = "company_information_documents"
    id = uuid_pk()
    owner_id = sa.Column(UUID(as_uuid=True), nullable=False, index=True)
    preparation_id = sa.Column(UUID(as_uuid=True), nullable=False, index=True)
    announcement_id = sa.Column(
        sa.String(64),
        sa.ForeignKey("announcements.id", ondelete="RESTRICT"),
        nullable=False,
    )
    version = sa.Column(sa.Integer, nullable=False)
    status = sa.Column(sa.String(24), nullable=False, server_default="queued")
    snapshot = sa.Column(JSONB, nullable=False)
    snapshot_hash = sa.Column(sa.String(64), nullable=False)
    requirements = sa.Column(JSONB, nullable=False, server_default="[]")
    missing_information = sa.Column(JSONB, nullable=False, server_default="[]")
    diagnostics = sa.Column(JSONB, nullable=False, server_default="{}")
    unit_count = sa.Column(sa.Integer, nullable=False, server_default="0")
    error_message = sa.Column(sa.Text)
    locked_by = sa.Column(sa.String(64))
    lease_expires_at = sa.Column(sa.DateTime(timezone=True))
    attempts = sa.Column(sa.Integer, nullable=False, server_default="0")
    finished_at = sa.Column(sa.DateTime(timezone=True))
    __table_args__ = (
        sa.UniqueConstraint(
            "preparation_id", "version", name="uq_company_information_version"
        ),
        sa.UniqueConstraint("id", "owner_id", name="uq_company_information_owner"),
        sa.ForeignKeyConstraint(
            ["preparation_id", "owner_id"],
            ["preparations.id", "preparations.owner_id"],
            ondelete="CASCADE",
            name="fk_company_information_preparation_owner",
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','ready','needs_review','failed','superseded')",
            name="status",
        ),
        sa.CheckConstraint(
            "version>0 AND unit_count>=0 AND attempts>=0", name="counts"
        ),
        sa.Index(
            "uq_company_information_active",
            "preparation_id",
            unique=True,
            postgresql_where=sa.text("status IN ('queued','running')"),
        ),
    )


class CompanyInformationUnit(Base):
    __tablename__ = "company_information_units"
    id = uuid_pk()
    document_id = sa.Column(UUID(as_uuid=True), nullable=False, index=True)
    owner_id = sa.Column(UUID(as_uuid=True), nullable=False)
    position = sa.Column(sa.Integer, nullable=False)
    content = sa.Column(sa.Text, nullable=False)
    context = sa.Column(sa.Text, nullable=False)
    embedding_text = sa.Column(sa.Text, nullable=False)
    input_hash = sa.Column(sa.String(64), nullable=False)
    embedding_model = sa.Column(sa.String(100), nullable=False)
    dimensions = sa.Column(sa.Integer, nullable=False)
    embedding = sa.Column(Vector(), nullable=False)
    source_refs = sa.Column(JSONB, nullable=False)
    requirement_links = sa.Column(JSONB, nullable=False)
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["document_id", "owner_id"],
            [
                "company_information_documents.id",
                "company_information_documents.owner_id",
            ],
            ondelete="CASCADE",
            name="fk_company_information_unit_owner",
        ),
        sa.UniqueConstraint(
            "document_id", "position", name="uq_company_information_unit_position"
        ),
        sa.CheckConstraint(
            "position>=0 AND dimensions BETWEEN 1 AND 16000 AND vector_dims(embedding)=dimensions",
            name="vector",
        ),
        sa.CheckConstraint(
            "length(trim(content))>0 AND length(trim(embedding_text))>0", name="content"
        ),
    )
