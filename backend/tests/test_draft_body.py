"""본문 위치 추출과 HWP/HWPX 저장 후 재독해를 검증합니다."""
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from hwpx import HwpxDocument

from app.services.llm.ljh.doc_draft_body import body_regions, fill_body, verify_body
from app.services.llm.ljh.doc_draft_rendering import render_draft_file


def form_bytes(suffix):
    doc = HwpxDocument.new()
    for text in ["1-1. 제품 개요\t00", "", "1. 제품 개발", "1-1. 제품 개요", "",
                 "작성요령(제출시 삭제)", "◦ 제품 정의와 적용 범위를 설명", "1-2. 차별성", "",
                 "2. 기존 내용", "기존에 작성된 본문"]:
        doc.add_paragraph(text)
    out = BytesIO()
    doc.save_to_stream(out, format=suffix[1:], fallback="error")
    return out.getvalue()


@pytest.mark.parametrize("suffix", [".hwpx", ".hwp"])
def test_body_render_roundtrip(tmp_path, suffix):
    original = form_bytes(suffix)
    regions = body_regions(original, suffix)
    assert [r["title"] for r in regions] == ["1-1. 제품 개요", "1-2. 차별성"]
    assert "◦ 제품 정의와 적용 범위를 설명" in regions[0]["rules"]
    path = tmp_path / ("form" + suffix)
    path.write_bytes(original)
    sections = [{"field_label": r["title"], "content": "광학 신호 측정 모듈을 개발한다.\n시제품으로 검증한다.",
                 "fill_target": r["target"], "value_status": "blank", "verification_status": "passed"}
                for r in regions]
    content, _, ext, _, applied = render_draft_file(path, "초안", sections)
    assert ext == suffix
    assert applied == 2
    verify_body(content, suffix, [(s["fill_target"], s["content"]) for s in sections])
    assert body_regions(content, suffix) == []


def test_reject_duplicate_and_stale_target():
    data = form_bytes(".hwpx")
    target = body_regions(data, ".hwpx")[0]["target"]
    with pytest.raises(ValueError):
        fill_body(data, [(target, "본문"), (target, "중복")])
    with pytest.raises(ValueError):
        fill_body(data, [({**target, "heading_text": "변경된 제목"}, "본문")])


def test_failed_body_is_not_written(tmp_path):
    data = form_bytes(".hwpx")
    path = tmp_path / "form.hwpx"
    path.write_bytes(data)
    target = body_regions(data, ".hwpx")[0]["target"]
    content, _, _, _, applied = render_draft_file(path, "초안", [{
        "field_label": "제품 개요", "content": "검증 실패 본문", "fill_target": target,
        "verification_status": "failed", "value_status": "blank",
    }])
    assert applied == 0
    assert content == data


def test_body_fields_enter_workflow_with_real_source(monkeypatch):
    from app.services.llm.ljh import doc_draft_workflow as workflow
    regions = body_regions(form_bytes(".hwpx"), ".hwpx")
    blocks = [{"block_id": uuid4(), "block_index": index, "block_type": "paragraph",
               "content": r["title"], "page_number": 3, "source_locator": {}}
              for index, r in enumerate(regions)]
    toc = {"block_id": uuid4(), "block_index": 2, "block_type": "paragraph",
           "content": regions[0]["title"] + "\t00", "page_number": 1, "source_locator": {}}
    monkeypatch.setattr(workflow, "get_agent_llm", lambda: SimpleNamespace(
        context=4096, max_output_tokens=512, model="test"))
    state = {"context": SimpleNamespace(request_id="body-test"), "selected_form": {
        "name": "form.hwpx", "document_id": uuid4(), "version_id": uuid4(),
        "body_regions": regions,
    }, "form_blocks": [toc, *blocks]}
    result = workflow.extract_form_fields_node(state)
    assert len(result["form_fields"]) == 2
    for field, block in zip(result["form_fields"], blocks):
        assert field["fill_target"]["kind"] == "hancom_body"
        assert field["sources"][0].block_id == block["block_id"]


def test_body_patch_preserves_other_paragraphs():
    from xml.etree import ElementTree as ET
    from zipfile import ZipFile
    data = form_bytes(".hwpx")
    regions = body_regions(data, ".hwpx")
    result = fill_body(data, [(regions[0]["target"], "새 본문")])
    with ZipFile(BytesIO(data)) as original, ZipFile(BytesIO(result)) as changed:
        path = regions[0]["target"]["section_path"]
        before, after = ET.fromstring(original.read(path)), ET.fromstring(changed.read(path))
        assert len(before) == len(after)
        for index, (left, right) in enumerate(zip(before, after)):
            if index != regions[0]["target"]["paragraph_index"]:
                assert ET.tostring(left) == ET.tostring(right)


def test_instruction_table_is_used_but_input_table_is_not_a_body_slot():
    doc = HwpxDocument.new()
    doc.add_paragraph("1-1. 제품 설명")
    doc.add_paragraph("")
    doc.add_paragraph("")
    guidance = doc.add_table(1, 2)
    guidance.cell(0, 0).set_text("작성요령(제출시 삭제)")
    guidance.cell(0, 1).set_text("제품의 정의와 범위를 서술")
    doc.add_paragraph("2-1. 개발 일정")
    doc.add_paragraph("")
    schedule = doc.add_table(1, 2)
    schedule.cell(0, 0).set_text("개발 내용")
    schedule.cell(0, 1).set_text("추진일정")
    out = BytesIO()
    doc.save_to_stream(out)
    regions = body_regions(out.getvalue(), ".hwpx")
    assert [r["title"] for r in regions] == ["1-1. 제품 설명"]
    assert "제품의 정의와 범위를 서술" in regions[0]["rules"]
