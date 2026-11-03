from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session as DatabaseSession
from app.database import get_session_factory


def get_db():
    with get_session_factory()() as session:
        try:
            yield session
        except Exception:
            session.rollback()
            raise


def get_current_user(request: "Request", db: "DatabaseSession" = Depends(get_db)):
    from app.core.auth import request_token
    from app.services.auth import find_session

    found = find_session(db, request_token(request))
    if found is None:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    return found[0]
