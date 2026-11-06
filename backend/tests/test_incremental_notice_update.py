"""Incremental reuse across immutable versions and atomic publication."""

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from uuid import uuid4
import unittest
from dataclasses import replace
from unittest.mock import MagicMock, Mock, patch

from sqlalchemy import select
from sqlalchemy.orm import Session
from app.database import get_engine
from app.models import Announcement, Document, DocumentVersion, DocumentBlock
from app.models.document_page_embeddings import document_page_embeddings as vectors
from app.services.document_page_diff import match_pages, page_hash, pipeline_signature
from app.services.document_page_embedding import PageText, process_version_pages
from app.services.notice_collection import (
    update_notice_document,
    process_notice_attachment,
)
from app.services.preparations import save_document_blocks
from app.services.text_extractor import ImageBlock


def stored(text, number):
    return dict(
        page_number=number,
        page_text=text,
        content_hash=page_hash(text),
        summary="summary:" + text,
        summary_model="test-summary",
        embedding_model="test-embedding",
        dimensions=3,
        embedding=[0.1, 0.2, 0.3],
        summary_seconds=1.0,
        embedding_seconds=1.0,
    )


def pages(contents):
    return [PageText(n, text, 1) for n, text in enumerate(contents, 1)]


class IncrementalPagesTests(unittest.TestCase):
    def test_insert_delete_reorder_edit_and_duplicate_pages(self):
        old = [stored(text, n) for n, text in enumerate(["A", "B", "C"], 1)]
        for texts, count in [
            (["A", "B", "D", "C"], 1),
            (["A", "C"], 0),
            (["C", "A", "B"], 0),
            (["A", "edited", "C"], 1),
        ]:
            with self.subTest(texts=texts):
                reused, pending = match_pages(
                    pages(texts), old, "test-summary", "test-embedding"
                )
                self.assertEqual(len(pending), count)
                for number, previous in reused.items():
                    self.assertEqual(previous["page_text"], texts[number - 1])
        reused, pending = match_pages(
            pages(["A", "A"]),
            [stored("A", 1), stored("A", 2)],
            "test-summary",
            "test-embedding",
        )
        self.assertEqual(len(reused), 2)
        self.assertFalse(pending)

    def test_reordered_pages_load_no_models(self):
        db = MagicMock()
        db.get.return_value = NS(
            artifacts={
                "page_summary_embedding": {"pipeline_signature": pipeline_signature()}
            }
        )
        db.scalars.return_value.all.return_value = [
            NS(block_index=0, page_number=1, content="B"),
            NS(block_index=1, page_number=2, content="A"),
        ]
        db.execute.return_value.mappings.return_value.all.return_value = [
            stored("A", 1),
            stored("B", 2),
        ]
        factory, embed = Mock(), Mock()
        with patch.dict(
            os.environ,
            LLM_MODEL_NAME="test-summary",
            SUMMARY_EMBEDDING_MODEL="test-embedding",
        ):
            db.get.return_value.artifacts["page_summary_embedding"][
                "pipeline_signature"
            ] = pipeline_signature()
            result = process_version_pages(
                db, uuid4(), llm_factory=factory, embed=embed, reuse_existing=True
            )
        self.assertEqual(result["reused_pages"], 2)
        factory.assert_not_called()
        embed.assert_not_called()

    def test_model_change_disables_reuse(self):
        reused, pending = match_pages(
            pages(["A"]), [stored("A", 1)], "new-model", "test-embedding"
        )
        self.assertFalse(reused)
        self.assertEqual(len(pending), 1)


@unittest.skipUnless(
    os.getenv("RUN_DB_TESTS") == "1", "Set RUN_DB_TESTS=1 for PostgreSQL checks"
)
class AtomicUpdateDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.connection = get_engine().connect()
        self.transaction = self.connection.begin()
        self.db = Session(
            bind=self.connection, join_transaction_mode="create_savepoint"
        )
        notice = Announcement(id="UPDATE_TEST_" + uuid4().hex, title="test")
        self.db.add(notice)
        self.db.flush()
        self.doc = Document(
            announcement_id=notice.id,
            source_type="announcement",
            name="test.pdf",
            relative_path="test.pdf",
            source_url="https://www.bizinfo.go.kr/test",
            download_status="completed",
        )
        self.db.add(self.doc)
        self.db.flush()
        self.version = DocumentVersion(
            document_id=self.doc.id,
            version_number=1,
            sha256="a" * 64,
            storage_key="old.pdf",
            mime_type="application/pdf",
            byte_size=10,
            full_text="A\n\nB\n\nC",
            extraction_status="completed",
            artifacts={
                "ocr_processing": "completed",
                "summary_embedding": {"status": "completed"},
            },
        )
        self.db.add(self.version)
        self.db.flush()
        self.db.add_all(
            [
                DocumentBlock(
                    version_id=self.version.id,
                    block_index=n - 1,
                    page_number=n,
                    block_type="paragraph",
                    content=text,
                    extraction_method="direct",
                )
                for n, text in enumerate(["A", "B", "C"], 1)
            ]
        )
        self.db.flush()
        self.db.commit()  # Only releases the session savepoint; outer test is rolled back.

    def tearDown(self):
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    def test_all_four_changes_reuse_correct_page_vectors(self):
        env = dict(
            LLM_MODEL_NAME="test-summary", SUMMARY_EMBEDDING_MODEL="test-embedding"
        )
        with patch.dict(os.environ, env):
            self.db.execute(
                vectors.insert(),
                [
                    dict(version_id=self.version.id, **stored(t, n))
                    for n, t in enumerate(["A", "B", "C"], 1)
                ],
            )
            self.version.artifacts = {
                "page_summary_embedding": {"pipeline_signature": pipeline_signature()}
            }
            for number, (texts, count) in enumerate(
                [
                    (["A", "B", "D", "C"], 1),
                    (["C", "A", "B"], 0),
                    (["A", "C"], 0),
                    (["A", "edited", "C"], 1),
                ],
                2,
            ):
                with self.subTest(texts=texts), self.db.begin_nested():
                    candidate = DocumentVersion(
                        document_id=self.doc.id,
                        version_number=number,
                        sha256=page_hash(str(number)),
                        storage_key="new.pdf",
                        mime_type="application/pdf",
                        byte_size=20,
                        is_current=False,
                        artifacts={"previous_version_id": str(self.version.id)},
                    )
                    self.db.add(candidate)
                    self.db.flush()
                    self.db.add_all(
                        [
                            DocumentBlock(
                                version_id=candidate.id,
                                block_index=n - 1,
                                page_number=n,
                                block_type="paragraph",
                                content=t,
                                extraction_method="direct",
                            )
                            for n, t in enumerate(texts, 1)
                        ]
                    )
                    self.db.flush()
                    llm = Mock(model="test-summary")
                    llm.summarize.side_effect = lambda t: "summary:" + t
                    embed = Mock(
                        return_value=dict(
                            model="test-embedding",
                            dimensions=3,
                            embedding=[0.1, 0.2, 0.3],
                        )
                    )
                    result = process_version_pages(
                        self.db,
                        candidate.id,
                        llm_factory=lambda: llm,
                        embed=embed,
                        reuse_existing=True,
                    )
                    self.assertEqual(result["computed_pages"], count)
                    self.assertEqual(embed.call_count, count)
                    saved = (
                        self.db.execute(
                            select(vectors)
                            .where(vectors.c.version_id == candidate.id)
                            .order_by(vectors.c.page_number)
                        )
                        .mappings()
                        .all()
                    )
                    self.assertEqual([r["page_text"] for r in saved], texts)
                    self.assertEqual(
                        self.db.scalars(
                            select(vectors.c.page_text)
                            .where(vectors.c.version_id == self.version.id)
                            .order_by(vectors.c.page_number)
                        ).all(),
                        ["A", "B", "C"],
                    )

    def test_document_embedding_failure_rolls_back_extraction_and_page_writes(self):
        version_id = self.version.id
        self.db.execute(
            vectors.insert().values(version_id=version_id, **stored("A", 1))
        )
        self.db.commit()

        def replace_blocks(*args, **kwargs):
            candidate = self.db.get(DocumentVersion, args[1])
            self.db.add(
                DocumentBlock(
                    version_id=candidate.id,
                    block_index=0,
                    page_number=1,
                    block_type="paragraph",
                    content="changed",
                    extraction_method="direct",
                )
            )
            candidate.full_text = "changed"
            candidate.extraction_status = "completed"
            self.db.flush()

        def replace_pages(*args):
            self.db.execute(
                vectors.insert().values(version_id=args[1], **stored("changed", 1))
            )
            return {"status": "completed"}

        downloaded = dict(
            sha256="b" * 64,
            storage_key="new.pdf",
            byte_size=20,
            mime_type="application/pdf",
        )
        with patch("app.services.notice_collection.storage_path") as path, patch(
            "app.services.notice_collection.process_uploaded_version",
            side_effect=replace_blocks,
        ), patch(
            "app.services.document_processing.ensure_version_page_embeddings",
            side_effect=replace_pages,
        ), patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=False,
        ), patch(
            "app.services.document_processing.process_summary_embedding",
            side_effect=RuntimeError("offline"),
        ):
            path.return_value.is_file.return_value = True
            with self.assertRaisesRegex(RuntimeError, "offline"):
                update_notice_document(self.db, self.doc, self.version, downloaded)
            self.db.rollback()
        self.assertEqual(self.version.id, version_id)
        self.assertEqual(self.version.storage_key, "old.pdf")
        self.assertEqual(self.version.sha256, "a" * 64)
        self.assertEqual(self.version.full_text, "A\n\nB\n\nC")
        self.assertEqual(
            self.db.scalars(
                select(DocumentBlock.content)
                .where(DocumentBlock.version_id == version_id)
                .order_by(DocumentBlock.block_index)
            ).all(),
            ["A", "B", "C"],
        )
        self.assertEqual(
            self.db.scalar(
                select(vectors.c.page_text).where(vectors.c.version_id == version_id)
            ),
            "A",
        )
        self.assertEqual(
            len(
                self.db.scalars(
                    select(DocumentVersion).where(
                        DocumentVersion.document_id == self.doc.id
                    )
                ).all()
            ),
            1,
        )

    def test_identical_image_ocr_is_reused_after_moving_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.png"
            path.write_bytes(b"unchanged image bytes")
            image = ImageBlock(
                None,
                None,
                None,
                0,
                0,
                "image",
                "image.png",
                path,
                "image/png",
                page_index=0,
            )
            service = Mock()
            service.cache_signature.return_value = "test-ocr-settings"
            service.ocr_file.return_value = NS(text="recognized", confidence=0.95)
            with patch(
                "app.services.preparations.extract_document_content",
                return_value=[image],
            ) as extract:
                save_document_blocks(
                    self.db, self.version.id, path, strict_ocr=True, ocr_service=service
                )
                candidate = DocumentVersion(
                    document_id=self.doc.id,
                    version_number=2,
                    sha256="b" * 64,
                    storage_key="new.pdf",
                    mime_type="application/pdf",
                    byte_size=20,
                    is_current=False,
                    artifacts={"previous_version_id": str(self.version.id)},
                )
                self.db.add(candidate)
                self.db.flush()
                extract.return_value = [replace(image, page_index=3)]
                save_document_blocks(
                    self.db, candidate.id, path, strict_ocr=True, ocr_service=service
                )
            self.assertEqual(service.ocr_file.call_count, 1)
            row = self.db.scalars(
                select(DocumentBlock).where(DocumentBlock.version_id == candidate.id)
            ).one()
            self.assertEqual(row.page_number, 4)
            self.assertEqual(row.content, "recognized")

    def test_failed_update_keeps_previous_document_visible_and_records_error(self):
        version_id = self.version.id
        downloaded = dict(
            sha256="b" * 64,
            storage_key="new.pdf",
            byte_size=20,
            mime_type="application/pdf",
        )
        state = NS(downloaded_count=0, failed_count=0)
        with patch("app.services.notice_collection.storage_path") as path, patch(
            "app.services.notice_collection.download_original", return_value=downloaded
        ), patch(
            "app.services.notice_collection.process_uploaded_version",
            side_effect=RuntimeError("OCR failed"),
        ):
            path.return_value.is_file.return_value = True
            result = process_notice_attachment(self.db, Mock(), self.doc, state, None)
        self.assertEqual(result, "update:RuntimeError")
        self.assertEqual(self.version.id, version_id)
        self.assertEqual(self.version.sha256, "a" * 64)
        self.assertEqual(self.version.artifacts["ocr_processing"], "completed")
        self.assertEqual(self.version.artifacts["last_update"]["status"], "failed")
        self.assertEqual(self.doc.download_status, "completed")
        self.assertIsNone(self.doc.download_error)

    def test_successful_update_creates_version_and_preserves_draft_citations(self):
        from app.services.document_summary_embedding import process_version
        from app.models import Embedding, User, Draft, DraftSection, DraftSectionSource
        from app.models.vectors import embedding_vectors
        from app.services.text_extractor import TextBlock

        version_id = self.version.id
        user = User(username="draft-test-" + uuid4().hex, password_hash="test-only")
        self.db.add(user)
        self.db.flush()
        draft = Draft(owner_id=user.id, title="existing draft")
        self.db.add(draft)
        self.db.flush()
        section = DraftSection(
            draft_id=draft.id, field_key="test", field_label="test", position=0
        )
        self.db.add(section)
        self.db.flush()
        block = self.db.scalars(
            select(DocumentBlock)
            .where(DocumentBlock.version_id == version_id)
            .order_by(DocumentBlock.block_index)
        ).first()
        citation = DraftSectionSource(
            section_id=section.id,
            version_id=version_id,
            block_id=block.id,
            source_type="announcement",
            excerpt=block.content,
        )
        self.db.add(citation)
        self.db.commit()
        model_id = "test-summary-" + uuid4().hex
        llm = Mock(model="test-summary")
        llm.summarize.side_effect = lambda text: "summary:" + text
        embed = Mock(
            return_value=dict(
                model="test-embedding", dimensions=3, embedding=[0.1, 0.2, 0.3]
            )
        )
        downloaded = dict(
            sha256="b" * 64,
            storage_key="new.pdf",
            byte_size=20,
            mime_type="application/pdf",
        )

        def page_process(db, identifier):
            self.assertNotEqual(identifier, version_id)
            self.assertEqual(
                db.scalar(
                    select(DocumentVersion.id).where(
                        DocumentVersion.document_id == self.doc.id,
                        DocumentVersion.is_current.is_(True),
                    )
                ),
                version_id,
            )
            return process_version_pages(
                db,
                identifier,
                llm_factory=lambda: llm,
                embed=embed,
                reuse_existing=True,
            )

        with patch("app.services.notice_collection.storage_path") as path, patch(
            "app.services.preparations.resolve_source_path",
            return_value=Path("new.pdf"),
        ), patch(
            "app.services.preparations.extract_document_content",
            return_value=[TextBlock(None, None, None, 0, "new content", page_index=0)],
        ), patch(
            "app.services.document_processing.ensure_version_page_embeddings",
            side_effect=page_process,
        ), patch(
            "app.services.document_summary_embedding.MODEL_ID", model_id
        ), patch(
            "app.services.document_summary_embedding.get_llm", return_value=llm
        ), patch(
            "app.services.document_summary_embedding.embed_summary", embed
        ), patch(
            "app.services.document_processing.process_summary_embedding",
            wraps=process_version,
        ) as document_embed:
            path.return_value.is_file.return_value = True
            candidate = update_notice_document(
                self.db, self.doc, self.version, downloaded
            )
            self.db.commit()
        document_embed.assert_called_once()
        self.assertEqual(self.version.id, version_id)
        self.assertNotEqual(candidate.id, version_id)
        self.assertEqual(candidate.version_number, 2)
        self.assertEqual(self.version.full_text, "A\n\nB\n\nC")
        self.assertEqual(self.version.storage_key, "old.pdf")
        self.assertFalse(self.version.is_current)
        self.assertTrue(candidate.is_current)
        self.assertEqual(candidate.full_text, "new content")
        self.assertEqual(candidate.storage_key, "new.pdf")
        self.assertEqual(
            len(
                self.db.scalars(
                    select(DocumentVersion).where(
                        DocumentVersion.document_id == self.doc.id
                    )
                ).all()
            ),
            2,
        )
        self.assertEqual(citation.version_id, version_id)
        self.assertEqual(self.db.get(DocumentBlock, citation.block_id).content, "A")
        self.assertEqual(
            self.db.scalar(
                select(vectors.c.page_text).where(vectors.c.version_id == candidate.id)
            ),
            "new content",
        )
        self.assertIsNotNone(
            self.db.scalar(
                select(Embedding.id)
                .join(
                    embedding_vectors, embedding_vectors.c.embedding_id == Embedding.id
                )
                .where(Embedding.version_id == candidate.id)
            )
        )

    def test_restored_file_reuses_historical_version_without_hash_conflict(self):
        original_id = self.version.id
        self.version.is_current = False
        self.db.flush()
        newer = DocumentVersion(
            document_id=self.doc.id,
            version_number=2,
            sha256="b" * 64,
            storage_key="newer.pdf",
            mime_type="application/pdf",
            byte_size=20,
            is_current=True,
        )
        self.db.add(newer)
        self.db.flush()
        with patch(
            "app.services.notice_collection.extract_notice_document", return_value=True
        ):
            restored = update_notice_document(
                self.db,
                self.doc,
                newer,
                dict(
                    sha256="a" * 64,
                    storage_key="old.pdf",
                    mime_type="application/pdf",
                    byte_size=10,
                ),
            )
            self.db.commit()
        self.assertEqual(restored.id, original_id)
        self.assertTrue(restored.is_current)
        self.assertFalse(newer.is_current)
        self.assertEqual(restored.full_text, "A\n\nB\n\nC")
        self.assertEqual(
            len(
                self.db.scalars(
                    select(DocumentVersion).where(
                        DocumentVersion.document_id == self.doc.id
                    )
                ).all()
            ),
            2,
        )
