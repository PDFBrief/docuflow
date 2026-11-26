import sys
import os
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.llm.agent import AgentLLM, AgentMessage, RequestIntent, is_greeting_only, route_information_request
from app.core.config import embedding_device, is_vultr_gpu, ollama_gpu_layers
from app.services.llm.tools import (
    AgentTool,
    HealthCheckInput,
    check_ollama_health,
    get_agent_tools,
)
from pydantic import BaseModel, ConfigDict, ValidationError
from uuid import uuid4
from app.services.llm.contracts import AgentContext, ToolResult, ToolFailure, ToolInput


class ModelRuntimeTests(unittest.TestCase):
    def test_local_keeps_each_existing_gpu_setting(self):
        with patch.dict(
            os.environ,
            {
                "LLM_GPU_LAYERS": "12",
                "AGENT_GPU_LAYERS": "7",
                "SUMMARY_EMBEDDING_GPU_LAYERS": "3",
                "VULTR_LLM_GPU_LAYERS": "99",
            },
            clear=True,
        ):
            self.assertFalse(is_vultr_gpu())
            self.assertEqual(embedding_device(), "cpu")
            self.assertEqual(ollama_gpu_layers("LLM_GPU_LAYERS"), 12)
            self.assertEqual(ollama_gpu_layers("AGENT_GPU_LAYERS"), 7)
            self.assertEqual(ollama_gpu_layers("SUMMARY_EMBEDDING_GPU_LAYERS"), 3)

    def test_local_defaults_are_unchanged(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ollama_gpu_layers("LLM_GPU_LAYERS"), 0)

    def test_vultr_uses_cuda_and_separate_layer_overrides(self):
        with patch.dict(
            os.environ,
            {
                "MODEL_RUNTIME": "vultr-gpu",
                "LLM_GPU_LAYERS": "0",
                "VULTR_AGENT_GPU_LAYERS": "20",
            },
            clear=True,
        ):
            self.assertEqual(embedding_device(), "cuda:0")
            self.assertEqual(ollama_gpu_layers("LLM_GPU_LAYERS"), 99)
            self.assertEqual(ollama_gpu_layers("AGENT_GPU_LAYERS"), 20)
            self.assertEqual(ollama_gpu_layers("SUMMARY_EMBEDDING_GPU_LAYERS"), 99)


class AgentLLMTests(unittest.TestCase):
    def test_greeting_excludes_notice_and_old_report_from_model_request(self):
        captured = []

        def handle(request):
            captured.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "message": {"role": "assistant", "content": "안녕하세요."},
                },
            )

        real_client = httpx.AsyncClient
        with patch(
            "app.services.llm.agent.httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(handle)
            ),
        ):
            AgentLLM("qwen3:1.7b", "http://localhost:11434", 2048, 0, 30, 512).chat(
                [
                    AgentMessage(role="user", content="요약해줘"),
                    AgentMessage(role="assistant", content="과거 공고 분석"),
                    AgentMessage(role="user", content="ㅎㅇ"),
                ],
                context="비교용 공고 본문",
            )
        self.assertEqual(len(captured[0]["messages"]), 2)
        self.assertNotIn("tools", captured[0])
        self.assertEqual(captured[0]["messages"][-1]["content"], "ㅎㅇ")
        self.assertNotIn("공고 본문", json.dumps(captured[0], ensure_ascii=False))
        self.assertNotIn("과거 공고 분석", json.dumps(captured[0], ensure_ascii=False))

    def test_greeting_with_request_is_not_stripped(self):
        for content in ["ㅎㅇ", "안녕!", "hi", "안녕하세요 ㅎㅎ"]:
            self.assertTrue(is_greeting_only(content))
        for content in ["ㅎㅇ 공고 요약해줘", "안녕, 지원 대상 알려줘", "신청 조건은?"]:
            self.assertFalse(is_greeting_only(content))

    def call_with(self, body=None, status=200, error=None):
        def handle(request):
            if error:
                raise error
            return httpx.Response(status, json=body)

        real_client = httpx.AsyncClient
        client = AgentLLM("qwen3:1.7b", "http://localhost:11434", 2048, 0, 30, 512)
        with patch(
            "app.services.llm.agent.httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(handle)
            ),
        ):
            return client.chat([AgentMessage(role="user", content="안녕하세요")])

    def test_answer(self):
        self.assertEqual(
            self.call_with(
                {
                    "done": True,
                    "message": {"role": "assistant", "content": " 안녕하세요 "},
                }
            ),
            "안녕하세요",
        )

    def test_invalid_response(self):
        for body in [
            [],
            {"error": "failure"},
            {"done": False},
            {"done": True, "message": {"role": "assistant", "content": " "}},
        ]:
            with self.subTest(body=body), self.assertRaises(RuntimeError):
                self.call_with(body)

    def test_http_failure(self):
        with self.assertRaises(httpx.HTTPStatusError):
            self.call_with({"error": "model not found"}, status=404)

    def test_timeout(self):
        with self.assertRaises(httpx.ReadTimeout):
            self.call_with(error=httpx.ReadTimeout("timeout"))

    def test_empty_history_rejected(self):
        with self.assertRaises(ValueError):
            AgentLLM("qwen3:1.7b", "http://localhost:11434", 2048, 0, 30, 512).chat([])


class InformationRoutingTests(unittest.TestCase):
    def test_non_draft_other_request_is_routed_to_company_search_with_user_words(self):
        plan = RequestIntent(intent="other", query="버섯죽의 구성, 제조 방법, 영양 정보 및 일반적인 조리법")
        routed = route_information_request(plan, "버섯죽 정보")
        self.assertEqual(routed.intent, "company_search")
        self.assertEqual(routed.query, "버섯죽 정보")

    def test_value_request_misclassified_as_missing_is_searched(self):
        plan = RequestIntent(intent="missing_information", query="동결건조 버섯죽 담당자 연락처 또는 이메일")
        routed = route_information_request(plan, "담당자 연락처나 이메일")
        self.assertEqual(routed.intent, "company_search")
        self.assertEqual(routed.query, "동결건조 버섯죽 담당자 연락처 또는 이메일")

    def test_explicit_draft_request_is_not_answered_as_a_document_check(self):
        content = "'붙임 2. 구미 청년 정착 인턴십 참여 신청서(청년예비취업자 인턴).hwp' 신청서 작성해줘"
        for intent in ("submission_checklist", "missing_information", "company_search"):
            with self.subTest(intent=intent):
                plan = RequestIntent(intent=intent, query=None)
                routed = route_information_request(plan, content, can_check_submission=True)
                self.assertEqual(routed.intent, "draft_create")
        # 작성 방법·서류 질문은 그대로 둡니다.
        for content in ("신청서 작성하는 방법 알려줘", "신청서 작성해줘야 하는 서류가 뭐야", "제출해야 하는 서류 뭐야?"):
            with self.subTest(content=content):
                plan = RequestIntent(intent="submission_checklist", query=None)
                self.assertEqual(route_information_request(plan, content, can_check_submission=True).intent,
                                 "submission_checklist")

    def test_explicit_gap_questions_stay_missing_information(self):
        for content in ["누락된 자료 알려줘", "부족한 정보가 뭐야?", "추가로 필요한 서류 있어?", "보완할 부분"]:
            with self.subTest(content=content):
                plan = RequestIntent(intent="missing_information", query=None)
                self.assertIs(route_information_request(plan, content), plan)

    def test_document_gap_question_goes_to_the_submission_checklist(self):
        for content in ["빠진 서류 있어?", "추가로 필요한 서류 있어?", "제출 자료 다 냈어?"]:
            with self.subTest(content=content):
                plan = RequestIntent(intent="missing_information", query=content)
                routed = route_information_request(plan, content, can_check_submission=True)
                self.assertEqual(routed.intent, "submission_checklist")
        # Company information gaps stay where they are.
        plan = RequestIntent(intent="missing_information", query=None)
        self.assertIs(route_information_request(plan, "부족한 정보가 뭐야?", can_check_submission=True), plan)

    def test_questions_about_checking_state_are_status_not_a_search_for_those_words(self):
        for intent in ("company_search", "company_status", "other"):
            with self.subTest(intent=intent):
                plan = RequestIntent(intent=intent, query="미검증 후보들")
                self.assertEqual(route_information_request(plan, "미검증 후보들").intent, "company_status")
        plan = RequestIntent(intent="company_search", query="검증 안 된 항목")
        self.assertEqual(route_information_request(plan, "아직 검증 안 된 거 뭐야?").intent, "company_status")
        # A topic name is still a content question.
        plan = RequestIntent(intent="company_status", query="사업성 및 목표 설정 타당성")
        self.assertEqual(route_information_request(plan, "사업성 및 목표 설정 타당성").intent, "company_search")

    def test_draft_requests_and_other_intents_are_unchanged(self):
        draft = RequestIntent(intent="other", query="사업계획서 초안")
        self.assertIs(route_information_request(draft, "사업계획서 초안 작성해줘"), draft)
        chat = RequestIntent(intent="conversation", query=None)
        self.assertIs(route_information_request(chat, "고마워"), chat)
        search = RequestIntent(intent="company_search", query="매출")
        self.assertIs(route_information_request(search, "매출 알려줘"), search)


class AgentToolLoopTests(unittest.TestCase):
    """Protocol fixtures only; these handlers are not registered in the app."""

    class Input(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int

    def context(self):
        return AgentContext(
            user_id=uuid4(),
            announcement_id="notice",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )

    def run_chat(self, responses, handler, *, limit=4, input_model=None):
        self.requests = []

        def respond(request):
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, json={"done": True, "message": responses.pop(0)})

        real_client = httpx.AsyncClient
        self.bound_context = self.context()
        tool = AgentTool(
            "fixture",
            "Protocol fixture",
            input_model or self.Input,
            handler,
            self.bound_context,
        )
        with patch(
            "app.services.llm.agent.httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ):
            return AgentLLM("model", "http://localhost:11434", 2048, 0, 30, 512).chat(
                [AgentMessage(role="user", content="Use the registered function")],
                tools=(tool,),
                max_tool_calls=limit,
            )

    def call(self, arguments=None, name="fixture"):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": name,
                        "arguments": (
                            arguments if arguments is not None else {"value": 2}
                        ),
                    }
                }
            ],
        }

    def test_result_is_returned_to_model_before_final_answer(self):
        seen = []

        def handler(context, args):
            self.assertEqual(context, self.bound_context)
            seen.append(args.value)
            return ToolResult(status="success", data={"value": args.value})

        answer = self.run_chat(
            [self.call(), {"role": "assistant", "content": "final answer"}], handler
        )
        self.assertEqual(answer, "final answer")
        self.assertEqual(seen, [2])
        self.assertEqual(self.requests[0]["tools"][0]["function"]["name"], "fixture")
        result = self.requests[1]["messages"][-1]
        self.assertEqual(result["role"], "tool")
        self.assertEqual(json.loads(result["content"])["data"], {"value": 2})
        self.assertNotIn(
            "user_id",
            self.requests[0]["tools"][0]["function"]["parameters"]["properties"],
        )

    def test_unknown_tool_never_executes(self):
        from unittest.mock import Mock

        handler = Mock()
        with self.assertRaises(RuntimeError):
            self.run_chat([self.call(name="unknown")], handler)
        handler.assert_not_called()

    def test_invalid_inputs_return_error_without_execution(self):
        from unittest.mock import Mock

        for arguments in [{"value": "2"}, {"value": 2, "user_id": "forged"}]:
            handler = Mock()
            self.run_chat(
                [
                    self.call(arguments),
                    {"role": "assistant", "content": "입력을 확인해주세요."},
                ],
                handler,
            )
            handler.assert_not_called()
            result = json.loads(self.requests[1]["messages"][-1]["content"])
            self.assertEqual(result["error"]["code"], "invalid_arguments")

    def test_tool_loop_stops_at_total_call_limit(self):
        from unittest.mock import Mock

        handler = Mock(return_value=ToolResult(status="success"))
        answer = self.run_chat(
            [self.call(), self.call(), {"role": "assistant", "content": "조회한 결과로 답합니다."}],
            handler, limit=1,
        )
        handler.assert_called_once()
        # The over-limit call is not executed; the model answers once more without tools.
        self.assertEqual(answer, "조회한 결과로 답합니다.")
        final = self.requests[-1]
        self.assertNotIn("tools", final)
        self.assertIn("도구 조회 한도", final["messages"][-1]["content"])
        self.assertNotIn("tool_calls", json.dumps(final["messages"][-1], ensure_ascii=False))

    def test_tool_call_after_the_limit_is_never_executed_or_shown(self):
        from unittest.mock import Mock

        handler = Mock(return_value=ToolResult(status="success"))
        answer = self.run_chat([self.call(), self.call(), self.call()], handler, limit=1)
        handler.assert_called_once()
        self.assertIn("다시 질문해 주세요", answer)
        self.assertNotIn("fixture", answer)

    def test_needs_input_is_returned_to_model(self):
        result = ToolResult(
            status="needs_input", missing_information=["수정할 초안 항목"]
        )
        self.run_chat(
            [self.call(), {"role": "assistant", "content": "어떤 항목을 수정할까요?"}],
            lambda context, args: result,
        )
        self.assertEqual(
            json.loads(self.requests[1]["messages"][-1]["content"])["status"],
            "needs_input",
        )

    def test_json_uuid_argument_is_accepted_without_loosening_integer_checks(self):
        from uuid import UUID

        class DraftInput(ToolInput):
            draft_id: UUID

        draft_id = uuid4()
        seen = []

        def handler(context, args):
            seen.append(args.draft_id)
            return ToolResult(status="success")

        self.run_chat(
            [
                self.call({"draft_id": str(draft_id)}),
                {"role": "assistant", "content": "확인했습니다."},
            ],
            handler,
            input_model=DraftInput,
        )
        self.assertEqual(seen, [draft_id])

    def test_domain_failure_returns_code_without_aborting_graph(self):
        def handler(context, args):
            raise ToolFailure(
                "revision_conflict", "초안이 변경되었습니다. 다시 조회해주세요."
            )

        answer = self.run_chat(
            [
                self.call(),
                {"role": "assistant", "content": "최신 초안을 확인해주세요."},
            ],
            handler,
        )
        self.assertEqual(answer, "최신 초안을 확인해주세요.")
        result = json.loads(self.requests[1]["messages"][-1]["content"])
        self.assertEqual(result["error"]["code"], "revision_conflict")

    def test_unexpected_exception_is_not_exposed(self):
        def handler(context, args):
            raise RuntimeError("private database credentials")

        with self.assertLogs("app.services.llm.tools", level="ERROR"):
            self.run_chat(
                [self.call(), {"role": "assistant", "content": "처리에 실패했습니다."}],
                handler,
            )
        content = self.requests[1]["messages"][-1]["content"]
        self.assertNotIn("private database credentials", content)
        self.assertEqual(json.loads(content)["error"]["code"], "internal_error")

    def test_oversized_result_is_valid_json_error(self):
        self.run_chat(
            [self.call(), {"role": "assistant", "content": "범위를 좁혀주세요."}],
            lambda context, args: ToolResult(
                status="success", data={"text": "x" * 21000}
            ),
        )
        result = json.loads(self.requests[1]["messages"][-1]["content"])
        self.assertEqual(result["error"]["code"], "result_too_large")

    def test_invalid_batch_has_no_partial_side_effects(self):
        from unittest.mock import Mock

        calls = self.call()
        calls["tool_calls"].extend(self.call({"value": "invalid"})["tool_calls"])
        handler = Mock()
        self.run_chat(
            [calls, {"role": "assistant", "content": "입력을 확인해주세요."}], handler
        )
        handler.assert_not_called()
        results = [
            json.loads(m["content"])
            for m in self.requests[1]["messages"]
            if m["role"] == "tool"
        ]
        self.assertEqual(
            [r["error"]["code"] for r in results],
            ["batch_rejected", "invalid_arguments"],
        )

    def test_context_is_bound_separately_for_each_registration(self):
        left, right = self.context(), self.context()
        seen = []

        def handler(context, args):
            seen.append(context)
            return ToolResult(status="success")

        for context in (left, right):
            tool = AgentTool("fixture", "fixture", self.Input, handler, context)
            tool.execute(self.Input(value=2))
            self.assertNotIn(str(context.user_id), json.dumps(tool.definition()))
        self.assertEqual(seen, [left, right])

    def test_document_draft_tool_logs_start_and_finish(self):
        context = self.context()
        tool = AgentTool(
            "create_document_draft",
            "Create a document draft",
            self.Input,
            lambda _context, _arguments: ToolResult(status="success"),
            context,
        )

        with self.assertLogs("app.services.llm.tools", level="INFO") as captured:
            response = json.loads(tool.execute(self.Input(value=7319)))

        output = "\n".join(captured.output)
        self.assertEqual(response["status"], "success")
        self.assertIn("document_draft_tool_started", output)
        self.assertIn("document_draft_tool_finished", output)
        self.assertIn(str(context.request_id), output)
        self.assertIn("status=success", output)
        self.assertIn("elapsed_ms=", output)
        self.assertNotIn("7319", output)

    def test_document_draft_result_is_not_logged_verbatim(self):
        context = self.context()
        tool = AgentTool(
            "create_document_draft", "Create a document draft", self.Input,
            lambda _context, _arguments: ToolResult(status="success", data={"content": "private value"}),
            context,
        )
        with self.assertLogs("app.services.llm.tools", level="INFO") as captured:
            response = json.loads(tool.execute(self.Input(value=1)))
        self.assertEqual(response["data"]["content"], "private value")
        output = "\n".join(captured.output)
        self.assertIn("draft_tool_result_serialized", output)
        self.assertIn(str(context.request_id), output)
        self.assertNotIn("private value", output)

    def test_document_draft_failure_log_includes_safe_error_details(self):
        context = self.context()

        def fail(_context, _arguments):
            raise ToolFailure(
                "unavailable",
                "신청서 항목이 현재 분석 구간에 없는 표 행을 입력 위치로 지정했습니다.",
                retryable=True,
            )

        tool = AgentTool(
            "create_document_draft",
            "Create a document draft",
            self.Input,
            fail,
            context,
        )

        with self.assertLogs("app.services.llm.tools", level="INFO") as captured:
            response = json.loads(tool.execute(self.Input(value=7319)))

        self.assertEqual(response["error"]["code"], "unavailable")
        finished = next(
            record.getMessage()
            for record in captured.records
            if "agent_tool_finished" in record.getMessage()
        )
        self.assertIn("error_code=unavailable", finished)
        self.assertIn("error_message=신청서 항목이 현재 분석 구간에 없는 표 행을 입력 위치로 지정했습니다.", finished)
        self.assertIn("retryable=True", finished)
        self.assertNotIn("7319", finished)

    def test_input_schema_cannot_accept_server_owned_identity(self):
        class ForgedInput(ToolInput):
            user_id: str

        with self.assertRaises(ValueError):
            AgentTool(
                "fixture",
                "fixture",
                ForgedInput,
                lambda context, args: None,
                self.context(),
            )

    def test_result_rejects_inconsistent_status(self):
        for payload in [
            dict(status="needs_input"),
            dict(status="error"),
            dict(status="success", missing_information=["company"]),
        ]:
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                ToolResult(**payload)

    def test_registry_includes_ollama_health_check(self):
        from uuid import uuid4

        tools = get_agent_tools(context=self.context())
        names = {tool.name for tool in tools}
        self.assertIn("check_ollama_health", names)
        self.assertTrue(
            {
                "search_company_information",
                "get_evidence_detail",
                "get_company_information_status",
                "get_missing_company_information",
            }
            <= names
        )
        self.assertNotIn("search_announcement", names)
        self.assertNotIn("get_announcement_detail", names)

    def test_health_check_reports_ollama_and_configured_model(self):
        real_client = httpx.Client
        with patch.dict(
            os.environ,
            {
                "OLLAMA_BASE_URL": "http://localhost:11434",
                "AGENT_MODEL_NAME": "qwen3:4b-instruct",
            },
            clear=True,
        ), patch(
            "app.services.llm.tools.httpx.Client",
            side_effect=lambda **kwargs: real_client(
                **kwargs,
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200, json={"models": [{"name": "qwen3:4b-instruct"}]}
                    )
                )
            ),
        ):
            result = check_ollama_health(self.context(), HealthCheckInput())
            self.assertEqual(result.status, "success")
            self.assertEqual(result.data["model"], "qwen3:4b-instruct")

    def test_health_check_reports_missing_model_and_unavailable_ollama(self):
        real_client = httpx.Client
        with patch.dict(
            os.environ,
            {
                "OLLAMA_BASE_URL": "http://localhost:11434",
                "AGENT_MODEL_NAME": "qwen3:4b-instruct",
            },
            clear=True,
        ), patch(
            "app.services.llm.tools.httpx.Client",
            side_effect=lambda **kwargs: real_client(
                **kwargs,
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json={"models": []})
                )
            ),
        ):
            self.assertEqual(
                check_ollama_health(self.context(), HealthCheckInput()).error.code,
                "not_found",
            )
        with patch.dict(
            os.environ,
            {
                "OLLAMA_BASE_URL": "http://localhost:11434",
                "AGENT_MODEL_NAME": "qwen3:4b-instruct",
            },
            clear=True,
        ), patch(
            "app.services.llm.tools.httpx.Client",
            side_effect=httpx.ConnectError("offline"),
        ):
            self.assertEqual(
                check_ollama_health(self.context(), HealthCheckInput()).error.code,
                "unavailable",
            )


class AsyncAgentTests(unittest.IsolatedAsyncioTestCase):
    async def run_chat(self, responses, handler, *, limit=4):
        self.requests = []
        self.context = AgentToolLoopTests().context()
        tool = AgentTool(
            "fixture", "fixture", AgentToolLoopTests.Input, handler, self.context
        )

        async def respond(request):
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, json={"done": True, "message": responses.pop(0)})

        real_client = httpx.AsyncClient
        with patch(
            "app.services.llm.agent.httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ):
            return await AgentLLM(
                "model", "http://localhost:11434", 2048, 0, 30, 512
            ).achat(
                [AgentMessage(role="user", content="지원 정보를 조회해줘")],
                tools=(tool,),
                max_tool_calls=limit,
            )

    def call(self, args=None):
        return AgentToolLoopTests().call(args)

    async def test_async_handler_is_awaited_and_metadata_survives(self):
        import asyncio

        seen = []

        async def handler(context, args):
            await asyncio.sleep(0)
            seen.append(context)
            return ToolResult(status="success", data={"verification_status": "pending"})

        answer = await self.run_chat(
            [self.call(), {"role": "assistant", "content": "확인 필요"}], handler
        )
        self.assertEqual(answer, "확인 필요")
        self.assertEqual(seen, [self.context])
        result = json.loads(self.requests[1]["messages"][-1]["content"])
        self.assertEqual(result["data"]["verification_status"], "pending")

    async def test_sync_handler_does_not_block_event_loop(self):
        import asyncio
        import threading

        released = threading.Event()
        loop_thread = threading.get_ident()
        worker_threads = []

        def handler(context, args):
            worker_threads.append(threading.get_ident())
            if not released.wait(2):
                raise RuntimeError("Event loop was blocked")
            return ToolResult(status="success")

        async def release():
            await asyncio.sleep(0.01)
            released.set()

        release_task = asyncio.create_task(release())
        try:
            await self.run_chat(
                [self.call(), {"role": "assistant", "content": "완료"}], handler
            )
        finally:
            released.set()
            await release_task
        self.assertNotEqual(worker_threads, [loop_thread])
        result = json.loads(self.requests[1]["messages"][-1]["content"])
        self.assertEqual(result["status"], "success")

    async def test_async_invalid_batch_has_no_partial_execution(self):
        from unittest.mock import AsyncMock

        handler = AsyncMock()
        calls = self.call()
        calls["tool_calls"].extend(self.call({"value": "2"})["tool_calls"])
        await self.run_chat(
            [calls, {"role": "assistant", "content": "입력 오류"}], handler
        )
        handler.assert_not_awaited()
        results = [
            json.loads(m["content"])
            for m in self.requests[1]["messages"]
            if m["role"] == "tool"
        ]
        self.assertEqual(
            [r["error"]["code"] for r in results],
            ["batch_rejected", "invalid_arguments"],
        )

    async def test_async_calls_remain_sequential_and_bounded(self):
        import asyncio

        seen = []

        async def handler(context, args):
            seen.append(("start", args.value))
            await asyncio.sleep(0)
            seen.append(("end", args.value))
            return ToolResult(status="success")

        calls = self.call()
        calls["tool_calls"].extend(self.call({"value": 3})["tool_calls"])
        answer = await self.run_chat(
            [calls, self.call(), {"role": "assistant", "content": "final"}], handler, limit=2)
        self.assertEqual(answer, "final")
        self.assertEqual(seen, [("start", 2), ("end", 2), ("start", 3), ("end", 3)])

    async def test_async_failure_and_oversize_use_common_errors(self):
        for expected in ("revision_conflict", "internal_error", "result_too_large"):

            async def handler(context, args):
                if expected == "revision_conflict":
                    raise ToolFailure(expected, "최신 초안을 확인해 주세요.")
                if expected == "internal_error":
                    raise RuntimeError("private database credentials")
                return ToolResult(status="success", data={"text": "x" * 21000})

            if expected == "internal_error":
                with self.assertLogs("app.services.llm.tools", level="ERROR"):
                    await self.run_chat(
                        [self.call(), {"role": "assistant", "content": "확인 필요"}],
                        handler,
                    )
            else:
                await self.run_chat(
                    [self.call(), {"role": "assistant", "content": "확인 필요"}],
                    handler,
                )
            content = self.requests[1]["messages"][-1]["content"]
            self.assertEqual(json.loads(content)["error"]["code"], expected)
            self.assertNotIn("private database credentials", content)

    async def test_cancellation_is_not_converted_to_success_or_internal_error(self):
        import asyncio

        entered = asyncio.Event()
        exited = asyncio.Event()

        async def handler(context, args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()

        task = asyncio.create_task(self.run_chat([self.call()], handler))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(exited.is_set())
        self.assertEqual(len(self.requests), 1)

    async def test_sync_chat_rejects_running_event_loop(self):
        with self.assertRaisesRegex(RuntimeError, "achat"):
            AgentLLM("model", "http://localhost:11434", 2048, 0, 30, 512).chat(
                [AgentMessage(role="user", content="조회해줘")]
            )

    async def test_async_transport_timeout_propagates(self):
        async def respond(request):
            raise httpx.ReadTimeout("timeout")

        real_client = httpx.AsyncClient
        with patch(
            "app.services.llm.agent.httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ):
            with self.assertRaises(httpx.ReadTimeout):
                await AgentLLM(
                    "model", "http://localhost:11434", 2048, 0, 30, 512
                ).achat([AgentMessage(role="user", content="조회해줘")])


class DraftToolLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_finish_logs_match_final_envelope_in_all_execution_paths(self):
        cases = [
            "success",
            "needs_input",
            "domain_error",
            "unexpected",
            "oversized",
            "invalid_result",
        ]
        for mode in ("sync", "async_sync_handler", "async_handler"):
            for case in cases:
                with self.subTest(mode=mode, case=case):
                    context = AgentToolLoopTests().context()

                    def handler(ctx, args):
                        if case == "domain_error":
                            raise ToolFailure("not_found", "초안을 찾을 수 없습니다.")
                        if case == "unexpected":
                            raise RuntimeError("private error details")
                        if case == "oversized":
                            return ToolResult(
                                status="success", data={"text": "x" * 21000}
                            )
                        if case == "invalid_result":
                            return {"status": "success"}
                        if case == "needs_input":
                            return ToolResult(
                                status="needs_input", missing_information=["양식"]
                            )
                        return ToolResult(status="success")

                    async def async_handler(ctx, args):
                        return handler(ctx, args)

                    tool = AgentTool(
                        "create_document_draft",
                        "test",
                        HealthCheckInput,
                        async_handler if mode == "async_handler" else handler,
                        context,
                    )
                    with self.assertLogs(
                        "app.services.llm.tools", level="INFO"
                    ) as captured:
                        content = (
                            tool.execute(HealthCheckInput())
                            if mode == "sync"
                            else await tool.aexecute(HealthCheckInput())
                        )
                    result = json.loads(content)
                    lifecycle = [
                        record.getMessage()
                        for record in captured.records
                        if "document_draft_tool_" in record.getMessage()
                    ]
                    self.assertEqual(len(lifecycle), 2)
                    self.assertIn("document_draft_tool_started", lifecycle[0])
                    self.assertIn("document_draft_tool_finished", lifecycle[1])
                    for message in lifecycle:
                        self.assertIn("request_id=" + str(context.request_id), message)
                        self.assertNotIn("private error details", message)
                    self.assertIn("status=" + result["status"], lifecycle[1])
                    self.assertRegex(lifecycle[1], r"elapsed_ms=\d+")
                    if case == "oversized":
                        self.assertEqual(result["error"]["code"], "result_too_large")

    async def test_cancelled_async_draft_logs_finish_and_propagates_cancellation(self):
        import asyncio

        async def handler(ctx, args):
            raise asyncio.CancelledError()

        tool = AgentTool(
            "create_document_draft",
            "test",
            HealthCheckInput,
            handler,
            AgentToolLoopTests().context(),
        )
        with self.assertLogs("app.services.llm.tools", level="INFO") as captured:
            with self.assertRaises(asyncio.CancelledError):
                await tool.aexecute(HealthCheckInput())
        draft_logs = [
            r.getMessage()
            for r in captured.records
            if "document_draft_tool_" in r.getMessage()
        ]
        self.assertEqual(len(draft_logs), 2)
        self.assertIn("status=cancelled", draft_logs[-1])
        self.assertIn("agent_tool_finished", captured.records[-1].getMessage())
        self.assertIn("status=cancelled", captured.records[-1].getMessage())

    async def test_company_tools_serialize_without_draft_log_variables(self):
        # Regression for the merge that left log_draft_call in _serialize().
        for name in (
            "search_company_information",
            "get_evidence_detail",
            "get_company_information_status",
        ):
            tool = AgentTool(
                name,
                "test",
                HealthCheckInput,
                lambda ctx, args: ToolResult(status="success", data={"text": "원문"}),
                AgentToolLoopTests().context(),
            )
            with patch("app.services.llm.tools.log.info") as info:
                for content in (
                    tool.execute(HealthCheckInput()),
                    await tool.aexecute(HealthCheckInput()),
                ):
                    self.assertEqual(json.loads(content)["status"], "success")
                self.assertEqual(info.call_count, 4)
                self.assertFalse(
                    any(
                        "document_draft_tool_" in call.args[0]
                        for call in info.call_args_list
                    )
                )


class ToolCallFormatRecoveryTests(unittest.TestCase):
    def test_text_call_is_not_executed_and_one_formal_retry_succeeds(self):
        from unittest.mock import Mock

        helper = AgentToolLoopTests()
        handler = Mock(return_value=ToolResult(status="success", data={"found": True}))
        raw = json.dumps({"name": "fixture", "arguments": {"value": 999}})
        result = helper.run_chat(
            [
                {"role": "assistant", "content": raw},
                helper.call({"value": 2}),
                {"role": "assistant", "content": "조회 완료"},
            ],
            handler,
        )
        self.assertEqual(result, "조회 완료")
        self.assertEqual(len(helper.requests), 3)
        handler.assert_called_once()
        self.assertEqual(handler.call_args.args[1].value, 2)
        self.assertEqual(helper.requests[1]["messages"][-1]["role"], "system")

    def test_repeated_call_json_returns_safe_answer_without_execution(self):
        from unittest.mock import Mock

        helper = AgentToolLoopTests()
        handler = Mock()
        raw = '```json\n{"name":"fixture","arguments":{"value":999}}\n```'
        result = helper.run_chat([{"role": "assistant", "content": raw}] * 2, handler)
        self.assertNotIn('"arguments"', result)
        self.assertIn("완료하지 못했습니다", result)
        self.assertEqual(len(helper.requests), 2)
        handler.assert_not_called()

    def test_retry_budget_is_shared_across_entire_tool_loop(self):
        from unittest.mock import Mock

        helper = AgentToolLoopTests()
        handler = Mock(return_value=ToolResult(status="success"))
        raw = {
            "role": "assistant",
            "content": '{"name":"fixture","arguments":{"value":2}}',
        }
        result = helper.run_chat([raw, helper.call(), raw], handler)
        self.assertEqual(len(helper.requests), 3)
        handler.assert_called_once()
        self.assertIn("완료하지 못했습니다", result)

    def test_normal_json_and_explanations_are_not_executed_or_retried(self):
        from unittest.mock import Mock

        for answer in (
            '{"company":"예시"}',
            '호출 예시: {"name":"fixture","arguments":{}}',
        ):
            helper = AgentToolLoopTests()
            handler = Mock()
            self.assertEqual(
                helper.run_chat([{"role": "assistant", "content": answer}], handler),
                answer,
            )
            self.assertEqual(len(helper.requests), 1)
            handler.assert_not_called()


class AgentDiagnosticLoggingTests(unittest.TestCase):
    def test_request_tool_choice_and_final_response_can_be_correlated(self):
        helper = AgentToolLoopTests()
        from unittest.mock import Mock

        handler = Mock(return_value=ToolResult(status="success", data={"answer": 37.5}))
        with self.assertLogs("app.services.llm", level="INFO") as captured:
            helper.run_chat(
                [helper.call(), {"role": "assistant", "content": "성장률 37.5%"}],
                handler,
            )
        events = {}
        for record in captured.records:
            message = record.getMessage()
            if message.startswith(
                (
                    "agent_request ",
                    "agent_model_request ",
                    "agent_model_response ",
                    "agent_finished ",
                )
            ):
                event, raw = message.split(" ", 1)
                events.setdefault(event, []).append(json.loads(raw))
        request_id = str(helper.bound_context.request_id)
        self.assertTrue(
            all(
                row["request_id"] == request_id
                for rows in events.values()
                for row in rows
            )
        )
        self.assertEqual(events["agent_request"][0]["context_tokens"], 2048)
        choice = events["agent_model_response"][0]
        self.assertEqual(
            choice["tool_calls"][0], {"name": "fixture", "arguments": {"value": 2}}
        )
        self.assertEqual(events["agent_finished"][0]["calls_used"], 1)
        self.assertTrue(
            any(
                "agent_tool_finished" in r.getMessage() and request_id in r.getMessage()
                for r in captured.records
            )
        )

    def test_output_limit_and_token_counts_are_logged(self):
        real_client = httpx.AsyncClient

        def respond(request):
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "length",
                    "prompt_eval_count": 2010,
                    "eval_count": 512,
                    "message": {"role": "assistant", "content": "잘린 답변"},
                },
            )

        with patch(
            "app.services.llm.agent.httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ), self.assertLogs("app.services.llm.agent", level="INFO") as captured:
            AgentLLM("model", "http://localhost:11434", 2048, 0, 5, 512).chat(
                [AgentMessage(role="user", content="성장률 알려줘")]
            )
        event = next(
            json.loads(r.getMessage().split(" ", 1)[1])
            for r in captured.records
            if r.getMessage().startswith("agent_model_response ")
        )
        self.assertTrue(event["output_limited"])
        self.assertEqual(event["done_reason"], "length")
        self.assertEqual(event["prompt_eval_count"], 2010)
        self.assertEqual(event["eval_count"], 512)

    def test_long_arguments_are_bounded_for_diagnostics(self):
        from app.services.llm.agent import diagnostic_arguments

        original = {"query": "x" * 10000, "nested": {"value": ["x"] * 100}}
        summary = diagnostic_arguments(original)
        self.assertEqual(summary["query"]["characters"], 10000)
        self.assertEqual(len(summary["query"]["preview"]), 200)
        self.assertLess(len(json.dumps(summary)), 1000)
        self.assertEqual(len(original["query"]), 10000)


class AgentHTTPErrorLoggingTests(unittest.TestCase):
    def test_400_error_body_is_logged_with_request_id_and_still_raises(self):
        helper = AgentToolLoopTests()
        real_client = httpx.AsyncClient
        context = helper.context()
        tool = AgentTool(
            "fixture",
            "test",
            HealthCheckInput,
            lambda ctx, args: ToolResult(status="success"),
            context,
        )
        with patch(
            "app.services.llm.agent.httpx.AsyncClient",
            side_effect=lambda **kwargs: real_client(
                **kwargs,
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        400, json={"error": "template rejected tools " + "x" * 2000}
                    )
                )
            ),
        ), self.assertLogs("app.services.llm.agent", level="ERROR") as captured:
            with self.assertRaises(httpx.HTTPStatusError):
                AgentLLM("test-model", "http://localhost:11434", 2048, 0, 5, 512).chat(
                    [AgentMessage(role="user", content="수출 정보")], tools=(tool,)
                )
        entry = json.loads(captured.records[0].getMessage().split(" ", 1)[1])
        self.assertEqual(entry["request_id"], str(context.request_id))
        self.assertEqual(entry["status_code"], 400)
        self.assertEqual(entry["model"], "test-model")
        self.assertTrue(entry["error_preview"].startswith("template rejected tools"))
        self.assertLessEqual(len(entry["error_preview"]), 1200)


class ReadRequestRoutingTests(unittest.TestCase):
    def run_routed_chat(self, intent, current="수출 내용을 찾아줘", *, plan_query="수출 실적", read_status="success", data=None):
        from unittest.mock import Mock
        from app.services.llm.yhs.schemas import SearchCompanyArgs, MissingCompanyInformationArgs, CompanyStatusArgs, SearchNoticeArgs
        self.requests = []
        self.context = AgentToolLoopTests().context()
        result = (ToolResult(status="needs_input", missing_information=["회사정보 준비 필요"], data={"reason": "company_information_not_ready"})
                  if read_status == "needs_input" else ToolResult(status="success", data=data or {"results": [{"excerpt": "수출 성장률 37.5%"}]}))
        self.handler = Mock(return_value=result)
        self.write_handler = Mock(return_value=ToolResult(status="success"))
        tools = tuple(AgentTool(name, "test", schema, self.handler, self.context) for name, schema in (
            ("search_company_information", SearchCompanyArgs),
            ("get_missing_company_information", MissingCompanyInformationArgs),
            ("get_company_information_status", CompanyStatusArgs),
            ("get_eligibility_table", CompanyStatusArgs),
            ("get_submission_checklist", CompanyStatusArgs),
            ("search_notice", SearchNoticeArgs),
        )) + (AgentTool("edit_draft", "test", HealthCheckInput, self.write_handler, self.context),)
        def respond(request):
            payload = json.loads(request.content)
            self.requests.append(payload)
            if "format" in payload:
                # Planning cannot execute any tool or reuse an earlier availability claim.
                self.assertNotIn("tools", payload)
                content = json.dumps({"intent": intent, "query": plan_query})
            elif intent == "conversation":
                self.assertNotIn("tools", payload)
                self.assertEqual(payload["messages"][-1]["content"], current)
                self.assertNotIn("현재 A가 없습니다", json.dumps(payload["messages"], ensure_ascii=False))
                content = "어떤 내용을 원하셨는지 확인해 주시겠어요?"
            else:
                # A final-answer-only model cannot skip the initial server-routed read.
                self.assertEqual(payload["messages"][-1]["role"], "tool")
                tool_result = json.loads(payload["messages"][-1]["content"])
                self.assertEqual(tool_result["status"], read_status)
                self.assertNotIn("현재 A가 없습니다", json.dumps(payload["messages"], ensure_ascii=False))
                content = "회사정보 준비가 필요합니다." if read_status == "needs_input" else "현재 조회 결과에서 성장률은 37.5%입니다."
            return httpx.Response(200, json={"done": True, "message": {"role": "assistant", "content": content}})
        real_client = httpx.AsyncClient
        with patch("app.services.llm.agent.httpx.AsyncClient", side_effect=lambda **kwargs:
                   real_client(**kwargs, transport=httpx.MockTransport(respond))):
            return AgentLLM("model", "http://localhost:11434", 8192, 0, 5, 512).chat([
                AgentMessage(role="user", content="이전 수출 조회"),
                AgentMessage(role="assistant", content="현재 A가 없습니다. 준비해 주세요."),
                AgentMessage(role="user", content=current),
            ], tools=tools)

    def test_new_search_reads_even_when_history_claims_a_unavailable(self):
        answer = self.run_routed_chat("company_search")
        self.handler.assert_called_once()
        self.assertEqual(self.handler.call_args.args[1].query, "수출 실적")
        self.assertIn("37.5%", answer)
        self.write_handler.assert_not_called()
        self.assertEqual(len(self.requests), 2)

    def test_missing_and_status_requests_invoke_corresponding_read_tools(self):
        for intent, tool_name, current in (
            ("missing_information", "get_missing_company_information", "더 필요한 내용은?"),
            ("company_status", "get_company_information_status", "회사정보 준비 상태 알려줘"),
        ):
            with self.subTest(intent=intent):
                self.run_routed_chat(intent, current=current, plan_query=None)
                self.handler.assert_called_once()
                self.assertEqual(self.requests[-1]["messages"][-1]["tool_name"], tool_name)
                self.write_handler.assert_not_called()

    def test_eligibility_and_submission_requests_read_their_tables(self):
        for intent, tool_name, current in (
            ("eligibility_check", "get_eligibility_table", "우리 회사 이 공고 지원 자격 돼?"),
            ("submission_checklist", "get_submission_checklist", "제출서류 다 올렸어?"),
        ):
            with self.subTest(intent=intent):
                self.run_routed_chat(intent, current=current, plan_query=None)
                self.handler.assert_called_once()
                self.assertEqual(self.requests[-1]["messages"][-1]["tool_name"], tool_name)

    def test_notice_questions_search_the_notice_with_the_planned_words(self):
        from app.services.llm.agent import route_information_request
        self.run_routed_chat("notice_search", current="신청양식 요약", plan_query="신청서 서식 항목")
        self.handler.assert_called_once()
        self.assertEqual(self.handler.call_args.args[1].query, "신청서 서식 항목")
        self.assertEqual(self.requests[-1]["messages"][-1]["tool_name"], "search_notice")
        plan = route_information_request(RequestIntent(intent="notice_search", query=None), "신청양식 요약")
        self.assertEqual(plan.query, "신청양식 요약")

    def test_table_results_are_answered_by_the_server_without_the_model(self):
        for intent in ("eligibility_check", "submission_checklist"):
            with self.subTest(intent=intent):
                answer = self.run_routed_chat(intent, current="표 보여줘", plan_query=None,
                                              data={"answer_for_user": "서버가 만든 표"})
                self.handler.assert_called_once()
                self.assertEqual(answer, "서버가 만든 표")
                self.assertEqual(len(self.requests), 1)   # only the intent plan

    def test_topic_labelled_as_status_searches_the_topic(self):
        # A small model labelled an evaluation item as a status question and the
        # agent answered from counts instead of evidence.
        self.run_routed_chat("company_status", current="사업성 및 목표 설정 타당성", plan_query="사업성 및 목표 설정 타당성")
        self.handler.assert_called_once()
        self.assertEqual(self.requests[-1]["messages"][-1]["tool_name"], "search_company_information")
        self.assertEqual(self.handler.call_args.args[1].query, "사업성 및 목표 설정 타당성")

    def test_correction_and_confusion_do_not_trigger_search(self):
        for current in ("그거 물어본 거 아닌데", "??", "앞선 답변을 잘못 이해한 것 같아"):
            self.run_routed_chat("conversation", current=current, plan_query=None)
            self.handler.assert_not_called()
            self.write_handler.assert_not_called()

    def test_current_unavailable_result_is_preserved(self):
        answer = self.run_routed_chat("company_search", read_status="needs_input")
        self.handler.assert_called_once()
        self.assertIn("준비", answer)

    def test_invalid_plan_does_not_fall_back_to_unverified_answer_or_writes(self):
        answer = self.run_routed_chat("made_up_tool", plan_query=None)
        self.handler.assert_not_called()
        self.write_handler.assert_not_called()
        self.assertIn("조회 대상", answer)
        self.assertEqual(len(self.requests), 1)

    def test_missing_search_query_does_not_execute_any_tool(self):
        answer = self.run_routed_chat("company_search", plan_query=None)
        self.handler.assert_not_called()
        self.assertIn("조회 대상", answer)


class OtherIntentCompatibilityTests(unittest.TestCase):
    def test_draft_actions_still_require_normal_validated_tool_call(self):
        from unittest.mock import Mock
        from app.services.llm.yhs.schemas import SearchCompanyArgs
        context = AgentToolLoopTests().context()
        search = Mock(return_value=ToolResult(status="success"))
        edit = Mock(return_value=ToolResult(status="success"))
        registered = (
            AgentTool("search_company_information", "test", SearchCompanyArgs, search, context),
            AgentTool("edit_draft", "test", HealthCheckInput, edit, context),
        )
        requests = []
        def respond(request):
            payload = json.loads(request.content); requests.append(payload)
            if "format" in payload:
                message = {"role": "assistant", "content": '{"intent":"other","query":null}'}
            elif payload["messages"][-1]["role"] == "user":
                message = {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "edit_draft", "arguments": {}}}]}
            else:
                message = {"role": "assistant", "content": "수정 완료"}
            return httpx.Response(200, json={"done": True, "message": message})
        real_client = httpx.AsyncClient
        with patch("app.services.llm.agent.httpx.AsyncClient", side_effect=lambda **kwargs:
                   real_client(**kwargs, transport=httpx.MockTransport(respond))):
            answer = AgentLLM("model", "http://localhost:11434", 8192, 0, 5, 512).chat(
                [AgentMessage(role="user", content="초안 문구를 수정해줘")], tools=registered)
        self.assertEqual(answer, "수정 완료")
        search.assert_not_called()
        edit.assert_called_once()
        self.assertEqual(len(requests), 3)


class DraftCreationRoutingTests(unittest.TestCase):
    def run_draft(self, content, *, intent="draft_create", attachments=(), result=None, selected_form_id=None):
        from unittest.mock import Mock
        from app.services.llm.contracts import AttachedUpload
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput
        from app.services.llm.yhs.schemas import CompanyStatusArgs

        self.attachments = tuple(
            AttachedUpload(document_id=uuid4(), version_id=uuid4(), filename=name)
            for name in attachments
        )
        context = AgentToolLoopTests().context().model_copy(
            update={"uploaded_attachments": self.attachments, "selected_draft_form_id": selected_form_id}
        )
        self.draft = Mock(return_value=result or ToolResult(
            status="success",
            data={"draft_id": str(uuid4()), "download_url": "/api/preparations/p/files/f"},
        ))
        self.lookup = Mock(return_value=ToolResult(status="success"))
        tools = (
            AgentTool("create_document_draft", "test", CreateDraftInput, self.draft, context),
            AgentTool("get_company_information_status", "test", CompanyStatusArgs, self.lookup, context),
        )
        self.requests = []

        def respond(request):
            payload = json.loads(request.content)
            self.requests.append(payload)
            self.assertIn("format", payload)
            self.assertNotIn("tools", payload)
            return httpx.Response(200, json={
                "done": True,
                "message": {"role": "assistant", "content": json.dumps({"intent": intent, "query": None})},
            })

        real_client = httpx.AsyncClient
        with patch("app.services.llm.agent.httpx.AsyncClient", side_effect=lambda **kwargs:
                   real_client(**kwargs, transport=httpx.MockTransport(respond))):
            return AgentLLM("model", "http://localhost:11434", 8192, 0, 5, 512).chat(
                [AgentMessage(role="user", content=content)], tools=tools
            )

    def test_form_selection_returns_question_with_server_owned_choice_ids(self):
        doc_a, doc_b = uuid4(), uuid4()
        answer = self.run_draft("신청서 초안을 만들어줘", result=ToolResult(
            status="needs_input", data={"form_candidates": [
                {"name": "a.pdf", "document_id": str(doc_a)},
                {"name": "b.pdf", "document_id": str(doc_b)},
            ]}, missing_information=["양식을 선택해 주세요."],
        ))
        self.assertEqual(answer.interaction["type"], "draft_question")
        self.assertEqual(answer.interaction["inputMode"], "choice")
        self.assertEqual(answer.interaction["choices"][1]["answer"], "2")
        self.assertEqual(answer.interaction["choices"][1]["documentId"], str(doc_b))

    def test_confirmed_server_selection_is_passed_to_scoped_draft_tool(self):
        selected = uuid4()
        self.run_draft("신청서 초안을 만들어줘", selected_form_id=selected)
        self.assertEqual(self.draft.call_args.args[1].form_document_id, selected)

    def test_create_routes_directly_with_verified_attachment_and_original_instruction(self):
        content = "이 파일과 회사 정보를 활용해서 신청서 초안을 완성해보자. 필요한 정보가 없으면 채우지 않아도 돼."
        for intent in ("draft_create", "other"):
            with self.subTest(intent=intent):
                answer = self.run_draft(content, intent=intent, attachments=("신청서.hwpx",))
                args = self.draft.call_args.args[1]
                self.assertEqual(args.form_document_id, self.attachments[0].document_id)
                self.assertEqual(args.instruction, content)
                self.draft.assert_called_once()
                self.lookup.assert_not_called()
                self.assertEqual(len(self.requests), 1)
                self.assertNotIn("/api/preparations/p/files/f", answer)
                self.assertEqual(
                    answer.interaction["downloadUrl"],
                    "/api/preparations/p/files/f",
                )

    def test_multiple_attachments_are_only_selected_by_unambiguous_name(self):
        self.run_draft("신청서 초안을 만들어줘", attachments=("a.pdf", "b.pdf"))
        self.assertIsNone(self.draft.call_args.args[1].form_document_id)
        self.run_draft("b.pdf로 신청서 초안을 만들어줘", attachments=("a.pdf", "b.pdf"))
        self.assertEqual(self.draft.call_args.args[1].form_document_id, self.attachments[1].document_id)
        self.run_draft("a.pdf로 신청서 초안을 만들어줘", attachments=("a.pdf", "a.pdf"))
        self.assertIsNone(self.draft.call_args.args[1].form_document_id)

    def test_reference_only_or_different_named_file_is_not_selected(self):
        self.run_draft("첨부파일은 참고 자료로만 사용해서 신청서 초안을 작성해줘", attachments=("참고.pdf",))
        self.assertIsNone(self.draft.call_args.args[1].form_document_id)
        self.run_draft("첨부파일을 참고해서 공고의 신청서 초안을 작성해줘", attachments=("참고.pdf",))
        self.assertIsNone(self.draft.call_args.args[1].form_document_id)
        self.run_draft("다른.pdf로 신청서 초안을 작성해줘", attachments=("참고.pdf",))
        self.assertIsNone(self.draft.call_args.args[1].form_document_id)

    def test_tool_error_and_selection_guidance_are_not_reported_as_success(self):
        answer = self.run_draft(
            "신청서 초안을 만들어줘",
            result=ToolResult.failure("unavailable", "양식 분석에 실패했습니다.", retryable=True),
        )
        self.assertEqual(answer, "양식 분석에 실패했습니다.")
        answer = self.run_draft(
            "신청서 초안을 만들어줘",
            result=ToolResult(
                status="needs_input",
                data={"form_candidates": [{"name": "a.pdf"}, {"name": "b.pdf"}]},
                missing_information=["신청서 파일을 선택해 주세요."],
            ),
        )
        self.assertIn("신청서 파일을 선택해 주세요.", answer)
        self.assertIn("a.pdf", answer)
        self.assertNotIn("저장했습니다", answer)
        answer = self.run_draft(
            "신청서 초안을 만들어줘",
            result=ToolResult(
                status="needs_input",
                data={"draft_id": str(uuid4()), "download_url": "/api/preparations/p/files/f"},
                missing_information=["매출 정보가 부족합니다."],
            ),
        )
        self.assertIn("초안을 저장했습니다", answer)
        self.assertNotIn("매출 정보가 부족합니다", answer)
        self.assertEqual(answer.interaction["groups"][0]["items"][0]["message"], "매출 정보가 부족합니다.")
        self.assertNotIn("/api/preparations/p/files/f", answer)
        self.assertEqual(answer.interaction["downloadUrl"], "/api/preparations/p/files/f")

    def test_draft_review_separates_and_groups_complete_details(self):
        long_warning = "확인 필요 " * 4000
        analysis = "신청서 분석 구간: 항목을 확인하지 못했습니다."
        sections = [
            {"field_label": "회사명", "missing_information": ["위치 문제", "근거 문제"],
             "review_items": [{"category": "location", "message": "위치 문제"},
                              {"category": "evidence", "message": "근거 문제"}]},
            {"field_label": "담당자", "missing_information": [long_warning],
             "review_items": [{"category": "information", "message": long_warning}]},
        ]
        answer = self.run_draft("신청서 초안을 만들어줘", result=ToolResult(
            status="needs_input",
            data={"draft_id": str(uuid4()), "download_url": "/api/draft", "sections": sections},
            missing_information=[analysis, "위치 문제", "근거 문제", long_warning],
        ))
        self.assertNotIn("/api/draft", answer)
        self.assertEqual(answer.interaction["downloadUrl"], "/api/draft")
        self.assertNotIn(analysis, answer)
        self.assertLess(len(answer), 1000)
        self.assertEqual(answer.interaction["type"], "draft_review")
        groups = {group["category"]: group["items"] for group in answer.interaction["groups"]}
        self.assertEqual(groups["analysis"][0]["message"], analysis)
        self.assertEqual(groups["location"][0], {"fieldLabel": "회사명", "message": "위치 문제"})
        self.assertEqual(groups["evidence"][0]["message"], "근거 문제")
        self.assertEqual(groups["information"][0]["message"], long_warning)

    def test_no_file_or_no_draft_keeps_guidance_visible(self):
        answer = self.run_draft("신청서 초안을 만들어줘", result=ToolResult(
            status="needs_input",
            data={"draft_id": str(uuid4()), "download_url": None, "file_warning": "파일을 생성하지 못했습니다."},
            missing_information=["파일을 생성하지 못했습니다.", "추가 확인"],
        ))
        self.assertIn("파일을 생성하지 못했습니다", answer)
        self.assertNotIn("초안 파일 다운로드", answer)
        answer = self.run_draft("신청서 초안을 만들어줘", result=ToolResult(
            status="needs_input",
            data={"form_candidates": [], "form_analysis_warning_count": 1},
            missing_information=["초안을 생성하지 않았습니다.", "분석 구간 확인"],
        ))
        self.assertIn("초안을 생성하지 않았습니다", answer)
        self.assertNotIn("분석 구간 확인", answer)
        self.assertEqual(answer.interaction["groups"][0]["items"][0]["message"], "분석 구간 확인")

    def test_creation_prohibition_guidance_and_quoted_example_do_not_execute(self):
        for content in (
            "신청서 초안을 작성하지 마",
            "신청서 초안 작성 방법을 알려줘",
            '"신청서 초안을 작성해줘"',
            '예시 문장: "신청서 초안을 작성해줘"',
            "신청서 초안을 작성해줘 라는 문장이 무슨 뜻이야?",
            "```신청서 초안을 작성해줘```",
        ):
            with self.subTest(content=content):
                answer = self.run_draft(content, intent="other")
                self.draft.assert_not_called()
                self.assertIn("생성하지 않았습니다", answer)

    def test_misclassified_non_creation_does_not_execute(self):
        for content in ("신청서 작성에 필요한 자료가 뭐야?", "신청서 초안을 작성해줘야 해?"):
            with self.subTest(content=content):
                answer = self.run_draft(content, intent="draft_create")
                self.draft.assert_not_called()
                self.assertIn("생성 요청을 확인하지 못했습니다", answer)

    def test_instruction_over_limit_is_rejected_without_truncation(self):
        answer = self.run_draft("신청서 초안을 작성해줘 " + "가" * 2000)
        self.draft.assert_not_called()
        self.assertIn("2000자", answer)


if __name__ == "__main__":
    unittest.main()


class CapabilityAnswerTests(unittest.TestCase):
    def test_capabilities_are_listed_from_registered_tools_in_user_words(self):
        from app.services.llm.agent import capability_answer
        answer = capability_answer({"search_company_information": 1, "get_evidence_detail": 1,
                                    "get_draft": 1, "edit_draft": 1, "check_ollama_health": 1})
        self.assertIn("- 올린 회사 자료에서 필요한 내용 찾기", answer)
        self.assertEqual(answer.count("작성한 초안 확인·수정"), 1)
        # Internal helpers and tool names never reach the user.
        for hidden in ("get_", "search_company", "ollama", "도구", "툴"):
            self.assertNotIn(hidden, answer)

    def test_capability_question_is_an_intent(self):
        from app.services.llm.agent import INTENT_PROMPT
        self.assertIn("capabilities", RequestIntent.model_json_schema()["properties"]["intent"]["enum"])
        self.assertIn("capabilities:", INTENT_PROMPT)
