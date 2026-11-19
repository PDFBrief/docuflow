
# backend/tests/llm/yhs/test_tools.py

"""
DocuFlow 공통 정보 조회 Tool 단위 테스트

테스트 대상:
1. 기업정보 검색
2. pending 검색 포함 여부
3. verified 데이터만 검색
4. 기업정보 원문 조회
5. 다른 기업 데이터 접근 차단
6. LLM 인자를 통한 owner_id 변경 방지
7. 잘못된 검색 인자 처리
8. 공고 검색
9. 공고 상세조회
10. 존재하지 않는 공고 처리
11. 공고 서비스 미연결 처리
12. 지원자격 근거 수집
13. 기업정보 검증 상태 조회
14. 문서별 상태 조회
15. Tool Registry 스키마 확인
16. JSON 문자열 인자 처리
17. 인증 사용자 누락 처리
18. 알 수 없는 Tool 호출 처리
19. Tool 실행 오류 처리
20. 공고 어댑터 동작 확인

실제 DB, LLM, 임베딩 서버는 사용하지 않는다.
"""

import json

import pytest

from app.services.llm.yhs.tools import (
    InformationRetrievalTools,
)

from app.services.llm.yhs.registry import (
    InformationToolRegistry,
)

from app.services.llm.yhs.announcement_adapter import (
    CallbackAnnouncementGateway,
)


def make_company_unit(
    unit_id: str,
    owner_id: str,
    document_id: str,
    content: str,
    status: str,
) -> dict:
    """
    테스트용 기업정보 생성 함수.

    Args:
        unit_id: 기업정보 ID
        owner_id: 기업정보 소유자 ID
        document_id: 문서 ID
        content: 기업정보 본문
        status: 검증 상태

    Returns:
        테스트에 사용할 기업정보 dict
    """

    return {
        "id": unit_id,
        "owner_id": owner_id,
        "document_id": document_id,
        "content": content,
        "context": "해외 수출 및 사업 실적",

        # 원문을 추적할 수 있도록 source_refs 생성.
        "source_refs": [
            {
                "id": f"source-{unit_id}",
                "document_id": document_id,
                "version_id": "version-001",
                "document_name": "기업소개서.pdf",
                "paragraph_id": f"paragraph-{unit_id}",
                "page_number": 3,
                "paragraph_index": 1,
                "source_start": 0,
                "source_end": len(content),
                "text": content,
            }
        ],

        # 공고 요구사항과의 관련성 검증 정보.
        "requirement_links": [
            {
                "topic": "해외 진출",
                "requirement": "해외 수출 실적",
                "verification_status": status,
                "relevance_review": {
                    "relevance": "candidate",
                },
            }
        ],

        # 검색 결과 점수 예시.
        "similarity": 0.88,
        "rrf_score": 0.032,
    }


class FakeCompanyRepository:
    """
    테스트용 기업정보 Repository.

    실제 PostgreSQL 대신 메모리에 저장된
    기업정보를 조회한다.

    기업별 데이터 격리와 상태 필터링을
    실제 Repository와 유사하게 구현한다.
    """

    def __init__(self):
        self.rows = [
            # 첫 번째 기업의 pending 정보.
            make_company_unit(
                unit_id="unit-001",
                owner_id="company-a",
                document_id="doc-001",
                content="2025년 일본 시장에 제품을 수출함",
                status="pending",
            ),

            # 첫 번째 기업의 verified 정보.
            make_company_unit(
                unit_id="unit-002",
                owner_id="company-a",
                document_id="doc-002",
                content="2024년 미국 시장 수출 실적 보유",
                status="verified",
            ),

            # 다른 기업의 데이터.
            # owner_id 필터링 확인용.
            make_company_unit(
                unit_id="unit-003",
                owner_id="company-b",
                document_id="doc-003",
                content="2025년 중국 시장 수출 실적",
                status="verified",
            ),
        ]

    async def search(
        self,
        owner_id: str,
        query: str,
        limit: int = 5,
        include_pending: bool = True,
    ) -> list[dict]:
        """
        기업정보 검색을 흉내 내는 함수.

        실제 벡터 검색은 수행하지 않고
        문자열 포함 여부로 결과를 반환한다.
        """

        results = []

        for row in self.rows:
            # 1. 로그인 기업의 데이터인지 확인.
            if row["owner_id"] != owner_id:
                continue

            # 2. 검색어가 본문이나 context에
            # 포함되어 있는지 확인한다.
            searchable_text = (
                str(row["content"])
                + " "
                + str(row["context"])
            ).lower()

            if query.lower() not in searchable_text:
                continue

            # 3. verified 전용 검색이면
            # 모든 연결 정보가 verified인지 확인.
            statuses = {
                link["verification_status"]
                for link in row["requirement_links"]
            }

            if (
                not include_pending
                and statuses != {"verified"}
            ):
                continue

            results.append(row)

        return results[:limit]

    async def get_by_id(
        self,
        owner_id: str,
        unit_id: str,
    ) -> dict | None:
        """
        ID 기반 기업정보 조회.

        owner_id가 일치하지 않는다면
        ID가 존재해도 반환하지 않는다.
        """

        for row in self.rows:
            if (
                row["owner_id"] == owner_id
                and row["id"] == unit_id
            ):
                return row

        return None

    async def get_status(
        self,
        owner_id: str,
        document_id: str | None = None,
    ) -> dict:
        """
        기업정보 관련성 검증 상태 집계.
        """

        # 해당 기업의 데이터만 선택한다.
        rows = [
            row
            for row in self.rows
            if row["owner_id"] == owner_id
            and (
                document_id is None
                or row["document_id"] == document_id
            )
        ]

        # 특정 검증 상태가 포함된 unit 수를 계산한다.
        def count_status(status: str) -> int:
            return sum(
                any(
                    link["verification_status"] == status
                    for link in row["requirement_links"]
                )
                for row in rows
            )

        return {
            "total_units": len(rows),

            "document_count": len({
                row["document_id"]
                for row in rows
            }),

            "pending_units": count_status("pending"),
            "verified_units": count_status("verified"),
            "rejected_units": count_status("rejected"),
        }


class FakeAnnouncementGateway:
    """
    테스트용 지원사업 공고 서비스.

    실제 공고 DB나 API에 연결하지 않고
    고정된 공고 정보를 반환한다.
    """

    async def search(
        self,
        owner_id: str,
        query: str,
        limit: int,
    ) -> list[dict]:
        """가짜 지원사업 공고 목록 반환."""

        announcements = [
            {
                "id": "notice-001",
                "title": "해외 진출 지원사업",
                "eligibility": (
                    "해외 수출 실적을 보유한 중소기업"
                ),
            }
        ]

        return announcements[:limit]

    async def get(
        self,
        owner_id: str,
        announcement_id: str,
    ) -> dict | None:
        """
        특정 공고 상세정보 반환.

        존재하지 않는 공고 ID면 None을 반환한다.
        """

        if announcement_id != "notice-001":
            return None

        return {
            "id": "notice-001",
            "title": "해외 진출 지원사업",
            "eligibility": (
                "해외 수출 실적을 보유한 중소기업"
            ),
            "support": "해외 진출 및 마케팅 지원",
            "required_documents": [
                "사업계획서",
                "사업자등록증",
            ],
        }


@pytest.fixture
def tool_registry():
    """
    테스트에 사용할 Tool Registry 생성.

    실제 DB 대신 Fake Repository를 사용한다.
    """

    company_repository = FakeCompanyRepository()

    announcement_gateway = FakeAnnouncementGateway()

    information_tools = InformationRetrievalTools(
        company_repository=company_repository,
        announcement_gateway=announcement_gateway,
    )

    return InformationToolRegistry(
        information_tools=information_tools,
    )


@pytest.mark.asyncio
async def test_company_search(tool_registry):
    """
    테스트 1. 기업정보 검색.

    검색 결과에 관련 기업정보가 포함되는지 확인.
    """

    result = await tool_registry.execute(
        name="search_company_information",
        arguments={
            "query": "수출",
            "limit": 5,
        },
        owner_id="company-a",
    )

    assert result["ok"] is True

    # company-a의 데이터 2개만 조회돼야 한다.
    assert result["total"] == 2

    unit_ids = {
        row["unit_id"]
        for row in result["results"]
    }

    assert unit_ids == {
        "unit-001",
        "unit-002",
    }


@pytest.mark.asyncio
async def test_search_includes_pending(tool_registry):
    """
    테스트 2. pending 검색 포함.

    include_pending=True이면 pending 데이터도
    검색 결과에 포함되어야 한다.
    """

    result = await tool_registry.execute(
        "search_company_information",
        {
            "query": "수출",
            "include_pending": True,
        },
        owner_id="company-a",
    )

    statuses = {
        row["verification_status"]
        for row in result["results"]
    }

    assert result["ok"] is True
    assert "pending" in statuses
    assert "verified" in statuses


@pytest.mark.asyncio
async def test_search_verified_only(tool_registry):
    """
    테스트 3. 검증 완료 데이터만 검색.

    include_pending=False이면 pending 정보가
    반환되지 않아야 한다.
    """

    result = await tool_registry.execute(
        "search_company_information",
        {
            "query": "수출",
            "include_pending": False,
        },
        owner_id="company-a",
    )

    assert result["ok"] is True
    assert result["total"] == 1

    assert (
        result["results"][0]["verification_status"]
        == "verified"
    )


@pytest.mark.asyncio
async def test_evidence_detail(tool_registry):
    """
    테스트 4. 기업정보 원문 조회.

    원문, 문서명, 근거 ID가 반환되는지 확인한다.
    """

    result = await tool_registry.execute(
        "get_evidence_detail",
        {
            "unit_id": "unit-001",
            "section": "references",
        },
        owner_id="company-a",
    )

    assert result["ok"] is True
    assert result["source_available"] is True

    reference = json.loads(result["text"])[0]

    assert reference["id"] == (
        "source-unit-001"
    )

    assert reference["document_name"] == (
        "기업소개서.pdf"
    )

    assert "일본" in reference["text"]


@pytest.mark.asyncio
async def test_other_company_access_denied(tool_registry):
    """
    테스트 5. 다른 기업의 데이터 접근 차단.

    company-b의 데이터를 company-a가
    조회할 수 없는지 확인한다.
    """

    result = await tool_registry.execute(
        "get_evidence_detail",
        {
            "unit_id": "unit-003",
        },
        owner_id="company-a",
    )

    assert result["ok"] is False
    assert result["error"] == "unit_not_found"


@pytest.mark.asyncio
async def test_owner_id_override_denied(tool_registry):
    """
    테스트 6. owner_id 조작 방지.

    LLM이 인자에 임의의 owner_id를 추가해도
    Pydantic 검증 단계에서 차단되어야 한다.
    """

    result = await tool_registry.execute(
        "search_company_information",
        {
            "query": "수출",
            "owner_id": "company-b",
        },
        owner_id="company-a",
    )

    assert result["ok"] is False
    assert result["error"] == "invalid_arguments"


@pytest.mark.asyncio
async def test_invalid_search_limit(tool_registry):
    """
    테스트 7. 잘못된 검색 인자.

    검색 결과 수 제한을 초과하면
    Tool 실행을 거부해야 한다.
    """

    result = await tool_registry.execute(
        "search_company_information",
        {
            "query": "해외 수출",
            "limit": 10000,
        },
        owner_id="company-a",
    )

    assert result["ok"] is False
    assert result["error"] == "invalid_arguments"


@pytest.mark.asyncio
async def test_announcement_search(tool_registry):
    """
    테스트 8. 공고 검색.

    공고 검색 결과를 정상적으로 반환하는지 확인.
    """

    result = await tool_registry.execute(
        "search_announcement",
        {
            "query": "해외 진출",
            "limit": 5,
        },
        owner_id="company-a",
    )

    assert result["ok"] is True
    assert result["total"] == 1

    assert (
        result["results"][0]["id"]
        == "notice-001"
    )


@pytest.mark.asyncio
async def test_announcement_detail(tool_registry):
    """
    테스트 9. 공고 상세조회.

    지원자격과 제출서류 등이 반환되는지 확인.
    """

    result = await tool_registry.execute(
        "get_announcement_detail",
        {
            "announcement_id": "notice-001",
        },
        owner_id="company-a",
    )

    assert result["ok"] is True

    announcement = result["announcement"]

    assert "중소기업" in announcement["eligibility"]

    assert "사업계획서" in (
        announcement["required_documents"]
    )


@pytest.mark.asyncio
async def test_announcement_not_found(tool_registry):
    """
    테스트 10. 존재하지 않는 공고.

    잘못된 공고 ID 조회 시
    명시적인 오류가 반환되는지 확인.
    """

    result = await tool_registry.execute(
        "get_announcement_detail",
        {
            "announcement_id": "invalid-id",
        },
        owner_id="company-a",
    )

    assert result["ok"] is False
    assert result["error"] == "announcement_not_found"


@pytest.mark.asyncio
async def test_announcement_service_not_connected():
    """
    테스트 11. 공고 서비스 미연결.

    공고 서비스를 주입하지 않은 상태에서는
    연결되지 않았다는 오류를 반환해야 한다.
    """

    information_tools = InformationRetrievalTools(
        company_repository=FakeCompanyRepository(),
        announcement_gateway=None,
    )

    tool_registry = InformationToolRegistry(
        information_tools=information_tools,
    )

    result = await tool_registry.execute(
        "search_announcement",
        {
            "query": "해외 진출",
        },
        owner_id="company-a",
    )

    assert result["ok"] is False

    assert result["error"] == (
        "announcement_gateway_not_connected"
    )


@pytest.mark.asyncio
async def test_eligibility_collects_evidence(tool_registry):
    """
    테스트 12. 지원자격 검토 자료 수집.

    공고의 지원자격과 기업정보를 함께 조회하되
    지원 가능 여부를 자동 확정하지 않아야 한다.
    """

    result = await tool_registry.execute(
        "check_eligibility",
        {
            "announcement_id": "notice-001",
            "company_query": "수출",
        },
        owner_id="company-a",
    )

    assert result["ok"] is True

    # 실제 자격 충족 여부는 추가 검토가 필요하다.
    assert result["decision"] == "needs_review"

    assert "중소기업" in result["eligibility_text"]

    assert len(result["company_evidence"]) == 2


@pytest.mark.asyncio
async def test_company_information_status(tool_registry):
    """
    테스트 13. 전체 기업정보 상태 조회.

    현재 기업의 데이터만 집계되는지 확인.
    """

    result = await tool_registry.execute(
        "get_company_information_status",
        {},
        owner_id="company-a",
    )

    assert result["ok"] is True

    status = result["status"]

    assert status["total_units"] == 2
    assert status["document_count"] == 2
    assert status["pending_units"] == 1
    assert status["verified_units"] == 1


@pytest.mark.asyncio
async def test_document_status(tool_registry):
    """LLM이 조회 범위를 다른 A로 변경할 수 없다."""
    result = await tool_registry.execute(
        "get_company_information_status",
        {"document_id": "doc-001"},
        owner_id="company-a",
    )
    assert result["ok"] is False
    assert result["error"] == "invalid_arguments"


def test_tool_registry_specs(tool_registry):
    """
    테스트 15. Tool 목록 및 스키마 확인.

    6개의 Tool이 모두 등록되어 있는지 확인.
    """

    specifications = tool_registry.tool_specs()

    tool_names = {
        item["function"]["name"]
        for item in specifications
    }

    assert len(specifications) == 10

    assert tool_names == {
        "get_missing_company_information",
        "search_company_information",
        "get_evidence_detail",
        "search_announcement",
        "get_announcement_detail",
        "get_company_information_status",
        "check_eligibility",
        "get_eligibility_table",
        "get_submission_checklist",
        "search_notice",
    }

    # 모든 Tool이 Function Calling 형식인지 확인.
    for specification in specifications:
        assert specification["type"] == "function"
        assert "parameters" in specification["function"]


@pytest.mark.asyncio
async def test_json_string_arguments(tool_registry):
    """
    테스트 16. JSON 문자열 인자 처리.

    LLM이 arguments를 JSON 문자열로 반환해도
    정상적으로 처리되는지 확인한다.
    """

    arguments = json.dumps(
        {
            "query": "수출",
            "limit": 5,
        },
        ensure_ascii=False,
    )

    result = await tool_registry.execute(
        "search_company_information",
        arguments,
        owner_id="company-a",
    )

    assert result["ok"] is True
    assert result["total"] == 2


@pytest.mark.asyncio
async def test_missing_authenticated_owner(tool_registry):
    """
    테스트 17. 인증 사용자 누락.

    owner_id가 없는 상태에서
    기업정보 Tool 실행을 차단한다.
    """

    result = await tool_registry.execute(
        "search_company_information",
        {
            "query": "수출",
        },
        owner_id="",
    )

    assert result["ok"] is False

    assert result["error"] == (
        "missing_authenticated_owner"
    )


@pytest.mark.asyncio
async def test_unknown_tool(tool_registry):
    """
    테스트 18. 등록되지 않은 Tool 호출.

    임의의 Tool 이름을 전달했을 때
    실행되지 않아야 한다.
    """

    result = await tool_registry.execute(
        "not_registered_tool",
        {},
        owner_id="company-a",
    )

    assert result["ok"] is False
    assert result["error"] == "unknown_tool"


@pytest.mark.asyncio
async def test_tool_execution_error():
    """
    테스트 19. Tool 내부 오류 처리.

    Repository에서 예외가 발생했을 때
    상세 오류가 외부에 노출되지 않아야 한다.
    """

    class FailingRepository(FakeCompanyRepository):
        async def search(
            self,
            owner_id,
            query,
            limit=5,
            include_pending=True,
        ):
            raise RuntimeError(
                "Internal database error"
            )

    information_tools = InformationRetrievalTools(
        company_repository=FailingRepository(),
    )

    tool_registry = InformationToolRegistry(
        information_tools=information_tools,
    )

    result = await tool_registry.execute(
        "search_company_information",
        {
            "query": "수출",
        },
        owner_id="company-a",
    )

    assert result["ok"] is False

    assert result["error"] == (
        "tool_execution_failed"
    )

    # 내부 오류 문자열을 외부에 노출하지 않는다.
    assert "Internal database error" not in str(result)


@pytest.mark.asyncio
async def test_announcement_adapter():
    """
    테스트 20. 공고 어댑터 동작 확인.

    기존 공고 조회 함수를 콜백으로 전달했을 때
    정상적으로 실행되는지 확인한다.
    """

    async def search_callback(
        owner_id: str,
        query: str,
        limit: int,
    ) -> list[dict]:
        return [
            {
                "id": "notice-001",
                "title": "지원사업 공고",
            }
        ][:limit]

    async def get_callback(
        owner_id: str,
        announcement_id: str,
    ) -> dict | None:
        if announcement_id != "notice-001":
            return None

        return {
            "id": announcement_id,
            "title": "지원사업 공고",
            "eligibility": "중소기업",
        }

    # 기존 서비스를 콜백으로 연결한다.
    adapter = CallbackAnnouncementGateway(
        search_callback=search_callback,
        get_callback=get_callback,
    )

    # 공고 검색 확인.
    search_result = await adapter.search(
        owner_id="company-a",
        query="지원사업",
        limit=5,
    )

    assert len(search_result) == 1

    # 공고 상세조회 확인.
    detail_result = await adapter.get(
        owner_id="company-a",
        announcement_id="notice-001",
    )

    assert detail_result is not None
    assert detail_result["eligibility"] == "중소기업"


# These tests exercise the real repository queries without an external database.
from types import SimpleNamespace
from uuid import uuid4
from app.services.llm.contracts import AgentContext
from app.services.llm.yhs.repository import (
    CompanyUnitRepository, CompanyInformationUnavailable, resolve_current_document,
)


class ScopedSession:
    def __init__(self):
        self.document_id = str(uuid4())
        self.queries = []

    async def run_sync(self, resolver, context):
        return self.document_id

    async def execute(self, statement, params):
        sql = str(statement)
        assert "CAST(u.document_id AS TEXT) = :document_id" in sql
        assert params["document_id"] == self.document_id
        self.queries.append((sql, params))
        return SimpleNamespace(mappings=lambda: self, first=lambda: None)

    def __iter__(self):
        return iter([])

    def first(self):
        return None

    def one(self):
        return {"total_units": 0, "document_count": 0}


def scoped_repository():
    context = AgentContext(user_id=uuid4(), announcement_id="notice-current",
                           conversation_id=uuid4(), request_id=uuid4())
    session = ScopedSession()
    async def embed(query):
        return {"model": "test", "embedding": [1.0, 0.0]}
    return CompanyUnitRepository(session, embed, context=context), session, context


@pytest.mark.asyncio
async def test_all_repository_queries_are_scoped_to_current_a():
    repository, session, context = scoped_repository()
    owner = str(context.user_id)
    await repository.search(owner, "수출 실적")
    assert await repository.get_by_id(owner, "unit-from-another-a") is None
    await repository.get_status(owner)
    assert len(session.queries) == 4  # keyword, vector, detail, status


@pytest.mark.asyncio
async def test_repository_refreshes_scope_after_a_changes():
    repository, session, context = scoped_repository()
    await repository.get_by_id(str(context.user_id), "old-unit")
    old_id = session.document_id
    session.document_id = str(uuid4())
    await repository.get_by_id(str(context.user_id), "old-unit")
    assert session.queries[0][1]["document_id"] == old_id
    assert session.queries[1][1]["document_id"] == session.document_id


@pytest.mark.asyncio
async def test_repository_denies_owner_override():
    repository, session, context = scoped_repository()
    with pytest.raises(CompanyInformationUnavailable):
        await repository.get_by_id(str(uuid4()), "any-unit")
    assert session.queries == []


@pytest.mark.asyncio
async def test_missing_current_a_returns_preparation_required():
    repository, session, context = scoped_repository()
    async def unavailable(*args):
        raise CompanyInformationUnavailable()
    session.run_sync = unavailable
    registry = InformationToolRegistry(InformationRetrievalTools(repository))
    result = await registry.execute("get_company_information_status", {},
                                    owner_id=str(context.user_id))
    assert result["error"] == "company_information_not_ready"
    assert session.queries == []


def test_current_a_resolver_uses_existing_snapshot_rules(monkeypatch):
    from app.services import company_information_service as service
    repository, session, context = scoped_repository()
    prep = object()
    calls = []
    def owned(db, owner, announcement):
        assert owner == context.user_id
        assert announcement == context.announcement_id
        return prep
    def snapshot(db, selected):
        assert selected is prep
        return {}, "current-digest"
    def available(db, selected, digest):
        assert selected is prep and digest == "current-digest"
        calls.append(digest)
        return SimpleNamespace(id="current-a")
    monkeypatch.setattr(service, "owned_preparation", owned)
    monkeypatch.setattr(service, "snapshot", snapshot)
    monkeypatch.setattr(service, "available", available)
    assert resolve_current_document(None, context) == "current-a"
    monkeypatch.setattr(service, "available", lambda *args: None)
    with pytest.raises(CompanyInformationUnavailable):
        resolve_current_document(None, context)
    assert calls == ["current-digest"]


@pytest.mark.asyncio
async def test_agent_adapter_uses_server_context_and_common_result():
    repository, session, context = scoped_repository()
    registry = InformationToolRegistry(InformationRetrievalTools(repository, FakeAnnouncementGateway()))
    tools = {tool.name: tool for tool in registry.as_agent_tools(context)}
    assert len(tools) == 10
    for tool in tools.values():
        assert "owner_id" not in tool.input_model.model_fields
        assert "announcement_id" not in tool.input_model.model_fields
    result = json.loads(await tools["get_company_information_status"].aexecute(
        tools["get_company_information_status"].input_model()))
    assert result["status"] == "success"
    assert "저장된 근거 정보 수" not in result["data"]["status"]
    assert result["data"]["summary_for_user"].startswith("회사정보는")
    received = []
    async def detail(owner_id, announcement_id):
        received.append((owner_id, announcement_id))
        return {"ok": True, "announcement": {"id": announcement_id}}
    registry._handlers["get_announcement_detail"] = detail
    result = json.loads(await tools["get_announcement_detail"].aexecute(
        tools["get_announcement_detail"].input_model()))
    assert received == [(str(context.user_id), context.announcement_id)]
    assert result["data"]["announcement"]["id"] == context.announcement_id


def test_agent_adapter_preserves_evidence_and_maps_failures():
    from app.services.llm.yhs.registry import information_result
    payload = {"ok": True, "references": [{"text": "원문", "paragraph_id": "p1"}],
               "verification_status": "pending", "warning": "검토 필요"}
    result = information_result(payload)
    assert result.status == "success"
    # Evidence and warnings are kept; internal status codes reach the model as labels.
    assert result.data == {"references": payload["references"], "verification_status": "확인 대기", "warning": "검토 필요"}
    assert information_result({"ok": False, "error": "company_information_not_ready"}).status == "needs_input"
    assert information_result({"ok": False, "error": "unit_not_found"}).error.code == "not_found"
    assert information_result({"ok": False, "error": "announcement_gateway_not_connected"}).error.code == "unavailable"
    assert information_result({"ok": False, "error": "tool_execution_failed"}).error.code == "internal_error"


def test_agent_adapter_rejects_different_context():
    repository, session, context = scoped_repository()
    other = context.model_copy(update={"announcement_id": "another-notice"})
    registry = InformationToolRegistry(InformationRetrievalTools(repository))
    with pytest.raises(ValueError, match="same server context"):
        registry.as_agent_tools(other)


class RuntimeSession(ScopedSession):
    def __init__(self):
        super().__init__()
        self.entered = False
        self.closed = False
        self.fail = False

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *exc):
        self.closed = True

    async def execute(self, statement, params):
        if self.fail:
            raise RuntimeError("private database details")
        return await super().execute(statement, params)


@pytest.mark.asyncio
async def test_runtime_is_lazy_and_creates_a_session_per_call():
    from app.services.llm.yhs.runtime import create_company_information_tools, COMPANY_TOOL_NAMES
    repository, session, context = scoped_repository()
    sessions = []
    def factory():
        created = RuntimeSession()
        sessions.append(created)
        return created
    tools = {tool.name: tool for tool in create_company_information_tools(context, session_factory=factory)}
    assert tuple(tools) == COMPANY_TOOL_NAMES
    assert sessions == []
    tool = tools["get_company_information_status"]
    for _ in range(2):
        result = json.loads(await tool.aexecute(tool.input_model()))
        assert result["status"] == "success"
    assert len(sessions) == 2
    assert all(s.entered and s.closed for s in sessions)
    assert sessions[0] is not sessions[1]


@pytest.mark.asyncio
async def test_runtime_failed_query_closes_session_and_next_call_recovers():
    from app.services.llm.yhs.runtime import create_company_information_tools
    repository, session, context = scoped_repository()
    sessions = []
    def factory():
        created = RuntimeSession()
        created.fail = not sessions
        sessions.append(created)
        return created
    tool = create_company_information_tools(context, session_factory=factory)[2]
    first = await tool.aexecute(tool.input_model())
    assert json.loads(first)["error"]["code"] == "internal_error"
    assert "private database details" not in first
    assert sessions[0].closed
    second = json.loads(await tool.aexecute(tool.input_model()))
    assert second["status"] == "success"
    assert sessions[1].closed


@pytest.mark.asyncio
async def test_runtime_cancellation_closes_session():
    import asyncio
    from app.services.llm.yhs.runtime import create_company_information_tools
    repository, session, context = scoped_repository()
    created = RuntimeSession()
    entered = asyncio.Event()
    async def wait(*args):
        entered.set()
        await asyncio.Event().wait()
    created.run_sync = wait
    tool = create_company_information_tools(context, session_factory=lambda: created)[2]
    task = asyncio.create_task(tool.aexecute(tool.input_model()))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert created.closed


def test_production_factory_connects_async_embedding(monkeypatch):
    from unittest.mock import AsyncMock
    from app.services import summary_embedding
    from app.services.llm.yhs.factory import create_company_information_registry
    repository, session, context = scoped_repository()
    embed = AsyncMock()
    monkeypatch.setattr(summary_embedding, "aembed_summary", embed)
    registry = create_company_information_registry(session, context=context)
    assert registry.information_tools.company_repository.embed_query is embed
    assert registry.information_tools.announcement_gateway is None


def test_chat_retrieval_round_trip_runs_on_app_loop(monkeypatch):
    """Worker-thread chat bridge -> real async agent -> A query -> model answer."""
    import asyncio
    import httpx
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from anyio import from_thread
    from app.routers import chat
    from app.services.llm.agent import AgentLLM, AgentMessage
    from app.services.llm.yhs import runtime

    repository, _, context = scoped_repository()
    requests, sessions, loops = [], [], []
    doc_id = str(uuid4())
    class Rows:
        def __init__(self, values): self.values = values
        def mappings(self): return self
        def __iter__(self): return iter(self.values)
    class SearchSession(RuntimeSession):
        async def run_sync(self, resolver, bound):
            assert bound == context
            loops.append(asyncio.get_running_loop())
            return doc_id
        async def execute(self, statement, params):
            assert "CAST(u.document_id AS TEXT) = :document_id" in str(statement)
            assert params["document_id"] == doc_id
            assert params["owner_id"] == str(context.user_id)
            self.queries.append((str(statement), params))
            return Rows([{
                "id": "unit-current", "document_id": doc_id, "owner_id": str(context.user_id),
                "content": "수출 실적 원문", "context": "수출 실적 원문",
                "source_refs": [{"id": "evidence", "text": "수출 실적 원문"}],
                "requirement_links": [{"verification_status": "pending", "topic": "수출"}],
                "similarity": 0.7 if "vector" in params else None,
            }])
    def factory():
        created = SearchSession()
        created.document_id = doc_id
        sessions.append(created)
        return created
    monkeypatch.setattr(runtime, "get_async_session_factory", lambda: factory)
    monkeypatch.setattr(chat, "get_agent_llm", lambda: AgentLLM(
        "test", "http://ollama", 4096, 0, 5, 128))
    # Keep actual tool registration but ensure no external servers are contacted.
    real_client = httpx.AsyncClient
    async def respond(request):
        payload = json.loads(request.content)
        requests.append((request.url.path, payload))
        if request.url.path == "/api/embed":
            assert payload["input"] == "수출 실적"
            return httpx.Response(200, json={"model": "bge-m3:latest", "embeddings": [[1.0, 0.0]]})
        if "format" in payload:
            assert "tools" not in payload
            return httpx.Response(200, json={"done": True, "message": {"role": "assistant",
                "content": json.dumps({"intent": "company_search", "query": "수출 실적"})}})
        available = {t["function"]["name"] for t in payload["tools"]}
        assert set(runtime.COMPANY_TOOL_NAMES) <= available
        assert "search_announcement" not in available
        assert "get_announcement_detail" not in available
        if payload["messages"][-1]["role"] == "user":
            message = {"role": "assistant", "content": "", "tool_calls": [{"function": {
                "name": "search_company_information", "arguments": {"query": "수출 실적"},
            }}]}
        else:
            result = json.loads(payload["messages"][-1]["content"])
            assert result["status"] == "success"
            assert result["data"]["results"][0]["excerpt"] == "수출 실적 원문"
            assert result["data"]["results"][0]["verification_status"] == "pending"
            message = {"role": "assistant", "content": "원문을 찾았으며 검토가 필요합니다."}
        return httpx.Response(200, json={"done": True, "message": message})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs:
                        real_client(**kwargs, transport=httpx.MockTransport(respond)))
    app = FastAPI()
    @app.get("/test-chat")
    def endpoint():
        return {"answer": from_thread.run(chat.generate_agent_reply,
            [AgentMessage(role="user", content="수출 실적 찾아줘")], "공고 기본정보", context)}
    with TestClient(app) as client:
        for _ in range(2):
            response = client.get("/test-chat")
            assert response.status_code == 200
            assert response.json()["answer"] == "원문을 찾았으며 검토가 필요합니다."
    assert len(sessions) == 2 and all(s.closed for s in sessions)
    assert len({id(loop) for loop in loops}) == 1
    assert [path for path, _ in requests].count("/api/embed") == 2
    assert all(len(s.queries) == 2 for s in sessions)  # keyword plus vector search


def test_registry_can_expose_only_company_a_tools():
    from app.services.llm.yhs.runtime import COMPANY_TOOL_NAMES
    repository, session, context = scoped_repository()
    registry = InformationToolRegistry(InformationRetrievalTools(repository))
    selected = registry.as_agent_tools(context, names=COMPANY_TOOL_NAMES)
    assert tuple(t.name for t in selected) == COMPANY_TOOL_NAMES
    with pytest.raises(ValueError, match="Unknown"):
        registry.as_agent_tools(context, names=("unregistered_tool",))


@pytest.mark.asyncio
async def test_long_search_is_bounded_and_never_exposes_full_metadata():
    from app.services.llm.yhs.registry import information_result
    rows = [make_company_unit("unit-" + str(i), "company-a", "a-current",
                              ('公司"\\\n' * 20000), "pending") for i in range(20)]
    for row in rows:
        row["source_refs"] = [{"text": "source" * 10000}]
        row["requirement_links"] = [{"verification_status": "pending", "requirement": "large" * 10000}]
    class Repository:
        async def search(self, **kwargs): return rows
    tools = InformationRetrievalTools(Repository())
    result = await tools.search_company_information("company-a", "test", limit=20)
    assert len(information_result(result).model_dump_json()) <= 16000
    assert result["total"] == 20
    for item in result["results"]:
        assert item["content_truncated"]
        assert "content" not in item and "requirement_links" not in item and "source_refs" not in item
        assert rows[0]["content"].startswith(item["excerpt"])


@pytest.mark.asyncio
async def test_all_detail_sections_reconstruct_without_loss():
    from app.services.llm.yhs.registry import information_result
    content = '회사 원문"\\\n😀' * 3000
    row = make_company_unit("unit", "owner", "a-current", content, "pending")
    row["context"] = "제목과 맥락 " + content
    row["source_refs"] = [{"document_name": "긴 이름" * 5000, "text": content, "id": str(i)} for i in range(3)]
    row["requirement_links"] = [{"verification_status": "pending", "requirement": content, "topic": str(i)} for i in range(3)]
    class Repository:
        async def get_by_id(self, **kwargs): return row
    tools = InformationRetrievalTools(Repository())
    for section in ("content", "context", "references", "requirement_links"):
        text, offset = "", 0
        while True:
            page = await tools.get_evidence_detail("owner", "unit", section, offset, 4000)
            assert len(information_result(page).model_dump_json()) <= 16000
            assert page["offset"] == offset
            text += page["text"]
            if not page["has_more"]:
                assert page["next_offset"] is None
                break
            assert page["next_offset"] > offset
            offset = page["next_offset"]
        expected = row["source_refs"] if section == "references" else row[section]
        assert (json.loads(text) if page["encoding"] == "json" else text) == expected
        assert len(text) == page["total_characters"]


@pytest.mark.asyncio
async def test_detail_offsets_and_bounds(tool_registry):
    result = await tool_registry.execute("get_evidence_detail",
        {"unit_id": "unit-001", "offset": 999999}, owner_id="company-a")
    assert result["error"] == "invalid_arguments"
    for args in ({"offset": -1}, {"limit": 0}, {"limit": 4001}, {"section": "sql"}):
        result = await tool_registry.execute("get_evidence_detail",
            {"unit_id": "unit-001", **args}, owner_id="company-a")
        assert result["error"] == "invalid_arguments"
    empty = await tool_registry.execute("get_evidence_detail",
        {"unit_id": "unit-001", "section": "content"}, owner_id="company-a")
    end = await tool_registry.execute("get_evidence_detail",
        {"unit_id": "unit-001", "offset": empty["total_characters"]}, owner_id="company-a")
    assert end["text"] == "" and end["next_offset"] is None and not end["has_more"]


def test_search_sql_projects_previews_instead_of_full_json():
    from app.services.llm.yhs.repository import SEARCH_COLUMNS
    assert "left(u.content, 600)" in SEARCH_COLUMNS
    assert "u.source_refs" not in SEARCH_COLUMNS
    assert "u.context" not in SEARCH_COLUMNS
    assert "u.requirement_links\n" not in SEARCH_COLUMNS


@pytest.mark.asyncio
async def test_review_a_status_is_exposed_without_promoting_pending():
    row = make_company_unit("unit", "owner", "a", "회사 원문", "pending")
    row["document_status"] = "needs_review"
    class Repository:
        async def search(self, **kwargs): return [row]
        async def get_by_id(self, **kwargs): return row
    tools = InformationRetrievalTools(Repository())
    search = await tools.search_company_information("owner", "test")
    detail = await tools.get_evidence_detail("owner", "unit")
    for item in (search["results"][0], detail):
        assert item["document_status"] == "needs_review"
        assert item["review_required"] is True
        assert item["verification_status"] == "pending"


@pytest.mark.asyncio
async def test_missing_findings_distinguish_absence_incomplete_and_partial():
    missing = {"status": "not_found_in_uploaded_sources", "scan_complete": True, "requirement": {"title": "실제 수출증빙"}}
    incomplete = {"status": "budget_exhausted", "reason": "호출 한도", "requirement": {"title": "권리 확인"}}
    partial = {"status": "partial", "scan_complete": True, "requirement": {"title": "제품 정보"}}
    subset = {"status": "not_found_in_selected_sources", "scan_complete": True}
    unsafe_absence = {"status": "not_found_in_uploaded_sources", "scan_complete": False}
    supported = {"status": "supported"}
    row = {"document_id": "a", "document_status": "needs_review", "extraction_incomplete": False,
           "missing_information": [missing, incomplete, partial, subset, unsafe_absence],
           "requirements": [supported, missing, incomplete, partial, subset, unsafe_absence]}
    class Repository:
        async def get_missing_information(self, owner): return row
    tool = InformationRetrievalTools(Repository())
    result = await tool.get_missing_company_information("owner", limit=10)
    assert result["total"] == 5  # deduplicated; supported excluded
    assert result["analysis_incomplete"]
    assert result["counts"] == {"not_found_in_uploaded_sources": 1, "additional_information_needed": 1,
                                "verification_incomplete": 2, "needs_confirmation": 1}
    assert [item["category"] for item in result["items"]] == ["not_found_in_uploaded_sources", "verification_incomplete", "additional_information_needed", "needs_confirmation", "verification_incomplete"]
    assert result["items"][1]["reason"].startswith("시스템 처리 시간 한도")
    assert "자료가 부족하다는 뜻이 아니" in result["summary_for_user"]


@pytest.mark.asyncio
async def test_missing_findings_paging_preserves_original_long_records():
    from app.services.llm.yhs.registry import information_result
    record = {"status": "validation_incomplete", "reason": '인용"\n' * 3000,
              "requirement": {"title": "긴 제목" * 300}}
    row = {"document_id": "a", "document_status": "needs_review", "requirements": [record],
           "missing_information": [record], "extraction_incomplete": True}
    class Repository:
        async def get_missing_information(self, owner): return row
    tool = InformationRetrievalTools(Repository())
    summary = await tool.get_missing_company_information("owner", limit=1)
    assert summary["items"][0]["reason_truncated"]
    assert len(information_result(summary).model_dump_json()) <= 16000
    full, offset = "", 0
    while True:
        page = await tool.get_missing_company_information("owner", record_index=0, text_offset=offset, text_limit=4000)
        assert len(information_result(page).model_dump_json()) <= 16000
        full += page["text"]
        if not page["has_more"]: break
        assert page["next_text_offset"] > offset
        offset = page["next_text_offset"]
    assert json.loads(full) == record
    assert (await tool.get_missing_company_information("owner", record_index=3))["error"] == "invalid_arguments"


@pytest.mark.asyncio
async def test_missing_findings_no_records_does_not_claim_no_missing_data():
    class Repository:
        async def get_missing_information(self, owner):
            return {"document_id": "a", "document_status": "needs_review", "requirements": [], "missing_information": []}
    result = await InformationRetrievalTools(Repository()).get_missing_company_information("owner")
    assert result["total"] == 0 and result["analysis_incomplete"] is True


@pytest.mark.asyncio
async def test_missing_repository_uses_same_owner_and_current_a_scope():
    repository, session, context = scoped_repository()
    captured = []
    async def execute(statement, params):
        assert "FROM company_information_documents" in str(statement)
        assert "CAST(a.owner_id AS TEXT) = :owner_id" in str(statement)
        assert params == {"document_id": session.document_id, "owner_id": str(context.user_id)}
        captured.append(params)
        return SimpleNamespace(mappings=lambda: SimpleNamespace(first=lambda: {
            "document_id": session.document_id, "document_status": "needs_review", "requirements": [], "missing_information": []}))
    session.execute = execute
    assert (await repository.get_missing_information(str(context.user_id)))["document_status"] == "needs_review"
    with pytest.raises(CompanyInformationUnavailable):
        await repository.get_missing_information(str(uuid4()))
    assert len(captured) == 1


@pytest.mark.asyncio
async def test_search_diagnostic_logs_ids_scores_and_bounded_preview(caplog):
    import logging
    repo = FakeCompanyRepository()
    repo.context = scoped_repository()[2]
    repo.rows[0]["content"] = "수출 " + "긴 원문" * 1000
    registry = InformationToolRegistry(InformationRetrievalTools(repo))
    with caplog.at_level(logging.INFO, logger="app.services.llm.yhs.tools"):
        result = await registry.execute("search_company_information", {"query": "수출"}, owner_id="company-a")
    assert result["ok"]
    line = next(record.getMessage() for record in caplog.records if record.getMessage().startswith("company_information_result "))
    payload = json.loads(line.split(" ", 1)[1])
    assert payload["request_id"] == str(repo.context.request_id)
    assert payload["query"] == "수출"
    assert payload["results"][0]["unit_id"] == "unit-001"
    assert len(payload["results"][0]["excerpt_preview"]) <= 180
    assert repo.rows[0]["content"] not in line


@pytest.mark.asyncio
async def test_missing_diagnostic_logs_category_counts(caplog):
    import logging
    class Repository:
        context = scoped_repository()[2]
        async def get_missing_information(self, owner):
            return {"document_id": "a", "document_status": "needs_review", "extraction_incomplete": True,
                    "requirements": [{"status": "budget_exhausted", "reason": "호출 한도", "requirement": {"title": "수출 증빙"}}]}
    registry = InformationToolRegistry(InformationRetrievalTools(Repository()))
    with caplog.at_level(logging.INFO, logger="app.services.llm.yhs.tools"):
        result = await registry.execute("get_missing_company_information", {}, owner_id="owner")
    line = next(record.getMessage() for record in caplog.records if record.getMessage().startswith("company_information_result "))
    payload = json.loads(line.split(" ", 1)[1])
    assert payload["counts"]["verification_incomplete"] == 1
    assert payload["counts"]["not_found_in_uploaded_sources"] == 0
    assert payload["analysis_incomplete"]
    assert payload["items"][0]["reason_preview"].startswith("시스템 처리 시간 한도")


def test_status_summarizes_notice_requirements_apart_from_stored_evidence():
    """Stored evidence counts are not requirements; the agent once read 38 verified
    evidence units as "all 38 requirements are met"."""
    from app.services.llm.yhs.repository import summarize_requirements
    from app.services.llm.yhs.presentation import for_model
    records = [{"status": s, "requirement": {"title": t}} for s, t in (
        ("supported", "인증 보유"), ("supported", "채용 계획"), ("partial", "인원 현황"),
        ("missing_evidence", "매출 증가율"), ("missing_evidence", "청년 고용 비율"),
        ("budget_exhausted", "사업성 및 목표"), ("not_applicable", "개인정보 동의"))]
    summary = summarize_requirements(records)
    assert summary["total"] == 7
    assert (summary["supported"], summary["partial"], summary["missing_evidence"],
            summary["unchecked"], summary["excluded"]) == (2, 1, 2, 1, 1)
    assert summary["missing_titles"] == ["매출 증가율", "청년 고용 비율"]
    assert summary["unchecked_titles"] == ["사업성 및 목표"]
    assert summarize_requirements([]) is None and summarize_requirements(None) is None

    shown = for_model({"verified_units": 38, "pending_units": 4, "requirement_summary": summary}, "status")
    # Stored-evidence counts never reach the model, so they never reach the user.
    assert "검증된 근거 수" not in shown and "검증 대기 근거 수" not in shown
    assert shown["공고 요구사항 판정"]["근거 있음"] == 2
    assert shown["공고 요구사항 판정"]["근거 없음"] == 2
    assert "확인 완료 항목 수" not in shown


def test_status_note_forbids_judging_the_business_from_counts():
    import inspect
    from app.services.llm.yhs.tools import InformationRetrievalTools
    source = inspect.getsource(InformationRetrievalTools.get_company_information_status)
    assert "사업성" in source and "회사정보 검색" in source


def test_status_sentence_says_what_the_user_can_do_without_evidence_counts():
    from app.services.llm.yhs.tools import status_sentence
    text = status_sentence({"document_status": "needs_review", "pending_units": 12,
                            "requirement_summary": {"total": 10, "unchecked": 3}})
    assert "10개 중 7개를 확인" in text and "3개는 시스템이 아직 확인하지 못했으며" in text
    assert "다시 실행하면 이어서 확인" in text and "12" not in text
    assert status_sentence({"document_status": "ready"}) == "회사정보는 준비가 끝났습니다."
