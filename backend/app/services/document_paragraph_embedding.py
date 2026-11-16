"""Ordered stored blocks -> overlapping raw paragraphs -> vectors, without LLM.

The caller owns commit/rollback. A version row lock serializes concurrent writers.
Writes for a version are atomic; previously committed versions remain reusable.
"""

import hashlib
import json
import math
import os
from uuid import UUID, uuid5
from sqlalchemy import select, delete, func, cast, Integer
from sqlalchemy.dialects.postgresql import insert
from app.models.documents import DocumentBlock, DocumentVersion, EmbeddingModel
from app.models.document_paragraphs import (
    DocumentParagraph,
    DocumentParagraphBlock,
    document_paragraph_embeddings as vectors,
)
from app.services.document_paragraph_chunking import CHUNKING_VERSION, chunk_page
from app.services.paragraph_quality import is_meaningful_paragraph
from app.services.summary_embedding import embed_summary
from app.services.processing_diagnostics import diagnostic_stage, diagnosed
from app.services.pipeline_runtime import blocking_work


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def settings():
    size = int(os.getenv("PARAGRAPH_CHUNK_SIZE", "1000"))
    overlap = int(os.getenv("PARAGRAPH_CHUNK_OVERLAP", "150"))
    if not 0 <= overlap < size:
        raise ValueError("Require 0 <= PARAGRAPH_CHUNK_OVERLAP < PARAGRAPH_CHUNK_SIZE.")
    model = os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest")
    return size, overlap, model, digest(json.dumps([CHUNKING_VERSION, size, overlap]))


def marker_ready(version):
    _, _, model, signature = settings()
    marker = (version.artifacts or {}).get("paragraph_embedding", {})
    return (
        marker.get("status") == "completed"
        and marker.get("model") == model
        and marker.get("chunking_signature") == signature
        and bool(marker.get("model_id"))
        and isinstance(marker.get("paragraphs"), int)
        and marker["paragraphs"] > 0
    )


def completed_paragraph_version_ids(db):
    """Bulk readiness: marker plus the expected number of real, matching vectors."""
    _, _, model, signature = settings()
    p, v, e = DocumentParagraph, DocumentVersion, vectors.c
    marker = v.artifacts["paragraph_embedding"]
    statement = (
        select(p.version_id)
        .join(v, v.id == p.version_id)
        .join(vectors, e.paragraph_id == p.id)
        .join(EmbeddingModel, EmbeddingModel.id == e.model_id)
        .where(
            marker["status"].astext == "completed",
            marker["model"].astext == model,
            marker["chunking_signature"].astext == signature,
            p.chunking_signature == signature,
            e.input_hash == p.input_hash,
            EmbeddingModel.model_name == model,
            e.model_id == marker["model_id"].astext,
        )
        .group_by(p.version_id, v.id)
        .having(func.count() == cast(marker["paragraphs"].astext, Integer))
        .having(func.count() > 0)
    )
    return set(db.scalars(statement).all())


def paragraph_embedding_completed(db, version):
    if not marker_ready(version):
        return False
    marker = version.artifacts["paragraph_embedding"]
    count = db.scalar(
        select(func.count())
        .select_from(DocumentParagraph)
        .join(vectors, vectors.c.paragraph_id == DocumentParagraph.id)
        .where(
            DocumentParagraph.version_id == version.id,
            DocumentParagraph.chunking_signature == marker["chunking_signature"],
            vectors.c.model_id == marker["model_id"],
            vectors.c.input_hash == DocumentParagraph.input_hash,
        )
    )
    return count == marker["paragraphs"]


def block_records(blocks):
    return [
        {
            key: getattr(b, key)
            for key in (
                "id",
                "block_index",
                "block_type",
                "page_number",
                "content",
                "source_locator",
                "table_data",
            )
        }
        for b in blocks
    ]


def plan_paragraphs(version_id, blocks):
    # Copy loaded fields on the owning ORM thread before CPU chunking elsewhere.
    return blocking_work(plan_paragraph_records, version_id, block_records(blocks))


def plan_paragraph_records(version_id, records):
    size, overlap, _, signature = settings()
    fingerprint = digest(
        json.dumps(records, ensure_ascii=False, sort_keys=True, default=str)
    )
    pages = {}
    for record in records:
        pages.setdefault(record["page_number"], []).append(record)
    chunked = []
    for page, items in pages.items():
        result = chunk_page(items, size, overlap)
        for chunk in result["chunks"]:
            if chunk["content"].strip():
                chunked.append((page, chunk))
    # Skip information-free paragraphs (empty form rows, page numbers, arrows).
    # A document with nothing else keeps them so its processing does not fail.
    keep = [is_meaningful_paragraph(c["content"], c["embedding_text"]) for _, c in chunked]
    if not any(keep):
        keep = [True] * len(chunked)
    planned = []
    # index also counts skipped paragraphs, so every kept paragraph keeps the same
    # id/paragraph_index it had before this filter existed (gaps are allowed).
    for index, ((page, chunk), kept) in enumerate(zip(chunked, keep)):
        if not kept:
            continue
        input_hash = digest(chunk["embedding_text"])
        planned.append(
            {
                "id": uuid5(
                    UUID(str(version_id)),
                    f"{signature}:{fingerprint}:{index}:{input_hash}",
                ),
                "version_id": version_id,
                "paragraph_index": index,
                "page_number": page,
                "content": chunk["content"],
                "embedding_text": chunk["embedding_text"],
                "input_hash": input_hash,
                "chunking_signature": signature,
                "context_metadata": {
                    key: chunk[key]
                    for key in (
                        "kind",
                        "start",
                        "end",
                        "overlap_characters",
                        "context_sources",
                        "review_flags",
                        "unit_end_reasons",
                    )
                },
                "_refs": chunk["source_blocks"],
            }
        )
    return planned, fingerprint


def validate_vector(result, model):
    vector = result.get("embedding", [])
    if (
        result.get("model") != model
        or not isinstance(vector, (list, tuple))
        or not 1 <= len(vector) <= 16000
        or result.get("dimensions") != len(vector)
        or any(not isinstance(x, (int, float)) or not math.isfinite(x) for x in vector)
        or not any(vector)
    ):
        raise ValueError("Invalid paragraph embedding model/dimensions/vector.")


@diagnosed("paragraph_pipeline")
def ensure_version_paragraph_embeddings(db, version_id, *, embed=None):
    embed = embed or embed_summary
    version_id = UUID(str(version_id))
    version = db.scalar(
        select(DocumentVersion)
        .where(DocumentVersion.id == version_id)
        .with_for_update()
    )
    if version is None:
        raise ValueError("Document version does not exist.")
    blocks = db.scalars(
        select(DocumentBlock)
        .where(DocumentBlock.version_id == version_id)
        .order_by(DocumentBlock.block_index)
    ).all()
    planned, fingerprint = plan_paragraphs(version_id, blocks)
    if not planned:
        raise ValueError("No extracted text to embed as paragraphs.")
    _, _, model, signature = settings()
    marker = (version.artifacts or {}).get("paragraph_embedding", {})
    if marker.get(
        "source_fingerprint"
    ) == fingerprint and paragraph_embedding_completed(db, version):
        return {
            "status": "skipped",
            "reason": "already_completed",
            "paragraphs": len(planned),
        }
    expected_ids = [p["id"] for p in planned]
    # Only the independent paragraph tables are replaced, never legacy chunks.
    db.execute(
        delete(DocumentParagraph).where(
            DocumentParagraph.version_id == version_id,
            DocumentParagraph.id.not_in(expected_ids),
        )
    )
    saved = {
        row["paragraph_id"]: row
        for row in db.execute(
            select(
                vectors.c.paragraph_id,
                vectors.c.input_hash,
                vectors.c.model_id,
                vectors.c.dimensions,
            )
            .join(DocumentParagraph, DocumentParagraph.id == vectors.c.paragraph_id)
            .join(EmbeddingModel, EmbeddingModel.id == vectors.c.model_id)
            .where(
                DocumentParagraph.version_id == version_id,
                EmbeddingModel.model_name == model,
            )
        ).mappings()
    }
    generated = 0
    model_id = None
    dimensions_seen = {row["dimensions"] for row in saved.values()}
    if len(dimensions_seen) > 1:
        raise ValueError("Stored paragraph model has inconsistent dimensions.")
    for paragraph in planned:
        refs = paragraph.pop("_refs")
        statement = insert(DocumentParagraph).values(**paragraph)
        db.execute(statement.on_conflict_do_nothing(index_elements=["id"]))
        previous = saved.get(paragraph["id"])
        if previous and previous["input_hash"] == paragraph["input_hash"]:
            model_id = previous["model_id"]
            continue
        with diagnostic_stage(
            "paragraph_embedding",
            version_id=version_id,
            paragraph=paragraph["paragraph_index"],
        ):
            result = embed(paragraph["embedding_text"])
            validate_vector(result, model)
        dimensions = result["dimensions"]
        if dimensions_seen and dimensions not in dimensions_seen:
            raise ValueError(
                "Paragraph embedding model dimensions changed during processing."
            )
        dimensions_seen.add(dimensions)
        revision = "ollama-name:" + digest(model + ":" + str(dimensions))[:32]
        candidate_id = (
            "document-paragraph-" + digest(model + ":" + str(dimensions))[:32]
        )
        db.execute(
            insert(EmbeddingModel)
            .values(
                id=candidate_id,
                model_name=model,
                revision=revision,
                dimensions=dimensions,
                distance_metric="cosine",
            )
            .on_conflict_do_nothing()
        )
        model_id = db.scalar(
            select(EmbeddingModel.id).where(
                EmbeddingModel.model_name == model,
                EmbeddingModel.revision == revision,
                EmbeddingModel.dimensions == dimensions,
            )
        )
        statement = insert(vectors).values(
            paragraph_id=paragraph["id"],
            model_id=model_id,
            dimensions=dimensions,
            input_hash=paragraph["input_hash"],
            embedding=result["embedding"],
        )
        db.execute(
            statement.on_conflict_do_update(
                index_elements=["paragraph_id", "model_id"],
                set_={
                    "input_hash": statement.excluded.input_hash,
                    "embedding": statement.excluded.embedding,
                    "dimensions": dimensions,
                    "updated_at": func.now(),
                },
            )
        )
        db.execute(
            delete(DocumentParagraphBlock).where(
                DocumentParagraphBlock.paragraph_id == paragraph["id"]
            )
        )
        links = []
        for ref in refs:
            links.append(
                dict(
                    paragraph_id=paragraph["id"],
                    version_id=version_id,
                    block_id=UUID(ref["block_id"]),
                    source_order=len(links),
                    source_start=ref["source_start"],
                    source_end=ref["source_end"],
                    source_role="content",
                )
            )
        # Context can come from the same block or an earlier block and needs exact offsets too.
        spans = {str(b.id): b for b in blocks}
        for context in paragraph["context_metadata"]["context_sources"]:
            original = spans[context["block_id"]]
            # Context offsets are page-relative. Recover the block's page-relative start.
            page_blocks = [
                b
                for b in blocks
                if b.page_number == paragraph["page_number"]
                and (b.content or "").strip()
            ]
            offset = 0
            for block in page_blocks:
                if block.id == original.id:
                    break
                offset += len(block.content) + 1
            links.append(
                dict(
                    paragraph_id=paragraph["id"],
                    version_id=version_id,
                    block_id=original.id,
                    source_order=len(links),
                    source_start=context["start"] - offset,
                    source_end=context["end"] - offset,
                    source_role="context",
                )
            )
        if links:
            db.execute(insert(DocumentParagraphBlock), links)
        generated += 1
    version.artifacts = {
        **(version.artifacts or {}),
        "paragraph_embedding": {
            "status": "completed",
            "model": model,
            "model_id": model_id,
            "paragraphs": len(planned),
            "source_fingerprint": fingerprint,
            "chunking_signature": signature,
        },
    }
    db.flush()
    return {"status": "completed", "paragraphs": len(planned), "generated": generated}
