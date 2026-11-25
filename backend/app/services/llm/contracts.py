"""Shared contracts for agent tool authors; context is never model input."""

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AttachedUpload(BaseModel):
    """Server-verified attachment reference; never a model-supplied selector."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    document_id: UUID
    version_id: UUID
    filename: str


class ResolvedEditTarget(BaseModel):
    """Immutable server-selected source and optional PDF value rectangles."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    document_id: UUID
    version_id: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    regions: tuple[dict[str, Any], ...] = ()


class AgentContext(BaseModel):
    """Server-owned scope, not proof of permission to an arbitrary resource.

    Handlers must check document/draft ownership and current access in the DB.
    request_id is the originating client message UUID, stable across retries.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    user_id: UUID
    announcement_id: str = Field(min_length=1)
    conversation_id: UUID
    request_id: UUID
    uploaded_attachments: tuple[AttachedUpload, ...] = ()
    resolved_edit_targets: tuple[ResolvedEditTarget, ...] = ()
    edit_dialogue_enabled: bool = False
    reply_to_question_id: UUID | None = None
    selected_draft_id: UUID | None = None
    recent_draft_id: UUID | None = None
    follows_draft: bool = False
    selected_draft_form_id: UUID | None = None
    stale_attachments: bool = False
    current_attachments: bool = False
    # The chat route queues drafts for the background worker; other callers
    # (tests, the worker itself) run the draft tool inline.
    background_drafts: bool = False


class ToolInput(BaseModel):
    """Base class for model-supplied arguments. Do not add auth scope here."""

    model_config = ConfigDict(extra="forbid")


class ToolSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: UUID
    version_id: UUID
    block_id: UUID | None = None
    native_block_id: UUID | None = None
    page_number: int | None = Field(default=None, ge=1)
    excerpt: str = ""
    # 작성과 검증에만 사용하는 원문입니다. API 응답과 DB 발췌에는 포함하지 않습니다.
    original_text: str = Field(default="", exclude=True)
    source_type: Literal["applicant", "company", "announcement", "template"] | None = None


ErrorCode = Literal[
    "invalid_arguments",
    "permission_denied",
    "not_found",
    "revision_conflict",
    "unavailable",
    "internal_error",
    "result_too_large",
    "batch_rejected",
]


class ToolError(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: ErrorCode
    message: str = Field(min_length=1)
    retryable: bool = False


class ToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["success", "needs_input", "error"]
    data: dict[str, Any] = Field(default_factory=dict)
    sources: list[ToolSource] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    error: ToolError | None = None

    @model_validator(mode="after")
    def consistent_status(self):
        if (self.status == "error") != (self.error is not None):
            raise ValueError("Only error results must contain an error.")
        if self.status == "needs_input" and not self.missing_information:
            raise ValueError("needs_input must describe the missing information.")
        if self.status == "success" and self.missing_information:
            raise ValueError("Missing information requires needs_input status.")
        return self

    @classmethod
    def failure(cls, code: ErrorCode, message: str, *, retryable: bool = False):
        return cls(
            status="error",
            error=ToolError(
                code=code,
                message=message,
                retryable=retryable,
            ),
        )


class ToolFailure(Exception):
    """Expected domain failure. The message must be safe for the user/model."""

    def __init__(self, code: ErrorCode, message: str, *, retryable: bool = False):
        self.result = ToolResult.failure(code, message, retryable=retryable)
        super().__init__(message)
