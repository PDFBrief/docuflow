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

from app.services.llm.contracts import AgentContext, ToolFailure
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
            "form_blocks": [
                {
                    "block_id": self.block_id,
                    "block_index": 0,
                    "block_type": "paragraph",
                    "page_number": 1,
                    "content": "회사명: 가나다 주식회사",
                    "table_data": None,
                    "source_locator": {},
                }
            ],
        }
        self.llm = SimpleNamespace(
            model="qwen3:4b-instruct",
            base_url="http://ollama",
            timeout=5,
            context=2048,
            gpu_layers=0,
            max_output_tokens=512,
        )

    def run_extraction(self, fields, *, done_reason=None):
        real_client = httpx.Client

        def respond(_request):
            response_data = {
                "done": True,
                "message": {
                    "content": json.dumps({"fields": fields}, ensure_ascii=False)
                },
            }
            if done_reason is not None:
                response_data["done_reason"] = done_reason
            return httpx.Response(
                200,
                json=response_data,
            )

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=client_factory,
        ):
            return extract_form_fields_node(self.state)

    def test_extracted_field_keeps_verified_block_source(self):
        result = self.run_extraction(
            [
                {
                    "label": "회사명",
                    "writing_rules": [],
                    "required": True,
                    "value_status": "filled",
                    "existing_value": "가나다 주식회사",
                    "source_block_indexes": [0],
                }
            ]
        )
        field = result["form_fields"][0]
        self.assertEqual(result["form_field_extraction_status"], "ready")
        self.assertEqual(field["field_key"], "field_001")
        self.assertEqual(field["value_status"], "filled")
        self.assertEqual(field["sources"][0].block_id, self.block_id)

    def test_unverified_existing_value_is_marked_unclear(self):
        result = self.run_extraction(
            [
                {
                    "label": "대표자",
                    "writing_rules": [],
                    "required": None,
                    "value_status": "filled",
                    "existing_value": "환각된 값",
                    "source_block_indexes": [0],
                }
            ]
        )
        field = result["form_fields"][0]
        self.assertEqual(field["value_status"], "unclear")
        self.assertIsNone(field["existing_value"])

    def test_unknown_source_block_is_rejected(self):
        with self.assertRaises(ToolFailure):
            self.run_extraction(
                [
                    {
                        "label": "회사명",
                        "writing_rules": [],
                        "required": None,
                        "value_status": "blank",
                        "existing_value": None,
                        "source_block_indexes": [9],
                    }
                ]
            )

    def test_extracts_a_verified_blank_table_cell_as_fill_target(self):
        self.state["form_blocks"] = [
            {
                **self.state["form_blocks"][0],
                "block_type": "table",
                "content": "Company name | ",
                "table_data": [["Company name", ""]],
                "source_locator": {"table_index": 0},
            }
        ]
        result = self.run_extraction(
            [
                {
                    "label": "Company name",
                    "writing_rules": [],
                    "required": True,
                    "value_status": "blank",
                    "existing_value": None,
                    "source_block_indexes": [0],
                    "target_block_index": 0,
                    "target_row": 0,
                    "target_column": 1,
                }
            ]
        )
        self.assertEqual(result["form_fields"][0]["fill_target"]["kind"], "table_cell")
        self.assertEqual(result["form_fields"][0]["fill_target"]["row"], 0)
        self.assertEqual(result["form_fields"][0]["fill_target"]["column"], 1)

    def test_does_not_accept_a_nonblank_cell_as_a_fill_target(self):
        self.state["form_blocks"] = [
            {
                **self.state["form_blocks"][0],
                "block_type": "table",
                "content": "Company name | Existing",
                "table_data": [["Company name", "Existing"]],
                "source_locator": {"table_index": 0},
            }
        ]
        result = self.run_extraction(
            [
                {
                    "label": "Company name",
                    "writing_rules": [],
                    "required": True,
                    "value_status": "blank",
                    "existing_value": None,
                    "source_block_indexes": [0],
                    "target_block_index": 0,
                    "target_row": 0,
                    "target_column": 1,
                }
            ]
        )
        self.assertIsNone(result["form_fields"][0]["fill_target"])

    def test_long_form_is_chunked_and_fields_are_merged_in_order(self):
        blocks = []
        block_ids = {}
        for index in range(12):
            block_id = uuid4()
            block_ids[index] = block_id
            blocks.append(
                {
                    "block_id": block_id,
                    "block_index": index,
                    "block_type": "table" if index == 0 else "paragraph",
                    "page_number": index + 1,
                    "content": f"항목 {index}: " + "설명 " * 60,
                    "table_data": (
                        {"rows": [[f"항목 {index}", ""]]} if index == 0 else None
                    ),
                    "source_locator": {"internal_location": index},
                }
            )
        self.state["form_blocks"] = blocks
        self.llm.context = 4096
        requests = []
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            prompt_data = json.loads(prompt.split("신청서 블록:\n", 1)[1])
            prompt_blocks = prompt_data["blocks"]
            requests.append(prompt_blocks)
            fields = [
                {
                    "label": f"항목 {block['block_index']}",
                    "writing_rules": [],
                    "required": None,
                    "value_status": "blank",
                    "existing_value": None,
                    "source_block_indexes": [block["block_index"]],
                }
                for block in prompt_blocks
            ]
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "message": {
                        "content": json.dumps({"fields": fields}, ensure_ascii=False)
                    },
                },
            )

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=client_factory,
        ):
            result = extract_form_fields_node(self.state)

        fields = result["form_fields"]
        self.assertGreater(len(requests), 1)
        self.assertTrue(all(len(prompt_blocks) <= 4 for prompt_blocks in requests))
        self.assertEqual(
            [field["field_label"] for field in fields],
            [f"항목 {index}" for index in range(12)],
        )
        self.assertEqual(
            [field["sources"][0].block_id for field in fields],
            [block_ids[index] for index in range(12)],
        )
        self.assertTrue(
            all(
                "source_locator" not in block
                for prompt_blocks in requests
                for block in prompt_blocks
            )
        )
        self.assertEqual(requests[0][0]["rows"], [["항목 0", ""]])
        self.assertNotIn("content", requests[0][0])

    def test_single_oversized_block_has_actionable_form_error(self):
        self.state["form_blocks"][0]["content"] = "설명 " * 1000
        self.llm.context = 4096

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ):
            with self.assertRaises(ToolFailure) as raised:
                extract_form_fields_node(self.state)

        self.assertEqual(raised.exception.result.error.code, "result_too_large")
        self.assertIn("신청서", raised.exception.result.error.message)
        self.assertIn("나누어 업로드", raised.exception.result.error.message)

    def test_chunk_cannot_cite_a_block_from_another_chunk(self):
        self.state["form_blocks"] = [
            {
                **self.state["form_blocks"][0],
                "block_index": index,
                "page_number": index + 1,
                "content": f"항목 {index}: " + "설명 " * 500,
            }
            for index in range(2)
        ]
        self.llm.context = 4096
        requests = []
        real_client = httpx.Client

        def respond(request):
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "message": {
                        "content": json.dumps(
                            {
                                "fields": [
                                    {
                                        "label": "항목",
                                        "writing_rules": [],
                                        "required": None,
                                        "value_status": "blank",
                                        "existing_value": None,
                                        "source_block_indexes": [0, 1],
                                    }
                                ]
                            },
                            ensure_ascii=False,
                        )
                    },
                },
            )

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=client_factory,
        ):
            with self.assertRaises(ToolFailure) as raised:
                extract_form_fields_node(self.state)

        self.assertEqual(len(requests), 1)
        self.assertEqual(raised.exception.result.error.code, "unavailable")
        self.assertIn(
            "현재 분석 구간에 없는 블록", raised.exception.result.error.message
        )

    def test_invalid_model_output_logs_schema_location_without_input(self):
        private_value = "PRIVATE-" + "x" * 301
        self.llm.context = 4096
        self.state["context"] = AgentContext(
            user_id=uuid4(),
            announcement_id="test-announcement",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="ERROR"
        ) as captured:
            with self.assertRaises(ToolFailure):
                self.run_extraction(
                    [
                        {
                            "label": private_value,
                            "writing_rules": [],
                            "required": None,
                            "value_status": "blank",
                            "existing_value": None,
                            "source_block_indexes": [0],
                        }
                    ]
                )

        output = "\n".join(captured.output)
        self.assertIn("draft_form_structure_validation_failed", output)
        self.assertIn("string_too_long", output)
        self.assertIn('"chunk": "1/1"', output)
        self.assertNotIn(private_value, output)

    def test_output_limited_model_response_returns_form_size_error(self):
        self.llm.context = 4096
        self.state["context"] = AgentContext(
            user_id=uuid4(),
            announcement_id="test-announcement",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )
        field = {
            "label": "x" * 301,
            "writing_rules": [],
            "required": None,
            "value_status": "blank",
            "existing_value": None,
            "source_block_indexes": [0],
        }

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="ERROR"
        ):
            with self.assertRaises(ToolFailure) as raised:
                self.run_extraction([field], done_reason="length")

        self.assertEqual(raised.exception.result.error.code, "result_too_large")
        self.assertIn("더 작게 나누어", raised.exception.result.error.message)

    def test_output_limited_table_chunk_is_split_and_row_offsets_are_preserved(self):
        rows = [[f"항목 {index}", ""] for index in range(12)]
        self.state["form_blocks"] = [
            {
                **self.state["form_blocks"][0],
                "block_type": "table",
                "content": "\n".join(f"{label} | " for label, _ in rows),
                "table_data": {"rows": rows},
                "source_locator": {"table_index": 0},
            }
        ]
        self.state["context"] = AgentContext(
            user_id=uuid4(),
            announcement_id="test-announcement",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )
        self.llm.context = 4096
        requests = []
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            prompt_data = json.loads(prompt.split("신청서 블록:\n", 1)[1])
            prompt_block = prompt_data["blocks"][0]
            requests.append(prompt_block)
            if len(requests) == 1:
                return httpx.Response(
                    200,
                    json={
                        "done": True,
                        "done_reason": "length",
                        "eval_count": 512,
                        "message": {"content": '{"fields":['},
                    },
                )
            fields = [
                {
                    "label": row[0],
                    "writing_rules": [],
                    "required": None,
                    "value_status": "blank",
                    "existing_value": None,
                    "source_block_indexes": [0],
                    "target_block_index": 0,
                    "target_row": prompt_block["row_offset"] + row_index,
                    "target_column": 1,
                }
                for row_index, row in enumerate(prompt_block["rows"])
            ]
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "stop",
                    "message": {
                        "content": json.dumps({"fields": fields}, ensure_ascii=False)
                    },
                },
            )

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="WARNING"
        ) as captured, patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=client_factory,
        ):
            result = extract_form_fields_node(self.state)

        self.assertIn("draft_form_structure_chunk_refined", "\n".join(captured.output))
        self.assertEqual(len(requests), 4)
        self.assertEqual(
            [request["row_offset"] for request in requests], [0, 0, 3, 6]
        )
        self.assertEqual(
            [len(request["rows"]) for request in requests], [6, 3, 3, 6]
        )
        self.assertEqual(
            [
                field["fill_target"]["row"]
                for field in result["form_fields"]
            ],
            list(range(12)),
        )

    def test_output_limited_chunks_are_refined_until_small_enough(self):
        block_ids = [uuid4() for _ in range(4)]
        self.state["form_blocks"] = [
            {
                **self.state["form_blocks"][0],
                "block_id": block_ids[index],
                "block_index": index,
                "page_number": index + 1,
                "content": f"항목 {index}: 회사명",
            }
            for index in range(4)
        ]
        self.state["context"] = AgentContext(
            user_id=uuid4(),
            announcement_id="test-announcement",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )
        self.llm.context = 4096
        requests = []
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            prompt_data = json.loads(prompt.split("신청서 블록:\n", 1)[1])
            prompt_blocks = prompt_data["blocks"]
            requests.append(prompt_blocks)
            if len(requests) <= 2:
                return httpx.Response(
                    200,
                    json={
                        "done": True,
                        "done_reason": "length",
                        "eval_count": 512,
                        "message": {"content": '{"fields":['},
                    },
                )
            fields = [
                {
                    "label": f"항목 {block['block_index']}",
                    "writing_rules": [],
                    "required": None,
                    "value_status": "blank",
                    "existing_value": None,
                    "source_block_indexes": [block["block_index"]],
                }
                for block in prompt_blocks
            ]
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "stop",
                    "message": {
                        "content": json.dumps({"fields": fields}, ensure_ascii=False)
                    },
                },
            )

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="WARNING"
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=client_factory,
        ):
            result = extract_form_fields_node(self.state)

        self.assertEqual([len(prompt_blocks) for prompt_blocks in requests], [4, 2, 1, 1, 2])
        self.assertEqual(
            [field["field_label"] for field in result["form_fields"]],
            [f"항목 {index}" for index in range(4)],
        )
        self.assertEqual(
            [field["sources"][0].block_id for field in result["form_fields"]],
            block_ids,
        )

    def test_routes_form_blocks_through_extraction_before_company_info(self):
        self.assertEqual(
            route_after_form_load({"form_load_status": "ready"}),
            "extract_form_fields",
        )
        self.assertEqual(
            route_after_form_fields(
                {
                    "form_field_extraction_status": "ready",
                    "form_fields": [{"field_key": "field_001"}],
                }
            ),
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
        message = form_input_guidance(
            {"form_candidates": [candidate]}, self.document_id
        )
        self.assertIn("진행 중", message)

    def test_explains_when_no_fillable_fields_were_found(self):
        message = form_input_guidance(
            {
                "form_candidates": [self.candidate],
                "form_field_extraction_status": "no_fields",
            },
            self.document_id,
        )
        self.assertIn("작성할 항목을 찾지 못했습니다", message)

    def test_explains_an_out_of_scope_or_missing_selection(self):
        message = form_input_guidance({"form_candidates": [self.candidate]}, uuid4())
        self.assertIn("다시 선택", message)


class DraftDocxTests(unittest.TestCase):
    def _section(self, target, value_status="blank"):
        return [
            {
                "field_label": "Project description",
                "content": "Grounded draft value",
                "missing_information": [],
                "sources": [],
                "fill_target": target,
                "value_status": value_status,
            }
        ]

    def test_docx_fills_only_the_verified_blank_table_cell(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            original = DocxDocument()
            table = original.add_table(rows=1, cols=2)
            table.cell(0, 0).text = "Description"
            original.save(template)
            target = {
                "kind": "table_cell",
                "row": 0,
                "column": 1,
                "source_locator": {"table_index": 0},
            }
            payload, _text, suffix, _mime, applied = render_draft_file(
                template, "Draft", self._section(target)
            )
        rendered = DocxDocument(BytesIO(payload))
        self.assertEqual(suffix, ".docx")
        self.assertEqual(applied, 1)
        self.assertEqual(len(rendered.tables), 1)
        self.assertEqual(rendered.tables[0].cell(0, 1).text, "Grounded draft value")

    def test_docx_does_not_overwrite_a_nonblank_cell(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            original = DocxDocument()
            table = original.add_table(rows=1, cols=2)
            table.cell(0, 1).text = "Existing value"
            original.save(template)
            target = {
                "kind": "table_cell",
                "row": 0,
                "column": 1,
                "source_locator": {"table_index": 0},
            }
            payload, _text, _suffix, _mime, applied = render_draft_file(
                template, "Draft", self._section(target)
            )
        rendered = DocxDocument(BytesIO(payload))
        self.assertEqual(applied, 0)
        self.assertEqual(rendered.tables[0].cell(0, 1).text, "Existing value")

    def test_docx_replaces_a_verified_blank_marker(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            original = DocxDocument()
            original.add_paragraph("Description: __________")
            original.save(template)
            target = {
                "kind": "paragraph_marker",
                "marker": "__________",
                "source_locator": {"paragraph_index": 0},
            }
            payload, _text, _suffix, _mime, applied = render_draft_file(
                template, "Draft", self._section(target)
            )
        rendered = DocxDocument(BytesIO(payload))
        self.assertEqual(applied, 1)
        self.assertEqual(
            rendered.paragraphs[0].text, "Description: Grounded draft value"
        )

    def test_xlsx_fills_verified_blank_cell_without_adding_a_sheet(self):
        from openpyxl import Workbook, load_workbook
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.xlsx"
            workbook = Workbook()
            workbook.active["A1"] = "Description"
            workbook.save(template)
            target = {
                "kind": "table_cell",
                "row": 0,
                "column": 1,
                "source_locator": {"paragraph_path": "xlsx/sheet/Sheet"},
            }
            payload, _text, _suffix, _mime, applied = render_draft_file(
                template, "Draft", self._section(target)
            )
        rendered = load_workbook(BytesIO(payload), data_only=True)
        self.assertEqual(applied, 1)
        self.assertEqual(rendered.sheetnames, ["Sheet"])
        self.assertEqual(rendered["Sheet"]["B1"].value, "Grounded draft value")

    def test_hwpx_without_a_verified_target_is_not_given_appended_content(self):
        from hwpx import HwpxDocument
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.hwpx"
            original = HwpxDocument.new()
            original.add_paragraph("Original application")
            original.save_to_path(template)
            payload, _text, suffix, _mime, applied = render_draft_file(
                template, "Draft", self._section(None)
            )
            original_bytes = template.read_bytes()
        self.assertEqual(suffix, ".hwpx")
        self.assertEqual(applied, 0)
        self.assertEqual(payload, original_bytes)

    def test_hwpx_fills_a_verified_blank_table_cell(self):
        from hwpx import HwpxDocument
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.hwpx"
            original = HwpxDocument.new()
            original.add_table(1, 2)
            original.save_to_path(template)
            target = {
                "kind": "table_cell",
                "row": 0,
                "column": 1,
                "source_locator": {
                    "section_index": 0,
                    "table_index_in_section": 0,
                },
            }
            payload, _text, _suffix, _mime, applied = render_draft_file(
                template, "Draft", self._section(target)
            )
        rendered = HwpxDocument.open(payload)
        self.assertEqual(applied, 1)
        self.assertEqual(
            rendered.tables[0].cell(0, 1).text.strip(), "Grounded draft value"
        )

    def test_pdf_without_acroform_does_not_append_pages(self):
        from pypdf import PdfReader, PdfWriter
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            with template.open("wb") as stream:
                writer.write(stream)
            payload, _text, suffix, _mime, applied = render_draft_file(
                template, "Draft", self._section(None)
            )
        self.assertEqual(suffix, ".pdf")
        self.assertEqual(applied, 0)
        self.assertEqual(len(PdfReader(BytesIO(payload)).pages), 1)

    def test_xls_fills_verified_blank_cell_in_legacy_format(self):
        import xlrd
        import xlwt
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.xls"
            workbook = xlwt.Workbook()
            sheet = workbook.add_sheet("Application")
            sheet.write(0, 0, "Description")
            sheet.write(
                0,
                1,
                "",
                xlwt.easyxf(
                    "pattern: pattern solid, fore_colour yellow; "
                    "borders: left thin, right thin, top thin, bottom thin"
                ),
            )
            workbook.save(str(template))
            source = xlrd.open_workbook(str(template), formatting_info=True)
            original_style = source.sheet_by_name("Application").cell_xf_index(0, 1)
            original_merges = source.sheet_by_name("Application").merged_cells
            target = {
                "kind": "table_cell",
                "row": 0,
                "column": 1,
                "source_locator": {"paragraph_path": "xls/sheet/Application"},
            }
            payload, _text, suffix, _mime, applied = render_draft_file(
                template, "Draft", self._section(target)
            )
        rendered = xlrd.open_workbook(file_contents=payload, formatting_info=True)
        self.assertEqual(suffix, ".xls")
        self.assertEqual(applied, 1)
        output_sheet = rendered.sheet_by_name("Application")
        self.assertEqual(output_sheet.cell_value(0, 1), "Grounded draft value")
        self.assertEqual(output_sheet.cell_xf_index(0, 1), original_style)
        self.assertEqual(output_sheet.merged_cells, original_merges)

    def test_image_input_is_rejected_instead_of_returning_a_fake_draft(self):
        from PIL import Image
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.png"
            Image.new("RGB", (80, 60), "red").save(template)
            with self.assertRaises(Exception):
                render_draft_file(template, "Draft", self._section(None))


if __name__ == "__main__":
    unittest.main()
