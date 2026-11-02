"""Initial users, documents, processing, agents and drafts schema."""

from pathlib import Path
from alembic import op

revision = "0001_core"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    # Frozen SQL; later ORM edits cannot change historical migrations.
    op.execute(
        (Path(__file__).parents[1] / "sql/0001_core.up.sql").read_text(encoding="utf-8")
    )


def downgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0001_core.down.sql").read_text(
            encoding="utf-8"
        )
    )
