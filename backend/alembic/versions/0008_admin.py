"""Add administrator role and requested initial administrator account."""

from alembic import op
import sqlalchemy as sa
from pwdlib import PasswordHash

revision = "0008_admin"
down_revision = "0007_document_page_embeddings"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "users",
        sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.get_bind().execute(
        sa.text("""
        INSERT INTO users (username, password_hash, is_admin)
        VALUES ('admin', :password_hash, true)
        ON CONFLICT (lower(username)) DO UPDATE
        SET is_admin = true, is_active = true, password_hash = EXCLUDED.password_hash
    """),
        {"password_hash": PasswordHash.recommended().hash("1234")},
    )


def downgrade():
    op.drop_column("users", "is_admin")
