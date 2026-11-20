import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from app.database import Base
from app.models.common import Timestamps, uuid_pk


class Draft(Timestamps, Base):
    __tablename__ = "drafts"
    id = uuid_pk()
    owner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    preparation_id = sa.Column(UUID(as_uuid=True))
    run_id = sa.Column(UUID(as_uuid=True))
    form_version_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("document_versions.id", ondelete="RESTRICT")
    )
    output_document_id = sa.Column(UUID(as_uuid=True))
    title = sa.Column(sa.Text, nullable=False)
    status = sa.Column(sa.String(24), nullable=False, server_default="editing")
    revision = sa.Column(sa.Integer, nullable=False, server_default="1")
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["preparation_id", "owner_id"],
            ["preparations.id", "preparations.owner_id"],
            ondelete="CASCADE",
            name="fk_drafts_preparation_owner",
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "owner_id"],
            ["agent_runs.id", "agent_runs.owner_id"],
            ondelete="RESTRICT",
            name="fk_drafts_run_owner",
        ),
        sa.ForeignKeyConstraint(
            ["output_document_id", "owner_id"],
            ["documents.id", "documents.owner_id"],
            ondelete="RESTRICT",
            name="fk_drafts_output_owner",
        ),
        sa.CheckConstraint(
            "status IN ('editing','review','approved','exported')", name="status"
        ),
        sa.CheckConstraint("revision > 0", name="revision"),
        {"comment": "기본 비공개 신청서 초안. revision으로 동시 수정 충돌 검출."},
    )


class DraftSection(Timestamps, Base):
    __tablename__ = "draft_sections"
    id = uuid_pk()
    draft_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("drafts.id", ondelete="CASCADE"),
        nullable=False,
    )
    field_key = sa.Column(sa.String(255), nullable=False)
    field_label = sa.Column(sa.Text, nullable=False)
    position = sa.Column(sa.Integer, nullable=False)
    content = sa.Column(sa.Text, nullable=False, server_default="")
    status = sa.Column(sa.String(24), nullable=False, server_default="needs_input")
    revision = sa.Column(sa.Integer, nullable=False, server_default="1")
    writing_rules = sa.Column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    missing_information = sa.Column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    __table_args__ = (
        sa.UniqueConstraint("draft_id", "field_key", name="uq_sections_draft_field"),
        sa.CheckConstraint("position >= 0 AND revision > 0", name="position_revision"),
        sa.CheckConstraint(
            "status IN ('generated','needs_input','user_edited','approved')",
            name="status",
        ),
        {"comment": "양식 항목별 초안·작성 지침·미확인 정보·검토 상태."},
    )


class DraftSectionSource(Base):
    __tablename__ = "draft_section_sources"
    id = uuid_pk()
    section_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("draft_sections.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("document_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    block_id = sa.Column(UUID(as_uuid=True))
    native_block_id = sa.Column(UUID(as_uuid=True))
    chunk_id = sa.Column(UUID(as_uuid=True))
    source_type = sa.Column(sa.String(24), nullable=False)
    excerpt = sa.Column(sa.Text, nullable=False)
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["block_id", "version_id"],
            ["document_blocks.id", "document_blocks.version_id"],
            ondelete="RESTRICT",
            name="fk_draft_sources_block_version",
        ),
        sa.ForeignKeyConstraint(
            ["chunk_id", "version_id"],
            ["chunks.id", "chunks.version_id"],
            ondelete="RESTRICT",
            name="fk_draft_sources_chunk_version",
        ),
        sa.ForeignKeyConstraint(
            ["native_block_id", "version_id"],
            ["native_form_blocks.id", "native_form_blocks.version_id"],
            ondelete="RESTRICT",
            name="fk_draft_sources_native_block_version",
        ),
        sa.CheckConstraint(
            "block_id IS NOT NULL OR chunk_id IS NOT NULL OR native_block_id IS NOT NULL",
            name="has_locator",
        ),
        sa.CheckConstraint(
            "source_type IN ('applicant','company','announcement','template')",
            name="source_type",
        ),
        {
            "comment": "초안 문장과 기업·공고 근거 연결. 다른 버전의 위치를 잘못 연결하지 못하게 제약."
        },
    )


class DraftRevision(Base):
    __tablename__ = "draft_revisions"
    id = uuid_pk()
    draft_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("drafts.id", ondelete="CASCADE"),
        nullable=False,
    )
    revision = sa.Column(sa.Integer, nullable=False)
    edited_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")
    )
    snapshot = sa.Column(JSONB, nullable=False)
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.UniqueConstraint(
            "draft_id", "revision", name="uq_draft_revisions_draft_revision"
        ),
        sa.CheckConstraint("revision > 0", name="revision"),
        {"comment": "사용자 수정 전후 초안 스냅샷 이력."},
    )
