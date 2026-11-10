"""Scaffold for a source-grounded, per-announcement document draft tool.

Planned graph:
  authorize_and_inventory
    -> choose_form | ask_for_form | wait_for_form | fail
  choose_form -> load_selected_form -> company_summary
    -> announcement_sources | extract_form_fields
  announcement_sources -> extract_form_fields -> retrieve_applicant_evidence
    -> generate_grounded_sections -> persist_complete | persist_partial

The graph nodes and persistence are intentionally not implemented yet. Keep this
tool out of the live registry until the source adapters and save transaction exist.
"""

from typing import Literal, TypedDict
from uuid import UUID

from pydantic import Field
from sqlalchemy import or_, select

from app.services.llm.contracts import (
    AgentContext,
    ToolInput,
    ToolFailure,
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
    version_id: UUID | None
    source_type: FormSourceType
    name: str
    category: str | None
    extraction: Readiness
    embedding: Readiness


class FormBlock(TypedDict):
    block_id: UUID
    block_index: int
    block_type: str
    page_number: int | None
    content: str
    table_data: object | None
    source_locator: dict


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
    applicant_documents: list[FormCandidate]
    announcement_documents: list[FormCandidate]
    selected_form: FormCandidate
    form_document_id: UUID | None
    form_load_status: Literal["selection_required", "pending", "failed", "ready"]
    form_load_message: str
    form_blocks: list[FormBlock]

    # Company-information document A; the content units are loaded in a later node.
    company_summary_status: Literal[
        "not_created", "queued", "running", "ready", "needs_review", "failed", "superseded"
    ]
    company_summary_latest_document_id: UUID | None
    company_summary_document_id: UUID | None
    company_summary_ready_for_draft: bool
    company_summary_stale: bool
    company_summary_unit_count: int
    company_summary_missing_information: list[str]
    include_announcement_sources: bool

    # Grounded generation and persistence output.
    applicant_evidence: list[ToolSource]
    sections: list[DraftSectionState]
    missing_information: list[str]
    draft_id: UUID
    revision: int
    result: ToolResult


def _require_current_scope(db, context: AgentContext):
    """Check the conversation and preparation using server-owned identifiers."""
    from app.models import AgentConversation, Preparation

    conversation = db.scalar(
        select(AgentConversation.id).where(
            AgentConversation.id == context.conversation_id,
            AgentConversation.owner_id == context.user_id,
            AgentConversation.announcement_id == context.announcement_id,
        )
    )
    if conversation is None:
        raise ToolFailure(
            "permission_denied", "현재 대화의 사용자 또는 공고 범위를 확인할 수 없습니다."
        )

    preparation = db.scalar(
        select(Preparation).where(
            Preparation.owner_id == context.user_id,
            Preparation.announcement_id == context.announcement_id,
            Preparation.status != "archived",
        )
    )
    if preparation is None:
        raise ToolFailure("not_found", "현재 공고의 준비 공간을 찾을 수 없습니다.")
    return preparation


def authorize_and_inventory_node(state: DraftWorkflowState) -> dict:
    """Load scoped document candidates and current company-summary status.

    This node only inventories metadata. It never reads file contents, embeds
    documents, or trusts a document ID supplied by the model.
    """
    from app.database import get_session_factory
    from app.models import (
        Document,
        DocumentCategory,
        DocumentVersion,
    )
    from app.services.company_information_service import status_view
    from app.services.document_readiness import completed_embedding_version_ids

    # 사용자와 공고 범위는 모델 입력이 아니라 서버가 전달한 context를 씁니다.
    context = state["context"]
    with get_session_factory()() as db:
        # 대화와 준비 건이 현재 사용자·공고 범위에 있는지 확인합니다.
        preparation = _require_current_scope(db, context)
        preparation_id = preparation.id

        # 사용자 문서는 이 준비 건에 한정하고, 공고 문서는 현재 공고에 한정합니다.
        # 두 경우 모두 삭제된 문서와 현재 버전이 아닌 파일은 제외합니다.
        rows = db.execute(
            select(Document, DocumentVersion, DocumentCategory.name)
            .outerjoin(
                DocumentVersion,
                (DocumentVersion.document_id == Document.id)
                & DocumentVersion.is_current.is_(True),
            )
            .outerjoin(DocumentCategory, DocumentCategory.id == Document.category_id)
            .where(
                Document.deleted_at.is_(None),
                or_(
                    (Document.source_type == "user_upload")
                    & (Document.owner_id == context.user_id)
                    & (Document.preparation_id == preparation.id),
                    (Document.source_type == "announcement")
                    & (Document.announcement_id == context.announcement_id),
                ),
            )
            .order_by(Document.source_type, Document.created_at, Document.id)
        ).all()

        # 압축 파일 자체는 양식 후보에서 빼고, 임베딩이 끝난 버전을 확인합니다.
        version_ids = [
            version.id
            for document, version, _ in rows
            if version is not None and not document.name.lower().endswith(".zip")
        ]
        embedded_ids = completed_embedding_version_ids(db) if version_ids else set()

        # 파일 내용 대신 이름, 출처, 추출·임베딩 상태만 상태에 담습니다.
        applicant_documents: list[FormCandidate] = []
        announcement_documents: list[FormCandidate] = []
        for document, version, category in rows:
            # ZIP containers are not selectable forms; extracted children remain
            # independently visible in the inventory.
            if document.name.lower().endswith(".zip"):
                continue
            # 아직 다운로드/추출 전이면 pending, 실패했으면 failed로 표시합니다.
            if version is None:
                extraction: Readiness = (
                    "failed" if document.download_status == "failed" else "pending"
                )
                embedding: Readiness = "pending"
            else:
                extraction = (
                    "ready"
                    if version.extraction_status == "completed"
                    else "failed"
                    if version.extraction_status == "failed"
                    else "pending"
                )
                embedding = (
                    "ready"
                    if version.id in embedded_ids
                    else "failed"
                    if extraction == "failed"
                    else "pending"
                )
            candidate: FormCandidate = {
                "document_id": document.id,
                "version_id": version.id if version is not None else None,
                "source_type": document.source_type,
                "name": document.name,
                "category": category,
                "extraction": extraction,
                "embedding": embedding,
            }
            if document.source_type == "user_upload":
                applicant_documents.append(candidate)
            else:
                announcement_documents.append(candidate)

        # 요약 서비스가 최신성까지 검사한 상태와 사용 가능 버전을 알려줍니다.
        company_status = status_view(db, context.user_id, context.announcement_id)

    # 회사 요약의 누락 정보도 후속 초안 상태에 넘겨 사용자에게 알릴 수 있게 합니다.
    available_id = company_status.get("availableDocumentId")
    latest_id = company_status.get("id")
    return {
        "preparation_id": preparation_id,
        "form_candidates": [*applicant_documents, *announcement_documents],
        "applicant_documents": applicant_documents,
        "announcement_documents": announcement_documents,
        "form_document_id": state.get("form_document_id"),
        "company_summary_status": company_status.get("status", "not_created"),
        "company_summary_latest_document_id": UUID(latest_id) if latest_id else None,
        "company_summary_document_id": UUID(available_id) if available_id else None,
        "company_summary_ready_for_draft": bool(company_status.get("readyForDraft")),
        "company_summary_stale": bool(company_status.get("stale")),
        "company_summary_unit_count": int(company_status.get("unitCount") or 0),
        "company_summary_missing_information": company_status.get(
            "missingInformation", []
        ),
    }


def load_selected_form_node(state: DraftWorkflowState) -> dict:
    """Re-authorize the selected current form version and load ordered blocks."""
    from app.database import get_session_factory
    from app.models import Document, DocumentBlock, DocumentCategory, DocumentVersion
    from app.services.document_readiness import completed_embedding_version_ids

    # 다음 호출에서 전달된 ID도 반드시 DB에서 다시 범위를 검증합니다.
    document_id = state.get("form_document_id")
    if document_id is None:
        return {
            "form_load_status": "selection_required",
            "form_load_message": "사용할 신청서를 먼저 선택해 주세요.",
            "form_blocks": [],
        }

    context = state["context"]
    with get_session_factory()() as db:
        preparation = _require_current_scope(db, context)
        # 사용자 업로드는 현재 준비 건에서, 공고 파일은 현재 공고에서만 찾습니다.
        row = db.execute(
            select(Document, DocumentVersion, DocumentCategory.name)
            .outerjoin(
                DocumentVersion,
                (DocumentVersion.document_id == Document.id)
                & DocumentVersion.is_current.is_(True),
            )
            .outerjoin(DocumentCategory, DocumentCategory.id == Document.category_id)
            .where(
                Document.id == document_id,
                Document.deleted_at.is_(None),
                or_(
                    (Document.source_type == "user_upload")
                    & (Document.owner_id == context.user_id)
                    & (Document.preparation_id == preparation.id),
                    (Document.source_type == "announcement")
                    & (Document.announcement_id == context.announcement_id),
                ),
            )
        ).first()
        if row is None:
            raise ToolFailure(
                "permission_denied",
                "선택한 문서를 현재 공고 준비 공간에서 사용할 수 없습니다.",
            )

        document, version, category = row
        if document.name.lower().endswith(".zip"):
            return {
                "form_load_status": "failed",
                "form_load_message": "압축 파일 안의 문서를 선택해 주세요.",
                "form_blocks": [],
            }
        if version is None:
            failed = document.download_status == "failed"
            return {
                "form_load_status": "failed" if failed else "pending",
                "form_load_message": (
                    "신청서 파일을 내려받지 못했습니다. 다른 파일을 선택해 주세요."
                    if failed
                    else "신청서 파일을 준비하고 있습니다. 잠시 후 다시 시도해 주세요."
                ),
                "form_blocks": [],
            }
        if version.extraction_status == "failed":
            return {
                "form_load_status": "failed",
                "form_load_message": "신청서에서 글자를 읽지 못했습니다. 다른 파일을 선택해 주세요.",
                "form_blocks": [],
            }
        if version.extraction_status != "completed":
            return {
                "form_load_status": "pending",
                "form_load_message": "신청서의 텍스트를 추출하고 있습니다. 잠시 후 다시 시도해 주세요.",
                "form_blocks": [],
            }

        # DB의 준비도 판정으로 현재 버전의 임베딩 완료 여부를 다시 확인합니다.
        if version.id not in completed_embedding_version_ids(db):
            return {
                "form_load_status": "pending",
                "form_load_message": "신청서 검색용 임베딩을 준비하고 있습니다. 잠시 후 다시 시도해 주세요.",
                "form_blocks": [],
            }

        blocks = db.scalars(
            select(DocumentBlock)
            .where(DocumentBlock.version_id == version.id)
            .order_by(DocumentBlock.block_index)
        ).all()
        if not blocks:
            return {
                "form_load_status": "failed",
                "form_load_message": "신청서에서 읽을 수 있는 항목을 찾지 못했습니다.",
                "form_blocks": [],
            }

        # 이후 항목 추출 노드가 출처 위치를 보존하도록 원문 블록 순서와 ID를 전달합니다.
        selected_form: FormCandidate = {
            "document_id": document.id,
            "version_id": version.id,
            "source_type": document.source_type,
            "name": document.name,
            "category": category,
            "extraction": "ready",
            "embedding": "ready",
        }
        form_blocks: list[FormBlock] = [
            {
                "block_id": block.id,
                "block_index": block.block_index,
                "block_type": block.block_type,
                "page_number": block.page_number,
                "content": block.content,
                "table_data": block.table_data,
                "source_locator": block.source_locator or {},
            }
            for block in blocks
        ]

    return {
        "selected_form": selected_form,
        "form_load_status": "ready",
        "form_load_message": "",
        "form_blocks": form_blocks,
    }


def route_after_form_inventory(
    state: DraftWorkflowState,
) -> Literal[
    "ask_for_form", "ask_for_form_selection", "wait_for_form", "load_selected_form"
]:
    """Select one in-scope, processed form or stop for a user decision."""
    candidates = state.get("form_candidates", [])
    if not candidates:
        return "ask_for_form"

    selected_id = state.get("form_document_id")
    if selected_id is None:
        # Inventory cannot distinguish a blank form from a supporting document.
        # Require an explicit choice, even when there is only one file.
        return "ask_for_form_selection"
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
    return "load_selected_form"


def route_after_form_load(
    state: DraftWorkflowState,
) -> Literal["ask_for_form_selection", "wait_for_form", "ask_for_form", "load_company_summary"]:
    """Send ready text blocks onward; ask again or wait when unavailable."""
    status = state.get("form_load_status")
    if status == "ready":
        return "load_company_summary"
    if status == "pending":
        return "wait_for_form"
    if status == "failed":
        return "ask_for_form"
    return "ask_for_form_selection"


def route_after_company_summary(
    state: DraftWorkflowState,
) -> Literal[
    "wait_for_company_information",
    "retrieve_company_information",
    "load_announcement_sources",
    "extract_form_fields",
]:
    """Wait for A, use a fresh ready A, or continue with other sources."""
    if state.get("company_summary_status") in ("queued", "running"):
        return "wait_for_company_information"
    if (
        state.get("company_summary_ready_for_draft")
        and state.get("company_summary_document_id") is not None
    ):
        return "retrieve_company_information"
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
