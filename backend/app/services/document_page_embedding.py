"""Stored blocks -> page summaries -> page vectors.

Run from the project root using backend/scripts/embed_document_pages.py.
The notice collector calls ensure_version_page_embeddings after OCR. This
module also provides an independent CLI for existing stored documents.
No PDF extraction or OCR is performed; document_blocks is the only text source.
The caller owns commit/rollback. One call replaces one version's page vectors
atomically, and repeated calls update the same (version_id, page_number) keys.

The existing LLM_* and SUMMARY_EMBEDDING_* settings are reused. Pages are passed
to the existing summarizer without adding metadata or splitting them further;
its context/output limits therefore apply. Existing OCR text is not corrected.
"""

from app.services.processing_diagnostics import diagnostic_stage, diagnosed

import argparse
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
import sys
import time
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from app.database import get_engine, get_session_factory
from app.models import Document, DocumentBlock, DocumentVersion
from app.models.document_page_embeddings import document_page_embeddings as vectors
from app.services.llm.loader import get_llm
from app.services.summary_embedding import embed_summary
from app.services.document_page_diff import (
    match_pages,
    pipeline_signature,
    reuse_source_version,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PageText:
    page_number: int
    text: str
    block_count: int


def build_page_texts(blocks):
    """Use page_number for grouping and block_index for order within each page."""
    grouped = defaultdict(list)
    for block in sorted(blocks, key=lambda item: item.block_index):
        content = (block.content or "").strip()
        if not content:
            continue
        page = block.page_number
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ValueError(
                f"Block {block.block_index} has text but no valid page_number. "
                "Page numbers must be available before page embedding."
            )
        grouped[page].append(content)
    return [
        PageText(page, "\n\n".join(contents), len(contents))
        for page, contents in sorted(grouped.items())
    ]


def _validate_embedding(result):
    model = result.get("model")
    dimensions = result.get("dimensions")
    embedding = result.get("embedding")
    if not isinstance(model, str) or not model.strip() or len(model) > 128:
        raise ValueError("Embedding response has no valid model name.")
    if (
        isinstance(dimensions, bool)
        or not isinstance(dimensions, int)
        or not 1 <= dimensions <= 16000
        or not isinstance(embedding, (list, tuple))
        or len(embedding) != dimensions
        or any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in embedding
        )
    ):
        raise ValueError("Embedding response has invalid dimensions or vector values.")


def ensure_version_page_embeddings(db, version_id):
    """Resume missing/changed pages; skip documents without page metadata."""
    version_id = UUID(str(version_id))
    blocks = db.scalars(
        select(DocumentBlock)
        .where(DocumentBlock.version_id == version_id)
        .order_by(DocumentBlock.block_index)
    ).all()
    nonempty = [block for block in blocks if block.content and block.content.strip()]
    if not nonempty:
        return {"status": "skipped", "reason": "no_text"}
    if all(block.page_number is None for block in nonempty):
        return {"status": "skipped", "reason": "no_page_numbers"}
    # Mixed valid/missing page numbers must not silently lose text.
    pages = build_page_texts(nonempty)
    saved = (
        db.execute(
            select(
                vectors.c.page_number,
                vectors.c.content_hash,
                vectors.c.summary_model,
                vectors.c.embedding_model,
            ).where(vectors.c.version_id == version_id)
        )
        .mappings()
        .all()
    )
    summary_model = os.getenv("LLM_MODEL_NAME", "qwen3:1.7b")
    embedding_model = os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest")
    expected = {
        page.page_number: hashlib.sha256(page.text.encode("utf-8")).hexdigest()
        for page in pages
    }
    version = db.get(DocumentVersion, version_id)
    marker = (getattr(version, "artifacts", None) or {}).get(
        "page_summary_embedding", {}
    )
    if (
        marker.get("pipeline_signature") == pipeline_signature()
        and len(saved) == len(expected)
        and all(
            row["page_number"] in expected
            and row["content_hash"] == expected[row["page_number"]]
            and row["summary_model"] == summary_model
            and row["embedding_model"] == embedding_model
            for row in saved
        )
    ):
        return {"status": "skipped", "reason": "already_completed", "pages": len(pages)}
    return process_version_pages(db, version_id, reuse_existing=True)


# 오류 확인용 코드: 단계별 식별자·소요 시간·원래 예외를 기록한다.
@diagnosed("page_pipeline")
def process_version_pages(
    db, version_id, *, llm_factory=get_llm, embed=embed_summary, reuse_existing=False
):
    """Summarize and embed every nonempty page; do not commit the caller's DB."""
    version_id = UUID(str(version_id))
    version = db.get(DocumentVersion, version_id)
    if version is None:
        raise ValueError(f"Document version does not exist: {version_id}")
    blocks = db.scalars(
        select(DocumentBlock)
        .where(DocumentBlock.version_id == version_id)
        .order_by(DocumentBlock.block_index)
    ).all()
    pages = build_page_texts(blocks)
    if not pages:
        raise ValueError("No nonempty document_blocks are available for this version.")

    # Keep both models warm across file workers.
    # No vectors are written if any page summary/embedding fails.
    reused, pending = {}, pages
    signature = pipeline_signature()
    if reuse_existing:
        saved = (
            db.execute(select(vectors).where(vectors.c.version_id == version_id))
            .mappings()
            .all()
        )
        marker = (version.artifacts or {}).get("page_summary_embedding", {})
        if not saved:
            previous = reuse_source_version(db, version)
            if previous is not None:
                saved = (
                    db.execute(
                        select(vectors).where(vectors.c.version_id == previous.id)
                    )
                    .mappings()
                    .all()
                )
                marker = (previous.artifacts or {}).get("page_summary_embedding", {})
        if marker.get("pipeline_signature") == signature:
            reused, pending = match_pages(
                pages,
                saved,
                os.getenv("LLM_MODEL_NAME", "qwen3:1.7b"),
                os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
            )
    summaries = []
    llm = llm_factory() if pending else None
    # File-level concurrency already bounds parallel page requests. Retain the
    # shared model: unloading here would affect other in-flight file workers.
    for page in pending:
        log.info(
            "페이지 요약 시작 | version=%s | page=%s", version_id, page.page_number
        )
        started = time.perf_counter()
        # 오류 확인용 코드: 이 단계의 실패 위치와 원래 예외를 기록한다.
        with diagnostic_stage(
            "page_summary",
            version_id=version_id,
            page=page.page_number,
            model=llm.model,
        ):
            summary = llm.summarize(page.text)
            if not isinstance(summary, str) or not summary.strip():
                raise ValueError(f"Empty LLM summary for page {page.page_number}.")
        summaries.append((page, summary.strip(), time.perf_counter() - started))

    values = [
        dict(
            version_id=version_id,
            page_number=number,
            **{
                name: row[name]
                for name in (
                    "page_text",
                    "content_hash",
                    "summary",
                    "summary_model",
                    "embedding_model",
                    "dimensions",
                    "summary_seconds",
                    "embedding_seconds",
                )
            },
            embedding=list(row["embedding"]),
        )
        for number, row in reused.items()
    ]
    for page, summary, summary_seconds in summaries:
        log.info(
            "페이지 임베딩 시작 | version=%s | page=%s", version_id, page.page_number
        )
        started = time.perf_counter()
        # 오류 확인용 코드: 이 단계의 실패 위치와 원래 예외를 기록한다.
        with diagnostic_stage(
            "page_embedding", version_id=version_id, page=page.page_number
        ):
            result = embed(summary)
            _validate_embedding(result)
        values.append(
            dict(
                version_id=version_id,
                page_number=page.page_number,
                page_text=page.text,
                content_hash=hashlib.sha256(page.text.encode("utf-8")).hexdigest(),
                summary=summary,
                summary_model=llm.model,
                embedding_model=result["model"],
                dimensions=result["dimensions"],
                embedding=list(result["embedding"]),
                summary_seconds=summary_seconds,
                embedding_seconds=time.perf_counter() - started,
            )
        )

    # 오류 확인용 코드: 이 단계의 실패 위치와 원래 예외를 기록한다.
    with diagnostic_stage("page_vector_store", version_id=version_id):
        with db.begin_nested():
            statement = insert(vectors).values(values)
            changed = {
                name: getattr(statement.excluded, name)
                for name in (
                    "page_text",
                    "content_hash",
                    "summary",
                    "summary_model",
                    "embedding_model",
                    "dimensions",
                    "embedding",
                    "summary_seconds",
                    "embedding_seconds",
                )
            }
            changed["updated_at"] = datetime.now(timezone.utc)
            db.execute(
                statement.on_conflict_do_update(
                    index_elements=[vectors.c.version_id, vectors.c.page_number],
                    set_=changed,
                )
            )
            # Remove obsolete pages if stored blocks were re-extracted with fewer pages.
            db.execute(
                delete(vectors).where(
                    vectors.c.version_id == version_id,
                    vectors.c.page_number.not_in([page.page_number for page in pages]),
                )
            )
            version.artifacts = {
                **(version.artifacts or {}),
                "page_summary_embedding": {
                    "status": "completed",
                    "page_numbers": [page.page_number for page in pages],
                    "summary_model": values[0]["summary_model"],
                    "embedding_models": sorted(
                        {row["embedding_model"] for row in values}
                    ),
                    "pipeline_signature": signature,
                    "reused_pages": len(reused),
                    "computed_pages": len(pending),
                },
            }
            db.flush()
    return {
        "status": "completed",
        "version_id": str(version_id),
        "pages": len(pages),
        "page_numbers": [page.page_number for page in pages],
        "blocks": sum(page.block_count for page in pages),
        "reused_pages": len(reused),
        "computed_pages": len(pending),
    }


def create_table(engine=None):
    """Create only this table; PostgreSQL's vector extension must already exist.

    Normal installations should use the included Alembic migration instead.
    This helper permits independent use without editing the existing app.
    """
    vectors.create(bind=engine if engine is not None else get_engine(), checkfirst=True)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--version-id", type=UUID, help="document_versions.id")
    group.add_argument(
        "--all", action="store_true", help="페이지 블록이 있는 현재 문서 버전 전체"
    )
    parser.add_argument("--limit", type=int, help="--all 처리 문서 수 제한")
    parser.add_argument(
        "--create-table", action="store_true", help="새 페이지 벡터 테이블만 생성"
    )
    args = parser.parse_args()
    if not (args.version_id or args.all or args.create_table):
        parser.error("--version-id, --all 또는 --create-table을 지정하세요.")
    if args.limit is not None and (not args.all or args.limit < 1):
        parser.error("--limit은 --all과 함께 1 이상의 값으로 지정하세요.")
    logging.basicConfig(level=logging.INFO)
    if args.create_table:
        create_table()
        print("document_page_embeddings 테이블 준비 완료", flush=True)
    if not (args.version_id or args.all):
        return

    factory = get_session_factory()
    if args.version_id:
        versions = [args.version_id]
    else:
        with factory() as db:
            statement = (
                select(DocumentVersion.id)
                .join(Document, Document.id == DocumentVersion.document_id)
                .where(
                    Document.deleted_at.is_(None),
                    DocumentVersion.is_current.is_(True),
                    select(DocumentBlock.id)
                    .where(
                        DocumentBlock.version_id == DocumentVersion.id,
                        DocumentBlock.page_number > 0,
                        func.length(func.trim(DocumentBlock.content)) > 0,
                    )
                    .exists(),
                )
                .order_by(DocumentVersion.id)
            )
            if args.limit:
                statement = statement.limit(args.limit)
            versions = db.scalars(statement).all()

    completed = failed = 0
    for version_id in versions:
        with factory() as db:
            try:
                result = process_version_pages(db, version_id)
                db.commit()
                completed += 1
                print(json.dumps(result, ensure_ascii=False), flush=True)
            except Exception:
                db.rollback()
                failed += 1
                log.exception("페이지 임베딩 실패 | version=%s", version_id)
    print(json.dumps({"completed": completed, "failed": failed}), flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
