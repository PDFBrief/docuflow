import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from pgvector.sqlalchemy import Vector
from app.database import NAMING
from app.models.documents import Embedding

# Optional metadata: the server-side vector extension must be installed first.
vector_metadata = sa.MetaData(naming_convention=NAMING)
embedding_vectors = sa.Table(
    "embedding_vectors", vector_metadata,
    sa.Column("embedding_id", UUID(as_uuid=True), primary_key=True),
    sa.Column("dimensions", sa.Integer, nullable=False),
    sa.Column("embedding", Vector(), nullable=False),
    sa.ForeignKeyConstraint(
        ["embedding_id","dimensions"],
        [Embedding.__table__.c.id, Embedding.__table__.c.dimensions],
        ondelete="CASCADE", name="fk_embedding_vectors_embedding_dimensions",
    ),
    sa.CheckConstraint("vector_dims(embedding) = dimensions", name="vector_dimensions"),
    comment="실제 pgvector 값. 모델 확정 후 해당 차원의 HNSW 인덱스를 추가.",
)
