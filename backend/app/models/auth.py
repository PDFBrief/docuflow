import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from app.database import Base
from app.models.common import Timestamps, uuid_pk


class User(Timestamps, Base):
    __tablename__ = "users"
    id = uuid_pk()
    username = sa.Column(sa.String(64), nullable=False)
    password_hash = sa.Column(sa.Text, nullable=False)
    is_active = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    is_admin = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    __table_args__ = (
        sa.Index("uq_users_username_lower", sa.func.lower(username), unique=True),
        sa.CheckConstraint("length(trim(username)) > 0", name="username_not_empty"),
        sa.CheckConstraint("length(password_hash) > 0", name="password_hash_not_empty"),
        {"comment": "로그인 사용자. 비밀번호 원문 대신 해시만 저장."},
    )


class Session(Base):
    __tablename__ = "sessions"
    id = uuid_pk()
    user_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash = sa.Column(sa.String(64), nullable=False, unique=True)
    created_at = sa.Column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    expires_at = sa.Column(sa.DateTime(timezone=True), nullable=False, index=True)
    revoked_at = sa.Column(sa.DateTime(timezone=True))
    __table_args__ = (
        sa.CheckConstraint("expires_at > created_at", name="valid_expiration"),
        sa.CheckConstraint("token_hash ~ '^[0-9a-f]{64}$'", name="token_hash_sha256"),
        {"comment": "만료·폐기 가능한 로그인 세션. 토큰 원문은 저장하지 않음."},
    )


class Folder(Timestamps, Base):
    __tablename__ = "folders"
    id = uuid_pk()
    owner_id = sa.Column(
        UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    parent_id = sa.Column(UUID(as_uuid=True))
    name = sa.Column(sa.String(255), nullable=False)
    is_shared = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    __table_args__ = (
        sa.UniqueConstraint("id", "owner_id", name="uq_folders_id_owner"),
        sa.ForeignKeyConstraint(
            ["parent_id", "owner_id"],
            ["folders.id", "folders.owner_id"],
            ondelete="CASCADE",
            name="fk_folders_parent_owner",
        ),
        sa.Index(
            "uq_folders_owner_root",
            "owner_id",
            unique=True,
            postgresql_where=sa.text("parent_id IS NULL"),
        ),
        sa.UniqueConstraint("parent_id", "name", name="uq_folders_parent_name"),
        sa.CheckConstraint("id <> parent_id", name="not_own_parent"),
        sa.CheckConstraint("length(trim(name)) > 0", name="name_not_empty"),
        sa.CheckConstraint(
            "parent_id IS NULL OR is_shared = false", name="sharing_on_root_only"
        ),
        {"comment": "개인 루트와 하위 폴더. 루트의 공유 설정을 하위 자료가 상속."},
    )
