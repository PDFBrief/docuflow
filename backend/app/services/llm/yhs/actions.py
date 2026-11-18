"""Next steps offered after the company-information tools (see llm/actions.py).

Every offer reads the raw tool result (before Korean labels are applied) and only
proposes calls of tools in this folder, with arguments taken from that result.
"""
from app.services.llm.actions import Action, ToolCall

EVIDENCE_PREVIEW = 3   # originals opened by one choice; the answer cites a few at most


def successful(offer):
    """A failed lookup offers nothing; its message already says what to do."""
    def checked(payload):
        return offer(payload) if isinstance(payload, dict) and payload.get("ok") is True else None
    return checked


@successful
def evidence_originals(payload):
    usable = [r for r in payload.get("results") or []
              if r.get("unit_id") and r.get("verification_status") != "rejected"][:EVIDENCE_PREVIEW]
    if not usable:
        return None
    return Action("company.evidence_originals", f"근거 원문 보기 ({len(usable)}건)", tuple(
        ToolCall("get_evidence_detail", {"unit_id": str(r["unit_id"]), "section": "content"}) for r in usable))


@successful
def missing_when_nothing_found(payload):
    if payload.get("results"):
        return None
    return Action("company.missing", "부족한 자료 확인", (ToolCall("get_missing_company_information"),))


@successful
def missing_from_status(payload):
    summary = (payload.get("status") or {}).get("requirement_summary") or {}
    count = int(summary.get("missing_evidence") or 0)
    if not count:
        return None
    return Action("company.missing", f"근거 없는 항목 보기 ({count}개)", (ToolCall("get_missing_company_information"),))


@successful
def next_missing_page(payload):
    if not payload.get("has_more") or payload.get("next_offset") is None:
        return None
    return Action("company.missing_more", "다음 항목 더 보기",
                  (ToolCall("get_missing_company_information", {"offset": int(payload["next_offset"])}),))


@successful
def evidence_continued(payload):
    if not payload.get("has_more") or payload.get("next_offset") is None:
        return None
    return Action("company.evidence_more", "이어서 보기", (ToolCall("get_evidence_detail", {
        "unit_id": str(payload["unit_id"]), "section": payload.get("section") or "content",
        "offset": int(payload["next_offset"])}),))


@successful
def evidence_sources(payload):
    if payload.get("section") != "content" or not payload.get("reference_count"):
        return None
    return Action("company.evidence_sources", "출처 문서 보기", (ToolCall("get_evidence_detail", {
        "unit_id": str(payload["unit_id"]), "section": "references"}),))


ACTIONS = {
    "search_company_information": (evidence_originals, missing_when_nothing_found),
    "get_company_information_status": (missing_from_status,),
    "get_missing_company_information": (next_missing_page,),
    "get_evidence_detail": (evidence_continued, evidence_sources),
}
