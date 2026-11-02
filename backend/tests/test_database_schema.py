import hashlib
import os
import unittest
import uuid
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from app.database import Base, get_engine
import app.models as m


@unittest.skipUnless(
    os.getenv("RUN_DB_TESTS") == "1",
    "Explicit RUN_DB_TESTS=1 required for integration checks",
)
class DatabaseSchemaTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        get_engine().dispose()

    def setUp(self):
        self.connection = get_engine().connect()
        self.transaction = self.connection.begin()

    def tearDown(self):
        self.transaction.rollback()
        self.connection.close()

    def add(self, model, **values):
        return self.connection.execute(
            insert(model).values(**values).returning(model.id)
        ).scalar_one()

    def user(self, prefix="schema-test"):
        return self.add(
            m.User,
            username=prefix + "-" + uuid.uuid4().hex[:12],
            password_hash="test-hash-only",
        )

    def folder(self, owner, name="공고 준비"):
        root = self.connection.execute(
            select(m.Folder.id).where(
                m.Folder.owner_id == owner, m.Folder.parent_id.is_(None)
            )
        ).scalar_one()
        return self.add(m.Folder, owner_id=owner, parent_id=root, name=name)

    def preparation(self, owner, folder):
        announcement = "TEST_" + uuid.uuid4().hex
        self.connection.execute(
            insert(m.Announcement).values(
                id=announcement, title="Schema integration test"
            )
        )
        return self.add(
            m.Preparation,
            owner_id=owner,
            folder_id=folder,
            announcement_id=announcement,
        )

    def document(self, owner, folder, preparation=None):
        return self.add(
            m.Document,
            owner_id=owner,
            folder_id=folder,
            preparation_id=preparation,
            source_type="user_upload",
            name="test.pdf",
            relative_path="자료/test.pdf",
        )

    def version(self, document, number=1, digest=None):
        return self.add(
            m.DocumentVersion,
            document_id=document,
            version_number=number,
            sha256=digest or hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            storage_key="tests/test.pdf",
            mime_type="application/pdf",
            byte_size=0,
        )

    def rejects(self, function):
        with self.assertRaises(IntegrityError):
            with self.connection.begin_nested():
                function()

    def test_all_tables_and_metadata_match(self):
        actual = set(
            self.connection.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname='public'")
            ).scalars()
        )
        self.assertTrue(set(Base.metadata.tables).issubset(actual))
        metadata = [Base.metadata]
        if self.connection.scalar(
            text("SELECT 1 FROM pg_extension WHERE extname='vector'")
        ):
            from app.models.vectors import vector_metadata

            metadata.append(vector_metadata)
        ctx = MigrationContext.configure(
            self.connection,
            opts={
                "compare_type": True,
                "compare_server_default": True,
                "include_object": lambda obj, name, kind, reflected, compare_to: name
                not in ("alembic_version", "embedding_vectors"),
            },
        )
        self.assertEqual(compare_metadata(ctx, metadata), [])

    def test_signup_creates_private_root_and_username_is_case_insensitive(self):
        username = "CaseTest-" + uuid.uuid4().hex[:10]
        user = self.add(m.User, username=username, password_hash="test-hash")
        root = (
            self.connection.execute(select(m.Folder).where(m.Folder.owner_id == user))
            .mappings()
            .one()
        )
        self.assertIsNone(root["parent_id"])
        self.assertFalse(root["is_shared"])
        self.rejects(
            lambda: self.add(
                m.User, username=username.upper(), password_hash="another-test-hash"
            )
        )

    def test_cross_owner_folder_and_preparation_rejected(self):
        owner, other = self.user(), self.user()
        folder = self.folder(owner)
        preparation = self.preparation(owner, folder)
        other_folder = self.folder(other)
        self.rejects(lambda: self.document(other, folder))
        self.rejects(lambda: self.document(other, other_folder, preparation))
        self.rejects(
            lambda: self.add(m.Folder, owner_id=other, parent_id=folder, name="invalid")
        )

    def test_public_and_private_documents_are_separate(self):
        owner = self.user()
        folder = self.folder(owner)
        announcement = "TEST_" + uuid.uuid4().hex
        self.connection.execute(
            insert(m.Announcement).values(id=announcement, title="Public test")
        )
        self.add(
            m.Document,
            announcement_id=announcement,
            source_type="announcement",
            name="notice.pdf",
            relative_path="notice.pdf",
        )
        self.rejects(
            lambda: self.add(
                m.Document,
                owner_id=owner,
                folder_id=folder,
                source_type="announcement",
                announcement_id=announcement,
                name="bad.pdf",
                relative_path="bad.pdf",
            )
        )

    def test_one_current_version_and_no_duplicate_hash(self):
        owner = self.user()
        doc = self.document(owner, self.folder(owner))
        digest = "a" * 64
        self.version(doc, digest=digest)
        self.rejects(lambda: self.version(doc, number=2))
        self.rejects(
            lambda: self.add(
                m.DocumentVersion,
                document_id=doc,
                version_number=2,
                sha256=digest,
                storage_key="another",
                mime_type="application/pdf",
                byte_size=0,
                is_current=False,
            )
        )

    def test_chunk_cannot_reference_another_version(self):
        owner = self.user()
        folder = self.folder(owner)
        v1 = self.version(self.document(owner, folder))
        v2 = self.version(self.document(owner, folder))
        chunk = self.add(m.Chunk, version_id=v1, chunk_index=0, content="test")
        block = self.add(
            m.DocumentBlock,
            version_id=v2,
            block_index=0,
            block_type="paragraph",
            extraction_method="direct",
            content="test",
        )
        self.rejects(
            lambda: self.connection.execute(
                insert(m.ChunkBlock).values(
                    chunk_id=chunk, block_id=block, version_id=v1
                )
            )
        )

    def test_embedding_dimension_and_duplicate_model(self):
        owner = self.user()
        version = self.version(self.document(owner, self.folder(owner)))
        chunk = self.add(m.Chunk, version_id=version, chunk_index=0, content="test")
        model = "test-" + uuid.uuid4().hex
        self.connection.execute(
            insert(m.EmbeddingModel).values(
                id=model, model_name=model, revision="v1", dimensions=3
            )
        )
        self.rejects(
            lambda: self.add(m.Embedding, version_id=v1, model_id=model, dimensions=4)
        )
        self.add(m.Embedding, version_id=v1, model_id=model, dimensions=3)
        self.rejects(
            lambda: self.add(m.Embedding, version_id=v1, model_id=model, dimensions=3)
        )

    def test_agent_idempotency_and_cross_owner_draft_rejected(self):
        owner, other = self.user(), self.user()
        preparation = self.preparation(owner, self.folder(owner))
        run = self.add(
            m.AgentRun,
            owner_id=owner,
            preparation_id=preparation,
            idempotency_key="test-key",
        )
        self.rejects(
            lambda: self.add(m.AgentRun, owner_id=owner, idempotency_key="test-key")
        )
        self.add(m.AgentRun, owner_id=other, idempotency_key="test-key")
        self.rejects(
            lambda: self.add(m.Draft, owner_id=other, run_id=run, title="invalid")
        )
        self.rejects(lambda: self.add(m.AgentRun, owner_id=owner, status="running"))
        self.add(
            m.AgentRun,
            owner_id=owner,
            status="running",
            locked_by="worker-test",
            lease_expires_at=text("now() + interval '1 minute'"),
        )

    def test_document_job_is_idempotent_and_claim_uses_skip_locked(self):
        owner = self.user()
        version = self.version(self.document(owner, self.folder(owner)))
        job = self.add(
            m.ProcessingJob,
            owner_id=owner,
            version_id=version,
            stage="ocr",
            pipeline_version="v1",
        )
        self.rejects(
            lambda: self.add(
                m.ProcessingJob,
                owner_id=owner,
                version_id=version,
                stage="ocr",
                pipeline_version="v1",
            )
        )
        self.assertEqual(
            self.connection.execute(
                select(m.ProcessingJob.id)
                .where(m.ProcessingJob.id == job)
                .with_for_update(skip_locked=True)
            ).scalar_one(),
            job,
        )

    def test_database_updated_at_trigger(self):
        owner = self.user()
        self.connection.execute(
            text("UPDATE users SET updated_at='2000-01-01' WHERE id=:id"), {"id": owner}
        )
        value = self.connection.execute(
            select(m.User.updated_at).where(m.User.id == owner)
        ).scalar_one()
        self.assertGreater(value.year, 2020)


if __name__ == "__main__":
    unittest.main()
