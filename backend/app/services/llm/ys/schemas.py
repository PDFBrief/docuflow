"""Validated, model-visible arguments for a single scoped draft edit."""
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.services.llm.contracts import ToolInput


class GetDraftInput(ToolInput):
    draft_id: UUID | None = Field(default=None, description="조회 결과에서 확인한 초안 ID.")
    draft_title: str = Field(default="", max_length=500, description="초안을 구분할 제목. 생략하면 현재 공고의 초안을 조회한다.")
    section_id: UUID | None = Field(default=None, description="원문을 읽을 항목 ID.")
    text: str = Field(default="", max_length=8000, description="찾을 항목명 또는 정확한 원문. 중복 문구의 위치도 반환한다.")


class EditTarget(ToolInput):
    section_id: UUID = Field(description="수정할 기존 DraftSection의 ID. 추측하지 않는다.")
    original_text: str = Field(
        min_length=1, max_length=8000,
        description="현재 항목에서 수정할 정확한 원문. 공백과 줄바꿈도 일치해야 한다.",
    )
    start_offset: int | None = Field(
        default=None, ge=0,
        description="중복 문구를 구분하는 항목 내 0 기준 Unicode 코드포인트 위치. 모르면 생략한다.",
    )

    @model_validator(mode="after")
    def nonblank_target(self):
        if not self.original_text.strip():
            raise ValueError("Select nonblank original text.")
        return self


class EditDraftInput(ToolInput):
    draft_id: UUID = Field(description="사용자가 수정하도록 지정한 기존 초안 ID.")
    expected_revision: int = Field(ge=1, description="조회한 최신 초안 revision. 추측하지 않는다.")
    action: Literal["replace", "delete", "rewrite", "insert_after"]
    target: EditTarget
    replacement: str | None = Field(default=None, max_length=8000)
    instruction: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def validate_action(self):
        if self.action in ("replace", "insert_after"):
            if not self.replacement or not self.replacement.strip():
                raise ValueError("Replacement text is required; use delete for removal.")
        elif self.replacement is not None:
            raise ValueError("Deletion and rewriting must not supply replacement text.")
        if self.action == "rewrite":
            if not self.instruction or not self.instruction.strip():
                raise ValueError("Rewriting requires an instruction.")
        elif self.instruction is not None:
            raise ValueError("Only rewriting accepts an instruction.")
        return self
