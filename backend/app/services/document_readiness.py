"""Bulk real-vector checks for list visibility, independent of announcement search."""

import os
from sqlalchemy import select, func
from app.models.documents import DocumentBlock, DocumentVersion, Embedding
from app.models.document_page_embeddings import document_page_embeddings as pages
from app.models.vectors import embedding_vectors
from app.services.document_page_diff import pipeline_signature
from app.services.document_summary_embedding import MODEL_ID
from app.services.document_paragraph_embedding import completed_paragraph_version_ids


def completed_page_version_ids(db):
    source = (
        db.execute(
            select(
                DocumentBlock.version_id,
                func.count(func.distinct(DocumentBlock.page_number)).label("pages"),
                func.count().label("blocks"),
                func.count(DocumentBlock.page_number).label("located"),
            )
            .where(func.length(func.trim(DocumentBlock.content)) > 0)
            .group_by(DocumentBlock.version_id)
        )
        .mappings()
        .all()
    )
    expected = {r["version_id"]: r for r in source}
    # Formats without page locations legitimately skip the page-summary stage.
    ready = {identifier for identifier, r in expected.items() if r["located"] == 0}
    saved = (
        db.execute(
            select(pages.c.version_id, func.count().label("pages"))
            .join(DocumentVersion, DocumentVersion.id == pages.c.version_id)
            .where(
                pages.c.embedding_model
                == os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
                pages.c.summary_model == os.getenv("LLM_MODEL_NAME", "qwen3:1.7b"),
                DocumentVersion.artifacts["page_summary_embedding"][
                    "pipeline_signature"
                ].astext
                == pipeline_signature(),
            )
            .group_by(pages.c.version_id)
        )
        .mappings()
        .all()
    )
    for r in saved:
        e = expected.get(r["version_id"])
        if e and e["located"] == e["blocks"] and e["pages"] == r["pages"]:
            ready.add(r["version_id"])
    return ready


def completed_embedding_version_ids(db):
    whole = set(
        db.scalars(
            select(Embedding.version_id)
            .join(embedding_vectors, embedding_vectors.c.embedding_id == Embedding.id)
            .where(Embedding.model_id == MODEL_ID)
        ).all()
    )
    return whole & completed_page_version_ids(db) & completed_paragraph_version_ids(db)
