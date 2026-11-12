import hashlib
import json
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from app.models import Chunk, DocumentBlock
from app.services.preparations import save_document_blocks
from app.services.text_extractor import ImageBlock, TableBlock, TextBlock


class DocumentNullCharacterTests(unittest.TestCase):
    def save_blocks(self, blocks, *, service=None, cached=()):
        db = MagicMock()
        version = SimpleNamespace(artifacts={})
        db.get.return_value = version
        db.scalars.return_value.all.return_value = list(cached)
        saved = []
        db.add.side_effect = saved.append

        def reject_nulls_before_flush():
            for row in saved:
                if isinstance(row, DocumentBlock):
                    values = [row.content, row.table_data, row.source_locator]
                elif isinstance(row, Chunk):
                    values = [row.content]
                else:
                    continue
                self.assertNotIn("\\u0000", json.dumps(values))

        db.flush.side_effect = reject_nulls_before_flush
        with patch(
            "app.services.preparations.extract_document_content", return_value=blocks
        ), patch(
            "app.services.preparations.reuse_source_version", return_value=None
        ), patch("pathlib.Path.open", side_effect=lambda *a, **kw: BytesIO(b"image")):
            rows = save_document_blocks(
                db, uuid4(), Path("input.pdf"), run_ocr=False, ocr_service=service
            )
        return rows, version, [row for row in saved if isinstance(row, Chunk)]

    def test_text_tables_metadata_and_derived_text_are_cleaned(self):
        blocks = [
            TextBlock(None, 0, "page/\x001", 0, " 한글\x00 English 米食\n다음\t줄 "),
            TableBlock(1, 0, (("상\x00품", None), ("\x00", "米食"))),
            TextBlock(None, 2, None, 2, "\x00"),
        ]
        rows, version, chunks = self.save_blocks(blocks)
        self.assertEqual(rows[0].content, "한글 English 米食\n다음\t줄")
        self.assertEqual(rows[0].source_locator["paragraph_path"], "page/1")
        self.assertEqual(rows[1].table_data, {"rows": [["상품", ""], ["", "米食"]]})
        self.assertEqual(rows[1].content, "상품 | \n | 米食")
        self.assertEqual(rows[2].content, "")
        self.assertEqual(len(chunks), 2)
        self.assertEqual(version.full_text, "\n\n".join(row.content.strip() for row in rows[:2]))
        self.assertEqual(version.extraction_status, "completed")

    def test_fresh_and_cached_ocr_are_cleaned(self):
        image = ImageBlock(None, None, None, 0, 0, "image", "image.png", Path("image.png"), "image/png")
        for use_cache in (False, True):
            with self.subTest(use_cache=use_cache):
                service = MagicMock()
                service.cache_signature.return_value = "test-ocr"
                service.ocr_file.return_value = SimpleNamespace(text=" OCR\x00 결과 ", confidence=0.9)
                cached = [SimpleNamespace(
                    extraction_method="ocr",
                    source_locator={"image_sha256": hashlib.sha256(b"image").hexdigest(), "ocr_signature": "test-ocr"},
                    content="OCR\x00 결과", confidence=0.9,
                )] if use_cache else []
                rows, version, chunks = self.save_blocks([image], service=service, cached=cached)
                self.assertEqual(rows[0].content, "OCR 결과")
                self.assertEqual(version.full_text, "OCR 결과")
                self.assertEqual(chunks[0].content, "OCR 결과")
                self.assertEqual(service.ocr_file.call_count, 0 if use_cache else 1)
