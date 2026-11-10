"""Daily collection; content-addressed originals and atomic version publication."""

from app.services.processing_diagnostics import diagnostic_stage, diagnosed

import asyncio
from contextlib import nullcontext
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from types import SimpleNamespace
import uuid
from datetime import datetime, time, timedelta, timezone
from urllib.parse import unquote, urljoin, urlsplit
from zipfile import BadZipFile, ZipFile
import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from app.database import get_engine, get_async_engine, get_async_session_factory
from app.services.pipeline_runtime import (
    is_async_pipeline,
    await_io,
    blocking_work,
    adapted_call,
    run_pipeline,
)
from app.models import Announcement, Document, DocumentVersion, NoticeSyncState
from app.services.notices import (
    KST,
    fetch_notice_snapshot,
    normalize_notice,
    plain,
    safe_url,
)
from app.services.notice_store import storage_path, storage_root
from app.services.notice_file_identity import attachment_identity
from app.services.paddle_ocr_service import shared_ocr_service
from app.services.document_paragraph_embedding import paragraph_embedding_completed
from app.services.document_processing import (
    ensure_document_embeddings,
    summary_embedding_completed,
)
from app.services.preparations import process_uploaded_version
from app.services.model_concurrency import worker_limit

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)
LOCK_ID = 728104140


class DownloadError(Exception):
    pass


def _failure_reason(error):
    message = str(error).strip()
    if not message:
        return type(error).__name__
    return f"{type(error).__name__}: {message[:200]}"


def _log_event(level, event, **fields):
    parts = [event]
    for key, value in fields.items():
        if value is None:
            continue
        parts.append(f"{key}={value}")
    # 오류 확인용 코드: 축약된 reason과 별도로 전체 원인 예외를 기록한다.
    log.log(
        level,
        " | ".join(parts),
        exc_info=event in {"document_extract_failed", "notice_file_failed"},
    )


def due_date(now=None):
    local = (now or datetime.now(timezone.utc)).astimezone(KST)
    return (
        local.date() if local.time() >= time(14) else local.date() - timedelta(days=1)
    )


def next_collection(now=None):
    local = (now or datetime.now(timezone.utc)).astimezone(KST)
    target = datetime.combine(local.date(), time(14), KST)
    return target if local < target else target + timedelta(days=1)


def source_datetime(value):
    value = plain(value)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def allowed_download_url(url):
    parsed = urlsplit(url)
    hosts = {"www.bizinfo.go.kr", "bizinfo.go.kr"}
    hosts.update(
        h.strip().lower()
        for h in os.getenv("NOTICE_ATTACHMENT_HOSTS", "").split(",")
        if h.strip()
    )
    if (
        parsed.scheme not in ("http", "https")
        or parsed.hostname not in hosts
        or parsed.username
        or parsed.password
    ):
        raise DownloadError("첨부파일 호스트가 허용 목록에 없습니다.")
    if parsed.port not in (None, 80, 443):
        raise DownloadError("허용되지 않은 첨부파일 포트입니다.")
    return url


def _download_extension(
    url: str,
    *,
    filename: str | None = None,
    mime_type: str | None = None,
) -> str:
    if filename:
        candidate = Path(unquote(filename)).name.strip()
        suffix = Path(candidate).suffix.lower() if candidate else ""
        if suffix:
            return suffix
    print(filename)
    # 이 밑으로는 URL을 파싱하므로 파일을 가져오지 못할 것이다. (에러 취급, 추후 삭제 예정)
    parsed = urlsplit(url)
    # print(parsed)
    candidate = Path(unquote(parsed.path)).name.strip()
    # print(candidate)
    suffix = Path(candidate).suffix.lower() if candidate else ""
    # print(suffix)
    print("=========")
    if suffix:
        return suffix
    if mime_type:
        guessed = mimetypes.guess_extension(mime_type.split(";", 1)[0].strip())
        if guessed:
            return guessed
    if parsed.path.lower().endswith(".hwpx"):
        return ".hwpx"
    if parsed.path.lower().endswith(".hwp"):
        return ".hwp"
    if parsed.path.lower().endswith(".pdf"):
        return ".pdf"
    if parsed.path.lower().endswith(".docx"):
        return ".docx"
    if parsed.path.lower().endswith(".xlsx"):
        return ".xlsx"
    if parsed.path.lower().endswith(".xls"):
        return ".xls"
    return ""


# 오류 확인용 코드: 단계별 식별자·소요 시간·원래 예외를 기록한다.
@diagnosed("download")
def download_original(client, url, stop=None, *, filename: str | None = None):
    # Only bytes/files cross the worker boundary; DB sessions remain on the
    # async driver. This worker ends before any LLM or embedding request starts.
    return blocking_work(_download_original, client, url, stop, filename=filename)


def _download_original(client, url, stop=None, *, filename: str | None = None):
    """Stream to temp, hash, atomically publish while preserving the original file extension."""
    maximum = max(1, int(os.getenv("NOTICE_MAX_FILE_MB", "50"))) * 1024 * 1024
    storage_root().mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        for _ in range(6):
            allowed_download_url(url)
            with client.stream("GET", url, follow_redirects=False) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise DownloadError("잘못된 첨부파일 리디렉션입니다.")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                mime = (
                    response.headers.get("content-type", "application/octet-stream")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                if mime in ("text/html", "application/xhtml+xml", "application/json"):
                    raise DownloadError("첨부파일 대신 오류 페이지가 반환되었습니다.")
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > maximum:
                    raise DownloadError("첨부파일 크기 제한을 초과했습니다.")
                digest, size = hashlib.sha256(), 0
                with tempfile.NamedTemporaryFile(
                    dir=storage_root(), prefix="download-", suffix=".part", delete=False
                ) as out:
                    temporary = out.name
                    for chunk in response.iter_bytes(64 * 1024):
                        if stop and stop.is_set():
                            raise DownloadError("서버 종료로 다운로드를 중단했습니다.")
                        size += len(chunk)
                        if size > maximum:
                            raise DownloadError("첨부파일 크기 제한을 초과했습니다.")
                        if size == len(chunk) and chunk.lstrip()[
                            :32
                        ].lower().startswith((b"<!doctype html", b"<html")):
                            raise DownloadError(
                                "첨부파일 대신 오류 페이지가 반환되었습니다."
                            )
                        digest.update(chunk)
                        out.write(chunk)
                if not size:
                    raise DownloadError("첨부파일이 비어 있습니다.")
                sha = digest.hexdigest()
                suffix = _download_extension(url, mime_type=mime, filename=filename)
                key = (
                    "announcements/" + sha[:2] + "/" + sha + (suffix if suffix else "")
                )
                path = storage_path(key)
                path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temporary, path)
                temporary = None
                return dict(
                    sha256=sha,
                    storage_key=key,
                    mime_type=mime[:128],
                    byte_size=size,
                )
        raise DownloadError("첨부파일 리디렉션 횟수를 초과했습니다.")
    finally:
        if temporary:
            from pathlib import Path

            Path(temporary).unlink(missing_ok=True)


def upsert_notice(db, raw, fetched_at):
    notice = normalize_notice(raw)
    values = dict(
        id=notice.id,
        title=notice.title,
        agency=notice.agency,
        executing_agency=plain(raw.get("excInsttNm")),
        category=notice.category[:32],
        regions=notice.regions,
        target=notice.target,
        application_period=notice.applicationPeriod,
        apply_start=(
            datetime.fromisoformat(notice.applyStart).date()
            if notice.applyStart
            else None
        ),
        apply_end=(
            datetime.fromisoformat(notice.applyEnd).date() if notice.applyEnd else None
        ),
        description=notice.description,
        source_url=notice.url,
        application_url=safe_url(raw.get("rceptEngnHmpgUrl")),
        views=notice.views,
        source_created_at=source_datetime(raw.get("creatPnttm")),
        source_updated_at=source_datetime(raw.get("updtPnttm")),
        last_fetched_at=fetched_at,
        raw_payload=raw,
        payload_hash=hashlib.sha256(
            json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest(),
    )
    statement = insert(Announcement).values(**values)
    db.execute(
        statement.on_conflict_do_update(
            index_elements=[Announcement.id],
            set_={k: v for k, v in values.items() if k != "id"},
        )
    )
    # Persist the public search job atomically with announcement metadata.
    # Keep collection usable on installations without the optional vector extension.
    if db.scalar(text("SELECT to_regclass('announcement_embedding_jobs')")) is not None:
        from app.services.announcement_embeddings import (
            register_model,
            enqueue_announcement,
        )

        register_model(db)
        enqueue_announcement(db, values)
    docs = []
    existing_roots = db.scalars(
        select(Document)
        .where(
            Document.announcement_id == notice.id,
            Document.source_type == "announcement",
            Document.deleted_at.is_(None),
            Document.parent_document_id.is_(None),
        )
        .order_by(Document.created_at.desc(), Document.id)
    ).all()
    by_identity = {}
    for existing_doc in existing_roots:
        by_identity.setdefault(
            attachment_identity(existing_doc.source_url), existing_doc
        )
    for file in notice.files:
        if not file.downloadUrl:
            continue
        identity = attachment_identity(file.downloadUrl)
        doc = next(
            (item for item in existing_roots if item.source_url == file.downloadUrl),
            by_identity.get(identity),
        )
        if doc is None:
            identifier = uuid.uuid4()
            name = re.sub(r"[\\/\x00-\x1f]", "_", file.name).strip() or "attachment"
            doc = Document(
                id=identifier,
                announcement_id=notice.id,
                source_type="announcement",
                name=name,
                relative_path=str(identifier) + "/" + name,
                source_url=file.downloadUrl,
                download_status="pending",
            )
            db.add(doc)
            db.flush()
            by_identity[identity] = doc
        else:
            doc.name = re.sub(r"[\\/\x00-\x1f]", "_", file.name).strip() or "attachment"
            doc.source_url = file.downloadUrl
        if doc not in docs:
            docs.append(doc)
    # Preserve old files and versions, but remove obsolete attachments from the active listing.
    active_ids = {doc.id for doc in docs}
    for removed in existing_roots:
        if removed.id not in active_ids:
            removed.deleted_at = fetched_at
    return docs


def persist_download(db, document, downloaded, now):
    versions = db.scalars(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    ).all()
    existing = next((v for v in versions if v.sha256 == downloaded["sha256"]), None)
    for version in versions:
        version.is_current = False
    db.flush()
    if existing:
        existing.is_current = True
        existing.storage_key = downloaded["storage_key"]
        current = existing
    else:
        current = DocumentVersion(
            document_id=document.id,
            version_number=max((v.version_number for v in versions), default=0) + 1,
            **downloaded,
            is_current=True,
        )
        db.add(current)
    document.download_status = "completed"
    document.download_error = None
    document.last_downloaded_at = now
    db.flush()
    return current


def current_notice_version(db, document):
    return db.scalar(
        select(DocumentVersion).where(
            DocumentVersion.document_id == document.id,
            DocumentVersion.is_current.is_(True),
        )
    )


def stored_original_exists(version):
    return version is not None and storage_path(version.storage_key).is_file()


def notice_document_completed(db, document, *, seen=None, extraction_only=False):
    seen = set() if seen is None else seen
    if (
        document.id in seen
        or document.download_status != "completed"
        or document.download_error
    ):
        return False
    version = current_notice_version(db, document)
    if not stored_original_exists(version) or version.extraction_status != "completed":
        return False
    if document.name.lower().endswith(".zip"):
        if (version.artifacts or {}).get("archive_processing") != "completed":
            return False
        children = db.scalars(
            select(Document).where(
                Document.parent_document_id == document.id,
                Document.deleted_at.is_(None),
            )
        ).all()
        return bool(children) and all(
            notice_document_completed(
                db, child, seen=seen | {document.id}, extraction_only=extraction_only
            )
            for child in children
        )
    return (version.artifacts or {}).get("ocr_processing") == "completed" and (
        extraction_only
        or (
            summary_embedding_completed(db, version)
            and paragraph_embedding_completed(db, version)
        )
    )


def _safe_archive_name(name: str) -> str:
    candidate = str(name or "").replace("\\", "/")
    base = candidate.rsplit("/", 1)[-1].strip() or "attachment"
    cleaned = re.sub(r"[\\/\x00-\x1f]", "_", base).strip()
    return cleaned or "attachment"


def _archive_child_document(
    db,
    zip_document,
    archive_name: str,
    entry_bytes: bytes,
    *,
    run_ocr: bool = True,
    atomic=False,
):
    name = _safe_archive_name(archive_name)
    suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    supported = {
        ".zip",
        ".pdf",
        ".hwp",
        ".hwpx",
        ".docx",
        ".xls",
        ".xlsx",
        ".pptx",
        ".png",
        ".jpg",
        ".jpeg",
        ".bmp",
        ".gif",
        ".tif",
        ".tiff",
    }
    if not suffix or suffix.lower() not in supported:
        return None

    if atomic:
        # Entry paths identify ZIP children; page numbers do not identify pages.
        existing_children = db.scalars(
            select(Document).where(
                Document.parent_document_id == zip_document.id,
                Document.deleted_at.is_(None),
            )
        ).all()
        child = next(
            (
                item
                for item in existing_children
                if (item.source_url or "").endswith("#" + archive_name)
            ),
            None,
        )
        if child is not None:
            sha = blocking_work(hashlib.sha256, entry_bytes).hexdigest()
            key = f"announcements/{sha[:2]}/{sha}{suffix}"
            path = storage_path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            blocking_work(path.write_bytes, entry_bytes)
            downloaded = dict(
                sha256=sha,
                storage_key=key,
                byte_size=len(entry_bytes),
                mime_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
            )
            version = current_notice_version(db, child)
            if version is not None and version.sha256 != sha:
                update_notice_document(db, child, version, downloaded)
            else:
                if version is None:
                    persist_download(db, child, downloaded, datetime.now(timezone.utc))
                extract_notice_document(db, child, run_ocr=run_ocr, atomic=True)
            return child

    child_id = uuid.uuid4()
    storage_key = (
        "announcements/"
        + str(zip_document.announcement_id)
        + "/zip-children/"
        + str(child_id)
        + suffix
    )
    target = storage_path(storage_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    blocking_work(target.write_bytes, entry_bytes)

    unique_source_url = (
        f"{zip_document.source_url}#{archive_name}"
        if zip_document.source_url
        else f"zip-child://{child_id}/{archive_name}"
    )
    child = Document(
        id=child_id,
        announcement_id=zip_document.announcement_id,
        parent_document_id=zip_document.id,
        source_type="announcement",
        name=name,
        relative_path=f"{zip_document.id}/{child_id}/{name}",
        source_url=unique_source_url,
        download_status="completed",
        download_error=None,
    )
    db.add(child)
    db.flush()

    version = DocumentVersion(
        document_id=child.id,
        version_number=1,
        sha256=blocking_work(hashlib.sha256, entry_bytes).hexdigest(),
        storage_key=storage_key,
        mime_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
        byte_size=len(entry_bytes),
        is_current=True,
    )
    db.add(version)
    db.flush()

    if suffix.lower() == ".zip":
        return child

    # Use the same committed OCR -> page vectors -> document vector stages as
    # standalone attachments, including for PDFs nested inside ZIP archives.
    extract_notice_document(db, child, run_ocr=run_ocr, atomic=atomic)
    return child


def extract_zip_children(
    db,
    document,
    *,
    run_ocr: bool = True,
    _depth: int = 0,
    _seen: set[str] | None = None,
    atomic=False,
    version=None,
):
    """Unpack a ZIP attachment and process nested supported child documents beneath the original zip."""
    _log_event(
        logging.INFO,
        "zip_process_start",
        document_id=document.id,
        name=document.name,
        depth=_depth,
    )
    if _depth > 16:
        raise DownloadError("ZIP 중첩 깊이를 초과했습니다.")
    version = (
        version
        if version is not None
        else db.scalar(
            select(DocumentVersion).where(
                DocumentVersion.document_id == document.id,
                DocumentVersion.is_current.is_(True),
            )
        )
    )
    if version is None:
        raise DownloadError("ZIP 문서 버전이 없습니다.")

    archive_path = storage_path(version.storage_key)
    if not archive_path.is_file():
        raise DownloadError("ZIP 원본 파일이 없습니다.")

    seen = _seen if _seen is not None else set()
    archive_key = str(archive_path.resolve())
    if archive_key in seen:
        raise DownloadError("ZIP 순환 참조를 발견했습니다.")
    seen.add(archive_key)

    children = []
    try:
        with blocking_work(ZipFile, archive_path) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if not name or name.startswith("/"):
                    continue
                if name.endswith("/"):
                    continue
                entry_bytes = blocking_work(archive.read, info.filename)
                if not entry_bytes:
                    raise DownloadError("ZIP에 빈 첨부파일이 있습니다.")
                child = _archive_child_document(
                    db,
                    document,
                    name,
                    entry_bytes,
                    run_ocr=run_ocr,
                    atomic=atomic,
                )
                if child is None:
                    raise DownloadError(
                        "ZIP에 처리할 수 없는 형식의 첨부파일이 있습니다."
                    )
                children.append(child)
                if child.name.lower().endswith(
                    ".zip"
                ) and not notice_document_completed(db, child):
                    extract_zip_children(
                        db,
                        child,
                        run_ocr=run_ocr,
                        _depth=_depth + 1,
                        _seen=seen,
                        atomic=atomic,
                    )
    except (BadZipFile, OSError, ValueError) as error:
        raise DownloadError("ZIP 첨부파일 처리에 실패했습니다.") from error
    if not children:
        raise DownloadError("ZIP에 처리할 첨부파일이 없습니다.")
    active_ids = {child.id for child in children}
    for old in db.scalars(
        select(Document).where(
            Document.parent_document_id == document.id, Document.deleted_at.is_(None)
        )
    ).all():
        if old.id not in active_ids:
            old.deleted_at = datetime.now(timezone.utc)
    version.extraction_status = "completed"
    version.artifacts = {**(version.artifacts or {}), "archive_processing": "completed"}
    document.download_error = None
    db.flush()
    _log_event(
        logging.INFO,
        "zip_process_done",
        document_id=document.id,
        name=document.name,
        children=len(children),
        depth=_depth,
    )
    return children


def _ensure_archive_embeddings(db, document, *, seen=None, atomic=False):
    """Complete all embedding stages for extracted ZIP descendants."""
    seen = set() if seen is None else seen
    if document.id in seen:
        raise DownloadError("ZIP 문서 순환 참조를 발견했습니다.")
    children = db.scalars(
        select(Document).where(
            Document.parent_document_id == document.id,
            Document.deleted_at.is_(None),
        )
    ).all()
    for child in children:
        if child.name.lower().endswith(".zip"):
            _ensure_archive_embeddings(
                db, child, seen=seen | {document.id}, atomic=atomic
            )
        else:
            version = current_notice_version(db, child)
            if version is not None:
                ensure_document_embeddings(db, version, atomic=atomic)


# 오류 확인용 코드: 단계별 식별자·소요 시간·원래 예외를 기록한다.
@diagnosed("document_processing")
def extract_notice_document(
    db, document, *, run_ocr: bool = True, atomic=False, version=None
):
    """Extract content, blocks and chunks for one downloaded notice attachment."""
    _log_event(
        logging.INFO,
        "document_extract_start",
        announcement_id=document.announcement_id,
        document_id=document.id,
        name=document.name,
        run_ocr=run_ocr,
    )
    try:
        if document.name.lower().endswith(".zip"):
            if version is not None or not notice_document_completed(
                db, document, extraction_only=True
            ):
                extract_zip_children(
                    db, document, run_ocr=run_ocr, atomic=atomic, version=version
                )
                if not atomic:
                    # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
                    with diagnostic_stage("database_commit"):
                        db.commit()
            else:
                _log_event(
                    logging.INFO,
                    "document_extract_skipped",
                    announcement_id=document.announcement_id,
                    document_id=document.id,
                    name=document.name,
                    reason="already_completed",
                )
            _log_event(
                logging.INFO,
                "document_extract_done",
                announcement_id=document.announcement_id,
                document_id=document.id,
                name=document.name,
                status="success",
            )
            _ensure_archive_embeddings(db, document, atomic=atomic)
            return True

        version = (
            version
            if version is not None
            else db.scalar(
                select(DocumentVersion).where(
                    DocumentVersion.document_id == document.id,
                    DocumentVersion.is_current.is_(True),
                )
            )
        )
        if version is None:
            raise DownloadError("첨부파일 문서 버전이 없습니다.")
        resolved_path = storage_path(version.storage_key)
        if not resolved_path.is_file():
            raise DownloadError("첨부파일 원본이 없습니다.")

        artifacts = version.artifacts or {}
        if (
            version.extraction_status != "completed"
            or artifacts.get("ocr_processing") != "completed"
        ):
            with db.begin_nested():
                process_uploaded_version(
                    db,
                    version.id,
                    resolved_path,
                    run_ocr=run_ocr,
                    strict_ocr=True,
                    include_embeddings=False,
                    ocr_service=(
                        shared_ocr_service(language="korean") if run_ocr else None
                    ),
                )
            # Preserve successful OCR even if the subsequent LLM/vector step fails.
            if not atomic:
                # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
                with diagnostic_stage("database_commit"):
                    db.commit()
        # Check pages even when a historical whole-document vector exists.
        # The extraction entry point above never invokes these stages itself.
        ensure_document_embeddings(db, version, atomic=atomic)
        _log_event(
            logging.INFO,
            "document_extract_done",
            announcement_id=document.announcement_id,
            document_id=document.id,
            name=document.name,
            status="success",
        )
        return True
    except Exception as error:
        _log_event(
            logging.WARNING,
            "document_extract_failed",
            announcement_id=document.announcement_id,
            document_id=document.id,
            name=document.name,
            reason=_failure_reason(error),
        )
        raise


def update_notice_document(db, document, version, downloaded):
    """Build a separate version and publish only after all stages succeed.

    The caller owns commit/rollback. Old blocks, vectors and draft citations are
    never edited. Unchanged page/OCR results are copied into the new version.
    """
    db.execute(select(Document.id).where(Document.id == document.id).with_for_update())
    versions = db.scalars(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    ).all()
    candidate = next(
        (item for item in versions if item.sha256 == downloaded["sha256"]), None
    )
    if candidate is None:
        candidate = DocumentVersion(
            document_id=document.id,
            version_number=max(item.version_number for item in versions) + 1,
            is_current=False,
            **downloaded,
            artifacts={"previous_version_id": str(version.id)},
        )
        db.add(candidate)
        db.flush()
    # A restored historical file reuses its immutable version (hash is unique).
    # Incomplete historical versions can finish processing before promotion.
    document.download_status = "completed"
    document.download_error = None
    if not extract_notice_document(db, document, atomic=True, version=candidate):
        raise DownloadError("첨부파일 갱신 결과가 없습니다.")
    candidate.artifacts = {
        **(candidate.artifacts or {}),
        "last_update": {
            "status": "completed",
            "at": datetime.now(timezone.utc).isoformat(),
        },
    }
    # Flush the old flag first to respect the unique current-version index.
    for old in versions:
        old.is_current = False
    db.flush()
    candidate.is_current = True
    document.last_downloaded_at = datetime.now(timezone.utc)
    db.flush()
    return candidate


# 오류 확인용 코드: 단계별 식별자·소요 시간·원래 예외를 기록한다.
@diagnosed("attachment")
def process_notice_attachment(db, client, doc, state, stop):
    """Reuse saved originals and commit each completed processing stage."""
    _log_event(
        logging.INFO,
        "notice_file_start",
        announcement_id=doc.announcement_id,
        document_id=doc.id,
        name=doc.name,
        stage="all",
    )
    updating = False
    had_original = False
    try:
        version = current_notice_version(db, doc)
        had_original = stored_original_exists(version)
        # A saved original alone cannot tell whether the upstream URL changed.
        downloaded = download_original(client, doc.source_url, stop, filename=doc.name)
        if version is not None and version.sha256 != downloaded["sha256"]:
            updating = True
            update_notice_document(db, doc, version, downloaded)
            state.downloaded_count += 1
            # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
            with diagnostic_stage("database_commit"):
                db.commit()
            return None
        if not had_original:
            _log_event(
                logging.INFO,
                "notice_file_start",
                announcement_id=doc.announcement_id,
                document_id=doc.id,
                name=doc.name,
                stage="download",
            )
            with db.begin_nested():
                persist_download(db, doc, downloaded, datetime.now(timezone.utc))
            state.downloaded_count += 1
            # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
            with diagnostic_stage("database_commit"):
                db.commit()
        else:
            doc.download_status = "completed"
            _log_event(
                logging.INFO,
                "notice_file_skipped",
                announcement_id=doc.announcement_id,
                document_id=doc.id,
                name=doc.name,
                reason="already_downloaded",
            )
        _log_event(
            logging.INFO,
            "notice_file_done",
            announcement_id=doc.announcement_id,
            document_id=doc.id,
            name=doc.name,
            stage="download",
            status="success",
        )
    except Exception as error:
        reason = _failure_reason(error)
        _log_event(
            logging.WARNING,
            "notice_file_failed",
            announcement_id=doc.announcement_id,
            document_id=doc.id,
            name=doc.name,
            stage="download",
            reason=reason,
        )
        db.rollback()
        if had_original:
            # Keep the last usable snapshot visible after a failed update/check.
            version.artifacts = {
                **(version.artifacts or {}),
                "last_update": {
                    "status": "failed",
                    "stage": "processing" if updating else "download",
                    "error": type(error).__name__,
                },
            }
        else:
            doc.download_status = "failed"
            doc.download_error = "첨부파일 다운로드/저장 실패: " + type(error).__name__
        state.failed_count += 1
        # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
        with diagnostic_stage("database_commit"):
            db.commit()
        return ("update:" if updating else "download:") + type(error).__name__
    try:
        if not extract_notice_document(db, doc, run_ocr=True):
            raise DownloadError("첨부파일 처리 결과가 없습니다.")
        doc.download_error = None
        # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
        with diagnostic_stage("database_commit"):
            db.commit()
        _log_event(
            logging.INFO,
            "notice_file_done",
            announcement_id=doc.announcement_id,
            document_id=doc.id,
            name=doc.name,
            stage="extract_ocr",
            status="success",
        )
    except Exception as error:
        reason = _failure_reason(error)
        _log_event(
            logging.WARNING,
            "notice_file_failed",
            announcement_id=doc.announcement_id,
            document_id=doc.id,
            name=doc.name,
            stage="extract_ocr",
            reason=reason,
        )
        db.rollback()
        doc.download_error = "첨부파일 OCR/임베딩 실패: " + type(error).__name__
        # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
        with diagnostic_stage("database_commit"):
            db.commit()
        return "ocr_embedding:" + type(error).__name__
    return None


def log_collection_report(total, downloaded, failed_downloads, failures):
    for notice_id, reasons in failures.items():
        log.error("공고 처리 실패 | 공고=%s | 사유=%s", notice_id, "; ".join(reasons))
    log.warning(
        "공고 수집 최종 집계 | 총 공고개수=%d | 총 다운로드 파일=%d | 실패한 공고개수=%d | 실패한 다운로드 파일 수=%d",
        total,
        downloaded,
        len(failures),
        failed_downloads,
    )


def process_attachment_job(document_id, stop, *, _db=None):
    """Each file owns its session/client; never share ORM objects across threads."""
    counters = SimpleNamespace(downloaded_count=0, failed_count=0)
    if stop.is_set():
        return "cancelled", 0, 0
    with (
        nullcontext(_db)
        if _db is not None
        else Session(get_engine(), expire_on_commit=False)
    ) as db:
        try:
            doc = db.get(Document, document_id)
            if doc is None or doc.deleted_at is not None:
                return "document_unavailable", 0, 0
            with httpx.Client(
                timeout=httpx.Timeout(40, connect=10),
                headers={"User-Agent": "Docuflow/0.1"},
            ) as client:
                failure = process_notice_attachment(db, client, doc, counters, stop)
            return failure, counters.downloaded_count, counters.failed_count
        except Exception as error:
            db.rollback()
            log.exception("Attachment worker failed | document_id=%s", document_id)
            return (
                "worker:" + type(error).__name__,
                counters.downloaded_count,
                counters.failed_count,
            )


def attachment_results(jobs, stop, workers):
    """CPU executes inline; GPU workers exchange identifiers and results only."""
    if is_async_pipeline():
        results = attachment_results_async(jobs, stop, workers)
        try:
            while True:
                try:
                    item = await_io(anext(results))
                except StopAsyncIteration:
                    break
                yield item
        finally:
            await_io(results.aclose())
        return
    if workers == 1:
        for doc_id, notice_id in jobs.items():
            yield notice_id, doc_id, process_attachment_job(doc_id, stop)
        return
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="notice-file"
    ) as executor:
        futures = {
            executor.submit(process_attachment_job, doc_id, stop): (notice_id, doc_id)
            for doc_id, notice_id in jobs.items()
        }
        for future in as_completed(futures):
            notice_id, doc_id = futures[future]
            yield notice_id, doc_id, future.result()


def backfill_notice_paragraphs(stop, *, exclude_announcement_ids=(), _db=None):
    """Refresh also covers old DB notices absent from the current upstream page.

    Stored blocks only: never download, OCR, or repeat whole/page inference here.
    One transaction per version lets the next refresh resume completed documents.
    """
    from app.models import DocumentBlock
    from app.services.document_paragraph_embedding import (
        completed_paragraph_version_ids,
    )
    from app.services.document_processing import ensure_paragraph_embeddings

    failures = {}
    with (
        nullcontext(_db)
        if _db is not None
        else Session(get_engine(), expire_on_commit=False)
    ) as db:
        ready = completed_paragraph_version_ids(db)
        query = (
            select(DocumentVersion.id, Document.announcement_id)
            .join(Document, Document.id == DocumentVersion.document_id)
            .where(
                Document.source_type == "announcement",
                Document.deleted_at.is_(None),
                DocumentVersion.is_current.is_(True),
                DocumentVersion.extraction_status == "completed",
                DocumentVersion.artifacts["ocr_processing"].astext == "completed",
                ~Document.name.ilike("%.zip"),
                select(DocumentBlock.id)
                .where(
                    DocumentBlock.version_id == DocumentVersion.id,
                    DocumentBlock.content != "",
                )
                .exists(),
            )
        )
        if exclude_announcement_ids:
            query = query.where(
                Document.announcement_id.not_in(list(exclude_announcement_ids))
            )
        identifiers = [
            (identifier, notice)
            for identifier, notice in db.execute(query).all()
            if identifier not in ready
        ]
        db.commit()
        for identifier, notice in identifiers:
            if stop.is_set():
                raise DownloadError("서버 종료로 단락 임베딩을 중단했습니다.")
            version = db.get(DocumentVersion, identifier)
            try:
                ensure_paragraph_embeddings(db, version)
            except Exception as error:
                failures.setdefault(notice, []).append(
                    f"paragraph={identifier} {type(error).__name__}"
                )
    return failures


def collect_notices(
    *,
    scheduled=False,
    limit=None,
    stop=None,
    retry=False,
    download_files=True,
    _connection=None,
):
    stop = stop or threading.Event()
    with (
        nullcontext(_connection) if _connection is not None else get_engine().connect()
    ) as connection:
        acquired = connection.scalar(
            text("SELECT pg_try_advisory_lock(:id)"), {"id": LOCK_ID}
        )
        connection.commit()
        if not acquired:
            _log_event(
                logging.INFO, "notice_collection_skipped", reason="already_running"
            )
            return {"status": "skipped", "reason": "already_running"}
        try:
            with Session(bind=connection, expire_on_commit=False) as db:
                state = db.get(NoticeSyncState, "bizinfo")
                if state is None:
                    state = NoticeSyncState(source="bizinfo")
                    db.add(state)
                    db.flush()
                slot = due_date()
                if (
                    scheduled
                    and state.last_scheduled_date
                    and state.last_scheduled_date >= slot
                ):
                    _log_event(
                        logging.INFO,
                        "notice_collection_skipped",
                        reason="already_collected",
                        last_scheduled_date=state.last_scheduled_date,
                        slot=slot,
                    )
                    return {"status": "skipped", "reason": "already_collected"}
                state.status, state.started_at, state.finished_at = (
                    "running",
                    datetime.now(timezone.utc),
                    None,
                )
                state.error_message = None
                state.notice_count = state.downloaded_count = state.failed_count = 0
                # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
                with diagnostic_stage("database_commit"):
                    db.commit()
                failures = {}
                pending_notices = set()
                _log_event(
                    logging.INFO,
                    "notice_collection_start",
                    scheduled=scheduled,
                    limit=limit,
                    download_files=download_files,
                )
                try:
                    fetch = fetch_notice_snapshot(force=True, limit=limit)
                    snapshot = (
                        await_io(fetch) if is_async_pipeline() else asyncio.run(fetch)
                    )
                    state.upstream_total = snapshot["total"]
                    # Deduplicate upstream rows so all counters refer to distinct notices.
                    raw_notices = {
                        normalize_notice(raw).id: raw for raw in snapshot["rows"]
                    }
                    state.notice_count = len(raw_notices)
                    pending_notices = set(raw_notices)
                    now = datetime.now(timezone.utc)
                    documents = {}
                    for notice_id, raw in raw_notices.items():
                        _log_event(logging.INFO, "notice_start", notice_id=notice_id)
                        if stop.is_set():
                            raise DownloadError("서버 종료로 수집을 중단했습니다.")
                        try:
                            with db.begin_nested():
                                documents[notice_id] = upsert_notice(db, raw, now)
                            declared = normalize_notice(raw).files
                            if download_files:
                                state.failed_count += sum(
                                    not f.downloadUrl for f in declared
                                )
                            if not declared or any(not f.downloadUrl for f in declared):
                                _log_event(
                                    logging.WARNING,
                                    "notice_skipped",
                                    notice_id=notice_id,
                                    reason="no_downloadable_files",
                                    declared=len(declared) if declared else 0,
                                )
                                failures.setdefault(notice_id, []).append(
                                    "처리 가능한 첨부파일 또는 다운로드 URL 없음"
                                )
                        except Exception as error:
                            documents.pop(notice_id, None)
                            failures.setdefault(notice_id, []).append(
                                "metadata:" + type(error).__name__
                            )
                            for old in db.scalars(
                                select(Document).where(
                                    Document.announcement_id == notice_id,
                                    Document.source_type == "announcement",
                                    Document.deleted_at.is_(None),
                                )
                            ).all():
                                old.download_error = (
                                    "공고 첨부파일 메타데이터 갱신 실패"
                                )

                    # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
                    with diagnostic_stage("database_commit"):
                        db.commit()
                    # The coordinator alone persists counters and completion state.
                    jobs = {
                        doc.id: notice_id
                        for notice_id, docs in documents.items()
                        for doc in (docs if download_files else [])
                    }
                    remaining = {
                        notice_id: sum(value == notice_id for value in jobs.values())
                        for notice_id in documents
                    }
                    for notice_id, count in remaining.items():
                        if not count:
                            pending_notices.discard(notice_id)
                    workers = worker_limit("NOTICE_FILE_WORKERS", 5)
                    _log_event(
                        logging.INFO,
                        "notice_workers_start",
                        workers=workers,
                        files=len(jobs),
                    )
                    for notice_id, doc_id, result in attachment_results(
                        jobs, stop, workers
                    ):
                        failure, downloaded, failed = result
                        state.downloaded_count += downloaded
                        state.failed_count += failed
                        if failure:
                            failures.setdefault(notice_id, []).append(
                                f"file={doc_id} {failure}"
                            )
                        remaining[notice_id] -= 1
                        if not remaining[notice_id]:
                            pending_notices.discard(notice_id)
                        # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
                        with diagnostic_stage("database_commit"):
                            db.commit()
                    if stop.is_set():
                        raise DownloadError("서버 종료로 수집을 중단했습니다.")
                    if download_files:
                        if is_async_pipeline():
                            backfilled = await_io(
                                backfill_notice_paragraphs_async(
                                    stop, exclude_announcement_ids=raw_notices
                                )
                            )
                        else:
                            backfilled = backfill_notice_paragraphs(
                                stop, exclude_announcement_ids=raw_notices
                            )
                        for identifier, reasons in backfilled.items():
                            failures.setdefault(identifier, []).extend(reasons)
                    state.status = "partial" if failures else "completed"
                    if scheduled:
                        state.last_scheduled_date = slot
                    state.finished_at = datetime.now(timezone.utc)
                    # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
                    with diagnostic_stage("database_commit"):
                        db.commit()
                    _log_event(
                        logging.INFO,
                        "notice_collection_end",
                        status=state.status,
                        notices=state.notice_count,
                        downloaded=state.downloaded_count,
                        failed=state.failed_count,
                        failed_notices=len(failures),
                    )
                    return dict(
                        status=state.status,
                        notices=state.notice_count,
                        downloaded=state.downloaded_count,
                        failed=state.failed_count,
                        failedNotices=len(failures),
                    )
                except Exception as error:
                    db.rollback()
                    state = db.get(NoticeSyncState, "bizinfo")
                    state.status, state.finished_at = "failed", datetime.now(
                        timezone.utc
                    )
                    state.error_message = "공고 수집 중 오류가 발생했습니다. API 키·네트워크·DB 설정을 확인하세요."
                    # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
                    with diagnostic_stage("database_commit"):
                        db.commit()
                    log.error("공고 수집 중단 | 오류=%s", type(error).__name__)
                    return dict(status="failed", error=state.error_message)
                finally:
                    if state.status == "failed":
                        for notice_id in pending_notices:
                            failures.setdefault(notice_id, []).append(
                                "수집 중단으로 전체 처리 미완료"
                            )
                    log_collection_report(
                        state.notice_count,
                        state.downloaded_count,
                        state.failed_count,
                        failures,
                    )

        finally:
            connection.rollback()
            connection.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})
            connection.commit()


async def process_attachment_job_async(document_id, stop):
    """Every file owns an async session; model waits never occupy a thread."""
    if stop.is_set():
        return "cancelled", 0, 0
    async with get_async_session_factory()() as db:
        return await run_pipeline(
            db, lambda sync_db: process_attachment_job(document_id, stop, _db=sync_db)
        )


async def attachment_results_async(jobs, stop, workers):
    """Bound task creation as well as inference; close all sessions on exit."""
    iterator = iter(jobs.items())
    pending = set()

    async def run(document_id, notice_id):
        result = await process_attachment_job_async(document_id, stop)
        return notice_id, document_id, result

    def start_next():
        item = next(iterator, None)
        if item is not None:
            document_id, notice_id = item
            pending.add(asyncio.create_task(run(document_id, notice_id)))

    for _ in range(workers):
        start_next()
    try:
        while pending:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            # Keep even completed tasks in pending until their result is read so
            # an exception/cancellation still gathers and closes every task.
            for task in done:
                result = task.result()
                pending.remove(task)
                yield result
                start_next()
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def backfill_notice_paragraphs_async(stop, *, exclude_announcement_ids=()):
    async with get_async_session_factory()() as db:
        return await run_pipeline(
            db,
            lambda sync_db: backfill_notice_paragraphs(
                stop, exclude_announcement_ids=exclude_announcement_ids, _db=sync_db
            ),
        )


async def collect_notices_async(**kwargs):
    """Async entry point shared by refresh, scheduler and the CLI."""
    async with get_async_engine().connect() as connection:
        return await connection.run_sync(
            lambda sync_connection: adapted_call(
                collect_notices, _connection=sync_connection, **kwargs
            )
        )


def needs_collection():
    with Session(get_engine()) as db:
        state = db.get(NoticeSyncState, "bizinfo")
        return (
            state is None
            or state.last_scheduled_date is None
            or state.last_scheduled_date < due_date()
        )


async def scheduler(stop):
    """Check every 30s; persistent date plus advisory lock survives reloads/multiple workers."""
    retry_after = 0.0
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        try:
            if loop.time() >= retry_after and await asyncio.to_thread(needs_collection):
                result = await collect_notices_async(
                    scheduled=True, stop=stop, retry=True
                )
                retry_after = loop.time() + (
                    900 if result["status"] == "failed" else 30
                )
        except Exception as error:
            log.error("Notice scheduler unavailable (%s)", type(error).__name__)
            retry_after = loop.time() + 900
        for _ in range(30):
            if stop.is_set():
                break
            await asyncio.sleep(1)
