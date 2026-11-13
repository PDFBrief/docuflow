"""
실제 PostgreSQL 기업정보 통합 테스트

테스트 목적:
1. 실제 PostgreSQL DB 연결 확인
2. company_information_units 테이블 구조 확인
3. 실제 기업정보 데이터 조회
4. 키워드 기반 기업정보 검색
5. 기업별 데이터 격리 확인
6. 검증 상태 집계 및 Tool Registry 실행 확인

기존 test_tools.py와의 차이:
- test_tools.py는 Fake Repository 사용
- 이 파일은 실제 PostgreSQL에 연결

주의:
- 테스트 중 INSERT, UPDATE, DELETE는 수행하지 않는다.
- 읽기 전용 SELECT만 수행한다.
- 임베딩 모델은 아직 연결하지 않는다.
- 공고 검색 서비스도 아직 연결하지 않는다.
"""

import os
import re

from pathlib import Path
from uuid import uuid4
from app.services.llm.contracts import AgentContext
from app.services.llm.yhs.repository import CompanyInformationUnavailable

import pytest
import pytest_asyncio

from dotenv import load_dotenv

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.services.llm.yhs.repository import (
    CompanyUnitRepository,
)

from app.services.llm.yhs.factory import (
    create_information_tool_registry,
)

from app.services.llm.yhs.tools import (
    verification_status,
)


# --------------------------------------------------
# 1. 환경변수 로드
# --------------------------------------------------

# 현재 파일:
# backend/app/services/llm/yhs/test_repository_db.py
#
# parents[4]는 backend 디렉터리를 의미한다.
BACKEND_DIR = Path(__file__).resolve().parents[4]


# 프로젝트에서 사용하는 .env 파일을 확인한다.
# 이미 설정된 환경변수는 덮어쓰지 않는다.
ENV_FILES = [
    BACKEND_DIR / ".env",
    BACKEND_DIR / ".env.local",
    BACKEND_DIR.parent / ".env",
]

for env_file in ENV_FILES:
    if env_file.exists():
        load_dotenv(
            dotenv_path=env_file,
            override=False,
        )


# 실제 DB 테스트는 명시적으로 실행할 때만 활성화한다.
#
# 기존 pytest 전체 실행 시 실수로 운영 DB에
# 연결하는 상황을 방지하기 위한 설정이다.
if os.getenv("RUN_DB_INTEGRATION") != "1":
    pytest.skip(
        "RUN_DB_INTEGRATION=1일 때만 DB 테스트 실행",
        allow_module_level=True,
    )


def get_async_database_url():
    """
    기존 DATABASE_URL을 비동기 DB 연결용으로 변환한다.

    예:
        postgresql://...
            ↓
        postgresql+asyncpg://...

    DB 주소나 계정 정보를 코드에 직접 작성하지 않고
    기존 환경변수를 재사용한다.
    """

    database_url = os.getenv("DATABASE_URL")

    if not database_url:
        pytest.fail(
            "DATABASE_URL 환경변수가 없습니다. "
            "backend/.env 파일을 확인하세요."
        )

    # SQLAlchemy URL 객체로 변환.
    url = make_url(database_url)

    # PostgreSQL을 사용하는지 확인.
    if url.get_backend_name() != "postgresql":
        pytest.fail(
            "현재 DATABASE_URL이 PostgreSQL이 아닙니다."
        )

    # 기존 동기 연결 URL을 asyncpg URL로 변환.
    if url.drivername != "postgresql+asyncpg":
        url = url.set(
            drivername="postgresql+asyncpg"
        )

    return url


# --------------------------------------------------
# 2. 실제 DB 세션 Fixture
# --------------------------------------------------

@pytest_asyncio.fixture
async def db_session():
    """
    실제 PostgreSQL 비동기 세션 생성.

    처리 과정:
    1. DATABASE_URL 읽기
    2. SQLAlchemy AsyncEngine 생성
    3. 비동기 DB 세션 생성
    4. 테스트 함수에 세션 전달
    5. 테스트 종료 후 세션과 연결 정리

    Returns:
        AsyncSession
    """

    database_url = get_async_database_url()

    # 실제 PostgreSQL 비동기 엔진 생성.
    engine = create_async_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={
            "timeout": 10,
        },
    )

    # 세션 생성 Factory.
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    try:
        # 각 테스트에 독립적인 DB 세션 제공.
        async with session_factory() as session:
            try:
                # 기존 데이터 변경을 방지하기 위해
                # 트랜잭션을 읽기 전용으로 설정한다.
                await session.execute(
                    text(
                        "SET TRANSACTION READ ONLY"
                    )
                )

                yield session

            finally:
                # 테스트에서 트랜잭션을 커밋하지 않는다.
                await session.rollback()

    finally:
        # 테스트 종료 후 엔진의 연결 풀 정리.
        await engine.dispose()


# --------------------------------------------------
# 3. 실제 기업정보 샘플 조회
# --------------------------------------------------

async def get_sample_company_unit(
    session: AsyncSession,
) -> dict:
    """
    실제 company_information_units에서
    테스트에 사용할 기업정보 1개 조회.

    조건:
    - owner_id가 존재해야 한다.
    - content가 비어 있지 않아야 한다.

    테스트용 데이터를 새로 생성하지 않고
    DB에 이미 저장된 데이터를 사용한다.
    """

    result = await session.execute(text("""
        SELECT CAST(u.id AS TEXT) AS id, CAST(u.owner_id AS TEXT) AS owner_id,
               CAST(u.document_id AS TEXT) AS document_id, u.content, u.context,
               a.announcement_id
        FROM company_information_units u
        JOIN company_information_documents a ON a.id = u.document_id
        WHERE a.status IN ('ready', 'needs_review') AND u.owner_id = a.owner_id
          AND length(trim(u.content)) > 0
        ORDER BY a.created_at DESC, u.position
    """))
    for row in result.mappings().all():
        sample = dict(row)
        repository = CompanyUnitRepository(session, context=sample_context(sample))
        try:
            if await repository._current_document_id(sample["owner_id"]) == sample["document_id"]:
                return sample
        except CompanyInformationUnavailable:
            continue
    pytest.skip("현재 자료와 일치하는 ready/needs_review A가 없습니다.")


def sample_context(sample):
    return AgentContext(user_id=sample["owner_id"], announcement_id=sample["announcement_id"],
                        conversation_id=uuid4(), request_id=uuid4())


def extract_search_keyword(
    content: str,
) -> str:
    """
    실제 기업정보 본문에서 검색어 추출.

    하드코딩된 검색어 대신 실제 DB 내용에서
    키워드를 추출하여 검색 테스트에 사용한다.

    예:
        '2025년 일본 시장에 제품을 수출함'
            ↓
        '2025년'
    """

    keywords = re.findall(
        r"[가-힣A-Za-z0-9]{2,}",
        content,
    )

    if not keywords:
        pytest.fail(
            "테스트 데이터에서 검색어를 추출할 수 없습니다."
        )

    return keywords[0]


# --------------------------------------------------
# 4. 테스트 1: DB 연결
# --------------------------------------------------

@pytest.mark.asyncio
async def test_database_connection(db_session):
    """
    실제 PostgreSQL 연결 테스트.

    SELECT 1 쿼리를 실행하여
    DB 서버와 정상적으로 통신되는지 확인한다.
    """

    result = await db_session.execute(
        text("SELECT 1")
    )

    value = result.scalar_one()

    assert value == 1

    print("\n[PASS] PostgreSQL 연결 성공")


# --------------------------------------------------
# 5. 테스트 2: 테이블 구조
# --------------------------------------------------

@pytest.mark.asyncio
async def test_company_information_table(db_session):
    """
    company_information_units 테이블 구조 확인.

    Repository가 사용하는 컬럼이
    실제 DB에 모두 존재하는지 검사한다.
    """

    sql = text("""
        SELECT column_name

        FROM information_schema.columns

        WHERE table_name = 'company_information_units'
          AND table_schema = ANY(
              current_schemas(false)
          )
    """)

    result = await db_session.execute(sql)

    actual_columns = {
        row[0]
        for row in result.fetchall()
    }

    # 현재 Repository에서 사용하는 필수 컬럼.
    required_columns = {
        "id",
        "document_id",
        "owner_id",
        "position",
        "content",
        "context",
        "embedding_text",
        "embedding_model",
        "dimensions",
        "embedding",
        "source_refs",
        "requirement_links",
    }

    # 실제 DB에 없는 컬럼을 확인한다.
    missing_columns = (
        required_columns - actual_columns
    )

    print(
        "\n실제 컬럼 목록:",
        sorted(actual_columns),
    )

    # 누락된 컬럼이 있다면 해당 이름 표시.
    assert not missing_columns, (
        f"누락된 컬럼: {sorted(missing_columns)}"
    )

    print("[PASS] 기업정보 테이블 구조 정상")


# --------------------------------------------------
# 6. 테스트 3: 실제 데이터 조회
# --------------------------------------------------

@pytest.mark.asyncio
async def test_get_company_unit(db_session):
    """
    실제 기업정보 ID 기반 조회 테스트.

    실제 DB에서 샘플을 선택한 뒤
    CompanyUnitRepository.get_by_id()로
    같은 데이터를 조회할 수 있는지 확인한다.
    """

    # 실제 DB에서 테스트용 기업정보 선택.
    sample = await get_sample_company_unit(
        db_session
    )

    # 실제 DB 세션으로 Repository 생성.
    repository = CompanyUnitRepository(
        session=db_session,
        context=sample_context(sample),
        embed_query=None,
    )

    # 기업정보 ID 기반 조회.
    result = await repository.get_by_id(
        owner_id=sample["owner_id"],
        unit_id=sample["id"],
    )

    # 데이터 조회 결과 확인.
    assert result is not None

    assert result["id"] == sample["id"]

    assert (
        result["owner_id"]
        == sample["owner_id"]
    )

    assert result["content"] == sample["content"]

    print("\n[PASS] 기업정보 ID 조회 성공")
    print(
        "조회된 기업정보:",
        result["content"][:100],
    )


# --------------------------------------------------
# 7. 테스트 4: 실제 키워드 검색
# --------------------------------------------------

@pytest.mark.asyncio
async def test_company_keyword_search(db_session):
    """
    실제 기업정보 키워드 검색 테스트.

    처리 과정:
    1. DB에서 기업정보 샘플 조회
    2. 본문에서 키워드 추출
    3. Repository.search() 실행
    4. 검색 결과와 owner_id 확인

    이번 단계에서는 임베딩 함수를 연결하지 않아
    키워드 검색만 검증한다.
    """

    sample = await get_sample_company_unit(
        db_session
    )

    # 실제 기업정보에서 검색 키워드 추출.
    keyword = extract_search_keyword(
        sample["content"]
    )

    # 실제 DB를 사용하는 Repository 생성.
    repository = CompanyUnitRepository(
        session=db_session,
        context=sample_context(sample),

        # 현재는 키워드 검색만 사용.
        embed_query=None,
    )

    # 기업정보 검색 실행.
    results = await repository.search(
        owner_id=sample["owner_id"],
        query=keyword,
        limit=20,

        # pending 데이터도 검색 대상에 포함.
        include_pending=True,
    )

    print("\n검색 키워드:", keyword)
    print("검색 결과 수:", len(results))

    # 실제 데이터가 검색되어야 한다.
    assert len(results) > 0

    # 모든 결과가 동일한 기업 소유인지 확인.
    for row in results:
        assert (
            row["owner_id"]
            == sample["owner_id"]
        )
        assert row["document_id"] == sample["document_id"]

        # RRF 점수가 포함되었는지 확인.
        assert "rrf_score" in row

        assert row["rrf_score"] > 0

    # 첫 번째 검색 결과 미리보기.
    print(
        "첫 번째 검색 결과:",
        str(results[0]["excerpt"])[:100],
    )

    print("[PASS] 실제 기업정보 키워드 검색 성공")


# --------------------------------------------------
# 8. 테스트 5: 다른 기업 데이터 접근 차단
# --------------------------------------------------

@pytest.mark.asyncio
async def test_company_data_isolation(db_session):
    """
    다른 기업의 정보 접근 차단 테스트.

    실제 기업정보의 ID를 알고 있더라도
    owner_id가 다르면 조회 결과가 없어야 한다.
    """

    sample = await get_sample_company_unit(
        db_session
    )

    repository = CompanyUnitRepository(
        session=db_session,
        context=sample_context(sample),
    )

    # 실제 소유자가 아닌 다른 owner_id 사용.
    other_owner_id = (
        sample["owner_id"]
        + "-unauthorized-test"
    )

    # 다른 기업의 owner_id로 같은 unit 조회.
    with pytest.raises(CompanyInformationUnavailable):
        await repository.get_by_id(owner_id=other_owner_id, unit_id=sample["id"])
    result = None

    # 다른 사용자에게 데이터가 노출되면 안 된다.
    assert result is None

    print("\n[PASS] 기업별 데이터 접근 제한 정상")


# --------------------------------------------------
# 9. 테스트 6: 상태 집계 및 Tool 실행
# --------------------------------------------------

@pytest.mark.asyncio
async def test_company_status_and_tool(
    db_session,
):
    """
    실제 DB를 이용한 검증 상태 및 Tool 실행 테스트.

    확인 내용:
    1. requirement_links 관련 상태 집계
    2. Tool Registry 생성
    3. Registry를 통한 실제 DB 검색
    4. 결과에 검증 상태 포함 여부 확인
    """

    sample = await get_sample_company_unit(
        db_session
    )

    repository = CompanyUnitRepository(
        session=db_session,
        context=sample_context(sample),
    )

    # 1. 실제 DB의 상태 집계.
    status = await repository.get_status(
        owner_id=sample["owner_id"],
    )

    assert status["total_units"] >= 1

    print("\n기업정보 상태 집계:", status)

    # 2. Tool Registry 생성.
    #
    # DB 세션은 실제 PostgreSQL을 사용한다.
    # 임베딩과 공고 검색은 아직 연결하지 않는다.
    registry = create_information_tool_registry(
        db_session=db_session,
        context=sample_context(sample),
        embed_query=None,
        announcement_gateway=None,
    )

    # 3. 실제 데이터에서 검색어 추출.
    keyword = extract_search_keyword(
        sample["content"]
    )

    # 4. Registry를 통해 Tool 실행.
    result = await registry.execute(
        name="search_company_information",
        arguments={
            "query": keyword,
            "limit": 5,
            "include_pending": True,
        },
        owner_id=sample["owner_id"],
    )

    assert result["ok"] is True
    assert result["total"] > 0

    # 5. 각 검색 결과에 검증 상태가 존재하는지 확인.
    for item in result["results"]:
        assert "verification_status" in item

    # 6. 실제 저장된 unit의 상태도 확인.
    unit = await repository.get_by_id(
        owner_id=sample["owner_id"],
        unit_id=sample["id"],
    )

    unit_status = verification_status(unit)

    print("샘플 기업정보 검증 상태:", unit_status)
    print("Tool 검색 결과 수:", result["total"])

    print("[PASS] 실제 DB 기반 Tool 실행 성공")


@pytest.mark.asyncio
async def test_other_a_detail_is_excluded(db_session):
    sample = await get_sample_company_unit(db_session)
    repository = CompanyUnitRepository(db_session, context=sample_context(sample))
    rows = await db_session.execute(text("""
        SELECT CAST(id AS TEXT) AS id FROM company_information_units
        WHERE CAST(owner_id AS TEXT) = :owner
          AND CAST(document_id AS TEXT) <> :document LIMIT 1
    """), {"owner": sample["owner_id"], "document": sample["document_id"]})
    other = rows.mappings().first()
    if other is None:
        pytest.skip("동일 사용자에게 다른 A의 근거가 없습니다.")
    assert await repository.get_by_id(sample["owner_id"], other["id"]) is None
