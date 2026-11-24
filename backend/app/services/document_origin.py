"""에이전트를 통해 들어온 문서를 골라 회사정보 A와 초안 근거에서 뺍니다.

준비 건 화면 업로드와 에이전트 채팅 첨부는 둘 다 user_upload이고, 처리 작업도 둘 다
chat-upload-v1(백그라운드 처리)이라 저장 정보로는 구분되지 않습니다. 대신 채팅 첨부는
사용자 메시지 끝에 "첨부파일: … / 문서 ID: … / 버전 ID: …" 꼬리말로 남습니다
(AgentChatPanel → llm/chat_attachments.FOOTER). 이 꼬리말에 나온 문서를 에이전트 업로드로 봅니다.
에이전트가 고친 문서 버전(artifacts.uploaded_text_edit)과 에이전트가 만든 초안 파일
(source_type=generated)도 회사 자료가 아닙니다.
"""
from uuid import UUID

from sqlalchemy import select

from app.models import AgentConversation, AgentConversationMessage, DocumentVersion


def agent_uploaded_document_ids(db, owner_id, announcement_id) -> list[UUID]:
    """이 사용자·공고의 채팅에 첨부된 문서 ID들."""
    from app.services.llm.chat_attachments import split_attachment_footer

    contents = db.scalars(
        select(AgentConversationMessage.content)
        .join(AgentConversation, AgentConversation.id == AgentConversationMessage.conversation_id)
        .where(
            AgentConversation.owner_id == owner_id,
            AgentConversation.announcement_id == announcement_id,
            AgentConversationMessage.role == "user",
            AgentConversationMessage.content.contains("첨부파일:"),
        )
    ).all()
    found: dict[UUID, None] = {}
    for content in contents:
        _, refs = split_attachment_footer(content or "")
        for ref in refs:
            found[ref.document_id] = None
    return list(found)


def not_agent_edited():
    """에이전트가 고친 버전이 아닌 조건(현재 버전에 함께 씁니다)."""
    return DocumentVersion.artifacts["uploaded_text_edit"].is_(None)
