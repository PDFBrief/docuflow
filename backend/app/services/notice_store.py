"""Public announcements and original files, independent of personal uploads."""

import os
from pathlib import Path
from datetime import datetime, timezone
from sqlalchemy import select, text
from fastapi import HTTPException
from app.core.config import BACKEND_ROOT
from app.database import get_session_factory
from app.models import Announcement, Document, DocumentVersion, NoticeSyncState
from app.services.notice_file_identity import attachment_identity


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


def completed_notice_ids(
    announcements, attachments, embedded_versions, *, file_exists=None
):
    """Require every declared attachment and every ZIP descendant to be usable."""
    from app.services.notices import normalize_notice

    file_exists = file_exists or (lambda key: storage_path(key).is_file())
    roots, children = {}, {}
    for doc, version in attachments:
        if doc.parent_document_id:
            children.setdefault(doc.parent_document_id, []).append((doc, version))
        else:
            roots.setdefault(doc.announcement_id, []).append((doc, version))

    def ready(doc, version, seen):
        if (
            doc.id in seen
            or not version
            or doc.download_status != "completed"
            or doc.download_error
        ):
            return False
        if version.extraction_status != "completed" or not file_exists(
            version.storage_key
        ):
            return False
        if doc.name.lower().endswith(".zip"):
            nested = children.get(doc.id, [])
            return (
                bool(nested)
                and (version.artifacts or {}).get("archive_processing") == "completed"
                and all(ready(d, v, seen | {doc.id}) for d, v in nested)
            )
        marker = (version.artifacts or {}).get("summary_embedding", {})
        return (
            (version.artifacts or {}).get("ocr_processing") == "completed"
            and marker.get("status") == "completed"
            and version.id in embedded_versions
        )

    completed = set()
    for announcement in announcements:
        declared = normalize_notice(announcement.raw_payload).files
        expected = {attachment_identity(f.downloadUrl) for f in declared if f.downloadUrl}
        actual = roots.get(announcement.id, [])
        # Missing URLs and empty/unsupported attachments cannot silently pass.
        if not declared or any(not f.downloadUrl for f in declared):
            continue
        if expected == {attachment_identity(d.source_url) for d, _ in actual} and all(
            ready(d, v, set()) for d, v in actual
        ):
            completed.add(announcement.id)
    return completed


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
        # Ignore descendants of obsolete ZIP roots, including deeper nested ZIPs.
        reachable = {doc.id for doc, _ in attachments if doc.parent_document_id is None}
        while True:
            expanded = reachable | {
                doc.id for doc, _ in attachments if doc.parent_document_id in reachable
            }
            if expanded == reachable:
                break
            reachable = expanded
        attachments = [
            (doc, version) for doc, version in attachments if doc.id in reachable
        ]
        embedded = set()
        if db.scalar(text("SELECT to_regclass('embedding_vectors')")) is not None:
            from app.models import Embedding
            from app.models.vectors import embedding_vectors
            from app.services.document_summary_embedding import MODEL_ID

            embedded = set(
                db.scalars(
                    select(Embedding.version_id)
                    .join(
                        embedding_vectors,
                        embedding_vectors.c.embedding_id == Embedding.id,
                    )
                    .where(Embedding.model_id == MODEL_ID)
                ).all()
            )
        ready_ids = completed_notice_ids(announcements, attachments, embedded)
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
            if a.id in ready_ids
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
