"""
공통 정보 조회 Tool 생성 모듈

역할:
1. 기업정보 Repository 생성
2. 기존 임베딩 서비스 연결
3. 기존 공고 검색 서비스 연결
4. InformationRetrievalTools 생성
5. InformationToolRegistry 생성

FastAPI의 기존 DB 세션을 재사용한다.
"""

from sqlalchemy.ext.asyncio import AsyncSession
from app.services.llm.contracts import AgentContext

from .repository import (
    CompanyUnitRepository,
    EmbedQuery,
)
from .tools import (
    AnnouncementGateway,
    InformationRetrievalTools,
)
from .registry import InformationToolRegistry


def create_information_tool_registry(
    db_session: AsyncSession,
    embed_query: EmbedQuery | None = None,
    announcement_gateway: AnnouncementGateway | None = None,
    *,
    context: AgentContext,
) -> InformationToolRegistry:
    """
    정보 조회 Tool Registry 생성 함수.

    Args:
        db_session:
            기존 FastAPI에서 사용하는
            PostgreSQL 비동기 세션

        context:
            서버에서 확인한 사용자와 현재 대화의 공고 범위.
            각 조회 시 기존 서비스의 snapshot/available 규칙으로 최신 A를 확정한다.

        embed_query:
            검색어 임베딩 생성 함수.
            None이면 키워드 검색만 사용한다.

        announcement_gateway:
            기존 지원사업 공고 서비스와 연결된 객체

    Returns:
        InformationToolRegistry 객체
    """

    # 1. 기업정보 Repository 생성.
    #
    # DB 세션과 임베딩 함수를 주입하여
    # 기업정보 검색 기능을 사용할 수 있게 한다.
    company_repository = CompanyUnitRepository(
        session=db_session,
        context=context,
        embed_query=embed_query,
    )

    # 2. 기업정보 및 공고 조회 Tool 생성.
    #
    # Repository와 기존 공고 서비스를
    # 실제 Tool 함수에 연결한다.
    information_tools = InformationRetrievalTools(
        company_repository=company_repository,
        announcement_gateway=announcement_gateway,
    )

    # 3. Tool Registry 생성.
    #
    # LLM에서 사용할 Tool 목록과
    # 실행 기능을 하나로 묶는다.
    information_registry = InformationToolRegistry(
        information_tools=information_tools,
    )

    # 4. 생성한 Registry 반환.
    return information_registry


def create_company_information_registry(
    db_session: AsyncSession, *, context: AgentContext,
) -> InformationToolRegistry:
    """Production A retrieval uses the same async embedding service as stored A."""
    from app.services.summary_embedding import aembed_summary

    return create_information_tool_registry(
        db_session, embed_query=aembed_summary, context=context,
    )
