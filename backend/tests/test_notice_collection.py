import os
import tempfile
import unittest
import uuid
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.services.notice_collection import (
    _archive_child_document,
    due_date,
    next_collection,
    download_original,
    DownloadError,
    upsert_notice,
    persist_download,
)
from app.services.notices import normalize_files
from app.database import get_engine
from app.models import Announcement, Document, DocumentVersion


class ScheduleTests(unittest.TestCase):
    def test_exact_korean_deadline(self):
        before = datetime(2026, 10, 27, 4, 59, 59, tzinfo=timezone.utc)
        exact = datetime(2026, 10, 27, 5, 0, tzinfo=timezone.utc)
        self.assertEqual(str(due_date(before)), "2026-10-26")
        self.assertEqual(str(due_date(exact)), "2026-10-27")
        self.assertEqual(
            next_collection(before).isoformat(), "2026-10-27T14:00:00+09:00"
        )
        self.assertEqual(
            next_collection(exact).isoformat(), "2026-10-28T14:00:00+09:00"
        )

    def test_multiple_attachments(self):
        files = normalize_files(
            {
                "fileNm": "one.pdf@two.hwp",
                "flpthNm": "https://www.bizinfo.go.kr/a@https://www.bizinfo.go.kr/b",
            }
        )
        self.assertEqual(
            [(f.name, f.ext) for f in files], [("one.pdf", "pdf"), ("two.hwp", "hwp")]
        )
        self.assertTrue(all("@https" not in f.downloadUrl for f in files))


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(
            os.environ,
            {"DOCUMENT_STORAGE_PATH": self.temp.name, "NOTICE_MAX_FILE_MB": "1"},
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def client(self, handler):
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_saved_hash_and_dedup(self):
        with self.client(
            lambda r: httpx.Response(
                200, content=b"%PDF-test", headers={"content-type": "application/pdf"}
            )
        ) as c:
            first = download_original(
                c, "https://www.bizinfo.go.kr/file", filename="report.pdf"
            )
            second = download_original(
                c, "https://www.bizinfo.go.kr/file", filename="report.pdf"
            )
        self.assertEqual(first, second)
        self.assertEqual(
            (Path(self.temp.name) / first["storage_key"]).read_bytes(), b"%PDF-test"
        )
        self.assertEqual(len(list(Path(self.temp.name).rglob("*.part"))), 0)

    def test_download_original_prefers_attachment_name_over_url_extension(self):
        with self.client(
            lambda r: httpx.Response(
                200, content=b"%PDF-test", headers={"content-type": "application/pdf"}
            )
        ) as c:
            result = download_original(
                c, "https://www.bizinfo.go.kr/attachment.do", filename="report.pdf"
            )
        self.assertTrue(result["storage_key"].endswith(".pdf"))

    def test_redirect_private_host_is_never_requested(self):
        seen = []

        def response(r):
            seen.append(str(r.url))
            return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})

        with self.client(response) as c, self.assertRaises(DownloadError):
            download_original(c, "https://www.bizinfo.go.kr/file")
        self.assertEqual(len(seen), 1)

    def test_reject_error_page_and_oversize(self):
        for body, headers in [
            (b"<html>bad</html>", {"content-type": "application/octet-stream"}),
            (b"x", {"content-length": "9999999"}),
        ]:
            with self.subTest(headers=headers), self.client(
                lambda r: httpx.Response(200, content=body, headers=headers)
            ) as c, self.assertRaises(DownloadError):
                download_original(c, "https://www.bizinfo.go.kr/file")
        self.assertFalse(list(Path(self.temp.name).rglob("*.part")))

    def test_zip_child_documents_have_unique_source_urls(self):
        parent = SimpleNamespace(
            id=uuid.uuid4(),
            announcement_id="NOTICE_TEST",
            source_url="https://www.bizinfo.go.kr/zip-download",
        )

        class FakeDB:
            def __init__(self):
                self.objects = []

            def add(self, obj):
                self.objects.append(obj)

            def flush(self):
                return None

            def scalar(self, query):
                return None

            def commit(self):
                return None

        with patch(
            "app.services.notice_collection.current_notice_version", return_value=None
        ), patch("app.services.notice_collection.persist_download"), patch(
            "app.services.notice_collection.extract_notice_document", return_value=True
        ) as extract:
            first_db = FakeDB()
            second_db = FakeDB()
            first = _archive_child_document(
                first_db, parent, "a.pdf", b"%PDF-data", run_ocr=False
            )
            second = _archive_child_document(
                second_db, parent, "b.pdf", b"%PDF-data", run_ocr=False
            )

        self.assertEqual(extract.call_count, 2)
        self.assertNotEqual(first.source_url, second.source_url)
        self.assertTrue(first.source_url.endswith("#a.pdf"))
        self.assertTrue(second.source_url.endswith("#b.pdf"))

    def test_zip_child_documents_ignore_extensionless_entries(self):
        parent = SimpleNamespace(
            id=uuid.uuid4(),
            announcement_id="NOTICE_TEST",
            source_url="https://www.bizinfo.go.kr/zip-download",
        )

        class FakeDB:
            def __init__(self):
                self.objects = []

            def add(self, obj):
                self.objects.append(obj)

            def flush(self):
                return None

        db = FakeDB()
        created = _archive_child_document(
            db, parent, "README", b"plain text", run_ocr=False
        )
        self.assertIsNone(created)
        self.assertEqual(db.objects, [])


@unittest.skipUnless(os.getenv("RUN_DB_TESTS") == "1", "Requires local PostgreSQL")
class NoticePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.connection = get_engine().connect()
        self.tx = self.connection.begin()
        self.db = Session(
            bind=self.connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )
        self.ident = "NOTICE_TEST_" + uuid.uuid4().hex
        self.raw = {
            "pblancId": self.ident,
            "pblancNm": "initial",
            "bsnsSumryCn": "<p>본문</p>",
            "fileNm": "test.pdf",
            "flpthNm": "https://www.bizinfo.go.kr/test",
        }

    def tearDown(self):
        self.db.close()
        self.tx.rollback()
        self.connection.close()

    def test_token_rotation_keeps_document_version_and_artifacts(self):
        now = datetime.now(timezone.utc)
        url = "https://www.bizinfo.go.kr/cmm/fms/getImageFile.do?atchFileId=FILE_TEST&fileSn=0&downloadToken="
        doc = upsert_notice(self.db, {**self.raw, "flpthNm": url + "old"}, now)[0]
        version = persist_download(
            self.db,
            doc,
            dict(
                sha256="a" * 64,
                storage_key="tests/token.pdf",
                mime_type="application/pdf",
                byte_size=10,
            ),
            now,
        )
        version.artifacts = {"summary_embedding": {"status": "completed"}}
        original_id, version_id = doc.id, version.id
        self.db.commit()
        again = upsert_notice(self.db, {**self.raw, "flpthNm": url + "new"}, now)[0]
        self.db.commit()
        self.assertEqual(again.id, original_id)
        self.assertIsNone(again.deleted_at)
        self.assertEqual(again.source_url, url + "new")
        saved = self.db.get(DocumentVersion, version_id)
        self.assertTrue(saved.is_current)
        self.assertEqual(saved.artifacts["summary_embedding"]["status"], "completed")

    def test_upsert_and_file_version_changes(self):
        now = datetime.now(timezone.utc)
        doc = upsert_notice(self.db, self.raw, now)[0]
        self.db.commit()
        again = upsert_notice(self.db, {**self.raw, "pblancNm": "updated"}, now)[0]
        self.db.commit()
        self.assertEqual(doc.id, again.id)
        self.assertEqual(self.db.get(Announcement, self.ident).title, "updated")
        self.assertEqual(self.db.get(Announcement, self.ident).description, "본문")
        self.assertEqual(
            len(
                self.db.scalars(
                    select(Document).where(Document.announcement_id == self.ident)
                ).all()
            ),
            1,
        )
        first = dict(
            sha256="a" * 64,
            storage_key="tests/a",
            mime_type="application/pdf",
            byte_size=8,
        )
        persist_download(self.db, doc, first, now)
        self.db.commit()
        persist_download(self.db, doc, first, now)
        self.db.commit()
        second = {**first, "sha256": "b" * 64, "storage_key": "tests/b"}
        persist_download(self.db, doc, second, now)
        self.db.commit()
        versions = self.db.scalars(
            select(DocumentVersion).where(DocumentVersion.document_id == doc.id)
        ).all()
        self.assertEqual(len(versions), 2)
        self.assertEqual([v.sha256 for v in versions if v.is_current], ["b" * 64])
        persist_download(self.db, doc, first, now)
        self.db.commit()
        versions = self.db.scalars(
            select(DocumentVersion).where(DocumentVersion.document_id == doc.id)
        ).all()
        self.assertEqual(len(versions), 2)
        self.assertEqual([v.sha256 for v in versions if v.is_current], ["a" * 64])

    def test_removed_attachments_are_retained_but_hidden(self):
        now = datetime.now(timezone.utc)
        doc = upsert_notice(self.db, self.raw, now)[0]
        self.db.commit()
        upsert_notice(self.db, {**self.raw, "fileNm": "", "flpthNm": ""}, now)
        self.db.commit()
        self.assertIsNotNone(self.db.get(Document, doc.id).deleted_at)

    def test_zip_child_reuses_original_and_version_in_new_session(self):
        parent = upsert_notice(self.db, self.raw, datetime.now(timezone.utc))[0]
        self.db.commit()
        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"DOCUMENT_STORAGE_PATH": temp}
        ), patch(
            "app.services.notice_collection.extract_notice_document", return_value=True
        ):
            first = _archive_child_document(self.db, parent, "inside.pdf", b"%PDF-data")
            first_id = first.id
            parent_id = parent.id
            self.db.close()
            self.db = Session(
                bind=self.connection,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,
            )
            parent = self.db.get(Document, parent_id)
            with patch.object(Path, "write_bytes") as write:
                again = _archive_child_document(
                    self.db, parent, "inside.pdf", b"%PDF-data"
                )
                write.assert_not_called()
            self.assertEqual(again.id, first_id)
            versions = self.db.scalars(
                select(DocumentVersion).where(DocumentVersion.document_id == first_id)
            ).all()
            self.assertEqual(len(versions), 1)
