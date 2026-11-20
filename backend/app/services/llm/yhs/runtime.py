"""Company A tools for the chat agent; one async DB session per tool call."""

from app.database import get_async_session_factory
from app.services.llm.contracts import AgentContext
from app.services.llm.tools import AgentTool
from .factory import create_company_information_registry
from .registry import TOOL_DESCRIPTIONS, TOOL_MODELS, information_result

COMPANY_TOOL_NAMES = (
    "search_company_information",
    "get_evidence_detail",
    "get_company_information_status",
    "get_missing_company_information",
    "get_eligibility_table",
    "get_submission_checklist",
    "search_notice",
)


def create_company_information_tools(
    context: AgentContext, *, session_factory=None,
) -> tuple[AgentTool, ...]:
    """Bind identity at registration and lazily open sessions on execution.

    Call through achat() on the application's event loop. Do not pass request
    sync sessions or retain a session across LLM requests. Closing the read-only
    session rolls back on success, failure and cancellation; subsequent calls
    get a fresh session even after a failed query.
    """
    def bind(name):
        async def handler(server_context, arguments):
            factory = session_factory or get_async_session_factory()
            async with factory() as session:
                registry = create_company_information_registry(session, context=server_context)
                payload = await registry.execute(
                    name, arguments.model_dump(), owner_id=str(server_context.user_id),
                )
                return information_result(payload)
        return handler

    return tuple(AgentTool(
        name=name,
        description=TOOL_DESCRIPTIONS[name] + " 현재 공고의 최신 회사정보 A만 조회한다.",
        input_model=TOOL_MODELS[name],
        handler=bind(name),
        context=context,
    ) for name in COMPANY_TOOL_NAMES)
