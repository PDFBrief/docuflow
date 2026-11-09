"""Adapt existing transactional document services to SQLAlchemy async sessions.

SQLAlchemy run_sync keeps ORM operations on its async driver. Slow non-DB work
must explicitly use blocking_work; HTTP coroutines use await_io. No Session or
ORM object is sent to a worker thread.
"""

import asyncio
from contextvars import ContextVar

from sqlalchemy.util import await_only

_async_pipeline = ContextVar("async_document_pipeline", default=False)


def is_async_pipeline():
    return _async_pipeline.get()


def await_io(awaitable):
    """Suspend the SQLAlchemy greenlet, not the event loop or a worker thread."""
    return await_only(awaitable)


async def _blocking_work(function, args, kwargs):
    # A cancelled request must not close/remove files while OCR still uses them.
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancellation:
        try:
            await task
        except BaseException:
            pass
        raise cancellation


def blocking_work(function, *args, **kwargs):
    if is_async_pipeline():
        return await_io(_blocking_work(function, args, kwargs))
    return function(*args, **kwargs)


def adapted_call(function, *args, **kwargs):
    """Only call inside AsyncSession/AsyncConnection.run_sync()."""
    token = _async_pipeline.set(True)
    try:
        return function(*args, **kwargs)
    finally:
        _async_pipeline.reset(token)


async def run_pipeline(session, function, *args, **kwargs):
    return await session.run_sync(
        lambda sync_session: adapted_call(function, sync_session, *args, **kwargs)
    )
