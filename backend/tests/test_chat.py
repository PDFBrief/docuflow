import os, unittest, uuid
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace
from fastapi.testclient import TestClient
from sqlalchemy import insert
from sqlalchemy.orm import Session
from app.database import get_engine
from app.dependencies import get_db, get_current_user
from app.main import app
from app.models import User, Announcement


class ChatHistoryContextTests(unittest.TestCase):
    def test_current_message_is_unchanged_and_old_claims_are_marked(self):
        from app.routers.chat import build_model_messages
        current = "회사정보 A에서 다시 검색해줘" * 100
        recent = [SimpleNamespace(id=3, role="user", content=current),
                  SimpleNamespace(id=2, role="assistant", content="A가 준비되지 않았습니다."),
                  SimpleNamespace(id=1, role="user", content="지난번 검색" * 300)]
        messages = build_model_messages(recent, 3)
        self.assertEqual(messages[-1].content, current)
        self.assertIn("현재 DB 상태나 최신 조회 결과의 근거가 아닙니다", messages[1].content)
        self.assertIn("이전 사용자 요청", messages[0].content)
        self.assertEqual(recent[1].content, "A가 준비되지 않았습니다.")


@unittest.skipUnless(os.getenv("RUN_DB_TESTS") == "1", "Requires local PostgreSQL")
class ChatTests(unittest.TestCase):
    def setUp(self):
        self.model_patch = patch("app.routers.chat.get_agent_llm")
        self.model = self.model_patch.start().return_value
        self.model.achat = AsyncMock(return_value="테스트 답변")
        self.addCleanup(self.model_patch.stop)
        self.conn = get_engine().connect()
        self.tx = self.conn.begin()
        self.users = [uuid.uuid4(), uuid.uuid4()]
        for ident in self.users:
            self.conn.execute(
                insert(User).values(
                    id=ident,
                    username="chat-" + ident.hex,
                    password_hash="test-hash-only",
                )
            )
        self.notices = ["CHAT_TEST_" + uuid.uuid4().hex for _ in range(2)]
        for ident in self.notices:
            self.conn.execute(
                insert(Announcement).values(id=ident, title="Chat integration test")
            )

        def db_override():
            with Session(
                bind=self.conn,
                join_transaction_mode="create_savepoint",
                expire_on_commit=False,
            ) as db:
                yield db

        app.dependency_overrides[get_db] = db_override
        self.owner = self.users[0]
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=self.owner
        )
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        app.dependency_overrides.clear()
        self.tx.rollback()
        self.conn.close()

    def path(self, index=0):
        return "/api/notices/" + self.notices[index] + "/chat/messages"

    def send(self, content="test message", index=0, client_id=None):
        return self.client.post(
            self.path(index),
            json={
                "content": content,
                "clientMessageId": client_id or str(uuid.uuid4()),
            },
        )

    def test_history_isolated_by_user_and_notice(self):
        message = self.send("only A for user1")
        self.assertEqual(message.status_code, 200)
        self.assertEqual(len(self.client.get(self.path()).json()["messages"]), 2)
        self.assertEqual(self.client.get(self.path(1)).json()["messages"], [])
        self.owner = self.users[1]
        self.assertEqual(self.client.get(self.path()).json()["messages"], [])
        self.send("only A for user2")
        self.owner = self.users[0]
        history = self.client.get(self.path()).json()
        self.assertEqual(
            [m["content"] for m in history["messages"] if m["role"] == "user"],
            ["only A for user1"],
        )
        self.assertTrue(history["agentAvailable"])

    def test_idempotency_and_conflicting_retry(self):
        key = str(uuid.uuid4())
        first = self.send(client_id=key).json()
        self.assertEqual(self.send(client_id=key).json()["id"], first["id"])
        self.assertEqual(self.send("changed", client_id=key).status_code, 409)
        self.model.achat.assert_awaited_once()
        tool = self.model.achat.call_args.kwargs["tools"][0]
        self.assertEqual(tool.context.user_id, self.owner)
        self.assertEqual(tool.context.announcement_id, self.notices[0])
        self.assertEqual(str(tool.context.request_id), key)
        self.assertEqual(
            str(tool.context.conversation_id),
            self.client.get(self.path()).json()["conversationId"],
        )
        self.assertEqual(first["assistantMessage"]["role"], "assistant")
        self.assertEqual(len(self.client.get(self.path()).json()["messages"]), 2)

    def test_draft_review_details_survive_history_and_are_not_cut_at_20000(self):
        from app.services.llm.agent import DraftCreationReply

        detail = "상세 확인 " * 4000
        interaction = {"type": "draft_review", "groups": [{
            "category": "analysis", "items": [{"fieldLabel": None, "message": detail}],
        }]}
        self.model.achat.return_value = DraftCreationReply("초안을 저장했습니다.", interaction)
        reply = self.send().json()["assistantMessage"]
        self.assertEqual(reply["content"], "초안을 저장했습니다.")
        self.assertEqual(reply["interaction"], interaction)
        restored = self.client.get(self.path()).json()["messages"][-1]
        self.assertEqual(restored["interaction"], interaction)
        self.owner = self.users[1]
        self.assertEqual(self.client.get(self.path()).json()["messages"], [])

    def test_attachment_reference_survives_long_message_and_history(self):
        reference = f"첨부파일: 신청서.docx\n문서 ID: {uuid.uuid4()} / 버전 ID: {uuid.uuid4()}"
        content = "신청서 작성 요청 " * 200 + "\n" + reference
        response = self.send(content)
        self.assertEqual(response.status_code, 200)
        sent = self.model.achat.call_args.args[0]
        self.assertEqual(sent[-1].content, content)
        history = self.client.get(self.path()).json()["messages"]
        self.assertEqual(history[0]["content"], content)

    def test_pagination_and_no_cache(self):
        for index in range(4):
            self.send(str(index))
        r = self.client.get(self.path() + "?limit=4")
        history = r.json()
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(
            [m["content"] for m in history["messages"] if m["role"] == "user"],
            ["2", "3"],
        )
        self.assertTrue(history["hasMore"])
        older = self.client.get(
            self.path() + "?limit=4&before=" + history["messages"][0]["id"]
        ).json()
        self.assertEqual(
            [m["content"] for m in older["messages"] if m["role"] == "user"], ["0", "1"]
        )
        self.assertFalse(older["hasMore"])

    def test_failed_generation_can_retry_without_duplicate_user_message(self):
        key = str(uuid.uuid4())
        self.model.achat.side_effect = RuntimeError("model unavailable")
        self.assertEqual(self.send(client_id=key).status_code, 503)
        self.assertEqual(len(self.client.get(self.path()).json()["messages"]), 1)
        self.model.achat.side_effect = None
        self.assertEqual(self.send(client_id=key).status_code, 200)
        self.assertEqual(len(self.client.get(self.path()).json()["messages"]), 2)

    def test_delete_exact_pair_and_restore_history(self):
        first = self.send("first").json()
        second = self.send("second").json()
        self.assertEqual(first["turnId"], first["assistantMessage"]["turnId"])
        path = self.path().replace("/messages", "/turns/" + first["turnId"])
        self.assertEqual(self.client.delete(path).status_code, 204)
        remaining = self.client.get(self.path()).json()["messages"]
        self.assertEqual(
            [m["id"] for m in remaining],
            [second["id"], second["assistantMessage"]["id"]],
        )
        self.assertEqual(self.client.delete(path).status_code, 404)

    def test_delete_pair_ownership_notice_and_origin(self):
        first = self.send().json()
        path = self.path().replace("/messages", "/turns/" + first["turnId"])
        self.assertEqual(
            self.client.delete(
                path, headers={"Origin": "https://untrusted.example"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(
                path.replace(self.notices[0], self.notices[1])
            ).status_code,
            404,
        )
        self.owner = self.users[1]
        self.assertEqual(self.client.delete(path).status_code, 404)
        self.owner = self.users[0]
        self.assertEqual(len(self.client.get(self.path()).json()["messages"]), 2)
        del app.dependency_overrides[get_current_user]
        self.assertEqual(self.client.delete(path).status_code, 401)

    def test_auth_origin_and_validation(self):
        self.assertEqual(self.send("   ").status_code, 422)
        self.assertEqual(self.send("x" * 20001).status_code, 422)
        self.assertEqual(
            self.client.post(
                self.path(),
                json={
                    "content": "x",
                    "clientMessageId": str(uuid.uuid4()),
                    "owner_id": str(self.users[1]),
                },
            ).status_code,
            422,
        )
        self.assertEqual(
            self.client.post(
                self.path(),
                json={"content": "x", "clientMessageId": str(uuid.uuid4())},
                headers={"Origin": "https://untrusted.example"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get("/api/notices/DOES_NOT_EXIST/chat/messages").status_code,
            404,
        )
        del app.dependency_overrides[get_current_user]
        self.assertEqual(self.client.get(self.path()).status_code, 401)
        self.assertEqual(self.send().status_code, 401)
