import unittest
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.notice_collection import collect_notices


class CollectionPipelineTests(unittest.TestCase):
    def run_collection(self, failure=None):
        connection = MagicMock()
        connection.scalar.return_value = True
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        db = MagicMock()
        state = NS(last_scheduled_date=None)
        db.get.return_value = state
        db.begin_nested.side_effect = lambda: nullcontext()
        documents = [[NS(id="a-1"), NS(id="a-2")], [NS(id="b-1")]]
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
            "app.services.notice_collection.process_notice_attachment",
            side_effect=[None, failure, None],
        ) as process:
            session.return_value.__enter__.return_value = db
            result = collect_notices()
        self.assertEqual(
            [call.args[2] for call in process.call_args_list],
            documents[0] + documents[1],
        )
        return result

    def test_processes_every_attachment_for_each_announcement(self):
        result = self.run_collection()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["notices"], 2)
        self.assertEqual(result["failedNotices"], 0)

    def test_attachment_failure_keeps_processing_other_announcements(self):
        result = self.run_collection("ocr_embedding:RuntimeError")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["failedNotices"], 1)
