"""Shortlist editable draft fields with a reusable Ollama embedding index."""

import logging
import math
import os
import re
from array import array
from functools import lru_cache
from threading import Lock

import httpx

from app.core.config import ollama_gpu_layers
from app.services.model_concurrency import inference_slot


MIN_LEXICAL_SCORE = 0.78
MIN_LEXICAL_MARGIN = 0.10
# Development-set calibration for the default BGE-M3 model.
MIN_COSINE = 0.727429
MAX_CANDIDATES = 5
EMBEDDING_BATCH_SIZE = 96
MAX_LABEL_LENGTH = 300
EMBEDDING_TIMEOUT_SECONDS = 8
_INDEX_LOCKS = tuple(Lock() for _ in range(32))


def selector_text(section, field):
    return f"구역: {section or '(미지정)'}\n항목: {field}"


def lexical_confident(scores):
    return bool(scores and scores[0] >= MIN_LEXICAL_SCORE
                and (len(scores) == 1 or scores[0] - scores[1] >= MIN_LEXICAL_MARGIN))


def _embedding_backend():
    return (
        os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/"),
        os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
    )


def _embed_labels(texts, backend):
    base, model = backend
    with inference_slot("SUMMARY_EMBEDDING_MAX_CONCURRENCY", 2), httpx.Client(
        base_url=base,
        timeout=EMBEDDING_TIMEOUT_SECONDS,
        trust_env=False,
    ) as client:
        response = client.post("/api/embed", json={
            "model": model,
            "input": texts,
            "truncate": False,
            "keep_alive": os.getenv("SUMMARY_EMBEDDING_KEEP_ALIVE", "10m"),
            "options": {"num_gpu": ollama_gpu_layers("SUMMARY_EMBEDDING_GPU_LAYERS")},
        })
        response.raise_for_status()
        return response.json()["embeddings"]


def _unit_vectors(values, count):
    if not isinstance(values, list) or len(values) != count:
        raise ValueError("Unexpected embedding count")
    vectors = []
    for value in values:
        if (not isinstance(value, list) or not value
                or any(type(component) not in (int, float) for component in value)
                or vectors and len(value) != len(vectors[0])):
            raise ValueError("Invalid embedding vector")
        length = math.hypot(*value)
        if not length or not math.isfinite(length):
            raise ValueError("Invalid embedding magnitude")
        vectors.append([component / length for component in value])
    return vectors


@lru_cache(maxsize=32)
def _draft_index(draft_id, backend, labels):
    """Store only field vectors, keyed by the exact labels in a scoped draft."""
    index = {}
    for start in range(0, len(labels), EMBEDDING_BATCH_SIZE):
        batch = labels[start:start + EMBEDDING_BATCH_SIZE]
        vectors = _unit_vectors(_embed_labels(list(batch), backend), len(batch))
        index.update((label, array("f", vector)) for label, vector in zip(batch, vectors, strict=True))
    return index


def semantic_min_cosine():
    try:
        value = float(os.getenv("DRAFT_SEMANTIC_MIN_COSINE", str(MIN_COSINE)))
        if 0 <= value <= 1:
            return value
    except ValueError:
        pass
    return MIN_COSINE


def semantic_rows(sections):
    rows = []
    for section in sections:
        if len(section.field_label) <= MAX_LABEL_LENGTH:
            heading, _, field = section.field_label.rpartition(" > ")
            if any(char.isalnum() for char in field):
                rows.append((section, heading, field))
    return rows


def semantic_scope(rows, selector):
    from .service import compact_field_label, matches_short_field_label

    def in_heading_scope(qualifier):
        normalized = compact_field_label(qualifier)
        if not normalized:
            return []
        return [
            row for row in rows
            if row[1] and (
                any(normalized == compact_field_label(part) for part in (row[1], *row[1].split(" > ")))
                or matches_short_field_label(row[0].field_label, normalized + compact_field_label(row[2]))
            )
        ]

    heading, _, field = selector.rpartition(" > ")
    if heading:
        eligible = in_heading_scope(heading) or [row for row in rows if row[1]]
        return heading, field, eligible
    # The extracted selector can still contain a spoken heading without a delimiter.
    for boundary in reversed(list(re.finditer(r"\s+", field))):
        prefix, suffix = field[:boundary.start()], field[boundary.end():]
        if any(char.isalnum() for char in suffix) and (scoped := in_heading_scope(prefix)):
            return prefix, suffix, scoped
    return heading, field, rows


def score_semantic_rows(rows, index, query):
    return sorted(
        (
            (math.fsum(a * b for a, b in zip(query, index[selector_text(heading, field)], strict=True)), row)
            for row, heading, field in rows
        ),
        key=lambda pair: (-pair[0], pair[1].position, pair[1].id),
    )


def semantic_candidates(draft_id, sections, field_label):
    """Prepare a cold index once, then embed exactly one selector per search."""
    rows = semantic_rows(sections)
    heading, field, eligible = semantic_scope(rows, field_label)
    if not eligible or not any(char.isalnum() for char in field):
        return []
    labels = tuple(sorted({selector_text(h, f) for _, h, f in rows}))
    backend = _embedding_backend()
    try:
        # Serialize simultaneous first searches of a draft without blocking other drafts.
        with _INDEX_LOCKS[hash(draft_id) % len(_INDEX_LOCKS)]:
            index = _draft_index(draft_id, backend, labels)
        query, = _unit_vectors(_embed_labels([selector_text(heading, field)], backend), 1)
        ranked = score_semantic_rows(eligible, index, query)
    except (httpx.HTTPError, httpx.InvalidURL, KeyError, TypeError, ValueError, OverflowError, RuntimeError) as error:
        logging.getLogger(__name__).info("Draft candidate embeddings unavailable: %s", type(error).__name__)
        return None
    floor = semantic_min_cosine()
    return [row for score, row in ranked if score >= floor][:MAX_CANDIDATES]
