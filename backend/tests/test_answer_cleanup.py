"""The user never sees tool names, status codes or a sentence cut by the output limit."""
from app.services.llm.answer_cleanup import EMPTY_ANSWER, TRUNCATION_NOTICE, clean_answer
from app.services.llm.yhs.presentation import for_model


def test_internal_vocabulary_is_removed_and_user_text_is_kept():
    answer = (
        "전체 기업 정보 중 2개가 검증 완료(verified)되었으며, 검토가 필요한 항목(need_review)이 존재합니다.\n"
        "- 품목명: 동결건조버섯죽 (HS 코드: 190490, 검토 중)\n"
        "- 수출 경험: 없음 (X)\n"
        "이 결과는 보완할 사항을 보여줍니다. 자세한 내용은 `get_evidence_detail` 도구를 통해 각 항목의 원문과"
    )
    cleaned = clean_answer(answer, ["get_evidence_detail"], truncated=True)
    assert "verified" not in cleaned and "need_review" not in cleaned
    assert "get_evidence_detail" not in cleaned and "원문과" not in cleaned
    assert "검증 완료되었으며, 검토가 필요한 항목이 존재합니다." in cleaned
    assert "(HS 코드: 190490, 검토 중)" in cleaned and "(X)" in cleaned
    assert cleaned.endswith("보여줍니다.\n\n" + TRUNCATION_NOTICE)


def test_ordinary_answers_are_unchanged():
    for answer in ("안녕하세요. 무엇을 도와드릴까요?", "매출은 3.5억 원입니다 (2024년 기준).",
                   "1. 사업자등록증\n2. 수출실적증명서"):
        assert clean_answer(answer, ["get_evidence_detail"]) == answer


def test_codes_fields_and_ids_do_not_reach_the_user():
    assert clean_answer("현재 pending 상태가 3건, needs_review 문서입니다.") == "현재 확인 대기 상태가 3건, 검토 필요 문서입니다."
    assert clean_answer("- 항목 A\n- unit_id는 3f2a입니다.\n- 항목 B") == "- 항목 A\n- 항목 B"
    assert clean_answer("근거 (unit_id: 0b9c2f6e-1111-2222-3333-444455556666) 참고.") == "근거 참고."
    assert clean_answer("search_company_information 도구를 사용하세요.") == EMPTY_ANSWER


def test_cut_answer_ends_on_a_finished_sentence():
    assert clean_answer("1. 첫째 항목입니다.\n2. 둘째 항목은 아직", truncated=True) == "1. 첫째 항목입니다.\n\n" + TRUNCATION_NOTICE
    assert clean_answer("요약:\n- 가\n- 나\n\n## 추가 조치\n다음과 같", truncated=True) == "요약:\n- 가\n- 나\n\n" + TRUNCATION_NOTICE
    assert clean_answer("잘린 답변", truncated=True) == "잘린 답변\n\n" + TRUNCATION_NOTICE


def test_tool_results_show_labels_to_the_model():
    data = for_model({
        "status": {"document_status": "needs_review", "total_units": 5, "pending_units": 3},
        "counts": {"verification_incomplete": 2}, "category_labels": {"verification_incomplete": "검증 미완료"},
        "items": [{"category": "verification_incomplete", "saved_status": "budget_exhausted", "reason": "pending"}],
        "results": [{"verification_status": "pending", "unit_id": "u"}], "document_status": "new_code",
    })
    assert data["status"] == {"document_status": "검토 필요"}
    assert data["counts"] == {"검증 미완료": 2} and "category_labels" not in data
    # Free text and identifiers are untouched; unknown codes pass through.
    assert data["items"] == [{"category": "검증 미완료", "saved_status": "시간 한도로 미확인", "reason": "pending"}]
    assert data["results"] == [{"verification_status": "확인 대기", "unit_id": "u"}]
    assert data["document_status"] == "new_code"


def test_closing_offer_is_dropped_but_requests_and_greetings_are_kept():
    assert clean_answer("자격 조건 5개 중 충족 2개입니다.\n\n필요하면 알려 주세요.") == "자격 조건 5개 중 충족 2개입니다."
    assert clean_answer("업로드됨 3개입니다. 추가로 확인을 원하시면 말씀해 주세요.") == "업로드됨 3개입니다."
    assert clean_answer("- 신청서\n- 사업자등록증\n궁금한 점이 있으시면 언제든지 문의해 주세요!") == "- 신청서\n- 사업자등록증"
    assert clean_answer("없음 2개입니다. 더 도와드릴까요?") == "없음 2개입니다."
    assert clean_answer("판단할 수 없습니다.\n이 정보가 있다면, 자격 여부를 다시 검토할 수 있습니다.") == "판단할 수 없습니다."
    assert clean_answer("미검증 후보는 없습니다.\n추가로 확인이 필요하다면, 다른 조건으로 검색할 수 있습니다.") == "미검증 후보는 없습니다."
    assert clean_answer("없음 8개입니다.\n\n필요하면 각 서류의 준비 방법이나 양식을 안내해 드릴 수 있습니다.") == "없음 8개입니다."
    # A request for a specific fact, a greeting and an answer that is only an offer stay.
    for answer in ("확인하려면 매출액을 알고 계시면 알려 주세요.", "안녕하세요. 무엇을 도와드릴까요?",
                   "필요하면 알려 주세요.", "근거 3개입니다. 사업자등록번호를 알려 주세요.",
                   "서류 3개입니다. 업로드하면 다시 확인해 드릴 수 있습니다."):
        assert clean_answer(answer) == answer
    # The truncation notice is added after the offer is dropped.
    assert clean_answer("첫째입니다.\n필요하시면 말씀해 주세요.", truncated=True) == "첫째입니다.\n\n" + TRUNCATION_NOTICE


def test_advice_to_use_a_tool_is_dropped():
    answer = "업로드됨 3개입니다. 제출서류 확인 목록 툴을 활용하시면 됩니다."
    assert clean_answer(answer) == "업로드됨 3개입니다."
    assert clean_answer("자격 판정 도구를 사용해 보세요.\n충족 2개입니다.") == "충족 2개입니다."


def test_search_status_is_shown_as_relevance_not_as_a_met_condition():
    shown = for_model({"results": [{"verification_status": "verified"}]})
    assert shown["results"][0]["verification_status"] == "공고 요구사항 관련 근거로 확인됨"
