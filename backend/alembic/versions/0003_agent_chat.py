"""User and announcement scoped persistent conversations."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from alembic import op

revision = "0003_agent_chat"
down_revision = "0002_notice_sync"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "agent_conversations",
        sa.Column(
            "id",
            UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "owner_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "announcement_id",
            sa.String(64),
            sa.ForeignKey("announcements.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "owner_id",
            "announcement_id",
            name="uq_agent_conversations_owner_announcement",
        ),
        comment="사용자와 지원공고별 독립 채팅방. 에이전트 실행 로그와 대화방 수명을 분리.",
    )
    op.create_table(
        "agent_conversation_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "conversation_id",
            UUID(as_uuid=True),
            sa.ForeignKey("agent_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("client_message_id", UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "conversation_id",
            "client_message_id",
            name="uq_conversation_messages_client",
        ),
        sa.CheckConstraint("role IN ('user','assistant')", name="role"),
        sa.CheckConstraint(
            "length(trim(content)) BETWEEN 1 AND 20000", name="content_length"
        ),
        comment="공고별 채팅 기록. 클라이언트 메시지 ID로 중복 전송 방지.",
    )
    op.create_index(
        "ix_conversation_messages_history",
        "agent_conversation_messages",
        ["conversation_id", "id"],
    )


def downgrade():
    op.drop_table("agent_conversation_messages")
    op.drop_table("agent_conversations")
