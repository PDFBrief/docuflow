import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from app.services.notice_collection import (
    extract_notice_document,
    process_notice_attachment,
)


class ResumeTests(unittest.TestCase):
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
        self.db = Mock()
        self.db.begin_nested.side_effect = lambda: nullcontext()
        self.doc = NS(
            id="file",
            announcement_id="notice",
            name="file.pdf",
            source_url="https://www.bizinfo.go.kr/a",
            download_status="completed",
            download_error=None,
        )
        self.version = NS(
            id="version",
            sha256="same-hash",
            storage_key="saved.pdf",
            extraction_status="completed",
            artifacts={"ocr_processing": "completed"},
        )
        self.state = NS(downloaded_count=0, failed_count=0)
        self.db.scalars.return_value.all.return_value = []
        page_patch = patch(
            "app.services.document_processing.ensure_version_page_embeddings",
            return_value={"status": "skipped", "reason": "already_completed"},
        )
        self.page_embed = page_patch.start()
        self.addCleanup(page_patch.stop)

    def test_saved_original_is_checked_but_identical_content_is_reused(self):
        with patch(
            "app.services.notice_collection.current_notice_version",
            return_value=self.version,
        ), patch(
            "app.services.notice_collection.stored_original_exists", return_value=True
        ), patch(
            "app.services.notice_collection.download_original",
            return_value={"sha256": "same-hash"},
        ) as download, patch(
            "app.services.notice_collection.extract_notice_document", return_value=True
        ):
            self.assertIsNone(
                process_notice_attachment(self.db, Mock(), self.doc, self.state, Mock())
            )
        download.assert_called_once()
        self.assertEqual(self.state.downloaded_count, 0)

    def run_extraction(self, embedded):
        self.db.scalar.return_value = self.version
        path = Mock(spec=Path)
        path.is_file.return_value = True
        with patch(
            "app.services.notice_collection.storage_path", return_value=path
        ), patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=embedded,
        ), patch(
            "app.services.notice_collection.shared_ocr_service"
        ) as ocr_service, patch(
            "app.services.notice_collection.process_uploaded_version"
        ) as ocr, patch(
            "app.services.document_processing.process_summary_embedding",
            return_value={"status": "completed"},
        ) as embed:
            extract_notice_document(self.db, self.doc)
        return ocr, embed, ocr_service

    def test_completed_file_skips_ocr_model_and_embedding(self):
        ocr, embed, model = self.run_extraction(True)
        ocr.assert_not_called()
        embed.assert_not_called()
        model.assert_not_called()

    def test_embedding_failure_resumes_embedding_without_ocr(self):
        ocr, embed, model = self.run_extraction(False)
        ocr.assert_not_called()
        model.assert_not_called()
        embed.assert_called_once_with(self.db, self.version.id)

    def test_existing_document_vector_still_checks_page_vectors(self):
        self.run_extraction(True)
        self.page_embed.assert_called_once_with(self.db, self.version.id)

    def test_page_vectors_are_committed_before_document_vector(self):
        self.page_embed.return_value = {"status": "completed", "pages": 2}
        self.run_extraction(False)
        self.assertEqual(self.db.commit.call_count, 2)

    def test_page_failure_is_recorded_without_losing_completed_ocr(self):
        self.page_embed.side_effect = RuntimeError("page embedding offline")
        self.db.scalar.return_value = self.version
        with patch("app.services.notice_collection.storage_path") as path, patch(
            "app.services.notice_collection.process_uploaded_version"
        ) as ocr, patch(
            "app.services.document_processing.process_summary_embedding"
        ) as document_embed, self.assertLogs(
            "app.services.document_processing", level="ERROR"
        ):
            path.return_value.is_file.return_value = True
            with self.assertRaisesRegex(RuntimeError, "page embedding offline"):
                extract_notice_document(self.db, self.doc)
        ocr.assert_not_called()
        document_embed.assert_not_called()
        self.assertEqual(self.version.artifacts["ocr_processing"], "completed")
        marker = self.version.artifacts["page_summary_embedding"]
        self.assertEqual(marker["status"], "failed")
        self.assertIn("page embedding offline", marker["error"])
        self.db.rollback.assert_called_once()
        self.db.commit.assert_called_once()

    def test_successful_ocr_is_committed_before_page_failure(self):
        self.version.extraction_status = "pending"
        self.version.artifacts = {}
        self.page_embed.side_effect = RuntimeError("page failure")
        self.db.scalar.return_value = self.version

        def finish_ocr(*args, **kwargs):
            self.version.extraction_status = "completed"
            self.version.artifacts = {"ocr_processing": "completed"}

        with patch("app.services.notice_collection.storage_path") as path, patch(
            "app.services.notice_collection.process_uploaded_version",
            side_effect=finish_ocr,
        ), self.assertLogs("app.services.document_processing", level="ERROR"):
            path.return_value.is_file.return_value = True
            with self.assertRaisesRegex(RuntimeError, "page failure"):
                extract_notice_document(self.db, self.doc)
        self.assertEqual(self.version.extraction_status, "completed")
        self.assertEqual(self.version.artifacts["ocr_processing"], "completed")
        self.assertEqual(self.db.commit.call_count, 2)

    def test_completed_zip_backfills_all_embeddings_without_unpacking(self):
        self.doc.name = "files.zip"
        self.version.artifacts["archive_processing"] = "completed"
        self.db.scalars.return_value.all.return_value = [NS(name="inside.pdf")]
        with patch(
            "app.services.notice_collection.notice_document_completed",
            return_value=True,
        ), patch(
            "app.services.notice_collection.current_notice_version",
            return_value=self.version,
        ), patch(
            "app.services.notice_collection.extract_zip_children"
        ) as unpack, patch(
            "app.services.notice_collection.ensure_document_embeddings"
        ) as embeddings:
            extract_notice_document(self.db, self.doc)
        unpack.assert_not_called()
        embeddings.assert_called_once_with(self.db, self.version, atomic=False)

    def test_successful_ocr_is_committed_before_embedding_failure(self):
        self.version.extraction_status = "pending"
        self.version.artifacts = {}
        self.db.scalar.return_value = self.version

        def finish_extraction(*args, **kwargs):
            self.assertFalse(kwargs["include_embeddings"])
            self.version.extraction_status = "completed"
            self.version.artifacts = {
                "ocr_processing": "completed",
                "summary_embedding": {"status": "pending"},
            }

        with patch("app.services.notice_collection.storage_path") as path, patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=False,
        ), patch(
            "app.services.notice_collection.process_uploaded_version",
            side_effect=finish_extraction,
        ), patch(
            "app.services.document_processing.process_summary_embedding",
            side_effect=RuntimeError("offline"),
        ):
            path.return_value.is_file.return_value = True
            with self.assertRaises(RuntimeError):
                extract_notice_document(self.db, self.doc)
        self.assertEqual(self.db.commit.call_count, 1)
        self.assertEqual(
            self.version.artifacts["summary_embedding"]["status"], "pending"
        )

    def test_completed_zip_is_not_unpacked_again(self):
        self.doc.name = "files.zip"
        self.version.artifacts["archive_processing"] = "completed"
        with patch(
            "app.services.notice_collection.notice_document_completed",
            return_value=True,
        ), patch(
            "app.services.notice_collection.current_notice_version",
            return_value=self.version,
        ), patch(
            "app.services.notice_collection.extract_zip_children"
        ) as unpack:
            self.assertTrue(extract_notice_document(self.db, self.doc))
        unpack.assert_not_called()

    def test_completion_requires_real_vector_not_just_marker(self):
        from app.services.notice_collection import summary_embedding_completed
        from app.services.document_summary_embedding import MODEL_ID

        self.version.artifacts["summary_embedding"] = {
            "status": "completed",
            "model_id": MODEL_ID,
        }
        self.db.scalar.return_value = None
        self.assertFalse(summary_embedding_completed(self.db, self.version))
        self.db.scalar.return_value = "embedding-id"
        self.assertTrue(summary_embedding_completed(self.db, self.version))
