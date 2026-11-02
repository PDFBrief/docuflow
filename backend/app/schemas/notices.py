from typing import Literal
from pydantic import BaseModel, Field


class NoticeFile(BaseModel):
    name: str
    ext: str
    downloadUrl: str = ""
    ocrStatus: Literal["done", "running", "pending"] = "pending"


class Notice(BaseModel):
    id: str
    title: str
    agency: str
    executingAgency: str = ""
    applicationMethod: str = ""
    contact: str = ""
    applicationUrl: str = ""
    overview: str = ""
    updatedAt: str = ""
    category: str
    regions: list[str]
    target: str = ""
    applyStart: str | None = None
    applyEnd: str | None = None
    applicationPeriod: str = ""
    status: Literal["open", "closing", "upcoming", "closed", "unknown"] = "unknown"
    dDay: int | None = None
    views: int = 0
    createdAt: str = ""
    url: str = ""
    description: str = ""
    keywords: str = ""
    files: list[NoticeFile] = Field(default_factory=list)


class NoticeResponse(BaseModel):
    searchMode: Literal["browse", "hybrid", "text_only"] = "browse"
    total: int
    items: list[Notice]
    page: int
    pageSize: int
    fetchedAt: str
    source: str = "기업마당 API"
    sourceTotal: int
    scannedCount: int
    truncated: bool
