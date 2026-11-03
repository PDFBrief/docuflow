"""Run with python -m app.services.announcement_embedding_worker."""

import argparse
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from app.database import get_engine
from app.models import Announcement, AnnouncementEmbeddingJob as Job
from app.models.vectors import announcement_embeddings as vectors
from app.services.announcement_embeddings import (
    MODEL_ID,
    REVISION,
    DIMENSIONS,
    backfill,
    build_embedding_text,
    content_hash,
)

log = logging.getLogger("uvicorn.error")
LOCK_ID = 728104141


def process_batch(db, encode, batch_size=4):
    now = datetime.now(timezone.utc)
    jobs = db.scalars(
        select(Job)
        .where(
            Job.model_id == MODEL_ID, Job.status == "queued", Job.available_at <= now
        )
        .order_by(Job.updated_at, Job.announcement_id)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    ).all()
    snapshots = [(j.announcement_id, j.content_hash, j.content) for j in jobs]
    for job in jobs:
        job.status = "running"
        job.attempts += 1
        job.updated_at = now
    db.commit()  # No row locks or open transaction while CPU inference runs.
    if not snapshots:
        return 0
    try:
        started = time.perf_counter()
        completed = 0
        output = encode([entry[2] for entry in snapshots])
        if len(output) != len(snapshots) or any(
            len(v) != DIMENSIONS or not all(math.isfinite(float(x)) for x in v)
            for v in output
        ):
            raise ValueError("Invalid embedding output")
        for (identifier, digest, content), vector in zip(snapshots, output):
            # Match collector lock order: announcement first, then job.
            row = db.scalar(
                select(Announcement)
                .where(Announcement.id == identifier)
                .with_for_update()
            )
            job = db.scalar(
                select(Job)
                .where(Job.announcement_id == identifier, Job.model_id == MODEL_ID)
                .with_for_update()
            )
            if (
                row is None
                or job is None
                or job.content_hash != digest
                or job.status != "running"
            ):
                db.rollback()
                continue  # Deleted/superseded while inference ran.
            if content_hash(build_embedding_text(row)) != digest:
                job.status = "queued"
                job.content = build_embedding_text(row)
                job.content_hash = content_hash(job.content)
                job.attempts = 0
                db.commit()
                continue
            statement = insert(vectors).values(
                announcement_id=identifier,
                model_id=MODEL_ID,
                dimensions=DIMENSIONS,
                content=content,
                content_hash=digest,
                embedding=list(vector),
            )
            db.execute(
                statement.on_conflict_do_update(
                    index_elements=[vectors.c.announcement_id, vectors.c.model_id],
                    set_=dict(
                        content=content,
                        content_hash=digest,
                        embedding=list(vector),
                        dimensions=DIMENSIONS,
                        created_at=datetime.now(timezone.utc),
                    ),
                )
            )
            job.status = "completed"
            job.error_message = None
            job.updated_at = datetime.now(timezone.utc)
            db.commit()
            completed += 1
        if completed:
            log.info(
                "공고 임베딩 %s개 완료 : %.3f초",
                completed,
                time.perf_counter() - started,
            )
    except Exception:
        db.rollback()
        log.exception("공고 임베딩 배치 실패")
        for identifier, digest, _ in snapshots:
            job = db.scalar(
                select(Job)
                .where(Job.announcement_id == identifier, Job.model_id == MODEL_ID)
                .with_for_update()
            )
            if job and job.content_hash == digest and job.status == "running":
                job.status = "queued" if job.attempts < 3 else "failed"
                job.available_at = datetime.now(timezone.utc) + timedelta(
                    seconds=60 * job.attempts
                )
                job.error_message = (
                    "임베딩 처리 실패. 워커 로그와 모델 파일을 확인하세요."
                )
                db.commit()
            else:
                db.rollback()
    return len(snapshots)


def run(once=False, enqueue_only=False, retry_failed=False):
    # Session lock guarantees one active worker, including across API reloads.
    with get_engine().connect() as lock_connection:
        acquired = lock_connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}
        )
        lock_connection.commit()
        if not acquired:
            log.info("공고 임베딩 워커가 이미 실행 중입니다.")
            return False
        try:
            with Session(get_engine(), expire_on_commit=False) as db:
                # The previous process died; its running jobs can safely be reclaimed.
                db.execute(
                    update(Job)
                    .where(Job.model_id == MODEL_ID, Job.status == "running")
                    .values(status="queued", attempts=0)
                )
                db.commit()
                if retry_failed:
                    db.execute(
                        update(Job)
                        .where(Job.model_id == MODEL_ID, Job.status == "failed")
                        .values(
                            status="queued",
                            attempts=0,
                            available_at=datetime.now(timezone.utc),
                            error_message=None,
                        )
                    )
                    db.commit()
                log.info("공고 임베딩 초기화: %s", backfill(db))
                if enqueue_only:
                    return True
                model = None

                def encode(contents):
                    nonlocal model
                    if model is None:
                        import torch

                        torch.set_num_threads(
                            max(
                                1, int(os.getenv("ANNOUNCEMENT_EMBEDDING_THREADS", "2"))
                            )
                        )
                        from app.services.announcement_search import load_model

                        model = load_model(REVISION)
                    return model.encode(
                        contents,
                        batch_size=batch_size,
                        normalize_embeddings=True,
                        convert_to_numpy=True,
                    ).tolist()

                batch_size = max(
                    1, min(32, int(os.getenv("ANNOUNCEMENT_EMBEDDING_BATCH_SIZE", "4")))
                )
                while True:
                    # Verify DB lock session still exists before claiming any more work.
                    lock_connection.execute(text("SELECT 1"))
                    lock_connection.commit()
                    count = process_batch(db, encode, batch_size)
                    if not count:
                        if once:
                            return True
                        time.sleep(2)
        finally:
            lock_connection.rollback()
            lock_connection.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_ID}
            )
            lock_connection.commit()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--once", action="store_true", help="현재 실행 가능한 대기 작업을 처리하고 종료"
    )
    parser.add_argument(
        "--enqueue-only", action="store_true", help="기존 공고 이전·작업 등록만 실행"
    )
    parser.add_argument(
        "--retry-failed", action="store_true", help="실패한 작업 재시도"
    )
    args = parser.parse_args()
    run(args.once, args.enqueue_only, args.retry_failed)
