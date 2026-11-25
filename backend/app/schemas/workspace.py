from datetime import datetime
from uuid import UUID
from pydantic import BaseModel
from app.schemas.notices import Notice


class StoredDocument(BaseModel):
    id: UUID
    name: str
    size: str
    byteSize: int
    category: str
    sourceType: str = 'user_upload'
    draftId: UUID | None = None
    relativePath: str
    downloadUrl: str
    versionId: UUID
    versionNumber: int
    processingStatus: str
    createdAt: datetime


class SavedPreparation(BaseModel):
    id: UUID
    notice: Notice
    documents: list[StoredDocument]


class PreparationList(BaseModel):
    items: list[SavedPreparation]
