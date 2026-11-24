"""
기업정보 DB 접근 Repository

담당 기능:
1. company_information_units 테이블 조회
2. 키워드 기반 기업정보 검색
3. pgvector 기반 벡터 유사도 검색
4. RRF를 이용한 검색 결과 병합
5. 기업정보 ID 기반 조회
6. 기업정보 검증 상태 집계

설계 원칙:
- Repository는 DB 접근만 담당한다.
- tools.py 또는 registry.py를 import하지 않는다.
- 모든 조회에 서버의 사용자·현재 공고로 확정한 최신 A 범위를 적용한다.
- pending 데이터도 검색할 수 있게 한다.
"""

import math
import re
from collections import Counter

from typing import Any, Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.llm.contracts import AgentContext


REQUIREMENT_GROUPS = {
    "supported": ("supported",),
    "partial": ("partial",),
    "missing_evidence": ("missing_evidence", "not_found_in_uploaded_sources", "not_found_in_selected_sources"),
    "unchecked": ("budget_exhausted", "validation_error", "validation_incomplete", "screening_unresolved"),
    "excluded": ("not_applicable", "invalid_requirement"),
}


def summarize_requirements(records) -> dict | None:
    """How the notice requirements of the current A were judged.

    This is the readiness of A per requirement, not a judgement of the business:
    "missing_evidence" means the uploads did not answer it.
    """
    records = [r for r in records or [] if isinstance(r, dict)]
    if not records:
        return None
    counts = Counter(r.get("status") for r in records)

    def titles(group):
        return [str((r.get("requirement") or {}).get("title") or "")[:80]
                for r in records if r.get("status") in REQUIREMENT_GROUPS[group]][:5]

    summary = {"total": len(records)}
    summary.update({group: sum(counts[s] for s in statuses) for group, statuses in REQUIREMENT_GROUPS.items()})
    # Part of "excluded": listed for the applicant to tick, not searched in the uploads.
    summary["checklist"] = sum((r.get("requirement") or {}).get("group") == "checklist" for r in records)
    summary["missing_titles"] = titles("missing_evidence")
    summary["unchecked_titles"] = titles("unchecked")
    return summary


class CompanyInformationUnavailable(Exception):
    """No current, usable A exists in the authenticated announcement scope."""


def resolve_current_document(db, context: AgentContext):
    from app.services.company_information_service import owned_preparation, snapshot, available

    from fastapi import HTTPException

    try:
        prep = owned_preparation(db, context.user_id, context.announcement_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise CompanyInformationUnavailable() from exc
        raise
    current, digest = snapshot(db, prep)
    document = available(db, prep, digest, current)
    if document is None:
        raise CompanyInformationUnavailable()
    return str(document.id)


# 기존 임베딩 모델의 검색어 임베딩 함수 타입.
#
# 반환 예시:
# {
#     "model": "embedding-model",
#     "dimensions": 768,
#     "embedding": [0.1, 0.2, ...]
# }
EmbedQuery = Callable[
    [str],
    Awaitable[dict[str, Any]],
]


# 기업정보 조회에 공통으로 사용하는 컬럼.
UNIT_COLUMNS = """
    CAST(u.id AS TEXT) AS id,
    CAST(u.document_id AS TEXT) AS document_id,
    CAST(u.owner_id AS TEXT) AS owner_id,
    (SELECT a.status FROM company_information_documents a WHERE a.id = u.document_id) AS document_status,
    u.position,
    u.content,
    u.context,
    u.source_refs,
    u.requirement_links
"""


# requirement_links가 정상적인 JSON 배열인지 확인한다.
# NULL 또는 배열이 아닌 값은 빈 배열로 처리한다.
SAFE_LINKS_SQL = """
    CASE
        WHEN jsonb_typeof(
            CAST(u.requirement_links AS JSONB)
        ) = 'array'
        THEN CAST(u.requirement_links AS JSONB)
        ELSE CAST('[]' AS JSONB)
    END
"""


# verified 상태만 검색할 경우 추가할 SQL 조건.
#
# 모든 requirement_links가 verified인 경우만 허용한다.
# pending, rejected, mixed, unknown은 검색에서 제외한다.
VERIFIED_ONLY_SQL = f"""
    AND jsonb_array_length(({SAFE_LINKS_SQL})) > 0
    AND NOT EXISTS (
        SELECT 1
        FROM jsonb_array_elements(
            ({SAFE_LINKS_SQL})
        ) AS link(value)
        WHERE link.value->>'verification_status'
            IS DISTINCT FROM 'verified'
    )
"""


# Search returns previews and scalar summaries, never full source/link JSON.
SEARCH_COLUMNS = f"""
    CAST(u.id AS TEXT) AS id,
    CAST(u.document_id AS TEXT) AS document_id,
    CAST(u.owner_id AS TEXT) AS owner_id,
    (SELECT a.status FROM company_information_documents a WHERE a.id = u.document_id) AS document_status,
    u.position,
    left(u.content, 600) AS excerpt,
    length(u.content) AS content_length,
    (SELECT CASE WHEN count(*) = 0 THEN 'unknown'
        WHEN count(DISTINCT coalesce(link.value->>'verification_status', 'unknown')) > 1 THEN 'mixed'
        ELSE min(coalesce(link.value->>'verification_status', 'unknown')) END
     FROM jsonb_array_elements(({SAFE_LINKS_SQL})) AS link(value)) AS verification_status
"""


class CompanyUnitRepository:
    """
    기업정보 조회 Repository.

    Args:
        session:
            SQLAlchemy 비동기 DB 세션

        embed_query:
            검색어 임베딩 생성 함수.
            전달하지 않으면 키워드 검색만 수행한다.
    """

    def __init__(
        self,
        session: AsyncSession,
        embed_query: EmbedQuery | None = None,
        *,
        context: AgentContext,
    ):
        self.session = session
        self.embed_query = embed_query
        self.context = context

    async def _current_document_id(self, owner_id: str) -> str:
        if str(owner_id) != str(self.context.user_id):
            raise CompanyInformationUnavailable()
        # Resolve on every operation so a reused registry cannot retain a stale A.
        return await self.session.run_sync(resolve_current_document, self.context)

    async def _keyword_search(
        self,
        owner_id: str,
        query: str,
        limit: int,
        include_pending: bool,
    ) -> list[dict]:
        """
        키워드 기반 기업정보 검색.

        처리 과정:
        1. 검색어에서 키워드 추출
        2. 기업정보의 여러 컬럼에서 키워드 검색
        3. 컬럼별 가중치를 이용해 점수 계산
        4. 점수가 높은 결과부터 반환
        """

        # 1. 검색어에서 한글, 영문, 숫자 키워드 추출.
        keywords = list(
            dict.fromkeys(
                re.findall(
                    r"[가-힣A-Za-z0-9]{2,}",
                    query.lower(),
                )
            )
        )[:6]

        if not keywords:
            return []

        params = {
            "document_id": await self._current_document_id(owner_id),
            "owner_id": str(owner_id),
            "limit": limit,
        }

        search_conditions = []
        score_expressions = []

        # 검색 대상 컬럼과 가중치.
        # 본문에 포함된 키워드를 더 중요하게 평가한다.
        search_columns = [
            ("u.content", 3),
            ("u.context", 2),
            ("u.embedding_text", 1),
            ("u.source_refs", 1),
        ]

        for index, keyword in enumerate(keywords):
            param_name = f"keyword_{index}"
            params[param_name] = keyword

            keyword_conditions = []

            for column, weight in search_columns:
                # 컬럼을 문자열로 변환하고
                # 대소문자를 무시하여 검색한다.
                condition = (
                    "strpos("
                    f"lower(COALESCE(CAST({column} AS TEXT), '')),"
                    f" :{param_name}"
                    ") > 0"
                )

                keyword_conditions.append(condition)

                # 키워드가 일치하면 가중치만큼 점수 추가.
                score_expressions.append(
                    f"CASE WHEN {condition} "
                    f"THEN {weight} ELSE 0 END"
                )

            search_conditions.append(
                "(" + " OR ".join(keyword_conditions) + ")"
            )

        where_sql = " OR ".join(search_conditions)
        score_sql = " + ".join(score_expressions)

        # pending 포함 여부에 따라 추가 조건 설정.
        status_filter = (
            ""
            if include_pending
            else VERIFIED_ONLY_SQL
        )

        # 2. 실제 검색 SQL.
        # owner_id를 이용해 다른 기업 정보는 제외한다.
        sql = text(f"""
            SELECT
                {SEARCH_COLUMNS},
                CAST(NULL AS DOUBLE PRECISION) AS similarity

            FROM company_information_units u

            WHERE CAST(u.owner_id AS TEXT) = :owner_id
              AND CAST(u.document_id AS TEXT) = :document_id
              AND ({where_sql})

              {status_filter}

            ORDER BY
                ({score_sql}) DESC,
                u.position ASC NULLS LAST

            LIMIT :limit
        """)

        result = await self.session.execute(
            sql,
            params,
        )

        # 3. 검색 결과를 dict 목록으로 변환한다.
        return [
            dict(row)
            for row in result.mappings()
        ]

    async def _vector_search(
        self,
        owner_id: str,
        query: str,
        limit: int,
        include_pending: bool,
    ) -> list[dict]:
        """
        pgvector 기반 기업정보 의미 검색.

        처리 과정:
        1. 검색어 임베딩 생성
        2. 임베딩 모델 및 차원 검증
        3. PostgreSQL에서 코사인 거리 계산
        4. 관련성이 높은 기업정보 반환
        """

        # 임베딩 함수가 연결되지 않았다면
        # 벡터 검색을 생략한다.
        if self.embed_query is None:
            return []

        # 1. 검색어 임베딩 생성.
        document_id = await self._current_document_id(owner_id)
        embedded = await self.embed_query(query)

        vector = embedded.get("embedding")

        if vector is None:
            vector = embedded.get("vector")

        model_name = (
            embedded.get("model")
            or embedded.get("model_name")
        )

        if vector is None or not model_name:
            raise ValueError(
                "임베딩 결과에 모델명 또는 벡터가 없습니다."
            )

        # 벡터 값을 실수 목록으로 변환한다.
        vector = [
            float(value)
            for value in vector
        ]

        # 유효하지 않은 벡터는 차단한다.
        if not vector or not all(
            math.isfinite(value)
            for value in vector
        ):
            raise ValueError(
                "유효하지 않은 임베딩 벡터입니다."
            )

        # 코사인 거리를 계산할 수 없는 영벡터 차단.
        if not any(value != 0 for value in vector):
            raise ValueError(
                "영벡터는 코사인 검색에 사용할 수 없습니다."
            )

        dimensions = int(
            embedded.get(
                "dimensions",
                len(vector),
            )
        )

        # DB에 저장된 임베딩과 동일한 차원인지 확인.
        if len(vector) != dimensions:
            raise ValueError(
                "임베딩 벡터 차원이 일치하지 않습니다."
            )

        # pgvector 입력 형식으로 변환한다.
        vector_string = (
            "["
            + ",".join(map(str, vector))
            + "]"
        )

        status_filter = (
            ""
            if include_pending
            else VERIFIED_ONLY_SQL
        )

        # 2. 코사인 유사도 기반 벡터 검색.
        #
        # <=> : 코사인 거리
        # 1 - 코사인 거리 : 코사인 유사도
        #
        # 동일 모델·차원의 임베딩만 검색한다.
        sql = text(f"""
            SELECT
                {SEARCH_COLUMNS},

                1 - (
                    u.embedding
                    <=> CAST(:vector AS vector)
                ) AS similarity

            FROM company_information_units u

            WHERE CAST(u.owner_id AS TEXT) = :owner_id
              AND CAST(u.document_id AS TEXT) = :document_id
              AND u.embedding IS NOT NULL
              AND u.embedding_model = :model_name
              AND u.dimensions = :dimensions

              {status_filter}

            ORDER BY
                u.embedding
                <=> CAST(:vector AS vector)

            LIMIT :limit
        """)

        result = await self.session.execute(
            sql,
            {
                "owner_id": str(owner_id),
                "document_id": document_id,
                "vector": vector_string,
                "model_name": model_name,
                "dimensions": dimensions,
                "limit": limit,
            },
        )

        return [
            dict(row)
            for row in result.mappings()
        ]

    async def search(
        self,
        owner_id: str,
        query: str,
        limit: int = 5,
        include_pending: bool = True,
    ) -> list[dict]:
        """
        기업정보 하이브리드 검색.

        키워드 검색과 벡터 검색을 수행한 뒤
        RRF(Reciprocal Rank Fusion)로 결과를 병합한다.

        RRF 공식:
            score = Σ 1 / (60 + rank)

        두 검색 결과에 모두 등장한 기업정보는
        양쪽 순위 점수를 합산한다.
        """

        # 1. 최종 반환 개수보다 많은 후보를 조회한다.
        candidate_limit = min(
            limit * 3,
            60,
        )

        # 2. 키워드 검색.
        keyword_results = await self._keyword_search(
            owner_id=owner_id,
            query=query,
            limit=candidate_limit,
            include_pending=include_pending,
        )

        # 3. 벡터 검색.
        # 임베딩 함수가 없으면 빈 목록이 반환된다.
        vector_results = await self._vector_search(
            owner_id=owner_id,
            query=query,
            limit=candidate_limit,
            include_pending=include_pending,
        )

        # 4. 중복 데이터를 병합하기 위한 딕셔너리.
        merged = {}

        for results in (
            keyword_results,
            vector_results,
        ):
            for rank, row in enumerate(
                results,
                start=1,
            ):
                unit_id = row["id"]

                if unit_id not in merged:
                    merged[unit_id] = {
                        "row": row.copy(),
                        "rrf_score": 0.0,
                    }

                # 검색 순위가 높을수록 큰 점수 부여.
                merged[unit_id]["rrf_score"] += (
                    1 / (60 + rank)
                )

                # 벡터 검색에서 계산한 유사도 저장.
                if row.get("similarity") is not None:
                    merged[unit_id]["row"]["similarity"] = (
                        row["similarity"]
                    )

        # 5. RRF 점수 기준 내림차순 정렬.
        ranked = sorted(
            merged.values(),
            key=lambda item: item["rrf_score"],
            reverse=True,
        )

        # 6. 최종 검색 결과 반환.
        return [
            {
                **item["row"],
                "rrf_score": item["rrf_score"],
            }
            for item in ranked[:limit]
        ]

    async def get_by_id(
        self,
        owner_id: str,
        unit_id: str,
    ) -> dict | None:
        """
        특정 기업정보를 ID로 조회한다.

        같은 사용자의 다른 공고나 이전 A의 unit_id도 반환하지 않는다.
        """

        sql = text(f"""
            SELECT
                {UNIT_COLUMNS}

            FROM company_information_units u

            WHERE CAST(u.owner_id AS TEXT) = :owner_id
              AND CAST(u.document_id AS TEXT) = :document_id
              AND CAST(u.id AS TEXT) = :unit_id

            LIMIT 1
        """)

        result = await self.session.execute(
            sql,
            {
                "owner_id": str(owner_id),
                "unit_id": str(unit_id),
                "document_id": await self._current_document_id(owner_id),
            },
        )

        row = result.mappings().first()

        return dict(row) if row else None

    async def get_status(
        self,
        owner_id: str,
    ) -> dict:
        """
        기업정보의 관련성 검증 상태를 집계한다.

        집계 항목:
        - total_units: 전체 기업정보 수
        - document_count: 문서 수
        - pending_units: pending 포함 unit 수
        - verified_units: verified 포함 unit 수
        - rejected_units: rejected 포함 unit 수

        하나의 unit에 여러 상태가 존재하면
        상태별 집계에 중복 포함될 수 있다.
        """

        where_sql = (
            "CAST(u.owner_id AS TEXT) = :owner_id"
            " AND CAST(u.document_id AS TEXT) = :document_id"
        )
        params = {
            "owner_id": str(owner_id),
            "document_id": await self._current_document_id(owner_id),
        }

        # 2. requirement_links 배열을 안전하게 정규화.
        # 각 상태가 존재하는지 EXISTS로 검사한다.
        sql = text(f"""
            WITH scoped AS (
                SELECT
                    u.document_id,
                    ({SAFE_LINKS_SQL}) AS links

                FROM company_information_units u

                WHERE {where_sql}
            )

            SELECT
                :document_id AS document_id,
                (SELECT a.status FROM company_information_documents a
                 WHERE CAST(a.id AS TEXT) = :document_id) AS document_status,
                (SELECT a.requirements FROM company_information_documents a
                 WHERE CAST(a.id AS TEXT) = :document_id) AS requirements,
                COUNT(*) AS total_units,

                COUNT(DISTINCT document_id)
                    AS document_count,

                COUNT(*) FILTER (
                    WHERE EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements(
                            scoped.links
                        ) AS link(value)

                        WHERE link.value->>'verification_status'
                            = 'pending'
                    )
                ) AS pending_units,

                COUNT(*) FILTER (
                    WHERE EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements(
                            scoped.links
                        ) AS link(value)

                        WHERE link.value->>'verification_status'
                            = 'verified'
                    )
                ) AS verified_units,

                COUNT(*) FILTER (
                    WHERE EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements(
                            scoped.links
                        ) AS link(value)

                        WHERE link.value->>'verification_status'
                            = 'rejected'
                    )
                ) AS rejected_units

            FROM scoped
        """)

        result = await self.session.execute(
            sql,
            params,
        )

        # 3. 집계 결과 반환. 요구사항별 판정은 원본 대신 요약만 넘긴다.
        status = dict(result.mappings().one())
        status["requirement_summary"] = summarize_requirements(status.pop("requirements", None))
        return status


    async def get_check_inputs(self, owner_id: str) -> dict:
        """The current A row the checks are judged from (requirements and its preparation)."""
        document_id = await self._current_document_id(owner_id)
        result = await self.session.execute(text("""
            SELECT CAST(a.id AS TEXT) AS document_id, CAST(a.preparation_id AS TEXT) AS preparation_id,
                   a.status AS document_status, a.requirements
            FROM company_information_documents a
            WHERE CAST(a.id AS TEXT) = :document_id AND CAST(a.owner_id AS TEXT) = :owner_id
        """), {"document_id": document_id, "owner_id": str(owner_id)})
        row = result.mappings().first()
        if row is None:
            raise CompanyInformationUnavailable()
        return dict(row)

    async def get_paragraph_sources(self, owner_id: str, paragraph_ids) -> dict:
        """Document name and page of the owner's own paragraphs, for citations."""
        ids = sorted({str(i) for i in paragraph_ids if i})
        if not ids:
            return {}
        result = await self.session.execute(text("""
            SELECT CAST(p.id AS TEXT) AS id, d.name AS document, p.page_number AS page
            FROM document_paragraphs p
            JOIN document_versions v ON v.id = p.version_id
            JOIN documents d ON d.id = v.document_id
            WHERE CAST(p.id AS TEXT) = ANY(CAST(:ids AS text[])) AND CAST(d.owner_id AS TEXT) = :owner_id
        """), {"ids": ids, "owner_id": str(owner_id)})
        return {row["id"]: {"document": row["document"], "page": row["page"]} for row in result.mappings()}

    async def get_preparation_id(self, owner_id: str) -> str | None:
        if str(owner_id) != str(self.context.user_id):
            raise CompanyInformationUnavailable()
        result = await self.session.execute(text("""
            SELECT CAST(id AS TEXT) AS id FROM preparations
            WHERE CAST(owner_id AS TEXT) = :owner_id AND announcement_id = :announcement_id AND status <> 'archived'
            LIMIT 1
        """), {"owner_id": str(owner_id), "announcement_id": self.context.announcement_id})
        row = result.mappings().first()
        return row["id"] if row else None

    async def get_uploaded_files(self, owner_id: str, preparation_id: str) -> list[dict]:
        """The owner's current uploads for this preparation: name and the start of its text."""
        result = await self.session.execute(text("""
            SELECT CAST(d.id AS TEXT) AS id, d.name,
                   (SELECT left(string_agg(f.content, ' ' ORDER BY f.paragraph_index), 800)
                    FROM (SELECT p.content, p.paragraph_index FROM document_paragraphs p
                          WHERE p.version_id = v.id ORDER BY p.paragraph_index LIMIT 3) f) AS preview
            FROM documents d
            JOIN document_versions v ON v.document_id = d.id AND v.is_current
            WHERE d.source_type = 'user_upload' AND d.deleted_at IS NULL
              AND CAST(d.owner_id AS TEXT) = :owner_id AND CAST(d.preparation_id AS TEXT) = :preparation_id
              AND lower(d.name) NOT LIKE '%.zip'
            ORDER BY d.name
        """), {"owner_id": str(owner_id), "preparation_id": str(preparation_id)})
        return [dict(row) for row in result.mappings()]

    async def get_notice_paragraphs(self, vector: list[float], model_name: str, dimensions: int,
                                    limit: int) -> list[dict]:
        """Attachment paragraphs of the current notice closest to a probe vector."""
        result = await self.session.execute(text("""
            SELECT CAST(p.id AS TEXT) AS id, d.name AS document, p.page_number AS page, p.content AS text,
                   e.embedding <=> CAST(:vector AS vector) AS distance
            FROM documents d
            JOIN document_versions v ON v.document_id = d.id AND v.is_current
            JOIN document_paragraphs p ON p.version_id = v.id
            JOIN document_paragraph_embeddings e ON e.paragraph_id = p.id AND e.input_hash = p.input_hash
            JOIN embedding_models m ON m.id = e.model_id
            WHERE d.source_type = 'announcement' AND d.deleted_at IS NULL
              AND d.announcement_id = :announcement_id
              AND m.model_name = :model_name AND e.dimensions = :dimensions
            ORDER BY distance
            LIMIT :limit
        """), {"vector": "[" + ",".join(map(str, vector)) + "]", "model_name": model_name,
               "dimensions": int(dimensions), "announcement_id": self.context.announcement_id, "limit": int(limit)})
        return [dict(row) for row in result.mappings()]

    async def get_neighbor_paragraphs(self, paragraph_ids, radius: int) -> list[dict]:
        """Notice paragraphs within `radius` positions of the given ones, in the same version."""
        ids = sorted({str(i) for i in paragraph_ids if i})
        if not ids:
            return []
        result = await self.session.execute(text("""
            SELECT CAST(p.id AS TEXT) AS anchor, CAST(n.id AS TEXT) AS id, d.name AS document,
                   n.page_number AS page, n.content AS text, n.paragraph_index
            FROM document_paragraphs p
            JOIN document_paragraphs n ON n.version_id = p.version_id
             AND n.paragraph_index BETWEEN p.paragraph_index - :radius AND p.paragraph_index + :radius
            JOIN document_versions v ON v.id = n.version_id AND v.is_current
            JOIN documents d ON d.id = v.document_id
            WHERE CAST(p.id AS TEXT) = ANY(CAST(:ids AS text[]))
              AND d.source_type = 'announcement' AND d.deleted_at IS NULL
              AND d.announcement_id = :announcement_id
            ORDER BY n.paragraph_index
        """), {"ids": ids, "radius": int(radius), "announcement_id": self.context.announcement_id})
        return [dict(row) for row in result.mappings()]

    async def get_missing_information(self, owner_id: str) -> dict:
        document_id = await self._current_document_id(owner_id)
        result = await self.session.execute(text("""
            SELECT CAST(a.id AS TEXT) AS document_id, a.status AS document_status,
                   a.missing_information, a.requirements,
                   a.diagnostics->'selection_validation'->'extraction_incomplete' AS extraction_incomplete
            FROM company_information_documents a
            WHERE CAST(a.id AS TEXT) = :document_id AND CAST(a.owner_id AS TEXT) = :owner_id
        """), {"document_id": document_id, "owner_id": str(owner_id)})
        row = result.mappings().first()
        if row is None:
            raise CompanyInformationUnavailable()
        return dict(row)
