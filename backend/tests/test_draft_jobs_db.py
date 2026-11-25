"""Background draft jobs against PostgreSQL: queue, run, cancel, recover."""
import os
import sys
import unittest
import unittest.mock
import uuid
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@unittest.skipUnless(os.getenv("RUN_DB_TESTS") == "1", "Requires local PostgreSQL")
class DraftJobDatabaseTests(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import insert
        from app.database import get_session_factory
        from app.models import AgentConversation, AgentConversationMessage, Announcement, User

        self.factory = get_session_factory()
        self.user_id = uuid.uuid4()
        self.notice = "DRAFT_JOB_TEST_" + uuid.uuid4().hex
        with self.factory() as db:
            db.execute(insert(User).values(id=self.user_id, username="draft-" + self.user_id.hex,
                                           password_hash="test-hash-only"))
            db.execute(insert(Announcement).values(id=self.notice, title="Draft job test"))
            conversation = AgentConversation(owner_id=self.user_id, announcement_id=self.notice)
            db.add(conversation)
            db.flush()
            self.conversation_id = conversation.id
            db.commit()
        self.messages = AgentConversationMessage

    def tearDown(self):
        from sqlalchemy import delete
        from app.models import AgentRun, Announcement, User

        with self.factory() as db:
            db.execute(delete(AgentRun).where(AgentRun.owner_id == self.user_id))
            db.execute(delete(User).where(User.id == self.user_id))
            db.execute(delete(Announcement).where(Announcement.id == self.notice))
            db.commit()

    def turn(self):
        """A chat turn as the chat route stores it: request plus the queued reply."""
        from app.services.llm.contracts import AgentContext
        from app.services.llm.draft_jobs import reply_message_id, submit_draft_job
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput

        request_id = uuid.uuid4()
        context = AgentContext(user_id=self.user_id, announcement_id=self.notice,
                               conversation_id=self.conversation_id, request_id=request_id,
                               background_drafts=True)
        answer, interaction = submit_draft_job(context, CreateDraftInput(instruction="초안 작성해줘"))
        with self.factory() as db:
            db.add(self.messages(conversation_id=self.conversation_id, client_message_id=request_id,
                                 role="user", content="초안 작성해줘"))
            db.add(self.messages(conversation_id=self.conversation_id,
                                 client_message_id=reply_message_id(self.conversation_id, request_id),
                                 role="assistant", content=answer, interaction=interaction))
            db.commit()
        return context, answer, interaction

    def reply(self, context):
        from sqlalchemy import select
        from app.services.llm.draft_jobs import reply_message_id

        with self.factory() as db:
            return db.scalar(select(self.messages).where(
                self.messages.conversation_id == self.conversation_id,
                self.messages.client_message_id == reply_message_id(self.conversation_id, context.request_id)))

    def run_row(self, job_id):
        from app.models import AgentRun

        with self.factory() as db:
            return db.get(AgentRun, uuid.UUID(job_id))

    def test_queue_run_and_replace_reply(self):
        from app.services.draft_job_worker import work_once
        from app.services.llm.draft_jobs import BUSY, STARTED, job_progress, submit_draft_job
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput

        context, answer, interaction = self.turn()
        self.assertEqual(answer, STARTED)
        self.assertEqual(interaction["type"], "draft_job")
        # A retried turn gets the same job; another draft in this chat waits.
        self.assertEqual(submit_draft_job(context, CreateDraftInput(instruction="x"))[1], interaction)
        other = context.model_copy(update={"request_id": uuid.uuid4()})
        self.assertEqual(submit_draft_job(other, CreateDraftInput(instruction="x")), (BUSY, None))

        def runner(state):
            from app.services.chat_progress import report_progress
            self.assertEqual(state["attempts"], 1)
            report_progress("초안 항목 생성 중", completed=2, total=5)
            with self.factory() as db:
                progress = job_progress(db, self.user_id, self.notice, uuid.UUID(interaction["jobId"]))
            self.assertEqual((progress["completed"], progress["total"]), (2, 5))
            return "신청서 초안을 저장했습니다.", {"type": "draft_review", "groups": []}

        self.assertTrue(work_once(self.factory, runner))
        message = self.reply(context)
        self.assertEqual(message.content, "신청서 초안을 저장했습니다.")
        self.assertEqual(message.interaction["type"], "draft_review")
        self.assertEqual(self.run_row(interaction["jobId"]).status, "completed")
        with self.factory() as db:
            self.assertEqual(job_progress(db, self.user_id, self.notice, uuid.UUID(interaction["jobId"]))["status"],
                             "completed")
            self.assertIsNone(job_progress(db, uuid.uuid4(), self.notice, uuid.UUID(interaction["jobId"])))

    def test_failure_replaces_reply_with_error(self):
        from app.services.draft_job_worker import work_once
        from app.services.llm.draft_jobs import FAILED

        context, _, interaction = self.turn()

        def runner(state):
            raise RuntimeError("model down")

        self.assertTrue(work_once(self.factory, runner))
        message = self.reply(context)
        self.assertEqual(message.content, FAILED)
        self.assertIsNone(message.interaction)
        self.assertEqual(self.run_row(interaction["jobId"]).status, "failed")

    def test_cancelled_turn_is_not_run(self):
        from app.services.draft_job_worker import work_once
        from app.services.llm.draft_jobs import CANCELLED, cancel_for_request

        context, _, interaction = self.turn()
        with self.factory() as db:
            cancel_for_request(db, self.user_id, context.request_id)
            db.commit()
        runner = unittest.mock.Mock()
        self.assertTrue(work_once(self.factory, runner))
        runner.assert_not_called()
        self.assertEqual(self.reply(context).content, CANCELLED)
        self.assertEqual(self.run_row(interaction["jobId"]).status, "cancelled")

    def test_recover_requeues_once_then_fails(self):
        from app.models import AgentRun
        from app.services.draft_job_worker import MAX_ATTEMPTS, recover
        from app.services.llm.draft_jobs import FAILED, now

        context, _, interaction = self.turn()
        job_id = uuid.UUID(interaction["jobId"])

        def crash(attempts):
            with self.factory() as db:
                run = db.get(AgentRun, job_id)
                run.status, run.locked_by, run.lease_expires_at = "running", "dead-worker", now()
                run.state = {**run.state, "attempts": attempts}
                db.commit()

        crash(1)
        recover(self.factory)
        self.assertEqual(self.run_row(interaction["jobId"]).status, "queued")
        crash(MAX_ATTEMPTS)
        recover(self.factory)
        self.assertEqual(self.run_row(interaction["jobId"]).status, "failed")
        self.assertEqual(self.reply(context).content, FAILED)


if __name__ == "__main__":
    unittest.main()
