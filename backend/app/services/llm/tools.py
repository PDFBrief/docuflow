"""Server-owned tool definitions; no application tools are enabled yet."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel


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
    """Register future tools here, scoped to this authenticated user and notice.

    Never populate this registry from client input or model-generated names.
    """
    return ()
