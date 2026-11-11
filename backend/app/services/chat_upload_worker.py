"""Durable chat attachments: save first, extract/embed in a separate process."""

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, text, update
from app.database import get_engine, get_session_factory
from app.models import Document, DocumentVersion, Preparation, ProcessingJob

log = logging.getLogger(__name__)
PIPELINE = "chat-upload-v1"
LOCK_ID = 823419720113


def now():
    return datetime.now(timezone.utc)


def work_once(factory=None, processor=None):
    from app.services.preparations import process_uploaded_version
    from app.services.notice_store import storage_path

    factory = factory or get_session_factory()
    with factory() as db:
        job = db.scalar(select(ProcessingJob).where(
            ProcessingJob.pipeline_version == PIPELINE, ProcessingJob.stage == "extract",
            ProcessingJob.status == "queued", ProcessingJob.available_at <= now(),
        ).order_by(ProcessingJob.created_at, ProcessingJob.id).with_for_update(skip_locked=True).limit(1))
        if job is None:
            return False
        job_id, version_id = job.id, job.version_id
        if job.cancel_requested:
            job.status = "cancelled"
            job.finished_at = now()
            db.commit()
            return True
        job.status = "running"
        job.attempt += 1
        job.locked_by = f"chat-upload:{os.getpid()}"
        job.locked_at = job.started_at = now()
        # The session advisory lock, rather than a timer, prevents concurrent work.
        job.lease_expires_at = now() + timedelta(days=1)
        db.commit()
    try:
        with factory() as db:
            version = db.get(DocumentVersion, version_id)
            document = db.get(Document, version.document_id) if version else None
            prep = db.get(Preparation, document.preparation_id) if document else None
            valid = (version and version.is_current and document and document.deleted_at is None
                     and document.source_type == "user_upload" and prep and prep.status != "archived")
            if valid:
                (processor or process_uploaded_version)(db, version_id, storage_path(version.storage_key))
                # Refresh cancellation state before publishing extraction/vectors.
                job = db.get(ProcessingJob, job_id, populate_existing=True)
                document = db.get(Document, document.id, populate_existing=True)
                version = db.get(DocumentVersion, version_id, populate_existing=True)
                prep = db.get(Preparation, prep.id, populate_existing=True)
                valid = not job.cancel_requested and document.deleted_at is None and version.is_current and prep.status != "archived"
            if valid:
                job.status = "completed"
                job.error_message = None
                job.result = {"embedding": "completed"}
                job.finished_at = now()
                job.locked_by = job.lease_expires_at = None
                db.commit()
            else:
                db.rollback()
                job = db.get(ProcessingJob, job_id)
                job.status = "cancelled"
                job.finished_at = now()
                job.locked_by = job.lease_expires_at = None
                db.commit()
    except Exception as error:
        log.exception("챗봇 첨부 처리 실패 | job=%s", job_id)
        with factory() as db:
            job = db.get(ProcessingJob, job_id)
            job.status = "cancelled" if job.cancel_requested else ("queued" if job.attempt < job.max_attempts else "failed")
            job.error_message = type(error).__name__
            job.available_at = now() + timedelta(seconds=30)
            job.finished_at = None if job.status == "queued" else now()
            job.locked_by = job.lease_expires_at = None
            db.commit()
    return True


def run():
    with get_engine().connect() as connection:
        if not connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}):
            return
        connection.commit()
        try:
            with get_session_factory()() as db:
                # Only the lock holder can reclaim a crashed worker's jobs.
                db.execute(update(ProcessingJob).where(
                    ProcessingJob.pipeline_version == PIPELINE, ProcessingJob.status == "running",
                ).values(status="queued", locked_by=None, lease_expires_at=None, attempt=0))
                db.commit()
            while True:
                connection.execute(text("SELECT 1"))
                connection.commit()
                if not work_once():
                    time.sleep(2)
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_ID})
            connection.commit()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
