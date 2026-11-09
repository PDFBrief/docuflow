"""Server-owned tool definitions and health checks for the local agent."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict

from app.core.config import BACKEND_ROOT


class HealthCheckInput(BaseModel):
    """The local agent health check does not need model-supplied arguments."""

    model_config = ConfigDict(extra="forbid")


def check_ollama_health(_: BaseModel) -> str:
    """Check that Ollama responds and the configured agent model is installed."""
    from dotenv import load_dotenv

    load_dotenv(BACKEND_ROOT / ".env", override=False)
    base_url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    model = os.getenv("AGENT_MODEL_NAME", "qwen3:4b").strip()
    try:
        with httpx.Client(base_url=base_url, timeout=5, trust_env=False) as client:
            response = client.get("/api/tags")
            response.raise_for_status()
            payload = response.json()
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return "Ollama is reachable, but its model list response is invalid."
        installed = any(
            isinstance(item, dict) and item.get("name") == model for item in models
        )
        if installed:
            return f"Ollama is healthy and configured model '{model}' is installed."
        return f"Ollama is reachable, but configured model '{model}' is not installed."
    except (httpx.HTTPError, ValueError):
        return "Ollama is unavailable or did not return a valid health response."


@dataclass(frozen=True)
class AgentTool:
    """Handlers receive a validated input model and return text for the LLM.

    Input models should forbid extra fields. Bind authorization context in the
    handler on the server, rather than accepting user IDs from model arguments.
    """

    name: str
    description: str
    input_model: type[BaseModel]
    handler: Callable[[BaseModel], str]

    def definition(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name,
            "description": self.description,
            "parameters": self.input_model.model_json_schema(),
        }}


def get_agent_tools(*, user_id: UUID, announcement_id: str) -> tuple[AgentTool, ...]:
    """Return the server-owned tools available to this authenticated agent.

    Never populate this registry from client input or model-generated names.
    """
    return (AgentTool(
        name="check_ollama_health",
        description=(
            "Check whether the local Ollama server responds and whether the "
            "configured agent model is installed. Use when asked to check agent health."
        ),
        input_model=HealthCheckInput,
        handler=check_ollama_health,
    ),)
