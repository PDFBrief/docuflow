from datetime import datetime
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ChatMessageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clientMessageId: UUID
    content: str = Field(min_length=1, max_length=20000)
    replyToQuestionId: UUID | None = None
    draftMessageId: UUID | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if self.replyToQuestionId and self.draftMessageId:
            raise ValueError("Select one chat target.")
        return self

    @field_validator("content")
    @classmethod
    def validate_content(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Message cannot be blank")
        return value


class ChatMessage(BaseModel):
    turnId: UUID
    id: str
    clientMessageId: UUID
    role: Literal["user", "assistant"]
    content: str
    createdAt: datetime
    interaction: dict | None = None


class ChatReply(ChatMessage):
    assistantMessage: ChatMessage


class ChatHistory(BaseModel):
    conversationId: UUID | None
    messages: list[ChatMessage]
    hasMore: bool = False
    agentAvailable: bool = True
    activeQuestionId: UUID | None = None
    activeQuestion: ChatMessage | None = None
    pendingRequest: 'PendingChatRequest | None' = None


class ChatProgress(BaseModel):
    stage: str = Field(max_length=200)
    status: Literal["running", "completed", "failed"] = "running"
    completed: int | None = Field(default=None, ge=0)
    total: int | None = Field(default=None, gt=0)


class PendingChatRequest(BaseModel):
    clientMessageId: UUID
    content: str
    replyToQuestionId: UUID | None = None
    progress: ChatProgress


ChatHistory.model_rebuild()
