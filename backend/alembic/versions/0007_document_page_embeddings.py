"""Page-level LLM summary vectors, keyed by document version and page."""

from pathlib import Path

from alembic import op

revision = "0007_document_page_embeddings"
down_revision = "0006_version_embeddings"
branch_labels = None
depends_on = None


def upgrade():
    # Keep historical DDL independent of future application model changes.
    op.execute(
        (
            Path(__file__).parents[1] / "sql/0007_document_page_embeddings.up.sql"
        ).read_text(encoding="utf-8")
    )


def downgrade():
    op.execute(
        (
            Path(__file__).parents[1] / "sql/0007_document_page_embeddings.down.sql"
        ).read_text(encoding="utf-8")
    )
