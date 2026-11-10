import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from app.services import preparations


class ProcessingErrorDiagnosticsTests(unittest.TestCase):
    def run_failure(self, error, *, inactive=False):
        version_id = uuid4()
        version = SimpleNamespace(id=version_id, artifacts={})
        db = MagicMock()
        db.get.return_value = version
        db.is_active = not inactive
        with patch.object(
            preparations, "resolve_source_path", return_value=Path("input.pdf")
        ), patch.object(
            preparations,
            "save_document_blocks",
            side_effect=error if inactive else None,
        ), patch.object(
            preparations, "ensure_version_page_embeddings", side_effect=error
        ), self.assertLogs(
            preparations.log, level="ERROR"
        ) as captured:
            with self.assertRaises(type(error)) as raised:
                preparations.process_uploaded_version(db, version_id, Path("input.pdf"))
        self.assertIs(raised.exception, error)
        self.assertIn(str(error), "\n".join(captured.output))
        self.assertIn(str(version_id), "\n".join(captured.output))
        return db

    def test_failed_database_session_does_not_flush_again(self):
        db = self.run_failure(RuntimeError("original database error"), inactive=True)
        self.assertEqual(db.flush.call_count, 1)

    def test_embedding_validation_error_is_not_swallowed_as_invalid_id(self):
        self.run_failure(ValueError("invalid embedding dimensions"))


class OllamaErrorDiagnosticsTests(unittest.TestCase):
    def test_generate_http_error_logs_server_response(self):
        import httpx
        from app.services.llm.loader import Ollama

        response = httpx.Response(
            500,
            json={"error": "model runner failed"},
            request=httpx.Request("POST", "http://ollama/api/generate"),
        )
        with patch("app.services.llm.loader.httpx.Client") as client, self.assertLogs(
            "app.services.llm.loader", level="ERROR"
        ) as captured:
            client.return_value.__enter__.return_value.post.return_value = response
            with self.assertRaises(httpx.HTTPStatusError):
                Ollama("test-model", "http://ollama", 2048, 0, "10m", 10)._post({})
        self.assertIn("model runner failed", "\n".join(captured.output))
        self.assertIn("test-model", "\n".join(captured.output))


# 오류 확인용 코드 검증: 단계별 원인/식별자 보존과 병렬 문맥 격리를 확인한다.
class StageDiagnosticsTests(unittest.TestCase):
    def test_each_stage_preserves_original_exception_and_context(self):
        import httpx
        from app.services.processing_diagnostics import diagnostic_stage

        failures = [
            ("download", httpx.ReadTimeout("download timed out")),
            ("document_parse", ValueError("not a zip file")),
            ("image_ocr", RuntimeError("predictor failed")),
            ("page_summary", httpx.ConnectError("ollama unavailable")),
            ("page_embedding", ValueError("invalid vector")),
            ("page_vector_store", RuntimeError("database constraint failed")),
            ("database_commit", RuntimeError("connection lost on commit")),
        ]
        for stage, error in failures:
            with self.subTest(stage=stage), self.assertLogs(
                "app.services.processing_diagnostics", level="ERROR"
            ) as logs:
                with self.assertRaises(type(error)) as caught:
                    with diagnostic_stage(
                        "attachment", document_id="file-1", announcement_id="notice-1"
                    ):
                        with diagnostic_stage(stage, version_id="version-1", page=3):
                            raise error
                self.assertIs(caught.exception, error)
                entry = logs.output[0]
                for expected in (
                    stage,
                    "file-1",
                    "notice-1",
                    "version-1",
                    str(error),
                    "Traceback",
                    "elapsed_seconds",
                ):
                    self.assertIn(expected, entry)

    def test_nested_cause_is_in_traceback(self):
        from app.services.processing_diagnostics import diagnostic_stage

        with self.assertLogs(
            "app.services.processing_diagnostics", level="ERROR"
        ) as logs:
            with self.assertRaises(RuntimeError):
                with diagnostic_stage("image_ocr"):
                    try:
                        raise ValueError("original predictor error")
                    except ValueError as cause:
                        raise RuntimeError("OCR failed") from cause
        self.assertIn("original predictor error", "\n".join(logs.output))

    def test_context_resets_after_failure(self):
        from app.services.processing_diagnostics import diagnostic_stage

        with self.assertLogs(
            "app.services.processing_diagnostics", level="INFO"
        ) as logs:
            try:
                with diagnostic_stage("download", document_id="previous-file"):
                    raise ValueError("failed")
            except ValueError:
                pass
            with diagnostic_stage("download", document_id="next-file"):
                pass
        self.assertIn("next-file", logs.output[-1])
        self.assertNotIn("previous-file", logs.output[-1])

    def test_parallel_context_does_not_cross_files(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from app.services.processing_diagnostics import diagnostic_stage

        barrier = Barrier(2)

        def work(name):
            with diagnostic_stage("attachment", document_id=name):
                barrier.wait(timeout=5)
                with diagnostic_stage("page_embedding"):
                    pass

        with self.assertLogs(
            "app.services.processing_diagnostics", level="INFO"
        ) as logs:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(work, ["file-a", "file-b"]))
        for entry in logs.output:
            self.assertNotEqual("file-a" in entry, "file-b" in entry)
