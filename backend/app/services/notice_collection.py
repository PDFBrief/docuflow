"""Daily collection; bounded downloads, immutable originals, DB session advisory lock."""

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, time, timedelta, timezone
from urllib.parse import urljoin, urlsplit
import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from app.database import get_engine
from app.models import Announcement, Document, DocumentVersion, NoticeSyncState
from app.services.notices import (
    KST,
    fetch_notice_snapshot,
    normalize_notice,
    plain,
    safe_url,
)
from app.services.notice_store import storage_path, storage_root

log = logging.getLogger(__name__)
LOCK_ID = 728104140


class DownloadError(Exception):
    pass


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


def download_original(client, url, stop=None):
    """Stream to temp, hash, atomically publish. Never use provider filenames as disk paths."""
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
                key = "announcements/" + sha[:2] + "/" + sha
                path = storage_path(key)
                path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temporary, path)
                temporary = None
                return dict(
                    sha256=sha, storage_key=key, mime_type=mime[:128], byte_size=size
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
    docs = []
    active_urls = []
    for file in notice.files:
        if not file.downloadUrl:
            continue
        active_urls.append(file.downloadUrl)
        doc = db.scalar(
            select(Document).where(
                Document.announcement_id == notice.id,
                Document.source_type == "announcement",
                Document.source_url == file.downloadUrl,
                Document.deleted_at.is_(None),
            )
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
        else:
            doc.name = re.sub(r"[\\/\x00-\x1f]", "_", file.name).strip() or "attachment"
        docs.append(doc)
    # Preserve old files and versions, but remove obsolete attachments from the active listing.
    obsolete = db.scalars(
        select(Document).where(
            Document.announcement_id == notice.id,
            Document.source_type == "announcement",
            Document.deleted_at.is_(None),
            Document.source_url.not_in(active_urls),
        )
    ).all()
    for removed in obsolete:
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
    else:
        db.add(
            DocumentVersion(
                document_id=document.id,
                version_number=max((v.version_number for v in versions), default=0) + 1,
                **downloaded,
                is_current=True
            )
        )
    document.download_status = "completed"
    document.download_error = None
    document.last_downloaded_at = now


def collect_notices(
    *, scheduled=False, limit=None, stop=None, retry=False, download_files=True
):
    stop = stop or threading.Event()
    with get_engine().connect() as connection:
        acquired = connection.scalar(
            text("SELECT pg_try_advisory_lock(:id)"), {"id": LOCK_ID}
        )
        connection.commit()
        if not acquired:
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
                    return {"status": "skipped", "reason": "already_collected"}
                state.status, state.started_at, state.finished_at = (
                    "running",
                    datetime.now(timezone.utc),
                    None,
                )
                state.error_message = None
                state.notice_count = state.downloaded_count = state.failed_count = 0
                db.commit()
                try:
                    snapshot = asyncio.run(
                        fetch_notice_snapshot(force=True, limit=limit)
                    )
                    now = datetime.now(timezone.utc)
                    documents = []
                    for raw in snapshot["rows"]:
                        if stop.is_set():
                            raise DownloadError("서버 종료로 수집을 중단했습니다.")
                        documents.extend(upsert_notice(db, raw, now))
                    state.upstream_total = snapshot["total"]
                    state.notice_count = len(snapshot["rows"])
                    db.commit()
                    # Files are committed independently so a broken attachment cannot roll back all notices.
                    with httpx.Client(
                        timeout=httpx.Timeout(40, connect=10),
                        headers={"User-Agent": "Docuflow/0.1"},
                    ) as client:
                        for doc in documents if download_files else []:
                            if stop.is_set():
                                raise DownloadError("서버 종료로 수집을 중단했습니다.")
                            if (
                                retry
                                and doc.last_downloaded_at
                                and doc.last_downloaded_at
                                >= datetime.combine(slot, time(14), KST)
                            ):
                                version = db.scalar(
                                    select(DocumentVersion).where(
                                        DocumentVersion.document_id == doc.id,
                                        DocumentVersion.is_current.is_(True),
                                    )
                                )
                                if (
                                    version
                                    and storage_path(version.storage_key).is_file()
                                ):
                                    continue
                            try:
                                downloaded = download_original(
                                    client, doc.source_url, stop
                                )
                                persist_download(
                                    db, doc, downloaded, datetime.now(timezone.utc)
                                )
                                state.downloaded_count += 1
                            except (
                                httpx.HTTPError,
                                DownloadError,
                                ValueError,
                            ) as error:
                                doc.download_status = "failed"
                                # HTTP exceptions can include URLs; never store/log them verbatim.
                                doc.download_error = (
                                    str(error)
                                    if isinstance(error, DownloadError)
                                    else "첨부파일 요청에 실패했습니다."
                                )
                                state.failed_count += 1
                            db.commit()
                    state.status = "partial" if state.failed_count else "completed"
                    if scheduled:
                        state.last_scheduled_date = slot
                    state.finished_at = datetime.now(timezone.utc)
                    db.commit()
                    result = dict(
                        status=state.status,
                        notices=state.notice_count,
                        downloaded=state.downloaded_count,
                        failed=state.failed_count,
                    )
                    log.info("Notice collection: %s", result)
                    return result
                except Exception as error:
                    db.rollback()
                    state = db.get(NoticeSyncState, "bizinfo")
                    state.status, state.finished_at = "failed", datetime.now(
                        timezone.utc
                    )
                    state.error_message = (
                        str(error)
                        if isinstance(error, DownloadError)
                        else "공고 수집 중 오류가 발생했습니다. API 키·네트워크·DB 설정을 확인하세요."
                    )
                    db.commit()
                    log.error("Notice collection failed (%s)", type(error).__name__)
                    return dict(status="failed", error=state.error_message)
        finally:
            connection.rollback()
            connection.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})
            connection.commit()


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
                result = await asyncio.to_thread(
                    collect_notices, scheduled=True, stop=stop, retry=True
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
