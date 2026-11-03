import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from collections import OrderedDict
from fastapi import HTTPException
from sqlalchemy import select, update, func
from sqlalchemy.orm import Session as DatabaseSession

from app.core.auth import session_seconds, token_digest
from app.core.security import hash_password, verify_password
from app.models.auth import User, Session

# Limit concurrent Argon2 checks to bound memory use in a single API worker.
_hash_slots = threading.BoundedSemaphore(4)
_dummy_hash = hash_password(secrets.token_urlsafe(24))
_attempts: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
_attempts_lock = threading.Lock()


def check_login_rate(client: str, username: str):
    now = time.monotonic()
    key = (client, username.casefold())
    with _attempts_lock:
        recent = [stamp for stamp in _attempts.get(key, []) if now - stamp < 300]
        if len(recent) >= 10:
            raise HTTPException(
                429,
                "로그인 시도가 많습니다. 잠시 후 다시 시도해 주세요.",
                headers={"Retry-After": "300"},
            )
        recent.append(now)
        _attempts[key] = recent
        _attempts.move_to_end(key)
        while len(_attempts) > 5000:
            _attempts.popitem(last=False)


def clear_login_rate(client: str, username: str):
    with _attempts_lock:
        _attempts.pop((client, username.casefold()), None)


def find_session(db: DatabaseSession, token: str | None):
    if not token:
        return None
    return db.execute(
        select(User, Session)
        .join(Session, Session.user_id == User.id)
        .where(
            Session.token_hash == token_digest(token),
            Session.revoked_at.is_(None),
            Session.expires_at > func.now(),
            User.is_active.is_(True),
        )
    ).first()


def revoke_session(db: DatabaseSession, token: str | None):
    if token:
        db.execute(
            update(Session)
            .where(
                Session.token_hash == token_digest(token), Session.revoked_at.is_(None)
            )
            .values(revoked_at=func.now())
        )


def authenticate(
    db: DatabaseSession, username: str, password: str, previous_token: str | None
):
    user = db.scalar(select(User).where(func.lower(User.username) == username.lower()))
    if not _hash_slots.acquire(blocking=False):
        raise HTTPException(
            429,
            "로그인 요청을 처리 중입니다. 잠시 후 다시 시도해 주세요.",
            headers={"Retry-After": "2"},
        )
    try:
        valid = verify_password(password, user.password_hash if user else _dummy_hash)
    finally:
        _hash_slots.release()
    if not valid or user is None or not user.is_active:
        raise HTTPException(401, "아이디 또는 비밀번호를 확인해 주세요.")
    # Rotate the caller's old session on login; other browsers remain signed in.
    revoke_session(db, previous_token)
    token = secrets.token_urlsafe(32)
    db.add(
        Session(
            user_id=user.id,
            token_hash=token_digest(token),
            expires_at=datetime.now(timezone.utc)
            + timedelta(seconds=session_seconds()),
        )
    )
    db.commit()
    return user, token
