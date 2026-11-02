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
        self.assertEqual(set(r.json()["user"]), {"id", "username"})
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
