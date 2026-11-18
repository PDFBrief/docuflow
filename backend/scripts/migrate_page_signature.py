"""One-time: mark page summaries made while the Ollama address was part of the signature."""
import json, os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sqlalchemy import text
from app.database import get_engine
from app.services.document_page_diff import page_hash, pipeline_signature
from app.services.llm.loader import SYSTEM_PROMPT


def legacy_signature(url):
    # Same settings as before, plus the server address that was removed.
    settings = {
        "recipe": 1,
        "system": SYSTEM_PROMPT,
        "context": os.getenv("LLM_CONTEXT_SIZE", "2048"),
        "summary_model": os.getenv("LLM_MODEL_NAME", "qwen3:1.7b"),
        "embedding_model": os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
        "server": url,
    }
    return page_hash(json.dumps(settings, sort_keys=True, ensure_ascii=False))


apply = "--apply" in sys.argv
urls = [a for a in sys.argv[1:] if a != "--apply"] or [os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")]
old = [legacy_signature(u) for u in urls]
where = "artifacts->'page_summary_embedding'->>'pipeline_signature' = ANY(:old)"
with get_engine().begin() as db:
    count = db.execute(text(f"SELECT count(*) FROM document_versions WHERE {where}"), {"old": old}).scalar()
    print(f"예전 지문 문서 버전: {count}개 (주소: {', '.join(urls)})")
    if apply:
        db.execute(text(
            "UPDATE document_versions SET artifacts = jsonb_set(artifacts, "
            "'{page_summary_embedding,pipeline_signature}', to_jsonb(CAST(:new AS text))) WHERE " + where),
            {"new": pipeline_signature(), "old": old})
        print("새 지문으로 변경했습니다.")