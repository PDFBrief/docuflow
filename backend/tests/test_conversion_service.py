"""Conversion API keeps client names without long internal renderer paths."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from conversion.app import main as service


class ConversionServiceTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(service.app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.paths = []

    def render(self, source, output):
        self.paths.append((source, output))
        self.assertEqual(source.read_bytes(), b"uploaded original bytes")
        # Reproduce hwp-cli's nested atomic-save filename from the error log.
        pdf = output / (source.stem + ".pdf")
        nested = output / ("." + pdf.name + ".hwp-output-22060-0-" + "a" * 32 + ".tmp") / pdf.name
        self.assertLess(len(str(nested)), 260)
        pdf.write_bytes(b"%PDF-1.7\nconverted fixture")
        return pdf

    def test_hashed_filenames_convert_and_keep_download_names(self):
        for suffix in (".hwpx", ".hwp", ".docx"):
            with self.subTest(suffix=suffix), \
                 patch.object(service, "_convert_hwp_to_pdf", side_effect=self.render), \
                 patch.object(service, "_convert_docx_to_pdf", side_effect=self.render):
                name = "a" * 64 + suffix
                response = self.client.post("/convert", files={"file": (name, b"uploaded original bytes")})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.content, b"%PDF-1.7\nconverted fixture")
                self.assertIn("a" * 64 + ".pdf", response.headers["content-disposition"])
                self.assertFalse(self.paths[-1][0].parent.exists())

    def test_long_unicode_filename_keeps_client_name(self):
        from urllib.parse import unquote
        with patch.object(service, "_convert_hwp_to_pdf", side_effect=self.render):
            name = "지원사업 신청서 " * 15 + ".hwpx"
            response = self.client.post("/convert", files={"file": (name, b"uploaded original bytes")})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(name.removesuffix(".hwpx") + ".pdf", unquote(response.headers["content-disposition"]))

    def test_same_filename_requests_use_separate_work_directories(self):
        with patch.object(service, "_convert_hwp_to_pdf", side_effect=self.render):
            for _ in range(2):
                self.assertEqual(self.client.post("/convert", files={"file": ("same.hwpx", b"uploaded original bytes")}).status_code, 200)
        self.assertNotEqual(self.paths[0][0].parent, self.paths[1][0].parent)

    def test_conversion_failure_still_fails_and_cleans_up(self):
        captured = []

        def fail(source, output):
            captured.append(source.parent)
            raise RuntimeError("converter failed")

        with patch.object(service, "_convert_hwp_to_pdf", side_effect=fail):
            response = self.client.post("/convert", files={"file": ("bad.hwpx", b"original")})
        self.assertEqual(response.status_code, 500)
        self.assertFalse(captured[0].exists())

    def test_rejected_uploads_do_not_run_converter(self):
        with patch.object(service, "_convert_hwp_to_pdf") as converter:
            self.assertEqual(self.client.post("/convert", files={"file": ("empty.hwpx", b"")}).status_code, 400)
            self.assertEqual(self.client.post("/convert", files={"file": ("unsupported.exe", b"file")}).status_code, 415)
        converter.assert_not_called()
