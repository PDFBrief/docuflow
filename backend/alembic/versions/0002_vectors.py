"""Enable pgvector after the matching server extension is installed."""

from pathlib import Path
from alembic import op

revision = "0002_vectors"
down_revision = "0003_agent_chat"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        (Path(__file__).parents[1] / "sql/0002_vectors.up.sql").read_text(
            encoding="utf-8"
        )
    )


def downgrade():
    op.execute("DROP TABLE embedding_vectors")
    # Leave the extension installed in case another object uses it.
