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
        self.db = Mock()
        self.db.begin_nested.side_effect = lambda: nullcontext()
        self.doc = NS(
            id="file",
            name="file.pdf",
            source_url="https://www.bizinfo.go.kr/a",
            download_status="completed",
            download_error=None,
        )
        self.version = NS(
            id="version",
            storage_key="saved.pdf",
            extraction_status="completed",
            artifacts={"ocr_processing": "completed"},
        )
        self.state = NS(downloaded_count=0, failed_count=0)

    def test_saved_original_is_not_downloaded_again(self):
        with patch(
            "app.services.notice_collection.current_notice_version",
            return_value=self.version,
        ), patch(
            "app.services.notice_collection.stored_original_exists", return_value=True
        ), patch(
            "app.services.notice_collection.download_original"
        ) as download, patch(
            "app.services.notice_collection.extract_notice_document", return_value=True
        ):
            self.assertIsNone(
                process_notice_attachment(self.db, Mock(), self.doc, self.state, Mock())
            )
        download.assert_not_called()
        self.assertEqual(self.state.downloaded_count, 0)

    def run_extraction(self, embedded):
        self.db.scalar.return_value = self.version
        path = Mock(spec=Path)
        path.is_file.return_value = True
        with patch(
            "app.services.notice_collection.storage_path", return_value=path
        ), patch(
            "app.services.notice_collection.summary_embedding_completed",
            return_value=embedded,
        ), patch(
            "app.services.notice_collection.PaddleOCRService"
        ) as ocr_service, patch(
            "app.services.notice_collection.process_uploaded_version"
        ) as ocr, patch(
            "app.services.notice_collection.process_summary_embedding",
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

    def test_successful_ocr_is_committed_before_embedding_failure(self):
        self.version.extraction_status = "pending"
        self.version.artifacts = {}
        self.db.scalar.return_value = self.version
        with patch("app.services.notice_collection.storage_path") as path, patch(
            "app.services.notice_collection.summary_embedding_completed",
            return_value=False,
        ), patch("app.services.notice_collection.process_uploaded_version"), patch(
            "app.services.notice_collection.process_summary_embedding",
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
        with patch(
            "app.services.notice_collection.notice_document_completed",
            return_value=True,
        ), patch("app.services.notice_collection.extract_zip_children") as unpack:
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
