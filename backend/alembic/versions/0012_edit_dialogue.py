"""Question metadata in existing chat messages; no additional tables or schema."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0012_edit_dialogue"
down_revision = "0011_draft_applicant_sources"
branch_labels = depends_on = None


def upgrade():
    op.add_column("agent_conversation_messages", sa.Column("interaction", JSONB(), nullable=True))


def downgrade():
    op.drop_column("agent_conversation_messages", "interaction")
