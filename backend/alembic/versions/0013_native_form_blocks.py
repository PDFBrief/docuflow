"""Store version-scoped native form coordinates without changing extracted blocks."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0013_native_form_blocks"
down_revision = "0012_edit_dialogue"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "native_form_blocks",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("version_id", UUID(as_uuid=True), sa.ForeignKey("document_versions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("section_index", sa.Integer(), nullable=False),
        sa.Column("table_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("table_data", JSONB(), nullable=False),
        sa.UniqueConstraint("id", "version_id", name="uq_native_form_blocks_id_version"),
        sa.UniqueConstraint("version_id", "section_index", "table_index", name="uq_native_form_blocks_position"),
        sa.CheckConstraint("section_index >= 0 AND table_index >= 0", name="position_nonnegative"),
    )
    op.add_column("draft_section_sources", sa.Column("native_block_id", UUID(as_uuid=True)))
    op.create_foreign_key(
        "fk_draft_sources_native_block_version", "draft_section_sources", "native_form_blocks",
        ["native_block_id", "version_id"], ["id", "version_id"], ondelete="RESTRICT",
    )
    op.drop_constraint(op.f("ck_draft_section_sources_has_locator"), "draft_section_sources", type_="check")
    op.create_check_constraint(
        "has_locator", "draft_section_sources",
        "block_id IS NOT NULL OR chunk_id IS NOT NULL OR native_block_id IS NOT NULL",
    )


def downgrade():
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM draft_section_sources "
        "WHERE native_block_id IS NOT NULL) THEN "
        "RAISE EXCEPTION 'Cannot downgrade while native form sources are in use'; "
        "END IF; END $$"
    )
    op.drop_constraint(op.f("ck_draft_section_sources_has_locator"), "draft_section_sources", type_="check")
    op.create_check_constraint(
        "has_locator", "draft_section_sources", "block_id IS NOT NULL OR chunk_id IS NOT NULL",
    )
    op.drop_constraint("fk_draft_sources_native_block_version", "draft_section_sources", type_="foreignkey")
    op.drop_column("draft_section_sources", "native_block_id")
    op.drop_table("native_form_blocks")
