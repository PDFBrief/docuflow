"""Store document-summary embeddings per document version."""

from pathlib import Path

from alembic import op

revision = "0006_version_embeddings"
down_revision = "0005_announcement_embedding_jobs"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0006_version_embeddings.up.sql").read_text(
            encoding="utf-8"
        )
    )


def downgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0006_version_embeddings.down.sql").read_text(
            encoding="utf-8"
        )
    )
