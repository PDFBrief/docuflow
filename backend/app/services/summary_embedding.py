import os

import httpx
from dotenv import load_dotenv

from app.core.config import BACKEND_ROOT
from app.services.embedding_validation import validate_embedding


def embed_summary(summary: str) -> dict:
    if not summary.strip():
        raise ValueError("Summary must not be empty.")
    load_dotenv(BACKEND_ROOT / ".env", override=False)
    base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    with httpx.Client(
        base_url=base,
        timeout=float(os.getenv("LLM_TIMEOUT_SECONDS", "180")),
        trust_env=False,
    ) as client:
        response = client.post(
            "/api/embed",
            json={
                "model": os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
                "input": summary,
                "truncate": False,
                "keep_alive": 0,
                "options": {
                    "num_gpu": int(os.getenv("SUMMARY_EMBEDDING_GPU_LAYERS", "0"))
                },
            },
        )
        response.raise_for_status()
        data = response.json()
    vectors = data.get("embeddings") if isinstance(data, dict) else None
    if (
        not isinstance(vectors, list)
        or len(vectors) != 1
        or not isinstance(vectors[0], list)
    ):
        raise RuntimeError('Invalid embedding vector returned by Ollama.')

    result = {
        'model': data.get(
            'model', os.getenv('SUMMARY_EMBEDDING_MODEL', 'bge-m3:latest')
        ),
        'dimensions': len(vectors[0]),
        'embedding': vectors[0],
    }
    try:
        validate_embedding(result)
    except ValueError as error:
        raise RuntimeError('Invalid embedding vector returned by Ollama.') from error
    return result
