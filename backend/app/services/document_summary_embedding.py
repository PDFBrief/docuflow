from app.services.processing_diagnostics import diagnostic_stage, diagnosed
import hashlib
import json
import time
import logging
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from app.models import (
    Document,
    DocumentBlock,
    DocumentVersion,
    Embedding,
    EmbeddingModel,
)
from app.models.vectors import embedding_vectors
from app.services.llm.loader import get_llm
from app.services.summary_embedding import embed_summary

MODEL_ID = "document-summary-bge-m3"
log = logging.getLogger(__name__)


# 오류 확인용 코드: 단계별 식별자·소요 시간·원래 예외를 기록한다.
@diagnosed("document_summary_pipeline")
def process_version(db, version_id):
    blocks = db.scalars(
        select(DocumentBlock)
        .where(DocumentBlock.version_id == version_id)
        .order_by(DocumentBlock.block_index)
    ).all()
    text = "\n\n".join(
        b.content.strip() for b in blocks if b.content and b.content.strip()
    )
    if not text:
        return {"status": "skipped", "reason": "no_text"}
    llm = get_llm()
    started = time.perf_counter()
    # Other file workers may still be using this shared Ollama model.
    # 오류 확인용 코드: 이 단계의 실패 위치와 원래 예외를 기록한다.
    with diagnostic_stage("document_summary", version_id=version_id, model=llm.model):
        summary = llm.summarize(text)
    summary_seconds = time.perf_counter() - started
    started = time.perf_counter()
    # 오류 확인용 코드: 이 단계의 실패 위치와 원래 예외를 기록한다.
    with diagnostic_stage("document_embedding", version_id=version_id):
        result = embed_summary(summary)
    embedding_seconds = time.perf_counter() - started
    # 오류 확인용 코드: 이 단계의 실패 위치와 원래 예외를 기록한다.
    with diagnostic_stage("document_vector_store", version_id=version_id):
        revision = "ollama:" + hashlib.sha256(result["model"].encode()).hexdigest()[:32]
        db.execute(
            insert(EmbeddingModel)
            .values(
                id=MODEL_ID,
                model_name=result["model"],
                revision=revision,
                dimensions=result["dimensions"],
                distance_metric="cosine",
            )
            .on_conflict_do_nothing()
        )
        model = db.scalar(select(EmbeddingModel).where(EmbeddingModel.id == MODEL_ID))
        if model.dimensions != result["dimensions"]:
            raise RuntimeError("Embedding dimension conflict.")

        embedding_id = db.scalar(
            insert(Embedding)
            .values(
                version_id=version_id,
                model_id=MODEL_ID,
                dimensions=result["dimensions"],
            )
            .on_conflict_do_update(
                index_elements=["version_id", "model_id"],
                set_={"dimensions": result["dimensions"]},
            )
            .returning(Embedding.id)
        )
        db.execute(
            insert(embedding_vectors)
            .values(
                embedding_id=embedding_id,
                dimensions=result["dimensions"],
                embedding=result["embedding"],
            )
            .on_conflict_do_update(
                index_elements=[embedding_vectors.c.embedding_id],
                set_={
                    "dimensions": result["dimensions"],
                    "embedding": result["embedding"],
                },
            )
        )
        version = db.get(DocumentVersion, version_id)
        version.artifacts = {
            **(version.artifacts or {}),
            "summary_embedding": {
                "status": "completed",
                "summary": summary,
                "summary_seconds": summary_seconds,
                "embedding_seconds": embedding_seconds,
                "model_id": MODEL_ID,
            },
        }
        db.flush()
    return {
        "status": "completed",
        "blocks": len(blocks),
        "summary_seconds": summary_seconds,
        "embedding_seconds": embedding_seconds,
    }
