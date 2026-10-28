"""Private saved announcements and uploaded document versions."""

import hashlib
import mimetypes
import os
from pathlib import Path
import re
import tempfile
import uuid
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from app.models import (
    Announcement,
    Preparation,
    Folder,
    Document,
    DocumentBlock,
    DocumentVersion,
    DocumentCategory,
    ProcessingJob,
)
from app.schemas.workspace import SavedPreparation, StoredDocument
from app.services.notices import normalize_notice
from app.services.notice_store import storage_root, storage_path

SUPPORTED = {
    ".zip",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".hwp",
    ".hwpx",
    ".docx",
    ".xlsx",
    ".pptx",
}


def lock_preparation(db, owner_id, announcement_id):
    # Serialize first-save, folder creation and file version writes across API workers.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": "docuflow:preparation:" + str(owner_id) + ":" + announcement_id},
    )


def ensure_preparation(db, owner_id, announcement_id):
    announcement = db.get(Announcement, announcement_id)
    if announcement is None:
        raise HTTPException(404, "공고를 찾을 수 없습니다.")
    lock_preparation(db, owner_id, announcement_id)
    preparation = db.scalar(
        select(Preparation).where(
            Preparation.owner_id == owner_id,
            Preparation.announcement_id == announcement_id,
        )
    )
    if preparation is None:
        root = db.scalar(
            select(Folder).where(
                Folder.owner_id == owner_id, Folder.parent_id.is_(None)
            )
        )
        if root is None:
            raise HTTPException(503, "사용자 저장 공간을 찾을 수 없습니다.")
        folder = Folder(
            owner_id=owner_id,
            parent_id=root.id,
            name=announcement.title[:180] + " [" + announcement.id + "]",
        )
        db.add(folder)
        db.flush()
        preparation = Preparation(
            owner_id=owner_id, announcement_id=announcement_id, folder_id=folder.id
        )
        db.add(preparation)
        db.flush()
    return preparation, announcement


def document_view(doc, version, category=None):
    size = (
        f"{version.byte_size / 1024:.1f} KB"
        if version.byte_size < 1048576
        else f"{version.byte_size / 1048576:.1f} MB"
    )
    return StoredDocument(
        id=doc.id,
        name=doc.name,
        size=size,
        byteSize=version.byte_size,
        category=category or "미분류",
        relativePath=doc.relative_path,
        downloadUrl="/api/preparations/"
        + str(doc.preparation_id)
        + "/files/"
        + str(doc.id),
        versionId=version.id,
        versionNumber=version.version_number,
        processingStatus=version.extraction_status,
        createdAt=doc.created_at,
    )


def preparation_views(db, owner_id, pairs):
    if not pairs:
        return []
    identifiers = [p.id for p, _ in pairs]
    documents = {}
    rows = db.execute(
        select(Document, DocumentVersion, DocumentCategory.name)
        .join(
            DocumentVersion,
            (DocumentVersion.document_id == Document.id)
            & DocumentVersion.is_current.is_(True),
        )
        .outerjoin(DocumentCategory, Document.category_id == DocumentCategory.id)
        .where(
            Document.owner_id == owner_id,
            Document.preparation_id.in_(identifiers),
            Document.source_type == "user_upload",
            Document.deleted_at.is_(None),
        )
        .order_by(Document.created_at, Document.id)
    ).all()
    for doc, version, category in rows:
        documents.setdefault(doc.preparation_id, []).append(
            document_view(doc, version, category)
        )
    official = {}
    attachments = db.execute(
        select(Document, DocumentVersion)
        .outerjoin(
            DocumentVersion,
            (DocumentVersion.document_id == Document.id)
            & DocumentVersion.is_current.is_(True),
        )
        .where(
            Document.source_type == "announcement",
            Document.deleted_at.is_(None),
            Document.announcement_id.in_([a.id for _, a in pairs]),
        )
    ).all()
    for doc, version in attachments:
        official.setdefault(doc.announcement_id, []).append(
            dict(
                name=doc.name,
                ext=Path(doc.name).suffix.lstrip(".").lower() or "file",
                downloadUrl=(
                    "/api/notices/files/" + str(doc.id)
                    if version
                    else (doc.source_url or "")
                ),
                ocrStatus=(
                    "done"
                    if version and version.extraction_status == "completed"
                    else "pending"
                ),
            )
        )
    return [
        SavedPreparation(
            id=p.id,
            notice=normalize_notice(
                {
                    **a.raw_payload,
                    "pblancId": a.id,
                    "pblancNm": a.title,
                    "_storedFiles": official.get(a.id, []),
                }
            ),
            documents=documents.get(p.id, []),
        )
        for p, a in pairs
    ]


def validate_upload_path(filename, relative_path):
    name = str(filename or "")
    path = (relative_path or name).replace("\\", "/")
    parts = path.split("/")
    if (
        not name.strip()
        or len(path) > 1024
        or "/" in name
        or "\\" in name
        or any(
            not p.strip()
            or p in (".", "..")
            or ":" in p
            or len(p) > 255
            or re.search(r"[\x00-\x1f\x7f]", p)
            for p in parts
        )
        or parts[-1] != name
    ):
        raise HTTPException(422, "파일 이름이나 폴더 경로가 올바르지 않습니다.")
    if Path(name).suffix.lower() not in SUPPORTED:
        raise HTTPException(415, "지원하지 않는 파일 형식입니다.")
    return name, "/".join(parts), parts[:-1]


def upload_document(db, owner_id, announcement_id, upload, relative_path):
    name, relative, folders = validate_upload_path(upload.filename, relative_path)
    maximum = max(1, int(os.getenv("USER_UPLOAD_MAX_MB", "50"))) * 1024 * 1024
    incoming = storage_root() / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    temporary, published = None, None
    committed = False
    try:
        digest, size = hashlib.sha256(), 0
        with tempfile.NamedTemporaryFile(
            dir=incoming, prefix="upload-", suffix=".part", delete=False
        ) as out:
            temporary = Path(out.name)
            while chunk := upload.file.read(1024 * 1024):
                size += len(chunk)
                if size > maximum:
                    raise HTTPException(
                        413, f"파일 크기는 {maximum // 1048576}MB 이하여야 합니다."
                    )
                digest.update(chunk)
                out.write(chunk)
        if not size:
            raise HTTPException(422, "빈 파일은 업로드할 수 없습니다.")
        preparation, _ = ensure_preparation(db, owner_id, announcement_id)
        parent = preparation.folder_id
        for segment in folders:
            folder = db.scalar(
                select(Folder).where(
                    Folder.owner_id == owner_id,
                    Folder.parent_id == parent,
                    Folder.name == segment,
                )
            )
            if folder is None:
                folder = Folder(owner_id=owner_id, parent_id=parent, name=segment)
                db.add(folder)
                db.flush()
            parent = folder.id
        doc = db.scalar(
            select(Document).where(
                Document.owner_id == owner_id,
                Document.preparation_id == preparation.id,
                Document.source_type == "user_upload",
                Document.relative_path == relative,
                Document.deleted_at.is_(None),
            )
        )
        if doc is None:
            doc = Document(
                owner_id=owner_id,
                folder_id=parent,
                preparation_id=preparation.id,
                source_type="user_upload",
                name=name,
                relative_path=relative,
            )
            db.add(doc)
            db.flush()
        versions = db.scalars(
            select(DocumentVersion).where(DocumentVersion.document_id == doc.id)
        ).all()
        sha = digest.hexdigest()
        version = next((v for v in versions if v.sha256 == sha), None)
        for old in versions:
            old.is_current = False
        db.flush()
        if version is None:
            version_id = uuid.uuid4()
            key = "users/" + str(owner_id) + "/" + str(doc.id) + "/" + str(version_id)
            target = storage_path(key)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temporary, target)
            temporary = None
            published = target
            version = DocumentVersion(
                id=version_id,
                document_id=doc.id,
                version_number=max((v.version_number for v in versions), default=0) + 1,
                sha256=sha,
                storage_key=key,
                mime_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
                byte_size=size,
                is_current=True,
            )
            db.add(version)
        else:
            version.is_current = True
            if not storage_path(version.storage_key).is_file():
                target = storage_path(version.storage_key)
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temporary, target)
                temporary = None
        db.flush()
        # Durable handoff for the automatic processing pipeline. No manual start button.
        db.execute(
            insert(ProcessingJob)
            .values(
                owner_id=owner_id,
                version_id=version.id,
                stage="extract",
                pipeline_version="document-v1",
            )
            .on_conflict_do_nothing(
                index_elements=["version_id", "stage", "pipeline_version"]
            )
        )
        category = (
            db.scalar(
                select(DocumentCategory.name).where(
                    DocumentCategory.id == doc.category_id
                )
            )
            if doc.category_id
            else None
        )
        result = document_view(doc, version, category)
        db.commit()
        committed = True
        return result
    except Exception:
        db.rollback()
        if published and not committed:
            published.unlink(missing_ok=True)
        raise
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def owned_original(db, owner_id, preparation_id, document_id):
    row = db.execute(
        select(Document, DocumentVersion)
        .join(
            DocumentVersion,
            (DocumentVersion.document_id == Document.id)
            & DocumentVersion.is_current.is_(True),
        )
        .where(
            Document.id == document_id,
            Document.owner_id == owner_id,
            Document.preparation_id == preparation_id,
            Document.source_type == "user_upload",
            Document.deleted_at.is_(None),
        )
    ).first()
    if row is None:
        raise HTTPException(404, "파일을 찾을 수 없습니다.")
    doc, version = row
    path = storage_path(version.storage_key)
    if not path.is_file():
        raise HTTPException(404, "파일 원본을 찾을 수 없습니다.")
    return path, doc.name, version.mime_type
