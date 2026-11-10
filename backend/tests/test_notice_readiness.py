import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from app.services.notice_store import completed_notice_ids
from app.services.notice_collection import (
    process_notice_attachment,
    log_collection_report,
)


def attachment(identifier, parent=None, name="file.pdf"):
    doc = NS(
        id=identifier,
        announcement_id="N",
        parent_document_id=parent,
        source_url="https://www.bizinfo.go.kr/" + identifier,
        name=name,
        download_status="completed",
        download_error=None,
    )
    version = NS(
        id=identifier,
        extraction_status="completed",
        storage_key=identifier,
        artifacts={
            "ocr_processing": "completed",
            "summary_embedding": {"status": "completed"},
        },
    )
    from app.services.document_paragraph_embedding import settings

    _, _, model, signature = settings()
    version.artifacts["paragraph_embedding"] = {
        "status": "completed",
        "model": model,
        "chunking_signature": signature,
        "paragraphs": 1,
        "model_id": "test",
    }
    return doc, version


class ReadinessTests(unittest.TestCase):
    def ready(self, rows, embedded=None, exists=lambda key: True):
        roots = [d for d, _ in rows if d.parent_document_id is None]
        raw = {
            "pblancId": "N",
            "pblancNm": "Test",
            "fileNm": "@".join(d.name for d in roots),
            "flpthNm": "@".join(d.source_url for d in roots),
        }
        return completed_notice_ids(
            [NS(id="N", raw_payload=raw)],
            rows,
            embedded if embedded is not None else {v.id for _, v in rows},
            file_exists=exists,
        )

    def test_all_files_must_have_ocr_and_real_vectors(self):
        rows = [attachment("a"), attachment("b")]
        self.assertEqual(self.ready(rows), {"N"})
        self.assertEqual(self.ready(rows, {"a"}), set())
        rows[1][1].artifacts.pop("ocr_processing")
        self.assertEqual(self.ready(rows), set())

    def test_download_failure_or_missing_disk_file_hides_notice(self):
        rows = [attachment("a")]
        self.assertEqual(self.ready(rows, exists=lambda key: False), set())
        rows[0][0].download_error = "failed"
        self.assertEqual(self.ready(rows), set())

    def test_missing_or_failed_paragraphs_hide_notice(self):
        rows = [attachment("a")]
        rows[0][1].artifacts.pop("paragraph_embedding")
        self.assertEqual(self.ready(rows), set())
        rows[0][1].artifacts["paragraph_embedding"] = {"status": "failed"}
        self.assertEqual(self.ready(rows), set())

    def test_zip_requires_every_descendant_and_archive_completion(self):
        root = attachment("zip", name="files.zip")
        rows = [root, attachment("a", parent="zip"), attachment("b", parent="zip")]
        self.assertEqual(self.ready(rows), set())
        root[1].artifacts["archive_processing"] = "completed"
        self.assertEqual(self.ready(rows, {"a", "b"}), {"N"})
        self.assertEqual(self.ready(rows, {"a"}), set())
        self.assertEqual(self.ready([root]), set())

    def test_declared_but_unstored_attachment_hides_notice(self):
        raw = {
            "pblancId": "N",
            "fileNm": "missing.pdf",
            "flpthNm": "https://www.bizinfo.go.kr/missing",
        }
        self.assertEqual(
            completed_notice_ids([NS(id="N", raw_payload=raw)], [], set()), set()
        )


class ProcessingReportTests(unittest.TestCase):
    def run_file(self, download_error=None, extraction_error=None):
        db = Mock()
        db.begin_nested.side_effect = lambda: nullcontext()
        doc = attachment("a")[0]
        state = NS(downloaded_count=0, failed_count=0)
        with patch(
            "app.services.notice_collection.current_notice_version", return_value=None
        ), patch(
            "app.services.notice_collection.download_original",
            side_effect=download_error,
            return_value={},
        ), patch(
            "app.services.notice_collection.persist_download"
        ), patch(
            "app.services.notice_collection.extract_notice_document",
            side_effect=extraction_error,
            return_value=True,
        ) as extract:
            result = process_notice_attachment(db, Mock(), doc, state, Mock())
        return result, state, doc, extract

    def test_ocr_failure_counts_notice_failure_not_download_failure(self):
        result, state, doc, _ = self.run_file(
            extraction_error=RuntimeError("OCR failed")
        )
        self.assertTrue(result.startswith("ocr_embedding:"))
        self.assertEqual((state.downloaded_count, state.failed_count), (1, 0))
        self.assertTrue(doc.download_error)

    def test_download_failure_skips_ocr_and_counts_failed_file(self):
        result, state, _, extract = self.run_file(download_error=OSError("disk full"))
        self.assertTrue(result.startswith("download:"))
        self.assertEqual((state.downloaded_count, state.failed_count), (0, 1))
        extract.assert_not_called()

    def test_summary_counts_distinct_failed_notices_and_logs_no_success_notice(self):
        with patch("app.services.notice_collection.log") as log:
            log_collection_report(10, 18, 2, {"N": ["file=a download", "file=b OCR"]})
            self.assertEqual(log.error.call_count, 1)
            self.assertEqual(log.warning.call_args.args[1:], (10, 18, 1, 2))

    def test_ocr_exception_is_not_silently_treated_as_completed(self):
        from app.services.preparations import save_document_blocks
        from app.services.text_extractor import ImageBlock

        db = Mock()
        db.scalars.return_value.all.return_value = []
        db.get.return_value = NS(artifacts={})
        service = Mock()
        service.ocr_file.side_effect = RuntimeError("OCR unavailable")
        image = ImageBlock(
            None, None, None, 0, 0, "image", "image.png", Path("image.png"), "image/png"
        )
        from io import BytesIO

        with patch("pathlib.Path.open", return_value=BytesIO(b"image")), patch(
            "app.services.preparations.extract_document_content", return_value=[image]
        ):
            with self.assertRaisesRegex(RuntimeError, "OCR"):
                save_document_blocks(
                    db,
                    "version",
                    Path("file.pdf"),
                    strict_ocr=True,
                    ocr_service=service,
                )
        service.ocr_file.assert_called_once()
