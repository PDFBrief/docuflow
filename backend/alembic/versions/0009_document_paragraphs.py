"""Add independent raw paragraph storage and vectors."""

from pathlib import Path
from alembic import op

revision = "0009_document_paragraphs"
down_revision = "0008_admin"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0009_document_paragraphs.up.sql").read_text(
            encoding="utf-8"
        )
    )


def downgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0009_document_paragraphs.down.sql").read_text(
            encoding="utf-8"
        )
    )
