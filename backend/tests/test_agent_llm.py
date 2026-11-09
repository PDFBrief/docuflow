import sys
import os
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.llm.agent import AgentLLM, AgentMessage, is_greeting_only
from app.core.config import embedding_device, is_vultr_gpu, ollama_gpu_layers
from app.services.llm.tools import (
    AgentTool, HealthCheckInput, check_ollama_health, get_agent_tools,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class ModelRuntimeTests(unittest.TestCase):
    def test_local_keeps_each_existing_gpu_setting(self):
        with patch.dict(os.environ, {
            "LLM_GPU_LAYERS": "12", "AGENT_GPU_LAYERS": "7",
            "SUMMARY_EMBEDDING_GPU_LAYERS": "3", "VULTR_LLM_GPU_LAYERS": "99",
        }, clear=True):
            self.assertFalse(is_vultr_gpu())
            self.assertEqual(embedding_device(), "cpu")
            self.assertEqual(ollama_gpu_layers("LLM_GPU_LAYERS"), 12)
            self.assertEqual(ollama_gpu_layers("AGENT_GPU_LAYERS"), 7)
            self.assertEqual(ollama_gpu_layers("SUMMARY_EMBEDDING_GPU_LAYERS"), 3)

    def test_local_defaults_are_unchanged(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ollama_gpu_layers("LLM_GPU_LAYERS"), 0)

    def test_vultr_uses_cuda_and_separate_layer_overrides(self):
        with patch.dict(os.environ, {
            "MODEL_RUNTIME": "vultr-gpu", "LLM_GPU_LAYERS": "0",
            "VULTR_AGENT_GPU_LAYERS": "20",
        }, clear=True):
            self.assertEqual(embedding_device(), "cuda:0")
            self.assertEqual(ollama_gpu_layers("LLM_GPU_LAYERS"), 99)
            self.assertEqual(ollama_gpu_layers("AGENT_GPU_LAYERS"), 20)
            self.assertEqual(ollama_gpu_layers("SUMMARY_EMBEDDING_GPU_LAYERS"), 99)


class AgentLLMTests(unittest.TestCase):
    def test_greeting_excludes_notice_and_old_report_from_model_request(self):
        captured = []
        def handle(request):
            captured.append(json.loads(request.content))
            return httpx.Response(200, json={"done": True, "message": {
                "role": "assistant", "content": "안녕하세요."}})
        real_client = httpx.Client
        with patch("app.services.llm.agent.httpx.Client", side_effect=lambda **kwargs:
                   real_client(**kwargs, transport=httpx.MockTransport(handle))):
            AgentLLM("qwen3:1.7b", "http://localhost:11434", 2048, 0, 30, 512).chat([
                AgentMessage(role="user", content="요약해줘"),
                AgentMessage(role="assistant", content="과거 공고 분석"),
                AgentMessage(role="user", content="ㅎㅇ")], context="비교용 공고 본문")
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

        real_client = httpx.Client
        client = AgentLLM("qwen3:1.7b", "http://localhost:11434", 2048, 0, 30, 512)
        with patch(
            "app.services.llm.agent.httpx.Client",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(handle)
            ),
        ):
            return client.chat([AgentMessage(role="user", content="안녕하세요")])

    def test_answer(self):
        self.assertEqual(self.call_with({
            "done": True, "message": {"role": "assistant", "content": " 안녕하세요 "}
        }), "안녕하세요")

    def test_invalid_response(self):
        for body in [[], {"error": "failure"}, {"done": False},
                     {"done": True, "message": {"role": "assistant", "content": " "}}]:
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


class AgentToolLoopTests(unittest.TestCase):
    """Protocol fixtures only; these handlers are not registered in the app."""

    class Input(BaseModel):
        model_config = ConfigDict(extra="forbid")
        value: int

    def run_chat(self, responses, handler, *, limit=4):
        self.requests = []

        def respond(request):
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, json={"done": True, "message": responses.pop(0)})

        real_client = httpx.Client
        tool = AgentTool("fixture", "Protocol fixture", self.Input, handler)
        with patch("app.services.llm.agent.httpx.Client", side_effect=lambda **kwargs:
                   real_client(**kwargs, transport=httpx.MockTransport(respond))):
            return AgentLLM("model", "http://localhost:11434", 2048, 0, 30, 512).chat(
                [AgentMessage(role="user", content="Use the registered function")],
                tools=(tool,), max_tool_calls=limit)

    def call(self, arguments=None, name="fixture"):
        return {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": name, "arguments": arguments if arguments is not None else {"value": 2}}}
        ]}

    def test_result_is_returned_to_model_before_final_answer(self):
        seen = []
        def handler(args):
            seen.append(args.value)
            return "fixture-result"
        answer = self.run_chat([
            self.call(), {"role": "assistant", "content": "final answer"}
        ], handler)
        self.assertEqual(answer, "final answer")
        self.assertEqual(seen, [2])
        self.assertEqual(self.requests[0]["tools"][0]["function"]["name"], "fixture")
        self.assertEqual(self.requests[1]["messages"][-1], {
            "role": "tool", "tool_name": "fixture", "content": "fixture-result"})

    def test_unknown_tool_and_invalid_inputs_never_execute(self):
        from unittest.mock import Mock
        for call, error in [
            (self.call(name="unknown"), RuntimeError),
            (self.call({"value": "2"}), ValidationError),
            (self.call({"value": 2, "extra": True}), ValidationError),
        ]:
            with self.subTest(call=call):
                handler = Mock()
                with self.assertRaises(error):
                    self.run_chat([call], handler)
                handler.assert_not_called()

    def test_tool_loop_stops_at_total_call_limit(self):
        from unittest.mock import Mock
        handler = Mock(return_value="ok")
        with self.assertRaisesRegex(RuntimeError, "limit exceeded"):
            self.run_chat([self.call(), self.call()], handler, limit=1)
        handler.assert_called_once()

    def test_registry_includes_ollama_health_check(self):
        from uuid import uuid4
        tools = get_agent_tools(user_id=uuid4(), announcement_id="notice")
        self.assertEqual([tool.name for tool in tools], ["check_ollama_health"])

    def test_health_check_reports_ollama_and_configured_model(self):
        real_client = httpx.Client
        with patch.dict(os.environ, {
            "OLLAMA_BASE_URL": "http://localhost:11434", "AGENT_MODEL_NAME": "qwen3:4b",
        }, clear=True), patch(
            "app.services.llm.tools.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
            )),
        ):
            result = check_ollama_health(HealthCheckInput())
            self.assertIn("healthy", result)
            self.assertIn("qwen3:4b", result)

    def test_health_check_reports_missing_model_and_unavailable_ollama(self):
        real_client = httpx.Client
        with patch.dict(os.environ, {
            "OLLAMA_BASE_URL": "http://localhost:11434", "AGENT_MODEL_NAME": "qwen3:4b",
        }, clear=True), patch(
            "app.services.llm.tools.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"models": []})
            )),
        ):
            self.assertIn("not installed", check_ollama_health(HealthCheckInput()))
        with patch.dict(os.environ, {
            "OLLAMA_BASE_URL": "http://localhost:11434", "AGENT_MODEL_NAME": "qwen3:4b",
        }, clear=True), patch(
            "app.services.llm.tools.httpx.Client", side_effect=httpx.ConnectError("offline")
        ):
            self.assertIn("unavailable", check_ollama_health(HealthCheckInput()))


if __name__ == "__main__":
    unittest.main()
