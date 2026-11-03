"""Durable, coalescing queue for announcement metadata embeddings."""

from alembic import op
from pathlib import Path

revision = "0005_announcement_embedding_jobs"
down_revision = "0004_announcement_embeddings"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        (
            Path(__file__).parents[1] / "sql/0005_announcement_embedding_jobs.up.sql"
        ).read_text(encoding="utf-8")
    )


def downgrade():
    op.drop_table("announcement_embedding_jobs")
