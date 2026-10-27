from typing import Literal
from fastapi import APIRouter, Query
from app.schemas.notices import NoticeResponse
from app.services.notices import filter_notices, load_notices, normalize_notice

router = APIRouter(prefix="/api/notices", tags=["notices"])

@router.get("", response_model=NoticeResponse)
async def list_notices(
    q: str = Query("", max_length=200), explorer: str = Query("", max_length=200),
    region: str = "", category: str = "", status: str = "", target: str = "",
    fileType: str = "", ocrDone: bool = False, sort: Literal["deadline", "latest", "views"] = "deadline",
    page: int = Query(1, ge=1), pageSize: int = Query(20, ge=1, le=100),
):
    cache = await load_notices()
    def split(value):
        return [v.strip() for v in value.split(",") if v.strip()]
    items = filter_notices([normalize_notice(raw) for raw in cache["rows"]],
        q=q.strip(), explorer=explorer.strip(), region=region, categories=split(category),
        statuses=split(status), targets=split(target), file_types=split(fileType.lower()), ocr_done=ocrDone, sort=sort)
    start = (page - 1) * pageSize
    return NoticeResponse(total=len(items), items=items[start:start + pageSize], page=page, pageSize=pageSize,
        fetchedAt=cache["fetchedAt"], sourceTotal=cache["total"], scannedCount=len(cache["rows"]), truncated=len(cache["rows"]) < cache["total"])
