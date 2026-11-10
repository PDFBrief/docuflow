import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

spec = importlib.util.spec_from_file_location(
    "download_paddle_wheel",
    Path(__file__).parents[1] / "scripts/download_paddle_wheel.py",
)
downloader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(downloader)


def wheel_bytes():
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
        prefix = "paddlepaddle_gpu-3.3.1.dist-info/"
        archive.writestr(
            prefix + "METADATA", "Name: paddlepaddle-gpu\nVersion: 3.3.1\n"
        )
        archive.writestr(prefix + "WHEEL", "Wheel-Version: 1.0\n")
    return buffer.getvalue()


class Response(io.BytesIO):
    status = 200

    def __init__(self, data, length=None):
        super().__init__(data)
        self.headers = {
            "Content-Length": str(length if length is not None else len(data))
        }


class PaddleDownloadTests(unittest.TestCase):
    def test_complete_wheel_is_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wheel.part"
            with patch.object(
                downloader, "urlopen", return_value=Response(wheel_bytes())
            ):
                downloader.download_once(path)

    def test_truncated_transfer_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(
                downloader, "urlopen", return_value=Response(b"PK", length=100)
            ):
                with self.assertRaisesRegex(ValueError, "Incomplete download"):
                    downloader.download_once(Path(directory) / "wheel.part")

    def test_partial_http_response_is_rejected(self):
        response = Response(b"PK")
        response.status = 206
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(downloader, "urlopen", return_value=response):
                with self.assertRaisesRegex(ValueError, "partial file"):
                    downloader.download_once(Path(directory) / "wheel.part")

    def test_non_zip_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(
                downloader, "urlopen", return_value=Response(b"<html>Error</html>")
            ):
                with self.assertRaises(BadZipFile):
                    downloader.download_once(Path(directory) / "wheel.part")

    def test_failure_retries_and_verified_cache_is_reused(self):
        with tempfile.TemporaryDirectory() as directory:

            def download(path):
                if not getattr(download, "failed", False):
                    download.failed = True
                    path.write_bytes(b"truncated")
                    raise ValueError("Incomplete download")
                path.write_bytes(wheel_bytes())

            with patch.object(
                downloader, "download_once", side_effect=download
            ) as fetch, patch.object(downloader.time, "sleep"):
                target = downloader.prepare(Path(directory))
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(downloader.prepare(Path(directory)), target)
                self.assertEqual(fetch.call_count, 2)
                self.assertFalse(target.with_suffix(".whl.part").exists())
