"""Bind chat attachment footers to owned uploads, independently of LLM history."""
import re
import logging
from uuid import UUID

from sqlalchemy import select

from app.database import get_session_factory
from app.models import AgentConversation, AgentConversationMessage, Document, DocumentVersion, Preparation
from .contracts import AttachedUpload, ToolFailure

log = logging.getLogger(__name__)
MENTION = re.compile(r"첨부(?:한|된)?\s*(?:파일|문서|PDF|자료)|(?:이|해당|그)\s*(?:파일|문서|PDF)|(?:방금|아까|전에)\s*(?:올린|올려준|업로드한)", re.IGNORECASE)
FILENAME = re.compile(r"\.(?:pdf|docx?|hwpx?|xlsx?|txt)(?![A-Za-z0-9_])", re.IGNORECASE)
UUID_TEXT = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
FOOTER = re.compile(
    r"첨부파일: (?P<filename>[^\r\n]+)\r?\n문서 ID: (?P<document>" + UUID_TEXT +
    r") / 버전 ID: (?P<version>" + UUID_TEXT + r")\r?\n처리 상태: "
    r"(?:완료|처리 중 — 완료 후 초안 작성에 사용 가능)"
)


def mentioned_attachment_names(content, filenames):
    """Match longer names first so 'a.pdf' does not select 'copy_a.pdf'."""
    found = []
    remaining = content
    for name in sorted(set(filenames), key=lambda value: (-len(value), value)):
        if name in remaining:
            found.append(name)
            remaining = remaining.replace(name, " " * len(name))
    return found


def split_attachment_footer(content):
    """Strip only the exact frontend's complete, trailing attachment blocks."""
    for separator in re.finditer(r"\r?\n\r?\n(?=첨부파일: )", content):
        tail = content[separator.end():]
        blocks = re.split(r"\r?\n\r?\n", tail.strip())
        matches = [FOOTER.fullmatch(block) for block in blocks]
        if matches and all(matches):
            refs = tuple(AttachedUpload(document_id=UUID(m["document"]),
                version_id=UUID(m["version"]), filename=m["filename"]) for m in matches)
            return content[:separator.start()].strip(), refs
    return content, ()


def bind_chat_attachments(context, content, *, session_factory=None, allow_stale=False):
    """Current attachments win; deictic follow-ups may use the same chat's last upload."""
    instruction, refs = split_attachment_footer(content)
    current = bool(refs)
    if current and not instruction:
        raise ToolFailure("invalid_arguments", "첨부한 파일에 수행할 요청을 함께 입력해 주세요.")
    deictic = bool(MENTION.search(instruction))
    if not refs and not deictic and not FILENAME.search(instruction):
        return context, content
    with (session_factory or get_session_factory())() as db:
        conversation = db.scalar(select(AgentConversation).where(
            AgentConversation.id == context.conversation_id,
            AgentConversation.owner_id == context.user_id,
            AgentConversation.announcement_id == context.announcement_id))
        if conversation is None:
            raise ToolFailure("not_found", "현재 사용자의 채팅 세션을 확인하지 못했습니다.")
        if not refs:
            anchor = db.scalar(select(AgentConversationMessage.id).where(
                AgentConversationMessage.conversation_id == context.conversation_id,
                AgentConversationMessage.client_message_id == context.request_id,
                AgentConversationMessage.role == "user"))
            if anchor is None:
                return context, content
            previous = db.scalars(select(AgentConversationMessage.content).where(
                AgentConversationMessage.conversation_id == context.conversation_id,
                AgentConversationMessage.role == "user", AgentConversationMessage.id < anchor,
                AgentConversationMessage.content.contains("첨부파일:")
            ).order_by(AgentConversationMessage.id.desc()).execution_options(yield_per=50))
            try:
                for message in previous:
                    _, candidates = split_attachment_footer(message)
                    if deictic and candidates:
                        refs = candidates
                        break
                    names = mentioned_attachment_names(instruction, (ref.filename for ref in candidates))
                    named = tuple(ref for ref in candidates if ref.filename in names)
                    if named:
                        refs = named
                        break
            finally:
                previous.close()
            if not refs:
                return context, content
        verified = {}
        stale = False
        for ref in refs:
            row = db.execute(select(Document, DocumentVersion).join(
                Preparation, Preparation.id == Document.preparation_id).join(
                DocumentVersion, (DocumentVersion.document_id == Document.id) & DocumentVersion.is_current.is_(True))
                .where(Document.id == ref.document_id, Document.owner_id == context.user_id,
                    Document.source_type == "user_upload", Document.deleted_at.is_(None),
                    Preparation.owner_id == context.user_id, Preparation.announcement_id == context.announcement_id,
                    Preparation.status != "archived")).first()
            if row is None or row[0].name != ref.filename:
                raise ToolFailure("not_found", "첨부 문서를 현재 준비 폴더에서 확인하지 못했습니다. 파일을 다시 첨부해 주세요.")
            document, version = row
            referenced = db.get(DocumentVersion, ref.version_id)
            if referenced is None or referenced.document_id != document.id:
                raise ToolFailure("not_found", "첨부 문서와 버전이 일치하지 않습니다.")
            previous_edit = (version.artifacts or {}).get("uploaded_text_edit", {})
            own_retry = (previous_edit.get("request_id") == str(context.request_id) and
                         previous_edit.get("previous_version_id") == str(ref.version_id))
            if current and version.id != ref.version_id and not own_retry:
                if not allow_stale:
                    raise ToolFailure("revision_conflict", "첨부 후 문서 버전이 변경됐습니다. 최신 파일을 다시 첨부해 주세요.")
                stale = True
            bound = ref if current else ref.model_copy(update={"version_id": version.id})
            if ref.document_id in verified and verified[ref.document_id].version_id != bound.version_id:
                raise ToolFailure("revision_conflict", "같은 문서의 서로 다른 버전이 첨부되어 있습니다.")
            verified[ref.document_id] = bound
    log.info("chat_attachments_bound request_id=%s conversation_id=%s count=%s source=%s",
             context.request_id, context.conversation_id, len(verified), "current" if current else "history")
    return context.model_copy(update={"uploaded_attachments": tuple(verified.values()),
        "stale_attachments": stale, "current_attachments": current}), instruction
