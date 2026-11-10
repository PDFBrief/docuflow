import unittest
from types import SimpleNamespace as NS

from app.services.notice_file_identity import attachment_identity
from app.services.notice_store import completed_notice_ids


class AttachmentIdentityTests(unittest.TestCase):
    base = "https://www.bizinfo.go.kr/cmm/fms/getImageFile.do"

    def test_rotating_token_and_query_order_keep_identity(self):
        self.assertEqual(
            attachment_identity(
                self.base + "?atchFileId=FILE_1&fileSn=0&downloadToken=old"
            ),
            attachment_identity(
                self.base + "?downloadToken=new&fileSn=0&atchFileId=FILE_1"
            ),
        )

    def test_other_files_and_zip_entries_remain_distinct(self):
        first = self.base + "?atchFileId=FILE_1&fileSn=0"
        for other in (
            first.replace("fileSn=0", "fileSn=1"),
            first.replace("FILE_1", "FILE_2"),
            first + "#a.pdf",
        ):
            self.assertNotEqual(attachment_identity(first), attachment_identity(other))
        self.assertNotEqual(
            attachment_identity(first + "#a.pdf"), attachment_identity(first + "#b.pdf")
        )

    def test_unknown_sources_and_incomplete_ids_keep_full_url(self):
        for first in (
            "https://example.com/file?atchFileId=1&fileSn=0&downloadToken=old",
            self.base + "?atchFileId=1&downloadToken=old",
        ):
            self.assertNotEqual(
                attachment_identity(first),
                attachment_identity(first.replace("old", "new")),
            )

    def test_readiness_uses_stable_file_identity(self):
        url = self.base + "?atchFileId=FILE_1&fileSn=0&downloadToken="
        doc = NS(
            id="D",
            announcement_id="N",
            parent_document_id=None,
            name="file.pdf",
            source_url=url + "old",
            download_status="completed",
            download_error=None,
        )
        version = NS(
            id="V",
            extraction_status="completed",
            storage_key="file.pdf",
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
        raw = {"pblancId": "N", "fileNm": "file.pdf", "flpthNm": url + "new"}

        def ready():
            return completed_notice_ids(
                [NS(id="N", raw_payload=raw)],
                [(doc, version)],
                {"V"},
                file_exists=lambda key: True,
            )

        self.assertEqual(ready(), {"N"})
        raw["flpthNm"] = (url + "new").replace("fileSn=0", "fileSn=1")
        self.assertEqual(ready(), set())
