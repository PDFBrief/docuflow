import hashlib
import os
import re
from fastapi import HTTPException, Request

SESSION_COOKIE = "docuflow_session"
SESSION_PATH = "/api"


def session_seconds() -> int:
    return max(300, min(int(os.getenv("SESSION_TTL_SECONDS", "28800")), 2592000))


def secure_cookie() -> bool:
    return os.getenv("SESSION_COOKIE_SECURE", "false").lower() in ("1", "true", "yes")


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def request_token(request: Request) -> str | None:
    token = request.cookies.get(SESSION_COOKIE, "")
    return token if re.fullmatch(r"[A-Za-z0-9_-]{43}", token) else None


def validate_auth_origin(request: Request):
    # Browser cookies are same-site, but explicitly reject cross-origin state changes as well.
    origin = request.headers.get("origin")
    defaults = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:8000,http://127.0.0.1:8000"
    allowed = {
        value.strip().rstrip("/")
        for value in os.getenv("AUTH_ALLOWED_ORIGINS", defaults).split(",")
        if value.strip()
    }
    if origin:
        if origin.rstrip("/") not in allowed:
            raise HTTPException(403, "허용되지 않은 요청입니다.")
    elif request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "허용되지 않은 요청입니다.")
