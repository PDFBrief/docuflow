"""한글 표의 입력 위치를 form_slots로 정하고 그 칸만 바꾸는지 검증합니다.

지급신청서처럼 항목명·안내문·제목 셀이 섞인 양식에서 항목명이 덮어쓰이거나
다른 항목의 값이 들어가던 문제를 재현한 구조를 씁니다.
"""
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from hwpx import HwpxDocument

from app.services.llm.contracts import ToolFailure
from app.services.llm.ljh.doc_draft_hancom import native_form_tables
from app.services.llm.ljh.doc_draft_rendering import render_draft_file
from app.services.llm.ljh.doc_draft_slots import (
    complete_template_value, format_problem, plan_slot_edits, slot_form_fields,
)
from app.services.llm.ljh.doc_draft_validation import block_repeated_sibling_values
from app.services.llm.ljh.form_slots import classify_cell, fill_inline, find_slots


def cell(row, column, text="", row_span=1, column_span=1):
    return {"row": row, "column": column, "row_span": row_span, "column_span": column_span, "text": text}


def labels(slots):
    return [(slot["label"], slot["cells"], slot["kind"]) for slot in slots]


APPLICANT = [
    cell(0, 0, "상 호 명"), cell(0, 1), cell(0, 2, "사업자등록번호"), cell(0, 3),
    cell(1, 0, "대 표 자"), cell(1, 1), cell(1, 2, "연 락 처"), cell(1, 3, "\n\n(적격통보 수신 가능한 번호로 기재)"),
    cell(2, 0, "지원금\n신청액"), cell(2, 1, "□ 지원금 150만원           ", column_span=3),
    cell(3, 0, "지급은행명\n(계좌번호)"),
    cell(3, 1, " (          )은행    계좌번호 :\n  예금주 : (                )", column_span=3),
    cell(4, 0, "고용유지\n확    인"),
    cell(4, 1, " 본 업체는 신규고용현황통보와 동일한 인원에 대한 고용 유지 사실을 확약하며, \n"
               " 만약 부정수급 내용이 확인될 시 지원금 환수 등에 대한 책임은 본 업체에 있음을 확인합니다.",
         column_span=3),
]


def test_label_and_guide_cells_are_never_slots():
    slots = labels(find_slots(APPLICANT, "지원금 지급신청서"))
    assert slots == [
        ("지원금 지급신청서 > 상호명", [[0, 1]], "blank"),
        ("지원금 지급신청서 > 사업자등록번호", [[0, 3]], "blank"),
        ("지원금 지급신청서 > 대표자", [[1, 1]], "blank"),
        ("지원금 지급신청서 > 연락처", [[1, 3]], "placeholder"),
        ("지원금 지급신청서 > 지원금 신청액", [[2, 1]], "choice"),
        ("지원금 지급신청서 > 지급은행명 (계좌번호) > 은행", [[3, 1]], "inline"),
        ("지원금 지급신청서 > 지급은행명 (계좌번호) > 계좌번호", [[3, 1]], "inline"),
        ("지원금 지급신청서 > 지급은행명 (계좌번호) > 예금주", [[3, 1]], "inline"),
    ]


def test_form_number_spacer_and_attachment_area_are_not_slots():
    spacer = [cell(0, 0, "붙임2"), cell(0, 1), cell(0, 2, " 월별 급여 이체 확인증 및 급여 명세서 ")]
    assert find_slots(spacer) == []
    bankbook = [cell(0, 0, "통장사본"), cell(1, 0), cell(2, 0, "예금주 :            계좌번호 :")]
    assert [s["label"] for s in find_slots(bankbook)] == ["예금주", "계좌번호"]


def test_colon_blanks_and_trailing_word_are_filled_in_place():
    assert classify_cell("대표자 :") == "label"
    assert classify_cell("예금주 :            계좌번호 :") == "inline"
    text = " (          )은행    계좌번호 :\n  예금주 : (                )"
    assert fill_inline(text, {0: "하나은행", 1: "123-456789-01", 2: "한서린"}) == (
        " ( 하나 )은행    계좌번호 : 123-456789-01\n  예금주 : ( 한서린 )"
    )
    assert fill_inline("예금주 :            계좌번호 :", {0: "한서린", 1: "123-456"}) == (
        "예금주 : 한서린   계좌번호 : 123-456"
    )
    assert fill_inline("신청 (    )건", {0: "3건"}) == "신청 ( 3 )건"


@pytest.mark.parametrize("label,value,ok", [
    ("사업자등록번호", "150만원", False),
    ("사업자등록번호", "123-45-67890", True),
    ("연락처", "대전광역시 유성구", False),
    ("연락처", "010-0000-2601", True),
    ("대표자 > 전화번호", "02-123-4567", True),
    ("E-mail", "ceo@example.com", True),
    ("계좌번호", "하나은행", False),
    ("인증번호", "1,500,000원", False),
    ("사업장주소", "010-1234-5678", False),
    ("대표자", "한서린", True),
])
def test_value_format_is_checked_only_for_clear_field_names(label, value, ok):
    assert (format_problem(label, value) is None) is ok


def test_guide_line_is_kept_when_value_goes_into_the_empty_line():
    target = {"slot_kind": "placeholder", "cells": [{"row": 1, "column": 3, "text": "\n\n(적격통보 수신 가능한 번호로 기재)"}]}
    edits, _ = plan_slot_edits([(target, "010-0000-2601")], lambda t, r, c: "\n\n(적격통보 수신 가능한 번호로 기재)", lambda t: 0)
    assert edits[(0, 1, 3)] == ("010-0000-2601\n\n(적격통보 수신 가능한 번호로 기재)", False)


def test_same_value_in_numbered_sibling_cells_is_held_for_review():
    sections = [
        {"field_label": f"이체 확인증 > 이체증 {n} > 지급급여", "content": "902,830원",
         "fill_target": {"slot_kind": "inline"}, "verification_status": "passed",
         "missing_information": [], "review_items": []}
        for n in (1, 3)
    ] + [{"field_label": "근로자성명", "content": "문해솔", "fill_target": {"slot_kind": "blank"},
          "verification_status": "passed", "missing_information": [], "review_items": []}]
    block_repeated_sibling_values(sections)
    assert [s["verification_status"] for s in sections] == ["failed", "failed", "passed"]
    assert sections[0]["fill_target"] is None and sections[2]["fill_target"] is not None


def hancom_form(suffix):
    doc = HwpxDocument.new()
    doc.add_paragraph("지원금 지급신청서")
    table = doc.add_table(4, 4)
    texts = {(0, 0): "상 호 명", (0, 2): "사업자등록번호", (1, 0): "대 표 자", (1, 2): "연 락 처",
             (2, 0): "지급은행", (2, 1): "(          )은행", (3, 0): "확 약",
             (2, 2): "비 고", (2, 3): "해당 없음", (3, 1): "본 업체는 사실과 다름이 없음을 확인합니다.",
             (3, 2): "신 청 인", (3, 3): "(인)"}
    for (row, column), text in texts.items():
        table.cell(row, column).set_text(text)
    output = BytesIO()
    doc.save_to_stream(output, format=suffix[1:], fallback="error")
    return output.getvalue()


def slot_sections(path, values):
    tables, _ = native_form_tables(path.read_bytes(), path.suffix)
    blocks = [{
        "block_id": uuid4(), "native_block_id": uuid4(), "block_index": index, "block_type": "table",
        "page_number": None, "content": t["content"], "table_data": t["table_data"],
        "native_structure": t["structure"],
        "source_locator": {"section_index": t["section_index"], "table_index_in_section": t["table_index"]},
    } for index, t in enumerate(tables)]
    fields, _ = slot_form_fields(blocks, {"name": path.name, "document_id": uuid4(), "version_id": uuid4()})
    return tables, [{
        **field, "sources": [], "content": next((v for k, v in values.items() if field["field_label"].endswith(k)), ""),
        "verification_status": "passed", "status": "generated", "value_status": "blank",
        "missing_information": [],
    } for field in fields]


@pytest.mark.parametrize("suffix", [".hwpx", ".hwp"])
def test_only_slot_cells_change_and_labels_are_kept(tmp_path, suffix):
    path = Path(tmp_path, "form" + suffix)
    path.write_bytes(hancom_form(suffix))
    before, sections = slot_sections(path, {"상호명": "온담들깨식당", "대표자": "한서린",
                                            "연락처": "010-0000-2601", "은행": "하나은행"})
    data, _, _, _, applied = render_draft_file(path, "초안", sections)
    after, _ = native_form_tables(data, suffix)
    old = {(c["row"], c["column"]): c["text"] for c in before[0]["structure"]["cells"]}
    new = {(c["row"], c["column"]): c["text"] for c in after[0]["structure"]["cells"]}
    changed = {key: new[key] for key in old if old[key] != new[key]}
    assert applied == 4
    assert changed == {(0, 1): "온담들깨식당", (1, 1): "한서린", (1, 3): "010-0000-2601",
                       (2, 1): "( 하나 )은행"}


def test_change_outside_the_chosen_cells_stops_the_file(tmp_path, monkeypatch):
    from hwpx import table_patch

    path = Path(tmp_path, "form.hwpx")
    path.write_bytes(hancom_form(".hwpx"))
    _, sections = slot_sections(path, {"상호명": "온담들깨식당"})
    real = table_patch.fill_cells

    def overwrite_label(source, cells):
        # 입력하지 않기로 한 항목명 칸까지 바뀌는 상황을 흉내냅니다.
        extra = {**cells[0], "row": 0, "col": 0, "text": "010-0000-2601"}
        return real(source, [*cells, extra])

    monkeypatch.setattr(table_patch, "fill_cells", overwrite_label)
    with pytest.raises(ToolFailure):
        render_draft_file(path, "초안", sections)


PHONE_SOURCE = (
    "대표자: 이서진\n대표자 휴대전화: 010-1234-5678\n"
    "담당자: 정유림\n담당자 Tel: 043-222-3333\n담당자 핸드폰: 010-9999-8888\n"
    "팩스: 043-222-4444\n회사 대표번호: 043-222-1111"
)


def phone_field(path, template=None):
    target = ({"slot_kind": "placeholder", "cells": [{"row": 0, "column": 0, "text": template}]}
              if template else {"slot_kind": "blank"})
    return {"label_path": path, "field_label": " > ".join(path), "writing_rules": [], "fill_target": target}


@pytest.mark.parametrize("path,template,expected", [
    (["대표자", "전화번호"], "010-", ["010-1234-5678"]),           # 견본 010- → 휴대전화만
    (["대표자", "전화"], None, ["010-1234-5678"]),                 # 일반 전화가 없으면 휴대전화
    (["대표자", "담당자", "전화번호"], "010-", ["010-9999-8888"]),  # 가장 가까운 주체(담당자)
    (["담당자", "전화"], None, ["043-222-3333"]),                  # 일반 전화(Tel) 우선
    (["담당자", "휴대전화"], None, ["010-9999-8888"]),
    (["신청기업 현황", "팩스"], None, ["043-222-4444"]),
])
def test_phone_cells_take_the_same_subject_and_kind(path, template, expected):
    from app.services.llm.ljh.doc_draft_workflow import _slot_labeled_candidates

    assert _slot_labeled_candidates(phone_field(path, template), [PHONE_SOURCE]) == expected


def test_landline_is_preferred_across_separate_sources():
    from app.services.llm.contracts import ToolSource
    from app.services.llm.ljh.doc_draft_workflow import _recover_labeled_value

    sources = [ToolSource(document_id=uuid4(), version_id=uuid4(), source_type="company",
                          excerpt=text, original_text=text)
               for text in ("대표자 휴대전화: 010-1234-5678", "대표자 전화: 02-123-4567")]
    assert _recover_labeled_value(phone_field(["대표자", "전화"]), sources)[0] == "02-123-4567"


@pytest.mark.parametrize("value,completed,problem", [
    ("1234-5678", "010-1234-5678", False),
    ("010-1234-5678", "010-1234-5678", False),
    ("02-123-4567", "02-123-4567", True),   # 견본 앞자리와 다른 번호
    ("12345", "12345", True),               # 앞자리를 붙여도 번호가 아님
])
def test_template_prefix_is_completed_or_rejected(value, completed, problem):
    from app.services.llm.ljh.doc_draft_slots import complete_template_value, slot_content_problem

    field = phone_field(["대표자", "전화번호"], "010-")
    assert complete_template_value(field, value) == completed
    assert (slot_content_problem(field, completed) is not None) is problem


def _colors(data, suffix):
    """(행, 열) → 글자가 있는 run들의 글자색 집합."""
    from zipfile import ZipFile
    from lxml import etree
    from app.services.llm.ljh.doc_draft_hancom import as_hwpx

    archive = ZipFile(BytesIO(as_hwpx(data, suffix)))
    header = etree.fromstring(archive.read("Contents/header.xml"))
    colors = {e.get("id"): e.get("textColor") for e in header.iter() if etree.QName(e).localname == "charPr"}
    section = etree.fromstring(archive.read("Contents/section0.xml"))
    result = {}
    for cell in section.iter():
        if etree.QName(cell).localname != "tc":
            continue
        address = next(e for e in cell if etree.QName(e).localname == "cellAddr")
        runs = [r for r in cell.iter() if etree.QName(r).localname == "run"
                and "".join(t.text or "" for t in r.iter() if etree.QName(t).localname == "t")]
        result[(int(address.get("rowAddr")), int(address.get("colAddr")))] = {
            colors[r.get("charPrIDRef")] for r in runs}
    return result


def _blue_form(suffix):
    """모든 표 글자를 파란색으로 바꾼 양식(견본 글씨가 파란 양식)."""
    from zipfile import ZipFile
    from lxml import etree
    from app.services.llm.ljh.doc_draft_hancom import as_hwpx

    source = as_hwpx(hancom_form(".hwpx"), ".hwpx")
    output = BytesIO()
    with ZipFile(BytesIO(source)) as archive, ZipFile(output, "w") as result:
        for info in archive.infolist():
            raw = archive.read(info.filename)
            if info.filename == "Contents/header.xml":
                header = etree.fromstring(raw)
                for style in header.iter():
                    if etree.QName(style).localname == "charPr":
                        style.set("textColor", "#0000FF")
                raw = etree.tostring(header, xml_declaration=True, encoding="UTF-8", standalone=True)
            result.writestr(info, raw)
    if suffix == ".hwpx":
        return output.getvalue()
    converted = BytesIO()
    HwpxDocument.open(output.getvalue()).save_to_stream(converted, format="hwp", fallback="error")
    return converted.getvalue()


@pytest.mark.parametrize("suffix", [".hwpx", ".hwp"])
def test_written_text_is_black_and_other_cells_keep_their_color(tmp_path, suffix):
    path = Path(tmp_path, "form" + suffix)
    path.write_bytes(_blue_form(suffix))
    _, sections = slot_sections(path, {"상호명": "온담들깨식당", "은행": "하나은행"})
    data, _, _, _, applied = render_draft_file(path, "초안", sections)
    colors = _colors(data, suffix)
    assert applied == 2
    assert colors[(0, 1)] == {"#000000"}          # 작성한 빈칸
    assert colors[(2, 1)] == {"#000000"}          # 작성한 문장 속 빈칸
    assert colors[(0, 0)] == {"#0000FF"}          # 항목명은 원래 색 그대로
    assert colors[(3, 1)] == {"#0000FF"}


def test_docx_written_cell_is_black(tmp_path):
    from docx import Document
    from docx.shared import RGBColor

    document = Document()
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "대표자"
    run = table.cell(0, 1).paragraphs[0].add_run("010-")
    run.font.color.rgb = RGBColor(0, 0, 0xFF)
    path = Path(tmp_path, "form.docx")
    document.save(path)
    sections = [{"field_label": "대표자 > 전화번호", "content": "010-1234-5678", "sources": [],
                 "verification_status": "passed", "status": "generated", "value_status": "blank",
                 "missing_information": [],
                 "fill_target": {"kind": "table_cell", "row": 0, "column": 1, "slot_kind": "placeholder",
                                 "source_locator": {"table_index": 0},
                                 "cells": [{"row": 0, "column": 1, "text": "010-"}],
                                 "options": [], "blank_index": None, "cell_options": None}}]
    data = render_draft_file(path, "초안", sections)[0]
    cell = Document(BytesIO(data)).tables[0].cell(0, 1)
    assert cell.text == "010-1234-5678"
    assert all(r.font.color.rgb == RGBColor(0, 0, 0) for r in cell.paragraphs[0].runs if r.text)


def test_bracket_choice_writes_circle_into_the_empty_middle_cell():
    target = {"slot_kind": "choice", "options": ["대기업", "중소기업"], "cell_options": ["대기업", "중소기업"],
              "cells": [{"row": 1, "column": 3, "text": ""}, {"row": 2, "column": 3, "text": ""}]}
    edits, _ = plan_slot_edits([(target, "중소기업")], lambda t, r, c: "", lambda t: 0)
    assert edits == {(0, 2, 3): ("○", False)}


@pytest.mark.parametrize("value,completed", [("8시간", "8"), ("8", "8"), ("8시간 근무", "8시간 근무")])
def test_unit_written_by_the_form_is_removed_from_the_value(value, completed):
    field = {"fill_target": {"slot_kind": "blank", "unit": "시간"}}
    assert complete_template_value(field, value) == completed


def test_cell_with_only_column_control_is_writable():
    from xml.etree import ElementTree as ET
    from app.services.llm.ljh.doc_draft_hancom import _safe_cell_content
    ns = 'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"'
    column = ET.fromstring(f'<hp:subList {ns}><hp:p><hp:run><hp:ctrl><hp:colPr/></hp:ctrl></hp:run></hp:p></hp:subList>')
    picture = ET.fromstring(f'<hp:subList {ns}><hp:p><hp:run><hp:ctrl><hp:fieldBegin/></hp:ctrl></hp:run></hp:p></hp:subList>')
    assert _safe_cell_content(column) is True
    assert _safe_cell_content(picture) is False


def date_field(path, kind="inline"):
    return {"field_label": " > ".join(path), "label_path": path,
            "fill_target": {"kind": "table_cell", "slot_kind": kind, "cells": [{"row": 0, "column": 0, "text": ""}]}}


@pytest.mark.parametrize("path,value,expected", [
    (["신청서", "월"], "2026-09-02", "09"),
    (["신청서", "일"], "2026-09-02", "02"),
    (["신청서", "인턴기간", "시작 월"], "2026년 10월 1일 ~ 2026년 12월 31일", "10"),
    (["신청서", "인턴기간", "종료 일"], "2026년 10월 1일 ~ 2026년 12월 31일", "31"),
    (["신청서", "인턴 기간", "종료", "월"], "2026.10.01 ~ 2026.12.31", "12"),
    (["신청서", "근무 시간", "오후", "시"], "09:00~18:00", "18"),
    (["신청서", "근무 시간", "오전", "분"], "09:30~18:00", "30"),
    (["신청서", "월"], "9", "9"),
])
def test_full_date_is_split_into_the_divided_date_cells(path, value, expected):
    from app.services.llm.ljh.doc_draft_slots import slot_content_problem

    field = date_field(path)
    completed = complete_template_value(field, value)
    assert completed == expected
    assert slot_content_problem(field, completed) is None


def test_text_in_a_divided_date_cell_is_rejected():
    from app.services.llm.ljh.doc_draft_slots import slot_content_problem

    field = date_field(["신청서", "일"])
    assert complete_template_value(field, "주식회사 가나") == "주식회사 가나"
    assert slot_content_problem(field, "주식회사 가나") is not None


def test_two_space_month_blank_after_year_is_a_slot():
    from app.services.llm.ljh.form_slots import inline_blank_labels

    assert inline_blank_labels(" 2026년   월   일 ~ 2026년  월   일") == ["시작 월", "시작 일", "종료 월", "종료 일"]


def test_value_copied_down_repeated_rows_is_kept_only_in_the_first_row():
    def section(label, content):
        return {"field_label": f"기업현황 > {label}", "content": content,
                "fill_target": {"slot_kind": "blank"}, "verification_status": "passed",
                "missing_information": [], "review_items": []}

    sections = [section("사업의 종류(업태)", "제조업"), section("사업의 종류(업태) 2", "제조업"),
                section("사업의 종류(업태) 3", "도소매업"), section("사업의 종류(업태) 4", "제조업")]
    block_repeated_sibling_values(sections)
    assert [s["fill_target"] is not None for s in sections] == [True, False, True, False]


def test_model_answers_are_matched_to_fields_by_number_not_order():
    from app.services.llm.ljh.doc_draft_workflow import GeneratedSection, _answers_by_field_number

    answers = [GeneratedSection(field_number=2, content="2016년 4월"),
               GeneratedSection(field_number=1, content="가나전자"),
               GeneratedSection(field_number=3, content="구미시")]
    assert [a.content for a in _answers_by_field_number(answers, 3)] == ["가나전자", "2016년 4월", "구미시"]
    # 번호가 없으면 이전처럼 순서대로
    assert _answers_by_field_number([GeneratedSection(content="a")], 1)[0].content == "a"
    # 한 항목을 빠뜨리고 다른 번호를 두 번 쓰면 어느 칸의 답인지 알 수 없으므로 다시 요청합니다.
    with pytest.raises(ValueError):
        _answers_by_field_number([GeneratedSection(field_number=2, content="x"),
                                  GeneratedSection(field_number=2, content="y")], 2)
