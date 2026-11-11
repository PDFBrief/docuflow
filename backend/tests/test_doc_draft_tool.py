import json
import importlib.util
import sys
import unittest
from pathlib import Path
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.llm.contracts import ToolFailure
from app.services.llm.ljh.doc_draft_tool import (
    extract_form_fields_node,
    form_input_guidance,
    render_draft_file,
    route_after_form_fields,
    route_after_form_load,
)


class FormFieldExtractionTests(unittest.TestCase):
    def setUp(self):
        self.document_id = uuid4()
        self.version_id = uuid4()
        self.block_id = uuid4()
        self.state = {
            "selected_form": {
                "document_id": self.document_id,
                "version_id": self.version_id,
                "source_type": "user_upload",
                "name": "application.pdf",
                "category": "신청서",
                "extraction": "ready",
                "embedding": "ready",
            },
            "form_blocks": [{
                "block_id": self.block_id,
                "block_index": 0,
                "block_type": "paragraph",
                "page_number": 1,
                "content": "회사명: 가나다 주식회사",
                "table_data": None,
                "source_locator": {},
            }],
        }
        self.llm = SimpleNamespace(
            model="qwen3:4b",
            base_url="http://ollama",
            timeout=5,
            context=2048,
            gpu_layers=0,
            max_output_tokens=512,
        )

    def run_extraction(self, fields):
        real_client = httpx.Client

        def respond(_request):
            return httpx.Response(200, json={
                "done": True,
                "message": {"content": json.dumps({"fields": fields}, ensure_ascii=False)},
            })

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with patch(
            "app.services.llm.ljh.doc_draft_tool.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_tool.httpx.Client",
            side_effect=client_factory,
        ):
            return extract_form_fields_node(self.state)

    def test_extracted_field_keeps_verified_block_source(self):
        result = self.run_extraction([{
            "label": "회사명",
            "writing_rules": [],
            "required": True,
            "value_status": "filled",
            "existing_value": "가나다 주식회사",
            "source_block_indexes": [0],
        }])
        field = result["form_fields"][0]
        self.assertEqual(result["form_field_extraction_status"], "ready")
        self.assertEqual(field["field_key"], "field_001")
        self.assertEqual(field["value_status"], "filled")
        self.assertEqual(field["sources"][0].block_id, self.block_id)

    def test_unverified_existing_value_is_marked_unclear(self):
        result = self.run_extraction([{
            "label": "대표자",
            "writing_rules": [],
            "required": None,
            "value_status": "filled",
            "existing_value": "환각된 값",
            "source_block_indexes": [0],
        }])
        field = result["form_fields"][0]
        self.assertEqual(field["value_status"], "unclear")
        self.assertIsNone(field["existing_value"])

    def test_unknown_source_block_is_rejected(self):
        with self.assertRaises(ToolFailure):
            self.run_extraction([{
                "label": "회사명",
                "writing_rules": [],
                "required": None,
                "value_status": "blank",
                "existing_value": None,
                "source_block_indexes": [9],
            }])

    def test_routes_form_blocks_through_extraction_before_company_info(self):
        self.assertEqual(
            route_after_form_load({"form_load_status": "ready"}),
            "extract_form_fields",
        )
        self.assertEqual(
            route_after_form_fields({
                "form_field_extraction_status": "ready",
                "form_fields": [{"field_key": "field_001"}],
            }),
            "load_company_summary",
        )


class FormInputGuidanceTests(unittest.TestCase):
    def setUp(self):
        self.document_id = uuid4()
        self.candidate = {
            "document_id": self.document_id,
            "name": "application.pdf",
            "extraction": "ready",
            "embedding": "ready",
        }

    def test_asks_to_upload_when_no_form_candidates_exist(self):
        message = form_input_guidance({"form_candidates": []}, None)
        self.assertIn("업로드", message)

    def test_asks_user_to_choose_a_form(self):
        message = form_input_guidance({"form_candidates": [self.candidate]}, None)
        self.assertIn("지정", message)
        self.assertIn("신청서", message)

    def test_explains_pending_processing(self):
        candidate = {**self.candidate, "extraction": "pending"}
        message = form_input_guidance({"form_candidates": [candidate]}, self.document_id)
        self.assertIn("진행 중", message)

    def test_explains_when_no_fillable_fields_were_found(self):
        message = form_input_guidance(
            {"form_candidates": [self.candidate], "form_field_extraction_status": "no_fields"},
            self.document_id,
        )
        self.assertIn("작성할 항목을 찾지 못했습니다", message)

    def test_explains_an_out_of_scope_or_missing_selection(self):
        message = form_input_guidance({"form_candidates": [self.candidate]}, uuid4())
        self.assertIn("다시 선택", message)


class DraftDocxTests(unittest.TestCase):
    def setUp(self):
        self.sections = [{
            "field_label": "사업 내용",
            "content": "지역 제조업체용 자동화 장비를 개발합니다.",
            "missing_information": ["매출액 확인 필요"],
            "sources": [{"source_type": "applicant", "document_id": "doc-1", "page_number": 2}],
        }]

    def test_docx_export_keeps_template_and_adds_draft_content(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            original = DocxDocument()
            original.add_paragraph("원본 신청서 내용")
            original.save(template)
            payload, full_text, suffix, mime_type = render_draft_file(
                template, "지원 신청서 초안", self.sections
            )
        rendered = DocxDocument(BytesIO(payload))
        paragraphs = "\n".join(paragraph.text for paragraph in rendered.paragraphs)
        self.assertEqual(suffix, ".docx")
        self.assertEqual(mime_type, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertIn("원본 신청서 내용", paragraphs)
        self.assertIn("사업 내용", paragraphs)
        self.assertIn("지역 제조업체용 자동화 장비를 개발합니다.", paragraphs)
        self.assertIn("매출액 확인 필요", paragraphs)
        self.assertIn("doc-1, p. 2", paragraphs)
        self.assertIn("매출액 확인 필요", full_text)

    def test_xlsx_export_keeps_template_and_adds_draft_sheet(self):
        from openpyxl import Workbook, load_workbook
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.xlsx"
            workbook = Workbook()
            workbook.active["A1"] = "원본 신청서 내용"
            workbook.save(template)
            payload, full_text, suffix, _mime_type = render_draft_file(
                template, "지원 신청서 초안", self.sections
            )
        output = BytesIO(payload)
        rendered = load_workbook(output, data_only=True)
        self.assertEqual(suffix, ".xlsx")
        self.assertEqual(rendered["Sheet"]["A1"].value, "원본 신청서 내용")
        draft_sheet = next(sheet for sheet in rendered.worksheets if sheet.title != "Sheet")
        self.assertEqual(draft_sheet["A2"].value, "사업 내용")
        self.assertIn("매출액 확인 필요", draft_sheet["C2"].value)
        self.assertIn("매출액 확인 필요", full_text)

    def test_hwpx_export_keeps_the_original_format(self):
        from hwpx import HwpxDocument
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.hwpx"
            original = HwpxDocument.new()
            original.add_paragraph("원본 신청서 내용")
            original.save_to_path(template)
            payload, _full_text, suffix, mime_type = render_draft_file(
                template, "지원 신청서 초안", self.sections
            )
        self.assertEqual(suffix, ".hwpx")
        self.assertEqual(mime_type, "application/vnd.hancom.hwpx")
        self.assertTrue(payload.startswith(b"PK"))

    def test_hwp_export_keeps_the_original_format(self):
        from hwpx import HwpxDocument
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.hwp"
            original = HwpxDocument.new()
            original.add_paragraph("원본 신청서 내용")
            original.save_to_path(template, fallback="error")
            payload, _full_text, suffix, mime_type = render_draft_file(
                template, "지원 신청서 초안", self.sections
            )
        self.assertEqual(suffix, ".hwp")
        self.assertEqual(mime_type, "application/x-hwp")
        self.assertTrue(payload.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"))

    def test_pdf_export_appends_draft_pages_to_original_pdf(self):
        from pypdf import PdfReader, PdfWriter
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            with template.open("wb") as stream:
                writer.write(stream)
            payload, _full_text, suffix, mime_type = render_draft_file(
                template, "지원 신청서 초안", self.sections
            )
        self.assertEqual(suffix, ".pdf")
        self.assertEqual(mime_type, "application/pdf")
        self.assertEqual(len(PdfReader(BytesIO(payload)).pages), 2)

    def test_pptx_export_appends_draft_slides_to_original_presentation(self):
        from pptx import Presentation
        from pptx.util import Inches
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.pptx"
            original = Presentation()
            slide = original.slides.add_slide(original.slide_layouts[6])
            slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1)).text_frame.text = "원본 신청서"
            original.save(template)
            payload, _full_text, suffix, mime_type = render_draft_file(
                template, "지원 신청서 초안", self.sections
            )
        rendered = Presentation(BytesIO(payload))
        self.assertEqual(suffix, ".pptx")
        self.assertEqual(mime_type, "application/vnd.openxmlformats-officedocument.presentationml.presentation")
        self.assertEqual(len(rendered.slides), 2)

    @unittest.skipUnless(
        importlib.util.find_spec("xlrd") and importlib.util.find_spec("xlwt"),
        "xlrd and xlwt are installed from the backend requirements",
    )
    def test_xls_export_keeps_legacy_excel_format(self):
        import xlrd
        import xlwt
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.xls"
            workbook = xlwt.Workbook()
            workbook.add_sheet("Application").write(0, 0, "Original application")
            workbook.save(str(template))
            payload, _full_text, suffix, mime_type = render_draft_file(
                template, "Draft", self.sections
            )
        rendered = xlrd.open_workbook(file_contents=payload)
        self.assertEqual(suffix, ".xls")
        self.assertEqual(mime_type, "application/vnd.ms-excel")
        self.assertEqual(rendered.sheet_by_name("Application").cell_value(0, 0), "Original application")
        self.assertIn("Draft", rendered.sheet_names())

    def test_image_export_keeps_image_format_and_source_image(self):
        from PIL import Image
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.png"
            Image.new("RGB", (80, 60), "red").save(template)
            payload, _full_text, suffix, mime_type = render_draft_file(
                template, "지원 신청서 초안", self.sections
            )
        self.assertEqual(suffix, ".png")
        self.assertEqual(mime_type, "image/png")
        self.assertTrue(payload.startswith(b"\x89PNG\r\n\x1a\n"))


if __name__ == "__main__":
    unittest.main()
