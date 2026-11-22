"""Model-facing wording for information tool results.

The chat model repeats whatever codes it is shown, so internal status codes and count
keys are replaced with Korean labels at the agent boundary (information_result).
Tools, logs and stored data keep the original codes.
"""

CATEGORY_LABELS = {
    "not_found_in_uploaded_sources": "검사한 업로드 자료에서 찾지 못함",
    "additional_information_needed": "일부 충족·추가 정보 필요",
    "verification_incomplete": "검증 미완료",
    "needs_confirmation": "추가 확인 필요",
}
VALUE_LABELS = {
    "verification_status": {
        "verified": "공고 요구사항 관련 근거로 확인됨", "pending": "확인 대기", "rejected": "관련 없음으로 판정",
        "mixed": "항목마다 다름", "unknown": "상태 정보 없음",
    },
    "document_status": {
        "ready": "준비 완료", "needs_review": "검토 필요", "queued": "생성 대기 중",
        "running": "생성 중", "failed": "생성 실패", "superseded": "이전 버전",
    },
    "category": CATEGORY_LABELS,
    "saved_status": {
        "supported": "확인됨", "partial": "일부 확인", "missing_evidence": "근거 없음",
        "budget_exhausted": "시간 한도로 미확인", "validation_error": "확인 중 오류",
        "validation_incomplete": "검증 미완료", "screening_unresolved": "판정 보류",
        "not_found_in_uploaded_sources": "업로드 자료에서 찾지 못함",
        "not_found_in_selected_sources": "확인한 자료에서 찾지 못함",
        "invalid_requirement": "확인 대상 아님", "not_applicable": "해당 없음",
        "unknown": "상태 정보 없음",
    },
    "decision": {"needs_review": "추가 검토 필요"},
    "verdict": {"met": "충족", "not_met": "미충족", "unknown": "확인 필요"},
    "condition_type": {"required": "갖춰야 하는 조건", "exclusion": "해당하면 지원할 수 없는 조건",
                       "unknown": "판정 없음"},
    "submission_status": {"uploaded": "업로드됨", "check": "확인 필요", "missing": "없음"},
    "necessity": {"required": "필수", "optional": "선택", "conditional": "해당 기업만",
                  "unknown": "공고에 명시 없음"},
    "real_world_verification": {"not_checked_by_tool": "사실 여부는 확인하지 않음"},
}
# Stored evidence units are not notice requirements; the labels keep the two apart.
COUNT_LABELS = {
    "total_units": "저장된 근거 정보 수", "document_count": "문서 수",
    "pending_units": "검증 대기 근거 수", "verified_units": "검증된 근거 수",
    "rejected_units": "관련 없음으로 제외된 근거 수",
    "requirement_summary": "공고 요구사항 판정",
}
INTERNAL_COUNTS = {"total_units", "document_count", "pending_units", "verified_units", "rejected_units"}
CHECK_SUMMARY_LABELS = {
    "eligibility_summary": {"total": "자격 항목 수", "met": "충족", "not_met": "미충족", "unknown": "확인 필요"},
    "submission_summary": {"total": "제출서류 수", "uploaded": "업로드됨", "check": "확인 필요", "missing": "없음"},
}
REQUIREMENT_SUMMARY_LABELS = {
    "total": "공고 요구사항 수", "supported": "근거 있음", "partial": "일부 근거",
    "missing_evidence": "근거 없음", "unchecked": "아직 확인하지 못함",
    "excluded": "회사자료로 확인할 항목 아님", "checklist": "그중 공고문에서 확인할 제출서류·제외 조건",
    "missing_titles": "근거 없는 요구사항 예시", "unchecked_titles": "확인하지 못한 요구사항 예시",
}


# Rows of the checklists name two different places; Korean keys keep them apart.
ROW_KEY_LABELS = {
    "notice_document": "공고 안내 문서", "notice_page": "공고 안내 쪽", "quote": "공고 원문",
    "files": "올린 파일 중 해당 후보", "criterion": "공고 조건 원문", "evidence": "회사 자료 근거",
}


def for_model(value, key=None):
    """Copy a tool result with internal codes replaced by labels. Unknown codes pass through."""
    if isinstance(value, dict):
        if key == "counts":
            return {CATEGORY_LABELS.get(name, name): item for name, item in value.items()}
        result = {name: for_model(item, name) for name, item in value.items() if name != "category_labels"}
        if "submission_status" in value or "verdict" in value:
            result = {ROW_KEY_LABELS.get(name, name): item for name, item in result.items()}
        if key in CHECK_SUMMARY_LABELS:
            return {CHECK_SUMMARY_LABELS[key].get(name, name): item for name, item in result.items()}
        if key == "requirement_summary":
            return {REQUIREMENT_SUMMARY_LABELS.get(name, name): item for name, item in result.items()}
        if key == "status":
            # Stored-evidence counts are bookkeeping: the model repeats every number it sees.
            result = {COUNT_LABELS.get(name, name): item for name, item in result.items() if name not in INTERNAL_COUNTS}
        return result
    if isinstance(value, list):
        return [for_model(item) for item in value]
    if isinstance(value, str) and key in VALUE_LABELS:
        return VALUE_LABELS[key].get(value, value)
    return value
