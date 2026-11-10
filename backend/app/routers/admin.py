from datetime import datetime
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.auth import validate_auth_origin
from app.core.security import hash_password
from app.dependencies import get_admin_user, get_db
from app.models import Announcement, Document, User
from app.routers.auth import private_response
from app.schemas.auth import LoginRequest, PublicUser
from app.services.admin_tables import list_tables, read_table
from app.services.admin_sql import run_query

router = APIRouter(
    prefix="/api/admin", tags=["admin"], dependencies=[Depends(get_admin_user)]
)


class SqlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sql: str = Field(min_length=1, max_length=10000)


@router.post("/sql", dependencies=[Depends(validate_auth_origin)])
def execute_sql(payload: SqlRequest, response: Response):
    private_response(response)
    return run_query(payload.sql)


@router.get("/tables")
def tables(response: Response, db: Session = Depends(get_db)):
    private_response(response)
    return list_tables(db)


@router.get("/tables/{table_name}")
def table_rows(
    table_name: str,
    response: Response,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    q: str = Query("", max_length=200),
    sort_by: str = Query("", max_length=63),
    sort_dir: Literal["asc", "desc"] = "asc",
    db: Session = Depends(get_db),
):
    private_response(response)
    return read_table(db, table_name, page, page_size, q, sort_by, sort_dir)


class AdminUser(PublicUser):
    is_active: bool
    created_at: datetime


class AdminDocument(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    source_type: str
    download_status: str | None
    owner: str | None
    announcement: str | None
    created_at: datetime


class DocumentList(BaseModel):
    items: list[AdminDocument]
    total: int
    page: int
    page_size: int


@router.get("/stats")
def stats(response: Response, db: Session = Depends(get_db)):
    private_response(response)
    count = lambda model: db.scalar(select(func.count()).select_from(model)) or 0
    sources = dict(
        db.execute(
            select(Document.source_type, func.count())
            .where(Document.deleted_at.is_(None))
            .group_by(Document.source_type)
        ).all()
    )
    return {
        "users": count(User),
        "announcements": count(Announcement),
        "documents": sum(sources.values()),
        "announcement_documents": sources.get("announcement", 0),
        "uploaded_documents": sources.get("user_upload", 0),
        "generated_documents": sources.get("generated", 0),
    }


@router.get("/users", response_model=list[AdminUser])
def users(response: Response, db: Session = Depends(get_db)):
    private_response(response)
    return db.scalars(select(User).order_by(User.created_at.desc(), User.id)).all()


@router.post(
    "/users",
    response_model=AdminUser,
    status_code=201,
    dependencies=[Depends(validate_auth_origin)],
)
def create_user(
    payload: LoginRequest, response: Response, db: Session = Depends(get_db)
):
    private_response(response)
    if db.scalar(
        select(User.id).where(func.lower(User.username) == payload.username.lower())
    ):
        raise HTTPException(409, "이미 사용 중인 아이디입니다.")
    user = User(
        username=payload.username,
        password_hash=hash_password(payload.password),
        is_admin=False,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "이미 사용 중인 아이디입니다.") from None
    db.refresh(user)
    return user


@router.get("/documents", response_model=DocumentList)
def documents(
    response: Response,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    q: str = Query("", max_length=200),
    source_type: Literal["", "announcement", "user_upload", "generated"] = "",
    download_status: Literal["", "pending", "completed", "failed", "none"] = "",
    sort_by: Literal[
        "name", "source_type", "owner", "download_status", "created_at"
    ] = "created_at",
    sort_dir: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
):
    private_response(response)
    query = (
        select(Document, User.username, Announcement.title)
        .outerjoin(User, User.id == Document.owner_id)
        .outerjoin(Announcement, Announcement.id == Document.announcement_id)
        .where(Document.deleted_at.is_(None))
    )
    if q.strip():
        query = query.where(
            or_(
                *[
                    func.strpos(func.lower(column), func.lower(q.strip())) > 0
                    for column in (Document.name, User.username, Announcement.title)
                ]
            )
        )
    if source_type:
        query = query.where(Document.source_type == source_type)
    if download_status == "none":
        query = query.where(Document.download_status.is_(None))
    elif download_status:
        query = query.where(Document.download_status == download_status)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    sort_column = {
        "name": Document.name,
        "source_type": Document.source_type,
        "owner": func.coalesce(User.username, Announcement.title),
        "download_status": Document.download_status,
        "created_at": Document.created_at,
    }[sort_by]
    order = sort_column.asc() if sort_dir == "asc" else sort_column.desc()
    rows = db.execute(
        query.order_by(order.nulls_last(), Document.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    items = [
        AdminDocument(
            id=d.id,
            name=d.name,
            source_type=d.source_type,
            download_status=d.download_status,
            owner=owner,
            announcement=title,
            created_at=d.created_at,
        )
        for d, owner, title in rows
    ]
    return DocumentList(items=items, total=total, page=page, page_size=page_size)
