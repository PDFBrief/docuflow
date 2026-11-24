import pymupdf as pdf
import pytest

from app.services.llm.contracts import ToolFailure
from app.services.llm.ys.edit_dialogue_schemas import PartialEditPlan, validated_initial
from app.services.llm.ys.edit_preflight import pdf_candidates
from app.services.llm.ys.uploaded_pdf import assign_pdf_field
from app.services.llm.ys.uploaded_schemas import ReplaceUploadedTextInput


def make_pdf(*rows):
    with pdf.open() as document:
        page = document.new_page()
        for index, (label, value) in enumerate(rows):
            y = 80 + index * 30
            page.insert_text((60, y), label, fontname="korea")
            page.insert_text((220, y), value, fontname="korea")
        return document.tobytes()


def test_name_request_edits_a_spaced_label_with_a_separate_value():
    content = make_pdf(("성    명 :", "김민수"), ("담당자 성명 :", "김민수"))
    plan = PartialEditPlan(field_hint="이름", replacement_text="스폰지밥")
    filename = "사업자등록증.pdf"
    validated = validated_initial(plan, "이름을 스폰지밥으로 바꿔줘", [filename])
    arguments = ReplaceUploadedTextInput.model_validate({**validated, "filename": filename})

    def unexpected_inference(_):
        pytest.fail("이름과 성명의 대응에 모델 호출이 필요하지 않습니다.")

    candidates = pdf_candidates(content, arguments, infer_aliases=unexpected_inference)
    assert [(item["field_label"], item["original_text"]) for item in candidates] == [("성명", "김민수")]

    edited, count, pages, _ = assign_pdf_field(content, arguments, selected_fields=candidates)
    assert (count, pages) == (1, [1])
    with pdf.open(stream=edited, filetype="pdf") as document:
        text = document[0].get_text()
    assert text.count("스폰지밥") == 1
    assert text.count("김민수") == 1


def test_exact_name_label_takes_priority_over_its_alias():
    content = make_pdf(("성    명 :", "김민수"), ("이름 :", "박영희"))
    arguments = ReplaceUploadedTextInput(filename="양식.pdf", field_hint="이름", replacement_text="스폰지밥")

    candidates = pdf_candidates(content, arguments)

    assert [item["original_text"] for item in candidates] == ["박영희"]


def test_name_alias_does_not_match_a_qualified_label_or_unmarked_prose():
    content = make_pdf(("담당자 성명 :", "김민수"), ("성    명 안내", "박영희"))
    arguments = ReplaceUploadedTextInput(filename="양식.pdf", field_hint="이름", replacement_text="스폰지밥")

    with pytest.raises(ToolFailure, match="지정한 항목과 현재 값을 PDF에서 찾지 못했습니다"):
        assign_pdf_field(content, arguments)
