"""Process-wide limits shared by document processing threads."""

from contextlib import contextmanager
from functools import lru_cache
import os
import threading

from app.core.config import is_vultr_gpu


def worker_limit(name: str, default: int) -> int:
    # Local CPU runs stay sequential, even if a copied GPU .env requests more.
    if not is_vultr_gpu():
        return 1
    value = int(os.getenv(name, str(default)))
    if not 1 <= value <= 32:
        raise ValueError(f"{name} must be between 1 and 32.")
    return value


@lru_cache(maxsize=32)
def _semaphore(name: str, limit: int):
    return threading.BoundedSemaphore(limit)


@contextmanager
def inference_slot(name: str, default: int):
    with _semaphore(name, worker_limit(name, default)):
        yield
