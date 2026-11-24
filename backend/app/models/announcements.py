import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from app.database import Base
from app.models.common import Timestamps, uuid_pk


class Announcement(Timestamps, Base):
    __tablename__ = "announcements"
    id = sa.Column(sa.String(64), primary_key=True, comment="기업마당 pblancId")
    title = sa.Column(sa.Text, nullable=False)
    agency = sa.Column(sa.Text, nullable=False, server_default="")
    executing_agency = sa.Column(sa.Text, nullable=False, server_default="")
    category = sa.Column(
        sa.String(32), nullable=False, server_default="기타", index=True
    )
    regions = sa.Column(
        ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'::text[]")
    )
    target = sa.Column(sa.Text, nullable=False, server_default="")
    application_period = sa.Column(sa.Text, nullable=False, server_default="")
    apply_start = sa.Column(sa.Date)
    apply_end = sa.Column(sa.Date, index=True)
    description = sa.Column(sa.Text, nullable=False, server_default="")
    source_url = sa.Column(sa.Text, nullable=False, server_default="")
    application_url = sa.Column(sa.Text, nullable=False, server_default="")
    views = sa.Column(sa.BigInteger, nullable=False, server_default="0")
    source_created_at = sa.Column(sa.DateTime(timezone=True))
    source_updated_at = sa.Column(sa.DateTime(timezone=True))
    last_fetched_at = sa.Column(sa.DateTime(timezone=True))
    payload_hash = sa.Column(sa.String(64))
    raw_payload = sa.Column(
        JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
    )
    __table_args__ = (
        sa.Index("ix_announcements_regions_gin", "regions", postgresql_using="gin"),
        sa.CheckConstraint(
            "apply_start IS NULL OR apply_end IS NULL OR apply_start <= apply_end",
            name="valid_period",
        ),
        sa.CheckConstraint("views >= 0", name="views_nonnegative"),
        {"comment": "사용자와 독립적으로 수집하는 지원공고 및 원문 메타데이터."},
    )


class Preparation(Timestamps, Base):
    __tablename__ = "preparations"
    id = uuid_pk()
    owner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    announcement_id = sa.Column(
        sa.String(64),
        sa.ForeignKey("announcements.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    folder_id = sa.Column(UUID(as_uuid=True), nullable=False)
    status = sa.Column(sa.String(20), nullable=False, server_default="preparing")
    classification_settings = sa.Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb"))
    __table_args__ = (
        sa.UniqueConstraint(
            "owner_id", "announcement_id", name="uq_preparations_owner_announcement"
        ),
        sa.UniqueConstraint("id", "owner_id", name="uq_preparations_id_owner"),
        sa.UniqueConstraint("folder_id", name="uq_preparations_folder"),
        sa.ForeignKeyConstraint(
            ["folder_id", "owner_id"],
            ["folders.id", "folders.owner_id"],
            ondelete="CASCADE",
            name="fk_preparations_folder_owner",
        ),
        sa.CheckConstraint("status IN ('preparing','ready','archived')", name="status"),
        {
            "comment": "사용자가 담은 공고별 준비 공간. 파일 존재 여부와 담기 상태를 분리."
        },
    )


class NoticeSyncState(Base):
    __tablename__ = "notice_sync_state"
    source = sa.Column(sa.String(32), primary_key=True)
    status = sa.Column(sa.String(16), nullable=False, server_default="idle")
    last_scheduled_date = sa.Column(sa.Date)
    started_at = sa.Column(sa.DateTime(timezone=True))
    finished_at = sa.Column(sa.DateTime(timezone=True))
    upstream_total = sa.Column(sa.Integer, nullable=False, server_default="0")
    notice_count = sa.Column(sa.Integer, nullable=False, server_default="0")
    downloaded_count = sa.Column(sa.Integer, nullable=False, server_default="0")
    failed_count = sa.Column(sa.Integer, nullable=False, server_default="0")
    error_message = sa.Column(sa.Text)
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('idle','running','completed','partial','failed')", name="status"
        ),
        {
            "comment": "한국시간 매일 14시 공고 수집의 영속 상태 및 요약. DB 잠금으로 중복 실행 방지."
        },
    )
