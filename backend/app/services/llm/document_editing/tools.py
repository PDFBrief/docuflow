"""Adapter for the existing server-owned agent tool registry."""
from app.services.llm.contracts import AgentContext, ToolResult
from .schemas import EditDraftInput
from .service import edit_draft


def handle_edit_draft(context: AgentContext, arguments: EditDraftInput) -> ToolResult:
    return edit_draft(context, arguments)


def get_edit_draft_tool(context: AgentContext):
    from app.services.llm.tools import AgentTool

    return AgentTool(
        name="edit_draft",
        description=(
            "기존 신청서 초안의 문구 교체(replace), 삭제(delete), 재작성(rewrite), "
            "뒤에 추가(insert_after)를 요청할 때 사용한다. draft_id, 최신 expected_revision, "
            "target.section_id와 정확한 original_text가 필요하다. 중복 문구는 항목 내 "
            "0부터 시작하는 글자 위치 start_offset으로 구분한다. 페이지·줄 번호만으로 위치를 추측하지 않는다. "
            "식별자나 버전을 지어내지 말고, 대상이나 요청 의도가 불분명하면 먼저 질문한다. "
            "수정 방법에 관한 일반 질문이나 의견 요청만으로 실행하지 않는다."
        ),
        input_model=EditDraftInput, handler=handle_edit_draft, context=context,
    )
