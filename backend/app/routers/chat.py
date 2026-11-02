from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from app.core.auth import validate_auth_origin
from app.dependencies import get_current_user, get_db
from app.models import Announcement, User, AgentConversation, AgentConversationMessage
from app.schemas.chat import ChatHistory, ChatMessage, ChatMessageInput

router = APIRouter(prefix="/api/notices", tags=["agent chat"])


def message_view(message):
    return ChatMessage(
        id=str(message.id),
        clientMessageId=message.client_message_id,
        role=message.role,
        content=message.content,
        createdAt=message.created_at,
    )


def private(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie"


def require_announcement(db, announcement_id):
    if db.get(Announcement, announcement_id) is None:
        raise HTTPException(404, "공고를 찾을 수 없습니다.")


@router.get("/{announcement_id}/chat/messages", response_model=ChatHistory)
def history(
    announcement_id: str,
    response: Response,
    before: int | None = Query(None, ge=1),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    require_announcement(db, announcement_id)
    conversation = db.scalar(
        select(AgentConversation).where(
            AgentConversation.owner_id == user.id,
            AgentConversation.announcement_id == announcement_id,
        )
    )
    if conversation is None:
        return ChatHistory(conversationId=None, messages=[])
    query = select(AgentConversationMessage).where(
        AgentConversationMessage.conversation_id == conversation.id
    )
    if before is not None:
        query = query.where(AgentConversationMessage.id < before)
    messages = db.scalars(
        query.order_by(AgentConversationMessage.id.desc()).limit(limit + 1)
    ).all()
    return ChatHistory(
        conversationId=conversation.id,
        messages=[message_view(m) for m in reversed(messages[:limit])],
        hasMore=len(messages) > limit,
    )


@router.post(
    "/{announcement_id}/chat/messages",
    response_model=ChatMessage,
    dependencies=[Depends(validate_auth_origin)],
)
def send(
    announcement_id: str,
    payload: ChatMessageInput,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    private(response)
    require_announcement(db, announcement_id)
    try:
        db.execute(
            insert(AgentConversation)
            .values(owner_id=user.id, announcement_id=announcement_id)
            .on_conflict_do_nothing(index_elements=["owner_id", "announcement_id"])
        )
        conversation = db.scalar(
            select(AgentConversation).where(
                AgentConversation.owner_id == user.id,
                AgentConversation.announcement_id == announcement_id,
            )
        )
        db.execute(
            insert(AgentConversationMessage)
            .values(
                conversation_id=conversation.id,
                client_message_id=payload.clientMessageId,
                role="user",
                content=payload.content,
            )
            .on_conflict_do_nothing(
                index_elements=["conversation_id", "client_message_id"]
            )
        )
        message = db.scalar(
            select(AgentConversationMessage).where(
                AgentConversationMessage.conversation_id == conversation.id,
                AgentConversationMessage.client_message_id == payload.clientMessageId,
            )
        )
        if message.role != "user" or message.content != payload.content:
            raise HTTPException(
                409, "메시지 내용이 변경되었습니다. 다시 전송해 주세요."
            )
        conversation.updated_at = func.now()
        db.commit()
        return message_view(message)
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            503, "대화를 저장하지 못했습니다. 잠시 후 다시 시도해 주세요."
        ) from None
