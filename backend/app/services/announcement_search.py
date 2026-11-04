"""CPU query embeddings and pgvector ranking of public announcement metadata."""

from functools import lru_cache
import threading
import logging
import time

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import embedding_device
from app.database import get_engine
from app.models.documents import EmbeddingModel
from app.models.vectors import announcement_embeddings as vectors
from app.models.announcement_jobs import AnnouncementEmbeddingJob as Job
from app.services.announcement_embeddings import MODEL, MODEL_ID, REVISION, DIMENSIONS

MAX_COSINE_DISTANCE = 0.35
_inference_lock = threading.Lock()
logger = logging.getLogger("uvicorn.error")


@lru_cache(maxsize=1)
def load_model(revision):
    from sentence_transformers import SentenceTransformer

    # Reuse the exact downloaded revision without network metadata checks.
    return SentenceTransformer(
        MODEL, revision=revision, device=embedding_device(), local_files_only=True
    )


@lru_cache(maxsize=128)
def encode_query(query, revision):
    model = load_model(revision)
    return model.encode(
        [query], prompt_name="query", normalize_embeddings=True, convert_to_numpy=True
    )[0].tolist()


def search_announcements(query):
    # A duplicate mount/search request should reuse the first query's cached vector.
    # Bound the wait so stalled inference does not block worker threads indefinitely.
    if not _inference_lock.acquire(timeout=30):
        raise HTTPException(
            503, "다른 검색을 처리 중입니다. 잠시 후 다시 검색해 주세요."
        )
    try:
        with get_engine().connect() as connection:
            model_query = select(EmbeddingModel.__table__).where(
                EmbeddingModel.id == MODEL_ID,
                EmbeddingModel.model_name == MODEL,
                EmbeddingModel.dimensions == DIMENSIONS,
                EmbeddingModel.revision == REVISION,
                select(vectors.c.id)
                .where(vectors.c.model_id == EmbeddingModel.id)
                .exists(),
            )
            model = (
                connection.execute(
                    model_query.order_by(
                        EmbeddingModel.created_at.desc(), EmbeddingModel.id
                    ).limit(1)
                )
                .mappings()
                .first()
            )
        if model is None:
            raise HTTPException(
                503, "검색용 공고 벡터가 없습니다. 실제 임베딩을 생성해 저장해 주세요."
            )
        revision = model["revision"]
        if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
            raise HTTPException(503, "임베딩 모델의 고정 리비전을 확인해 주세요.")
        try:
            cache_hits = encode_query.cache_info().hits
            started = time.perf_counter()
            query_vector = encode_query(query, revision)
            elapsed = time.perf_counter() - started
            cached = encode_query.cache_info().hits > cache_hits
            # repr keeps line breaks in user input from splitting log entries.
            logger.info(
                "%r 임베딩 : %.3f초%s", query, elapsed, " (캐시 사용)" if cached else ""
            )
        except Exception:
            logger.exception("Announcement search model inference failed")
            raise HTTPException(
                503,
                "검색 모델을 실행하지 못했습니다. 서버의 임베딩 의존성과 모델 파일을 확인해 주세요.",
            ) from None
        if len(query_vector) != model["dimensions"]:
            raise HTTPException(503, "검색어와 공고 벡터의 차원이 다릅니다.")
        distance = vectors.c.embedding.cosine_distance(query_vector)
        with get_engine().connect() as connection:
            # Never compare vectors from different models, dimensions or test runs.
            return list(
                connection.execute(
                    select(vectors.c.announcement_id)
                    .where(
                        vectors.c.model_id == model["id"],
                        vectors.c.dimensions == model["dimensions"],
                        distance < MAX_COSINE_DISTANCE,
                        ~select(Job.announcement_id)
                        .where(
                            Job.announcement_id == vectors.c.announcement_id,
                            Job.model_id == MODEL_ID,
                            Job.content_hash != vectors.c.content_hash,
                        )
                        .exists(),
                    )
                    .order_by(distance, vectors.c.announcement_id)
                ).scalars()
            )
    except SQLAlchemyError:
        raise HTTPException(
            503,
            "공고 검색 저장소를 조회하지 못했습니다. DB 마이그레이션을 확인해 주세요.",
        ) from None
    finally:
        _inference_lock.release()
