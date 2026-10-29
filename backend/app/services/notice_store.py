"""Public announcements and original files, independent of personal uploads."""

import os
from pathlib import Path
from datetime import datetime, timezone
from sqlalchemy import select
from fastapi import HTTPException
from app.core.config import BACKEND_ROOT
from app.database import get_session_factory
from app.models import Announcement, Document, DocumentVersion, NoticeSyncState


def storage_root() -> Path:
    configured = Path(os.getenv("DOCUMENT_STORAGE_PATH", str(BACKEND_ROOT / "storage")))
    return (
        configured if configured.is_absolute() else BACKEND_ROOT / configured
    ).resolve()


def storage_path(key: str) -> Path:
    root = storage_root()
    path = (root / key).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Invalid storage key")
    return path


def read_notice_snapshot():
    with get_session_factory()() as db:
        announcements = db.scalars(
            select(Announcement).order_by(
                Announcement.source_created_at.desc().nullslast(), Announcement.id
            )
        ).all()
        attachments = db.execute(
            select(Document, DocumentVersion)
            .outerjoin(
                DocumentVersion,
                (DocumentVersion.document_id == Document.id)
                & DocumentVersion.is_current.is_(True),
            )
            .where(
                Document.source_type == "announcement", Document.deleted_at.is_(None)
            )
        ).all()
        files = {}
        for doc, version in attachments:
            url = (
                "/api/notices/files/" + str(doc.id)
                if version
                else (doc.source_url or "")
            )
            files.setdefault(doc.announcement_id, []).append(
                dict(
                    name=doc.name,
                    ext=Path(doc.name).suffix.lstrip(".").lower() or "file",
                    downloadUrl=url,
                    ocrStatus=(
                        "done"
                        if version and version.extraction_status == "completed"
                        else (
                            "running"
                            if version and version.extraction_status == "running"
                            else "pending"
                        )
                    ),
                )
            )
        rows = [
            {**a.raw_payload, "_storedFiles": files.get(a.id, [])}
            for a in announcements
        ]
        state = db.get(NoticeSyncState, "bizinfo")
        fetched = max(
            (a.last_fetched_at for a in announcements if a.last_fetched_at),
            default=None,
        )
        return dict(
            rows=rows,
            total=max(len(rows), state.upstream_total if state else 0),
            fetchedAt=fetched.isoformat() if fetched else "",
        )


def get_original(document_id):
    with get_session_factory()() as db:
        row = db.execute(
            select(Document, DocumentVersion)
            .join(
                DocumentVersion,
                (DocumentVersion.document_id == Document.id)
                & DocumentVersion.is_current.is_(True),
            )
            .where(
                Document.id == document_id,
                Document.source_type == "announcement",
                Document.deleted_at.is_(None),
            )
        ).first()
        if row is None:
            raise HTTPException(404, "저장된 공고 첨부파일을 찾을 수 없습니다.")
        doc, version = row
        path = storage_path(version.storage_key)
        if not path.is_file():
            raise HTTPException(
                404, "파일 원본을 찾을 수 없습니다. 다음 수집 시 다시 다운로드합니다."
            )
        return path, doc.name, version.mime_type
