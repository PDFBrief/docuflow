"""Follow-up actions offered under an agent answer.

A tool result decides which next steps are possible; the model never invents them.
Each tool module declares its actions next to its tools (for example yhs/actions.py),
and this module only selects them. The user sees the label alone: the id and the
tool calls stay on the server, so a choice is resolved without reading free text.

Not wired into the chat yet: the agent graph and the chat screen use it after the
team's tool folders are merged.
"""
from dataclasses import dataclass, field
from typing import Callable, Iterable

MAX_ACTIONS = 3


@dataclass(frozen=True)
class ToolCall:
    """One call of a registered agent tool with arguments taken from a tool result."""
    tool: str
    arguments: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Action:
    id: str                       # stable, server-side only
    label: str                    # the only text the user sees
    calls: tuple[ToolCall, ...]   # what choosing the action runs


# An offer reads one raw tool result and returns an action, or None when the
# result gives nothing to continue with.
Offer = Callable[[dict], "Action | None"]


def suggest(tool_name: str, payload: dict, catalog: dict[str, Iterable[Offer]],
            available_tools: Iterable[str] | None = None, limit: int = MAX_ACTIONS) -> list[Action]:
    """Actions for one tool result, in catalog order, at most `limit`.

    An action is dropped when it needs a tool this conversation does not have, so
    nothing is offered that could not run. A malformed result never breaks the answer.
    """
    tools = set(available_tools) if available_tools is not None else None
    actions, seen = [], set()
    for offer in catalog.get(tool_name, ()):
        try:
            action = offer(payload)
        except (KeyError, TypeError, ValueError, AttributeError):
            action = None
        if action is None or action.id in seen:
            continue
        if tools is not None and any(call.tool not in tools for call in action.calls):
            continue
        seen.add(action.id)
        actions.append(action)
        if len(actions) >= limit:
            break
    return actions


def for_user(actions: Iterable[Action]) -> list[dict]:
    """What the chat screen receives: a label to show and an id to send back."""
    return [{"id": action.id, "label": action.label} for action in actions]


def default_catalog() -> dict[str, tuple[Offer, ...]]:
    """Actions of every tool module. Other modules add their catalogs here when merged."""
    from app.services.llm.yhs.actions import ACTIONS as company_actions
    return {**company_actions}
