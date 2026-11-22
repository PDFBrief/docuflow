"""Server-owned tool definitions and health checks for the local agent."""

import os
import asyncio
import inspect
import logging
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
from pydantic import BaseModel

from app.core.config import BACKEND_ROOT
from app.services.llm.contracts import AgentContext, ToolFailure, ToolInput, ToolResult

log = logging.getLogger(__name__)


class HealthCheckInput(ToolInput):
    """The local agent health check does not need model-supplied arguments."""


def check_ollama_health(context: AgentContext, _: HealthCheckInput) -> ToolResult:
    """Check that Ollama responds and the configured agent model is installed."""
    from dotenv import load_dotenv

    load_dotenv(BACKEND_ROOT / ".env", override=False)
    base_url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    model = os.getenv("AGENT_MODEL_NAME", "qwen3:4b-instruct").strip()
    try:
        with httpx.Client(base_url=base_url, timeout=5, trust_env=False) as client:
            response = client.get("/api/tags")
            response.raise_for_status()
            payload = response.json()
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return ToolResult.failure(
                "unavailable",
                "모델 서버의 상태 응답이 올바르지 않습니다.",
                retryable=True,
            )
        installed = any(
            isinstance(item, dict) and item.get("name") == model for item in models
        )
        if installed:
            return ToolResult(
                status="success", data={"available": True, "model": model}
            )
        return ToolResult.failure(
            "not_found", f"설정된 모델 '{model}'이 설치되지 않았습니다."
        )
    except (httpx.HTTPError, ValueError):
        return ToolResult.failure(
            "unavailable",
            "모델 서버에 연결할 수 없거나 응답이 올바르지 않습니다.",
            retryable=True,
        )


@dataclass(frozen=True)
class AgentTool:
    """Handlers receive server-owned context and validated model arguments.

    Input models should forbid extra fields. Bind authorization context in the
    handler on the server, rather than accepting user IDs from model arguments.
    """

    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[AgentContext, BaseModel], ToolResult | Awaitable[ToolResult]]
    context: AgentContext

    def __post_init__(self):
        if self.input_model.model_config.get("extra") != "forbid":
            raise ValueError(
                "Tool inputs must forbid extra fields (inherit ToolInput)."
            )
        if {
            "user_id",
            "announcement_id",
            "conversation_id",
            "request_id",
        } & self.input_model.model_fields.keys():
            raise ValueError(
                "Server-owned context cannot be supplied as tool arguments."
            )

    def _serialize(self, result: ToolResult) -> str:
        """Serialize only; execution lifecycle logs belong to execute/aexecute."""
        if not isinstance(result, ToolResult):
            raise TypeError("Tool handlers must return ToolResult.")
        content = result.model_dump_json()
        # if len(content) > 20000:
        #     content = ToolResult.failure(
        #         "result_too_large", "결과가 너무 큽니다. 조회 범위를 줄여주세요."
        #     ).model_dump_json()
        if self.name == "create_document_draft":
            log.info("draft_tool_result_serialized request_id=%s content_length=%d", self.context.request_id, len(content))
        else:
            log.info("Content length: %d", len(content))
            log.info("Content: %s", content)
        return content

    def _unexpected_error(self) -> str:
        log.exception(
            "Agent tool failed: %s request=%s", self.name, self.context.request_id
        )
        return ToolResult.failure(
            "internal_error", "도구 실행 중 오류가 발생했습니다."
        ).model_dump_json()

    def _start_draft_log(self) -> float | None:
        if self.name != "create_document_draft":
            return None
        started_at = time.perf_counter()
        log.info("document_draft_tool_started request_id=%s", self.context.request_id)
        return started_at

    def _finish_draft_log(
        self, started_at: float | None, content: str | None, *, cancelled: bool = False
    ) -> None:
        if started_at is None:
            return
        # Inspect the final envelope, including errors produced by the size limit.
        status = "internal_error"
        if cancelled:
            status = "cancelled"
        elif content is not None:
            status = json.loads(content)["status"]
        log.info(
            "document_draft_tool_finished request_id=%s status=%s elapsed_ms=%d",
            self.context.request_id,
            status,
            int((time.perf_counter() - started_at) * 1000),
        )

    def _start_tool_log(self) -> float:
        started_at = time.perf_counter()
        log.info(
            "agent_tool_started request_id=%s tool=%s",
            self.context.request_id,
            self.name,
        )
        return started_at

    def _finish_tool_log(
        self, started_at: float, content: str | None, *, cancelled=False
    ):
        result = json.loads(content) if content is not None else {}
        status = "cancelled" if cancelled else result.get("status", "internal_error")
        error = result.get("error") or {}
        error_message = None
        retryable = None
        if self.name == "create_document_draft" and status == "error":
            message = error.get("message")
            if isinstance(message, str):
                error_message = " ".join(message.split())[:300]
            retryable = error.get("retryable")
        log.info(
            "agent_tool_finished request_id=%s tool=%s status=%s error_code=%s elapsed_ms=%d result_characters=%d reason=%s error_message=%s retryable=%s",
            self.context.request_id,
            self.name,
            status,
            error.get("code"),
            int((time.perf_counter() - started_at) * 1000),
            len(content or ""),
            (result.get("data") or {}).get("reason"),
            error_message,
            retryable,
        )

    def execute(self, arguments: BaseModel) -> str:
        """Compatibility entry point for synchronous handlers only."""
        tool_started_at = self._start_tool_log()
        started_at = self._start_draft_log()
        content = None
        try:
            if inspect.iscoroutinefunction(self.handler):
                raise TypeError("Async tools require await tool.aexecute().")
            result = self.handler(self.context, arguments)
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise TypeError("Async tools require await tool.aexecute().")
            content = self._serialize(result)
        except ToolFailure as exc:
            content = self._serialize(exc.result)
        except Exception:
            content = self._unexpected_error()
        finally:
            self._finish_draft_log(started_at, content)
            self._finish_tool_log(tool_started_at, content)
        return content

    async def aexecute(self, arguments: BaseModel) -> str:
        """Await async handlers; offload legacy sync work from the event loop.

        Tools execute sequentially in the agent, preserving mutation order.
        Synchronous handlers must create/close their own DB sessions in their
        worker thread, rather than capture a request's session.
        """
        tool_started_at = self._start_tool_log()
        started_at = self._start_draft_log()
        content = None
        cancelled = False
        try:
            if inspect.iscoroutinefunction(self.handler):
                result = await self.handler(self.context, arguments)
            else:
                result = await asyncio.to_thread(self.handler, self.context, arguments)
                if inspect.isawaitable(result):
                    result = await result
            content = self._serialize(result)
        except ToolFailure as exc:
            content = self._serialize(exc.result)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            content = self._unexpected_error()
        finally:
            self._finish_draft_log(started_at, content, cancelled=cancelled)
            self._finish_tool_log(tool_started_at, content, cancelled=cancelled)
        return content

    def definition(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_model.model_json_schema(),
            },
        }


def get_agent_tools(*, context: AgentContext) -> tuple[AgentTool, ...]:
    """Return the server-owned tools available to this authenticated agent.

    Never populate this registry from client input or model-generated names.
    """
    from app.services.llm.ljh.doc_draft_tool import build_create_draft_tool

    from app.services.llm.ys.tools import get_draft_tool, get_edit_draft_tool
    from app.services.llm.ys.uploaded_tools import uploaded_document_tools
    from app.services.llm.yhs.runtime import create_company_information_tools

    return (
        AgentTool(
            name="check_ollama_health",
            description=(
                "Check whether the local Ollama server responds and whether the "
                "configured agent model is installed. Use when asked to check agent health."
            ),
            input_model=HealthCheckInput,
            handler=check_ollama_health,
            context=context,
        ),
        build_create_draft_tool(context),
        get_draft_tool(context),
        get_edit_draft_tool(context),
        *uploaded_document_tools(context),
        *create_company_information_tools(context),
    )
