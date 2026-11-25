"""Agent graph routing and background draft jobs (no model server, no database)."""
import json
import sys
import typing
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.llm.agent import (
    INTENT_NODES, AgentLLM, AgentMessage, RequestIntent, route_by_intent,
)
from app.services.llm.contracts import AgentContext, ToolResult
from app.services.llm.tools import AgentTool


def context(**update):
    return AgentContext(
        user_id=uuid4(), announcement_id="notice", conversation_id=uuid4(),
        request_id=uuid4(), **update,
    )


class RouteByIntentTests(unittest.TestCase):
    def test_every_intent_has_a_graph_node(self):
        intents = typing.get_args(RequestIntent.model_fields["intent"].annotation)
        for intent in intents:
            with self.subTest(intent=intent):
                self.assertIn(route_by_intent(intent), INTENT_NODES)

    def test_branches(self):
        self.assertEqual(route_by_intent("draft_create"), "draft_create")
        # Draft follow-ups arrive as "other" and pass through the draft node.
        self.assertEqual(route_by_intent("other"), "draft_create")
        self.assertEqual(route_by_intent("draft_edit"), "draft_edit")
        self.assertEqual(route_by_intent("uploaded_document_edit"), "uploaded_edit")
        self.assertEqual(route_by_intent("company_search"), "read_server")
        self.assertEqual(route_by_intent("eligibility_check"), "read_server")
        self.assertEqual(route_by_intent("conversation"), "conversation")
        self.assertEqual(route_by_intent("capabilities"), "capabilities")
        self.assertEqual(route_by_intent("unknown"), "general")


class BackgroundDraftTests(unittest.TestCase):
    def run_draft(self, scope):
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput

        self.draft = Mock(return_value=ToolResult(status="success", data={"draft_id": str(uuid4())}))
        tools = (AgentTool("create_document_draft", "test", CreateDraftInput, self.draft, scope),)

        def respond(request):
            return httpx.Response(200, json={"done": True, "message": {
                "role": "assistant",
                "content": json.dumps({"intent": "draft_create", "query": None}),
            }})

        real_client = httpx.AsyncClient
        with patch("app.services.llm.agent.httpx.AsyncClient", side_effect=lambda **kwargs:
                   real_client(**kwargs, transport=httpx.MockTransport(respond))):
            return AgentLLM("model", "http://localhost:11434", 8192, 0, 5, 512).chat(
                [AgentMessage(role="user", content="신청서 초안을 작성해줘")], tools=tools)

    def test_chat_turn_queues_draft_instead_of_running_it(self):
        form_id = uuid4()
        submit = Mock(return_value=("started", {"type": "draft_job", "jobId": "job"}))
        with patch("app.services.llm.draft_jobs.submit_draft_job", submit):
            answer = self.run_draft(context(background_drafts=True, selected_draft_form_id=form_id))
        self.draft.assert_not_called()
        self.assertEqual(answer, "started")
        self.assertEqual(answer.interaction, {"type": "draft_job", "jobId": "job"})
        scope, arguments = submit.call_args.args
        self.assertTrue(scope.background_drafts)
        self.assertEqual(arguments.form_document_id, form_id)
        self.assertEqual(arguments.instruction, "신청서 초안을 작성해줘")

    def test_without_background_flag_draft_runs_inline(self):
        with patch("app.services.llm.draft_jobs.submit_draft_job") as submit:
            answer = self.run_draft(context())
        submit.assert_not_called()
        self.draft.assert_called_once()
        self.assertEqual(answer.interaction["type"], "draft_review")


class DraftWorkerTests(unittest.TestCase):
    def test_worker_runs_stored_job_inline_and_formats_the_reply(self):
        from app.services import draft_job_worker
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput

        stored = context(background_drafts=True)
        arguments = CreateDraftInput(instruction="초안 작성", form_document_id=None)
        tool = Mock()
        tool.execute.return_value = ToolResult(
            status="needs_input",
            data={"form_candidates": [{"name": "a.hwp", "document_id": str(uuid4())},
                                      {"name": "b.hwp", "document_id": str(uuid4())}]},
            missing_information=["양식을 선택해 주세요."],
        ).model_dump_json()
        with patch("app.services.llm.ljh.doc_draft_tool.build_create_draft_tool", return_value=tool) as build:
            answer, interaction = draft_job_worker.run_draft({
                "context": stored.model_dump(mode="json"),
                "arguments": arguments.model_dump(mode="json"),
            })
        rebuilt = build.call_args.args[0]
        self.assertFalse(rebuilt.background_drafts)
        self.assertEqual(rebuilt.request_id, stored.request_id)
        self.assertEqual(interaction["type"], "draft_question")
        self.assertEqual(interaction["instruction"], "초안 작성")
        self.assertIn("a.hwp", answer)


class DraftJobProgressTests(unittest.TestCase):
    def progress(self, **run):
        from app.services.llm import draft_jobs

        row = SimpleNamespace(state={"announcement_id": "notice", **run.pop("state", {})}, **run)
        db = SimpleNamespace(scalar=lambda query: row)
        return draft_jobs.job_progress(db, uuid4(), "notice", uuid4())

    def test_status_mapping(self):
        self.assertEqual(self.progress(status="queued")["status"], "running")
        running = self.progress(status="running", state={"progress": {"stage": "초안 항목 생성 중", "completed": 3, "total": 10}})
        self.assertEqual((running["stage"], running["completed"], running["total"]), ("초안 항목 생성 중", 3, 10))
        self.assertEqual(self.progress(status="completed")["status"], "completed")
        self.assertEqual(self.progress(status="failed")["status"], "failed")

    def test_other_notice_is_hidden(self):
        from app.services.llm import draft_jobs

        row = SimpleNamespace(state={"announcement_id": "other"}, status="running")
        self.assertIsNone(draft_jobs.job_progress(SimpleNamespace(scalar=lambda q: row), uuid4(), "notice", uuid4()))


if __name__ == "__main__":
    unittest.main()
