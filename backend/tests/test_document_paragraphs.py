import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4
from app.services.document_paragraph_chunking import chunk_page
from app.services.document_paragraph_embedding import plan_paragraphs, validate_vector
from app.services.document_processing import ensure_document_embeddings


class ParagraphTests(unittest.TestCase):
    def test_preview_and_production_share_the_same_algorithm(self):
        import importlib.util

        path = Path(__file__).parents[1] / "scripts/preview_overlap_chunks.py"
        spec = importlib.util.spec_from_file_location("preview_paragraph_test", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertIs(module.chunk_page, chunk_page)
        module.self_test()

    def test_source_changes_change_ids_and_context_has_exact_offsets(self):
        blocks = [
            NS(
                id=uuid4(),
                block_index=i,
                block_type="paragraph",
                page_number=1,
                content=text,
                source_locator={},
                table_data=None,
            )
            for i, text in enumerate(["□ 지원 대상", "원문 문장입니다. " * 60])
        ]
        identifier = uuid4()
        plan, fingerprint = plan_paragraphs(identifier, blocks)
        repeated, same = plan_paragraphs(identifier, blocks)
        self.assertEqual(fingerprint, same)
        self.assertEqual([p["id"] for p in plan], [p["id"] for p in repeated])
        self.assertTrue(all(len(p["embedding_text"]) <= 1000 for p in plan))
        blocks[1].content += "내용 변경"
        changed, different = plan_paragraphs(identifier, blocks)
        self.assertNotEqual(fingerprint, different)
        self.assertNotEqual(plan[0]["id"], changed[0]["id"])

    def test_bad_model_vector_is_rejected(self):
        for result in [
            dict(model="wrong", dimensions=2, embedding=[1, 0]),
            dict(model="test", dimensions=2, embedding=[0, 0]),
            dict(model="test", dimensions=2, embedding=[1, float("nan")]),
        ]:
            with self.assertRaises(ValueError):
                validate_vector(result, "test")

    def test_historical_whole_page_results_still_run_paragraph_stage(self):
        db, version = Mock(), NS(id=uuid4(), artifacts={})
        db.begin_nested.side_effect = lambda: nullcontext()
        with patch(
            "app.services.document_processing.ensure_page_embeddings",
            return_value={"status": "skipped"},
        ), patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=True,
        ), patch(
            "app.services.document_processing.process_summary_embedding"
        ) as whole, patch(
            "app.services.document_processing.ensure_version_paragraph_embeddings",
            return_value={"status": "completed", "paragraphs": 3},
        ) as paragraphs:
            result = ensure_document_embeddings(db, version)
        whole.assert_not_called()
        paragraphs.assert_called_once_with(db, version.id)
        self.assertEqual(result["paragraphs"]["paragraphs"], 3)
        db.commit.assert_called_once()

    def test_paragraph_failure_preserves_previous_stages_and_records_retry(self):
        db = Mock()
        db.begin_nested.side_effect = lambda: nullcontext()
        version = NS(
            id=uuid4(), artifacts={"summary_embedding": {"status": "completed"}}
        )
        with patch(
            "app.services.document_processing.ensure_page_embeddings",
            return_value={"status": "skipped"},
        ), patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=True,
        ), patch(
            "app.services.document_processing.ensure_version_paragraph_embeddings",
            side_effect=RuntimeError("offline"),
        ), self.assertLogs(
            "app.services.document_processing", level="ERROR"
        ):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                ensure_document_embeddings(db, version)
        self.assertEqual(version.artifacts["summary_embedding"]["status"], "completed")
        self.assertEqual(version.artifacts["paragraph_embedding"]["status"], "failed")

    def test_successful_retry_clears_stale_attachment_processing_error(self):
        db = Mock()
        db.begin_nested.side_effect = lambda: nullcontext()
        version = NS(
            id=uuid4(),
            document_id=uuid4(),
            artifacts={"paragraph_embedding": {"status": "failed"}},
        )
        document = NS(
            source_type="announcement",
            download_error="첨부파일 OCR/임베딩 실패: RuntimeError",
        )
        db.get.return_value = document
        with patch(
            "app.services.document_processing.ensure_page_embeddings",
            return_value={"status": "skipped"},
        ), patch(
            "app.services.document_processing.summary_embedding_completed",
            return_value=True,
        ), patch(
            "app.services.document_processing.ensure_version_paragraph_embeddings",
            return_value={"status": "completed", "paragraphs": 1},
        ):
            ensure_document_embeddings(db, version)
        self.assertIsNone(document.download_error)


@unittest.skipUnless(
    os.getenv("RUN_PARAGRAPH_DB_TESTS") == "1",
    "Explicit local scratch-schema DB test opt-in required",
)
class ParagraphDatabaseTests(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import text
        from app.database import Base, get_engine
        from app.models.vectors import vector_metadata
        import app.models.document_page_embeddings

        self.connection = get_engine().connect()
        self.transaction = self.connection.begin()
        self.schema = "paragraph_test_" + uuid4().hex
        self.connection.execute(text(f"CREATE SCHEMA {self.schema}"))
        self.connection.execute(text(f"SET LOCAL search_path TO {self.schema}, public"))
        Base.metadata.create_all(
            self.connection,
            tables=[
                t
                for t in Base.metadata.sorted_tables
                if t.name not in ("document_paragraphs", "document_paragraph_blocks")
            ],
            checkfirst=False,
        )
        vector_metadata.create_all(
            self.connection,
            tables=[
                t
                for t in vector_metadata.sorted_tables
                if t.name != "document_paragraph_embeddings"
            ],
            checkfirst=False,
        )
        ddl = Path(__file__).parents[1] / "alembic/sql/0009_document_paragraphs.up.sql"
        self.connection.exec_driver_sql(ddl.read_text(encoding="utf-8"))

    def tearDown(self):
        self.transaction.rollback()  # includes all test tables and schema
        self.connection.close()

    def test_draft_retrieves_registered_paragraph_model_and_excludes_stale_vector(self):
        from sqlalchemy import select, update
        from sqlalchemy.orm import sessionmaker
        from app.models import (
            Announcement, Document, DocumentBlock, DocumentVersion, Folder,
            Preparation, User,
        )
        from app.models.document_paragraphs import document_paragraph_embeddings as vectors
        from app.models.document_paragraphs import DocumentParagraph, DocumentParagraphBlock
        from app.services.document_paragraph_embedding import ensure_version_paragraph_embeddings
        from app.services.llm.contracts import AgentContext
        from app.services.llm.ljh.doc_draft_workflow import retrieve_evidence_node

        user, folder, prep = uuid4(), uuid4(), uuid4()
        notice = "PARAGRAPH_DRAFT_TEST"
        factory = sessionmaker(bind=self.connection, join_transaction_mode="create_savepoint",
                               expire_on_commit=False)
        fake_vector = {"model": "bge-m3:latest", "dimensions": 2, "embedding": [1.0, 0.0]}
        with patch.dict(os.environ, {"SUMMARY_EMBEDDING_MODEL": "bge-m3:latest"}):
            with factory() as db:
                db.add(User(id=user, username="draft-" + user.hex, password_hash="test"))
                db.add(Announcement(id=notice, title="Draft test"))
                db.flush()
                root = db.scalar(select(Folder.id).where(Folder.owner_id == user, Folder.parent_id.is_(None)))
                db.add(Folder(id=folder, owner_id=user, parent_id=root, name="Test"))
                db.flush()
                db.add(Preparation(id=prep, owner_id=user, folder_id=folder, announcement_id=notice))
                db.flush()
                document = Document(
                    owner_id=user, folder_id=folder, preparation_id=prep,
                    source_type="user_upload", name="company.pdf", relative_path="company.pdf",
                )
                db.add(document)
                db.flush()
                version = DocumentVersion(
                    document_id=document.id, version_number=1, sha256="a" * 64,
                    storage_key="company.pdf", mime_type="application/pdf", byte_size=1,
                    extraction_status="completed",
                )
                db.add(version)
                db.flush()
                db.add(DocumentBlock(
                    version_id=version.id, block_index=0, block_type="paragraph", page_number=1,
                    source_locator={}, content="회사명: 가람 상사", extraction_method="direct",
                ))
                db.flush()
                applicant_vector = {**fake_vector, "embedding": [0.0, 1.0]}
                ensure_version_paragraph_embeddings(db, version.id, embed=lambda _: applicant_vector)
                paragraph = db.scalar(select(DocumentParagraph).where(DocumentParagraph.version_id == version.id))
                first_link = db.scalar(select(DocumentParagraphBlock).where(
                    DocumentParagraphBlock.paragraph_id == paragraph.id
                ))
                second_block = DocumentBlock(
                    version_id=version.id, block_index=1, block_type="paragraph", page_number=1,
                    source_locator={}, content="둘째 출처", extraction_method="direct",
                )
                db.add(second_block)
                db.flush()
                db.add(DocumentParagraphBlock(
                    paragraph_id=paragraph.id, version_id=version.id, block_id=second_block.id,
                    source_order=first_link.source_order + 1, source_start=0, source_end=2,
                    source_role="content",
                ))
                first_block_id = first_link.block_id
                for index in range(3):
                    notice_document = Document(
                        source_type="announcement", announcement_id=notice,
                        name=f"notice-{index}.pdf", relative_path=f"notice-{index}.pdf",
                    )
                    db.add(notice_document)
                    db.flush()
                    notice_version = DocumentVersion(
                        document_id=notice_document.id, version_number=1, sha256="b" * 64,
                        storage_key=f"notice-{index}.pdf", mime_type="application/pdf", byte_size=1,
                        extraction_status="completed",
                    )
                    db.add(notice_version)
                    db.flush()
                    db.add(DocumentBlock(
                        version_id=notice_version.id, block_index=0, block_type="paragraph", page_number=1,
                        source_locator={}, content=f"공고 안내 항목 {index}", extraction_method="direct",
                    ))
                    db.flush()
                    ensure_version_paragraph_embeddings(db, notice_version.id, embed=lambda _: fake_vector)
                db.commit()

            context = AgentContext(
                user_id=user, announcement_id=notice, conversation_id=uuid4(), request_id=uuid4(),
            )
            state = {
                "context": context, "selected_form": {"version_id": uuid4()},
                "form_fields": [{
                    "field_label": "회사명", "writing_rules": [], "sources": [], "value_status": "blank",
                }],
                "company_summary_ready_for_draft": False, "include_announcement_sources": True,
            }
            with patch("app.database.get_session_factory", return_value=factory), patch(
                "app.services.llm.ljh.doc_draft_workflow._require_current_scope",
                return_value=NS(id=prep),
            ), patch("app.services.summary_embedding.embed_summary", return_value=fake_vector):
                result = retrieve_evidence_node(state)["field_evidence"][0]
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0].excerpt, "회사명: 가람 상사")
                self.assertEqual(result[0].source_type, "applicant")
                self.assertEqual(result[0].block_id, first_block_id)
                with factory() as db:
                    db.execute(update(vectors).values(input_hash="stale"))
                    db.commit()
                self.assertEqual(retrieve_evidence_node(state)["field_evidence"][0], [])

    def test_atomic_storage_resume_missing_vector_and_block_provenance(self):
        from sqlalchemy import select, delete, func
        from sqlalchemy.orm import Session
        from app.models import (
            Announcement,
            Document,
            DocumentVersion,
            DocumentBlock,
            Chunk,
            ChunkBlock,
        )
        from app.models.document_paragraphs import (
            DocumentParagraph,
            DocumentParagraphBlock,
            document_paragraph_embeddings as vectors,
        )
        from app.services.document_paragraph_embedding import (
            ensure_version_paragraph_embeddings,
            paragraph_embedding_completed,
            completed_paragraph_version_ids,
        )

        with Session(
            bind=self.connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        ) as db:
            notice = Announcement(id="PARAGRAPH_TEST", title="test")
            db.add(notice)
            doc = Document(
                source_type="announcement",
                announcement_id=notice.id,
                name="test.pdf",
                relative_path="test.pdf",
            )
            db.add(doc)
            db.flush()
            version = DocumentVersion(
                document_id=doc.id,
                version_number=1,
                sha256="a" * 64,
                storage_key="test.pdf",
                mime_type="application/pdf",
                byte_size=1,
                extraction_status="completed",
            )
            db.add(version)
            db.flush()
            blocks = [
                DocumentBlock(
                    version_id=version.id,
                    block_index=i,
                    block_type="paragraph",
                    page_number=1,
                    source_locator={},
                    content=value,
                    extraction_method="direct",
                )
                for i, value in enumerate(
                    ["□ 지원 대상", "기업의 원문 설명입니다. " * 100]
                )
            ]
            db.add_all(blocks)
            db.flush()
            legacy = Chunk(version_id=version.id, chunk_index=0, content="legacy chunk")
            db.add(legacy)
            db.flush()
            db.add(
                ChunkBlock(
                    chunk_id=legacy.id, block_id=blocks[0].id, version_id=version.id
                )
            )
            db.flush()
            fake = Mock(
                return_value={
                    "model": "bge-m3:latest",
                    "dimensions": 2,
                    "embedding": [1.0, 0.0],
                }
            )
            with patch.dict(os.environ, {"SUMMARY_EMBEDDING_MODEL": "bge-m3:latest"}):
                result = ensure_version_paragraph_embeddings(db, version.id, embed=fake)
                self.assertTrue(paragraph_embedding_completed(db, version))
                self.assertIn(version.id, completed_paragraph_version_ids(db))
                count = fake.call_count
                self.assertEqual(
                    ensure_version_paragraph_embeddings(db, version.id, embed=fake)[
                        "status"
                    ],
                    "skipped",
                )
                self.assertEqual(fake.call_count, count)
                identifier = db.scalar(select(DocumentParagraph.id).limit(1))
                db.execute(delete(vectors).where(vectors.c.paragraph_id == identifier))
                self.assertFalse(paragraph_embedding_completed(db, version))
                ensure_version_paragraph_embeddings(db, version.id, embed=fake)
                self.assertEqual(fake.call_count, count + 1)
                for link in db.scalars(select(DocumentParagraphBlock)).all():
                    block = db.get(DocumentBlock, link.block_id)
                    self.assertGreater(link.source_end, link.source_start)
                    self.assertLessEqual(link.source_end, len(block.content))
                self.assertEqual(
                    db.scalar(select(func.count()).select_from(DocumentParagraph)),
                    result["paragraphs"],
                )
                # Visibility requires actual vectors in all applicable layers.
                from app.models import Embedding, EmbeddingModel
                from app.models.vectors import embedding_vectors
                from app.models.document_page_embeddings import (
                    document_page_embeddings as pages,
                )
                from app.services.document_summary_embedding import MODEL_ID
                from app.services.document_page_diff import pipeline_signature
                from app.services.document_readiness import (
                    completed_embedding_version_ids,
                )
                from sqlalchemy.dialects.postgresql import insert

                self.assertNotIn(version.id, completed_embedding_version_ids(db))
                db.add(
                    EmbeddingModel(
                        id=MODEL_ID,
                        model_name="bge-m3:latest",
                        revision="fixture-whole",
                        dimensions=2,
                        distance_metric="cosine",
                    )
                )
                db.flush()
                whole = Embedding(
                    version_id=version.id, model_id=MODEL_ID, dimensions=2
                )
                db.add(whole)
                db.flush()
                db.execute(
                    insert(embedding_vectors).values(
                        embedding_id=whole.id, dimensions=2, embedding=[1.0, 0.0]
                    )
                )
                db.execute(
                    insert(pages).values(
                        version_id=version.id,
                        page_number=1,
                        page_text="fixture",
                        content_hash="b" * 64,
                        summary="fixture summary",
                        summary_model=os.getenv("LLM_MODEL_NAME", "qwen3:1.7b"),
                        embedding_model="bge-m3:latest",
                        dimensions=2,
                        embedding=[1.0, 0.0],
                        summary_seconds=0,
                        embedding_seconds=0,
                    )
                )
                version.artifacts = {
                    **version.artifacts,
                    "page_summary_embedding": {
                        "pipeline_signature": pipeline_signature()
                    },
                }
                db.flush()
                self.assertIn(version.id, completed_embedding_version_ids(db))
                self.assertEqual(db.get(Chunk, legacy.id).content, "legacy chunk")
                self.assertEqual(
                    db.scalar(select(func.count()).select_from(ChunkBlock)), 1
                )
                old_ids = set(db.scalars(select(DocumentParagraph.id)).all())
                blocks[1].content += " 변경된 원문"
                db.flush()
                ensure_version_paragraph_embeddings(db, version.id, embed=fake)
                self.assertFalse(
                    old_ids & set(db.scalars(select(DocumentParagraph.id)).all())
                )
                self.assertTrue(paragraph_embedding_completed(db, version))
                self.assertEqual(db.scalar(select(func.count()).select_from(Chunk)), 1)
