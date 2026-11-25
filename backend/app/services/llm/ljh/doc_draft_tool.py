"""근거 기반 문서 초안 툴의 공개 진입점입니다."""

from app.services.chat_progress import report_progress

from uuid import UUID
from contextlib import contextmanager
import logging
import time
from collections.abc import Callable

from app.services.llm.contracts import AgentContext, ToolResult, ToolSource
from app.services.llm.tools import AgentTool
from .doc_draft_models import CreateDraftInput, DraftWorkflowState
from .doc_draft_persistence import create_draft_file_node, persist_draft_node
from .doc_draft_rendering import render_draft_file
from .doc_draft_workflow import (
    authorize_and_inventory_node,
    extract_form_fields_node,
    form_input_guidance,
    get_agent_llm,
    generate_grounded_sections_node,
    load_selected_form_node,
    retrieve_evidence_node,
    route_after_company_information,
    route_after_company_summary,
    route_after_form_fields,
    route_after_form_inventory,
    route_after_form_load,
    route_after_generation,
)

log = logging.getLogger(__name__)


@contextmanager
def _draft_stage(context: AgentContext, stage: str):
    labels = {"inventory": "첨부 문서 확인 중", "load_form": "문서 구조 분석 중",
              "extract_fields": "작성 항목 분석 중", "retrieve_evidence": "참고 자료 확인 중",
              "generate": "초안 내용 생성 중", "persist_draft": "초안 저장 중", "render_file": "문서에 반영 중"}
    report_progress(labels.get(stage, "문서 처리 중"))
    started = time.perf_counter()
    status = "failed"
    log.info("draft_stage_started request_id=%s stage=%s", context.request_id, stage)
    try:
        yield
        status = "completed"
    finally:
        log.info(
            "draft_stage_finished request_id=%s stage=%s status=%s elapsed_ms=%d",
            context.request_id, stage, status,
            round((time.perf_counter() - started) * 1000),
        )


def _timed_node(
    context: AgentContext, stage: str, node: Callable[[DraftWorkflowState], dict]
) -> Callable[[DraftWorkflowState], dict]:
    def run(state: DraftWorkflowState) -> dict:
        with _draft_stage(context, stage):
            return node(state)
    return run


def _review_groups(
    sections: list[dict], missing: list[str], file_warning: str | None
) -> list[dict]:
    groups = {name: [] for name in ("analysis", "location", "evidence", "information")}
    section_messages = set()
    seen = set()

    def add(
        category: str,
        message: str,
        field_label: str | None = None,
        section_index: int | None = None,
    ) -> None:
        key = (category, section_index, message)
        if key not in seen:
            groups[category].append({"fieldLabel": field_label, "message": message})
            seen.add(key)

    for section_index, section in enumerate(sections):
        categories = {}
        for item in section.get("review_items", []):
            categories.setdefault(item["message"], set()).add(item["category"])
        for message in section.get("missing_information", []):
            section_messages.add(message)
            for category in sorted(categories.get(message, {"information"})):
                add(category, message, section["field_label"], section_index)
    for message in missing:
        if message == file_warning:
            add("information", message)
        elif message not in section_messages:
            add("analysis", message)
    return [
        {"category": category, "items": items}
        for category, items in groups.items()
        if items
    ]


def create_draft_handler(
    context: AgentContext,
    input_data: CreateDraftInput,
) -> ToolResult:
    """문서 목록 확인, 항목 추출, 근거 검색, 초안 생성을 차례로 실행합니다."""
    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(DraftWorkflowState)
    graph.add_node("inventory", _timed_node(context, "inventory", authorize_and_inventory_node))
    graph.add_node("load_form", _timed_node(context, "load_form", load_selected_form_node))
    graph.add_node("extract_fields", _timed_node(context, "extract_fields", extract_form_fields_node))
    graph.add_node("retrieve_evidence", _timed_node(context, "retrieve_evidence", retrieve_evidence_node))
    graph.add_node("generate", _timed_node(context, "generate", generate_grounded_sections_node))
    graph.add_edge(START, "inventory")
    graph.add_conditional_edges(
        "inventory",
        route_after_form_inventory,
        {
            "ask_for_form": END,
            "ask_for_form_selection": END,
            "wait_for_form": END,
            "load_selected_form": "load_form",
        },
    )
    graph.add_conditional_edges(
        "load_form",
        route_after_form_load,
        {
            "ask_for_form_selection": END,
            "wait_for_form": END,
            "ask_for_form": END,
            "extract_form_fields": "extract_fields",
        },
    )
    graph.add_conditional_edges(
        "extract_fields",
        route_after_form_fields,
        {"ask_for_form": END, "load_company_summary": "retrieve_evidence"},
    )
    graph.add_edge("retrieve_evidence", "generate")
    graph.add_edge("generate", END)
    result = graph.compile().invoke(
        {
            "context": context,
            "instruction": input_data.instruction,
            "form_document_id": input_data.form_document_id,
            "include_announcement_sources": input_data.include_announcement_sources,
        }
    )
    if result.get("sections"):
        with _draft_stage(context, "persist_draft"):
            saved = persist_draft_node(context, result)
        with _draft_stage(context, "render_file"):
            file_info = create_draft_file_node(
                context, UUID(saved["draft_id"]), saved["sections"]
            )
        missing = saved["missing_information"]
        file_warning = None
        if file_info["output_document_id"] is None:
            file_warning = "자동으로 채울 수 있는 항목을 확인하지 못해 파일을 생성하지 않았습니다. 확인 필요 사항을 검토해 주세요."
            missing = list(
                dict.fromkeys(
                    [
                        *missing,
                        file_warning,
                    ]
                )
            )
        persisted_sources = [
            ToolSource.model_validate(source)
            for section in saved["sections"]
            for source in section["sources"]
        ]
        source_map = {
            (s.document_id, s.version_id, s.block_id, s.native_block_id): s
            for s in persisted_sources
        }
        return ToolResult(
            status="needs_input" if missing else "success",
            data={
                "draft_id": saved["draft_id"],
                "revision": saved["revision"],
                "preparation_id": saved["preparation_id"],
                "form_document_id": saved["form_document_id"],
                **file_info,
                "sections": saved["sections"],
                "file_warning": file_warning,
            },
            sources=list(source_map.values()),
            missing_information=missing,
        )
    candidates = result.get("form_candidates", [])
    missing = [form_input_guidance(result, input_data.form_document_id)]
    missing.extend(result.get("form_extraction_warnings", []))
    if result.get("form_field_extraction_status") == "no_fields" and result.get(
        "form_extraction_warnings"
    ):
        candidates = []
    candidates_json = [
        {k: str(v) if isinstance(v, UUID) else v for k, v in item.items()}
        for item in candidates
    ]
    return ToolResult(
        status="needs_input",
        data={
            "form_candidates": candidates_json,
            "form_analysis_warning_count": len(
                result.get("form_extraction_warnings", [])
            ),
        },
        missing_information=missing,
    )


def build_create_draft_tool(context: AgentContext) -> AgentTool:
    """현재 사용자와 공고 범위에 맞는 문서 초안 툴을 만듭니다."""
    return AgentTool(
        name="create_document_draft",
        description=(
            "사용자가 선택한 신청서와 같은 파일 형식으로 초안을 작성해 저장합니다. "
            "관련 신청자 자료와 준비된 회사 정보 요약을 사용하고, 선택에 따라 공고 첨부파일도 참고합니다. "
            "저장된 초안 정보와 다운로드 주소를 반환하며, 근거가 없는 사실은 만들어내지 않습니다."
        ),
        input_model=CreateDraftInput,
        handler=create_draft_handler,
        context=context,
    )
