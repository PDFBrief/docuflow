"""Persist announcement collection status and attachment downloads."""

from alembic import op
import sqlalchemy as sa

revision = "0002_notice_sync"
down_revision = "0001_core"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "notice_sync_state",
        sa.Column("source", sa.String(32), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="idle"),
        sa.Column("last_scheduled_date", sa.Date()),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("upstream_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notice_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("downloaded_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text()),
        sa.CheckConstraint(
            "status IN ('idle','running','completed','partial','failed')", name="status"
        ),
        comment="한국시간 매일 14시 공고 수집의 영속 상태 및 요약. DB 잠금으로 중복 실행 방지.",
    )
    op.add_column("documents", sa.Column("download_status", sa.String(16)))
    op.add_column("documents", sa.Column("download_error", sa.Text()))
    op.add_column(
        "documents", sa.Column("last_downloaded_at", sa.DateTime(timezone=True))
    )
    op.create_check_constraint(
        "download_status",
        "documents",
        "download_status IS NULL OR download_status IN ('pending','completed','failed')",
    )
    op.create_index(
        "uq_documents_announcement_source",
        "documents",
        ["announcement_id", "source_url"],
        unique=True,
        postgresql_where=sa.text("source_type = 'announcement' AND deleted_at IS NULL"),
    )


def downgrade():
    op.drop_index("uq_documents_announcement_source", table_name="documents")
    op.drop_constraint("download_status", "documents", type_="check")
    for name in ("download_status", "download_error", "last_downloaded_at"):
        op.drop_column("documents", name)
    op.drop_table("notice_sync_state")
