import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from app.database import Base
from app.models.common import Timestamps, uuid_pk


class AgentRun(Timestamps, Base):
    __tablename__ = "agent_runs"
    id = uuid_pk()
    owner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    preparation_id = sa.Column(UUID(as_uuid=True))
    form_version_id = sa.Column(
        UUID(as_uuid=True), sa.ForeignKey("document_versions.id", ondelete="RESTRICT")
    )
    idempotency_key = sa.Column(sa.String(128))
    status = sa.Column(sa.String(24), nullable=False, server_default="queued")
    current_step = sa.Column(sa.String(100))
    model_name = sa.Column(sa.Text)
    model_revision = sa.Column(sa.String(128))
    state = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    priority = sa.Column(sa.Integer, nullable=False, server_default="0")
    locked_by = sa.Column(sa.String(128))
    lease_expires_at = sa.Column(sa.DateTime(timezone=True))
    cancel_requested = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    started_at = sa.Column(sa.DateTime(timezone=True))
    finished_at = sa.Column(sa.DateTime(timezone=True))
    error_message = sa.Column(sa.Text)
    __table_args__ = (
        sa.UniqueConstraint("id", "owner_id", name="uq_agent_runs_id_owner"),
        sa.UniqueConstraint(
            "owner_id", "idempotency_key", name="uq_agent_runs_owner_idempotency"
        ),
        sa.ForeignKeyConstraint(
            ["preparation_id", "owner_id"],
            ["preparations.id", "preparations.owner_id"],
            ondelete="CASCADE",
            name="fk_agent_runs_preparation_owner",
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','waiting_input','completed','failed','cancelled')",
            name="status",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR (locked_by IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="running_lease",
        ),
        sa.Index("ix_agent_runs_owner_status", "owner_id", "status"),
        sa.Index(
            "ix_agent_runs_ready",
            "priority",
            "created_at",
            postgresql_where=sa.text("status = 'queued'"),
        ),
        sa.Index(
            "ix_agent_runs_lease",
            "lease_expires_at",
            postgresql_where=sa.text("status = 'running'"),
        ),
        {
            "comment": "사용자별 독립 Agent 실행·상태 체크포인트·중복 요청·취소·워커 임대."
        },
    )


class AgentStep(Timestamps, Base):
    __tablename__ = "agent_steps"
    id = uuid_pk()
    run_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("agent_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_index = sa.Column(sa.Integer, nullable=False)
    step_type = sa.Column(sa.String(32), nullable=False)
    attempt = sa.Column(sa.Integer, nullable=False, server_default="1")
    status = sa.Column(sa.String(24), nullable=False, server_default="pending")
    input_refs = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    output = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    started_at = sa.Column(sa.DateTime(timezone=True))
    finished_at = sa.Column(sa.DateTime(timezone=True))
    error_message = sa.Column(sa.Text)
    __table_args__ = (
        sa.UniqueConstraint(
            "run_id", "step_index", "attempt", name="uq_agent_steps_run_index_attempt"
        ),
        sa.UniqueConstraint("id", "run_id", name="uq_agent_steps_id_run"),
        sa.CheckConstraint("step_index >= 0 AND attempt > 0", name="position_attempt"),
        sa.CheckConstraint(
            "status IN ('pending','running','completed','failed','cancelled','waiting_input')",
            name="status",
        ),
        {"comment": "실행 단계별 입력 참조·결과·재시도 기록."},
    )


class AgentRunDocument(Base):
    __tablename__ = "agent_run_documents"
    run_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("agent_runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    version_id = sa.Column(UUID(as_uuid=True), primary_key=True)
    document_id = sa.Column(UUID(as_uuid=True), nullable=False)
    role = sa.Column(sa.String(24), nullable=False)
    added_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["version_id", "document_id"],
            ["document_versions.id", "document_versions.document_id"],
            ondelete="RESTRICT",
            name="fk_run_documents_version_document",
        ),
        sa.CheckConstraint(
            "role IN ('template','input','reference','announcement')", name="role"
        ),
        {
            "comment": "실행이 사용한 정확한 문서 버전. 공유 문서도 현재 권한을 확인한 뒤 연결."
        },
    )


class AgentEvent(Base):
    __tablename__ = "agent_events"
    id = sa.Column(sa.BigInteger, sa.Identity(), primary_key=True)
    run_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("agent_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    step_id = sa.Column(UUID(as_uuid=True))
    event_type = sa.Column(sa.String(64), nullable=False)
    message = sa.Column(sa.Text, nullable=False, server_default="")
    event_data = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["step_id", "run_id"],
            ["agent_steps.id", "agent_steps.run_id"],
            ondelete="CASCADE",
            name="fk_agent_events_step_run",
        ),
        {"comment": "작업별 진행 이벤트. 증가하는 ID로 재연결 후 이어서 조회."},
    )


class AgentMessage(Base):
    __tablename__ = "agent_messages"
    id = sa.Column(sa.BigInteger, sa.Identity(), primary_key=True)
    run_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("agent_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = sa.Column(sa.String(16), nullable=False)
    content = sa.Column(sa.Text, nullable=False)
    message_data = sa.Column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.CheckConstraint("role IN ('user','assistant','tool','system')", name="role"),
        {"comment": "사용자별 실행에 격리된 대화·보완 질문·응답."},
    )


class AgentConversation(Timestamps, Base):
    __tablename__ = "agent_conversations"
    id = uuid_pk()
    owner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    announcement_id = sa.Column(
        sa.String(64),
        sa.ForeignKey("announcements.id", ondelete="CASCADE"),
        nullable=False,
    )
    __table_args__ = (
        sa.UniqueConstraint(
            "owner_id",
            "announcement_id",
            name="uq_agent_conversations_owner_announcement",
        ),
        {
            "comment": "사용자와 지원공고별 독립 채팅방. 에이전트 실행 로그와 대화방 수명을 분리."
        },
    )


class AgentConversationMessage(Base):
    __tablename__ = "agent_conversation_messages"
    id = sa.Column(sa.BigInteger, sa.Identity(), primary_key=True)
    conversation_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("agent_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    client_message_id = sa.Column(UUID(as_uuid=True), nullable=False)
    role = sa.Column(sa.String(16), nullable=False)
    content = sa.Column(sa.Text, nullable=False)
    interaction = sa.Column(JSONB)
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    __table_args__ = (
        sa.UniqueConstraint(
            "conversation_id",
            "client_message_id",
            name="uq_conversation_messages_client",
        ),
        sa.Index("ix_conversation_messages_history", "conversation_id", "id"),
        sa.CheckConstraint("role IN ('user','assistant')", name="role"),
        sa.CheckConstraint(
            "length(trim(content)) BETWEEN 1 AND 20000", name="content_length"
        ),
        {"comment": "공고별 채팅 기록. 클라이언트 메시지 ID로 중복 전송 방지."},
    )
