"""
에이전트 Tool 입력 스키마

주요 기능:
1. Tool별 입력 파라미터 정의
2. 필수값 및 데이터 타입 검증
3. 검색 결과 수 등 입력 범위 제한
4. LLM Function Calling용 JSON Schema 제공

보안:
    owner_id는 스키마에 포함하지 않는다.
    인증된 사용자 정보에서 서버가 직접 전달한다.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ToolArgs(BaseModel):
    """
    모든 Tool 입력 모델의 부모 클래스.

    extra="forbid":
        정의하지 않은 인자가 들어오면 오류를 발생시킨다.

    str_strip_whitespace=True:
        문자열 앞뒤의 불필요한 공백을 제거한다.
    """

    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )


class SearchCompanyArgs(ToolArgs):
    """
    기업정보 검색 Tool 입력값.

    query:
        검색할 기업정보 키워드 또는 질문

    limit:
        반환할 최대 검색 결과 수

    include_pending:
        True이면 검증 대기 데이터도 검색한다.
        False이면 모든 관련성 검토 상태가
        verified인 데이터만 검색한다.
    """

    query: str = Field(
        min_length=2,
        max_length=300,
        description="검색할 기업정보. 예: 해외 수출 실적",
    )

    limit: int = Field(
        default=5,
        ge=1,
        le=20,
        description="최대 검색 결과 수",
    )

    include_pending: bool = Field(
        default=True,
        description="검증 대기 중인 기업정보 포함 여부",
    )


class EvidenceDetailArgs(ToolArgs):
    """
    기업정보 원문 근거 조회 Tool 입력값.
    """

    unit_id: str = Field(
        min_length=1,
        max_length=128,
        description="검색 결과에서 반환된 기업정보 unit_id",
    )

    section: Literal["content", "context", "references", "requirement_links"] = Field(
        default="content", description="조회 대상. 출처와 검증 연결 정보는 별도 구간으로 조회한다.")
    offset: int = Field(default=0, ge=0, description="해당 구간의 문자 시작 위치")
    limit: int = Field(default=2000, ge=1, le=4000, description="반환할 최대 문자 수")


class SearchAnnouncementArgs(ToolArgs):
    """
    지원사업 공고 검색 Tool 입력값.
    """

    query: str = Field(
        min_length=2,
        max_length=300,
        description="지원사업 공고 검색어",
    )

    limit: int = Field(
        default=5,
        ge=1,
        le=20,
        description="최대 공고 검색 결과 수",
    )


class AnnouncementDetailArgs(ToolArgs):
    """
    공고 상세정보 조회 Tool 입력값.
    """

    announcement_id: str = Field(
        min_length=1,
        description="조회할 지원사업 공고 ID",
    )


class CompanyStatusArgs(ToolArgs):
    """서버가 확정한 현재 공고의 최신 A 상태를 조회한다."""


class EligibilityTableArgs(ToolArgs):
    """현재 공고의 지원 자격 판정표. 공고와 회사정보 A는 서버가 정한다."""

    focus: str | None = Field(default=None, max_length=500,
                              description="사용자 질문. 질문에 나온 조건만 보여줄 때 쓴다.")


class SearchNoticeArgs(ToolArgs):
    """현재 공고 첨부 원문 검색. 공고는 서버가 정한다."""

    query: str = Field(min_length=2, max_length=300,
                       description="공고에서 찾을 내용. 예: 신청서 서식 항목, 지원 내용, 신청 방법")


class SubmissionChecklistArgs(ToolArgs):
    """현재 공고의 제출서류 체크리스트. 공고와 업로드 파일은 서버가 정한다."""

    focus: str | None = Field(default=None, max_length=500,
                              description="사용자 질문. 질문에 나온 서류만 보여줄 때 쓴다.")


class EligibilityArgs(ToolArgs):
    """
    지원사업 지원자격 검토 Tool 입력값.

    announcement_id:
        검토할 지원사업 공고 ID

    company_query:
        기업정보에서 확인할 조건 또는 키워드

        생략하면 공고의 지원자격 정보를
        검색어로 사용한다.
    """

    announcement_id: str = Field(
        min_length=1,
        description="지원자격을 확인할 공고 ID",
    )

    company_query: str | None = Field(
        default=None,
        max_length=300,
        description="기업정보 검색 조건",
    )


class CurrentAnnouncementArgs(ToolArgs):
    """현재 대화의 공고는 서버 컨텍스트에서 결정한다."""


class CurrentEligibilityArgs(ToolArgs):
    company_query: str | None = Field(default=None, max_length=300)


class MissingCompanyInformationArgs(ToolArgs):
    offset: int = Field(default=0, ge=0, description="항목 목록의 시작 위치")
    limit: int = Field(default=5, ge=1, le=10)
    record_index: int | None = Field(default=None, ge=0, description="선택 시 해당 항목의 저장된 원본 JSON을 조회")
    text_offset: int = Field(default=0, ge=0)
    text_limit: int = Field(default=2000, ge=1, le=4000)
