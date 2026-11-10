"""Exercise the real extraction entry point with mocked model/IO boundaries."""

from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from app.services.document_processing import ensure_document_embeddings
from app.services.notice_collection import extract_notice_document
from app.services.preparations import process_uploaded_version


class SingleEmbeddingTests(unittest.TestCase):
    def setUp(self):
        paragraph_patch = patch(
            "app.services.document_processing.ensure_version_paragraph_embeddings",
            return_value={"status": "skipped", "reason": "already_completed"},
        )
        self.paragraph_embed = paragraph_patch.start()
        self.addCleanup(paragraph_patch.stop)
        upload_patch = patch(
            "app.services.preparations.ensure_version_paragraph_embeddings",
            return_value={"status": "completed", "paragraphs": 1},
        )
        upload_patch.start()
        self.addCleanup(upload_patch.stop)
        self.version = NS(
            id=uuid4(),
            extraction_status="pending",
            artifacts={},
            full_text=None,
            storage_key="test.pdf",
            error_message=None,
        )
        self.document = NS(id=uuid4(), announcement_id="N", name="test.pdf")
        self.db = Mock()
        self.db.get.return_value = self.version
        self.db.scalar.return_value = self.version
        self.db.begin_nested.side_effect = lambda: nullcontext()
        self.path = Mock(spec=Path)
        self.path.is_file.return_value = True
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for target in (
            "notice_collection.storage_path",
            "preparations.resolve_source_path",
        ):
            self.stack.enter_context(
                patch("app.services." + target, return_value=self.path)
            )
        self.blocks = self.stack.enter_context(
            patch(
                "app.services.preparations.save_document_blocks",
                side_effect=self.save_blocks,
            )
        )
        self.stack.enter_context(
            patch("app.services.notice_collection.shared_ocr_service")
        )

    def save_blocks(self, *args, **kwargs):
        self.version.full_text = "extracted text"

    def finish_pages(self, db, identifier):
        self.assertEqual(identifier, self.version.id)
        self.version.artifacts = {
            **self.version.artifacts,
            "page_summary_embedding": {
                "status": "completed",
                "pipeline_signature": "recipe-hash",
                "reused_pages": 9,
                "computed_pages": 1,
            },
        }
        return {"status": "completed", "pages": 10}

    def finish_summary(self, db, identifier):
        self.version.artifacts = {
            **self.version.artifacts,
            "summary_embedding": {"status": "completed", "summary": "summary"},
        }
        return {"status": "completed"}

    def test_notice_calls_each_embedding_stage_once_and_preserves_recipe(self):
        # If collection accidentally uses the user embedding path, fail immediately.
        with patch(
            "app.services.preparations.ensure_version_page_embeddings",
            side_effect=AssertionError("user page path must not run"),
        ), patch(
            "app.services.preparations.process_summary_embedding",
            side_effect=AssertionError("user summary path must not run"),
        ), patch(
            "app.services.document_processing.ensure_version_page_embeddings",
            side_effect=self.finish_pages,
        ) as pages, patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=False,
        ), patch(
            "app.services.document_processing.process_summary_embedding",
            side_effect=self.finish_summary,
        ) as summary:
            self.assertTrue(extract_notice_document(self.db, self.document))
        pages.assert_called_once_with(self.db, self.version.id)
        summary.assert_called_once_with(self.db, self.version.id)
        marker = self.version.artifacts["page_summary_embedding"]
        self.assertEqual(marker["pipeline_signature"], "recipe-hash")
        self.assertEqual(marker["reused_pages"], 9)
        self.assertEqual(
            self.version.artifacts["summary_embedding"]["status"], "completed"
        )
        self.assertEqual(self.db.commit.call_count, 3)  # OCR, pages, whole document

    def test_user_entry_point_still_runs_ocr_pages_and_summary_by_default(self):
        with patch(
            "app.services.preparations.ensure_version_page_embeddings",
            side_effect=self.finish_pages,
        ) as pages, patch(
            "app.services.preparations.process_summary_embedding",
            side_effect=self.finish_summary,
        ) as summary:
            self.assertTrue(
                process_uploaded_version(self.db, self.version.id, self.path)
            )
        self.blocks.assert_called_once()
        pages.assert_called_once_with(self.db, self.version.id)
        summary.assert_called_once_with(self.db, self.version.id)
        self.assertEqual(self.version.extraction_status, "completed")

    def test_page_failure_commits_extraction_and_retry_does_not_repeat_it(self):
        with patch(
            "app.services.document_processing.ensure_version_page_embeddings",
            side_effect=RuntimeError("page offline"),
        ), patch(
            "app.services.document_processing.process_summary_embedding"
        ) as summary:
            with self.assertRaisesRegex(RuntimeError, "page offline"):
                extract_notice_document(self.db, self.document)
            summary.assert_not_called()
        self.assertEqual(self.version.extraction_status, "completed")
        self.assertEqual(self.version.artifacts["ocr_processing"], "completed")
        with patch(
            "app.services.document_processing.ensure_version_page_embeddings",
            side_effect=self.finish_pages,
        ), patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=False,
        ), patch(
            "app.services.document_processing.process_summary_embedding",
            side_effect=self.finish_summary,
        ):
            extract_notice_document(self.db, self.document)
        self.blocks.assert_called_once()

    def test_atomic_update_does_not_commit_or_publish_new_version(self):
        self.version.is_current = False
        with patch(
            "app.services.document_processing.ensure_version_page_embeddings",
            side_effect=self.finish_pages,
        ), patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=False,
        ), patch(
            "app.services.document_processing.process_summary_embedding",
            side_effect=RuntimeError("whole offline"),
        ):
            with self.assertRaisesRegex(RuntimeError, "whole offline"):
                extract_notice_document(
                    self.db, self.document, atomic=True, version=self.version
                )
        self.db.commit.assert_not_called()
        self.db.rollback.assert_not_called()  # caller owns the rollback
        self.assertFalse(self.version.is_current)

    def test_completed_whole_vector_still_checks_pages_and_never_resets_summary(self):
        self.version.artifacts = {
            "summary_embedding": {"status": "completed", "summary": "keep"}
        }
        with patch(
            "app.services.document_processing.ensure_version_page_embeddings",
            return_value={"status": "skipped", "reason": "already_completed"},
        ), patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=True,
        ), patch(
            "app.services.document_processing.process_summary_embedding"
        ) as summary:
            ensure_document_embeddings(self.db, self.version)
        summary.assert_not_called()
        self.assertEqual(self.version.artifacts["summary_embedding"]["summary"], "keep")
