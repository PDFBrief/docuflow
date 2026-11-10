"""Scaffold for a source-grounded, per-announcement document draft tool.

Planned graph:
  authorize_and_inventory
    -> choose_form | ask_for_form | wait_for_form | fail
  choose_form -> company_summary
    -> announcement_sources | extract_form_fields
  announcement_sources -> extract_form_fields -> retrieve_applicant_evidence
    -> generate_grounded_sections -> persist_complete | persist_partial

The graph nodes and persistence are intentionally not implemented yet. Keep this
tool out of the live registry until the source adapters and save transaction exist.
"""

from typing import Literal, TypedDict
from uuid import UUID

from pydantic import Field

from app.services.llm.contracts import (
    AgentContext,
    ToolInput,
    ToolResult,
    ToolSource,
)
from app.services.llm.tools import AgentTool

FormSourceType = Literal["user_upload", "announcement"]
Readiness = Literal["ready", "pending", "failed", "unknown"]


class CreateDraftInput(ToolInput):
    """Optional user instruction and a form choice from a prior clarification.

    The handler must resolve the ID again inside the authenticated preparation;
    model-provided IDs are never authorization evidence.
    """

    instruction: str = Field(default="", max_length=2000)
    form_document_id: UUID | None = None


class FormCandidate(TypedDict):
    document_id: UUID
    version_id: UUID
    source_type: FormSourceType
    name: str
    extraction: Readiness
    embedding: Readiness


class DraftSectionState(TypedDict, total=False):
    field_key: str
    field_label: str
    position: int
    writing_rules: dict
    content: str
    sources: list[ToolSource]
    missing_information: list[str]
    status: Literal["generated", "needs_input"]


class DraftWorkflowState(TypedDict, total=False):
    # Server-owned scope. Never copy these values from CreateDraftInput.
    context: AgentContext
    preparation_id: UUID
    instruction: str

    # Form inventory / selection and pipeline readiness.
    form_candidates: list[FormCandidate]
    selected_form: FormCandidate
    form_document_id: UUID | None

    # Optional source adapters; company summary storage is not decided yet.
    company_summary_status: Literal["found", "missing", "unavailable", "unconfigured"]
    company_summary: dict
    include_announcement_sources: bool
    announcement_context: list[dict]

    # Grounded generation and persistence output.
    applicant_evidence: list[ToolSource]
    sections: list[DraftSectionState]
    missing_information: list[str]
    draft_id: UUID
    revision: int
    result: ToolResult


def route_after_form_inventory(
    state: DraftWorkflowState,
) -> Literal[
    "ask_for_form", "ask_for_form_selection", "wait_for_form", "load_company_summary"
]:
    """Select one in-scope, processed form or stop for a user decision."""
    candidates = state.get("form_candidates", [])
    if not candidates:
        return "ask_for_form"

    selected_id = state.get("form_document_id")
    if selected_id is None:
        if len(candidates) != 1:
            return "ask_for_form_selection"
        selected = candidates[0]
    else:
        selected = next(
            (
                candidate
                for candidate in candidates
                if candidate["document_id"] == selected_id
            ),
            None,
        )
        if selected is None:
            return "ask_for_form_selection"

    if selected["extraction"] == "failed" or selected["embedding"] == "failed":
        return "ask_for_form"
    if selected["extraction"] != "ready" or selected["embedding"] != "ready":
        return "wait_for_form"
    return "load_company_summary"


def route_after_company_summary(
    state: DraftWorkflowState,
) -> Literal["load_announcement_sources", "extract_form_fields"]:
    """Continue with optional announcement evidence, or skip that source."""
    if state.get("include_announcement_sources", False):
        return "load_announcement_sources"
    return "extract_form_fields"


def route_after_generation(
    state: DraftWorkflowState,
) -> Literal["persist_complete", "persist_partial"]:
    """Keep a partial draft visible while marking every unsupported field."""
    if state.get("missing_information"):
        return "persist_partial"
    return "persist_complete"


def create_draft_handler(
    context: AgentContext,
    input_data: CreateDraftInput,
) -> ToolResult:
    """Placeholder until DB inventory, retrieval, generation, and saving are wired."""
    del context, input_data
    return ToolResult.failure(
        "unavailable",
        "문서 초안 작성 흐름은 아직 준비 중입니다.",
    )


def build_create_draft_tool(context: AgentContext) -> AgentTool:
    """Build the scoped tool instance; do not register it until implementation."""
    return AgentTool(
        name="create_document_draft",
        description=(
            "Prepare a draft from an application form and verified information "
            "in the current user's documents. Unsupported fields must be returned "
            "as missing information, never invented."
        ),
        input_model=CreateDraftInput,
        handler=create_draft_handler,
        context=context,
    )
