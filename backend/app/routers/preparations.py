from uuid import UUID
import httpx
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.auth import validate_auth_origin
from app.dependencies import get_db, get_current_user, get_async_db, get_current_user_id
from app.services.pipeline_runtime import run_pipeline
from app.models import (
    User,
    Preparation,
    Announcement,
    Document,
    DocumentVersion,
    Draft,
    ProcessingJob,
)
from app.schemas.workspace import PreparationList, SavedPreparation, StoredDocument
from app.services.preparations import (
    ensure_preparation,
    preparation_views,
    upload_document,
    owned_original,
    lock_preparation,
)

router = APIRouter(prefix="/api/preparations", tags=["preparations"])


def private(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie"


@router.get("", response_model=PreparationList)
def list_preparations(
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    pairs = db.execute(
        select(Preparation, Announcement)
        .join(Announcement, Preparation.announcement_id == Announcement.id)
        .where(Preparation.owner_id == user.id, Preparation.status != "archived")
        .order_by(Preparation.created_at, Preparation.id)
    ).all()
    return PreparationList(items=preparation_views(db, user.id, pairs))


@router.put(
    "/{announcement_id}",
    response_model=SavedPreparation,
    dependencies=[Depends(validate_auth_origin)],
)
def save_preparation(
    announcement_id: str,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    try:
        preparation, announcement = ensure_preparation(db, user.id, announcement_id)
        result = preparation_views(db, user.id, [(preparation, announcement)])[0]
        db.commit()
        return result
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            503, "준비 목록에 저장하지 못했습니다. 잠시 후 다시 시도해 주세요."
        ) from None


@router.post(
    "/{announcement_id}/documents",
    response_model=StoredDocument,
    dependencies=[Depends(validate_auth_origin)],
)
async def upload(
    announcement_id: str,
    response: Response,
    file: UploadFile = File(...),
    relative_path: str | None = Form(None),
    background_processing: bool = Form(False),
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_async_db),
):
    private(response)
    try:
        return await run_pipeline(
            db, upload_document, user_id, announcement_id, file, relative_path,
            defer_processing=background_processing,
        )
    except (SQLAlchemyError, OSError, httpx.HTTPError, RuntimeError, ValueError):
        await db.rollback()
        raise HTTPException(
            503, "문서를 저장하거나 처리하지 못했습니다. 잠시 후 다시 시도해 주세요."
        ) from None


@router.get("/{preparation_id}/files/{document_id}/status")
def file_status(
    preparation_id: UUID, document_id: UUID, response: Response,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    private(response)
    row = db.execute(
        select(Document, DocumentVersion).join(Preparation, Preparation.id == Document.preparation_id)
        .join(DocumentVersion, (DocumentVersion.document_id == Document.id) & DocumentVersion.is_current.is_(True))
        .where(Document.id == document_id, Document.preparation_id == preparation_id,
               Document.owner_id == user.id, Preparation.owner_id == user.id,
               Preparation.status != "archived", Document.deleted_at.is_(None), Document.source_type == "user_upload")
    ).first()
    if row is None:
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    document, version = row
    # Background uploads from both the preparation screen and the chat share this pipeline.
    job = db.scalar(select(ProcessingJob).where(
        ProcessingJob.version_id == version.id, ProcessingJob.pipeline_version == "chat-upload-v1",
        ProcessingJob.stage == "extract"))
    return {"documentId": str(document.id), "versionId": str(version.id),
            "status": job.status if job else version.extraction_status,
            "queue": upload_queue(db, job) if job and job.status == "queued" else None,
            "error": "파일 처리에 실패했습니다. 파일을 확인하고 다시 첨부해 주세요." if job and job.status == "failed" else None}


def upload_queue(db, job):
    """Place of a queued upload in the single processing worker's order (counts only)."""
    current = datetime.now(timezone.utc)
    shared = (ProcessingJob.pipeline_version == "chat-upload-v1", ProcessingJob.stage == "extract")
    running = db.scalar(select(func.count()).select_from(ProcessingJob).where(*shared, ProcessingJob.status == "running"))
    if job.available_at > current:
        # A failed attempt waits before it rejoins the queue.
        return {"ahead": None, "running": running, "retrying": True}
    # The worker takes ready jobs by (created_at, id).
    ahead = db.scalar(select(func.count()).select_from(ProcessingJob).where(
        *shared, ProcessingJob.status == "queued", ProcessingJob.available_at <= current,
        or_(ProcessingJob.created_at < job.created_at,
            and_(ProcessingJob.created_at == job.created_at, ProcessingJob.id < job.id))))
    return {"ahead": ahead, "running": running, "retrying": False}


@router.get("/{preparation_id}/files/{document_id}")
def download(
    preparation_id: UUID,
    document_id: UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    path, name, mime = owned_original(db, user.id, preparation_id, document_id)
    return FileResponse(
        path,
        filename=name,
        media_type=mime,
        content_disposition_type="attachment",
        headers={
            "Cache-Control": "no-store",
            "Vary": "Cookie",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete(
    "/{preparation_id}/files/{document_id}",
    status_code=204,
    dependencies=[Depends(validate_auth_origin)],
)
def remove(
    preparation_id: UUID,
    document_id: UUID,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    preparation = db.scalar(
        select(Preparation).where(
            Preparation.id == preparation_id,
            Preparation.owner_id == user.id,
            Preparation.status != "archived",
        )
    )
    if preparation is None:
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    lock_preparation(db, user.id, preparation.announcement_id)
    doc = db.scalar(
        select(Document).where(
            Document.id == document_id,
            Document.owner_id == user.id,
            Document.preparation_id == preparation_id,
            Document.source_type.in_(("user_upload", "generated")),
            Document.deleted_at.is_(None),
        )
    )
    if doc is None:
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    if doc.source_type != "generated":
        _soft_delete(db, doc)
        return
    # 에이전트가 이 공고에서 초안을 작성·수정하는 중이면 결과 파일을 지우지 않습니다.
    # 채팅과 같은 잠금을 별도 연결로 잡아, 세션의 연결이 바뀌어도 잠금이 남지 않게 합니다.
    key = {"key": f"agent-chat:{user.id}:{preparation.announcement_id}"}
    with db.get_bind().engine.connect() as lock:
        acquired = lock.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), key)
        lock.commit()
        if not acquired:
            raise HTTPException(409, "에이전트가 이 공고의 작업을 처리 중입니다. 답변이 끝난 뒤 다시 삭제해 주세요.")
        try:
            # 초안 파일을 지우면 그 초안(항목·수정 이력)도 지워 다시 수정 대상으로 잡히지 않게 합니다.
            for draft in db.scalars(select(Draft).where(
                Draft.owner_id == user.id,
                Draft.preparation_id == preparation_id,
                Draft.output_document_id == doc.id,
            )).all():
                db.delete(draft)
            db.flush()
            _soft_delete(db, doc)
        except BaseException:
            db.rollback()
            raise
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), key)
            lock.commit()


def _soft_delete(db, doc):
    doc.deleted_at = datetime.now(timezone.utc)
    version_ids = select(DocumentVersion.id).where(
        DocumentVersion.document_id == doc.id
    )
    db.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.version_id.in_(version_ids), ProcessingJob.status == "queued"
        )
        .values(
            status="cancelled",
            cancel_requested=True,
            finished_at=datetime.now(timezone.utc),
        )
    )
    db.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.version_id.in_(version_ids), ProcessingJob.status == "running"
        )
        .values(cancel_requested=True)
    )
    db.commit()


@router.delete(
    "/{announcement_id}", status_code=204, dependencies=[Depends(validate_auth_origin)]
)
def remove_preparation(
    announcement_id: str,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    lock_preparation(db, user.id, announcement_id)
    preparation = db.scalar(
        select(Preparation).where(
            Preparation.owner_id == user.id,
            Preparation.announcement_id == announcement_id,
        )
    )
    if preparation is None:
        raise HTTPException(404, "준비 목록의 공고를 찾을 수 없습니다.")
    preparation.status = "archived"
    db.commit()
