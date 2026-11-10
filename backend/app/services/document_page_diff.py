"""Match pages by content, independently of page numbers (including duplicates)."""

from collections import defaultdict, deque
import hashlib
import json
import os
from uuid import UUID

from app.services.llm.loader import SYSTEM_PROMPT


def page_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def reuse_source_version(db, version):
    """Only reuse a predecessor belonging to the same logical document."""
    from app.models import DocumentVersion

    identifier = (version.artifacts or {}).get("previous_version_id")
    if not identifier:
        return None
    previous = db.get(DocumentVersion, UUID(identifier))
    if (
        previous is None
        or previous.document_id != version.document_id
        or previous.id == version.id
    ):
        raise ValueError("Invalid previous document version.")
    return previous


def pipeline_signature():
    # Bump the recipe if summarization options/formatting change.
    settings = {
        "recipe": 1,
        "system": SYSTEM_PROMPT,
        "context": os.getenv("LLM_CONTEXT_SIZE", "2048"),
        "summary_model": os.getenv("LLM_MODEL_NAME", "qwen3:1.7b"),
        "embedding_model": os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
        "server": os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
    }
    return page_hash(json.dumps(settings, sort_keys=True, ensure_ascii=False))


def match_pages(pages, saved, summary_model, embedding_model):
    candidates = defaultdict(deque)
    for row in saved:
        if (
            row["summary_model"] == summary_model
            and row["embedding_model"] == embedding_model
        ):
            candidates[row["content_hash"]].append(row)
    reused, pending = {}, []
    for page in pages:
        matches = candidates[page_hash(page.text)]
        if matches:
            reused[page.page_number] = matches.popleft()
        else:
            pending.append(page)
    return reused, pending
