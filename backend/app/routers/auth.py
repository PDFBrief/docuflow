from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session as DatabaseSession

from app.core.auth import (
    SESSION_COOKIE,
    SESSION_PATH,
    request_token,
    secure_cookie,
    session_seconds,
    validate_auth_origin,
)
from app.dependencies import get_db
from app.schemas.auth import AuthResponse, LoginRequest, PublicUser
from app.services.auth import (
    authenticate,
    check_login_rate,
    clear_login_rate,
    find_session,
    revoke_session,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def private_response(response: Response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie"


def clear_cookie(response: Response):
    response.delete_cookie(
        SESSION_COOKIE,
        path=SESSION_PATH,
        secure=secure_cookie(),
        httponly=True,
        samesite="lax",
    )


@router.post(
    "/login", response_model=AuthResponse, dependencies=[Depends(validate_auth_origin)]
)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: DatabaseSession = Depends(get_db),
):
    client = request.client.host if request.client else "unknown"
    check_login_rate(client, payload.username)
    try:
        user, token = authenticate(
            db, payload.username, payload.password, request_token(request)
        )
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            503, "로그인 정보를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요."
        ) from None
    clear_login_rate(client, payload.username)
    private_response(response)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=session_seconds(),
        path=SESSION_PATH,
        httponly=True,
        secure=secure_cookie(),
        samesite="lax",
    )
    return AuthResponse(user=PublicUser.model_validate(user))


@router.get("/me", response_model=AuthResponse)
def me(request: Request, response: Response, db: DatabaseSession = Depends(get_db)):
    private_response(response)
    token = request_token(request)
    try:
        found = find_session(db, token)
    except SQLAlchemyError:
        raise HTTPException(
            503, "로그인 상태를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요."
        ) from None
    if found is None:
        if request.cookies.get(SESSION_COOKIE):
            clear_cookie(response)
        return AuthResponse(user=None)
    return AuthResponse(user=PublicUser.model_validate(found[0]))


@router.post("/logout", status_code=204, dependencies=[Depends(validate_auth_origin)])
def logout(request: Request, response: Response, db: DatabaseSession = Depends(get_db)):
    try:
        revoke_session(db, request_token(request))
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            503, "로그아웃하지 못했습니다. 잠시 후 다시 시도해 주세요."
        ) from None
    private_response(response)
    clear_cookie(response)
    return None
