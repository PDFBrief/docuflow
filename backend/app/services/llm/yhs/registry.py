"""
공통 정보 조회 Tool Registry

담당 기능:
1. 사용 가능한 Tool 목록 관리
2. LLM Function Calling 스키마 생성
3. Tool 입력값 검증
4. 인증된 owner_id 주입
5. 실제 Tool 실행
6. 예외 처리 및 로그 기록

LLM이 Tool을 직접 실행하는 것이 아니라
Registry가 안전하게 실행을 중개한다.
"""

import json
import logging

from pydantic import ValidationError

from .schemas import (
    SearchCompanyArgs,
    MissingCompanyInformationArgs,
    EvidenceDetailArgs,
    SearchAnnouncementArgs,
    AnnouncementDetailArgs,
    CompanyStatusArgs,
    EligibilityArgs,
    EligibilityTableArgs,
    SubmissionChecklistArgs,
    SearchNoticeArgs,
    CurrentAnnouncementArgs,
    CurrentEligibilityArgs,
)
from .tools import InformationRetrievalTools
from .repository import CompanyInformationUnavailable
from .presentation import for_model


# Tool 실행 중 오류가 발생했을 때 사용할 로거.
logger = logging.getLogger(__name__)


# Tool 이름과 입력 스키마를 연결한다.
#
# LLM이 전달한 Tool 이름으로
# 어떤 Pydantic 모델을 사용할지 결정한다.
TOOL_MODELS = {
    "search_company_information": SearchCompanyArgs,
    "get_missing_company_information": MissingCompanyInformationArgs,
    "get_evidence_detail": EvidenceDetailArgs,
    "search_announcement": SearchAnnouncementArgs,
    "get_announcement_detail": AnnouncementDetailArgs,
    "get_company_information_status": CompanyStatusArgs,
    "check_eligibility": EligibilityArgs,
    "get_eligibility_table": EligibilityTableArgs,
    "get_submission_checklist": SubmissionChecklistArgs,
    "search_notice": SearchNoticeArgs,
}


# Tool별 기능 설명.
#
# LLM은 이 설명을 참고해
# 사용자 질문에 적절한 Tool을 선택한다.
TOOL_DESCRIPTIONS = {
    "get_missing_company_information": "누락·부족·추가로 필요한 회사자료를 질문하면 먼저 호출한다. 공고 제출서류가 빠졌는지 묻는 질문에는 쓰지 않는다. A에 저장된 요구사항 판정을 조회한다. 검증 미완료와 자료에서 찾지 못함을 구분하며, 원문 재검색이나 새 검증을 수행하지 않는다. 목록 has_more는 offset=next_offset으로, 원본 JSON은 record_index와 text_offset으로 조회한다.",
    "search_company_information": (
        "현재 기업의 사업 내용, 실적, 기술, 제품 등 "
        "관련 기업정보를 검색한다. 확인 대기 후보도 "
        "조회할 수 있으며 검증 상태와 짧은 미리보기만 반환한다. 선택한 unit_id는 get_evidence_detail로 조회한다."
    ),

    "get_evidence_detail": (
        "기업정보 unit_id를 이용해 원문과 출처, "
        "문서명, 페이지 번호, 검증 상태를 조회한다. section은 content/context/references/requirement_links 중 선택한다. has_more이면 동일 section과 next_offset으로 이어서 조회한다. JSON 구간은 text를 모두 연결해야 완전한 JSON이다."
    ),

    "search_announcement": (
        "검색어에 해당하는 지원사업 공고를 검색한다."
    ),

    "get_announcement_detail": (
        "지원사업 공고 ID를 이용해 상세정보와 "
        "지원자격 및 지원내용을 조회한다."
    ),

    "get_company_information_status": (
        "회사정보 A가 얼마나 준비됐는지만 집계한다: 공고 요구사항별 판정 수와 저장된 근거 수. "
        "사업성·계획·실적 같은 내용 질문에는 쓰지 않는다. 내용은 search_company_information으로 조회한다."
    ),

    "check_eligibility": (
        "지원사업의 지원자격과 관련 기업정보를 "
        "검색하여 검토 자료를 수집한다. "
        "지원 가능 여부를 확정하지 않는다."
    ),

    "get_eligibility_table": (
        "현재 공고 원문의 지원 자격 조건마다 회사정보 근거로 충족·미충족·확인 필요를 판정한 표를 조회한다. "
        "'지원 자격이 되는지', '자격 요건을 충족하는지' 질문에 쓴다."
    ),

    "get_submission_checklist": (
        "현재 공고가 요구하는 제출서류 목록과 업로드한 파일을 맞춰 업로드됨·확인 필요·없음을 조회한다. "
        "'제출서류를 다 냈는지', '빠진 서류가 있는지' 질문에 쓴다."
    ),

    "search_notice": (
        "현재 공고의 첨부 원문(공고문, 신청서 서식 등)에서 질문과 가까운 단락을 문서명·쪽과 함께 찾는다. "
        "지원 내용, 일정, 신청 방법, 서식 항목, 평가 기준처럼 공고 자체의 내용을 묻는 질문에 쓴다."
    ),
}


class InformationToolRegistry:
    """
    기업정보 및 지원사업 공고 Tool 실행 관리자.

    Args:
        information_tools:
            실제 기능이 구현된 Tool 객체

    주요 메서드:
        tool_specs():
            LLM에 제공할 Tool 정의 생성

        execute():
            Tool 이름과 인자를 받아 실제 실행
    """

    def __init__(
        self,
        information_tools: InformationRetrievalTools,
    ):
        self.information_tools = information_tools

        # 실행 가능한 함수 목록을 명시적으로 정의한다.
        #
        # LLM이 임의의 클래스 메서드를
        # 실행하지 못하도록 제한하는 목적이다.
        self._handlers = {
            "get_missing_company_information": information_tools.get_missing_company_information,
            "search_company_information":
                information_tools.search_company_information,

            "get_evidence_detail":
                information_tools.get_evidence_detail,

            "search_announcement":
                information_tools.search_announcement,

            "get_announcement_detail":
                information_tools.get_announcement_detail,

            "get_company_information_status":
                information_tools.get_company_information_status,

            "check_eligibility":
                information_tools.check_eligibility,

            "get_eligibility_table":
                information_tools.get_eligibility_table,

            "get_submission_checklist":
                information_tools.get_submission_checklist,

            "search_notice":
                information_tools.search_notice,
        }

    def as_agent_tools(self, context, *, names=None):
        """Adapt this request-scoped registry without registering it globally.

        Create the registry/AsyncSession and await the agent in the same event
        loop. The caller owns session lifetime and rollback/close on failure.
        """
        from app.services.llm.tools import AgentTool

        if self.information_tools.company_repository.context != context:
            raise ValueError("Registry and agent must share the same server context.")
        selected = tuple(TOOL_MODELS) if names is None else tuple(names)
        if any(name not in TOOL_MODELS for name in selected):
            raise ValueError("Unknown information tool selection.")
        tools = []
        for name in selected:
            model = TOOL_MODELS[name]
            # announcement_id is reserved server context in AgentTool schemas.
            # Public discovery remains available through search_announcement.
            if name == "get_announcement_detail":
                model = CurrentAnnouncementArgs
            elif name == "check_eligibility":
                model = CurrentEligibilityArgs

            def bind(tool_name):
                async def handler(server_context, arguments):
                    values = arguments.model_dump()
                    if tool_name in {"get_announcement_detail", "check_eligibility"}:
                        values["announcement_id"] = server_context.announcement_id
                    payload = await self.execute(
                        tool_name, values, owner_id=str(server_context.user_id)
                    )
                    return information_result(payload)
                return handler

            tools.append(AgentTool(
                name=name,
                description=TOOL_DESCRIPTIONS[name] + (
                    " 현재 대화의 공고를 대상으로 한다."
                    if name in {"get_announcement_detail", "check_eligibility"} else ""
                ),
                input_model=model,
                handler=bind(name),
                context=context,
            ))
        return tuple(tools)

    def tool_specs(self) -> list[dict]:
        """
        LLM Function Calling용 Tool 정의 생성.

        Pydantic 스키마를 JSON Schema로 변환하여
        OpenAI/Ollama 호환 형태로 반환한다.
        """

        specifications = []

        # 등록된 Tool을 순회한다.
        for name, model in TOOL_MODELS.items():
            specification = {
                "type": "function",
                "function": {
                    "name": name,

                    # Tool 기능을 LLM에 설명한다.
                    "description": TOOL_DESCRIPTIONS[name],

                    # 입력 파라미터를 JSON Schema로 변환.
                    "parameters": model.model_json_schema(),
                },
            }

            specifications.append(specification)

        return specifications

    async def execute(
        self,
        name: str,
        arguments: dict | str,
        *,
        owner_id: str,
    ) -> dict:
        """
        LLM이 요청한 Tool을 실행한다.

        Args:
            name:
                실행할 Tool 이름

            arguments:
                LLM이 생성한 Tool 입력값

            owner_id:
                서버에서 확인한 사용자 ID

        Returns:
            Tool 실행 결과 또는 오류 응답
        """

        # 1. 사용자 식별자 확인.
        #
        # 인증된 사용자 정보가 없다면
        # 기업정보 조회를 실행하지 않는다.
        if owner_id is None or not str(owner_id).strip():
            return {
                "ok": False,
                "error": "missing_authenticated_owner",
            }

        # 2. 등록된 Tool인지 확인.
        input_model = TOOL_MODELS.get(name)
        handler = self._handlers.get(name)

        if input_model is None or handler is None:
            return {
                "ok": False,
                "error": "unknown_tool",
                "tool_name": name,
            }

        # 3. LLM이 전달한 입력값 검증.
        try:
            # JSON 문자열로 전달됐다면 dict로 변환.
            if isinstance(arguments, str):
                arguments = json.loads(arguments)

            # Pydantic 모델로 형식과 범위 확인.
            validated = input_model.model_validate(
                arguments
            )

        except (
            ValidationError,
            ValueError,
            TypeError,
        ):
            # 잘못된 파라미터를 전달하면
            # 실제 Tool은 호출하지 않는다.
            return {
                "ok": False,
                "error": "invalid_arguments",
                "tool_name": name,
            }

        # 4. 검증된 인자를 이용해 Tool 실행.
        try:
            result = await handler(
                owner_id=str(owner_id),
                **validated.model_dump(),
            )
            self.information_tools.log_result(name, result, validated.model_dump())
            return result

        except CompanyInformationUnavailable:
            return {
                "ok": False,
                "error": "company_information_not_ready",
                "message": "현재 공고의 최신 자료로 회사정보 준비를 먼저 완료해 주세요.",
            }
        except Exception:
            # Tool 내부에서 예외가 발생하면
            # 서버 로그에 상세 오류를 남긴다.
            logger.exception(
                "Information Tool 실행 실패: %s",
                name,
            )

            # DB 접속 정보, SQL, 스택 트레이스 등을
            # LLM 응답에 그대로 노출하지 않는다.
            #
            # DB 트랜잭션 롤백은 호출한 서비스의
            # 세션 관리 계층에서 처리해야 한다.
            return {
                "ok": False,
                "error": "tool_execution_failed",
                "tool_name": name,
            }


def information_result(payload: dict):
    """Convert legacy results to the common agent contract without losing metadata."""
    from app.services.llm.contracts import ToolResult

    if payload.get("ok") is True:
        # Original references and warnings remain in data; internal status codes
        # are shown to the model as Korean labels so it cannot repeat them to the user.
        return ToolResult(status="success", data=for_model({
            key: value for key, value in payload.items() if key != "ok"
        }))
    error = payload.get("error")
    if error == "company_information_not_ready":
        return ToolResult(
            status="needs_input",
            missing_information=["현재 공고의 최신 자료로 회사정보 준비를 완료해 주세요."],
            data={"reason": error},
        )
    codes = {
        "missing_authenticated_owner": ("permission_denied", "사용자 인증이 필요합니다."),
        "unknown_tool": ("invalid_arguments", "등록되지 않은 도구입니다."),
        "invalid_arguments": ("invalid_arguments", "도구 입력 형식을 확인해 주세요."),
        "result_too_large": ("result_too_large", "조회 결과가 너무 큽니다. 조회 범위를 줄여 주세요."),
        "unit_not_found": ("not_found", "현재 공고의 회사정보에서 근거를 찾지 못했습니다."),
        "announcement_not_found": ("not_found", "공고를 찾지 못했습니다."),
        "announcement_gateway_not_connected": ("unavailable", "공고 조회 서비스가 연결되지 않았습니다."),
    }
    code, message = codes.get(error, ("internal_error", "정보 조회 중 오류가 발생했습니다."))
    return ToolResult.failure(code, message, retryable=code == "unavailable")
