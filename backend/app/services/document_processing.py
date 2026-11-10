"""Document embedding stages, with caller-owned atomic update support.

User uploads retain their current entry point. Notice collection invokes this
pipeline after extraction, avoiding nested duplicate model calls.
"""

import logging
from sqlalchemy import select
from app.services.document_page_embedding import ensure_version_page_embeddings
from app.services.document_summary_embedding import (
    process_version as process_summary_embedding,
)
from app.services.processing_diagnostics import diagnostic_stage
from app.services.document_paragraph_embedding import (
    ensure_version_paragraph_embeddings,
)

log = logging.getLogger(__name__)


def summary_embedding_completed(db, version):
    from app.models import Embedding
    from app.models.vectors import embedding_vectors
    from app.services.document_summary_embedding import MODEL_ID

    marker = (version.artifacts or {}).get("summary_embedding", {})
    if marker.get("status") != "completed" or marker.get("model_id") != MODEL_ID:
        return False
    return (
        db.scalar(
            select(Embedding.id)
            .join(embedding_vectors, embedding_vectors.c.embedding_id == Embedding.id)
            .where(Embedding.version_id == version.id, Embedding.model_id == MODEL_ID)
            .limit(1)
        )
        is not None
    )


def ensure_page_embeddings(db, version, *, atomic=False):
    """Commit page vectors separately so later failures preserve OCR/pages."""
    version_id = version.id
    if atomic:
        return ensure_version_page_embeddings(db, version_id)
    try:
        result = ensure_version_page_embeddings(db, version_id)
        if result["status"] == "completed":
            # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
            with diagnostic_stage("database_commit"):
                db.commit()
            log.info(
                "페이지 임베딩 저장 완료 | version=%s | pages=%s",
                version_id,
                result["pages"],
            )
        return result
    except Exception as error:
        db.rollback()
        # Preserve the error outside the failed vector transaction for diagnosis.
        version.artifacts = {
            **(version.artifacts or {}),
            "page_summary_embedding": {
                "status": "failed",
                "error": f"{type(error).__name__}: {error}",
            },
        }
        # 오류 확인용 코드: SQL 실행 이후 실제 commit 실패도 별도로 기록한다.
        with diagnostic_stage("database_commit"):
            db.commit()
        log.exception("페이지 임베딩 실패 | version=%s", version_id)
        raise


def ensure_document_embeddings(db, version, *, atomic=False):
    """Run missing page/whole vectors once; preserve page recipe metadata.

    With atomic=True, the caller commits or rolls back the entire new version.
    Otherwise each successful stage is committed so retries can resume.
    """
    page_result = ensure_page_embeddings(db, version, atomic=atomic)
    if summary_embedding_completed(db, version):
        result = {"status": "skipped", "reason": "already_completed"}
    else:
        with db.begin_nested():
            result = process_summary_embedding(db, version.id)
            if result.get("status") != "completed":
                raise RuntimeError(
                    "첨부파일에서 임베딩할 텍스트를 추출하지 못했습니다."
                )
        if not atomic:
            with diagnostic_stage("database_commit"):
                db.commit()
    paragraphs = ensure_paragraph_embeddings(db, version, atomic=atomic)
    return {"pages": page_result, "summary": result, "paragraphs": paragraphs}


def ensure_paragraph_embeddings(db, version, *, atomic=False):
    if atomic:
        return ensure_version_paragraph_embeddings(db, version.id)
    identifier = version.id
    retrying_failed_paragraphs = (version.artifacts or {}).get(
        "paragraph_embedding", {}
    ).get("status") == "failed"
    try:
        with db.begin_nested():
            result = ensure_version_paragraph_embeddings(db, identifier)
        if result.get("status") == "completed":
            if retrying_failed_paragraphs:
                from app.models import Document

                document = db.get(Document, version.document_id)
                if (
                    document is not None
                    and document.source_type == "announcement"
                    and (document.download_error or "").startswith(
                        "첨부파일 OCR/임베딩 실패:"
                    )
                ):
                    document.download_error = None
            db.commit()
        return result
    except Exception as error:
        db.rollback()
        version.artifacts = {
            **(version.artifacts or {}),
            "paragraph_embedding": {
                "status": "failed",
                "error": f"{type(error).__name__}: {error}",
            },
        }
        db.commit()
        log.exception("단락 임베딩 실패 | version=%s", identifier)
        raise
