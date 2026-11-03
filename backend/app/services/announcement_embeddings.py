"""Production embedding identity, text recipe and durable work registration."""

import hashlib
from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from app.models import Announcement, AnnouncementEmbeddingJob as Job, EmbeddingModel
from app.models.vectors import announcement_embeddings as vectors

MODEL = "Qwen/Qwen3-Embedding-0.6B"
REVISION = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"
DIMENSIONS = 1024
# v1 preserves the exact recipe used by the earlier experiment.
MODEL_ID = "announcements-qwen3-0.6b-97b0c614-1024-v1"


def build_embedding_text(row):
    def value(key):
        return row[key] if isinstance(row, dict) else getattr(row, key)

    return "\n".join(
        f"{label}: {value(key).strip()}"
        for label, key in [
            ("공고명", "title"),
            ("분류", "category"),
            ("지원 대상", "target"),
            ("사업 설명", "description"),
        ]
        if value(key) and value(key).strip()
    )


def content_hash(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def register_model(db):
    db.execute(
        insert(EmbeddingModel)
        .values(
            id=MODEL_ID,
            model_name=MODEL,
            revision=REVISION,
            dimensions=DIMENSIONS,
            distance_metric="cosine",
        )
        .on_conflict_do_nothing(index_elements=["model_name", "revision"])
    )
    # A conflicting registration must not silently select another vector space.
    actual = db.get(EmbeddingModel, MODEL_ID)
    if actual is None or (actual.model_name, actual.revision, actual.dimensions) != (
        MODEL,
        REVISION,
        DIMENSIONS,
    ):
        raise RuntimeError("공고 임베딩 모델 등록이 충돌합니다.")


def enqueue_announcement(db, row):
    """Called in the same transaction as the announcement upsert. No model execution."""
    content = build_embedding_text(row)
    digest = content_hash(content)
    identifier = row["id"] if isinstance(row, dict) else row.id
    saved = db.execute(
        select(vectors.c.content_hash).where(
            vectors.c.announcement_id == identifier, vectors.c.model_id == MODEL_ID
        )
    ).scalar_one_or_none()
    if saved == digest:
        # A reverted edit can supersede an earlier queued/running job, too.
        db.execute(
            Job.__table__.update()
            .where(
                Job.announcement_id == identifier,
                Job.model_id == MODEL_ID,
                Job.content_hash != digest,
            )
            .values(
                content=content,
                content_hash=digest,
                status="completed",
                attempts=0,
                error_message=None,
                updated_at=datetime.now(timezone.utc),
            )
        )
        return False
    now = datetime.now(timezone.utc)
    statement = insert(Job).values(
        announcement_id=identifier,
        model_id=MODEL_ID,
        content=content,
        content_hash=digest,
        status="queued",
        attempts=0,
    )
    result = db.execute(
        statement.on_conflict_do_update(
            index_elements=[Job.announcement_id, Job.model_id],
            set_=dict(
                content=content,
                content_hash=digest,
                status="queued",
                attempts=0,
                available_at=now,
                updated_at=now,
                error_message=None,
            ),
            where=Job.content_hash != digest,
        ).returning(Job.announcement_id)
    )
    return result.scalar_one_or_none() is not None


def backfill(db):
    """Bounded reads; adopt compatible test vectors and queue missing/changed content."""
    register_model(db)
    queued = adopted = 0
    after = ""
    while True:
        rows = db.scalars(
            select(Announcement)
            .where(Announcement.id > after)
            .order_by(Announcement.id)
            .limit(100)
            .with_for_update()
        ).all()
        if not rows:
            break
        for row in rows:
            digest = content_hash(build_embedding_text(row))
            existing = db.execute(
                select(vectors.c.content_hash).where(
                    vectors.c.announcement_id == row.id, vectors.c.model_id == MODEL_ID
                )
            ).scalar_one_or_none()
            if existing is None:
                # Only reuse exact recipe text/hash, model commit and dimensions.
                prior = (
                    db.execute(
                        select(vectors)
                        .join(EmbeddingModel, vectors.c.model_id == EmbeddingModel.id)
                        .where(
                            vectors.c.announcement_id == row.id,
                            vectors.c.content_hash == digest,
                            vectors.c.content == build_embedding_text(row),
                            vectors.c.dimensions == DIMENSIONS,
                            EmbeddingModel.model_name == MODEL,
                            EmbeddingModel.revision.like(REVISION + ":test:%"),
                        )
                        .order_by(vectors.c.created_at.desc())
                        .limit(1)
                    )
                    .mappings()
                    .first()
                )
                if prior:
                    db.execute(
                        insert(vectors)
                        .values(
                            announcement_id=row.id,
                            model_id=MODEL_ID,
                            dimensions=DIMENSIONS,
                            content=prior["content"],
                            content_hash=digest,
                            embedding=prior["embedding"],
                        )
                        .on_conflict_do_nothing()
                    )
                    adopted += 1
            queued += int(enqueue_announcement(db, row))
        after = rows[-1].id
        db.commit()
    return dict(queued=queued, adopted=adopted)
