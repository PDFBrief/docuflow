"""Regression checks for the bool-vector validation gap, without a model or DB.

Run from backend:
    .venv/Scripts/python.exe -m unittest tests.test_embedding_validation_repro -v

The formerly accepted bool vector must now fail before any database writes.
"""

from contextlib import contextmanager
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx

from app.services.summary_embedding import embed_summary
from app.services.document_page_embedding import _validate_embedding
from app.services.document_summary_embedding import process_version


@contextmanager
def fake_ollama(vector, *, model="test-embedding"):
    """Use real HTTP/JSON parsing with an in-memory transport, never a socket."""
    real_client = httpx.Client
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            content=json.dumps(
                {
                    "model": model,
                    "embeddings": [vector],
                }
            ),
            headers={"content-type": "application/json"},
        )

    with patch.dict(
        os.environ,
        {
            "OLLAMA_BASE_URL": "http://ollama.test",
            "SUMMARY_EMBEDDING_MODEL": "test-embedding",
            "SUMMARY_EMBEDDING_GPU_LAYERS": "0",
            "LLM_TIMEOUT_SECONDS": "1",
        },
    ), patch("app.services.summary_embedding.load_dotenv"), patch(
        "app.services.summary_embedding.httpx.Client",
        side_effect=lambda **kwargs: real_client(
            **kwargs, transport=httpx.MockTransport(respond)
        ),
    ):
        yield requests


class EmbeddingValidationReproTests(unittest.TestCase):
    def test_valid_float_vector_passes_both_validators(self):
        with fake_ollama([0.1, 0.2, 0.3]) as requests:
            result = embed_summary("test summary")
        self.assertEqual(result["dimensions"], 3)
        self.assertEqual(result["embedding"], [0.1, 0.2, 0.3])
        _validate_embedding(result)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path, "/api/embed")
        self.assertEqual(json.loads(requests[0].content)["input"], "test summary")

    def test_bool_vector_is_rejected_by_both_validators(self):
        for boolean in (True, False):
            with self.subTest(boolean=boolean), fake_ollama([boolean, 0.2, 0.3]):
                with self.assertRaisesRegex(RuntimeError, "Invalid embedding vector"):
                    embed_summary("test summary")
                with self.assertRaisesRegex(
                    ValueError, "invalid dimensions or vector values"
                ):
                    _validate_embedding(
                        dict(
                            model="test-embedding",
                            dimensions=3,
                            embedding=[boolean, 0.2, 0.3],
                        )
                    )

    def test_document_path_rejects_bool_before_any_database_write(self):
        db = Mock()
        db.scalars.return_value.all.return_value = [
            SimpleNamespace(content="document original text")
        ]
        llm = Mock()
        llm.summarize.return_value = "test summary"

        with fake_ollama([True, 0.2, 0.3]), patch(
            "app.services.document_summary_embedding.get_llm", return_value=llm
        ):
            with self.assertRaisesRegex(RuntimeError, "Invalid embedding vector"):
                process_version(db, uuid4())

        llm.summarize.assert_called_once_with("document original text")
        llm.unload.assert_not_called()
        db.execute.assert_not_called()
        db.commit.assert_not_called()

    def test_invalid_vector_shapes_values_and_dimensions_are_rejected(self):
        for vector in (
            None,
            True,
            1,
            "abc",
            {"x": 0.1},
            [],
            [None],
            ["0.1"],
            [float("nan")],
            [float("inf")],
            [float("-inf")],
            [0.1] * 16001,
        ):
            with self.subTest(
                kind=type(vector).__name__,
                length=len(vector) if isinstance(vector, list) else None,
            ):
                with fake_ollama(vector), self.assertRaisesRegex(
                    RuntimeError, "Invalid embedding vector"
                ):
                    embed_summary("test summary")

    def test_invalid_model_names_are_rejected(self):
        for model in (None, "", "  ", 123, "x" * 129):
            with self.subTest(model=model), fake_ollama([0.1, 0.2, 0.3], model=model):
                with self.assertRaisesRegex(RuntimeError, "Invalid embedding vector"):
                    embed_summary("test summary")


if __name__ == "__main__":
    unittest.main(verbosity=2)
