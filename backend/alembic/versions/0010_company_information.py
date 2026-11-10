"""Store per-user/per-announcement company-information versions and source vectors."""

from pathlib import Path
from alembic import op

revision = "0010_company_information"
down_revision = "0009_document_paragraphs"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0010_company_information.up.sql").read_text(
            encoding="utf-8"
        )
    )


def downgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0010_company_information.down.sql").read_text(
            encoding="utf-8"
        )
    )
