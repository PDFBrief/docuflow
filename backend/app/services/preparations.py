"""Private saved announcements and uploaded document versions."""

from app.services.processing_diagnostics import diagnostic_stage, diagnosed

from datetime import datetime, timezone
import hashlib
import logging
import mimetypes
import os
from pathlib import Path
import re
import tempfile
import uuid
from fastapi import HTTPException
from sqlalchemy import delete, select, text, update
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
    Chunk,
    ChunkBlock,
)
from app.schemas.workspace import SavedPreparation, StoredDocument
from app.services.notices import normalize_notice
from app.services.notice_store import storage_root, storage_path
from app.services.paddle_ocr_service import PaddleOCRService
from app.services.document_page_diff import reuse_source_version
from app.services.document_page_embedding import ensure_version_page_embeddings
from app.services.document_summary_embedding import (
    process_version as process_summary_embedding,
)
from app.services.text_extractor import (
    ImageBlock,
    TableBlock,
    TextBlock,
    extract_document_content,
)

from app.services.document_paragraph_embedding import (
    ensure_version_paragraph_embeddings,
)
from app.models.document_paragraphs import DocumentParagraph
from app.services.pipeline_runtime import blocking_work

log = logging.getLogger(__name__)

SUPPORTED = {
    ".zip",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
    ".hwp",
    ".hwpx",
    ".docx",
    ".xls",
    ".xlsx",
    ".pptx",
}


def lock_preparation(db, owner_id, announcement_id):
    # Serialize first-save, folder creation and file version writes across API workers.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": "docuflow:preparation:" + str(owner_id) + ":" + announcement_id},
    )


def ensure_preparation(db, owner_id, announcement_id, *, allow_create=True):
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
    if not allow_create and (preparation is None or preparation.status == "archived"):
        raise HTTPException(409, "먼저 공고를 준비 목록에 담아 주세요.")
    if preparation is not None and preparation.status == "archived":
        preparation.status = "preparing"
        db.flush()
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


def document_view(doc, version, category=None, draft_id=None):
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
        sourceType=doc.source_type,
        draftId=draft_id,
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
            Document.source_type.in_(["user_upload", "generated"]),
            Document.deleted_at.is_(None),
        )
        .order_by(Document.created_at, Document.id)
    ).all()
    from app.services.document_readiness import completed_embedding_version_ids

    ready_versions = completed_embedding_version_ids(db) if rows else set()
    # A generated file is a draft only when the persisted draft points to it.
    # Other generated documents must never be presented as uploaded evidence or drafts.
    from app.services.document_origins import draft_output_ids
    generated_ids = [doc.id for doc, _, _ in rows if doc.source_type == 'generated']
    draft_ids = draft_output_ids(db, owner_id, identifiers, generated_ids)
    for doc, version, category in rows:
        if version.extraction_status != "completed":
            continue
        if doc.source_type == "user_upload" and version.id not in ready_versions:
            continue
        documents.setdefault(doc.preparation_id, []).append(
            document_view(doc, version, category, draft_ids.get((doc.preparation_id, doc.id)))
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


def upload_document(db, owner_id, announcement_id, upload, relative_path, *, defer_processing=False):
    name, relative, folders = validate_upload_path(upload.filename, relative_path)
    maximum = max(1, int(os.getenv("USER_UPLOAD_MAX_MB", "50"))) * 1024 * 1024
    incoming = storage_root() / "incoming"
    blocking_work(incoming.mkdir, parents=True, exist_ok=True)
    temporary, published = None, None
    staged = {}
    committed = False
    try:

        def stage_file():
            digest, size = hashlib.sha256(), 0
            with tempfile.NamedTemporaryFile(
                dir=incoming, prefix="upload-", suffix=".part", delete=False
            ) as out:
                staged["temporary"] = Path(out.name)
                while chunk := upload.file.read(1024 * 1024):
                    size += len(chunk)
                    if size > maximum:
                        raise HTTPException(
                            413, f"파일 크기는 {maximum // 1048576}MB 이하여야 합니다."
                        )
                    digest.update(chunk)
                    out.write(chunk)
            return digest, size

        digest, size = blocking_work(stage_file)
        temporary = staged["temporary"]
        if not size:
            raise HTTPException(422, "빈 파일은 업로드할 수 없습니다.")
        preparation, _ = ensure_preparation(
            db, owner_id, announcement_id, allow_create=False
        )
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
            suffix = Path(name).suffix.lower()
            key = (
                "users/"
                + str(owner_id)
                + "/"
                + str(doc.id)
                + "/"
                + str(version_id)
                + suffix
            )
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
                pipeline_version="chat-upload-v1" if defer_processing else "document-v1",
            )
            .on_conflict_do_nothing(
                index_elements=["version_id", "stage", "pipeline_version"]
            )
        )
        if defer_processing:
            # An explicit re-upload may retry a failed/cancelled job; never reset running work.
            db.execute(update(ProcessingJob).where(
                ProcessingJob.version_id == version.id,
                ProcessingJob.pipeline_version == "chat-upload-v1",
                ProcessingJob.stage == "extract",
                ProcessingJob.status.in_(["failed", "cancelled"]),
            ).values(status="queued", attempt=0, cancel_requested=False,
                     error_message=None, finished_at=None, available_at=datetime.now(timezone.utc)))
        extracted_now = version.full_text is None or not version.full_text.strip()
        if extracted_now and not defer_processing:
            process_uploaded_version(
                db,
                version.id,
                (
                    published
                    if published is not None
                    else storage_path(version.storage_key)
                ),
            )
        if not extracted_now and not defer_processing:
            from app.services.document_processing import ensure_document_embeddings

            ensure_document_embeddings(db, version, atomic=True)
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
    except BaseException:
        try:
            db.rollback()
        finally:
            if published and not committed:
                blocking_work(published.unlink, missing_ok=True)
        raise
    finally:
        if temporary:
            blocking_work(temporary.unlink, missing_ok=True)
        elif staged.get("temporary"):
            blocking_work(staged["temporary"].unlink, missing_ok=True)


def resolve_source_path(db, version_id, source_path):
    """Resolve a version to an actual filesystem path for extraction."""
    if source_path is not None:
        path = Path(source_path)
        if path.exists():
            return path
        candidate = str(source_path).strip()
        if candidate and candidate != str(version_id):
            try:
                uuid.UUID(candidate)
            except ValueError:
                raise FileNotFoundError(
                    f"Document source path does not exist: {source_path}"
                )

    version = db.get(DocumentVersion, version_id)
    if version is None:
        raise HTTPException(404, "문서 버전을 찾을 수 없습니다.")

    resolved = storage_path(version.storage_key)
    if resolved.is_file():
        return resolved

    doc = db.get(Document, version.document_id)
    suffix = Path(doc.name).suffix.lower() if doc and doc.name else ""
    alternative = resolved.with_name(resolved.name + suffix)
    if alternative.is_file():
        return alternative

    raise FileNotFoundError(
        f"Document source file not found for version {version_id}: {version.storage_key}"
    )


def uploaded_document_embedding_completed(db, version):
    artifacts = version.artifacts or {}
    page_marker = artifacts.get("page_summary_embedding") or {}
    summary_marker = artifacts.get("summary_embedding") or {}
    return (
        page_marker.get("status") in {"completed", "skipped"}
        and summary_marker.get("status") == "completed"
    )


# 오류 확인용 코드: 단계별 식별자·소요 시간·원래 예외를 기록한다.
@diagnosed("uploaded_document")
def process_uploaded_version(
    db,
    version_id,
    source_path,
    *,
    run_ocr: bool = True,
    strict_ocr: bool = False,
    ocr_language: str = "korean",
    ocr_service: PaddleOCRService | None = None,
    include_embeddings: bool = True,
):
    """Extract a version; user uploads also summarize/embed by default.

    Notice collection passes include_embeddings=False and owns the embedding
    pipeline separately, so OCR can be committed before model inference.
    """
    version = db.get(DocumentVersion, version_id)
    if version is None:
        raise HTTPException(404, "문서 버전을 찾을 수 없습니다.")

    resolved_path = resolve_source_path(db, version_id, source_path)

    version.extraction_status = "running"
    version.error_message = None
    db.flush()
    try:
        if not include_embeddings:
            # Invalidate an older whole-document result before extraction, never
            # after another function has already finished embedding this version.
            version.artifacts = {
                **(version.artifacts or {}),
                "summary_embedding": {"status": "pending"},
            }
        save_document_blocks(
            db,
            version_id,
            resolved_path,
            run_ocr=run_ocr,
            strict_ocr=strict_ocr,
            ocr_language=ocr_language,
            ocr_service=ocr_service,
        )
        if strict_ocr and run_ocr:
            version.artifacts = {
                **(version.artifacts or {}),
                "ocr_processing": "completed",
            }

        if include_embeddings:
            # 오류 확인용 코드: 실제 임베딩 오류가 UUID 오류로 무시되지 않게 분리한다.
            try:
                uuid.UUID(str(version.id))
            except (TypeError, ValueError, AttributeError):
                valid_version_id = False
            else:
                valid_version_id = True

            if valid_version_id:
                page_result = ensure_version_page_embeddings(db, version.id)
                page_status = page_result.get("status", "skipped")
                if page_status in {"completed", "skipped"}:
                    version.artifacts = {
                        **(version.artifacts or {}),
                        "page_summary_embedding": {
                            **(version.artifacts or {}).get(
                                "page_summary_embedding", {}
                            ),
                            "status": page_status,
                            "reason": page_result.get("reason"),
                            "pages": page_result.get("pages", 0),
                        },
                    }
            if valid_version_id and not uploaded_document_embedding_completed(
                db, version
            ):
                summary_result = process_summary_embedding(db, version.id)
                if summary_result.get("status") != "completed":
                    raise RuntimeError("업로드 문서 요약 임베딩이 실패했습니다.")

        if include_embeddings and valid_version_id:
            ensure_version_paragraph_embeddings(db, version.id)
        version.extraction_status = "completed"
        version.error_message = None
        db.flush()
        return True
    except Exception as exc:  # pragma: no cover - defensive pipeline handling
        # 오류 확인용 코드: 실패한 세션에 추가 flush 없이 최초 예외를 보존한다.
        log.exception(
            "문서 처리 실패 | version=%s | source=%s", version_id, resolved_path
        )
        # A failed flush makes the session unusable until the caller rolls back.
        # Do not mask the original database error with PendingRollbackError.
        if db.is_active:
            version.extraction_status = "failed"
            version.error_message = str(exc)
        raise


def _block_type_for(block) -> str:
    if isinstance(block, TextBlock):
        return "paragraph"
    if isinstance(block, TableBlock):
        return "table"
    if isinstance(block, ImageBlock):
        return "image"
    return "other"


def _block_source_locator(block) -> dict:
    page_number = None
    if getattr(block, "page_index", None) is not None:
        page_number = block.page_index + 1
    elif getattr(block, "section_index", None) is not None:
        page_number = block.section_index + 1
    elif getattr(block, "paragraph_index", None) is not None:
        page_number = block.paragraph_index + 1

    if isinstance(block, TextBlock):
        return {
            "section_index": block.section_index,
            "paragraph_index": block.paragraph_index,
            "paragraph_path": block.paragraph_path,
            "bbox": list(block.bbox) if block.bbox else None,
            "page_number": page_number,
        }
    if isinstance(block, TableBlock):
        return {
            "table_index": block.table_index,
            "section_index": block.section_index,
            "paragraph_index": block.paragraph_index,
            "paragraph_path": block.paragraph_path,
            "bbox": list(block.bbox) if block.bbox else None,
            "page_number": page_number,
        }
    if isinstance(block, ImageBlock):
        return {
            "image_index": block.image_index,
            "image_id": block.image_id,
            "asset_path": block.asset_path,
            "image_path": str(block.image_path),
            "bbox": list(block.bbox) if block.bbox else None,
            "page_number": page_number,
        }
    return {}


def _table_rows_to_list(block: TableBlock):
    return [
        [cell.strip() if cell is not None else "" for cell in row] for row in block.rows
    ]


def _remove_null_characters(value):
    """Remove NULs that PostgreSQL text and JSONB cannot store."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [_remove_null_characters(item) for item in value]
    if isinstance(value, dict):
        return {key: _remove_null_characters(item) for key, item in value.items()}
    return value


# 오류 확인용 코드: 단계별 식별자·소요 시간·원래 예외를 기록한다.
@diagnosed("extract_and_store_blocks")
def save_document_blocks(
    db,
    version_id,
    source_path,
    *,
    run_ocr: bool = True,
    strict_ocr: bool = False,
    ocr_language: str = "korean",
    ocr_service: PaddleOCRService | None = None,
):
    """Extract document blocks and persist them in document order to document_blocks."""
    version = db.get(DocumentVersion, version_id)
    if version is None:
        raise HTTPException(404, "문서 버전을 찾을 수 없습니다.")
    # 오류 확인용 코드: 이 단계의 실패 위치와 원래 예외를 기록한다.
    with diagnostic_stage(
        "document_parse", version_id=version_id, source_path=source_path
    ):
        blocks = blocking_work(extract_document_content, source_path)
    if run_ocr and PaddleOCRService is None:
        raise RuntimeError(
            "PaddleOCR is not installed. Install paddleocr and the matching paddlepaddle package before OCR-enabled extraction."
        )
    service = (
        ocr_service
        if ocr_service is not None
        else (PaddleOCRService(language=ocr_language) if run_ocr else None)
    )
    # Keep OCR text for identical image bytes, even when the page moved.
    ocr_cache = {}
    signature = blocking_work(service.cache_signature) if service is not None else None
    reuse_ids = [version_id]
    previous_version = reuse_source_version(db, version)
    if previous_version is not None:
        reuse_ids.append(previous_version.id)
    for previous in db.scalars(
        select(DocumentBlock).where(DocumentBlock.version_id.in_(reuse_ids))
    ).all():
        locator = previous.source_locator or {}
        if (
            previous.extraction_method == "ocr"
            and locator.get("ocr_signature") == signature
        ):
            ocr_cache[locator.get("image_sha256")] = (
                previous.content,
                previous.confidence,
            )
    db.execute(
        select(DocumentVersion.id)
        .where(DocumentVersion.id == version_id)
        .with_for_update()
    )
    db.execute(
        delete(DocumentParagraph).where(DocumentParagraph.version_id == version_id)
    )
    version.artifacts = {
        **(version.artifacts or {}),
        "paragraph_embedding": {"status": "pending"},
    }
    db.execute(delete(ChunkBlock).where(ChunkBlock.version_id == version_id))
    db.execute(delete(Chunk).where(Chunk.version_id == version_id))
    db.execute(delete(DocumentBlock).where(DocumentBlock.version_id == version_id))
    db.flush()

    rows: list[DocumentBlock] = []
    for block_index, block in enumerate(blocks):
        locator = _block_source_locator(block)
        confidence = None
        if isinstance(block, TextBlock):
            content = block.text.strip()
            extraction_method = "direct"
            table_data = None
        elif isinstance(block, TableBlock):
            rows_value = _table_rows_to_list(block)
            content = "\n".join(" | ".join(row) for row in rows_value)
            extraction_method = "direct"
            table_data = {"rows": rows_value}
        elif isinstance(block, ImageBlock):
            content = ""
            extraction_method = "ocr" if service is not None else "direct"
            if service is not None:
                try:

                    def image_digest():
                        with Path(block.image_path).open("rb") as image_file:
                            return hashlib.file_digest(image_file, "sha256").hexdigest()

                    image_hash = blocking_work(image_digest)
                    cached = ocr_cache.get(image_hash)
                    if cached is not None:
                        content, confidence = cached
                    else:
                        # 오류 확인용 코드: 이 단계의 실패 위치와 원래 예외를 기록한다.
                        with diagnostic_stage(
                            "image_ocr",
                            version_id=version_id,
                            block=block_index,
                            image_path=block.image_path,
                        ):
                            result = blocking_work(service.ocr_file, block.image_path)
                            content, confidence = result.text.strip(), result.confidence
                        ocr_cache[image_hash] = (content, confidence)
                    locator.update(image_sha256=image_hash, ocr_signature=signature)
                except Exception as error:
                    # 오류 확인용 코드: OCR 내부 예외와 이미지 위치를 보존한다.
                    log.exception(
                        "이미지 OCR 실패 | version=%s | block=%s | image=%s | strict=%s",
                        version_id,
                        block_index,
                        block.image_path,
                        strict_ocr,
                    )
                    if strict_ocr:
                        raise RuntimeError(
                            "첨부파일 이미지 OCR에 실패했습니다."
                        ) from error
                    content = ""
            table_data = None
        else:
            content = str(block)
            extraction_method = "direct"
            table_data = None

        # Apply at the storage boundary to cover direct extraction, tables,
        # fresh/cached OCR, and the full text/chunks derived from these rows.
        content = _remove_null_characters(content)
        table_data = _remove_null_characters(table_data)
        locator = _remove_null_characters(locator)

        page_number = None
        if getattr(block, "page_index", None) is not None:
            page_number = block.page_index + 1
        elif getattr(block, "section_index", None) is not None:
            page_number = block.section_index + 1
        elif (
            isinstance(block, (TextBlock, TableBlock))
            and getattr(block, "paragraph_index", None) is not None
        ):
            page_number = block.paragraph_index + 1

        row = DocumentBlock(
            version_id=version_id,
            block_index=block_index,
            block_type=_block_type_for(block),
            page_number=page_number,
            source_locator=locator,
            content=content,
            table_data=table_data,
            extraction_method=extraction_method,
            confidence=confidence,
        )
        rows.append(row)
        db.add(row)

    db.flush()
    version.full_text = "\n\n".join(
        row.content.strip() for row in rows if row.content and row.content.strip()
    )
    version.extraction_status = "completed"
    db.flush()

    chunk_rows: list[tuple[DocumentBlock, Chunk]] = []
    for chunk_index, row in enumerate(rows):
        if not row.content or not row.content.strip():
            continue
        chunk = Chunk(
            version_id=version_id,
            chunk_index=chunk_index,
            content=row.content.strip(),
            token_count=0,
            chunk_metadata={
                "block_id": str(row.id),
                "block_type": row.block_type,
            },
        )
        db.add(chunk)
        chunk_rows.append((row, chunk))
    db.flush()

    for source_row, chunk in chunk_rows:
        if source_row.id is None or chunk.id is None:
            continue
        db.add(
            ChunkBlock(
                chunk_id=chunk.id,
                block_id=source_row.id,
                version_id=version_id,
            )
        )
    db.flush()
    return rows


def owned_original(db, owner_id, preparation_id, document_id):
    row = db.execute(
        select(Document, DocumentVersion)
        .join(
            DocumentVersion,
            (DocumentVersion.document_id == Document.id)
            & DocumentVersion.is_current.is_(True),
        )
        .join(Preparation, Document.preparation_id == Preparation.id)
        .where(
            Preparation.status != "archived",
            Document.id == document_id,
            Document.owner_id == owner_id,
            Document.preparation_id == preparation_id,
            Document.source_type.in_(["user_upload", "generated"]),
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
