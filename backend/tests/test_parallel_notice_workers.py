import os
import threading
import tempfile
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from app.services.model_concurrency import inference_slot, worker_limit
from app.services.notice_collection import process_attachment_job
from app.services.paddle_ocr_service import _shared_service, shared_ocr_service


class ParallelWorkerTests(unittest.TestCase):
    def test_parallel_files_share_one_serialized_ocr_predictor(self):
        entered = threading.Event()
        release = threading.Event()
        counter_lock = threading.Lock()
        active = peak = 0

        def predict(path):
            nonlocal active, peak
            with counter_lock:
                active += 1
                peak = max(peak, active)
            try:
                entered.set()
                if not release.wait(timeout=5):
                    raise TimeoutError("test release missing")
                return {"rec_texts": ["recognized text"]}
            finally:
                with counter_lock:
                    active -= 1

        _shared_service.cache_clear()
        self.addCleanup(_shared_service.cache_clear)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.png"
            path.write_bytes(b"image")
            with patch(
                "app.services.paddle_ocr_service.is_vultr_gpu", return_value=False
            ), patch("app.services.paddle_ocr_service.PaddleOCR") as factory:
                factory.return_value.ocr.side_effect = predict

                def run():
                    return shared_ocr_service().ocr_file(path).text

                with ThreadPoolExecutor(max_workers=5) as pool:
                    futures = [pool.submit(run) for _ in range(5)]
                    try:
                        self.assertTrue(entered.wait(timeout=3))
                    finally:
                        release.set()
                    self.assertEqual(
                        [f.result(timeout=5) for f in futures], ["recognized text"] * 5
                    )
                factory.assert_called_once()
        self.assertEqual(peak, 1)

    def test_worker_owns_session_and_local_counters(self):
        sessions = []
        barrier = threading.Barrier(2)

        def session_factory(*args, **kwargs):
            db = MagicMock()
            db.get.side_effect = lambda model, key: NS(id=key, deleted_at=None)
            context = MagicMock()
            context.__enter__.return_value = db
            sessions.append(db)
            return context

        def process(db, client, doc, counters, stop):
            barrier.wait(timeout=5)
            counters.downloaded_count += 1 if doc.id == "a" else 2
            return None

        with patch(
            "app.services.notice_collection.Session", side_effect=session_factory
        ), patch("app.services.notice_collection.get_engine"), patch(
            "app.services.notice_collection.httpx.Client"
        ), patch(
            "app.services.notice_collection.process_notice_attachment",
            side_effect=process,
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(
                    pool.map(
                        lambda key: process_attachment_job(key, threading.Event()),
                        ["a", "b"],
                    )
                )
        self.assertEqual(results, [(None, 1, 0), (None, 2, 0)])
        self.assertIsNot(sessions[0], sessions[1])

    def test_stop_does_not_start_another_file(self):
        stop = threading.Event()
        stop.set()
        with patch("app.services.notice_collection.Session") as session:
            self.assertEqual(process_attachment_job("file", stop), ("cancelled", 0, 0))
        session.assert_not_called()

    def test_shared_inference_limit_bounds_all_file_threads(self):
        release = threading.Event()
        reached_limit = threading.Event()
        lock = threading.Lock()
        active = peak = 0

        def infer():
            nonlocal active, peak
            with inference_slot("TEST_INFERENCE_CONCURRENCY", 2):
                with lock:
                    active += 1
                    peak = max(peak, active)
                    if active == 2:
                        reached_limit.set()
                try:
                    if not release.wait(timeout=5):
                        raise TimeoutError("test release missing")
                finally:
                    with lock:
                        active -= 1

        with patch.dict(
            os.environ,
            {"TEST_INFERENCE_CONCURRENCY": "2", "MODEL_RUNTIME": "vultr-gpu"},
        ):
            with ThreadPoolExecutor(max_workers=5) as pool:
                futures = [pool.submit(infer) for _ in range(5)]
                try:
                    self.assertTrue(reached_limit.wait(timeout=3))
                finally:
                    release.set()
                for future in futures:
                    future.result(timeout=5)
        self.assertEqual(peak, 2)

    def test_invalid_worker_limit_is_rejected(self):
        for value in ("0", "-1", "100", "invalid"):
            with self.subTest(value=value), patch.dict(
                os.environ, {"NOTICE_FILE_WORKERS": value, "MODEL_RUNTIME": "vultr-gpu"}
            ):
                with self.assertRaises(ValueError):
                    worker_limit("NOTICE_FILE_WORKERS", 5)

    def test_cpu_ignores_parallel_settings(self):
        for runtime in ("", "cpu", "local"):
            with self.subTest(runtime=runtime), patch.dict(
                os.environ,
                {
                    "MODEL_RUNTIME": runtime,
                    "NOTICE_FILE_WORKERS": "5",
                    "LLM_MAX_CONCURRENCY": "5",
                    "SUMMARY_EMBEDDING_MAX_CONCURRENCY": "2",
                },
            ):
                self.assertEqual(worker_limit("NOTICE_FILE_WORKERS", 5), 1)
                self.assertEqual(worker_limit("LLM_MAX_CONCURRENCY", 5), 1)
                self.assertEqual(
                    worker_limit("SUMMARY_EMBEDDING_MAX_CONCURRENCY", 2), 1
                )

    def test_gpu_uses_defaults_and_overrides(self):
        with patch.dict(os.environ, {"MODEL_RUNTIME": "vultr-gpu"}, clear=True):
            self.assertEqual(worker_limit("NOTICE_FILE_WORKERS", 5), 5)
            self.assertEqual(worker_limit("SUMMARY_EMBEDDING_MAX_CONCURRENCY", 2), 2)
            with patch.dict(os.environ, {"NOTICE_FILE_WORKERS": "3"}):
                self.assertEqual(worker_limit("NOTICE_FILE_WORKERS", 5), 3)
