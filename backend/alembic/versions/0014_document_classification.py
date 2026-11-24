"""Optional preparation classification and resumable per-version results."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB

revision = '0014_document_classification'
down_revision = '0013_native_form_blocks'
branch_labels = depends_on = None


def upgrade():
    op.add_column('preparations', sa.Column('classification_settings', JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))
    op.create_table('document_classification_runs',
        sa.Column('version_id', UUID(as_uuid=True), sa.ForeignKey('document_versions.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('signature', sa.String(64), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('result', JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column('error', sa.Text()))


def downgrade():
    op.drop_table('document_classification_runs')
    op.drop_column('preparations', 'classification_settings')
