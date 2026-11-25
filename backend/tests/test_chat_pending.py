"""Progress recovery must never replay generation or spin after a worker exits."""
from uuid import uuid4, uuid5
from unittest.mock import patch
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session
from app.models import AgentConversationMessage as Message
from app.services import chat_pending as svc
from app.schemas.chat import ChatHistory


@pytest.fixture
def chat():
    engine = sa.create_engine('sqlite://')
    meta = sa.MetaData()
    sa.Table(Message.__tablename__, meta, *[
        sa.Column(c.name, sa.JSON() if isinstance(c.type, JSONB) else c.type,
                  primary_key=c.primary_key, nullable=True) for c in Message.__table__.columns])
    meta.create_all(engine)
    with Session(engine) as db:
        conversation, request, owner = uuid4(), uuid4(), uuid4()
        msg = Message(id=1, conversation_id=conversation, client_message_id=request,
                      role='user', content='신청서 작성해줘', interaction={'progress': {'stage': '작성 중', 'status': 'running'}})
        db.add(msg); db.commit()
        yield db, msg, owner
    engine.dispose()


def test_running_request_is_restored_from_persisted_message(chat):
    db, msg, owner = chat
    with patch.object(svc, 'generation_active', return_value=True):
        value = svc.pending_request(db, msg.conversation_id, owner, 'notice')
    assert value['clientMessageId'] == msg.client_message_id
    assert value['progress']['status'] == 'running'
    assert ChatHistory(conversationId=msg.conversation_id, messages=[], pendingRequest=value).pendingRequest is not None


def test_finished_reply_wins_over_stale_running_progress(chat):
    db, msg, owner = chat
    db.add(Message(id=2, conversation_id=msg.conversation_id,
                   client_message_id=uuid5(msg.conversation_id, str(msg.client_message_id)), role='assistant', content='완료', interaction={}))
    db.commit()
    assert svc.pending_request(db, msg.conversation_id, owner, 'notice') is None
    assert svc.progress_for(db, msg, owner, 'notice')['status'] == 'completed'


def test_stopped_server_does_not_leave_an_infinite_spinner(chat):
    db, msg, owner = chat
    with patch.object(svc, 'generation_active', return_value=False):
        assert svc.pending_request(db, msg.conversation_id, owner, 'notice')['progress']['status'] == 'failed'


def test_completed_label_without_reply_remains_waiting_while_active(chat):
    db, msg, owner = chat
    msg.interaction = {'progress': {'stage': '저장 중', 'status': 'completed'}}
    with patch.object(svc, 'generation_active', return_value=True):
        assert svc.progress_for(db, msg, owner, 'notice')['status'] == 'running'


def test_other_conversation_has_no_recovered_request(chat):
    db, _, owner = chat
    assert svc.pending_request(db, uuid4(), owner, 'other') is None


def test_failed_request_is_not_resumed_as_running(chat):
    db, msg, owner = chat
    msg.interaction = {'progress': {'stage': '실패', 'status': 'failed'}}
    with patch.object(svc, 'generation_active') as active:
        assert svc.progress_for(db, msg, owner, 'notice')['status'] == 'failed'
        active.assert_not_called()
