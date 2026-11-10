import os, unittest, uuid
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session as DBSession
from app.main import app
from app.database import get_engine
from app.dependencies import get_db
from app.models.auth import User, Session
from app.core.security import hash_password
from app.core.auth import token_digest


@unittest.skipUnless(os.getenv("RUN_DB_TESTS") == "1", "Requires local PostgreSQL")
class AuthTests(unittest.TestCase):
    def setUp(self):
        self.conn = get_engine().connect()
        self.tx = self.conn.begin()
        self.username = "auth-" + uuid.uuid4().hex[:16]
        self.uid = self.conn.execute(
            insert(User)
            .values(username=self.username, password_hash=hash_password("secret"))
            .returning(User.id)
        ).scalar_one()

        def db_override():
            with DBSession(
                bind=self.conn,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,
            ) as db:
                yield db

        app.dependency_overrides[get_db] = db_override
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.tx.rollback()
        self.conn.close()

    def login(self, password="secret"):
        return self.client.post(
            "/api/auth/login", json={"username": self.username, "password": password}
        )

    def test_session_and_logout(self):
        self.assertIsNone(self.client.get("/api/auth/me").json()["user"])
        r = self.login()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(set(r.json()["user"]), {"id", "username", "is_admin"})
        self.assertIn("HttpOnly", r.headers["set-cookie"])
        self.assertIn("SameSite=lax", r.headers["set-cookie"])
        token = self.client.cookies.get("docuflow_session")
        stored = self.conn.scalar(
            select(Session.token_hash).where(Session.user_id == self.uid)
        )
        self.assertEqual(stored, token_digest(token))
        self.assertNotEqual(stored, token)
        self.assertEqual(
            self.client.get("/api/auth/me").json()["user"]["username"], self.username
        )
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 204)
        self.assertIsNone(
            self.client.get(
                "/api/auth/me", headers={"Cookie": "docuflow_session=" + token}
            ).json()["user"]
        )

    def test_bad_password_and_inactive(self):
        self.assertEqual(self.login("wrong").status_code, 401)
        self.conn.execute(
            update(User).where(User.id == self.uid).values(is_active=False)
        )
        self.assertEqual(self.login().status_code, 401)

    def test_rotation(self):
        self.login()
        old = self.client.cookies.get("docuflow_session")
        self.login()
        self.assertNotEqual(old, self.client.cookies.get("docuflow_session"))
        self.assertIsNone(
            self.client.get(
                "/api/auth/me", headers={"Cookie": "docuflow_session=" + old}
            ).json()["user"]
        )

    def test_expired(self):
        self.login()
        self.conn.execute(
            update(Session)
            .where(Session.user_id == self.uid)
            .values(
                created_at=datetime.now(timezone.utc) - timedelta(days=2),
                expires_at=datetime.now(timezone.utc) - timedelta(days=1),
            )
        )
        self.assertIsNone(self.client.get("/api/auth/me").json()["user"])

    def test_origin_validation(self):
        for path in ("login", "logout"):
            self.assertEqual(
                self.client.post(
                    "/api/auth/" + path,
                    json={"username": self.username, "password": "secret"},
                    headers={"Origin": "https://untrusted.example"},
                ).status_code,
                403,
            )
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                json={"username": self.username, "password": "secret"},
                headers={"Origin": "http://localhost:5173"},
            ).status_code,
            200,
        )

    def test_rate_limit(self):
        for _ in range(10):
            self.assertEqual(self.login("wrong").status_code, 401)
        self.assertEqual(self.login("wrong").status_code, 429)

    def test_admin_access_control(self):
        self.assertEqual(
            self.client.post("/api/admin/sql", json={"sql": "SELECT 1"}).status_code,
            401,
        )
        for path in ("stats", "users", "documents", "tables", "tables/users"):
            self.assertEqual(self.client.get("/api/admin/" + path).status_code, 401)
        self.login()
        self.assertEqual(
            self.client.post("/api/admin/sql", json={"sql": "SELECT 1"}).status_code,
            403,
        )
        for path in ("stats", "users", "documents", "tables", "tables/users"):
            self.assertEqual(self.client.get("/api/admin/" + path).status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/admin/users", json={"username": "blocked", "password": "test"}
            ).status_code,
            403,
        )

    def make_admin(self):
        self.conn.execute(update(User).where(User.id == self.uid).values(is_admin=True))
        self.assertTrue(self.login().json()["user"]["is_admin"])

    def test_admin_table_browser(self):
        self.make_admin()
        tables = self.client.get("/api/admin/tables")
        self.assertEqual(tables.status_code, 200)
        self.assertIn("users", [table["name"] for table in tables.json()])
        first = self.client.get("/api/admin/tables/users?page_size=1")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.headers["cache-control"], "no-store")
        data = first.json()
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["password_hash"], "[숨김]")
        self.assertTrue(
            next(c for c in data["columns"] if c["name"] == "password_hash")["hidden"]
        )
        second = self.client.get("/api/admin/tables/users?page_size=1&page=2").json()
        self.assertNotEqual(data["items"][0]["id"], second["items"][0]["id"])
        sessions = self.client.get("/api/admin/tables/sessions").json()
        self.assertTrue(all(row["token_hash"] == "[숨김]" for row in sessions["items"]))
        for name in ("unknown_table", "users%22%3BSELECT%201%3B--"):
            self.assertEqual(
                self.client.get("/api/admin/tables/" + name).status_code, 404
            )
        self.assertEqual(
            self.client.get("/api/admin/tables/users?page=0").status_code, 422
        )
        self.assertEqual(
            self.client.get("/api/admin/tables/users?page_size=101").status_code, 422
        )
        self.assertEqual(
            self.client.post(
                "/api/admin/tables/users", json={"username": "changed"}
            ).status_code,
            405,
        )

    def test_admin_create_list_and_login(self):
        self.make_admin()
        username = "created-" + uuid.uuid4().hex[:16]
        created = self.client.post(
            "/api/admin/users",
            json={"username": " " + username + " ", "password": "new-secret"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertFalse(created.json()["is_admin"])
        self.assertNotIn("password_hash", created.json())
        self.assertNotIn("password", created.json())
        users = self.client.get("/api/admin/users")
        self.assertIn(username, [u["username"] for u in users.json()])
        self.assertEqual(users.headers["cache-control"], "no-store")
        stored = self.conn.scalar(
            select(User.password_hash).where(User.username == username)
        )
        self.assertNotEqual(stored, "new-secret")
        self.assertEqual(
            self.client.post(
                "/api/admin/users",
                json={"username": username.upper(), "password": "other"},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/login", json={"username": username, "password": "new-secret"}
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/admin/users").status_code, 403)

    def test_admin_table_search(self):
        self.make_admin()
        prefix = "검색-" + uuid.uuid4().hex[:12]
        secret_marker = "hidden-" + uuid.uuid4().hex
        for suffix in ("Alpha%_'", "Beta"):
            self.conn.execute(
                insert(User).values(
                    username=prefix + suffix, password_hash=secret_marker
                )
            )

        def search(q, **params):
            response = self.client.get(
                "/api/admin/tables/users", params={"q": q, **params}
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        first = search(prefix.upper(), page_size=1)
        self.assertEqual(first["total"], 2)
        self.assertEqual(len(first["items"]), 1)
        second = search(prefix.upper(), page_size=1, page=2)
        self.assertEqual(second["total"], 2)
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])
        self.assertEqual(search(prefix + "alpha%_'")["total"], 1)
        self.assertEqual(search(secret_marker)["total"], 0)
        self.assertEqual(search("' OR 1=1 --")["total"], 0)
        self.assertEqual(search("missing-" + uuid.uuid4().hex)["items"], [])
        all_rows = self.client.get("/api/admin/tables/users").json()["total"]
        self.assertEqual(search("   ")["total"], all_rows)
        self.assertEqual(
            self.client.get(
                "/api/admin/tables/users", params={"q": "x" * 201}
            ).status_code,
            422,
        )
        # Search must use the full value, even beyond the 1,000-character preview.
        from app.models import Announcement

        marker = "tail-" + uuid.uuid4().hex
        self.conn.execute(
            insert(Announcement).values(
                id=marker, title="검색 테스트", description="x" * 1001 + marker
            )
        )
        matched = self.client.get(
            "/api/admin/tables/announcements", params={"q": "x" * 10 + marker}
        ).json()
        self.assertEqual(matched["total"], 1)
        self.assertEqual(len(matched["items"][0]["description"]), 1000)

    def test_admin_stats_documents_validation_and_origin(self):
        self.make_admin()
        result = self.client.get("/api/admin/stats")
        self.assertEqual(result.status_code, 200)
        stats = result.json()
        self.assertEqual(
            stats["documents"],
            stats["announcement_documents"]
            + stats["uploaded_documents"]
            + stats["generated_documents"],
        )
        docs = self.client.get("/api/admin/documents?page_size=2").json()
        self.assertEqual(docs["total"], stats["documents"])
        self.assertLessEqual(len(docs["items"]), 2)
        self.assertEqual(
            self.client.get("/api/admin/documents?page=0").status_code, 422
        )
        for payload in (
            {"username": " ", "password": "secret"},
            {"username": "test", "password": ""},
            {"username": "test", "password": "secret", "is_admin": True},
        ):
            self.assertEqual(
                self.client.post("/api/admin/users", json=payload).status_code, 422
            )
        self.assertEqual(
            self.client.post(
                "/api/admin/users",
                json={"username": "test", "password": "secret"},
                headers={"Origin": "https://untrusted.example"},
            ).status_code,
            403,
        )

    def test_admin_table_sorting(self):
        from app.models import Announcement
        from datetime import date

        self.make_admin()
        prefix = "sort-" + uuid.uuid4().hex[:12]
        for index, views in enumerate((100, 2, 10)):
            self.conn.execute(
                insert(Announcement).values(
                    id=f"{prefix}-{index}",
                    title=prefix,
                    views=views,
                    created_at=datetime(2026, 1, index + 1, tzinfo=timezone.utc),
                    apply_end=None if index == 0 else date(2026, 1, index),
                )
            )

        def rows(sort_by, sort_dir="asc", **params):
            response = self.client.get(
                "/api/admin/tables/announcements",
                params={
                    "q": prefix,
                    "sort_by": sort_by,
                    "sort_dir": sort_dir,
                    **params,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["total"], 3)
            return response.json()["items"]

        self.assertEqual([r["views"] for r in rows("views")], ["2", "10", "100"])
        self.assertEqual(
            [r["views"] for r in rows("views", "desc")], ["100", "10", "2"]
        )
        self.assertEqual(
            [r["id"] for r in rows("created_at", "desc")],
            [f"{prefix}-{i}" for i in (2, 1, 0)],
        )
        self.assertEqual(
            [r["id"] for r in rows("created_at")], [f"{prefix}-{i}" for i in (0, 1, 2)]
        )
        self.assertIsNone(rows("apply_end")[-1]["apply_end"])
        self.assertIsNone(rows("apply_end", "desc")[-1]["apply_end"])
        self.assertEqual(rows("views", page_size=1, page=2)[0]["views"], "10")
        # Equal values use the primary key as a stable secondary order.
        self.assertEqual(rows("title", page_size=1, page=2)[0]["id"], f"{prefix}-1")
        for column in ("missing", "raw_payload", "views; DROP TABLE users;--"):
            self.assertEqual(
                self.client.get(
                    "/api/admin/tables/announcements", params={"sort_by": column}
                ).status_code,
                400,
            )
        self.assertEqual(
            self.client.get(
                "/api/admin/tables/users", params={"sort_by": "password_hash"}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                "/api/admin/tables/users", params={"sort_dir": "invalid"}
            ).status_code,
            422,
        )
        columns = self.client.get("/api/admin/tables/users").json()["columns"]
        self.assertTrue(
            next(c for c in columns if c["name"] == "created_at")["sortable"]
        )
        self.assertFalse(
            next(c for c in columns if c["name"] == "password_hash")["sortable"]
        )

    def test_admin_document_search_filters_and_sort(self):
        from app.models import Announcement, Document, Folder

        self.make_admin()
        marker = "docs-" + uuid.uuid4().hex[:12]
        self.conn.execute(
            insert(Announcement).values(id=marker, title=marker + " 연결공고")
        )
        folder = self.conn.scalar(
            select(Folder.id).where(
                Folder.owner_id == self.uid, Folder.parent_id.is_(None)
            )
        )
        kinds = (
            "announcement",
            "announcement",
            "announcement",
            "user_upload",
            "generated",
            "announcement",
        )
        states = ("completed", "failed", "pending", None, None, "completed")
        for index, (kind, state) in enumerate(zip(kinds, states)):
            values = dict(
                name=marker + (" %_Literal" if index == 0 else f"-{index}"),
                relative_path=f"fixture-{index}.pdf",
                source_type=kind,
                download_status=state,
                created_at=datetime(2026, 1, index + 1, tzinfo=timezone.utc),
            )
            if kind == "announcement":
                values["announcement_id"] = marker
            else:
                values.update(owner_id=self.uid, folder_id=folder)
            if index == 5:
                values["deleted_at"] = datetime.now(timezone.utc)
            self.conn.execute(insert(Document).values(**values))

        def docs(**params):
            response = self.client.get(
                "/api/admin/documents", params={"q": marker, **params}
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        self.assertEqual(docs()["total"], 5)
        self.assertEqual(docs(q=marker.upper())["total"], 5)
        self.assertEqual(docs(q="%_literal")["total"], 1)
        self.assertEqual(docs(q="' OR 1=1 --")["total"], 0)
        self.assertEqual(docs(q=marker + " 연결공고")["total"], 3)
        self.assertEqual(docs(q=self.username, source_type="user_upload")["total"], 1)
        self.assertEqual(docs(source_type="announcement")["total"], 3)
        self.assertEqual(docs(source_type="generated")["total"], 1)
        self.assertEqual(docs(download_status="none")["total"], 2)
        for state in ("completed", "failed", "pending"):
            self.assertEqual(
                docs(source_type="announcement", download_status=state)["total"], 1
            )
        self.assertEqual(
            docs(source_type="generated", download_status="failed")["items"], []
        )
        asc = docs(sort_by="created_at", sort_dir="asc")["items"]
        desc = docs()["items"]
        self.assertEqual(
            [r["id"] for r in asc], list(reversed([r["id"] for r in desc]))
        )
        self.assertEqual(
            docs(sort_by="created_at", sort_dir="asc", page_size=2, page=2)["items"][0][
                "id"
            ],
            asc[2]["id"],
        )
        names = docs(sort_by="name", sort_dir="asc")["items"]
        self.assertEqual(
            [r["name"] for r in names if "Literal" not in r["name"]],
            [f"{marker}-{i}" for i in range(1, 5)],
        )
        self.assertEqual(
            [r["id"] for r in names],
            list(
                reversed(
                    [r["id"] for r in docs(sort_by="name", sort_dir="desc")["items"]]
                )
            ),
        )
        for column in ("source_type", "download_status", "owner"):
            self.assertEqual(len(docs(sort_by=column)["items"]), 5)
        self.assertIsNone(
            docs(sort_by="download_status", sort_dir="desc")["items"][-1][
                "download_status"
            ]
        )
        for params in (
            {"source_type": "invalid"},
            {"download_status": "invalid"},
            {"sort_by": "password_hash"},
            {"sort_dir": "bad"},
            {"q": "x" * 201},
        ):
            self.assertEqual(
                self.client.get("/api/admin/documents", params=params).status_code, 422
            )

    def test_admin_sql_console(self):
        self.make_admin()

        def execute(query):
            return self.client.post("/api/admin/sql", json={"sql": query})

        result = execute("SELECT 2 AS value, NULL AS empty, '한글;내용' AS value;")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(result.json()["columns"], ["value", "empty", "value"])
        self.assertEqual(result.json()["rows"], [["2", None, "한글;내용"]])
        joined = execute(
            "WITH docs AS (SELECT * FROM documents WHERE deleted_at IS NULL) SELECT a.id, count(d.id) FROM announcements a LEFT JOIN docs d ON a.id=d.announcement_id GROUP BY a.id LIMIT 2"
        )
        self.assertEqual(joined.status_code, 200, joined.text)
        self.assertEqual(execute("SELECT * FROM users WHERE false").json()["rows"], [])
        large = execute("SELECT generate_series(1, 600) AS n").json()
        self.assertEqual(large["row_count"], 500)
        self.assertTrue(large["limited"])
        clipped = execute("SELECT repeat('x', 4000)").json()
        self.assertTrue(clipped["clipped"])
        self.assertEqual(len(clipped["rows"][0][0]), 2001)
        for query in (
            "SELECT password_hash FROM users",
            "SELECT token_hash FROM sessions",
            "SELECT * FROM public.users",
            "SELECT passwd FROM pg_shadow",
            "DELETE FROM users",
            "DROP TABLE users",
            "SET ROLE postgres",
            "WITH changed AS (DELETE FROM users RETURNING id) SELECT * FROM changed",
            "SELECT 1; SELECT 2",
            "SELECT * FROM missing_table",
            "   ",
            "SELECT pg_read_file('postgresql.conf')",
        ):
            self.assertEqual(execute(query).status_code, 400, query)
        timed = execute("SELECT pg_sleep(6)")
        self.assertEqual(timed.status_code, 408, timed.text)
        self.assertEqual(execute("SELECT count(*) FROM users").status_code, 200)
        self.assertEqual(execute("x" * 10001).status_code, 422)
        self.assertEqual(
            self.client.post(
                "/api/admin/sql",
                json={"sql": "SELECT 1"},
                headers={"Origin": "https://untrusted.example"},
            ).status_code,
            403,
        )
