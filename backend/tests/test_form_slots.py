from app.services.llm.ljh.form_slots import classify_cell, compact_label, fill_inline, find_slots, inline_blank_labels


def cell(row, column, text="", row_span=1, column_span=1):
    return {"row": row, "column": column, "row_span": row_span,
            "column_span": column_span, "text": text}


def labels(slots):
    return [slot["label"] for slot in slots]


def test_classify_cell_roles():
    assert classify_cell("") == "blank"
    assert classify_cell("010-") == "placeholder"
    assert classify_cell("ㅇ\n") == "placeholder"
    assert classify_cell("ㅇ단기목표(1년내)\n\nㅇ중기목표(2~3년)") == "placeholder"
    assert classify_cell("사업장 사진 (표 안에 사진 삽입)\n\n\n\n") == "placeholder"
    assert classify_cell("신청 (    )건") == "inline"
    assert classify_cell("□중소기업 □중견기업") == "choice"
    assert classify_cell(" □수출초보(수출 5만달러~10만달러 미만)") == "option"
    assert classify_cell("대표자") == "label"
    assert classify_cell("본 신청서의 내용이 사실과 다를 경우 선정을 취소할 수 있습니다.") == "note"


def test_compact_label_joins_spaced_letters_only():
    assert compact_label("매 출 액") == "매출액"
    assert compact_label("사 용 서비스 ①") == "사용 서비스 ①"
    assert compact_label("주요 수요처") == "주요 수요처"


def test_row_group_header_reaches_slots_past_other_slots():
    # 주소(2행 병합) | (본점) | 빈칸 | (공장) | 빈칸
    #               | (영문) | 빈칸 | (영문) | 빈칸
    cells = [
        cell(0, 0, "주소", row_span=2), cell(0, 1, "(본점)"), cell(0, 2), cell(0, 3, "(공장)"), cell(0, 4),
        cell(1, 1, "(영문)"), cell(1, 2), cell(1, 3, "(영문)"), cell(1, 4),
    ]
    assert labels(find_slots(cells, "󰏅 신청기업 현황")) == [
        "신청기업 현황 > 주소 > (본점)",
        "신청기업 현황 > 주소 > (공장)",
        "신청기업 현황 > 주소 > (영문)",
        "신청기업 현황 > 주소 > (영문) 2",
    ]


def test_neighbouring_header_of_same_height_is_not_a_group():
    # 대표자(2행) | 빈칸 | 담당자(2행) | (성명) | 빈칸
    #             | 010- |             | 010-
    cells = [
        cell(0, 0, "대표자", row_span=2), cell(0, 1), cell(0, 2, "담당자", row_span=2),
        cell(0, 3, "(성명)"), cell(0, 4),
        cell(1, 1, "010-"), cell(1, 3, "010-", column_span=2),
    ]
    assert labels(find_slots(cells)) == [
        "대표자", "담당자 > (성명)", "대표자 > 전화번호", "담당자 > 전화번호",
    ]


def test_option_cells_under_one_label_become_one_choice():
    cells = [
        cell(0, 0, "수출여부", row_span=2),
        cell(0, 1, " □수출초보"), cell(0, 2, " □수출성장"),
        cell(1, 1, " □수출강소"), cell(1, 2, " □수출선도"), cell(1, 3),
    ]
    slots = find_slots(cells)
    assert [(s["kind"], s["label"], s["options"]) for s in slots] == [
        ("choice", "수출여부", ["수출초보", "수출성장", "수출강소", "수출선도"]),
    ]
    assert slots[0]["cells"] == [[0, 1], [0, 2], [1, 1], [1, 2]]


def test_column_header_slots_keep_their_column_and_not_the_row_label():
    # 수출품목(4행) | 품목 상태 | □개발중 | □양산 | 주요 고객
    #               | 기능 및 용도(2행) | ㅇ(2행)   | 국내 매출 % 칸
    #               |                   |           | 해외 매출 % 칸
    cells = [
        cell(0, 0, "수출품목 ➀", row_span=4), cell(0, 1, "품목 상태"), cell(0, 2, " □개발중"),
        cell(0, 3, " □양산단계"), cell(0, 4, "주요 고객"),
        cell(1, 1, "기능 및\n용도", row_span=2), cell(1, 2, "ㅇ\n", row_span=2, column_span=2),
        cell(1, 4, "ㅇ국내 매출      % \n (주요고객 :        )"),
        cell(2, 4, "ㅇ해외 매출      % \n (주요고객 :        )"),
    ]
    assert labels(find_slots(cells)) == [
        "수출품목 ➀ > 품목 상태",
        "수출품목 ➀ > 기능 및 용도",
        "수출품목 ➀ > 주요 고객 > 국내 매출 (%)",
        "수출품목 ➀ > 주요 고객 > 국내 매출 > 주요고객",
        "수출품목 ➀ > 주요 고객 > 해외 매출 (%)",
        "수출품목 ➀ > 주요 고객 > 해외 매출 > 주요고객",
    ]


def test_unit_cells_do_not_name_the_next_slot():
    cells = [cell(0, 0, "매출액"), cell(0, 1), cell(0, 2, "원"), cell(0, 3, "고용인원"), cell(0, 4)]
    assert labels(find_slots(cells)) == ["매출액", "고용인원"]


def test_inline_cell_gets_one_slot_per_blank():
    from app.services.llm.ljh.form_slots import fill_inline, inline_blank_labels

    text = "ㅇ국내 매출      % (주요고객 :        )"
    assert inline_blank_labels(text) == ["국내 매출 (%)", "주요고객"]
    assert inline_blank_labels("신청 (    )건") == ["신청 (건)"]
    assert fill_inline(text, {0: "79", 1: "독일 유통사"}) == "ㅇ국내 매출 79 % (주요고객 : 독일 유통사 )"
    assert fill_inline(text, {1: "독일 유통사"}) == "ㅇ국내 매출      % (주요고객 : 독일 유통사 )"


def test_choice_answers_are_matched_to_options_and_marked():
    from app.services.llm.ljh.form_slots import chosen_options, mark_options

    options = ["수출초보(수출 5만달러~10만달러 미만)", "중국", "러시아·CIS"]
    assert chosen_options("수출초보", options) == ["수출초보(수출 5만달러~10만달러 미만)"]
    assert chosen_options("중국, 러시아·CIS", options) == ["중국", "러시아·CIS"]
    assert chosen_options("미국", options) is None
    assert mark_options("□ 중 국 □ 일 본", ["중국"]) == ("■ 중 국 □ 일 본", 1)
    options = ["체험형 (공예, 가공, 만들기 등)", "교육(원데이 클래스 등)"]
    assert chosen_options(options[0], options) == [options[0]]
    assert chosen_options(f"{options[0]}, 교육", options) == options
    assert chosen_options(f"{options[0]}, 없는선택지", options) is None


def test_filled_squares_are_bullets_not_checkboxes():
    assert classify_cell("■ 개인정보 처리에 관한 자세한 사항은 홈페이지를 참고") != "choice"
    assert classify_cell("▣ 신청방법 : 해당 항목에 표기") != "option"
    # 상자 앞에 긴 안내문이 있는 칸은 선택 칸이 아닙니다.
    assert classify_cell("기술분야는 아래 중에서 해당하는 것을 모두 고르세요 □ 기계 □ 전기") != "choice"
    assert classify_cell("※ 물품구매내역서 필수이며 구매내역과 활용방안을 포함합니다.\n① 영수증과 활용 결과를 보관합니다.") == "note"
    assert classify_cell("*선정결과 전송 예정") == "placeholder"


def test_empty_boxes_take_their_name_from_the_neighbouring_label():
    # 이름이 왼쪽: "선택정보 | 동의함 | □ | 동의하지 않음 | □"
    cells = [cell(0, 0, "선택정보"), cell(0, 1, "동의함"), cell(0, 2, "□"),
             cell(0, 3, "동의하지 않음"), cell(0, 4, "□")]
    slots = find_slots(cells)
    assert [(s["label"], s["options"], s["cell_options"]) for s in slots] == [
        ("선택정보", ["동의함", "동의하지 않음"], ["동의함", "동의하지 않음"]),
    ]
    # 이름이 오른쪽이고 머리글이 없는 줄은 선택지로 이름을 붙입니다.
    cells = [cell(0, 0, "□"), cell(0, 1, "동의"), cell(0, 2, "□"), cell(0, 3, "비동의")]
    assert labels(find_slots(cells)) == ["동의 / 비동의"]


def test_full_width_blank_row_is_not_named_after_a_narrow_header_above():
    cells = [cell(0, 0, "이메일"), cell(0, 1), cell(1, 0, column_span=2)]
    assert labels(find_slots(cells)) == ["이메일"]


def test_form_number_heading_spacer_is_not_an_input_slot():
    for form_number in ("서식1", "서식 2", "서식3"):
        cells = [cell(0, 0, form_number), cell(0, 1), cell(0, 2, "참가 신청서")]
        assert find_slots(cells) == []
    assert labels(find_slots([cell(0, 0, "기업명"), cell(0, 1), cell(0, 2, "대표자")])) == ["기업명"]


def test_cell_holding_a_nested_table_is_not_a_slot_and_names_the_nested_table():
    from app.services.llm.ljh.form_slots import cell_context

    cells = [cell(0, 0, "기업 정보", row_span=2), cell(0, 1, "담당자"), cell(0, 2),
             cell(1, 1, "주소"), cell(1, 2)]
    assert labels(find_slots(cells, skip={(0, 2)})) == ["기업 정보 > 주소"]
    assert cell_context(cells, 0, 2, "□ 신청기업") == ["신청기업", "기업 정보", "담당자"]


def test_guidance_paragraphs_above_a_table_are_not_used_as_its_title():
    from app.services.llm.ljh.form_slots import pick_title

    assert pick_title(["Ⅰ. 신청서", "○ 모집공고문 필독사항 및 5.유의사항 내용 확인 필수 ※ 제출시 해당 페이지 삭제"]) == "Ⅰ. 신청서"
    assert pick_title(["1-1. 개발기술/제품 개요", "※ 요약서는 2쪽 이내로 작성"]) == "1-1. 개발기술/제품 개요"
    assert pick_title(["추가 증빙 서류를 별도로 요청할 수 있음"]) is None
    assert pick_title(["□ 신청기업 현황"]) == "신청기업 현황"


def test_hint_text_in_input_cells_and_stacked_headers():
    # 창원 과제계획서 표지에서 가져온 모양
    cells = [
        cell(0, 0, "과제책임자", row_span=3), cell(0, 1, "성    명"), cell(0, 2), cell(0, 3, "생년월일"), cell(0, 4),
        cell(1, 1, "직    위"), cell(1, 2), cell(1, 3, "휴대전화"), cell(1, 4, "과제책임자 명의 번호(법인 X)"),
        cell(2, 1, "E-mail"), cell(2, 2, "과제책임자 직통"), cell(2, 3, "전    화"), cell(2, 4),
        cell(3, 0, "사업비", row_span=3), cell(3, 1, "총사업비(가)"), cell(3, 2, "민간 부담금액", column_span=2),
        cell(4, 1, "(나)+(다)"), cell(4, 2, "총액(다)"), cell(4, 3, "현금(라)"),
        cell(5, 1, "0"), cell(5, 2, "시작품: (라)100%"), cell(5, 3),
    ]
    assert labels(find_slots(cells)) == [
        "과제책임자 > 성명", "과제책임자 > 생년월일",
        "과제책임자 > 직위", "과제책임자 > 휴대전화",
        "과제책임자 > E-mail", "과제책임자 > 전화",
        "사업비 > 총사업비(가) > (나)+(다)", "사업비 > 민간 부담금액 > 총액(다)",
        "사업비 > 민간 부담금액 > 현금(라)",
    ]


# 구미 청년 인턴십 신청서(2026-11-26): "[ | (빈 칸) | ]" 세 칸짜리 선택 칸과 칸으로 나뉜 날짜·시간
COMPANY_STATUS = [
    cell(0, 0, "기업현황", row_span=4), cell(0, 1, "구분", column_span=4), cell(0, 5, "상장여부", column_span=4),
    cell(0, 9, "사업의 종류(업태)"),
    cell(1, 1, " 대기업"), cell(1, 2, "["), cell(1, 3), cell(1, 4, "]"),
    cell(1, 5, " 코스피"), cell(1, 6, "["), cell(1, 7), cell(1, 8, "]"), cell(1, 9),
    cell(2, 1, " 중소기업"), cell(2, 2, "["), cell(2, 3), cell(2, 4, "]"),
    cell(2, 5, " 비상장"), cell(2, 6, "["), cell(2, 7), cell(2, 8, "]"), cell(2, 9),
    cell(3, 1, " 기관"), cell(3, 2, "["), cell(3, 3), cell(3, 4, "]"),
    cell(3, 5), cell(3, 6), cell(3, 7), cell(3, 8), cell(3, 9),
]


def test_bracket_cells_become_choices_and_header_labels_stay():
    slots = find_slots(COMPANY_STATUS)
    assert [(s["label"], s["kind"], s["options"], s["cells"]) for s in slots] == [
        ("기업현황 > 구분", "choice", ["대기업", "중소기업", "기관"], [[1, 3], [2, 3], [3, 3]]),
        ("기업현황 > 상장여부", "choice", ["코스피", "비상장"], [[1, 7], [2, 7]]),
        ("기업현황 > 사업의 종류(업태)", "blank", [], [[1, 9]]),
        ("기업현황 > 사업의 종류(업태) 2", "blank", [], [[2, 9]]),
        ("기업현황 > 사업의 종류(업태) 3", "blank", [], [[3, 9]]),
    ]


def test_checked_bracket_is_kept_and_value_bracket_takes_unit():
    insurance = [
        cell(0, 0, "사대보험(필수)"), cell(0, 1, " 산재보험"), cell(0, 2, "["), cell(0, 3, "○"), cell(0, 4, "]"),
        cell(1, 0, "근무시간"), cell(1, 1, "▪ 1일 기준 :[ "), cell(1, 2), cell(1, 3, "]시간 ", column_span=2),
    ]
    slots = find_slots(insurance)
    assert [(s["label"], s["kind"], s["unit"]) for s in slots] == [("근무시간 > 1일 기준 (시간)", "blank", "시간")]


def test_split_date_and_time_cells_are_named_by_the_unit_on_their_right():
    period = [
        cell(0, 0, "인턴 기간"), cell(0, 1, "2026년"), cell(0, 2, "00"), cell(0, 3, "월"), cell(0, 4, "00"),
        cell(0, 5, "일 ~  2026년"), cell(0, 6, "00"), cell(0, 7, "월"), cell(0, 8, "00"), cell(0, 9, "일"),
        cell(1, 0, "근무 시간"), cell(1, 1, " 오전"), cell(1, 2), cell(1, 3, "시"), cell(1, 4),
        cell(1, 5, "분 ~"), cell(1, 6, "오후"), cell(1, 7), cell(1, 8, "시"), cell(1, 9, "분"),
    ]
    assert [(s["label"], s["unit"]) for s in find_slots(period)] == [
        ("인턴 기간 > 시작 > 월", "월"), ("인턴 기간 > 시작 > 일", "일"),
        ("인턴 기간 > 종료 > 월", "월"), ("인턴 기간 > 종료 > 일", "일"),
        ("근무 시간 > 오전 > 시", "시"), ("근무 시간 > 오전 > 분", "분"), ("근무 시간 > 오후 > 시", "시"),
    ]
    # 단위 칸 하나뿐인 줄("기간 | (빈칸) | 개월")은 예전처럼 항목명으로 부릅니다.
    assert [s["label"] for s in find_slots([cell(0, 0, "기간"), cell(0, 1), cell(0, 2, "개월")])] == ["기간"]


def test_date_line_and_square_bracket_blanks_are_inline():
    assert classify_cell("2026 년    월    일") == "inline"
    assert inline_blank_labels("2026년   월   일 ~ 2026년   월   일") == ["시작 월", "시작 일", "종료 월", "종료 일"]
    assert inline_blank_labels(" ▪ 당월[   ]일   또는  /   ▪ 익월 [   ]일") == ["당월 (일)", "익월 (일)"]
    assert inline_blank_labels(" ▪ [세전              ]원  ※ 기업에서 지급") == ["세전 (원)"]
    assert fill_inline("2026 년    월    일", {0: "9", 1: "2일"}) == "2026 년 9 월 2 일"
    assert fill_inline(" ▪ [세전       ]원", {0: "2,500,000원"}) == " ▪ [세전 2,500,000 ]원"
    assert fill_inline("근무요일 : [  직접기입  ]", {0: "월~금"}) == "근무요일 : [ 월~금 ]"


def test_guide_text_in_content_column_is_a_slot():
    overview = [
        cell(0, 0, "항목"), cell(0, 1, "내용"),
        cell(1, 0, "회사명"), cell(1, 1),
        cell(2, 0, "본사 위치"), cell(2, 1, "주소"),
        cell(3, 0, "직원 수"), cell(3, 1, "총 인원 / R&D 인력 비중 등"),
        cell(4, 0, "상장 여부"), cell(4, 1, "예: 비상장 / 코스닥 상장"),
    ]
    assert [(s["label"], s["kind"]) for s in find_slots(overview)] == [
        ("회사명", "blank"), ("본사 위치", "placeholder"), ("직원 수", "placeholder"), ("상장 여부", "placeholder"),
    ]
    job = [cell(0, 0, "직무\n개요"), cell(0, 1, "*무엇을, 왜 하는지 구체적으로 기술"),
           cell(1, 0, "운영\n계획"), cell(1, 1, "*월별 직무 교육 훈련, 직무 배정 내용 및 방법 등 인턴 운영 계획 기술\n*실제로 해당 기업에서 실시할 내용으로만 기입")]
    assert [s["label"] for s in find_slots(job)] == ["직무 개요", "운영 계획"]
