"""Recover persisted chat progress without replaying a generation request."""
import uuid
from sqlalchemy import select, text
from app.models import AgentConversationMessage


def reply_for(db, conversation_id, request_id):
    return db.scalar(select(AgentConversationMessage).where(
        AgentConversationMessage.conversation_id == conversation_id,
        AgentConversationMessage.client_message_id == uuid.uuid5(conversation_id, str(request_id)),
        AgentConversationMessage.role == 'assistant'))


def generation_active(db, owner_id, announcement_id):
    # Inspect the existing session lock without taking it: a read must not block a sender.
    return bool(db.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM pg_locks
        WHERE locktype='advisory' AND granted AND objsubid=1
          AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
          AND classid=((hashtextextended(:key,0) >> 32) & 4294967295)::oid
          AND objid=(hashtextextended(:key,0) & 4294967295)::oid)
    """), {'key': f'agent-chat:{owner_id}:{announcement_id}'}))


def progress_for(db, message, owner_id, announcement_id):
    if reply_for(db, message.conversation_id, message.client_message_id):
        return {'stage': '완료', 'status': 'completed'}
    progress = (message.interaction or {}).get('progress') or {'stage': '요청 확인 중', 'status': 'running'}
    if progress.get('status') == 'failed':
        return progress
    if not generation_active(db, owner_id, announcement_id):
        return {'stage': '요청 처리가 중단되었습니다. 다시 시도해 주세요.', 'status': 'failed'}
    return {**progress, 'status': 'running'}


def pending_request(db, conversation_id, owner_id, announcement_id):
    message = db.scalar(select(AgentConversationMessage).where(
        AgentConversationMessage.conversation_id == conversation_id,
        AgentConversationMessage.role == 'user').order_by(AgentConversationMessage.id.desc()).limit(1))
    if message is None or reply_for(db, conversation_id, message.client_message_id):
        return None
    return {'clientMessageId': message.client_message_id, 'content': message.content,
            'replyToQuestionId': (message.interaction or {}).get('reply_to_question_id'),
            'progress': progress_for(db, message, owner_id, announcement_id)}
