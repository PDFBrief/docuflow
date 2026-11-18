"""Upload-edit question state in existing chat messages; no checkpoint tables."""
from copy import deepcopy

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.database import get_session_factory
from app.models import AgentConversation, AgentConversationMessage
from app.services.llm.contracts import ToolFailure

STATE_KEY = "_upload_edit"


class EditDialogueUnavailable(RuntimeError):
    pass


class DialogueReply(str):
    def __new__(cls, content, interaction=None):
        instance = super().__new__(cls, content)
        instance.interaction = interaction
        return instance


def latest_question_state(db, conversation_id):
    message = db.scalar(select(AgentConversationMessage).where(
        AgentConversationMessage.conversation_id == conversation_id,
        AgentConversationMessage.role == "user",
        AgentConversationMessage.interaction.op("?")(STATE_KEY),
    ).order_by(AgentConversationMessage.id.desc()).limit(1))
    return deepcopy((message.interaction or {}).get(STATE_KEY, {}).get("state")) if message else None


def cancel_question_turn(db, conversation_id, request_id, *, notice="삭제한 대화의 수정 질문은 종료됐습니다."):
    """Deleting any participating turn closes its questions, including older cards."""
    messages = db.scalars(select(AgentConversationMessage).where(
        AgentConversationMessage.conversation_id == conversation_id,
        AgentConversationMessage.role == "user",
        AgentConversationMessage.interaction.op("?")(STATE_KEY),
    ).with_for_update()).all()
    task_ids = {item.interaction[STATE_KEY]["state"]["task_id"] for item in messages
        if str(request_id) in item.interaction[STATE_KEY]["state"].get("participants", [])}
    for item in messages:
        metadata = deepcopy(item.interaction)
        saved = metadata[STATE_KEY]
        if saved["state"]["task_id"] in task_ids:
            saved["state"].update(phase="cancelled", question=None)
            saved["reply"] = {"content": notice,
                "interaction": {"type": "edit_result", "status": "cancelled"}}
            item.interaction = metadata


class DialogueStore:
    def __init__(self, context, factory=None):
        self.context = context
        self.factory = factory or get_session_factory()

    def allowed(self, db):
        if db.scalar(select(AgentConversation.id).where(
            AgentConversation.id == self.context.conversation_id,
            AgentConversation.owner_id == self.context.user_id,
            AgentConversation.announcement_id == self.context.announcement_id,
        )) is None:
            raise ToolFailure("permission_denied", "현재 사용자의 대화에서 수정 질문을 확인하지 못했습니다.")

    def message(self, db, *, lock=False):
        query = select(AgentConversationMessage).where(
            AgentConversationMessage.conversation_id == self.context.conversation_id,
            AgentConversationMessage.client_message_id == self.context.request_id,
            AgentConversationMessage.role == "user")
        message = db.scalar(query.with_for_update() if lock else query)
        if message is None:
            raise ToolFailure("not_found", "현재 요청의 채팅 기록을 찾지 못했습니다.")
        return message

    def recorded(self):
        with self.factory() as db:
            self.allowed(db)
            return deepcopy((self.message(db).interaction or {}).get(STATE_KEY))

    def load_question(self, question_id):
        with self.factory() as db:
            self.allowed(db)
            state = latest_question_state(db, self.context.conversation_id)
            if not state or state.get("phase") != "ask" or (state.get("question") or {}).get("id") != str(question_id):
                raise ToolFailure("revision_conflict", "이 수정 질문은 종료됐거나 다른 질문으로 바뀌었습니다. 현재 질문 카드를 확인해 주세요.")
            return state

    def save(self, state, reply=None):
        try:
            with self.factory() as db, db.begin():
                self.allowed(db)
                message = self.message(db, lock=True)
                state = deepcopy(state)
                if state["task_id"] == str(self.context.request_id):
                    previous = latest_question_state(db, self.context.conversation_id)
                    if previous and previous["task_id"] != state["task_id"] and previous.get("phase") == "ask":
                        cancel_question_turn(db, self.context.conversation_id, previous["task_id"],
                            notice="새 수정 요청으로 이전 수정 질문을 종료했습니다.")
                state["participants"] = list(dict.fromkeys([*state.get("participants", []), str(self.context.request_id)]))
                metadata = dict(message.interaction or {})
                metadata[STATE_KEY] = {"state": state, "reply": None if reply is None else {
                    "content": str(reply), "interaction": reply.interaction}}
                message.interaction = metadata
            return reply
        except SQLAlchemyError as error:
            raise EditDialogueUnavailable("Upload question chat state unavailable") from error
