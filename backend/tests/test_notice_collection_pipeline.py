import unittest
import threading
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.notice_collection import collect_notices


class CollectionPipelineTests(unittest.TestCase):
    def setUp(self):
        backfill = patch(
            "app.services.notice_collection.backfill_notice_paragraphs", return_value={}
        )
        self.backfill = backfill.start()
        self.addCleanup(backfill.stop)

    def run_collection(self, failure=None, barrier=None, runtime="vultr-gpu"):
        connection = MagicMock()
        connection.scalar.return_value = True
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        db = MagicMock()
        state = NS(last_scheduled_date=None)
        db.get.return_value = state
        db.begin_nested.side_effect = lambda: nullcontext()
        documents = [[NS(id="a-1"), NS(id="a-2")], [NS(id="b-1")]]
        thread_ids = set()

        def job(document_id, stop):
            thread_ids.add(threading.get_ident())
            if barrier is not None:
                barrier.wait(timeout=5)
            return (failure if document_id == "a-2" else None), 1, 0

        with patch(
            "app.services.notice_collection.get_engine", return_value=engine
        ), patch("app.services.notice_collection.Session") as session, patch(
            "app.services.notice_collection.fetch_notice_snapshot",
            new=AsyncMock(return_value={"total": 2, "rows": ["a", "b"]}),
        ), patch(
            "app.services.notice_collection.normalize_notice",
            side_effect=lambda raw: NS(
                id=raw, files=[NS(downloadUrl="https://example.com/file.pdf")]
            ),
        ), patch(
            "app.services.notice_collection.upsert_notice", side_effect=documents
        ), patch(
            "app.services.notice_collection.httpx.Client"
        ), patch(
            "app.services.notice_collection.process_attachment_job",
            side_effect=job,
        ) as process:
            session.return_value.__enter__.return_value = db
            with patch.dict(
                "os.environ", {"NOTICE_FILE_WORKERS": "3", "MODEL_RUNTIME": runtime}
            ):
                result = collect_notices()
        self.assertCountEqual(
            [call.args[0] for call in process.call_args_list],
            [doc.id for doc in documents[0] + documents[1]],
        )
        self.assertEqual(result["downloaded"], 3)
        if barrier is not None:
            self.assertEqual(len(thread_ids), 3)
        if runtime != "vultr-gpu":
            self.assertEqual(thread_ids, {threading.get_ident()})
        return result

    def test_cpu_runs_files_sequentially_without_thread_pool(self):
        with patch("app.services.notice_collection.ThreadPoolExecutor") as pool:
            self.assertEqual(self.run_collection(runtime="")["status"], "completed")
        pool.assert_not_called()

    def test_files_actually_overlap_in_separate_threads(self):
        self.assertEqual(
            self.run_collection(barrier=threading.Barrier(3))["status"], "completed"
        )

    def test_processes_every_attachment_for_each_announcement(self):
        result = self.run_collection()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["notices"], 2)
        self.assertEqual(result["failedNotices"], 0)

    def test_attachment_failure_keeps_processing_other_announcements(self):
        result = self.run_collection("ocr_embedding:RuntimeError")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["failedNotices"], 1)
