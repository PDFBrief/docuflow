import tempfile
import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.services.paddle_ocr_service import (
    OCRResult,
    PaddleOCRService,
    build_ordered_document_text,
    export_ordered_document_text,
    ocr_image_file,
)
from app.services.text_extractor import ImageBlock, TableBlock, TextBlock


class PaddleOCRServiceTests(unittest.TestCase):
    def test_vultr_explicitly_selects_gpu(self):
        with patch.dict(os.environ, {"MODEL_RUNTIME": "vultr-gpu"}), patch(
            "app.services.paddle_ocr_service.PaddleOCR"
        ) as factory:
            PaddleOCRService(language="korean")._create_engine()
        factory.assert_called_once_with(lang="korean", device="gpu:0")

    def test_local_preserves_explicit_gpu_selection(self):
        with patch.dict(os.environ, {"MODEL_RUNTIME": ""}), patch(
            "app.services.paddle_ocr_service.PaddleOCR"
        ) as factory:
            PaddleOCRService(use_gpu=True)._create_engine()
        factory.assert_called_once_with(lang="korean", use_gpu=True)

    def test_vultr_does_not_retry_without_gpu_on_device_error(self):
        with patch.dict(os.environ, {"MODEL_RUNTIME": "vultr-gpu"}), patch(
            "app.services.paddle_ocr_service.PaddleOCR",
            side_effect=TypeError("device unavailable"),
        ) as factory:
            with self.assertRaises(TypeError):
                PaddleOCRService()._create_engine()
        self.assertEqual(factory.call_count, 1)

    def test_ocr_file_parses_paddleocr_text(self):
        mock_engine = MagicMock()
        mock_engine.ocr.return_value = [
            [
                [("도입부", 0.99), ("텍스트", 0.98)],
                [("다음 줄", 0.97)],
            ]
        ]

        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "sample.png"
            image_path.write_bytes(b"test")

            with patch(
                "app.services.paddle_ocr_service.PaddleOCR", return_value=mock_engine
            ) as paddle_ocr:
                result = ocr_image_file(image_path, language="korean")

        self.assertNotIn("show_log", paddle_ocr.call_args.kwargs)
        self.assertEqual(mock_engine.ocr.call_args.args[0], str(image_path))

        self.assertEqual(result.image_path, image_path)
        self.assertEqual(result.text, "도입부 텍스트 다음 줄")
        self.assertAlmostEqual(result.confidence, 0.98, places=2)

    def test_service_can_ocr_multiple_files(self):
        mock_engine = MagicMock()
        mock_engine.ocr.return_value = [[[("한글", 0.95)]]]

        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "first.png"
            second = Path(directory) / "second.png"
            first.write_bytes(b"a")
            second.write_bytes(b"b")

            with patch(
                "app.services.paddle_ocr_service.PaddleOCR", return_value=mock_engine
            ):
                results = PaddleOCRService(language="ko").ocr_files([first, second])

        self.assertEqual([result.text for result in results], ["한글", "한글"])
        self.assertEqual(mock_engine.ocr.call_count, 2)

    def test_build_ordered_document_text_labels_block_types(self):
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "ocr.png"
            image_path.write_bytes(b"image")

            blocks = [
                TextBlock(
                    section_index=0,
                    paragraph_index=0,
                    paragraph_path="section/0/paragraph/0",
                    order=0,
                    text="일반 문장",
                ),
                TableBlock(
                    order=1,
                    table_index=0,
                    rows=(("A1", "B1"), ("A2", "B2")),
                    section_index=0,
                    paragraph_index=1,
                    paragraph_path="section/0/paragraph/1",
                ),
                ImageBlock(
                    section_index=None,
                    paragraph_index=None,
                    paragraph_path=None,
                    order=2,
                    image_index=0,
                    image_id="img-1",
                    asset_path="ocr.png",
                    image_path=image_path,
                    mime_type="image/png",
                ),
            ]
            service = MagicMock()
            service.ocr_file.return_value = OCRResult(
                image_path=image_path,
                text="이미지 OCR 텍스트",
                confidence=0.93,
                language="ko",
            )

            rendered = build_ordered_document_text(blocks, ocr_service=service)
            self.assertIn("[TEXT] block_order=0", rendered)
            self.assertIn("일반 문장", rendered)
            self.assertIn("[TABLE] block_order=1", rendered)
            self.assertIn("A1 | B1", rendered)
            self.assertIn("[IMAGE_OCR] block_order=2", rendered)
            self.assertIn("이미지 OCR 텍스트", rendered)

            output_path = Path(directory) / "ordered_export.txt"
            exported = export_ordered_document_text(
                blocks, output_path, ocr_service=service
            )
            self.assertEqual(exported, output_path.read_text(encoding="utf-8"))
            self.assertIn(
                "[IMAGE_OCR] block_order=2", output_path.read_text(encoding="utf-8")
            )
