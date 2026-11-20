"""
기업정보 및 지원사업 공고 조회 Tool

담당 기능:
1. search_company_information
   - 기업정보 검색

2. get_evidence_detail
   - 기업정보 원문 및 출처 조회

3. search_announcement
   - 지원사업 공고 검색

4. get_announcement_detail
   - 지원사업 공고 상세 조회

5. get_company_information_status
   - 기업정보 검증 상태 조회

6. check_eligibility
   - 지원자격 검토용 근거 수집

초안 작성 및 수정 로직은 포함하지 않는다.
"""

import json
import logging

from typing import Protocol

from .repository import CompanyUnitRepository
from app.services.llm.contracts import ToolResult


log = logging.getLogger(__name__)


def result_size(payload):
    return len(ToolResult(status="success", data={
        key: value for key, value in payload.items() if key != "ok"
    }).model_dump_json())


class AnnouncementGateway(Protocol):
    """
    지원사업 공고 조회 인터페이스.

    기존 공고 검색 서비스를 재사용하기 위해
    실제 구현과 Tool 사이에 공통 규격을 정의한다.

    구현체는 다음 두 함수를 제공해야 한다.

    search():
        검색어에 해당하는 공고 목록 반환

    get():
        특정 공고의 상세정보 반환

    공고 접근 권한이 있는지도 구현체에서 확인한다.
    """

    async def search(
        self,
        owner_id: str,
        query: str,
        limit: int,
    ) -> list[dict]:
        ...

    async def get(
        self,
        owner_id: str,
        announcement_id: str,
    ) -> dict | None:
        ...


def as_record_list(value) -> list[dict]:
    """
    JSON 데이터를 dict 목록으로 변환한다.

    source_refs와 requirement_links는
    일반적으로 PostgreSQL JSONB 컬럼에 저장된다.

    DB 드라이버 또는 기존 코드에 따라
    list, dict, JSON 문자열로 반환될 수 있어
    이를 하나의 형태로 정규화한다.
    """

    if value is None:
        return []

    # JSON 문자열이면 Python 객체로 변환한다.
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []

    # 단일 객체는 목록으로 감싼다.
    if isinstance(value, dict):
        value = [value]

    # 목록이 아니라면 유효하지 않은 데이터다.
    if not isinstance(value, list):
        return []

    # 목록 내부에서도 dict 항목만 반환한다.
    return [
        item
        for item in value
        if isinstance(item, dict)
    ]


def get_links(row: dict) -> list[dict]:
    """
    기업정보의 공고 요구사항 연결 정보를 반환한다.

    requirement_links 내부에는
    요구사항, 관련성 판단, 검증 상태 등이 포함된다.
    """

    return as_record_list(
        row.get("requirement_links")
    )


def get_refs(row: dict) -> list[dict]:
    """
    기업정보의 원문 참조 정보를 반환한다.

    source_refs에는 원문 텍스트,
    문서명, 문단 ID, 페이지 번호 등이 포함된다.
    """

    return as_record_list(
        row.get("source_refs")
    )


def verification_status(row: dict) -> str:
    """
    기업정보의 관련성 검증 상태를 확인한다.

    상태 판단 기준:
        모든 항목 verified -> verified
        모든 항목 pending  -> pending
        모든 항목 rejected -> rejected
        상태가 서로 다름   -> mixed
        상태 정보가 없음   -> unknown

    주의:
        verified는 관련성 검토 상태이며,
        기업 실적의 실제 진위를 보장하지 않는다.
    """

    if "verification_status" in row:
        value = row["verification_status"]
        return value if value in {"verified", "pending", "rejected", "mixed", "unknown"} else "unknown"

    links = get_links(row)

    if not links:
        return "unknown"

    statuses = {
        str(
            link.get("verification_status")
            or "unknown"
        )
        for link in links
    }

    if len(statuses) > 1:
        return "mixed"

    value = next(iter(statuses))
    return value if value in {"verified", "pending", "rejected", "unknown"} else "unknown"


BUDGET_EXHAUSTED_REASON = (
    "시스템 처리 시간 한도로 아직 확인하지 못한 항목입니다. "
    "기업 자료가 부족하다는 뜻이 아니며, 기업정보를 다시 생성하면 이어서 확인합니다."
)


class InformationRetrievalTools:
    """
    공통 정보 조회 Tool 클래스.

    기업정보와 지원사업 공고 관련 기능을 제공한다.

    Args:
        company_repository:
            기업정보 DB 조회 Repository

        announcement_gateway:
            기존 공고 검색 서비스 연결 객체
    """

    def __init__(
        self,
        company_repository: CompanyUnitRepository,
        announcement_gateway: AnnouncementGateway | None = None,
    ):
        # 기업정보 DB 조회 담당.
        self.company_repository = company_repository

        # 기존 공고 검색 서비스 연결 담당.
        self.announcement_gateway = announcement_gateway

    def log_result(self, name, payload, arguments):
        if name not in {"search_company_information", "get_evidence_detail",
                        "get_company_information_status", "get_missing_company_information"}:
            return
        context = getattr(self.company_repository, "context", None)
        record = {
            "request_id": str(context.request_id) if context is not None else None,
            "tool": name, "ok": payload.get("ok"), "query": arguments.get("query"),
            "unit_id": payload.get("unit_id"), "document_id": payload.get("document_id"),
            "document_status": payload.get("document_status"),
        }
        if name == "search_company_information":
            record.update(total=payload.get("total"), results_omitted=payload.get("results_omitted"), results=[{
                "unit_id": item.get("unit_id"), "document_id": item.get("document_id"),
                "similarity": item.get("similarity"), "rrf_score": item.get("rrf_score"),
                "verification_status": item.get("verification_status"),
                "document_status": item.get("document_status"),
                "excerpt_preview": str(item.get("excerpt") or "")[:180],
            } for item in payload.get("results", [])[:20]])
        elif name == "get_evidence_detail":
            for key in ("section", "offset", "next_offset", "has_more", "total_characters", "verification_status"):
                record[key] = payload.get(key)
            record["text_preview"] = str(payload.get("text") or "")[:180]
        elif name == "get_missing_company_information":
            for key in ("counts", "total", "analysis_incomplete", "offset", "has_more", "next_offset", "record_index", "text_offset", "next_text_offset"):
                record[key] = payload.get(key)
            record["items"] = [{"record_index": item.get("record_index"),
                                "title": str(item.get("title") or "")[:100],
                                "category": item.get("category"),
                                "reason_preview": str(item.get("reason") or "")[:120]}
                               for item in payload.get("items", [])[:10]]
        else:
            record["counts"] = payload.get("status")
        log.info("company_information_result %s", json.dumps(record, ensure_ascii=False, default=str))

    async def search_company_information(
        self,
        owner_id: str,
        query: str,
        limit: int = 5,
        include_pending: bool = True,
    ) -> dict:
        """
        Tool 1. 기업정보 검색.

        사용 예:
            "우리 회사의 해외 수출 실적을 찾아줘."

        처리 과정:
        1. 기업정보 하이브리드 검색 실행
        2. 원문 참조 및 검증 상태 추출
        3. 에이전트가 사용할 형태로 가공
        4. 검색 결과 반환
        """

        # 1. Repository에서 관련 기업정보 검색.
        rows = await self.company_repository.search(
            owner_id=owner_id,
            query=query,
            limit=limit,
            include_pending=include_pending,
        )

        results = []
        for row in rows:
            status = verification_status(row)
            if not include_pending and status != "verified":
                continue
            excerpt = str(row.get("excerpt", row.get("content") or ""))[:600]
            length = row.get("content_length", len(row.get("content") or excerpt))
            results.append({
                "unit_id": row["id"], "document_id": row["document_id"],
                "document_status": row.get("document_status"),
                "review_required": row.get("document_status") == "needs_review",
                "excerpt": excerpt, "content_length": length,
                "content_truncated": len(excerpt) < length,
                "verification_status": status,
                "similarity": row.get("similarity"), "rrf_score": row.get("rrf_score"),
            })
        payload = {
            "ok": True, "query": query, "total": len(results), "results": results,
            "candidate_count": len(results), "results_omitted": False,
            "warning": "검색 미리보기이며 본문 전체가 아닙니다. 검토가 필요한 문서의 내용은 확정된 사실로 단정하지 마세요. 확인 대기 항목은 아직 검증되지 않았고, 관련 없음으로 판정된 항목은 근거로 쓰지 마세요. 검증 상태는 관련성 확인이며 조건을 충족했다는 판정이 아닙니다.",
        }
        # Measure the complete common ToolResult, including JSON escaping.
        # Keep room below AgentTool's final 20,000-character safety limit.
        while result_size(payload) > 16000 and results:
            if any(len(item["excerpt"]) > 32 for item in results):
                for item in results:
                    item["excerpt"] = item["excerpt"][:max(32, len(item["excerpt"]) // 2)]
                    item["content_truncated"] = len(item["excerpt"]) < item["content_length"]
            else:
                results.pop()
                payload["results_omitted"] = True
            payload["total"] = len(results)
        return payload

    async def get_evidence_detail(
        self, owner_id: str, unit_id: str, section: str = "content",
        offset: int = 0, limit: int = 2000,
    ) -> dict:
        """Page one exact section. JSON sections reconstruct losslessly by concatenation."""
        row = await self.company_repository.get_by_id(owner_id=owner_id, unit_id=unit_id)
        if row is None:
            return {"ok": False, "error": "unit_not_found"}
        refs, links = get_refs(row), get_links(row)
        if section == "references":
            full_text = json.dumps(refs, ensure_ascii=False, separators=(",", ":"))
            encoding = "json"
        elif section == "requirement_links":
            full_text = json.dumps(links, ensure_ascii=False, separators=(",", ":"))
            encoding = "json"
        else:
            full_text = str(row.get(section) or "")
            encoding = "text"
        if offset > len(full_text):
            return {"ok": False, "error": "invalid_arguments"}
        end = min(len(full_text), offset + limit)
        payload = {
            "ok": True, "unit_id": row["id"], "document_id": row["document_id"],
                "document_status": row.get("document_status"),
                "review_required": row.get("document_status") == "needs_review",
            "section": section, "encoding": encoding, "offset": offset,
            "text": full_text[offset:end], "total_characters": len(full_text),
            "has_more": end < len(full_text),
            "next_offset": end if end < len(full_text) else None,
            "reference_count": len(refs), "requirement_link_count": len(links),
            "verification_status": verification_status(row),
            "source_available": any(isinstance(ref.get("text"), str) and ref["text"].strip() for ref in refs),
            "real_world_verification": "not_checked_by_tool",
            "available_sections": ["content", "context", "references", "requirement_links"],
            "paging_note": "동일 section의 next_offset부터 이어서 조회하세요. encoding=json 구간은 모든 text를 연결한 뒤 JSON으로 해석하세요.",
        }
        # Even quotes/control characters and pathological metadata cannot silently
        # truncate a JSON envelope. Cursor positions refer to decoded text characters.
        while result_size(payload) > 16000:
            if end - offset <= 1:
                return {"ok": False, "error": "result_too_large"}
            end = offset + max(1, (end - offset) // 2)
            payload.update(text=full_text[offset:end], has_more=end < len(full_text),
                           next_offset=end if end < len(full_text) else None)
        return payload

    async def get_missing_company_information(
        self, owner_id: str, offset: int = 0, limit: int = 5,
        record_index: int | None = None, text_offset: int = 0, text_limit: int = 2000,
    ) -> dict:
        """Read saved findings; do not run new inference or claim an exhaustive scan."""
        row = await self.company_repository.get_missing_information(owner_id)
        def records(value):
            if isinstance(value, str):
                try: value = json.loads(value)
                except ValueError: value = [value]
            return value if isinstance(value, list) else []
        entries, seen = [], set()
        for value in records(row.get("missing_information")) + records(row.get("requirements")):
            key = json.dumps(value, ensure_ascii=False, sort_keys=True)
            if key in seen: continue
            seen.add(key)
            if isinstance(value, dict) and value.get("status") in {"supported", "not_applicable"}: continue
            entries.append(value)
        def classify(record):
            status = record.get("status")
            complete = (record.get("scan_complete") is True
                        and not record.get("continuation_pending"))
            if status == "not_found_in_uploaded_sources" and complete and not record.get("error_code"):
                return "not_found_in_uploaded_sources"
            if status == "partial" and complete and not record.get("error_code"):
                return "additional_information_needed"
            if (status in {"validation_incomplete", "budget_exhausted", "screening_unresolved", "validation_error", "partial", "invalid_requirement", "not_found_in_uploaded_sources"}
                    or record.get("error_code") or record.get("continuation_pending")):
                return "verification_incomplete"
            return "needs_confirmation"
        counts = {key: 0 for key in ("not_found_in_uploaded_sources", "additional_information_needed", "verification_incomplete", "needs_confirmation")}
        for value in entries: counts[classify(value if isinstance(value, dict) else {})] += 1
        incomplete = (row.get("extraction_incomplete") is True
                      or (row.get("extraction_incomplete") is None and row.get("document_status") != "ready")
                      or counts["verification_incomplete"] > 0 or counts["needs_confirmation"] > 0
                      or not records(row.get("requirements")))
        payload = {
            "ok": True, "document_id": row["document_id"], "document_status": row["document_status"],
            "review_required": row["document_status"] == "needs_review",
            "analysis_incomplete": incomplete, "total": len(entries), "counts": counts,
            "category_labels": {"not_found_in_uploaded_sources": "검사한 업로드 자료에서 찾지 못함",
                                "additional_information_needed": "일부 충족·추가 정보 필요",
                                "verification_incomplete": "검증 미완료",
                                "needs_confirmation": "추가 확인 필요"},
            "warning": "A에 저장된 판정 결과입니다. 검증 미완료는 자료가 없다는 뜻이 아닙니다. 찾지 못함도 당시 확인 범위의 결과이며 새로 전체 문서를 검사한 것이 아닙니다.",
        }
        if counts["verification_incomplete"]:
            # A ready-made sentence: small models copy data more reliably than they follow rules.
            payload["summary_for_user"] = (
                f"{counts['verification_incomplete']}개 항목은 시스템이 아직 검증을 끝내지 못했습니다. "
                "기업 자료가 부족하다는 뜻이 아니므로 추가 제출을 요구하지 말고, "
                "기업정보를 다시 생성하면 이어서 확인된다고 안내하세요."
            )
        if record_index is not None:
            if record_index >= len(entries): return {"ok": False, "error": "invalid_arguments"}
            full = json.dumps(entries[record_index], ensure_ascii=False, separators=(",", ":"))
            if text_offset > len(full): return {"ok": False, "error": "invalid_arguments"}
            end = min(len(full), text_offset + text_limit)
            payload.update(record_index=record_index, encoding="json", text_offset=text_offset, total_characters=len(full))
            while True:
                payload.update(text=full[text_offset:end], has_more=end < len(full), next_text_offset=end if end < len(full) else None)
                if result_size(payload) <= 16000: return payload
                if end - text_offset <= 1: return {"ok": False, "error": "result_too_large"}
                end = text_offset + max(1, (end - text_offset) // 2)
        if offset > len(entries): return {"ok": False, "error": "invalid_arguments"}
        items = []
        for index in range(offset, min(len(entries), offset + limit)):
            value = entries[index]
            record = value if isinstance(value, dict) else {"reason": str(value)}
            requirement = record.get("requirement") or {}
            if not isinstance(requirement, dict): requirement = {"title": str(requirement)}
            title = str(requirement.get("title") or record.get("title") or "확인 항목")
            reason = str(record.get("reason") or record.get("message") or "")
            if record.get("status") == "budget_exhausted":
                # The stored reason ("작업 시간 한도에 도달") reads as the company's fault.
                reason = BUDGET_EXHAUSTED_REASON
            items.append({"record_index": index, "title": title[:200], "category": classify(record),
                "saved_status": str(record.get("status") or "unknown")[:80],
                "scan_complete": record.get("scan_complete") is True,
                "reason": reason[:300], "reason_truncated": len(reason) > 300, "record_detail_available": True})
        payload.update(offset=offset, items=items)
        while True:
            next_offset = offset + len(items)
            payload.update(has_more=next_offset < len(entries), next_offset=next_offset if next_offset < len(entries) else None)
            if result_size(payload) <= 16000: return payload
            if len(items) <= 1: return {"ok": False, "error": "result_too_large"}
            items.pop()

    async def search_announcement(
        self,
        owner_id: str,
        query: str,
        limit: int = 5,
    ) -> dict:
        """
        Tool 3. 지원사업 공고 검색.

        사용 예:
            "AI 관련 정부 지원사업을 찾아줘."

        기존 공고 검색 서비스의 search()를 호출한다.
        """

        # 공고 서비스가 연결되지 않은 경우.
        if self.announcement_gateway is None:
            return {
                "ok": False,
                "error": (
                    "announcement_gateway_not_connected"
                ),
            }

        # 1. 공고 검색 서비스 호출.
        results = await self.announcement_gateway.search(
            owner_id=owner_id,
            query=query,
            limit=limit,
        )

        # 2. 공고 목록 반환.
        return {
            "ok": True,
            "query": query,
            "total": len(results),
            "results": results,
        }

    async def get_announcement_detail(
        self,
        owner_id: str,
        announcement_id: str,
    ) -> dict:
        """
        Tool 4. 지원사업 공고 상세정보 조회.

        사용 예:
            "이 공고의 지원 대상과 제출서류를 알려줘."

        공고 ID를 기준으로 상세정보를 조회한다.
        """

        if self.announcement_gateway is None:
            return {
                "ok": False,
                "error": (
                    "announcement_gateway_not_connected"
                ),
            }

        # 1. 기존 공고 조회 서비스 호출.
        announcement = (
            await self.announcement_gateway.get(
                owner_id=owner_id,
                announcement_id=announcement_id,
            )
        )

        # 2. 존재하지 않거나 접근할 수 없는 공고.
        if announcement is None:
            return {
                "ok": False,
                "error": "announcement_not_found",
            }

        # 3. 공고 상세정보 반환.
        return {
            "ok": True,
            "announcement": announcement,
        }

    async def get_company_information_status(
        self,
        owner_id: str,
    ) -> dict:
        """
        Tool 5. 기업정보 관련성 검증 상태 조회.

        사용 예:
            "현재 pending 상태의 기업정보는 몇 개야?"

        해당 기업의 정보 중
        verified, pending, rejected 개수를 집계한다.
        """

        # 1. Repository에서 상태 집계.
        status = await self.company_repository.get_status(
            owner_id=owner_id,
        )

        # 2. 결과 반환.
        return {
            "ok": True,
            "summary_for_user": status_sentence(status),
            "status": status,
            "document_status": status.get("document_status"),
            "review_required": status.get("document_status") == "needs_review",
            "note": (
                "이 결과는 회사정보 A의 준비 진행 상태입니다. "
                "'검증된 근거 수'는 저장된 근거 원문의 개수이며 공고 요구사항 수가 아닙니다. "
                "공고 요구사항이 얼마나 답해졌는지는 '공고 요구사항 판정'에만 있습니다. "
                "이 수치로 사업성·타당성·공고 적합성을 판단하거나 평가하지 마세요. "
                "특정 내용에 답하려면 회사정보 검색으로 실제 근거를 조회하세요. "
                "하나의 근거에 여러 상태가 있으면 상태별 집계에 중복 포함될 수 있습니다."
            ),
        }

    async def _notice_paragraphs(self, probes):
        """Paragraphs of the current notice's attachments closest to generic probes."""
        from . import checklists
        embed = self.company_repository.embed_query
        if embed is None:
            return None
        paragraphs = []
        for probe in probes:
            embedded = await embed(probe)
            vector = embedded.get("embedding") or embedded.get("vector")
            model = embedded.get("model") or embedded.get("model_name")
            paragraphs += await self.company_repository.get_notice_paragraphs(
                vector, model, int(embedded.get("dimensions") or len(vector)), 12)
        selected = checklists.notice_selection(paragraphs, limit=4)
        neighbors = getattr(self.company_repository, "get_neighbor_paragraphs", None)
        if neighbors is None or not selected:
            return selected
        rows = await neighbors([row["id"] for row in selected], checklists.NEIGHBORS)
        return checklists.with_neighbors(selected, rows)

    async def _eligibility_criteria(self, owner_id, inputs):
        """Conditions of the notice: from A's requirements, else from the notice text."""
        from . import checklists
        requirements = _records(inputs.get("requirements"))
        part_ids = [part.get("source_id") for record in requirements for part in (record.get("parts") or [])
                    if isinstance(part, dict)]
        sources = await self.company_repository.get_paragraph_sources(owner_id, part_ids) if part_ids else {}
        candidates = checklists.requirement_candidates(requirements, sources)
        stored = {checklists.letters(c["quote"]): c["evidence"] for c in candidates}
        criteria = []
        if candidates:
            path = _notice_cache("eligibility-a", checklists.fingerprint([c["quote"] for c in candidates], _model()))
            criteria = _load(path)
            if criteria is None:
                # Shared by every A with the same requirement list: it depends on the notice only.
                criteria = await checklists.classify_requirements(candidates)
                _save(path, criteria)
        if not criteria:
            selected = await self._notice_paragraphs(checklists.ELIGIBILITY_PROBES)
            if selected:
                path = _notice_cache("eligibility", checklists.fingerprint([r["text"] for r in selected], _model()))
                criteria = _load(path)
                if criteria is None:
                    criteria = await checklists.extract_eligibility_criteria(selected)
                    _save(path, criteria)
        return criteria or [], stored

    async def get_eligibility_table(self, owner_id: str, focus: str | None = None) -> dict:
        """Tool 7. 지원 자격 판정표: 공고의 자격 조건마다 충족 / 미충족 / 확인 필요."""
        from . import checklists
        inputs = await self.company_repository.get_check_inputs(owner_id)
        criteria, stored = await self._eligibility_criteria(owner_id, inputs)
        evidence = []
        for criterion in criteria:
            # Only what company A found and verified for these requirements: a search by the
            # condition's words returned unrelated passages that the model then "judged".
            found, seen = [], set()
            for quote in criterion.get("quotes") or [criterion["criterion"]]:
                for item in stored.get(checklists.letters(quote)) or []:
                    if item["text"] not in seen:
                        seen.add(item["text"])
                        found.append(item)
            evidence.append(found[:checklists.EVIDENCE_PER_ITEM])
        items = checklists.eligibility_items(criteria, evidence)
        payload = {"ok": True, "document_id": inputs["document_id"], "document_status": inputs["document_status"],
                   "review_required": inputs["document_status"] == "needs_review"}
        rows = []
        if items:
            path = _check_cache(owner_id, inputs, "eligibility", checklists.fingerprint(items, _model()))
            rows = _load(path)
            if rows is None:
                rows = await checklists.judge_eligibility(items)
                _save(path, rows)
        summary = checklists.eligibility_summary(rows)
        payload.update(items=rows, eligibility_summary=summary,
                       summary_for_user=checklists.eligibility_sentence(summary, rows),
                       answer_for_user=checklists.eligibility_answer(rows, summary, focus),
                       note="공고에서 뽑은 자격 조건을 회사 자료와 비교한 결과입니다. 최종 자격은 운영기관 확인이 필요합니다.")
        return _fit(payload)

    async def search_notice(self, owner_id: str, query: str) -> dict:
        """Tool 9. 공고 원문 검색: 현재 공고 첨부에서 질문과 가까운 단락과 그 앞뒤 단락."""
        rows = await self._notice_paragraphs([query])
        if rows is None:
            return {"ok": False, "error": "announcement_gateway_not_connected"}
        results = [{"document": row.get("document"), "page": row.get("page"), "text": row["text"]} for row in rows]
        payload = {"ok": True, "query": query, "total": len(results), "results": results,
                   "note": ("현재 공고 첨부의 원문 단락입니다. 이 원문에 있는 내용만 쓰고 문서명과 쪽을 밝히세요. "
                            "질문과 관련된 내용이 없으면 공고 첨부에서 찾지 못했다고 답하세요.")}
        if not results:
            payload["summary_for_user"] = "공고 첨부에서 관련 내용을 찾지 못했습니다."
        while result_size(payload) > 16000 and results:
            results.pop()
            payload["total"] = len(results)
        return payload

    async def get_submission_checklist(self, owner_id: str, focus: str | None = None) -> dict:
        """Tool 8. 제출서류 체크리스트: 공고가 요구한 서류마다 업로드됨 / 확인 필요 / 없음."""
        from . import checklists
        selected = await self._notice_paragraphs(checklists.SUBMISSION_PROBES)
        if selected is None:
            return {"ok": False, "error": "announcement_gateway_not_connected"}
        notice_path = _notice_cache("submission", checklists.fingerprint([r["text"] for r in selected], _model()))
        documents = _load(notice_path)
        if documents is None:
            # Shared by every user of this notice: it depends on the notice text only.
            documents = await checklists.extract_submission_documents(selected)
            _save(notice_path, documents)
        preparation_id = await self.company_repository.get_preparation_id(owner_id)
        files = await self.company_repository.get_uploaded_files(owner_id, preparation_id) if preparation_id else []
        path = (_storage() / "company-information" / str(owner_id) / str(preparation_id) /
                f"submission-{checklists.fingerprint(documents, files, _model())}.json") if preparation_id else None
        rows = _load(path) if path else None
        if rows is None:
            rows = await checklists.match_uploads(documents, files)
            if path:
                _save(path, rows)
        summary = checklists.submission_summary(rows)
        payload = {"ok": True, "items": rows, "submission_summary": summary, "uploaded_files": len(files),
                   "summary_for_user": checklists.submission_sentence(summary, rows),
                   "answer_for_user": checklists.submission_answer(rows, summary, focus),
                   "note": "공고 첨부에서 찾은 제출서류 기준입니다. 서식·발급 서류는 공고 원문의 최신 안내를 함께 확인하세요."}
        return _fit(payload)

    async def check_eligibility(
        self,
        owner_id: str,
        announcement_id: str,
        company_query: str | None = None,
    ) -> dict:
        """
        Tool 6. 지원사업 지원자격 검토 자료 수집.

        사용 예:
            "우리 회사가 이 공고에 지원할 수 있어?"

        처리 과정:
        1. 공고 상세정보 조회
        2. 지원자격 내용 추출
        3. 관련 기업정보 검색
        4. 지원자격 검토용 데이터 반환

        주의:
            현재는 근거 수집까지만 수행한다.
            실제 지원 가능 여부를 자동 확정하지 않는다.
        """

        # 1. 공고 상세정보 조회.
        announcement_result = (
            await self.get_announcement_detail(
                owner_id=owner_id,
                announcement_id=announcement_id,
            )
        )

        # 공고를 찾지 못한 경우 오류 반환.
        if not announcement_result["ok"]:
            return announcement_result

        announcement = announcement_result[
            "announcement"
        ]

        # 2. 공고 지원자격 추출.
        #
        # 공고 Gateway에서는 eligibility 필드를
        # 공통 형식으로 제공하는 것이 권장된다.
        eligibility = (
            announcement.get("eligibility")
            or announcement.get("qualifications")
            or announcement.get("requirements")
            or ""
        )

        # 지원자격이 list/dict인 경우에도
        # 검색에 사용할 수 있도록 문자열로 변환한다.
        if isinstance(eligibility, str):
            eligibility_text = eligibility
        else:
            eligibility_text = json.dumps(
                eligibility,
                ensure_ascii=False,
                default=str,
            )

        # 3. 검색어 결정.
        #
        # 사용자가 특정 확인 조건을 전달했다면
        # 그 값을 우선 사용한다.
        #
        # 그렇지 않으면 공고 지원자격을 활용한다.
        search_query = (
            company_query
            or eligibility_text[:300]
            or "기업 업종 규모 실적"
        )

        # 4. 관련 기업정보 검색.
        #
        # pending 데이터도 참고 자료로 활용할 수 있게
        # include_pending=True로 설정한다.
        company_result = (
            await self.search_company_information(
                owner_id=owner_id,
                query=search_query,
                limit=10,
                include_pending=True,
            )
        )

        # 5. 공고 조건과 기업정보를 함께 반환.
        #
        # 실제 지원 가능 여부는 판단하지 않으므로
        # decision은 needs_review로 표시한다.
        return {
            "ok": True,
            "announcement_id": announcement_id,
            "eligibility_text": eligibility_text,
            "company_evidence": company_result["results"],
            "decision": "needs_review",
            "reason": (
                "공고 지원자격과 관련 기업정보를 "
                "조회했습니다. 조건별 충족 여부와 "
                "근거의 검증 상태를 추가로 확인해야 합니다."
            ),
        }


DOCUMENT_STATUS_WORDS = {
    "ready": "준비가 끝났습니다", "needs_review": "이번 준비가 끝났지만 확인하지 못한 항목이 남아 있습니다",
    "queued": "준비를 기다리는 중입니다", "running": "준비 중입니다", "failed": "준비 중 오류로 멈췄습니다",
}


def status_sentence(status):
    """What the user can know and do; stored-evidence counts are bookkeeping, not an answer."""
    text = f"회사정보는 {DOCUMENT_STATUS_WORDS.get(status.get('document_status'), '상태를 확인하지 못했습니다')}."
    summary = status.get("requirement_summary") or {}
    total = summary.get("total") or 0
    if total:
        unchecked = summary.get("unchecked") or 0
        text += f" 공고 요구사항 {total}개 중 {total - unchecked}개를 확인했습니다."
        if unchecked:
            text += (f" {unchecked}개는 시스템이 아직 확인하지 못했으며, 자료가 없다는 뜻은 아닙니다."
                     " 회사정보 준비를 다시 실행하면 이어서 확인합니다.")
    return text


def _records(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [record for record in value or [] if isinstance(record, dict)]


def _model():
    import os
    return os.getenv("COMPANY_INFORMATION_MODEL") or os.getenv("LLM_MODEL_NAME", "qwen3:1.7b")


def _storage():
    from app.services.notice_store import storage_root
    return storage_root()


def _check_cache(owner_id, inputs, kind, key):
    # Next to the A that was judged: a new A (new uploads) never reuses an old verdict.
    return (_storage() / "company-information" / str(owner_id) / str(inputs["preparation_id"]) /
            str(inputs["document_id"]) / f"{kind}-{key}.json")


def _notice_cache(kind, key):
    return _storage() / "company-information" / "_notice" / kind / f"{key}.json"


def _load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else None
    except (OSError, ValueError):
        return None


def _save(path, value):
    from app.services.company_information.builder import save
    save(path, value)


def _fit(payload):
    """Keep the result under the agent limit: shorten quotes first, then drop rows."""
    rows = payload.get("items") or []
    while result_size(payload) > 16000 and rows:
        long = [row for row in rows if len(str(row.get("quote") or row.get("criterion") or "")) > 80
                or any(len(e.get("text", "")) > 80 for e in row.get("evidence", []))]
        if long:
            for row in long:
                for key in ("quote", "criterion"):
                    if isinstance(row.get(key), str):
                        row[key] = row[key][:max(80, len(row[key]) // 2)]
                for evidence in row.get("evidence", []):
                    evidence["text"] = evidence["text"][:max(80, len(evidence["text"]) // 2)]
        else:
            rows.pop()
            payload["items_omitted"] = True
    return payload
