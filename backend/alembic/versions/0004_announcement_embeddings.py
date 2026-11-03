"""Store announcement API embeddings independently of document chunks."""

from pathlib import Path
from alembic import op

revision = "0004_announcement_embeddings"
down_revision = "0002_vectors"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        (
            Path(__file__).parents[1] / "sql/0004_announcement_embeddings.up.sql"
        ).read_text(encoding="utf-8")
    )


def downgrade():
    op.execute(
        (
            Path(__file__).parents[1] / "sql/0004_announcement_embeddings.down.sql"
        ).read_text(encoding="utf-8")
    )
