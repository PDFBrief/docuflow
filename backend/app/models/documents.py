import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from app.database import Base
from app.models.common import Timestamps, uuid_pk


class DocumentCategory(Timestamps, Base):
    __tablename__ = "document_categories"
    id = uuid_pk()
    owner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name = sa.Column(sa.String(100), nullable=False)
    description = sa.Column(sa.Text, nullable=False, server_default="")
    priority = sa.Column(sa.Integer, nullable=False, server_default="0")
    __table_args__ = (
        sa.UniqueConstraint("owner_id", "name", name="uq_categories_owner_name"),
        sa.UniqueConstraint("id", "owner_id", name="uq_categories_id_owner"),
        sa.CheckConstraint("priority >= 0", name="priority_nonnegative"),
        {"comment": "사용자 정의 분류명·설명·우선순위."},
    )


class Document(Timestamps, Base):
    __tablename__ = "documents"
    id = uuid_pk()
    owner_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    folder_id = sa.Column(UUID(as_uuid=True))
    preparation_id = sa.Column(UUID(as_uuid=True), index=True)
    announcement_id = sa.Column(
        sa.String(64), sa.ForeignKey("announcements.id", ondelete="CASCADE"), index=True
    )
    category_id = sa.Column(UUID(as_uuid=True))
    parent_document_id = sa.Column(UUID(as_uuid=True))
    source_type = sa.Column(sa.String(24), nullable=False)
    name = sa.Column(sa.Text, nullable=False)
    relative_path = sa.Column(sa.Text, nullable=False)
    source_url = sa.Column(sa.Text)
    deleted_at = sa.Column(sa.DateTime(timezone=True))
    download_status = sa.Column(sa.String(16))
    download_error = sa.Column(sa.Text)
    last_downloaded_at = sa.Column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.UniqueConstraint("id", "owner_id", name="uq_documents_id_owner"),
        sa.Index(
            "uq_documents_announcement_source",
            "announcement_id",
            "source_url",
            unique=True,
            postgresql_where=sa.text(
                "source_type = 'announcement' AND deleted_at IS NULL"
            ),
        ),
        sa.CheckConstraint(
            "download_status IS NULL OR download_status IN ('pending','completed','failed')",
            name="download_status",
        ),
        sa.ForeignKeyConstraint(
            ["parent_document_id", "owner_id"],
            ["documents.id", "documents.owner_id"],
            ondelete="CASCADE",
            name="fk_documents_parent_owner",
        ),
        sa.CheckConstraint("id <> parent_document_id", name="not_own_parent"),
        sa.ForeignKeyConstraint(
            ["folder_id", "owner_id"],
            ["folders.id", "folders.owner_id"],
            ondelete="CASCADE",
            name="fk_documents_folder_owner",
        ),
        sa.ForeignKeyConstraint(
            ["preparation_id", "owner_id"],
            ["preparations.id", "preparations.owner_id"],
            ondelete="CASCADE",
            name="fk_documents_preparation_owner",
        ),
        sa.ForeignKeyConstraint(
            ["category_id", "owner_id"],
            ["document_categories.id", "document_categories.owner_id"],
            ondelete="RESTRICT",
            name="fk_documents_category_owner",
        ),
        sa.CheckConstraint(
            "(source_type = 'announcement' AND owner_id IS NULL AND folder_id IS NULL AND preparation_id IS NULL AND announcement_id IS NOT NULL) OR (source_type IN ('user_upload','generated') AND owner_id IS NOT NULL AND folder_id IS NOT NULL AND announcement_id IS NULL)",
            name="source_ownership",
        ),
        sa.CheckConstraint(
            "length(trim(name)) > 0 AND length(trim(relative_path)) > 0",
            name="names_not_empty",
        ),
        sa.CheckConstraint(
            "relative_path !~ '(^|/)\\.\\.(/|$)' AND left(relative_path, 1) <> '/'",
            name="relative_path",
        ),
        {
            "comment": "공식 첨부와 개인 업로드의 소유권 분리. ZIP 원본·하위 파일·폴더 경로 보관."
        },
    )


class DocumentVersion(Timestamps, Base):
    __tablename__ = "document_versions"
    id = uuid_pk()
    document_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
    )
    version_number = sa.Column(sa.Integer, nullable=False)
    sha256 = sa.Column(sa.String(64), nullable=False)
    storage_key = sa.Column(sa.Text, nullable=False)
    mime_type = sa.Column(sa.String(128), nullable=False)
    byte_size = sa.Column(sa.BigInteger, nullable=False)
    is_current = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    extraction_status = sa.Column(
        sa.String(20), nullable=False, server_default="pending"
    )
    full_text = sa.Column(sa.Text)
    page_count = sa.Column(sa.Integer)
    artifacts = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    error_message = sa.Column(sa.Text)
    __table_args__ = (
        sa.UniqueConstraint(
            "document_id", "version_number", name="uq_versions_document_number"
        ),
        sa.UniqueConstraint("document_id", "sha256", name="uq_versions_document_hash"),
        sa.UniqueConstraint("id", "document_id", name="uq_versions_id_document"),
        sa.Index(
            "uq_versions_current",
            "document_id",
            unique=True,
            postgresql_where=sa.text("is_current"),
        ),
        sa.CheckConstraint(
            "version_number > 0 AND byte_size >= 0", name="positive_version_size"
        ),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256"),
        sa.CheckConstraint("page_count IS NULL OR page_count >= 0", name="page_count"),
        sa.CheckConstraint(
            "extraction_status IN ('pending','running','completed','failed')",
            name="extraction_status",
        ),
        {
            "comment": "원본은 파일 저장소에 두고 위치·해시·추출 텍스트·변환 산출물을 저장."
        },
    )


class DocumentBlock(Base):
    __tablename__ = "document_blocks"
    id = uuid_pk()
    version_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    block_index = sa.Column(sa.Integer, nullable=False)
    block_type = sa.Column(sa.String(24), nullable=False)
    page_number = sa.Column(sa.Integer)
    source_locator = sa.Column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    content = sa.Column(sa.Text, nullable=False)
    table_data = sa.Column(JSONB)
    extraction_method = sa.Column(sa.String(24), nullable=False)
    confidence = sa.Column(sa.Numeric(5, 4))
    __table_args__ = (
        sa.UniqueConstraint(
            "version_id", "block_index", name="uq_blocks_version_index"
        ),
        sa.UniqueConstraint("id", "version_id", name="uq_blocks_id_version"),
        sa.CheckConstraint(
            "block_index >= 0 AND (page_number IS NULL OR page_number > 0)",
            name="position",
        ),
        sa.CheckConstraint(
            "confidence IS NULL OR confidence BETWEEN 0 AND 1", name="confidence"
        ),
        sa.CheckConstraint(
            "block_type IN ('heading','paragraph','table','image','other')",
            name="block_type",
        ),
        sa.CheckConstraint(
            "extraction_method IN ('direct','ocr','manual')", name="method"
        ),
        {"comment": "페이지·문단·표·셀 등 출처 위치와 추출 품질."},
    )


class NativeFormBlock(Base):
    __tablename__ = "native_form_blocks"
    id = uuid_pk()
    version_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    section_index = sa.Column(sa.Integer, nullable=False)
    table_index = sa.Column(sa.Integer, nullable=False)
    content = sa.Column(sa.Text, nullable=False)
    table_data = sa.Column(JSONB, nullable=False)
    __table_args__ = (
        sa.UniqueConstraint("id", "version_id", name="uq_native_form_blocks_id_version"),
        sa.UniqueConstraint(
            "version_id", "section_index", "table_index",
            name="uq_native_form_blocks_position",
        ),
        sa.CheckConstraint(
            "section_index >= 0 AND table_index >= 0", name="position_nonnegative"
        ),
    )


class Chunk(Base):
    __tablename__ = "chunks"
    id = uuid_pk()
    version_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index = sa.Column(sa.Integer, nullable=False)
    content = sa.Column(sa.Text, nullable=False)
    token_count = sa.Column(sa.Integer, nullable=False, server_default="0")
    chunk_metadata = sa.Column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    search_vector = sa.Column(
        TSVECTOR,
        sa.Computed("to_tsvector('simple'::regconfig, content)", persisted=True),
    )
    __table_args__ = (
        sa.UniqueConstraint(
            "version_id", "chunk_index", name="uq_chunks_version_index"
        ),
        sa.UniqueConstraint("id", "version_id", name="uq_chunks_id_version"),
        sa.CheckConstraint(
            "chunk_index >= 0 AND token_count >= 0", name="counts_nonnegative"
        ),
        sa.Index("ix_chunks_search_gin", "search_vector", postgresql_using="gin"),
        {
            "comment": "문서 버전에 연결된 검색 조각. simple 사전은 한국어 형태소 분석기가 아님."
        },
    )


class ChunkBlock(Base):
    __tablename__ = "chunk_blocks"
    chunk_id = sa.Column(UUID(as_uuid=True), primary_key=True)
    block_id = sa.Column(UUID(as_uuid=True), primary_key=True)
    version_id = sa.Column(UUID(as_uuid=True), nullable=False)
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["chunk_id", "version_id"],
            ["chunks.id", "chunks.version_id"],
            ondelete="CASCADE",
            name="fk_chunk_blocks_chunk_version",
        ),
        sa.ForeignKeyConstraint(
            ["block_id", "version_id"],
            ["document_blocks.id", "document_blocks.version_id"],
            ondelete="CASCADE",
            name="fk_chunk_blocks_block_version",
        ),
        {"comment": "청크와 원문 블록 연결. 서로 다른 문서 버전의 출처 연결을 방지."},
    )


class EmbeddingModel(Base):
    __tablename__ = "embedding_models"
    id = sa.Column(sa.String(100), primary_key=True)
    model_name = sa.Column(sa.Text, nullable=False)
    revision = sa.Column(sa.String(128), nullable=False)
    dimensions = sa.Column(sa.Integer, nullable=False)
    distance_metric = sa.Column(sa.String(16), nullable=False, server_default="cosine")
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.UniqueConstraint(
            "id", "dimensions", name="uq_embedding_models_id_dimensions"
        ),
        sa.UniqueConstraint(
            "model_name", "revision", name="uq_embedding_models_name_revision"
        ),
        sa.CheckConstraint("dimensions BETWEEN 1 AND 16000", name="dimensions"),
        sa.CheckConstraint(
            "distance_metric IN ('cosine','l2','inner_product')", name="distance"
        ),
        {"comment": "모델·리비전·벡터 차원. 구체적 모델 선택은 미확정."},
    )


class Embedding(Base):
    __tablename__ = "embeddings"
    id = uuid_pk()
    version_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    model_id = sa.Column(sa.String(100), nullable=False)
    dimensions = sa.Column(sa.Integer, nullable=False)
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.UniqueConstraint(
            "version_id", "model_id", name="uq_embeddings_version_model"
        ),
        sa.UniqueConstraint("id", "dimensions", name="uq_embeddings_id_dimensions"),
        sa.ForeignKeyConstraint(
            ["model_id", "dimensions"],
            ["embedding_models.id", "embedding_models.dimensions"],
            ondelete="RESTRICT",
            name="fk_embeddings_model_dimensions",
        ),
        {
            "comment": "문서 버전별 요약 임베딩 메타데이터. 실제 벡터 값은 embedding_vectors에 저장."
        },
    )


class DocumentClassification(Base):
    __tablename__ = "document_classifications"
    id = uuid_pk()
    version_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("document_versions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    category_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("document_categories.id", ondelete="SET NULL")
    )
    label = sa.Column(sa.Text, nullable=False)
    model_name = sa.Column(sa.Text, nullable=False)
    model_revision = sa.Column(sa.String(128), nullable=False)
    confidence = sa.Column(sa.Numeric(5, 4))
    reason = sa.Column(sa.Text, nullable=False, server_default="")
    evidence = sa.Column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb"))
    needs_review = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    reviewed_by = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.CheckConstraint(
            "confidence IS NULL OR confidence BETWEEN 0 AND 1", name="confidence"
        ),
        {"comment": "버전별 AI 분류 근거·복수 라벨·사용자 검토 이력."},
    )
