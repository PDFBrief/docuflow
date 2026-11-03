import os
import unittest
import uuid
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from app.database import get_engine
from app.models import Announcement, AnnouncementEmbeddingJob as Job
from app.models.vectors import announcement_embeddings as vectors
from app.services.announcement_embeddings import (
    MODEL_ID,
    DIMENSIONS,
    register_model,
    enqueue_announcement,
    build_embedding_text,
    content_hash,
)
from app.services.announcement_embedding_worker import process_batch
from unittest.mock import patch
from types import SimpleNamespace


@unittest.skipUnless(
    os.getenv("RUN_DB_TESTS") == "1", "Requires PostgreSQL with migrations applied"
)
class AnnouncementEmbeddingJobTests(unittest.TestCase):
    def setUp(self):
        self.connection = get_engine().connect()
        self.transaction = self.connection.begin()
        self.db = Session(
            bind=self.connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )
        register_model(self.db)
        self.id = "EMBED_TEST_" + uuid.uuid4().hex
        self.row = Announcement(
            id=self.id,
            title="강진군 창업 지원",
            category="창업",
            target="소상공인",
            description="임대료 지원",
        )
        self.db.add(self.row)
        self.db.flush()

    def tearDown(self):
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    def job(self):
        return self.db.get(Job, (self.id, MODEL_ID))

    def process(self, encode):
        # Keep pre-existing queued jobs outside this isolated test batch.
        self.db.execute(
            update(Job).where(Job.announcement_id != self.id).values(status="completed")
        )
        self.db.commit()
        return process_batch(self.db, encode, 1)

    def test_new_unchanged_view_only_and_changed_content(self):
        self.assertTrue(enqueue_announcement(self.db, self.row))
        self.assertFalse(enqueue_announcement(self.db, self.row))
        self.row.views = 100
        self.assertFalse(enqueue_announcement(self.db, self.row))
        self.row.description = "임대료와 사업화 자금"
        self.assertTrue(enqueue_announcement(self.db, self.row))
        self.db.expire_all()
        self.assertEqual(
            self.job().content_hash, content_hash(build_embedding_text(self.row))
        )

    def test_batch_persists_vector_and_rerun_does_not_reembed(self):
        enqueue_announcement(self.db, self.row)
        self.assertEqual(
            self.process(lambda contents: [[1.0] + [0.0] * (DIMENSIONS - 1)]), 1
        )
        self.assertEqual(self.job().status, "completed")
        self.assertFalse(enqueue_announcement(self.db, self.row))
        saved = (
            self.db.execute(
                select(vectors).where(
                    vectors.c.announcement_id == self.id, vectors.c.model_id == MODEL_ID
                )
            )
            .mappings()
            .one()
        )
        self.assertEqual(saved["content"], build_embedding_text(self.row))
        self.assertEqual(len(saved["embedding"]), DIMENSIONS)

    def test_changed_during_inference_does_not_save_stale_result(self):
        enqueue_announcement(self.db, self.row)

        def encode(contents):
            self.row.title = "새롭게 수정된 공고"
            self.db.flush()
            enqueue_announcement(self.db, self.row)
            self.db.commit()
            return [[1.0] + [0.0] * (DIMENSIONS - 1)]

        self.process(encode)
        self.db.expire_all()
        self.assertEqual(self.job().status, "queued")
        self.assertIn("새롭게", self.job().content)
        self.assertIsNone(
            self.db.scalar(
                select(vectors.c.id).where(vectors.c.announcement_id == self.id)
            )
        )

    def test_failure_is_recorded_for_retry(self):
        enqueue_announcement(self.db, self.row)

        def fail(contents):
            raise RuntimeError("model not ready")

        with self.assertLogs("uvicorn.error", level="ERROR"):
            self.process(fail)
        self.assertEqual(self.job().status, "queued")
        self.assertEqual(self.job().attempts, 1)
        self.assertTrue(self.job().error_message)

    def test_third_failure_stops_automatic_retries(self):
        enqueue_announcement(self.db, self.row)
        self.db.execute(
            update(Job).where(Job.announcement_id == self.id).values(attempts=2)
        )
        with self.assertLogs("uvicorn.error", level="ERROR"):
            self.process(
                lambda contents: []
            )  # Invalid output also counts as a failed attempt.
        self.assertEqual(self.job().status, "failed")
        self.assertEqual(self.job().attempts, 3)

    def test_search_uses_production_vectors_and_hides_outdated_content(self):
        from app.services import announcement_search as search

        enqueue_announcement(self.db, self.row)
        vector = [1.0] + [0.0] * (DIMENSIONS - 1)
        self.process(lambda contents: [vector])
        with patch.object(search, "get_engine") as engine, patch.object(
            search, "encode_query"
        ) as encode:
            # Reuse the test's externally rolled-back DB transaction for service reads.
            class BorrowedConnection:
                def __enter__(inner):
                    return self.connection

                def __exit__(inner, *args):
                    pass

            engine.return_value.connect.side_effect = lambda: BorrowedConnection()
            encode.return_value = vector
            encode.cache_info.return_value = SimpleNamespace(hits=0)
            self.assertIn(self.id, search.search_announcements("임대료"))
            self.row.description = "새 사업내용"
            self.db.flush()
            enqueue_announcement(self.db, self.row)
            self.db.commit()
            self.assertNotIn(self.id, search.search_announcements("임대료"))

    def test_rollback_of_collection_rolls_back_job(self):
        with self.db.begin_nested() as savepoint:
            enqueue_announcement(self.db, self.row)
            savepoint.rollback()
        self.assertIsNone(self.job())
