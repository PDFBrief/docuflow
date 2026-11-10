import os, tempfile, unittest, uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sqlalchemy import insert, select, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from fastapi.testclient import TestClient
from app.main import app
from app.database import get_engine
from app.dependencies import get_db, get_current_user, get_async_db, get_current_user_id
from sqlalchemy.util.concurrency import greenlet_spawn
from fastapi import HTTPException
from app.models import (
    User,
    Announcement,
    Preparation,
    Document,
    DocumentVersion,
    Folder,
    ProcessingJob,
)


@unittest.skipUnless(os.getenv("RUN_DB_TESTS") == "1", "Requires local PostgreSQL")
class PreparationStorageTests(unittest.TestCase):
    def setUp(self):
        self.conn = get_engine().connect()
        self.tx = self.conn.begin()
        self.users = [uuid.uuid4(), uuid.uuid4()]
        self.owner = self.users[0]
        for user in self.users:
            self.conn.execute(
                insert(User).values(
                    id=user,
                    username="storage-" + user.hex,
                    password_hash="test-hash-only",
                )
            )
        self.notices = ["STORAGE_TEST_" + uuid.uuid4().hex for _ in range(2)]
        for notice in self.notices:
            self.conn.execute(
                insert(Announcement).values(id=notice, title="Preparation storage test")
            )

        def db_override():
            with Session(
                bind=self.conn,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,
            ) as db:
                yield db

        app.dependency_overrides[get_db] = db_override
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=self.owner
        )

        def user_id_override():
            override = app.dependency_overrides.get(get_current_user)
            if override is None:
                raise HTTPException(401, "fixture session removed")
            return override().id

        async def async_db_override():
            for db in db_override():

                class Adapter:
                    async def run_sync(self, function):
                        return await greenlet_spawn(function, db)

                    async def rollback(self):
                        db.rollback()

                yield Adapter()

        app.dependency_overrides[get_current_user_id] = user_id_override
        app.dependency_overrides[get_async_db] = async_db_override

        # These tests cover storage/auth transactions. The async pipeline tests
        # separately exercise real extraction state and all three vector stages.
        def extracted(db, version_id, source_path):
            version = db.get(DocumentVersion, version_id)
            version.full_text = "storage fixture"
            version.extraction_status = "completed"

        for target, options in [
            (
                "app.services.preparations.process_uploaded_version",
                {"side_effect": extracted},
            ),
            (
                "app.services.document_processing.ensure_document_embeddings",
                {"return_value": {}},
            ),
            (
                "app.services.document_readiness.completed_embedding_version_ids",
                {
                    "side_effect": lambda db: set(
                        db.scalars(select(DocumentVersion.id)).all()
                    )
                },
            ),
        ]:
            stub = patch(target, **options)
            stub.start()
            self.addCleanup(stub.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(
            os.environ,
            {"DOCUMENT_STORAGE_PATH": self.temp.name, "USER_UPLOAD_MAX_MB": "1"},
        )
        self.env.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.tx.rollback()
        self.conn.close()
        self.env.stop()
        self.temp.cleanup()

    def upload(
        self, body=b"%PDF-test", name="test.pdf", relative=None, index=0, save=True
    ):
        if save:
            self.client.put("/api/preparations/" + self.notices[index])
        return self.client.post(
            "/api/preparations/" + self.notices[index] + "/documents",
            files={"file": (name, body, "application/pdf")},
            data={"relative_path": relative or name},
        )

    def test_save_is_idempotent_and_user_scoped(self):
        path = "/api/preparations/" + self.notices[0]
        first = self.client.put(path)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["id"], self.client.put(path).json()["id"])
        self.assertEqual(len(self.client.get("/api/preparations").json()["items"]), 1)
        self.assertEqual(
            self.conn.scalar(
                select(func.count())
                .select_from(Preparation)
                .where(Preparation.owner_id == self.owner)
            ),
            1,
        )
        self.assertEqual(
            self.conn.scalar(
                select(func.count())
                .select_from(Folder)
                .where(Folder.owner_id == self.owner)
            ),
            2,
        )
        self.owner = self.users[1]
        self.assertEqual(self.client.get("/api/preparations").json()["items"], [])
        self.assertNotEqual(self.client.put(path).json()["id"], first.json()["id"])

    def test_original_persistence_and_private_download(self):
        result = self.upload(relative="증빙/회사/test.pdf")
        self.assertEqual(result.status_code, 200, result.text)
        doc = result.json()
        self.assertEqual(doc["relativePath"], "증빙/회사/test.pdf")
        self.assertEqual(self.client.get(doc["downloadUrl"]).content, b"%PDF-test")
        self.assertEqual(
            self.client.get(doc["downloadUrl"]).headers["cache-control"], "no-store"
        )
        listed = self.client.get("/api/preparations").json()["items"]
        self.assertEqual(listed[0]["documents"][0]["id"], doc["id"])
        stored = self.conn.execute(
            select(DocumentVersion.storage_key).where(
                DocumentVersion.document_id == uuid.UUID(doc["id"])
            )
        ).scalar_one()
        self.assertEqual((Path(self.temp.name) / stored).read_bytes(), b"%PDF-test")
        document = (
            self.conn.execute(
                select(Document).where(Document.id == uuid.UUID(doc["id"]))
            )
            .mappings()
            .one()
        )
        self.assertEqual(document["source_type"], "user_upload")
        self.assertIsNone(document["announcement_id"])
        self.assertEqual(
            self.conn.scalar(
                select(func.count())
                .select_from(ProcessingJob)
                .where(ProcessingJob.owner_id == self.owner)
            ),
            1,
        )
        self.assertEqual(
            self.client.get("/api/notices/files/" + doc["id"]).status_code, 404
        )
        self.owner = self.users[1]
        self.assertEqual(self.client.get(doc["downloadUrl"]).status_code, 404)
        self.assertEqual(self.client.delete(doc["downloadUrl"]).status_code, 404)

    def test_duplicate_content_and_changed_version(self):
        first = self.upload().json()
        second = self.upload().json()
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["versionId"], second["versionId"])
        updated = self.upload(b"%PDF-changed").json()
        self.assertEqual(updated["id"], first["id"])
        self.assertEqual(updated["versionNumber"], 2)
        self.assertEqual(
            self.client.get(updated["downloadUrl"]).content, b"%PDF-changed"
        )
        self.assertEqual(
            self.conn.scalar(
                select(func.count())
                .select_from(DocumentVersion)
                .where(DocumentVersion.document_id == uuid.UUID(first["id"]))
            ),
            2,
        )
        self.assertEqual(
            self.conn.scalar(
                select(func.count())
                .select_from(ProcessingJob)
                .where(ProcessingJob.owner_id == self.owner)
            ),
            2,
        )

    def test_notice_separation_and_durable_delete(self):
        first = self.upload().json()
        second = self.upload(index=1).json()
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.client.delete(first["downloadUrl"]).status_code, 204)
        self.assertEqual(self.client.get(first["downloadUrl"]).status_code, 404)
        listed = self.client.get("/api/preparations").json()["items"]
        data = {item["notice"]["id"]: item["documents"] for item in listed}
        self.assertEqual(data[self.notices[0]], [])
        self.assertEqual(len(data[self.notices[1]]), 1)
        job = self.conn.execute(
            select(ProcessingJob.status)
            .join(DocumentVersion, ProcessingJob.version_id == DocumentVersion.id)
            .where(DocumentVersion.document_id == uuid.UUID(first["id"]))
        ).scalar_one()
        self.assertEqual(job, "cancelled")

    def test_reject_invalid_files_and_paths(self):
        for kwargs, status in [
            ({"body": b""}, 422),
            ({"name": "evil.exe"}, 415),
            ({"body": b"x" * 1048577}, 413),
            ({"relative": "../test.pdf"}, 422),
            ({"relative": "/test.pdf"}, 422),
            ({"relative": "C:/test.pdf"}, 422),
            ({"relative": "a/../../test.pdf"}, 422),
        ]:
            with self.subTest(kwargs={k: v for k, v in kwargs.items() if k != "body"}):
                self.assertEqual(self.upload(**kwargs).status_code, status)
        self.assertEqual(list(Path(self.temp.name).rglob("*.part")), [])
        self.assertEqual(
            self.conn.scalar(
                select(func.count())
                .select_from(Document)
                .where(Document.owner_id == self.owner)
            ),
            0,
        )

    def test_failed_commit_removes_new_original(self):
        self.client.put("/api/preparations/" + self.notices[0])
        with patch.object(
            Session, "commit", side_effect=SQLAlchemyError("test failure")
        ):
            self.assertEqual(self.upload(save=False).status_code, 503)
        self.assertEqual(
            [p for p in Path(self.temp.name).rglob("*") if p.is_file()], []
        )
        self.assertEqual(
            self.client.get("/api/preparations").json()["items"][0]["documents"], []
        )

    def test_authentication_and_origin(self):
        self.assertEqual(
            self.client.put(
                "/api/preparations/" + self.notices[0],
                headers={"Origin": "https://untrusted.example"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put("/api/preparations/DOES_NOT_EXIST").status_code, 404
        )
        del app.dependency_overrides[get_current_user]
        self.assertEqual(self.client.get("/api/preparations").status_code, 401)
        self.assertEqual(self.upload().status_code, 401)

    def test_remove_from_preparation_list_and_restore(self):
        doc = self.upload().json()
        path = "/api/preparations/" + self.notices[0]
        preparation_id = self.client.get("/api/preparations").json()["items"][0]["id"]
        self.assertEqual(self.client.delete(path).status_code, 204)
        self.assertEqual(self.client.get("/api/preparations").json()["items"], [])
        self.assertEqual(self.client.get(doc["downloadUrl"]).status_code, 404)
        self.assertEqual(self.upload(save=False).status_code, 409)
        self.assertEqual(self.client.get("/api/preparations").json()["items"], [])
        self.assertEqual(self.client.delete(path).status_code, 204)
        restored = self.client.put(path).json()
        self.assertEqual(restored["id"], preparation_id)
        self.assertEqual(restored["documents"][0]["id"], doc["id"])
        self.assertEqual(self.client.get(doc["downloadUrl"]).content, b"%PDF-test")

    def test_remove_preparation_is_owner_scoped(self):
        self.client.put("/api/preparations/" + self.notices[0])
        self.owner = self.users[1]
        self.assertEqual(
            self.client.delete("/api/preparations/" + self.notices[0]).status_code, 404
        )
        self.owner = self.users[0]
        self.assertEqual(len(self.client.get("/api/preparations").json()["items"]), 1)

    def test_upload_requires_saved_preparation(self):
        self.assertEqual(self.upload(save=False).status_code, 409)
        self.assertEqual(self.client.get("/api/preparations").json()["items"], [])
