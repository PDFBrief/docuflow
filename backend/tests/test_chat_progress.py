import asyncio
import unittest
from unittest.mock import Mock
from types import SimpleNamespace
from uuid import uuid4

from fastapi import Response
from app.services.chat_progress import progress_reporter, report_progress


class ProgressContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_requests_and_threads_keep_their_reporter(self):
        async def request(label):
            events = []
            token = progress_reporter.set(lambda stage, **counts: events.append((stage, counts)))
            try:
                await asyncio.to_thread(report_progress, label, completed=2, total=5)
                await asyncio.sleep(0)
                report_progress(label + " done")
            finally:
                progress_reporter.reset(token)
            return events

        first, second = await asyncio.gather(request("first"), request("second"))
        self.assertEqual([e[0] for e in first], ["first", "first done"])
        self.assertEqual([e[0] for e in second], ["second", "second done"])
        self.assertIsNone(progress_reporter.get())

    def test_reporting_failure_does_not_abort_generation(self):
        token = progress_reporter.set(Mock(side_effect=RuntimeError("database unavailable")))
        try:
            with self.assertLogs("app.services.chat_progress", level="ERROR"):
                report_progress("generating")
        finally:
            progress_reporter.reset(token)


class ProgressEndpointTests(unittest.TestCase):
    def test_lookup_is_scoped_to_owner_notice_request_and_user_role(self):
        from app.routers.chat import chat_progress
        db = Mock()
        db.scalar.return_value = SimpleNamespace(interaction={"progress": {"stage": "문서 반영 중", "status": "running"}})
        owner, request_id = uuid4(), uuid4()
        response = Response()
        result = chat_progress("NOTICE", request_id, response, SimpleNamespace(id=owner), db)
        self.assertEqual(result["stage"], "문서 반영 중")
        params = db.scalar.call_args.args[0].compile().params.values()
        for expected in (owner, "NOTICE", request_id, "user"):
            self.assertIn(expected, params)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_unknown_request_does_not_expose_another_request(self):
        from app.routers.chat import chat_progress
        db = Mock()
        db.scalar.return_value = None
        self.assertEqual(chat_progress("NOTICE", uuid4(), Response(), SimpleNamespace(id=uuid4()), db),
                         {"stage": "요청 접수 중", "status": "running"})
