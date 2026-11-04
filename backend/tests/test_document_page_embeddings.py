"""Unit checks plus opt-in PostgreSQL checks rolled back after each test."""

import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, inspect, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_engine
from app.models import DocumentBlock, DocumentVersion
from app.models.document_page_embeddings import document_page_embeddings as vectors
from app.services.document_page_embedding import (
    build_page_texts,
    ensure_version_page_embeddings,
    process_version_pages,
)


def block(index, page, content):
    return SimpleNamespace(block_index=index, page_number=page, content=content)


def embedding(summary):
    return {"model": "test-only-bge", "dimensions": 3, "embedding": [0.1, 0.2, 0.3]}


class PageEmbeddingTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.db.get.return_value = SimpleNamespace()
        self.db.scalars.return_value.all.return_value = [
            block(3, 2, "last"),
            block(2, 1, " second "),
            block(0, 1, "first"),
        ]
        self.llm = Mock(model="test-only-summary")
        self.llm.summarize.side_effect = lambda text: "summary: " + text
        self.factory = Mock(return_value=self.llm)

    def test_groups_by_page_and_orders_by_block_index(self):
        pages = build_page_texts(
            [
                block(7, 2, "B"),
                block(4, 1, "second"),
                block(0, 2, "A"),
                block(1, 1, " first "),
                block(5, None, "  "),
            ]
        )
        self.assertEqual(
            [(p.page_number, p.text, p.block_count) for p in pages],
            [
                (1, "first\n\nsecond", 2),
                (2, "A\n\nB", 2),
            ],
        )

    def test_nonempty_block_without_page_is_not_silently_dropped(self):
        self.db.scalars.return_value.all.return_value.append(block(9, None, "lost"))
        with self.assertRaisesRegex(ValueError, "page_number"):
            process_version_pages(self.db, uuid4(), llm_factory=self.factory)
        self.factory.assert_not_called()
        self.db.execute.assert_not_called()

    def test_nonexistent_version_does_not_invoke_llm(self):
        self.db.get.return_value = None
        with self.assertRaisesRegex(ValueError, "does not exist"):
            process_version_pages(self.db, uuid4(), llm_factory=self.factory)
        self.factory.assert_not_called()

    def test_page_less_document_skips_page_embedding(self):
        self.db.scalars.return_value.all.return_value = [block(0, None, "HWP text")]
        with patch(
            "app.services.document_page_embedding.process_version_pages"
        ) as process:
            result = ensure_version_page_embeddings(self.db, uuid4())
        self.assertEqual(result, {"status": "skipped", "reason": "no_page_numbers"})
        process.assert_not_called()

    def test_existing_matching_pages_skip_model_calls(self):
        import hashlib
        from app.services.document_page_diff import pipeline_signature

        pages = build_page_texts(self.db.scalars.return_value.all.return_value)
        self.db.execute.return_value.mappings.return_value.all.return_value = [
            {
                "page_number": page.page_number,
                "content_hash": hashlib.sha256(page.text.encode("utf-8")).hexdigest(),
                "summary_model": "test-summary",
                "embedding_model": "test-bge",
            }
            for page in pages
        ]
        with patch.dict(
            os.environ,
            {"LLM_MODEL_NAME": "test-summary", "SUMMARY_EMBEDDING_MODEL": "test-bge"},
        ), patch(
            "app.services.document_page_embedding.process_version_pages"
        ) as process:
            self.db.get.return_value.artifacts = {
                "page_summary_embedding": {"pipeline_signature": pipeline_signature()}
            }
            result = ensure_version_page_embeddings(self.db, uuid4())
        self.assertEqual(result["reason"], "already_completed")
        process.assert_not_called()

    def test_missing_page_vectors_invoke_new_pipeline(self):
        self.db.execute.return_value.mappings.return_value.all.return_value = []
        version_id = uuid4()
        with patch(
            "app.services.document_page_embedding.process_version_pages",
            return_value={"status": "completed"},
        ) as process:
            result = ensure_version_page_embeddings(self.db, version_id)
        process.assert_called_once_with(self.db, version_id, reuse_existing=True)
        self.assertEqual(result["status"], "completed")

    def test_changed_page_content_regenerates_vectors(self):
        self.db.execute.return_value.mappings.return_value.all.return_value = [
            {
                "page_number": 1,
                "content_hash": "old",
                "summary_model": "old",
                "embedding_model": "old",
            }
        ]
        with patch(
            "app.services.document_page_embedding.process_version_pages"
        ) as process:
            ensure_version_page_embeddings(self.db, uuid4())
        process.assert_called_once()

    def test_llm_failure_keeps_shared_model_and_writes_nothing(self):
        self.llm.summarize.side_effect = ["first summary", RuntimeError("LLM failed")]
        embed = Mock(side_effect=embedding)
        with self.assertRaisesRegex(RuntimeError, "LLM failed"):
            process_version_pages(
                self.db, uuid4(), llm_factory=self.factory, embed=embed
            )
        self.llm.unload.assert_not_called()
        embed.assert_not_called()
        self.db.execute.assert_not_called()

    def test_file_failure_does_not_unload_other_workers_model(self):
        self.llm.summarize.side_effect = RuntimeError("original failure")
        self.llm.unload.side_effect = RuntimeError("cleanup failure")
        with self.assertRaisesRegex(RuntimeError, "original failure"):
            process_version_pages(self.db, uuid4(), llm_factory=self.factory)
        self.llm.unload.assert_not_called()

    def test_embedding_receives_summaries_not_page_originals(self):
        embed = Mock(side_effect=[embedding(""), RuntimeError("BGE failed")])
        with self.assertRaisesRegex(RuntimeError, "BGE failed"):
            process_version_pages(
                self.db, uuid4(), llm_factory=self.factory, embed=embed
            )
        self.assertEqual(
            [call.args[0] for call in embed.call_args_list],
            [
                "summary: first\n\nsecond",
                "summary: last",
            ],
        )
        self.llm.unload.assert_not_called()
        self.db.execute.assert_not_called()

    def test_invalid_vector_never_reaches_database(self):
        for vector in ([float("nan")], [True], [], [float("inf")]):
            with self.subTest(vector=vector):
                embed = Mock(
                    return_value={"model": "test", "dimensions": 1, "embedding": vector}
                )
                with self.assertRaises(ValueError):
                    process_version_pages(
                        self.db, uuid4(), llm_factory=self.factory, embed=embed
                    )
                self.db.execute.assert_not_called()


@unittest.skipUnless(
    os.getenv("RUN_DB_TESTS") == "1", "Set RUN_DB_TESTS=1 for PostgreSQL checks"
)
class PageEmbeddingDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.connection = get_engine().connect()
        self.transaction = self.connection.begin()
        self.db = Session(
            bind=self.connection, join_transaction_mode="create_savepoint"
        )

    def tearDown(self):
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    def test_upsert_stale_page_cleanup_primary_key_and_caller_rollback(self):
        version_id = self.db.scalar(
            select(DocumentVersion.id)
            .where(
                select(DocumentBlock.id)
                .where(
                    DocumentBlock.version_id == DocumentVersion.id,
                    DocumentBlock.page_number > 0,
                    func.length(func.trim(DocumentBlock.content)) > 0,
                )
                .exists(),
                ~select(DocumentBlock.id)
                .where(
                    DocumentBlock.version_id == DocumentVersion.id,
                    DocumentBlock.page_number.is_(None),
                    func.length(func.trim(DocumentBlock.content)) > 0,
                )
                .exists(),
            )
            .limit(1)
        )
        if version_id is None:
            self.skipTest("A stored version with page-numbered blocks is required")

        llm = Mock(model="test-only-summary")
        llm.summarize.side_effect = lambda content: "first summary"
        where = vectors.c.version_id == version_id
        original_count = self.db.scalar(
            select(func.count()).select_from(vectors).where(where)
        )
        first = process_version_pages(
            self.db, version_id, llm_factory=lambda: llm, embed=embedding
        )
        rows = self.db.execute(select(vectors).where(where)).mappings().all()
        self.assertEqual(len(rows), first["pages"])
        self.assertEqual(len(rows[0]["embedding"]), 3)

        stale = dict(rows[0])
        stale["page_number"] = max(first["page_numbers"]) + 100
        self.db.execute(insert(vectors).values(stale))
        llm.summarize.side_effect = lambda content: "second summary"
        second = process_version_pages(
            self.db, version_id, llm_factory=lambda: llm, embed=embedding
        )
        rows = self.db.execute(select(vectors).where(where)).mappings().all()
        self.assertEqual(len(rows), second["pages"])
        self.assertEqual(
            {row["page_number"] for row in rows}, set(second["page_numbers"])
        )
        self.assertTrue(all(row["summary"] == "second summary" for row in rows))

        with self.assertRaises(IntegrityError):
            with self.db.begin_nested():
                self.db.execute(insert(vectors).values(dict(rows[0])))

        # Service never commits: rolling back its caller removes the entire run.
        self.db.rollback()
        self.assertEqual(
            self.connection.scalar(
                select(func.count()).select_from(vectors).where(where)
            ),
            original_count,
        )

    def test_migration_upgrade_repeat_and_downgrade_in_isolated_schema(self):
        schema = "test_page_vectors_" + uuid4().hex
        self.connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        self.connection.exec_driver_sql(f'SET LOCAL search_path TO "{schema}", public')
        self.connection.exec_driver_sql(
            "CREATE TABLE document_versions (id UUID PRIMARY KEY)"
        )
        path = (
            Path(__file__).parents[1]
            / "alembic/versions/0007_document_page_embeddings.py"
        )
        spec = importlib.util.spec_from_file_location(
            "page_vector_migration_test", path
        )
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        context = MigrationContext.configure(self.connection)
        with Operations.context(context):
            migration.upgrade()
            migration.upgrade()  # Adopt a table created with --create-table too.
            inspector = inspect(self.connection)
            self.assertTrue(
                inspector.has_table("document_page_embeddings", schema=schema)
            )
            key = inspector.get_pk_constraint("document_page_embeddings", schema=schema)
            self.assertEqual(key["constrained_columns"], ["version_id", "page_number"])
            columns = inspector.get_columns("document_page_embeddings", schema=schema)
            self.assertEqual(
                {column["name"] for column in columns}, set(vectors.c.keys())
            )
            foreign_keys = inspector.get_foreign_keys(
                "document_page_embeddings", schema=schema
            )
            self.assertEqual(foreign_keys[0]["options"]["ondelete"], "CASCADE")
            migration.downgrade()
            self.assertFalse(
                inspect(self.connection).has_table(
                    "document_page_embeddings", schema=schema
                )
            )
