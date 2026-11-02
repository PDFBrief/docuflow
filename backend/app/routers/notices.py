from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Query, Depends, HTTPException, Response, BackgroundTasks
from app.core.auth import validate_auth_origin
from app.schemas.notices import NoticeResponse
from app.services.notices import (
    filter_notices,
    load_notices,
    normalize_notice,
    matches_notice_text,
)
from starlette.concurrency import run_in_threadpool
from app.services.announcement_search import search_announcements

router = APIRouter(prefix="/api/notices", tags=["notices"])


@router.get("", response_model=NoticeResponse)
async def list_notices(
    q: str = Query("", max_length=200),
    explorer: str = Query("", max_length=200),
    region: str = "",
    category: str = "",
    status: str = "",
    target: str = "",
    fileType: str = "",
    ocrDone: bool = False,
    sort: Literal["deadline", "latest", "views"] = "deadline",
    page: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=100),
):
    cache = await load_notices()
    search_mode = "browse"

    def split(value):
        return [v.strip() for v in value.split(",") if v.strip()]

    items = filter_notices(
        [normalize_notice(raw) for raw in cache["rows"]],
        q="",
        explorer=explorer.strip(),
        region=region,
        categories=split(category),
        statuses=split(status),
        targets=split(target),
        file_types=split(fileType.lower()),
        ocr_done=ocrDone,
        sort=sort,
    )
    if q.strip():
        search_mode = "hybrid"
        query = q.strip()
        text_matches = [item for item in items if matches_notice_text(item, query)]
        text_matches.sort(
            key=lambda item: query.casefold() not in item.title.casefold()
        )
        try:
            ranked_ids = await run_in_threadpool(search_announcements, query)
        except HTTPException as error:
            if error.status_code != 503:
                raise
            search_mode = "text_only"
            # An unavailable embedding model must not hide literal matches.
            ranked_ids = []
        by_id = {item.id: item for item in items}
        matched_ids = {item.id for item in text_matches}
        items = text_matches + [
            by_id[id] for id in ranked_ids if id in by_id and id not in matched_ids
        ]
    start = (page - 1) * pageSize
    return NoticeResponse(
        searchMode=search_mode,
        total=len(items),
        items=items[start : start + pageSize],
        page=page,
        pageSize=pageSize,
        fetchedAt=cache["fetchedAt"],
        sourceTotal=cache["total"],
        scannedCount=len(cache["rows"]),
        truncated=len(cache["rows"]) < cache["total"],
    )


@router.get("/embeddings/status")
def embedding_status():
    from sqlalchemy import func, select
    from app.database import get_session_factory
    from app.models import Announcement, AnnouncementEmbeddingJob as Job
    from app.services.announcement_embeddings import MODEL_ID
    from app.models.vectors import announcement_embeddings as vectors
    from sqlalchemy.exc import SQLAlchemyError

    try:
        with get_session_factory()() as db:
            states = dict(
                db.execute(
                    select(Job.status, func.count())
                    .where(Job.model_id == MODEL_ID)
                    .group_by(Job.status)
                ).all()
            )
            saved = db.scalar(
                select(func.count())
                .select_from(vectors)
                .where(vectors.c.model_id == MODEL_ID)
            )
            total = db.scalar(select(func.count()).select_from(Announcement))
        return dict(modelId=MODEL_ID, total=total, saved=saved, jobs=states)
    except SQLAlchemyError:
        raise HTTPException(503, "임베딩 작업 테이블을 확인해 주세요.") from None


@router.get("/sync/status")
def sync_status():
    import os
    from app.database import get_session_factory
    from app.models import NoticeSyncState
    from app.services.notice_collection import next_collection

    with get_session_factory()() as db:
        state = db.get(NoticeSyncState, "bizinfo")
        return dict(
            enabled=os.getenv("NOTICE_SYNC_ENABLED", "true").lower()
            in ("1", "true", "yes"),
            timezone="Asia/Seoul",
            schedule="14:00",
            nextRunAt=next_collection().isoformat(),
            status=state.status if state else "idle",
            lastScheduledDate=state.last_scheduled_date if state else None,
            startedAt=state.started_at if state else None,
            finishedAt=state.finished_at if state else None,
            notices=state.notice_count if state else 0,
            downloaded=state.downloaded_count if state else 0,
            failed=state.failed_count if state else 0,
            error=state.error_message if state else None,
        )


@router.get("/files/{document_id}")
def download_notice_file(document_id: UUID):
    from fastapi.responses import FileResponse
    from app.services.notice_store import get_original

    path, name, mime = get_original(document_id)
    return FileResponse(
        path,
        filename=name,
        media_type=mime,
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.post("/refresh", status_code=202, dependencies=[Depends(validate_auth_origin)])
def refresh_notices(response: Response, background_tasks: BackgroundTasks):
    from app.services.notice_collection import collect_notices

    response.headers["Cache-Control"] = "no-store"
    try:
        # Always bypass the upstream cache. Refresh announcement content and attachment
        # metadata now; the scheduled collector handles downloading original binaries.
        result = collect_notices(download_files=True)
    except SQLAlchemyError:
        raise HTTPException(
            503, "공고 갱신에 실패했습니다. 잠시 후 다시 시도해 주세요."
        ) from None
    if result["status"] == "skipped":
        raise HTTPException(
            409, "공고를 수집하고 있습니다. 잠시 후 다시 새로고침해 주세요."
        )
    if result["status"] == "failed":
        raise HTTPException(
            502, result.get("error") or "기업마당에서 최신 공고를 가져오지 못했습니다."
        )
    return result
