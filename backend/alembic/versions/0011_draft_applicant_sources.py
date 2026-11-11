"""Allow applicant upload citations on draft sections."""

from pathlib import Path
from alembic import op

revision = "0011_draft_applicant_sources"
down_revision = "0010_company_information"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0011_draft_applicant_sources.up.sql").read_text(
            encoding="utf-8"
        )
    )


def downgrade():
    op.execute(
        (Path(__file__).parents[1] / "sql/0011_draft_applicant_sources.down.sql").read_text(
            encoding="utf-8"
        )
    )
