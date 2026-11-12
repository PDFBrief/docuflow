"""Async scheduling, shared admission limits and transactional upload coverage."""

import asyncio
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.util.concurrency import greenlet_spawn

from app.services.llm.loader import Ollama
from app.services.model_concurrency import (
    InferenceLimiter,
    async_inference_slot,
    inference_slot,
)
from app.services.pipeline_runtime import blocking_work, run_pipeline
from app.services.summary_embedding import embed_summary


class AdaptedFixture:
    """Exercise the same suspension mechanism without connecting to a DB."""

    async def run_sync(self, function):
        return await greenlet_spawn(function, None)


class AsyncPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_ocr_runs_off_loop_and_model_waits_use_async_http(self):
        loop_thread = threading.get_ident()
        worker_threads, endpoints = [], []
        entered, release = asyncio.Event(), asyncio.Event()

        def ocr():
            worker_threads.append(threading.get_ident())
            time.sleep(0.02)
            return "recognized text"

        async def respond(request):
            endpoints.append(request.url.path)
            if request.url.path == "/api/generate":
                entered.set()
                await release.wait()
                return httpx.Response(200, json={"done": True, "response": "summary"})
            return httpx.Response(
                200, json={"model": "bge-m3:latest", "embeddings": [[0.1, 0.2]]}
            )

        real_client = httpx.AsyncClient

        def pipeline(db):
            text = blocking_work(ocr)
            model = Ollama("fixture", "http://fixture", 2048, 0, "1m", 5)
            return embed_summary(model.summarize(text))

        with patch(
            "httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ), patch("httpx.Client", side_effect=AssertionError("sync HTTP used")):
            task = asyncio.create_task(run_pipeline(AdaptedFixture(), pipeline))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                # The loop can run this task even while Ollama hasn't responded.
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                release.set()
            result = await asyncio.wait_for(task, 2)
        self.assertEqual(result["embedding"], [0.1, 0.2])
        self.assertEqual(endpoints, ["/api/generate", "/api/embed"])
        self.assertTrue(all(ident != loop_thread for ident in worker_threads))

    async def test_sync_and_async_callers_share_one_budget(self):
        name = "TEST_ASYNC_DOCUMENT_LIMIT"
        sync_entered, release_sync = threading.Event(), threading.Event()
        async_entered = asyncio.Event()

        def legacy():
            with inference_slot(name, 1):
                sync_entered.set()
                release_sync.wait(3)

        async def modern():
            async with async_inference_slot(name, 1):
                async_entered.set()

        with patch.dict(os.environ, {"MODEL_RUNTIME": "cpu"}):
            thread_task = asyncio.create_task(asyncio.to_thread(legacy))
            self.assertTrue(await asyncio.to_thread(sync_entered.wait, 2))
            task = asyncio.create_task(modern())
            try:
                await asyncio.sleep(0.02)
                self.assertFalse(async_entered.is_set())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release_sync.set()
                await thread_task
            # Cancelled waiters must not leak or consume the next permit.
            await asyncio.wait_for(modern(), 1)

    async def test_cancel_after_permit_grant_returns_it(self):
        limiter = InferenceLimiter(1)
        await limiter.acquire_async()
        waiter = asyncio.create_task(limiter.acquire_async())
        await asyncio.sleep(0)
        limiter.release()
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        await asyncio.wait_for(limiter.acquire_async(), 1)
        limiter.release()

    async def test_cancellation_waits_for_ocr_before_cleanup(self):
        started, release = threading.Event(), threading.Event()
        finished = []

        def ocr():
            started.set()
            release.wait(2)
            finished.append(True)

        task = asyncio.create_task(
            run_pipeline(AdaptedFixture(), lambda db: blocking_work(ocr))
        )
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            task.cancel()
            await asyncio.sleep(0.01)
            self.assertFalse(task.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(finished, [True])

    async def test_attachment_tasks_are_bounded_and_cancelled_cleanly(self):
        from app.services.notice_collection import attachment_results_async

        active = peak = 0
        two_started, release = asyncio.Event(), asyncio.Event()

        async def process(key, stop):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_started.set()
            try:
                await release.wait()
                return None, 1, 0
            finally:
                active -= 1

        async def consume():
            return [
                row
                async for row in attachment_results_async(
                    {str(i): "notice" for i in range(10)}, threading.Event(), 2
                )
            ]

        with patch(
            "app.services.notice_collection.process_attachment_job_async",
            side_effect=process,
        ):
            task = asyncio.create_task(consume())
            await asyncio.wait_for(two_started.wait(), 2)
            self.assertEqual(active, 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(peak, 2)
        self.assertEqual(active, 0)

    async def test_async_collector_keeps_other_files_after_one_failure(self):
        from contextlib import nullcontext
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock, MagicMock
        from app.services.notice_collection import collect_notices
        from app.services.pipeline_runtime import adapted_call

        connection, db = MagicMock(), MagicMock()
        connection.scalar.return_value = True
        db.get.return_value = NS(last_scheduled_date=None)
        db.begin_nested.side_effect = lambda: nullcontext()
        visited = []

        async def process(key, stop):
            visited.append(key)
            await asyncio.sleep(0)
            return ("fixture_failure" if key == "b" else None), 1, 0

        with patch("app.services.notice_collection.Session") as session, patch(
            "app.services.notice_collection.fetch_notice_snapshot",
            new=AsyncMock(return_value={"total": 1, "rows": ["notice"]}),
        ), patch(
            "app.services.notice_collection.normalize_notice",
            return_value=NS(
                id="notice", files=[NS(downloadUrl="https://www.bizinfo.go.kr/file")]
            ),
        ), patch(
            "app.services.notice_collection.upsert_notice",
            return_value=[NS(id=key) for key in ("a", "b", "c")],
        ), patch(
            "app.services.notice_collection.process_attachment_job_async",
            side_effect=process,
        ), patch(
            "app.services.notice_collection.backfill_notice_paragraphs_async",
            new=AsyncMock(return_value={}),
        ):
            session.return_value.__enter__.return_value = db
            result = await greenlet_spawn(
                lambda: adapted_call(collect_notices, _connection=connection)
            )
        self.assertCountEqual(visited, ["a", "b", "c"])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["downloaded"], 3)


@unittest.skipUnless(os.getenv("RUN_DB_TESTS") == "1", "Requires local PostgreSQL")
class AsyncUploadDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.database import get_async_engine, dispose_async_engine
        from app.dependencies import get_async_db, get_current_user_id
        from app.main import app
        from app.models import Announcement, User, Folder
        from app.services.preparations import ensure_preparation

        self.app = app
        self.addAsyncCleanup(dispose_async_engine)
        self.connection = await get_async_engine().connect()
        self.addAsyncCleanup(self.connection.close)
        self.transaction = await self.connection.begin()
        self.addAsyncCleanup(self.transaction.rollback)
        # Keep current model schema and fixture writes isolated from the developer DB.
        from app.database import Base
        schema = 'async_upload_test_' + uuid4().hex
        await self.connection.exec_driver_sql('CREATE SCHEMA ' + schema)
        await self.connection.exec_driver_sql('SET LOCAL search_path TO ' + schema + ', public')
        await self.connection.run_sync(lambda connection: Base.metadata.create_all(connection, checkfirst=False))
        from app.models.vectors import vector_metadata
        await self.connection.run_sync(lambda connection: vector_metadata.create_all(connection, checkfirst=False))
        self.db = AsyncSession(
            bind=self.connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        self.addAsyncCleanup(self.db.close)
        self.owner, self.notice = uuid4(), "ASYNC_TEST_" + uuid4().hex
        self.db.add_all(
            [
                User(
                    id=self.owner,
                    username="async-" + self.owner.hex,
                    password_hash="fixture",
                ),
                Announcement(id=self.notice, title="Async upload fixture"),
            ]
        )
        await self.db.flush()
        self.db.add(Folder(owner_id=self.owner, name="root"))
        await self.db.flush()
        await self.db.run_sync(
            lambda db: ensure_preparation(db, self.owner, self.notice)
        )
        await self.db.commit()

        async def db_override():
            yield self.db

        app.dependency_overrides[get_async_db] = db_override
        app.dependency_overrides[get_current_user_id] = lambda: self.owner
        self.addCleanup(app.dependency_overrides.clear)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        env = patch.dict(os.environ, {"DOCUMENT_STORAGE_PATH": self.directory.name})
        env.start()
        self.addCleanup(env.stop)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app, raise_app_exceptions=False),
            base_url="http://test",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def upload(self, *, fail=False):
        from app.models import EmbeddingModel
        from app.services.text_extractor import TextBlock

        model = await self.db.get(EmbeddingModel, "document-summary-bge-m3")
        dimensions = model.dimensions if model is not None else 4
        self.endpoints = []

        async def respond(request):
            self.endpoints.append(request.url.path)
            await asyncio.sleep(0)
            if request.url.path == "/api/generate":
                return httpx.Response(
                    200, json={"done": True, "response": "지원 요건 요약"}
                )
            return httpx.Response(
                503 if fail else 200,
                json={
                    "model": os.getenv("SUMMARY_EMBEDDING_MODEL", "bge-m3:latest"),
                    "embeddings": [[0.1] * dimensions],
                },
            )

        real_client = httpx.AsyncClient
        with patch(
            "app.services.preparations.extract_document_content",
            return_value=[
                TextBlock(
                    None,
                    None,
                    None,
                    0,
                    "지원 요건과 제출 서류에 관한 원문입니다.",
                    page_index=0,
                )
            ],
        ), patch(
            "httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ), patch(
            "httpx.Client", side_effect=AssertionError("sync HTTP used")
        ):
            return await self.client.post(
                f"/api/preparations/{self.notice}/documents",
                files={"file": ("fixture.pdf", b"%PDF-fixture", "application/pdf")},
            )

    async def test_async_upload_saves_all_three_vector_stages(self):
        from app.models import DocumentVersion

        response = await self.upload()
        self.assertEqual(response.status_code, 200, response.text)
        from app.models import Document

        version = await self.db.scalar(
            select(DocumentVersion)
            .join(Document)
            .where(Document.owner_id == self.owner)
        )
        for marker in (
            "page_summary_embedding",
            "summary_embedding",
            "paragraph_embedding",
        ):
            self.assertEqual(version.artifacts[marker]["status"], "completed")
        from app.services.document_readiness import completed_embedding_version_ids

        self.assertIn(
            version.id, await self.db.run_sync(completed_embedding_version_ids)
        )
        self.assertEqual(
            self.endpoints[:4],
            ["/api/generate", "/api/embed", "/api/generate", "/api/embed"],
        )
        self.assertGreaterEqual(self.endpoints.count("/api/embed"), 3)

    async def test_failed_inference_rolls_back_upload_and_removes_original(self):
        from app.models import Document

        response = await self.upload(fail=True)
        self.assertGreaterEqual(response.status_code, 500)
        count = await self.db.scalar(
            select(func.count())
            .select_from(Document)
            .where(Document.owner_id == self.owner)
        )
        self.assertEqual(count, 0)
        self.assertEqual(
            [p for p in Path(self.directory.name).rglob("*") if p.is_file()], []
        )
