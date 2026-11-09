"""Process-wide limits shared by document processing threads."""

import asyncio
from collections import deque
from concurrent.futures import Future
from contextlib import contextmanager, asynccontextmanager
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


class InferenceLimiter:
    """One FIFO capacity budget for both async tasks and legacy sync callers."""

    def __init__(self, limit):
        self._available = limit
        self._limit = limit
        self._lock = threading.Lock()
        self._waiters = deque()

    def _request(self):
        future = Future()
        with self._lock:
            if self._available:
                self._available -= 1
                future.set_running_or_notify_cancel()
                future.set_result(None)
            else:
                self._waiters.append(future)
        return future

    def acquire(self):
        self._request().result()

    async def acquire_async(self):
        future = self._request()
        try:
            await asyncio.wrap_future(future)
        except BaseException:
            # If already granted, return the permit even when cancellation won
            # the race against delivery to the awaiting task.
            if not future.cancel():
                self.release()
            raise

    def release(self):
        with self._lock:
            while self._waiters:
                future = self._waiters.popleft()
                if future.set_running_or_notify_cancel():
                    future.set_result(None)
                    return
            if self._available >= self._limit:
                raise ValueError("Inference permit released twice.")
            self._available += 1


@lru_cache(maxsize=32)
def _semaphore(name: str, limit: int):
    return InferenceLimiter(limit)


@contextmanager
def inference_slot(name: str, default: int):
    limiter = _semaphore(name, worker_limit(name, default))
    limiter.acquire()
    try:
        yield
    finally:
        limiter.release()


@asynccontextmanager
async def async_inference_slot(name: str, default: int):
    limiter = _semaphore(name, worker_limit(name, default))
    await limiter.acquire_async()
    try:
        yield
    finally:
        limiter.release()
