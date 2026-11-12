from app.services.processing_diagnostics import diagnostic_stage, diagnosed
import logging
import math
import os
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

import httpx
from dotenv import load_dotenv

from app.core.config import BACKEND_ROOT, ollama_gpu_layers
from app.services.model_concurrency import inference_slot, async_inference_slot
from app.services.pipeline_runtime import is_async_pipeline, await_io


_timeout_override = ContextVar('summary_embedding_timeout_override', default=None)


@contextmanager
def embedding_timeout(seconds):
    token = _timeout_override.set(seconds)
    try:
        yield
    finally:
        _timeout_override.reset(token)


def _request_timeout():
    configured = float(os.getenv("LLM_TIMEOUT_SECONDS", "180"))
    override = _timeout_override.get()
    return configured if override is None else min(configured, override)


# 오류 확인용 코드: 단계별 식별자·소요 시간·원래 예외를 기록한다.
@diagnosed("embedding_request")
def embed_summary(summary: str) -> dict:
    if is_async_pipeline():
        return await_io(aembed_summary(summary))
    if not summary.strip():
        raise ValueError("Summary must not be empty.")
    load_dotenv(BACKEND_ROOT / ".env", override=False)
    base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    with inference_slot("SUMMARY_EMBEDDING_MAX_CONCURRENCY", 2), httpx.Client(
        base_url=base,
        timeout=_request_timeout(),
        trust_env=False,
    ) as client:
        response = client.post(
            "/api/embed",
            json={
                "model": os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
                "input": summary,
                "truncate": False,
                "keep_alive": os.getenv("SUMMARY_EMBEDDING_KEEP_ALIVE", "10m"),
                "options": {
                    "num_gpu": ollama_gpu_layers("SUMMARY_EMBEDDING_GPU_LAYERS")
                },
            },
        )
        # 오류 확인용 코드: HTTP 실패 시 Ollama가 반환한 원인을 기록한다.
        if response.is_error:
            logging.getLogger(__name__).error(
                "Ollama request failed | endpoint=/api/embed | model=%s | status=%s | response=%s",
                os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
                response.status_code,
                response.text[:2000],
            )
        response.raise_for_status()
        data = response.json()
    return _embedding_result(data)


def _embedding_result(data):
    vectors = data.get("embeddings")
    if (
        not isinstance(vectors, list)
        or len(vectors) != 1
        or not vectors[0]
        or any(
            not isinstance(x, (int, float)) or not math.isfinite(x) for x in vectors[0]
        )
    ):
        raise RuntimeError("Invalid embedding vector returned by Ollama.")

    return {
        "model": data.get(
            "model", os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest")
        ),
        "dimensions": len(vectors[0]),
        "embedding": vectors[0],
    }


async def aembed_summary(summary: str) -> dict:
    if not summary.strip():
        raise ValueError("Summary must not be empty.")
    await asyncio.to_thread(load_dotenv, BACKEND_ROOT / ".env", override=False)
    base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    async with async_inference_slot("SUMMARY_EMBEDDING_MAX_CONCURRENCY", 2):
        async with httpx.AsyncClient(
            base_url=base,
            timeout=_request_timeout(),
            trust_env=False,
        ) as client:
            response = await client.post(
                "/api/embed",
                json={
                    "model": os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
                    "input": summary,
                    "truncate": False,
                    "keep_alive": os.getenv("SUMMARY_EMBEDDING_KEEP_ALIVE", "10m"),
                    "options": {
                        "num_gpu": ollama_gpu_layers("SUMMARY_EMBEDDING_GPU_LAYERS")
                    },
                },
            )
            if response.is_error:
                logging.getLogger(__name__).error(
                    "Ollama request failed | endpoint=/api/embed | model=%s | status=%s | response=%s",
                    os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
                    response.status_code,
                    response.text[:2000],
                )
            response.raise_for_status()
            return _embedding_result(response.json())
