"""문서 초안 워크플로에서 공유하는 스키마와 접근 범위 검사입니다."""

from typing import Annotated, Literal, NotRequired, TypedDict
import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.services.llm.contracts import (
    AgentContext,
    ToolFailure,
    ToolInput,
    ToolResult,
    ToolSource,
)

FormSourceType = Literal["user_upload", "announcement"]
Readiness = Literal["ready", "pending", "failed", "unknown"]


class CreateDraftInput(ToolInput):
    """사용자 지시와 앞선 확인 단계에서 선택한 양식 정보입니다.

    처리기는 인증된 준비 건 안에서 ID를 다시 확인합니다.
    모델이 전달한 ID 자체를 권한 증거로 사용하지 않습니다.
    """

    instruction: str = Field(default="", max_length=2000)
    form_document_id: UUID | None = None
    include_announcement_sources: bool = True


class FormCandidate(TypedDict):
    document_id: UUID
    version_id: UUID | None
    source_type: FormSourceType
    name: str
    category: str | None
    extraction: Readiness
    embedding: Readiness
    # 원본 버전에 묶인 위치 ID·좌표·주변 구조. 한글 양식 로드 시 생성합니다.
    location_targets: NotRequired[list[dict]]


class FormBlock(TypedDict):
    block_id: UUID
    native_block_id: NotRequired[UUID]
    block_index: int
    block_type: str
    page_number: int | None
    content: str
    table_data: object | None
    source_locator: dict
    native_structure: NotRequired[dict]
    # docx 표의 칸 구조와 표 위 제목(form_slots 입력 자리 찾기용)
    slot_structure: NotRequired[dict]


class ParsedFormField(BaseModel):
    """양식 항목 하나에 대한 모델 출력입니다. 출처 번호는 실제 블록과 대조합니다."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(max_length=300)
    label_path: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        default_factory=list, max_length=8
    )
    hierarchy_unclear: bool = False
    writing_rules: list[str] = Field(default_factory=list, max_length=12)
    required: bool | None = None
    value_status: Literal["blank", "filled", "unclear"]
    existing_value: str | None = Field(default=None, max_length=2000)
    source_block_indexes: list[Annotated[int, Field(ge=0)]] = Field(
        min_length=1, max_length=12
    )
    target_block_index: int | None = Field(default=None, ge=0)
    target_row: int | None = Field(default=None, ge=0)
    target_column: int | None = Field(default=None, ge=0)
    target_marker: str | None = Field(default=None, max_length=100)
    target_acro_field: str | None = Field(default=None, max_length=255)


class ParsedForm(BaseModel):
    """항목별 초안 상태를 만드는 데 사용하는 구조화 출력입니다."""

    model_config = ConfigDict(extra="forbid")

    fields: list[ParsedFormField] = Field(max_length=100)


class FormFieldState(TypedDict):
    field_key: str
    field_label: str
    label_path: NotRequired[list[str]]
    position: int
    writing_rules: list[str]
    required: bool | None
    value_status: Literal["blank", "filled", "unclear"]
    existing_value: str | None
    fill_target: dict | None
    sources: list[ToolSource]


class DraftReviewItem(TypedDict):
    category: Literal["evidence", "location", "information"]
    message: str


class DraftSectionState(TypedDict, total=False):
    field_key: str
    field_label: str
    position: int
    writing_rules: dict
    fill_target: dict | None
    value_status: Literal["blank", "filled", "unclear"]
    content: str
    sources: list[ToolSource]
    missing_information: list[str]
    review_items: list[DraftReviewItem]
    status: Literal["generated", "needs_input"]


class DraftWorkflowState(TypedDict, total=False):
    # 서버가 관리하는 범위 정보입니다. CreateDraftInput 값으로 덮어쓰지 않습니다.
    context: AgentContext
    preparation_id: UUID
    instruction: str

    # 양식 목록·선택 정보와 처리 준비 상태입니다.
    form_candidates: list[FormCandidate]
    applicant_documents: list[FormCandidate]
    announcement_documents: list[FormCandidate]
    selected_form: FormCandidate
    form_document_id: UUID | None
    form_load_status: Literal["selection_required", "pending", "failed", "ready"]
    form_load_message: str
    form_blocks: list[FormBlock]
    form_load_warnings: list[str]
    form_field_extraction_status: Literal["ready", "no_fields"]
    form_fields: list[FormFieldState]
    form_extraction_warnings: list[str]
    field_evidence: list[list[ToolSource]]

    # 회사 정보 요약 문서 A의 상태입니다. 단락별 내용은 뒤 단계에서 불러옵니다.
    company_summary_status: Literal[
        "not_created",
        "queued",
        "running",
        "ready",
        "needs_review",
        "failed",
        "superseded",
    ]
    company_summary_latest_document_id: UUID | None
    company_summary_document_id: UUID | None
    company_summary_ready_for_draft: bool
    company_summary_stale: bool
    company_summary_unit_count: int
    company_summary_missing_information: list[str]
    include_announcement_sources: bool

    # 근거 기반 생성 결과와 저장 결과입니다.
    applicant_evidence: list[ToolSource]
    sections: list[DraftSectionState]
    missing_information: list[str]
    draft_id: UUID
    revision: int
    result: ToolResult


def _require_current_scope(db, context: AgentContext):
    """서버가 관리하는 ID로 대화와 준비 건의 접근 범위를 확인합니다."""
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
            "permission_denied",
            "현재 대화의 사용자 또는 공고 범위를 확인할 수 없습니다.",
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


def _normalize_text(value: str) -> str:
    """추출한 값이 원문에 있는지 비교할 수 있도록 공백을 정리합니다."""
    return " ".join(value.casefold().split())


def _is_blank_slot(value: object) -> bool:
    """빈 셀이나 명확한 빈칸 표식만 입력 위치로 인정합니다."""
    text = str(value or "").strip()
    if not text:
        return True
    if len(text) < 2:
        return False
    return bool(re.fullmatch(r"[\s_＿.．…·\-–—:：/\\()（）\[\]{}【】]+", text))
