import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from pgvector.sqlalchemy import Vector
from app.database import NAMING
from app.models.documents import Embedding
from app.models.documents import EmbeddingModel
from app.models.announcements import Announcement

# Optional metadata: the server-side vector extension must be installed first.
vector_metadata = sa.MetaData(naming_convention=NAMING)
embedding_vectors = sa.Table(
    "embedding_vectors",
    vector_metadata,
    sa.Column("embedding_id", UUID(as_uuid=True), primary_key=True),
    sa.Column("dimensions", sa.Integer, nullable=False),
    sa.Column("embedding", Vector(), nullable=False),
    sa.ForeignKeyConstraint(
        ["embedding_id", "dimensions"],
        [Embedding.__table__.c.id, Embedding.__table__.c.dimensions],
        ondelete="CASCADE",
        name="fk_embedding_vectors_embedding_dimensions",
    ),
    sa.CheckConstraint("vector_dims(embedding) = dimensions", name="vector_dimensions"),
    comment="문서 버전 요약의 실제 pgvector 값. 모델 확정 후 해당 차원의 HNSW 인덱스를 추가.",
)

announcement_embeddings = sa.Table(
    "announcement_embeddings",
    vector_metadata,
    sa.Column(
        "id",
        UUID(as_uuid=True),
        primary_key=True,
        server_default=sa.text("gen_random_uuid()"),
    ),
    sa.Column("announcement_id", sa.String(64), nullable=False),
    sa.Column("model_id", sa.String(100), nullable=False),
    sa.Column("dimensions", sa.Integer, nullable=False),
    sa.Column("content", sa.Text, nullable=False),
    sa.Column(
        "content_hash",
        sa.String(64),
        nullable=False,
        comment="실제 임베딩한 content의 SHA-256. 변경 시 벡터와 함께 갱신.",
    ),
    sa.Column("embedding", Vector(), nullable=False),
    sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        comment="현재 벡터 생성 시각. 재임베딩 시 함께 갱신.",
    ),
    sa.UniqueConstraint(
        "announcement_id",
        "model_id",
        name="uq_announcement_embeddings_announcement_model",
    ),
    sa.ForeignKeyConstraint(
        ["announcement_id"],
        [Announcement.__table__.c.id],
        ondelete="CASCADE",
        name="fk_announcement_embeddings_announcement",
    ),
    sa.ForeignKeyConstraint(
        ["model_id", "dimensions"],
        [EmbeddingModel.__table__.c.id, EmbeddingModel.__table__.c.dimensions],
        ondelete="RESTRICT",
        name="fk_announcement_embeddings_model_dimensions",
    ),
    sa.CheckConstraint("length(trim(content)) > 0", name="content_not_empty"),
    sa.CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="content_hash"),
    sa.CheckConstraint("vector_dims(embedding) = dimensions", name="vector_dimensions"),
    sa.Index("ix_announcement_embeddings_model_id", "model_id"),
    comment="공고 API의 제목·설명·지원 대상 등을 결합한 검색용 텍스트와 임베딩. 첨부 문서 임베딩과 별도 관리.",
)
