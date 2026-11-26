"""Adapter for the existing server-owned agent tool registry."""
from app.services.chat_progress import report_progress
import logging
from uuid import UUID

from app.services.llm.contracts import AgentContext, ToolFailure, ToolResult
from .schemas import DraftFieldValues, EditDraftInput, GetDraftInput, SelectedDraftFields
from .service import edit_draft, get_draft
from .files import refresh_draft_file

log = logging.getLogger(__name__)


def handle_get_draft(context: AgentContext, arguments: GetDraftInput) -> ToolResult:
    return get_draft(context, arguments)


def handle_edit_draft(context: AgentContext, arguments: EditDraftInput | SelectedDraftFields | DraftFieldValues) -> ToolResult:
    report_progress("초안 수정 내용 반영 중")
    result = edit_draft(context, arguments)
    if result.status != "success":
        return result
    data = dict(result.data)
    try:
        report_progress("수정된 문서 파일 저장 중")
        data.update(refresh_draft_file(context, UUID(data["draft_id"]), data["revision"]))
        data["file_status"] = "ready"
    except Exception as error:
        log.exception("초안 파일 갱신 실패 | draft=%s", arguments.draft_id)
        reason = error.result.error.message if isinstance(error, ToolFailure) else "파일 갱신 중 오류가 발생했습니다. 같은 수정 요청을 다시 전송해 주세요."
        data["file_status"] = "pending"
        return ToolResult(status="needs_input", data=data,
                          missing_information=["초안 내용은 저장되었습니다. " + reason])
    response = ToolResult(status="success", data=data)
    if len(response.model_dump_json()) > 20000:
        data["changes"] = [{"section_id": c["section_id"], "action": c["action"]} for c in data.get("changes", [])]
        data["change_text_omitted"] = True
    return ToolResult(status="success", data=data)


def get_draft_tool(context: AgentContext):
    from app.services.llm.tools import AgentTool

    return AgentTool(
        name="get_draft",
        description=(
            "현재 사용자와 공고의 초안·최신 revision·항목 ID·원문을 조회한다. "
            "편집 전 text에 항목명이나 대상 문구를 넣어 조회한다. 여러 초안이면 제목으로 선택한다. "
            "항목 값 전체를 바꾸려면 field_label로 조회한다. 방금 작성한 초안을 요청한 경우 latest_created를 사용한다. "
            "여러 항목이면 section_id로 원문을 다시 읽는다. content_truncated와 content_start_offset을 확인한다. "
            "중복 원문의 matches에서 사용자가 지정한 위치를 선택한다."
        ),
        input_model=GetDraftInput, handler=handle_get_draft, context=context,
    )


def get_edit_draft_tool(context: AgentContext):
    from app.services.llm.tools import AgentTool

    return AgentTool(
        name="edit_draft",
        description=(
            "기존 신청서 초안의 문구 교체(replace), 삭제(delete), 재작성(rewrite), "
            "뒤에 추가(insert_after)를 요청할 때 사용한다. 먼저 get_draft로 최신 초안과 원문을 조회한다. "
            "항목 값 전체를 바꾸라는 요청은 set_value를 사용하고 original_text에 현재 값 전체를 넣는다. 빈 항목은 빈 문자열을 넣는다. "
            "draft_id, 최신 expected_revision, "
            "target.section_id와 정확한 original_text가 필요하다. 중복 문구는 항목 내 "
            "0부터 시작하는 글자 위치 start_offset으로 구분한다. 페이지·줄 번호만으로 위치를 추측하지 않는다. "
            "식별자나 버전을 지어내지 말고, 대상이나 요청 의도가 불분명하면 먼저 질문한다. "
            "수정 방법에 관한 일반 질문이나 의견 요청만으로 실행하지 않는다. "
            "결과 file_status가 ready이면 download_url로 수정 파일을 안내한다. "
            "pending이면 내용은 저장됐지만 파일 갱신이 필요함을 안내한다."
        ),
        input_model=EditDraftInput, handler=handle_edit_draft, context=context,
    )
