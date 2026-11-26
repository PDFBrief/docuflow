import json
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.llm.contracts import AgentContext, ToolFailure, ToolSource
from app.services.llm.ljh.doc_draft_models import ParsedFormField
from app.services.llm.ljh.doc_draft_tool import (
    extract_form_fields_node,
    form_input_guidance,
    generate_grounded_sections_node,
    render_draft_file,
    route_after_form_fields,
    route_after_form_load,
)
from app.services.llm.ljh.doc_draft_workflow import _deduplicate_form_fields


class FormFieldExtractionTests(unittest.TestCase):
    def setUp(self):
        self.document_id = uuid4()
        self.version_id = uuid4()
        self.block_id = uuid4()
        self.state = {
            "context": AgentContext(
                user_id=uuid4(),
                announcement_id="test-announcement",
                conversation_id=uuid4(),
                request_id=uuid4(),
            ),
            "selected_form": {
                "document_id": self.document_id,
                "version_id": self.version_id,
                "source_type": "user_upload",
                "name": "application.docx",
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
                    "source_locator": {"paragraph_index": 0, "paragraph_path": "docx/paragraph/1"},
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

    def test_extraction_reports_real_chunk_progress(self):
        from app.services.chat_progress import progress_reporter
        updates = []
        token = progress_reporter.set(lambda stage, **counts: updates.append((stage, counts)))
        try:
            self.run_extraction([])
        finally:
            progress_reporter.reset(token)
        analysis = [counts for stage, counts in updates if stage == "작성 항목 분석 중"]
        self.assertTrue(analysis)
        self.assertEqual(analysis[0]["completed"], 0)
        self.assertGreater(analysis[0]["total"], 0)
        self.assertEqual(analysis[-1]["completed"], analysis[-1]["total"])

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

    def test_field_diagnostic_logs_existing_value_and_blank_target(self):
        self.state["form_blocks"][0]["content"] = "회사명: 가나다 주식회사\n대표자: ____"
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs:
            self.run_extraction([
                {"label": "회사명", "value_status": "filled", "existing_value": "가나다 주식회사",
                 "source_block_indexes": [0]},
                {"label": "대표자", "value_status": "blank", "source_block_indexes": [0],
                 "target_block_index": 0, "target_marker": "____"},
            ])
        records = [record.getMessage() for record in logs.records if "draft_diagnostic_field" in record.getMessage()]
        self.assertEqual(len(records), 2)
        first, second = [json.loads(entry.split(" data=", 1)[1]) for entry in records]
        self.assertEqual((first["field_label"], first["existing_value"]), ("회사명", "가나다 주식회사"))
        self.assertEqual(second["value_status"], "blank")
        self.assertEqual(second["fill_target"]["marker"], "____")

    def test_attachment_heading_is_not_extracted_as_an_unlocated_field(self):
        self.state["form_blocks"][0]["content"] = "붙임 4\n회사명: ____"
        result = self.run_extraction([
            {"label": "붙임 4", "value_status": "blank", "source_block_indexes": [0]},
            {
                "label": "회사명", "value_status": "blank", "source_block_indexes": [0],
                "target_block_index": 0, "target_marker": "____",
            },
        ])
        self.assertEqual([field["field_label"] for field in result["form_fields"]], ["회사명"])
        self.assertEqual(result["form_fields"][0]["fill_target"]["marker"], "____")

    def test_attachment_heading_is_not_filtered_when_it_has_an_input_marker(self):
        self.state["form_blocks"][0]["content"] = "붙임 4 ____"
        result = self.run_extraction([{
            "label": "붙임 4", "value_status": "blank", "source_block_indexes": [0],
            "target_block_index": 0, "target_marker": "____",
        }])
        self.assertEqual(result["form_fields"][0]["fill_target"]["marker"], "____")

    def test_attachment_heading_is_not_filtered_when_it_has_field_metadata(self):
        self.state["form_blocks"][0]["content"] = "붙임 4"
        for metadata in (
            {"required": False}, {"required": True}, {"writing_rules": ["직접 작성"]},
            {"existing_value": "기존 값"}, {"value_status": "filled"},
        ):
            with self.subTest(metadata=metadata):
                field = {
                    "label": "붙임 4", "value_status": "blank", "source_block_indexes": [0],
                    **metadata,
                }
                result = self.run_extraction([field])
                self.assertEqual(result["form_fields"][0]["field_label"], "붙임 4")
                if "required" in metadata:
                    self.assertIs(result["form_fields"][0]["required"], metadata["required"])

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

    def test_blank_labels_are_excluded_without_losing_valid_fields(self):
        fields = [
            {"label": label, "writing_rules": [], "value_status": "blank", "source_block_indexes": [0]}
            for label in ("", " \t ", "회사명")
        ]
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"):
            result = self.run_extraction(fields)
        self.assertEqual(result["form_field_extraction_status"], "ready")
        self.assertEqual([field["field_label"] for field in result["form_fields"]], ["회사명"])
        self.assertIn("항목명이 비어 있는 항목 2개", result["form_extraction_warnings"][0])

    def test_blank_label_conflicting_with_valid_target_is_not_filled(self):
        self.state["selected_form"]["name"] = "application.pdf"
        self.state["selected_form"]["fillable_fields"] = ["company", "address"]
        fields = [
            {"label": label, "value_status": "blank", "source_block_indexes": [0], "target_acro_field": target}
            for label, target in (("  ", "company"), ("회사명", "company"), ("주소", "address"))
        ]
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"):
            result = self.run_extraction(fields)
        self.assertEqual([field["field_label"] for field in result["form_fields"]], ["주소"])
        self.assertTrue(any("겹쳐" in warning for warning in result["form_extraction_warnings"]))

    def test_only_blank_labels_return_no_fields_with_warning(self):
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"):
            result = self.run_extraction([
                {"label": " ", "value_status": "blank", "source_block_indexes": [0]}
            ])
        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertIn("항목명이 비어", result["form_extraction_warnings"][0])

    def test_unknown_source_block_is_reported_without_creating_fields(self):
        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="WARNING"
        ):
            result = self.run_extraction(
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
        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertEqual(result["form_fields"], [])
        self.assertIn("1페이지", result["form_extraction_warnings"][0])
        self.assertIn("회사명", result["form_extraction_warnings"][0])
        self.assertIn("확인 필요", result["form_extraction_warnings"][0])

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

    def test_hwpx_table_coordinates_are_not_assumed_to_be_native(self):
        self.state["selected_form"]["name"] = "application.hwpx"
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [["Company", ""]]},
            source_locator={"section_index": 0, "table_index_in_section": 0},
        )
        result = self.run_extraction([{
            "label": "Company", "value_status": "blank",
            "source_block_indexes": [0], "target_block_index": 0,
            "target_row": 0, "target_column": 1,
        }])
        self.assertIsNone(result["form_fields"][0]["fill_target"])

    def test_exact_duplicate_form_items_are_merged_after_coordinate_validation(self):
        self.state["selected_form"]["name"] = "application.docx"
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [["Company", ""]]},
            source_locator={"table_index": 0},
        )
        duplicate = {
            "label": "Company",
            "writing_rules": [],
            "required": True,
            "value_status": "blank",
            "source_block_indexes": [0],
            "target_block_index": 0,
            "target_row": 0,
            "target_column": 1,
        }
        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="INFO"
        ) as captured:
            result = self.run_extraction([duplicate, duplicate.copy()])
        self.assertEqual(len(result["form_fields"]), 1)
        self.assertIn("draft_form_structure_duplicates_merged", "\n".join(captured.output))

    def test_pdf_table_coordinates_are_not_pdf_form_fields(self):
        self.state["selected_form"]["name"] = "application.pdf"
        self.state["form_blocks"][0].update(
            block_type="table", table_data={"rows": [["Company", ""]]},
            source_locator={"table_index": 0},
        )
        result = self.run_extraction([{
            "label": "Company", "value_status": "blank",
            "source_block_indexes": [0], "target_block_index": 0,
            "target_row": 0, "target_column": 1,
        }])
        self.assertIsNone(result["form_fields"][0]["fill_target"])

    def test_marker_from_another_fragment_or_repeated_marker_is_skipped(self):
        field = {
            "label": "Name", "value_status": "blank",
            "source_block_indexes": [0], "target_block_index": 0,
            "target_marker": "____",
        }
        for content in (
            "\n".join(["first"] * 8 + ["Name: ____"]),
            "Name: ____\nOther: ____",
        ):
            with self.subTest(content=content), self.assertLogs(
                "app.services.llm.ljh.doc_draft_workflow", level="ERROR"
            ):
                self.state["form_blocks"][0]["content"] = content
                result = self.run_extraction([field])
                self.assertEqual(result["form_field_extraction_status"], "no_fields")
                self.assertTrue(result["form_extraction_warnings"])

    def test_row_mismatch_retry_skips_only_unverified_and_conflicting_rows(self):
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [[f"label {index}", ""] for index in range(7)]},
        )
        real_client = httpx.Client
        requests = []

        def field(label, row, column):
            return {
                "label": label, "value_status": "blank", "source_block_indexes": [0],
                "target_block_index": 0, "target_row": row, "target_column": column,
            }

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
            offset = block["row_offset"]
            requests.append(offset)
            fields = (
                [field("safe", 1, 1), field("uncertain", 5, None)]
                if offset == 0 else [field("conflicting", 5, 1), field("other", 6, 1)]
            )
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps({"fields": fields})}
            })

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch("app.services.llm.ljh.doc_draft_workflow.httpx.Client", side_effect=client_factory):
            result = extract_form_fields_node(self.state)
        self.assertEqual(requests, [0, 0, 3])
        self.assertEqual([field["field_label"] for field in result["form_fields"]], ["safe", "other"])
        self.assertTrue(any("uncertain" in warning for warning in result["form_extraction_warnings"]))
        self.assertTrue(any("conflicting" in warning for warning in result["form_extraction_warnings"]))

    def test_row_mismatch_retry_accepts_corrected_coordinate(self):
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [[f"label {index}", ""] for index in range(7)]},
        )
        real_client = httpx.Client
        requests = []

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
            offset = block["row_offset"]
            requests.append(offset)
            row = (5 if len(requests) == 1 else 1) if offset == 0 else 6
            fields = [{
                "label": "first" if offset == 0 else "last",
                "value_status": "blank", "source_block_indexes": [0],
                "target_block_index": 0, "target_row": row, "target_column": 1,
            }]
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps({"fields": fields})}
            })

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="ERROR"), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch("app.services.llm.ljh.doc_draft_workflow.httpx.Client", side_effect=client_factory):
            result = extract_form_fields_node(self.state)
        self.assertEqual(requests, [0, 0, 3])
        self.assertEqual(
            [field["fill_target"]["row"] for field in result["form_fields"]], [1, 6]
        )
        self.assertEqual(result["form_extraction_warnings"], [])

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

    def test_single_oversized_block_is_reported_without_model_call(self):
        self.state["form_blocks"][0]["content"] = "설명 " * 1000
        self.llm.context = 4096

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch("app.services.llm.ljh.doc_draft_workflow.httpx.Client") as client:
            result = extract_form_fields_node(self.state)

        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertIn("입력이 분석 한도를 초과", result["form_extraction_warnings"][0])
        client.assert_not_called()

    def test_oversized_table_row_is_excluded_without_model_call(self):
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [["설명 " * 1000, "", "회사명", ""]]},
        )
        self.llm.context = 4096

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
        ) as client:
            result = extract_form_fields_node(self.state)

        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertIn("해당 행 전체", result["form_extraction_warnings"][0])
        client.assert_not_called()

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
                                        "label": "PRIVATE-LABEL",
                                        "writing_rules": [],
                                        "required": None,
                                        "value_status": "blank",
                                        "existing_value": None,
                                        "source_block_indexes": [0, 1, 987654321],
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

        self.assertEqual(len(requests), 4)
        self.assertEqual(result["form_fields"], [])
        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertEqual(len(result["form_extraction_warnings"]), 2)
        output = "\n".join(captured.output)
        self.assertIn("chunk=1/2", output)
        self.assertIn("block_indexes=[0]", output)
        self.assertIn("affected_field_count=1", output)
        self.assertIn("invalid_reference_count=2", output)
        self.assertIn("other_block_reference_count=1", output)
        self.assertIn("other_block_indexes=[1]", output)
        self.assertIn("unknown_reference_count=1", output)
        self.assertIn("local_index_reference_count=0", output)
        self.assertIn("retry_count=1 retry_limit=1", output)
        self.assertNotIn("PRIVATE-LABEL", output)
        self.assertNotIn("987654321", output)

    def test_invalid_source_retries_only_the_failed_chunk(self):
        self.state["form_blocks"] = [
            {
                **self.state["form_blocks"][0],
                "block_id": uuid4(),
                "block_index": index,
                "content": f"항목 {index}: " + "설명 " * 500,
            }
            for index in range(2)
        ]
        self.llm.context = 4096
        requests = []
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            requests.append(payload)
            prompt = payload["messages"][1]["content"]
            block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
            index = block["block_index"]
            field = {
                "label": f"항목 {index}",
                "writing_rules": [],
                "required": None,
                "value_status": "blank",
                "existing_value": None,
                "source_block_indexes": [0 if len(requests) == 2 else index],
            }
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "message": {"content": json.dumps({"fields": [field]})},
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

        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[1]["messages"][1], requests[2]["messages"][1])
        self.assertNotIn("이전 응답", requests[1]["messages"][0]["content"])
        self.assertIn("[1]", requests[2]["messages"][0]["content"])
        self.assertEqual(
            [field["field_label"] for field in result["form_fields"]],
            ["항목 0", "항목 1"],
        )
        self.assertEqual(result["form_extraction_warnings"], [])
        self.assertEqual(
            [field["sources"][0].block_id for field in result["form_fields"]],
            [block["block_id"] for block in self.state["form_blocks"]],
        )
        self.assertIn("chunk=2/2", "\n".join(captured.output))

    def test_failed_chunk_is_quarantined_and_other_blocks_are_kept(self):
        self.llm.context = 4096
        first = self.state["form_blocks"][0]
        self.state["form_blocks"] = [
            {
                **first,
                "block_index": 0,
                "content": "\n".join(f"항목 {i} " + "가" * 390 for i in range(17)),
            },
            {
                **first,
                "block_id": uuid4(),
                "block_index": 1,
                "page_number": 2,
                "content": "정상 항목 " + "나" * 1500,
            },
        ]
        requests = []
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            requests.append(payload)
            blocks = json.loads(
                payload["messages"][1]["content"].split("신청서 블록:\n", 1)[1]
            )["blocks"]
            indexes = sorted({block["block_index"] for block in blocks})
            enum = payload["format"]["$defs"]["ParsedFormField"]["properties"]["source_block_indexes"]["items"]["enum"]
            self.assertEqual(enum, indexes)
            self.assertEqual(len(indexes), 1)
            index = indexes[0]
            invalid = index == 0 and len(requests) >= 2
            field = {
                "label": "확인 필요 항목" if invalid else f"정상 항목 {index}",
                "source_block_indexes": [9 if invalid else index],
                "value_status": "blank",
            }
            return httpx.Response(200, json={
                "done": True,
                "message": {"content": json.dumps({"fields": [field]})},
            })

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = extract_form_fields_node(self.state)

        self.assertEqual(len(requests), 4)
        self.assertIn("source_block_indexes에는 [0]에 있는", requests[2]["messages"][0]["content"])
        self.assertEqual([field["field_label"] for field in result["form_fields"]], ["정상 항목 1"])
        self.assertEqual(result["form_fields"][0]["sources"][0].block_id, self.state["form_blocks"][1]["block_id"])
        self.assertIn("확인 필요 항목", result["form_extraction_warnings"][0])
        self.assertIn("1페이지", result["form_extraction_warnings"][0])

    def test_unverified_target_cannot_be_filled_from_another_block(self):
        self.llm.context = 4096
        self.state["selected_form"]["fillable_fields"] = ["shared", "safe"]
        self.state["form_blocks"] = [
            {
                **self.state["form_blocks"][0],
                "block_id": uuid4(),
                "block_index": index,
                "content": f"항목 {index}: " + "설명 " * 500,
            }
            for index in range(2)
        ]
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            blocks = json.loads(
                payload["messages"][1]["content"].split("신청서 블록:\n", 1)[1]
            )["blocks"]
            index = blocks[0]["block_index"]
            fields = (
                [{"label": "미검증", "source_block_indexes": [9], "target_acro_field": "shared", "value_status": "blank"}]
                if index == 0 else [
                    {"label": "겹친 항목", "source_block_indexes": [1], "target_acro_field": "shared", "value_status": "blank"},
                    {"label": "안전한 항목", "source_block_indexes": [1], "target_acro_field": "safe", "value_status": "blank"},
                ]
            )
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps({"fields": fields})},
            })

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = extract_form_fields_node(self.state)

        self.assertEqual([field["field_label"] for field in result["form_fields"]], ["안전한 항목"])
        self.assertEqual(result["form_fields"][0]["fill_target"]["name"], "safe")
        self.assertTrue(any("겹친 항목" in warning for warning in result["form_extraction_warnings"]))

    def test_retry_cannot_silently_drop_a_previously_unverified_field(self):
        requests = []
        real_client = httpx.Client

        def respond(request):
            requests.append(request)
            fields = (
                [{"label": "회사명", "source_block_indexes": [9], "value_status": "blank"}]
                if len(requests) == 1 else []
            )
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps({"fields": fields})},
            })

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING") as logs, patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = extract_form_fields_node(self.state)

        self.assertEqual(len(requests), 2)
        self.assertEqual(result["form_fields"], [])
        self.assertIn("회사명", result["form_extraction_warnings"][0])
        self.assertIn("draft_form_structure_retry_omitted", "\n".join(logs.output))

    def test_truncated_source_retry_reports_the_unverified_field(self):
        requests = []
        real_client = httpx.Client

        def respond(request):
            requests.append(request)
            if len(requests) == 1:
                body = {"done": True, "message": {"content": json.dumps({"fields": [
                    {"label": "회사명", "source_block_indexes": [9], "value_status": "blank"},
                ]})}}
            else:
                body = {"done": True, "done_reason": "length", "message": {"content": "{"}}
            return httpx.Response(200, json=body)

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = extract_form_fields_node(self.state)

        self.assertEqual(len(requests), 2)
        self.assertEqual(result["form_fields"], [])
        self.assertIn("회사명", result["form_extraction_warnings"][0])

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

    def test_output_limited_model_response_reports_unreadable_block(self):
        self.llm.context = 4096
        private_value = "PRIVATE-CONTENT"
        self.state["form_blocks"][0]["content"] = private_value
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
        ) as captured:
            result = self.run_extraction([field], done_reason="length")

        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertIn("출력 한도에서 잘려", result["form_extraction_warnings"][0])
        output = "\n".join(captured.output)
        self.assertIn("refinement_depth=0 stop_reason=unsplittable", output)
        self.assertIn('"block_type": "paragraph"', output)
        self.assertIn('"line_count": 1', output)
        self.assertIn(f'"content_characters": {len(private_value)}', output)
        self.assertNotIn(private_value, output)

    def test_output_limited_table_logs_structure_without_cell_contents(self):
        private_value = "PRIVATE-CELL"
        self.state["form_blocks"][0].update(
            block_type="table",
            content=private_value,
            table_data={"rows": [[private_value]]},
        )
        self.state["context"] = AgentContext(
            user_id=uuid4(),
            announcement_id="test-announcement",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="ERROR"
        ) as captured:
            result = self.run_extraction([], done_reason="length")

        self.assertIn("해당 행 전체", result["form_extraction_warnings"][0])
        output = "\n".join(captured.output)
        self.assertIn("stop_reason=unsplittable", output)
        self.assertIn('"block_type": "table"', output)
        self.assertIn('"row_offset": 0', output)
        self.assertIn('"row_count": 1', output)
        self.assertIn('"max_column_count": 1', output)
        self.assertNotIn(private_value, output)

    def test_single_cell_output_retry_preserves_source_retry_and_position(self):
        row = ["", "회사명", "대표자", "", "주소", "", "비고"]
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [row]},
            source_locator={"table_index": 0},
        )
        self.llm.context = 4096
        requests = []
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
            limit = payload["options"]["num_predict"]
            start = block.get("column_start", 0)
            end = block.get("column_end", len(row))
            requests.append((start, end, limit, payload))
            limited = end - start > 1 or (start == 0 and limit == 512)
            fields = []
            if start == 0 and end == 1 and not limited:
                source = 0 if "이전 응답" in payload["messages"][0]["content"] else 9
                fields = [
                    {
                        "label": "회사명",
                        "writing_rules": [],
                        "required": None,
                        "value_status": "blank",
                        "existing_value": None,
                        "source_block_indexes": [source],
                        "target_block_index": 0,
                        "target_row": 0,
                        "target_column": 0,
                    }
                ]
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "length" if limited else "stop",
                    "prompt_eval_count": 500,
                    "eval_count": limit if limited else 50,
                    "message": {"content": json.dumps({"fields": fields})},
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

        cell_requests = [request for request in requests if request[:2] == (0, 1)]
        self.assertEqual([request[2] for request in cell_requests], [512, 1024, 1024])
        self.assertEqual(
            cell_requests[0][3]["messages"][1], cell_requests[1][3]["messages"][1]
        )
        self.assertIn("이전 응답", cell_requests[2][3]["messages"][0]["content"])
        self.assertTrue(
            all(request[2] == 512 for request in requests if request[:2] != (0, 1))
        )
        field = result["form_fields"][0]
        self.assertEqual(field["field_label"], "회사명")
        self.assertEqual(
            (field["fill_target"]["row"], field["fill_target"]["column"]), (0, 0)
        )
        output = "\n".join(captured.output)
        self.assertIn("draft_form_structure_output_retry", output)
        self.assertIn("previous_max_output_tokens=512 retry_max_output_tokens=1024", output)
        self.assertIn("draft_form_structure_source_mismatch", output)

    def test_single_cell_output_retry_stops_after_second_limit(self):
        self.llm.context = 4096
        self.state["form_blocks"][0]["content"] = "PRIVATE-CONTENT"
        limits = []
        real_client = httpx.Client

        def respond(request):
            limit = json.loads(request.content)["options"]["num_predict"]
            limits.append(limit)
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "length",
                    "prompt_eval_count": 500,
                    "eval_count": limit,
                    "message": {"content": "PRIVATE-RESPONSE"},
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

        self.assertEqual(limits, [512, 1024])
        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertIn("출력 한도에서 잘려", result["form_extraction_warnings"][0])
        output = "\n".join(captured.output)
        self.assertIn("retry_stop=retry_exhausted", output)
        self.assertIn("max_output_tokens=1024", output)
        self.assertNotIn("PRIVATE-CONTENT", output)
        self.assertNotIn("PRIVATE-RESPONSE", output)

    def test_output_retry_requires_verified_context_capacity(self):
        real_client = httpx.Client
        for context, output_limit, prompt_tokens, expected_stop in (
            (2048, 512, None, "prompt_tokens_unavailable"),
            (2048, 512, 1500, "insufficient_context"),
            (4096, 2048, 500, "retry_cap_reached"),
        ):
            with self.subTest(expected_stop=expected_stop):
                self.llm.context = context
                self.llm.max_output_tokens = output_limit
                requests = []

                def respond(request):
                    requests.append(request)
                    return httpx.Response(
                        200,
                        json={
                            "done": True,
                            "done_reason": "length",
                            "prompt_eval_count": prompt_tokens,
                            "message": {"content": '{"fields":['},
                        },
                    )

                def client_factory(**kwargs):
                    return real_client(**kwargs, transport=httpx.MockTransport(respond))

                with self.assertLogs(
                    "app.services.llm.ljh.doc_draft_workflow", level="ERROR"
                ) as captured, patch(
                    "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
                    return_value=self.llm,
                ), patch(
                    "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
                    side_effect=client_factory,
                ):
                    result = extract_form_fields_node(self.state)

                self.assertEqual(len(requests), 1)
                self.assertEqual(result["form_field_extraction_status"], "no_fields")
                self.assertTrue(result["form_extraction_warnings"])
                self.assertIn(f"retry_stop={expected_stop}", "\n".join(captured.output))

    def test_output_retry_is_limited_by_remaining_context(self):
        self.llm.context = 2048
        limits = []
        real_client = httpx.Client

        def respond(request):
            limit = json.loads(request.content)["options"]["num_predict"]
            limits.append(limit)
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "length" if len(limits) == 1 else "stop",
                    "prompt_eval_count": 1300,
                    "message": {"content": '{"fields":[]}'},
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

        self.assertEqual(limits, [512, 620])
        self.assertEqual(result["form_field_extraction_status"], "no_fields")

    def test_output_limited_single_row_splits_columns_with_bounded_context(self):
        row = ["회사명", "", "대표자", "", "주소", "", "비고"]
        rows = [["참고"] for _ in range(7)]
        rows[4] = row
        self.state["form_blocks"][0].update(
            block_type="table",
            content="table",
            table_data={"rows": rows},
            source_locator={"table_index": 0},
        )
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
            block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
            requests.append(block)
            row_offset = block["row_offset"]
            target_in_range = row_offset <= 4 < row_offset + len(block["rows"])
            start = block.get("column_start", 0)
            end = block.get("column_end", len(row))
            limited = target_in_range and (
                len(block["rows"]) > 1 or end - start > 2
            )
            fields = []
            if target_in_range and not limited:
                offset = block["column_offset"]
                self.assertEqual(
                    block["rows"][0],
                    row[max(0, start - 1):min(len(row), end + 1)],
                )
                self.assertEqual(offset, max(0, start - 1))
                fields = [
                    {
                        "label": row[column - 1],
                        "writing_rules": [],
                        "required": None,
                        "value_status": "blank",
                        "existing_value": None,
                        "source_block_indexes": [0],
                        "target_block_index": 0,
                        "target_row": 4,
                        "target_column": column,
                    }
                    for column in (1, 3, 5)
                    if start <= column < end
                ]
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "length" if limited else "stop",
                    "message": {"content": json.dumps({"fields": fields})},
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
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow._MAX_FORM_CHUNK_REFINEMENTS", 2
        ):
            result = extract_form_fields_node(self.state)

        fields = result["form_fields"]
        self.assertEqual(
            [field["field_label"] for field in fields], ["회사명", "대표자", "주소"]
        )
        self.assertEqual(
            [(field["fill_target"]["row"], field["fill_target"]["column"]) for field in fields],
            [(4, 1), (4, 3), (4, 5)],
        )
        column_requests = [block for block in requests if "column_start" in block]
        self.assertTrue(column_requests)
        self.assertTrue(all(
            block["rows"][0] == row[
                block["column_offset"]:min(len(row), block["column_end"] + 1)
            ]
            for block in column_requests
        ))
        self.assertTrue(
            any(block["column_start"] == 0 and block["column_end"] == 3 for block in column_requests)
        )

    def test_exhausted_column_quarantines_its_row_but_keeps_another_row(self):
        self.llm.context = 4096
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [["Good label", ""], ["", "Unsafe", *([""] * 22)]]},
            source_locator={"table_index": 0},
        )
        real_client = httpx.Client
        requests = []

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
            row = block["row_offset"]
            start = block.get("column_start", 0)
            end = block.get("column_end", 24)
            limit = payload["options"]["num_predict"]
            requests.append((row, start, end, limit))
            limited = len(block["rows"]) > 1 or (
                row == 1 and (end - start > 1 or start == 1)
            )
            fields = []
            if not limited and row == 0:
                fields = [
                    {"label": "Good label", "value_status": "blank",
                     "source_block_indexes": [0], "target_block_index": 0,
                     "target_row": 0, "target_column": 1},
                    {"label": "Unlocated", "value_status": "blank",
                     "source_block_indexes": [0]},
                ]
            elif not limited and row == 1 and start == 0:
                fields = [{
                    "label": "Unsafe", "value_status": "blank",
                    "source_block_indexes": [0], "target_block_index": 0,
                    "target_row": 1, "target_column": 0,
                }]
            return httpx.Response(200, json={
                "done": True, "done_reason": "length" if limited else "stop",
                "prompt_eval_count": 500, "eval_count": limit if limited else 50,
                "message": {"content": json.dumps({"fields": fields})},
            })

        def client_factory(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(respond))

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch("app.services.llm.ljh.doc_draft_workflow.httpx.Client", side_effect=client_factory):
            result = extract_form_fields_node(self.state)

        self.assertEqual([field["field_label"] for field in result["form_fields"]], ["Good label"])
        self.assertEqual(result["form_fields"][0]["fill_target"]["row"], 0)
        self.assertTrue(any("해당 행 전체" in item for item in result["form_extraction_warnings"]))
        self.assertTrue(any("Unlocated" in item for item in result["form_extraction_warnings"]))
        self.assertEqual([r[3] for r in requests if r[:3] == (1, 1, 2)], [512, 1024])
        self.assertFalse(any(row == 1 and start >= 2 for row, start, _, _ in requests))

    def test_column_fragment_rejects_fields_without_owned_cell(self):
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [["회사명", "", "대표자", ""]]},
        )
        self.state["context"] = AgentContext(
            user_id=uuid4(),
            announcement_id="test-announcement",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )
        real_client = httpx.Client

        for invalid_column in (None, 3):
            with self.subTest(invalid_column=invalid_column):
                def respond(request):
                    payload = json.loads(request.content)
                    prompt = payload["messages"][1]["content"]
                    block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
                    limited = "column_start" not in block
                    field = {
                        "label": "대표자",
                        "writing_rules": [],
                        "required": None,
                        "value_status": "blank",
                        "existing_value": None,
                        "source_block_indexes": [0],
                        "target_block_index": 0,
                        "target_row": 0,
                        "target_column": invalid_column,
                    }
                    return httpx.Response(
                        200,
                        json={
                            "done": True,
                            "done_reason": "length" if limited else "stop",
                            "message": {"content": json.dumps({"fields": [field]})},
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

                self.assertEqual(result["form_field_extraction_status"], "no_fields")
                self.assertTrue(result["form_extraction_warnings"])
                output = "\n".join(captured.output)
                self.assertIn("draft_form_structure_target_mismatch", output)
                self.assertIn("target_kind=column", output)
                self.assertNotIn("대표자", output)

    def test_table_row_outside_refined_chunk_logs_safe_target_diagnostics(self):
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [[f"PRIVATE-CELL-{index}", ""] for index in range(7)]},
        )
        self.state["context"] = AgentContext(
            user_id=uuid4(),
            announcement_id="test-announcement",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="ERROR"
        ) as captured, patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ):
            result = self.run_extraction(
                [
                    {
                        "label": "PRIVATE-LABEL",
                        "writing_rules": [],
                        "required": None,
                        "value_status": "blank",
                        "existing_value": None,
                        "source_block_indexes": [0],
                        "target_block_index": 0,
                        "target_row": 6,
                        "target_column": 1,
                    }
                ]
            )

        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertTrue(result["form_extraction_warnings"])
        output = "\n".join(captured.output)
        self.assertIn("draft_form_structure_target_mismatch", output)
        self.assertIn("target_kind=row", output)
        self.assertIn("target_row=6", output)
        self.assertIn('"start": 0, "end": 3', output)
        self.assertNotIn("PRIVATE-CELL", output)
        self.assertNotIn("PRIVATE-LABEL", output)

    def test_table_fragment_schema_restricts_rows_to_original_fragment(self):
        self.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [["label", ""] for _ in range(7)]},
        )
        schemas = []
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
            row_schema = payload["format"]["$defs"]["ParsedFormField"]["properties"]["target_row"]
            schemas.append((block["row_numbers"], row_schema["enum"]))
            return httpx.Response(200, json={
                "done": True, "message": {"content": '{"fields": []}'},
            })

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            extract_form_fields_node(self.state)
        self.assertEqual(schemas, [([0, 1, 2], [0, 1, 2, None]), ([3, 4, 5, 6], [3, 4, 5, 6, None])])

    def test_output_limited_logs_when_refinement_limit_is_reached(self):
        self.state["form_blocks"] = [
            {
                **self.state["form_blocks"][0],
                "block_index": index,
                "content": "\n".join(f"line {line}" for line in range(8)),
            }
            for index in range(4)
        ]
        self.state["context"] = AgentContext(
            user_id=uuid4(),
            announcement_id="test-announcement",
            conversation_id=uuid4(),
            request_id=uuid4(),
        )

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="ERROR"
        ) as captured:
            result = self.run_extraction([], done_reason="length")

        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        output = "\n".join(captured.output)
        self.assertIn("refinement_depth=4 stop_reason=refinement_limit", output)
        self.assertIn('"line_count": 2', output)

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


class FormFieldDeduplicationTests(unittest.TestCase):
    def field(self, *, label="Company", row=0, source=1, rules=None):
        return ParsedFormField(
            label=label,
            writing_rules=rules or [],
            value_status="blank",
            source_block_indexes=[source],
            target_block_index=source,
            target_row=row,
            target_column=1,
        )

    def test_merges_exact_duplicates_but_preserves_same_label_at_distinct_cells(self):
        fields = [
            self.field(source=1),
            self.field(source=1),
            self.field(source=1, row=1),
        ]
        result, warnings, duplicates = _deduplicate_form_fields(fields)
        self.assertEqual(len(result), 2)
        self.assertEqual(duplicates, 1)
        self.assertEqual(warnings, [])
        self.assertEqual(
            [(field.target_row, field.label) for field in result],
            [(0, "Company"), (1, "Company")],
        )

    def test_drops_all_conflicting_fields_at_the_same_target(self):
        result, warnings, duplicates = _deduplicate_form_fields([
            self.field(label="Company"),
            self.field(label="Representative"),
        ])
        self.assertEqual(result, [])
        self.assertEqual(duplicates, 0)
        self.assertEqual(len(warnings), 1)
        self.assertIn("모두 제외", warnings[0])

    def test_does_not_merge_unlocated_fields(self):
        first = ParsedFormField(
            label="Other", value_status="blank", source_block_indexes=[1]
        )
        result, warnings, duplicates = _deduplicate_form_fields([first, first])
        self.assertEqual(len(result), 2)
        self.assertEqual(warnings, [])
        self.assertEqual(duplicates, 0)


class DraftGenerationBatchTests(unittest.TestCase):
    def setUp(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        self.context = helper.state["context"]
        self.llm = helper.llm
        self.source = ToolSource(
            document_id=helper.document_id,
            version_id=helper.version_id,
            block_id=helper.block_id,
            page_number=1,
            excerpt="Verified evidence",
            source_type="template",
        )

    def fields_state(self, count):
        fields = [
            {
                "field_key": f"field_{index + 1:03d}",
                "field_label": f"Field {index:03d}",
                "position": index,
                "writing_rules": [],
                "required": None,
                "value_status": "blank",
                "existing_value": None,
                "fill_target": {"kind": "pdf_acro_field", "name": f"f{index}"},
                "sources": [self.source],
            }
            for index in range(count)
        ]
        return {
            "context": self.context,
            "form_fields": fields,
            "field_evidence": [[self.source.model_copy(update={
                "source_type": "applicant",
                "excerpt": f"Field {index:03d}: Draft for Field {index:03d}\nField {index:03d}: generated {index}",
            })] for index in range(count)],
        }

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "1"})
    def test_consent_and_signature_are_never_generated_or_filled(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        state = self.fields_state(4)
        labels = ["회사명", "개인정보 수집 및 이용 동의", "대표자 서명", "담당자"]
        for index, field in enumerate(state["form_fields"]):
            field["field_label"] = labels[index]
            field["fill_target"] = {
                "kind": "table_cell", "row": index, "column": 1,
                "source_locator": {"table_index": 0}, "slot_kind": "blank",
            }
        state["form_fields"][3]["fill_target"].update(
            slot_kind="inline", cells=[{"row": 3, "column": 1, "text": "담당자: (      ) (서명)"}],
            blank_index=0,
        )
        real_client = httpx.Client
        sent = []

        def respond(request):
            fields = json.loads(json.loads(request.content)["messages"][1]["content"])["fields"]
            sent.extend(field["label"] for field in fields)
            return httpx.Response(200, json={"done": True, "message": {"content": json.dumps({
                "sections": [{"content": "가나다", "evidence_indexes": []} for _ in fields],
            }, ensure_ascii=False)}})

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = generate_grounded_sections_node(state)
        self.assertEqual(sent, ["회사명"])
        self.assertEqual([s["position"] for s in result["sections"]], list(range(4)))
        for section in result["sections"][1:]:
            self.assertEqual(section["content"], "")
            self.assertIsNone(section["fill_target"])
            self.assertTrue(section["missing_information"])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "form.docx"
            document = DocxDocument()
            table = document.add_table(rows=4, cols=2)
            table.cell(3, 1).text = "담당자: (      ) (서명)"
            document.save(path)
            sections = [{**s, "sources": [source.model_dump(mode="json") for source in s["sources"]]}
                        for s in result["sections"]]
            payload, _, _, _, applied = render_draft_file(path, "Draft", sections)
            rendered = DocxDocument(BytesIO(payload))
            self.assertEqual(applied, 1)
            self.assertEqual(rendered.tables[0].cell(0, 1).text, "가나다")
            self.assertEqual(rendered.tables[0].cell(3, 1).text, "담당자: (      ) (서명)")
            sections[2].update(
                status="user_edited", content="홍길동",
                fill_target=sections[2]["original_fill_target"],
            )
            edited, _, _, _, applied = render_draft_file(path, "Draft", sections)
            self.assertEqual(applied, 2)
            self.assertEqual(DocxDocument(BytesIO(edited)).tables[0].cell(2, 1).text, "홍길동")

    def test_manual_detection_uses_choices_and_labels_not_unrelated_fields(self):
        from app.services.llm.ljh.doc_draft_workflow import _requires_manual_consent_or_signature

        state = self.fields_state(5)
        fields = state["form_fields"]
        fields[0]["field_label"] = "대표자명"
        fields[1]["field_label"] = "동의어"
        fields[2]["field_label"] = "선택"
        fields[2]["fill_target"] = {"kind": "table_cell", "options": ["동의함", "동의하지 않음"]}
        fields[3]["field_label"] = "name"
        fields[3]["fill_target"] = {"kind": "pdf_acro_field", "name": "applicant_signature"}
        fields[4]["field_label"] = "서   명"
        self.assertEqual([_requires_manual_consent_or_signature(field) for field in fields],
                         [False, False, True, True, True])

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "1"})
    @patch("app.services.llm.ljh.doc_draft_workflow._grounded_content", side_effect=AssertionError("unexpected evidence verification"))
    @patch("app.services.llm.ljh.doc_draft_workflow._recover_labeled_value", side_effect=AssertionError("unexpected evidence recovery"))
    def test_experimental_fill_keeps_unverified_values_and_review_warnings(self, _recover, _grounded):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        state = self.fields_state(5)
        for index, field in enumerate(state["form_fields"]):
            field["fill_target"] = {
                "kind": "table_cell", "row": index, "column": 1,
                "source_locator": {"table_index": 0}, "slot_kind": "blank",
            }
        state["form_fields"][3]["field_label"] = "기관명"
        state["field_evidence"] = [
            [], [], [self.source.model_copy(update={"source_type": "applicant", "excerpt": "다른 항목: 다른 값"})],
            [self.source.model_copy(update={"source_type": "applicant", "excerpt": text})
             for text in ("기관명: 가람", "기관명: 누리")],
            [],
        ]
        state["form_fields"][4]["fill_target"].update(
            slot_kind="choice", options=["예", "아니오"],
            cells=[{"row": 4, "column": 1, "text": "□예 □아니오"}],
        )
        values = ["제안 0", "제안 1", "제안 2", "제안 3", "없는 선택지"]
        refs = [[], [99], [0], [0], []]
        real_client = httpx.Client

        def respond(request):
            fields = json.loads(json.loads(request.content)["messages"][1]["content"])["fields"]
            positions = [3 if field["label"] == "기관명" else int(field["label"].split()[-1]) for field in fields]
            return httpx.Response(200, json={"done": True, "message": {"content": json.dumps({
                "sections": [{"content": values[i], "evidence_indexes": refs[i]} for i in positions],
            }, ensure_ascii=False)}})

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            sections = generate_grounded_sections_node(state)["sections"]

        for index in range(4):
            self.assertEqual(sections[index]["content"], values[index])
            self.assertTrue(sections[index]["allow_unverified"])
            self.assertIsNotNone(sections[index]["fill_target"])
            self.assertEqual(sections[index]["status"], "needs_input")
            self.assertNotEqual(sections[index]["verification_status"], "passed")
        self.assertEqual(sections[1]["sources"], [])
        self.assertIn("근거 번호", sections[1]["missing_information"][0])
        self.assertEqual(sections[3]["verification_status"], "not_checked")
        self.assertTrue(all(not section["sources"] for section in sections))
        self.assertFalse(sections[4]["allow_unverified"])
        self.assertIsNone(sections[4]["fill_target"])

        with TemporaryDirectory() as directory:
            template = Path(directory) / "form.docx"
            document = DocxDocument()
            table = document.add_table(rows=5, cols=2)
            table.cell(4, 1).text = "□예 □아니오"
            document.save(template)
            original = template.read_bytes()
            saved_sections = [
                {**section, "sources": [source.model_dump(mode="json") for source in section["sources"]]}
                for section in sections
            ]
            payload, _, _, _, applied = render_draft_file(template, "Draft", saved_sections)
            rendered = DocxDocument(BytesIO(payload))
            self.assertEqual(applied, 4)
            self.assertEqual([rendered.tables[0].cell(i, 1).text for i in range(4)], values[:4])
            self.assertEqual(rendered.tables[0].cell(4, 1).text, "□예 □아니오")
            self.assertEqual(template.read_bytes(), original)
            table.cell(0, 1).text = "기존 값"
            document.save(template)
            payload, _, _, _, applied = render_draft_file(template, "Draft", saved_sections)
            self.assertEqual(applied, 3)
            self.assertEqual(DocxDocument(BytesIO(payload)).tables[0].cell(0, 1).text, "기존 값")

    def test_evidence_search_uses_local_field_context_instead_of_form_title(self):
        from app.services.llm.ljh.doc_draft_workflow import _evidence_query

        field = self.fields_state(1)["form_fields"][0]
        field["field_label"] = "<서식1> > 기업정보 > 기업명"
        field["label_path"] = ["<서식1>", "기업정보", "기업명"]
        self.assertEqual(_evidence_query(field), "기업정보 기업명")
        field["label_path"] = ["담당자 정보", "성명"]
        self.assertEqual(_evidence_query(field), "담당자 정보 성명")

    def test_empty_query_is_skipped_while_other_field_is_searched_and_generated(self):
        from unittest.mock import MagicMock
        from app.services.llm.ljh.doc_draft_workflow import retrieve_evidence_node

        state = self.fields_state(2)
        state["form_fields"][0]["field_label"] = " \t"
        state["form_fields"][0]["writing_rules"] = [" ", "\n"]
        state["selected_form"] = {"version_id": uuid4()}
        db = MagicMock()
        db.execute.return_value.all.return_value = []
        session = MagicMock()
        session.__enter__.return_value = db
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"), patch(
            "app.database.get_session_factory", return_value=lambda: session
        ), patch("app.services.llm.ljh.doc_draft_workflow._require_current_scope",
            return_value=SimpleNamespace(id=uuid4())
        ), patch("app.services.summary_embedding.embed_summary",
            return_value={"embedding": [0.1], "dimensions": 1}
        ) as embed:
            retrieved = retrieve_evidence_node(state)
        self.assertEqual(retrieved["field_evidence"][0], [])
        self.assertEqual(embed.call_count, 1)
        self.assertEqual(embed.call_args.args[0], "Field 001")

        state.update(retrieved)
        state["field_evidence"][1] = self.fields_state(2)["field_evidence"][1]
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            prompt = json.loads(payload["messages"][1]["content"])
            self.assertEqual([field["label"] for field in prompt["fields"]], ["Field 001"])
            return httpx.Response(200, json={"done": True, "message": {
                "content": json.dumps({"sections": [{
                    "content": "generated 1", "evidence_indexes": [0],
                }]})
            }})

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = generate_grounded_sections_node(state)
        blank, valid = result["sections"]
        self.assertEqual(blank["content"], "")
        self.assertIsNone(blank["fill_target"])
        self.assertIn("항목명과 작성 규칙이 비어", blank["missing_information"][0])
        self.assertEqual(valid["content"], "generated 1")
        self.assertIn(blank["missing_information"][0], result["missing_information"])

    def test_all_empty_queries_do_not_invoke_generation_model(self):
        state = self.fields_state(1)
        state["form_fields"][0]["field_label"] = " "
        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm") as get_llm:
            result = generate_grounded_sections_node(state)
        get_llm.assert_not_called()
        self.assertEqual(result["sections"][0]["status"], "needs_input")
        self.assertIn("항목명과 작성 규칙이 비어", result["missing_information"][0])

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_more_than_100_fields_are_generated_in_ordered_batches(self):
        real_client = httpx.Client
        batch_sizes = []

        def respond(request):
            payload = json.loads(request.content)
            input_fields = json.loads(payload["messages"][1]["content"])["fields"]
            batch_sizes.append(len(input_fields))
            self.assertLessEqual(
                payload["format"]["properties"]["sections"]["maxItems"], 4
            )
            # 항목 수만큼 정확히 답하도록 최소·최대 개수가 모두 묶음 크기여야 합니다(빈 배열 방지).
            sections_schema = payload["format"]["properties"]["sections"]
            self.assertEqual(sections_schema["minItems"], len(input_fields))
            self.assertEqual(sections_schema["maxItems"], len(input_fields))
            generated = {
                "sections": [
                    {
                        "content": f"Draft for {field['label']}",
                        "missing_information": [],
                        "evidence_indexes": [0],
                    }
                    for field in input_fields
                ]
            }
            return httpx.Response(200, json={
                "done": True,
                "message": {"content": json.dumps(generated)},
            })

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ):
            result = generate_grounded_sections_node(self.fields_state(101))

        self.assertEqual(len(result["sections"]), 101)
        self.assertEqual(sum(batch_sizes), 101)
        self.assertTrue(all(size <= 4 for size in batch_sizes))
        self.assertEqual(
            [section["content"] for section in result["sections"]],
            [f"Draft for Field {index:03d}" for index in range(101)],
        )
        self.assertEqual(result["missing_information"], [])

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_answers_are_placed_by_field_number_and_bad_numbers_split_the_batch(self):
        real_client = httpx.Client
        batches = []

        def respond(request):
            payload = json.loads(request.content)
            input_fields = json.loads(payload["messages"][1]["content"])["fields"]
            batches.append([field["label"] for field in input_fields])
            schema = payload["format"]["$defs"]["GeneratedSection"]
            # 번호를 내용보다 먼저, 묶음의 번호 범위 안에서만 쓰게 합니다.
            self.assertEqual(list(schema["properties"])[0], "field_number")
            self.assertEqual(schema["properties"]["field_number"]["enum"],
                             list(range(1, len(input_fields) + 1)))
            self.assertEqual([field["number"] for field in input_fields],
                             list(range(1, len(input_fields) + 1)))
            answers = [
                {"field_number": field["number"], "content": f"Draft for {field['label']}",
                 "evidence_label": field["label"], "evidence_indexes": [0]}
                for field in input_fields
            ]
            if len(input_fields) == 4:
                # 첫 묶음: 번호 2를 두 번 쓰고 1을 빠뜨린 답 → 어느 칸의 답인지 모름
                answers[0]["field_number"] = 2
            else:
                answers.reverse()  # 순서를 바꿔도 번호로 제자리에 들어가야 합니다.
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps({"sections": answers})},
            })

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = generate_grounded_sections_node(self.fields_state(4))

        self.assertEqual([len(batch) for batch in batches], [4, 2, 2])
        self.assertEqual(
            [section["content"] for section in result["sections"]],
            [f"Draft for Field {index:03d}" for index in range(4)],
        )

    def test_unusable_single_field_answer_skips_only_that_field_and_says_where(self):
        real_client = httpx.Client
        state = self.fields_state(5)
        state["form_fields"][2]["fill_target"] = {
            "kind": "table_cell", "row": 3, "column": 1,
            "source_locator": {"table_index": 0},
        }

        def respond(request):
            payload = json.loads(request.content)
            input_fields = json.loads(payload["messages"][1]["content"])["fields"]
            labels = [field["label"] for field in input_fields]
            # 3번째 항목(Field 002)에는 항상 형식에 맞지 않는 답을 줍니다.
            # temperature 0에서 같은 항목이 매번 같은 오류를 내는 상황을 흉내 낸 것입니다.
            if "Field 002" in labels:
                generated = {"sections": [{"content": 1}] * len(input_fields)}
            else:
                generated = {"sections": [
                    {"content": f"Draft for {label}", "missing_information": [],
                     "evidence_indexes": [0]}
                    for label in labels
                ]}
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps(generated)},
            })

        with patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ), self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING") as logs:
            result = generate_grounded_sections_node(state)

        contents = [section["content"] for section in result["sections"]]
        self.assertEqual(contents[2], "")
        self.assertEqual(
            [content for index, content in enumerate(contents) if index != 2],
            [f"Draft for Field {index:03d}" for index in (0, 1, 3, 4)],
        )
        skipped = result["sections"][2]
        self.assertIsNone(skipped["fill_target"])
        message = skipped["missing_information"][0]
        self.assertIn("Field 002", message)
        self.assertIn("직접 작성해 주세요", message)
        self.assertIn("양식의 3번째 항목", message)
        self.assertIn("표 4행 2열 칸", message)
        self.assertIn(message, result["missing_information"])
        log_text = "\n".join(logs.output)
        self.assertIn("draft_section_generation_field_skipped", log_text)
        # 로그에는 실패한 필드와 오류 종류만 남고 모델이 쓴 내용은 남지 않아야 합니다.
        self.assertIn("sections.0.content:string_type", log_text)

    def test_submit_ready_values_and_narrative_are_written_without_added_explanation(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        state = self.fields_state(2)
        state["form_fields"][0]["field_label"] = "소재지"
        state["form_fields"][1]["field_label"] = "사업 내용"
        state["form_fields"][1]["writing_rules"] = ["사업 내용을 문장으로 설명"]
        for index, field in enumerate(state["form_fields"]):
            field["fill_target"] = {
                "kind": "table_cell", "row": index, "column": 1,
                "source_locator": {"table_index": 0},
            }
        address = "부산광역시 가람구 샘빛로 42"
        narrative = "지역 농산물로 식품을 제조하고 유통합니다."
        state["field_evidence"] = [
            [self.source.model_copy(update={"source_type": "applicant", "excerpt": f"소재지: {address}"})],
            [self.source.model_copy(update={"source_type": "company", "excerpt": f"사업 내용: {narrative}"})],
        ]

        def respond(request):
            payload = json.loads(request.content)
            instruction = payload["messages"][0]["content"]
            self.assertIn("값만", instruction)
            self.assertIn("작성 과정을 안내하는 문장은 넣지 마세요", instruction)
            self.assertIn("작성 규칙에 맞는 본문만", instruction)
            return httpx.Response(200, json={
                "done": True,
                "message": {"content": json.dumps({"sections": [
                    {"content": address, "evidence_indexes": [0]},
                    {"content": narrative, "evidence_indexes": [0]},
                ]})},
            })

        real_client = httpx.Client
        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = generate_grounded_sections_node(state)

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            original = DocxDocument()
            original.add_table(rows=2, cols=2)
            original.save(template)
            sections = [
                {**section, "sources": [source.model_dump(mode="json") for source in section["sources"]]}
                for section in result["sections"]
            ]
            data, _, _, _, applied = render_draft_file(template, "Draft", sections)
        rendered = DocxDocument(BytesIO(data))
        self.assertEqual(applied, 2)
        self.assertEqual(rendered.tables[0].cell(0, 1).text, address)
        self.assertEqual(rendered.tables[0].cell(1, 1).text, narrative)

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_wrong_values_are_recovered_from_unambiguous_labeled_sources(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        state = self.fields_state(4)
        choices = ["온라인", "오프라인"]
        cases = [
            ("법인등록번호", "505-86-00000", "사업자등록번호"),
            ("홈페이지", "구운 곡물스낵", "주요 생산품"),
            ("소재지", "부산광역시", "주소"),
            ("희망 입점 채널", "오프라인", "희망 입점 채널"),
        ]
        excerpt = (
            "사업자등록번호 / 법인등록번호 | 505-86-00000 / 175111-0000000\n"
            "주요 생산품 | 구운 곡물스낵\n홈페이지 | https://example.com\n주소 | 부산광역시\n"
            "희망 입점 채널 | 온라인 ☑ / 오프라인 ☑"
        )
        for index, (label, _, _) in enumerate(cases):
            field = state["form_fields"][index]
            field["field_label"] = label
            field["fill_target"] = {
                "kind": "table_cell", "row": index, "column": 1,
                "source_locator": {"table_index": 0},
            }
            if label == "희망 입점 채널":
                field["fill_target"].update(slot_kind="choice", options=choices, cells=[])
            state["field_evidence"][index] = [self.source.model_copy(update={
                "source_type": "applicant", "excerpt": excerpt,
            })]
        by_label = {label: (value, evidence_label) for label, value, evidence_label in cases}
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            fields = json.loads(payload["messages"][1]["content"])["fields"]
            return httpx.Response(200, json={"done": True, "message": {
                "content": json.dumps({"sections": [
                    {"content": by_label[field["label"]][0],
                     "evidence_label": by_label[field["label"]][1], "evidence_indexes": [0]}
                    for field in fields
                ]}, ensure_ascii=False),
            }})

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs, patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            sections = generate_grounded_sections_node(state)["sections"]
        self.assertEqual([bool(section["fill_target"]) for section in sections], [True, True, True, False])
        self.assertEqual([section["status"] for section in sections], [
            "generated", "generated", "generated", "needs_input",
        ])
        recoveries = [record.getMessage() for record in logs.records
                      if "draft_diagnostic_recovery" in record.getMessage()]
        self.assertEqual(len(recoveries), 2)
        first = json.loads(recoveries[0].split(" data=", 1)[1])
        self.assertEqual(first["proposed_value"], "505-86-00000")
        self.assertEqual(first["recovered_value"], "175111-0000000")
        self.assertEqual(first["evidence_indexes"], [0])
        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            document = DocxDocument()
            document.add_table(rows=4, cols=2)
            document.save(template)
            serialized = [
                {**section, "sources": [source.model_dump(mode="json") for source in section["sources"]]}
                for section in sections
            ]
            data, _, _, _, applied = render_draft_file(template, "Draft", serialized)
        table = DocxDocument(BytesIO(data)).tables[0]
        self.assertEqual(applied, 3)
        self.assertEqual([table.cell(row, 1).text for row in range(4)], [
            "175111-0000000", "https://example.com", "부산광역시", "",
        ])

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_recovery_keeps_conflicts_and_explicit_missing_information_for_review(self):
        state = self.fields_state(2)
        state["form_fields"][0]["field_label"] = "기업명"
        state["form_fields"][1]["field_label"] = "법인등록번호"
        state["field_evidence"] = [
            [self.source.model_copy(update={"source_type": "applicant", "excerpt": text})
             for text in ("기업명 | 가나다", "기업명 | 다른회사")],
            [self.source.model_copy(update={
                "source_type": "applicant", "excerpt": "법인등록번호 | 175111-0000000",
            })],
        ]
        answers = {
            "기업명": {"content": "없는회사", "evidence_indexes": [0]},
            "법인등록번호": {
                "content": "", "evidence_indexes": [], "missing_information": ["직접 확인 필요"],
            },
        }
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            fields = json.loads(payload["messages"][1]["content"])["fields"]
            return httpx.Response(200, json={"done": True, "message": {
                "content": json.dumps({"sections": [answers[field["label"]] for field in fields]}),
            }})

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            sections = generate_grounded_sections_node(state)["sections"]
        self.assertIsNone(sections[0]["fill_target"])
        self.assertEqual(sections[0]["status"], "needs_input")
        self.assertEqual(sections[1]["content"], "")
        self.assertIn("직접 확인 필요", sections[1]["missing_information"])

    def test_missing_location_and_information_have_separate_review_categories(self):
        state = self.fields_state(1)
        state["form_fields"][0]["fill_target"] = None

        def respond(request):
            return httpx.Response(200, json={
                "done": True,
                "message": {"content": json.dumps({"sections": [{
                    "content": "", "evidence_indexes": [],
                    "missing_information": ["추가 확인 필요"],
                }]})},
            })

        real_client = httpx.Client
        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            section = generate_grounded_sections_node(state)["sections"][0]

        categories = {item["category"] for item in section["review_items"]}
        self.assertEqual(categories, {"information", "location"})
        self.assertEqual(
            {item["message"] for item in section["review_items"]},
            set(section["missing_information"]),
        )

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_synonyms_and_spacing_use_model_selection_but_require_complete_source_values(self):
        state = self.fields_state(6)
        cases = [
            ("소재지", "주소: 부산광역시 가람구 샘빛로 42", "부산광역시 가람구 샘빛로 42", "주소", "applicant"),
            ("생 산 품", "생산품: 가공식품", "가공식품", "", "company"),
            ("소재지", "주소: 부산광역시 가람구 샘빛로 42", "부산광역시 가람구", "주소", "applicant"),
            ("소재지", "담당자: 홍길동", "홍길동", "주소", "applicant"),
            ("소재지", "주소: 부산광역시 가람구 샘빛로 42", "부산광역시 가람구 샘빛로 42", "", "applicant"),
            ("소재지", "주소: 부산광역시", "부산광역시", "주소", "announcement"),
        ]
        for index, (label, excerpt, _, _, source_type) in enumerate(cases):
            state["form_fields"][index]["field_label"] = label
            state["field_evidence"][index] = [self.source.model_copy(update={
                "source_type": source_type, "excerpt": excerpt,
            })]
        next_case = iter(cases)
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            schema = payload["format"]["$defs"]["GeneratedSection"]
            self.assertIn("evidence_label", schema["required"])
            self.assertIn("evidence_indexes", schema["required"])
            self.assertEqual(schema["properties"]["evidence_indexes"]["items"]["enum"], [0])
            fields = json.loads(payload["messages"][1]["content"])["fields"]
            return httpx.Response(200, json={"done": True, "message": {
                "content": json.dumps({"sections": [
                    {"content": value, "evidence_label": evidence_label, "evidence_indexes": [0]}
                    for _, _, value, evidence_label, _ in (next(next_case) for _ in fields)
                ]}),
            }})

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            sections = generate_grounded_sections_node(state)["sections"]

        # 항목명과 근거 라벨의 안전한 유의어는 모델 라벨이 없어도 통과합니다.
        self.assertEqual([section["content"] for section in sections][:2], [
            "부산광역시 가람구 샘빛로 42", "가공식품",
        ])
        self.assertTrue(all(section["fill_target"] for section in sections[:2]))
        self.assertIsNotNone(sections[4]["fill_target"])
        # 잘린 값은 원문에서 완전한 값으로 복구합니다.
        self.assertEqual(sections[2]["content"], "부산광역시 가람구 샘빛로 42")
        self.assertIsNotNone(sections[2]["fill_target"])
        # 다른 라벨(담당자)의 값과 공고문 근거는 탈락합니다.
        # 탈락한 내용은 사용자가 확인할 수 있게 DB에 남지만 파일 위치는 비워 파일에는 넣지 않습니다.
        for section in (sections[3], sections[5]):
            self.assertEqual(section["review_items"][0]["category"], "evidence")
            self.assertIsNone(section["fill_target"])
            self.assertEqual(section["status"], "needs_input")

    def test_company_summary_uses_original_paragraph_as_evidence(self):
        from unittest.mock import MagicMock
        from app.services.llm.ljh.doc_draft_workflow import retrieve_evidence_node

        state = self.fields_state(1)
        state["form_fields"][0]["sources"] = []
        state["selected_form"] = {"version_id": uuid4()}
        state["company_summary_ready_for_draft"] = True
        paragraph_id, document_id, version_id, block_id = (uuid4() for _ in range(4))
        original_text = "주소: 원본주소\n" + "x" * 550
        db = MagicMock()
        db.execute.side_effect = [
            SimpleNamespace(all=lambda: []),
            SimpleNamespace(first=lambda: (document_id, version_id, block_id, 1, original_text)),
        ]
        session = MagicMock()
        session.__enter__.return_value = db
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs, patch(
            "app.database.get_session_factory", return_value=lambda: session
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow._require_current_scope",
            return_value=SimpleNamespace(id=uuid4()),
        ), patch("app.services.summary_embedding.embed_summary", return_value={
            "embedding": [0.1], "dimensions": 1,
        }), patch("app.services.company_information_service.search_units", return_value={
            "items": [{"content": "주소: 요약주소", "sourceRefs": [{"paragraph_id": str(paragraph_id)}]}],
        }):
            sources = retrieve_evidence_node(state)["field_evidence"][0]
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].excerpt, original_text[:500])
        self.assertEqual(sources[0].block_id, block_id)
        entry = next(record.getMessage() for record in logs.records
                     if "draft_evidence_retrieved" in record.getMessage())
        self.assertIn("field_position=0", entry)
        self.assertIn("company_search=ok", entry)
        self.assertIn("company_result_count=1", entry)
        self.assertIn("company_count=1", entry)
        self.assertNotIn("원본주소", entry)
        source_entry = next(record.getMessage() for record in logs.records
                            if "draft_diagnostic_source" in record.getMessage())
        diagnostic = json.loads(source_entry.split(" data=", 1)[1])
        self.assertEqual(diagnostic["original_text"], original_text)
        self.assertEqual(diagnostic["paragraph_id"], str(paragraph_id))
        self.assertEqual(diagnostic["source"]["excerpt"], original_text[:500])
        self.assertNotIn("요약주소", source_entry)

    def test_applicant_retrieval_logs_full_original_paragraph(self):
        from unittest.mock import MagicMock
        from app.services.llm.ljh.doc_draft_workflow import retrieve_evidence_node

        state = self.fields_state(1)
        state["form_fields"][0]["sources"] = []
        state["selected_form"] = {"version_id": uuid4()}
        document_id, version_id, paragraph_id, block_id = (uuid4() for _ in range(4))
        original_text = "업체명: 예시\n" + "x" * 550
        row = (
            SimpleNamespace(id=document_id, source_type="user_upload"),
            SimpleNamespace(id=version_id),
            SimpleNamespace(id=paragraph_id, content=original_text),
            SimpleNamespace(),
            SimpleNamespace(id=block_id, page_number=1),
        )
        db = MagicMock()
        db.execute.return_value.all.return_value = [row]
        session = MagicMock()
        session.__enter__.return_value = db
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs, patch(
            "app.database.get_session_factory", return_value=lambda: session
        ), patch("app.services.llm.ljh.doc_draft_workflow._require_current_scope",
            return_value=SimpleNamespace(id=uuid4())
        ), patch("app.services.summary_embedding.embed_summary",
            return_value={"embedding": [0.1], "dimensions": 1}
        ):
            sources = retrieve_evidence_node(state)["field_evidence"][0]
        entry = next(record.getMessage() for record in logs.records
                     if "draft_diagnostic_source" in record.getMessage())
        diagnostic = json.loads(entry.split(" data=", 1)[1])
        self.assertEqual(diagnostic["original_text"], original_text)
        self.assertEqual(diagnostic["paragraph_id"], str(paragraph_id))
        self.assertEqual(diagnostic["source"]["source_type"], "applicant")
        self.assertEqual(diagnostic["source"]["excerpt"], sources[0].excerpt)

    def test_company_retrieval_rejects_selected_form_and_accepts_all_other_refs(self):
        from unittest.mock import MagicMock
        from app.services.llm.ljh.doc_draft_workflow import retrieve_evidence_node

        state = self.fields_state(1)
        state["form_fields"][0]["sources"] = []
        form_version, other_version = uuid4(), uuid4()
        state["selected_form"] = {"version_id": form_version}
        state["company_summary_ready_for_draft"] = True
        refs = [{"paragraph_id": str(uuid4())} for _ in range(3)]
        db = MagicMock()
        db.execute.side_effect = [
            SimpleNamespace(all=lambda: []),
            SimpleNamespace(first=lambda: (uuid4(), form_version, uuid4(), 1, "form")),
            SimpleNamespace(first=lambda: (uuid4(), other_version, uuid4(), 1, "a")),
            SimpleNamespace(first=lambda: (uuid4(), other_version, uuid4(), 1, "b")),
        ]
        session = MagicMock()
        session.__enter__.return_value = db
        with patch("app.database.get_session_factory", return_value=lambda: session), patch(
            "app.services.llm.ljh.doc_draft_workflow._require_current_scope",
            return_value=SimpleNamespace(id=uuid4()),
        ), patch("app.services.summary_embedding.embed_summary", return_value={
            "embedding": [0.1], "dimensions": 1,
        }), patch("app.services.company_information_service.search_units", return_value={
            "items": [{"sourceRefs": refs}],
        }) as search:
            sources = retrieve_evidence_node(state)["field_evidence"][0]
        self.assertEqual([source.excerpt for source in sources], ["a", "b"])
        self.assertEqual(search.call_args.kwargs["exclude_source_version_id"], form_version)

    def test_generation_does_not_use_form_misclassified_as_company_evidence(self):
        state = self.fields_state(1)
        state["selected_form"] = {"version_id": self.source.version_id}
        state["field_evidence"][0] = [self.source.model_copy(update={
            "source_type": "company", "excerpt": "Field 000: form value",
        })]
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            field = json.loads(payload["messages"][1]["content"])["fields"][0]
            self.assertEqual(field["evidence"], [])
            return httpx.Response(200, json={"done": True, "message": {
                "content": json.dumps({"sections": [{"content": "", "evidence_indexes": []}]}),
            }})

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            section = generate_grounded_sections_node(state)["sections"][0]
        self.assertEqual(section["content"], "")
        self.assertEqual(section["sources"], [])

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_company_candidates_are_presented_before_other_applicant_candidates(self):
        state = self.fields_state(1)
        applicant = self.source.model_copy(update={
            "version_id": uuid4(), "source_type": "applicant", "excerpt": "Field 000: applicant",
        })
        company = self.source.model_copy(update={
            "version_id": uuid4(), "source_type": "company",
            "excerpt": "Field 000: company\n" + "x" * 320,
        })
        state["field_evidence"] = [[applicant, self.source, company]]
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            field = json.loads(payload["messages"][1]["content"])["fields"][0]
            self.assertEqual(field["evidence"], [company.excerpt[:300], applicant.excerpt])
            return httpx.Response(200, json={"done": True, "message": {
                "content": json.dumps({"sections": [{
                    "content": "company", "evidence_indexes": [0],
                }]}),
            }})

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs, patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            section = generate_grounded_sections_node(state)["sections"][0]
        self.assertEqual(section["content"], "company")
        self.assertEqual(section["sources"], [company])
        entry = next(record.getMessage() for record in logs.records
                     if "draft_diagnostic_evidence" in record.getMessage())
        self.assertIn("field_position=0", entry)
        candidates = json.loads(entry.split(" data=", 1)[1])["candidates"]
        self.assertEqual([candidate["index"] for candidate in candidates], [0, 1])
        self.assertEqual([candidate["source_type"] for candidate in candidates], ["company", "applicant"])
        self.assertEqual([candidate["excerpt"] for candidate in candidates], [company.excerpt, applicant.excerpt])
        self.assertEqual(candidates[0]["version_id"], str(company.version_id))
        self.assertEqual(candidates[0]["block_id"], str(company.block_id))

    def test_company_search_error_is_distinguishable_from_no_results(self):
        from fastapi import HTTPException
        from unittest.mock import MagicMock
        from app.services.llm.ljh.doc_draft_workflow import retrieve_evidence_node

        state = self.fields_state(1)
        state["selected_form"] = {"version_id": uuid4()}
        state["company_summary_ready_for_draft"] = True
        db = MagicMock()
        db.execute.return_value.all.return_value = []
        session = MagicMock()
        session.__enter__.return_value = db
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs, patch(
            "app.database.get_session_factory", return_value=lambda: session
        ), patch("app.services.llm.ljh.doc_draft_workflow._require_current_scope",
            return_value=SimpleNamespace(id=uuid4())
        ), patch("app.services.summary_embedding.embed_summary",
            return_value={"embedding": [0.1], "dimensions": 1}
        ), patch("app.services.company_information_service.search_units",
            side_effect=HTTPException(status_code=409, detail="private error")
        ):
            retrieve_evidence_node(state)
        entry = "\n".join(logs.output)
        self.assertIn("draft_company_evidence_search_failed", entry)
        self.assertIn("status_code=409", entry)
        self.assertIn("company_search=http_error", entry)
        self.assertNotIn("private error", entry)

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_generation_logs_distinguish_empty_output_and_failed_verification(self):
        state = self.fields_state(2)
        state["form_fields"][0]["field_label"] = "private label"
        state["form_fields"][1]["field_label"] = "another private label"
        state["field_evidence"] = [[self.source.model_copy(update={
            "source_type": "applicant", "excerpt": "private source",
        })] for _ in range(2)]
        real_client = httpx.Client

        def respond(_request):
            return httpx.Response(200, json={"done": True, "message": {
                "content": json.dumps({"sections": [
                    {"content": "", "evidence_indexes": []},
                    {"content": "private value", "evidence_indexes": [0]},
                ]}),
            }})

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs, patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch("app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond))
        ):
            result = generate_grounded_sections_node(state)
        # 검증에서 떨어진 내용도 DB에는 남기되(사용자 확인용), 파일 위치는 비워 파일에는 넣지 않습니다.
        self.assertEqual([section["content"] for section in result["sections"]], ["", "private value"])
        self.assertIsNone(result["sections"][1]["fill_target"])
        self.assertEqual(result["sections"][1]["status"], "needs_input")
        entries = [record.getMessage() for record in logs.records]
        first = next(x for x in entries if "draft_section_model_result" in x and "field_position=0" in x)
        second = next(x for x in entries if "draft_section_verified" in x and "field_position=1" in x)
        self.assertIn("evidence_count=1 selected_count=0", first)
        self.assertIn("content_present=False", first)
        self.assertIn("verification=failed", second)
        self.assertIn("content_accepted=False", second)
        self.assertNotIn("private", first)
        self.assertNotIn("private", second)
        proposals = [entry for entry in entries if "draft_diagnostic_proposal" in entry]
        self.assertEqual(len(proposals), 2)
        diagnostic = json.loads(proposals[1].split(" data=", 1)[1])
        self.assertEqual(diagnostic["proposed_value"], "private value")
        self.assertEqual(diagnostic["evidence_indexes"], [0])
        self.assertEqual(diagnostic["evidence_source_types"], ["applicant"])
        self.assertNotIn("private source", "\n".join(proposals))
        evidence = [entry for entry in entries if "draft_diagnostic_evidence" in entry]
        self.assertEqual(len(evidence), 2)
        self.assertEqual(
            json.loads(evidence[1].split(" data=", 1)[1])["candidates"][0]["excerpt"],
            "private source",
        )

    def test_file_render_log_reports_positions_values_and_applied_count(self):
        import hashlib
        from tempfile import TemporaryDirectory
        from unittest.mock import MagicMock
        from app.services.llm.ljh.doc_draft_persistence import create_draft_file_node

        preparation_id, version_id = uuid4(), uuid4()
        draft = SimpleNamespace(
            preparation_id=preparation_id, form_version_id=version_id,
            title="private title", output_document_id=None, revision=1,
        )
        version = SimpleNamespace(
            id=version_id, document_id=uuid4(), is_current=True,
            storage_key="private key", sha256="checksum",
        )
        db = MagicMock()
        db.scalar.return_value = draft
        db.get.side_effect = [version, SimpleNamespace()]
        session = MagicMock()
        session.__enter__.return_value = db
        sections = [
            {"fill_target": {"kind": "table_cell"}, "content": ""},
            {"fill_target": {"kind": "table_cell"}, "content": "private value"},
            {"fill_target": None, "content": "private value"},
        ]
        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            template.write_bytes(b"fixture")
            with patch(
                "app.database.get_session_factory", return_value=lambda: session
            ), patch("app.services.notice_store.storage_path", return_value=template), patch(
                "app.services.llm.ljh.doc_draft_persistence._require_current_scope",
                return_value=SimpleNamespace(id=preparation_id),
            ), patch("app.services.llm.ljh.doc_draft_persistence.render_draft_file",
                return_value=(b"", "", ".docx", "application/test", 0)
            ) as render:
                with self.assertRaises(ToolFailure) as error:
                    create_draft_file_node(self.context, uuid4(), sections)
                self.assertEqual(error.exception.result.error.code, "revision_conflict")
                render.assert_not_called()
                version.sha256 = hashlib.sha256(b"fixture").hexdigest()
                db.get.side_effect = [version, SimpleNamespace()]
                with self.assertLogs("app.services.llm.ljh.doc_draft_persistence", level="INFO") as logs:
                    result = create_draft_file_node(self.context, uuid4(), sections)
        self.assertIsNone(result["output_document_id"])
        entry = "\n".join(logs.output)
        self.assertIn("section_count=3 target_count=2 content_count=2", entry)
        self.assertIn("target_with_content_count=1 applied_count=0", entry)
        self.assertNotIn("private", entry)

    def test_output_limited_batch_is_split_and_merged_in_order(self):
        real_client = httpx.Client
        batch_sizes = []

        def respond(request):
            payload = json.loads(request.content)
            input_fields = json.loads(payload["messages"][1]["content"])["fields"]
            batch_sizes.append(len(input_fields))
            if len(batch_sizes) == 1:
                return httpx.Response(200, json={
                    "done": True,
                    "done_reason": "length",
                    "message": {"content": '{"sections":['},
                })
            generated = {
                "sections": [
                    {
                        "content": f"Draft for {field['label']}",
                        "missing_information": [],
                        "evidence_indexes": [0],
                    }
                    for field in input_fields
                ]
            }
            return httpx.Response(200, json={
                "done": True,
                "message": {"content": json.dumps(generated)},
            })

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="WARNING"
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm",
            return_value=self.llm,
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ):
            result = generate_grounded_sections_node(self.fields_state(5))

        self.assertEqual(batch_sizes, [4, 2, 2, 1])
        self.assertEqual(
            [section["field_label"] for section in result["sections"]],
            [f"Field {index:03d}" for index in range(5)],
        )

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_invalid_evidence_skips_only_affected_items_across_batches(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        real_client = httpx.Client
        state = self.fields_state(5)
        state["field_evidence"][2] = []
        state["form_fields"][3]["value_status"] = "filled"
        state["form_fields"][3]["existing_value"] = "Existing value"
        for index, field in enumerate(state["form_fields"]):
            field["fill_target"] = {
                "kind": "table_cell", "row": index, "column": 1,
                "source_locator": {"table_index": 0},
            }
        returned_indexes = [[0], [0, 3], [0], [-1], [0]]

        def respond(request):
            payload = json.loads(request.content)
            prompt = json.loads(payload["messages"][1]["content"])
            sections = []
            for field in prompt["fields"]:
                index = int(field["label"].split()[-1])
                sections.append({
                    "content": f"generated {index}",
                    "evidence_indexes": returned_indexes[index],
                    "missing_information": [],
                })
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps({"sections": sections})},
            })

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="WARNING"
        ) as captured, patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ):
            result = generate_grounded_sections_node(state)

        sections = result["sections"]
        self.assertEqual([section["position"] for section in sections], list(range(5)))
        for index in (1, 2, 3):
            self.assertEqual(sections[index]["content"], "")
            self.assertIsNone(sections[index]["fill_target"])
            self.assertEqual(sections[index]["sources"], [])
            self.assertEqual(sections[index]["status"], "needs_input")
            self.assertIn("근거 번호", sections[index]["missing_information"][0])
            self.assertIn(sections[index]["missing_information"][0], result["missing_information"])
            self.assertEqual(sections[index]["review_items"][0]["category"], "evidence")
        self.assertEqual(sections[0]["content"], "generated 0")
        self.assertEqual(sections[4]["content"], "generated 4")
        self.assertEqual(sections[4]["sources"], state["field_evidence"][4])
        self.assertEqual(len(result["missing_information"]), 3)
        self.assertEqual(len(captured.output), 3)
        self.assertTrue(all("draft_section_generation_evidence_mismatch" in entry for entry in captured.output))
        self.assertNotIn("generated", "\n".join(captured.output))

        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            original = DocxDocument()
            original.add_table(rows=5, cols=2)
            original.tables[0].cell(3, 1).text = "Existing value"
            original.save(template)
            saved_sections = [
                {**section, "sources": [source.model_dump(mode="json") for source in section["sources"]]}
                for section in sections
            ]
            data, _, _, _, applied = render_draft_file(template, "Draft", saved_sections)
        rendered = DocxDocument(BytesIO(data))
        self.assertEqual(applied, 2)
        self.assertEqual(
            [rendered.tables[0].cell(index, 1).text for index in range(5)],
            ["generated 0", "", "", "Existing value", "generated 4"],
        )

    @patch.dict(os.environ, {"DRAFT_ALLOW_UNVERIFIED_VALUES": "0"})
    def test_all_invalid_evidence_produces_no_filled_file(self):
        from docx import Document as DocxDocument
        from tempfile import TemporaryDirectory

        real_client = httpx.Client
        state = self.fields_state(1)
        state["form_fields"][0]["fill_target"] = {
            "kind": "table_cell", "row": 0, "column": 1,
            "source_locator": {"table_index": 0},
        }

        def respond(_request):
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps({
                    "sections": [{"content": "unverified", "evidence_indexes": [1]}]
                })},
            })

        with self.assertLogs(
            "app.services.llm.ljh.doc_draft_workflow", level="WARNING"
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm
        ), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(
                **kwargs, transport=httpx.MockTransport(respond)
            ),
        ):
            result = generate_grounded_sections_node(state)

        self.assertEqual(result["sections"][0]["content"], "")
        self.assertTrue(result["missing_information"])
        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.docx"
            original = DocxDocument()
            original.add_table(rows=1, cols=2)
            original.save(template)
            data, _, _, _, applied = render_draft_file(
                template, "Draft", result["sections"]
            )
        self.assertEqual(applied, 0)
        self.assertEqual(DocxDocument(BytesIO(data)).tables[0].cell(0, 1).text, "")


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


class DraftExtractionWarningTests(unittest.TestCase):
    def setUp(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        self.state = helper.state
        self.llm = helper.llm
        self.candidate = self.state["selected_form"]
        self.context = self.state["context"]
        self.warning = "신청서 1페이지 분석 구간: 항목 출처를 확인하지 못했습니다."
        self.source = ToolSource(
            document_id=helper.document_id,
            version_id=helper.version_id,
            block_id=helper.block_id,
            page_number=1,
        )
        self.field = {
            "field_key": "field_001",
            "field_label": "회사명",
            "position": 0,
            "writing_rules": [],
            "required": True,
            "value_status": "blank",
            "existing_value": None,
            "fill_target": {"kind": "pdf_acro_field", "name": "company"},
            "sources": [self.source],
        }

    def test_partial_warning_survives_generation_and_persistence(self):
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput
        from app.services.llm.ljh.doc_draft_tool import create_draft_handler

        extracted = {
            "form_field_extraction_status": "ready",
            "form_fields": [self.field],
            "form_extraction_warnings": [self.warning],
        }
        saved = {}

        def persist(context, state):
            saved.update(state)
            return {
                "draft_id": str(uuid4()),
                "revision": 1,
                "preparation_id": str(uuid4()),
                "form_document_id": str(self.candidate["document_id"]),
                "missing_information": state["missing_information"],
                "sections": [
                    {**section, "sources": [source.model_dump() for source in section["sources"]]}
                    for section in state["sections"]
                ],
            }

        def respond(request):
            return httpx.Response(200, json={
                "done": True,
                "message": {"content": json.dumps({"sections": [{
                    "content": "확인된 회사명",
                    "missing_information": [],
                    "evidence_indexes": [0],
                }]})},
            })

        real_client = httpx.Client
        with self.assertLogs("app.services.llm.ljh.doc_draft_tool", level="INFO") as stage_logs, patch(
            "app.services.llm.ljh.doc_draft_tool.authorize_and_inventory_node", return_value={
            "form_candidates": [self.candidate],
        }), patch("app.services.llm.ljh.doc_draft_tool.load_selected_form_node", return_value={
            "form_load_status": "ready", "selected_form": self.candidate,
        }), patch("app.services.llm.ljh.doc_draft_tool.extract_form_fields_node", return_value=extracted), patch(
            "app.services.llm.ljh.doc_draft_tool.retrieve_evidence_node",
            return_value={"field_evidence": [[self.source.model_copy(update={
                "document_id": uuid4(), "version_id": uuid4(),
                "source_type": "applicant", "excerpt": "회사명: 확인된 회사명",
            })]]},
        ), patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=self.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ), patch("app.services.llm.ljh.doc_draft_tool.persist_draft_node", side_effect=persist), patch(
            "app.services.llm.ljh.doc_draft_tool.create_draft_file_node",
            return_value={"output_document_id": str(uuid4()), "download_url": "/api/draft"},
        ):
            result = create_draft_handler(
                self.context, CreateDraftInput(form_document_id=self.candidate["document_id"])
            )

        self.assertEqual(result.status, "needs_input")
        self.assertIn(self.warning, result.missing_information)
        self.assertIn(self.warning, saved["missing_information"])
        self.assertEqual(saved["sections"][0]["content"], "확인된 회사명")
        self.assertEqual(result.data["download_url"], "/api/draft")
        for stage in ("inventory", "load_form", "extract_fields", "retrieve_evidence",
                      "generate", "persist_draft", "render_file"):
            self.assertIn(f"stage={stage} status=completed", "\n".join(stage_logs.output))
        from app.services.llm.ljh.doc_draft_tool import _review_groups
        groups = _review_groups(result.data["sections"], result.missing_information, None)
        self.assertEqual(groups[0]["category"], "analysis")
        self.assertEqual(groups[0]["items"][0]["message"], self.warning)

    def test_same_named_fields_keep_independent_review_details(self):
        from app.services.llm.ljh.doc_draft_tool import _review_groups

        sections = [
            {"field_label": "담당자", "missing_information": ["정보 확인"],
             "review_items": [{"category": "information", "message": "정보 확인"}]},
            {"field_label": "담당자", "missing_information": ["정보 확인"],
             "review_items": [{"category": "information", "message": "정보 확인"}]},
        ]
        groups = _review_groups(sections, ["정보 확인"], None)
        self.assertEqual(groups[0]["category"], "information")
        self.assertEqual(len(groups[0]["items"]), 2)

    def test_no_file_warning_does_not_claim_missing_location(self):
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput
        from app.services.llm.ljh.doc_draft_tool import create_draft_handler, _review_groups

        section = {
            "field_label": "회사명", "fill_target": self.field["fill_target"],
            "content": "", "sources": [], "missing_information": [], "review_items": [],
        }
        with patch("app.services.llm.ljh.doc_draft_tool.authorize_and_inventory_node", return_value={
            "form_candidates": [self.candidate],
        }), patch("app.services.llm.ljh.doc_draft_tool.load_selected_form_node", return_value={
            "form_load_status": "ready", "selected_form": self.candidate,
        }), patch("app.services.llm.ljh.doc_draft_tool.extract_form_fields_node", return_value={
            "form_field_extraction_status": "ready", "form_fields": [self.field],
        }), patch("app.services.llm.ljh.doc_draft_tool.retrieve_evidence_node", return_value={
            "field_evidence": [[]],
        }), patch("app.services.llm.ljh.doc_draft_tool.generate_grounded_sections_node", return_value={
            "sections": [section], "missing_information": [],
        }), patch("app.services.llm.ljh.doc_draft_tool.persist_draft_node", return_value={
            "draft_id": str(uuid4()), "revision": 1, "preparation_id": str(uuid4()),
            "form_document_id": str(self.candidate["document_id"]),
            "missing_information": [], "sections": [section],
        }), patch("app.services.llm.ljh.doc_draft_tool.create_draft_file_node", return_value={
            "output_document_id": None, "download_url": None,
        }):
            result = create_draft_handler(
                self.context, CreateDraftInput(form_document_id=self.candidate["document_id"])
            )
        warning = result.data["file_warning"]
        self.assertIn("자동으로 채울 수 있는 항목", warning)
        self.assertNotIn("위치", warning)
        self.assertEqual(_review_groups([section], [warning], warning)[0]["category"], "information")

    def test_all_unverified_fields_report_warning_without_claiming_no_form(self):
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput
        from app.services.llm.ljh.doc_draft_tool import create_draft_handler

        with patch("app.services.llm.ljh.doc_draft_tool.authorize_and_inventory_node", return_value={
            "form_candidates": [self.candidate],
        }), patch("app.services.llm.ljh.doc_draft_tool.load_selected_form_node", return_value={
            "form_load_status": "ready", "selected_form": self.candidate,
        }), patch("app.services.llm.ljh.doc_draft_tool.extract_form_fields_node", return_value={
            "form_field_extraction_status": "no_fields",
            "form_fields": [],
            "form_extraction_warnings": [self.warning],
        }), patch("app.services.llm.ljh.doc_draft_tool.persist_draft_node") as persist:
            result = create_draft_handler(
                self.context, CreateDraftInput(form_document_id=self.candidate["document_id"])
            )
        persist.assert_not_called()
        self.assertEqual(result.status, "needs_input")
        self.assertIn(self.warning, result.missing_information)
        self.assertIn("초안을 생성하지 않았습니다", result.missing_information[0])
        self.assertEqual(result.data["form_candidates"], [])

    def test_workflow_stage_timing_includes_failure_without_document_content(self):
        from app.services.llm.ljh.doc_draft_models import CreateDraftInput
        from app.services.llm.ljh.doc_draft_tool import create_draft_handler

        with self.assertLogs("app.services.llm.ljh.doc_draft_tool", level="INFO") as logs, patch(
            "app.services.llm.ljh.doc_draft_tool.authorize_and_inventory_node",
            side_effect=ToolFailure("unavailable", "secret document contents"),
        ):
            with self.assertRaises(ToolFailure):
                create_draft_handler(self.context, CreateDraftInput())
        output = "\n".join(logs.output)
        self.assertIn("stage=inventory", output)
        self.assertIn("status=failed", output)
        self.assertIn("elapsed_ms=", output)
        self.assertNotIn("secret document contents", output)

    def test_failed_model_call_timing_omits_request_and_response_contents(self):
        from app.services.llm.ljh.doc_draft_workflow import _draft_model_call

        payload = {"options": {"num_predict": 512}, "secret": "private request"}
        transport = httpx.MockTransport(
            lambda request: httpx.Response(503, text="private response", request=request)
        )
        with httpx.Client(base_url="http://ollama", transport=transport) as client:
            with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs:
                with self.assertRaises(httpx.HTTPStatusError):
                    _draft_model_call(
                        client, payload, request_id=self.context.request_id,
                        stage="form_extraction", unit="1/1",
                    )
        output = "\n".join(logs.output)
        self.assertIn("status=failed", output)
        self.assertIn("elapsed_ms=", output)
        self.assertNotIn("private request", output)
        self.assertNotIn("private response", output)


class NativeHancomCoordinatesTests(unittest.TestCase):
    @patch.dict(os.environ, {"DRAFT_FORM_SLOTS": "0"})
    def test_header_coordinates_resolve_to_unambiguous_blank_cells_below(self):
        from hwpx import HwpxDocument
        from app.services.llm.ljh.doc_draft_hancom import native_form_tables

        doc = HwpxDocument.new()
        table = doc.add_table(2, 2)
        table.cell(0, 0).set_text("회사명")
        table.cell(0, 1).set_text("대표자")
        output = BytesIO()
        doc.save_to_stream(output)
        tables, skipped = native_form_tables(output.getvalue(), ".hwpx")
        self.assertEqual(skipped, 0)
        source = tables[0]
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwpx"
        block_id = uuid4()
        helper.state["form_blocks"] = [{
            "block_id": block_id, "native_block_id": block_id, "block_index": 0,
            "page_number": None, "block_type": "table", "content": source["content"],
            "table_data": source["table_data"], "native_structure": source["structure"],
            "source_locator": {"section_index": 0, "table_index_in_section": 0},
        }]
        fields = [
            {"label": label, "value_status": "blank", "source_block_indexes": [0],
             "target_block_index": 0, "target_row": 0, "target_column": column}
            for column, label in enumerate(("회사명", "대표자"))
        ]
        result = helper.run_extraction(fields)
        self.assertEqual(
            [(field["fill_target"]["row"], field["fill_target"]["column"])
             for field in result["form_fields"]],
            [(1, 0), (1, 1)],
        )
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "form.hwpx"
            original = output.getvalue()
            path.write_bytes(original)
            content, _, _, _, applied = render_draft_file(path, "Draft", [
                {"field_label": field["field_label"], "content": value,
                 "fill_target": field["fill_target"], "value_status": "blank"}
                for field, value in zip(result["form_fields"], ("테스트 회사", "홍길동"))
            ])
            self.assertEqual(applied, 2)
            rendered = HwpxDocument.open(content)
            self.assertEqual(rendered.tables[0].cell(1, 0).text, "테스트 회사")
            self.assertEqual(rendered.tables[0].cell(1, 1).text, "홍길동")
            self.assertEqual(path.read_bytes(), original)

        fields[0]["label"] = "다른 이름"
        fields[1]["hierarchy_unclear"] = True
        result = helper.run_extraction(fields)
        self.assertTrue(all(field["fill_target"] is None for field in result["form_fields"]))

    def test_header_coordinate_recovery_rejects_ambiguous_table_shapes(self):
        from app.services.llm.ljh.doc_draft_workflow import _recover_header_cell_target

        field = ParsedFormField.model_validate({
            "label": "회사명", "value_status": "blank", "source_block_indexes": [0],
            "target_block_index": 0, "target_row": 0, "target_column": 0,
        })
        block = {
            "row_offset": 0, "rows": [["회사명", "대표자"], ["", ""]],
            "writable_cells": [[1, 0], [1, 1]],
            "_native_cells": [
                {"row": row, "column": column, "row_span": 1, "column_span": 1}
                for row in range(2) for column in range(2)
            ],
        }
        cases = [
            {**block, "rows": [["회사명", "회사명"], ["", ""]]},
            {**block, "rows": [["회사명", "대표자"], ["기존 값", ""]]},
            {**block, "writable_cells": [[1, 0]]},
            {**block, "ancestor_context": [{"cells": []}]},
            {**block, "column_start": 0, "column_end": 1},
            {**block, "_native_cells": [
                {**cell, "column_span": 2} if cell["row"] == 0 and cell["column"] == 0 else cell
                for cell in block["_native_cells"]
            ]},
        ]
        for ambiguous in cases:
            with self.subTest(block=ambiguous):
                self.assertIs(_recover_header_cell_target(field, [ambiguous]), field)

    def _nested_form(self):
        from hwpx import HwpxDocument
        from app.services.llm.ljh.doc_draft_hancom import native_form_tables

        doc = HwpxDocument.new()
        outer = doc.add_table(3, 3)
        outer.cell(0, 0).set_text("기업 정보")
        outer.merge_cells(0, 0, 2, 0)
        outer.cell(1, 1).set_text("업무 담당자")
        inner = outer.cell(1, 2).add_table(1, 2)
        inner.cell(0, 0).set_text("전화")
        output = BytesIO()
        doc.save_to_stream(output)
        data = output.getvalue()
        tables, skipped = native_form_tables(data, ".hwpx")
        self.assertEqual(skipped, 0)
        return data, tables

    def test_nested_structure_keeps_parent_and_merged_extent(self):
        _, tables = self._nested_form()
        outer, inner = (table["structure"] for table in tables)
        self.assertIsNone(outer["parent"])
        self.assertEqual(inner["parent"], {"table_index": 0, "row": 1, "column": 2})
        group = next(cell for cell in outer["cells"] if cell["text"] == "기업 정보")
        self.assertEqual((group["row_span"], group["column_span"]), (3, 1))

    def test_multiple_nesting_levels_keep_their_immediate_parent(self):
        from hwpx import HwpxDocument
        from app.services.llm.ljh.doc_draft_hancom import native_form_tables

        doc = HwpxDocument.new()
        outer = doc.add_table(1, 2)
        middle = outer.cell(0, 1).add_table(1, 2)
        middle.cell(0, 1).add_table(1, 2).cell(0, 0).set_text("전화")
        output = BytesIO()
        doc.save_to_stream(output)
        tables, skipped = native_form_tables(output.getvalue(), ".hwpx")
        self.assertEqual(skipped, 0)
        self.assertEqual(tables[1]["structure"]["parent"], {"table_index": 0, "row": 0, "column": 1})
        self.assertEqual(tables[2]["structure"]["parent"], {"table_index": 1, "row": 0, "column": 1})

    def test_split_fragment_includes_merged_heading_as_read_only_context(self):
        from app.services.llm.ljh.doc_draft_workflow import (
            _form_extraction_prompt, _form_prompt_block, _split_form_prompt_block,
        )

        _, tables = self._nested_form()
        outer = tables[0]
        block = _form_prompt_block({
            "block_id": uuid4(), "native_block_id": uuid4(), "block_index": 0,
            "page_number": None, "block_type": "table", "content": outer["content"],
            "table_data": outer["table_data"], "native_structure": outer["structure"],
            "source_locator": {},
        })
        later = _split_form_prompt_block(block)[1]
        prompt = _form_extraction_prompt([later], [])
        fragment = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
        self.assertIn("기업 정보", [cell["text"] for cell in fragment["context_cells"]])
        self.assertTrue(all(row >= 1 for row, _ in fragment["writable_cells"]))
        self.assertNotIn("_native_cells", fragment)

    def test_grounding_requires_values_to_match_the_form_field(self):
        from app.services.llm.ljh.doc_draft_workflow import _grounded_content

        def source(text):
            return ToolSource(document_id=uuid4(), version_id=uuid4(),
                              source_type="applicant", excerpt=text)

        evidence = [source(
            "주식회사 솔여울계측 | 2019년 설립 | 중소기업 | 제조업. 대표자는 이서진이며 "
            "해외영업팀장 정유림이 사업을 담당한다. 매출액 2400000000원, 수출액 360,000달러. "
            "양산 단계이며 HS 9025.19를 품목분류 검토 기준으로 사용한다."
        )]
        value_field = {"field_label": "대표자", "writing_rules": []}
        self.assertTrue(_grounded_content(value_field, "이서진", evidence, ""))
        self.assertFalse(_grounded_content(value_field, "2,400,000,000", evidence, ""))
        self.assertFalse(_grounded_content(value_field, "9025.19", evidence, ""))
        # 설명을 덧붙인 값, 근거에 없는 값, 다른 숫자의 일부는 탈락합니다.
        self.assertFalse(_grounded_content(value_field, "이서진이라는 근거가 있습니다", evidence, ""))
        self.assertFalse(_grounded_content(value_field, "김철수", evidence, ""))
        self.assertFalse(_grounded_content(value_field, "19", evidence, ""))
        self.assertFalse(_grounded_content(value_field, "24억", evidence, ""))

    def test_grounding_finds_values_split_by_pdf_line_breaks_and_rejects_echoed_labels(self):
        # PDF 원문은 낱말 중간에서 줄이 바뀝니다("대표자는 이⏎서진이며"). 이런 값도 찾아야 합니다.
        from app.services.llm.ljh.doc_draft_workflow import _grounded_content

        evidence = [ToolSource(
            document_id=uuid4(), version_id=uuid4(), source_type="applicant",
            excerpt=("주식회사 솔여울계측 | 2019년 설립 | 중소기업 | 제조업. 대표자는 이\n"
                     "서진이며 해외영업팀장 정유림이 사업을 담당한다.\n수출 희망 시장: 유럽\n"
                     "수출 희망 시장 조사를 진행한다."),
        )]
        value_field = {"field_label": "대표자", "writing_rules": []}
        self.assertTrue(_grounded_content(value_field, "이서진", evidence, ""))
        self.assertFalse(_grounded_content(value_field, "정유림", evidence, ""))
        # 항목명을 그대로 쓴 내용은 근거에 같은 글자가 있어도 탈락합니다.
        echo_field = {"field_label": "수출 희망 시장", "writing_rules": ["희망 시장을 기재"]}
        self.assertFalse(_grounded_content(echo_field, "수출 희망 시장", evidence, ""))
        # 낱말이 몇 개뿐인 내용은 문장 칸이어도 근거에 그대로 있어야 합니다.
        self.assertTrue(_grounded_content(echo_field, "유럽", evidence, ""))
        self.assertFalse(_grounded_content(echo_field, "북미 시장", evidence, ""))

    def test_grounding_checks_numbers_and_words_for_written_sentences(self):
        # 문장형 항목은 표현이 달라도 되지만, 숫자는 모두 근거에 있고 낱말 절반 이상이 근거에서 와야 합니다.
        from app.services.llm.ljh.doc_draft_workflow import _grounded_content

        evidence = [ToolSource(
            document_id=uuid4(), version_id=uuid4(), source_type="company",
            excerpt=("수출 필요성: 희망시장 선택은 유럽이며 우선 진출국은 독일이다. 기존 아시아 유통망에 더해 "
                     "독일 계측기 전문 유통사를 확보하려 한다. 1년 내 유럽 매출 30,000달러를 목표로 한다."),
        )]
        sentence_field = {"field_label": "수출 필요성", "writing_rules": ["진출 희망 지역을 기재"]}
        self.assertTrue(_grounded_content(
            sentence_field,
            "우선 진출국은 독일이며 기존 아시아 유통망에 더해 독일 계측기 전문 유통사를 확보하려 합니다.",
            evidence, "",
        ))
        self.assertTrue(_grounded_content(
            sentence_field, "1년 내 유럽 매출 30,000달러를 목표로 합니다.", evidence, "",
        ))
        # 근거에 없는 수치가 들어간 문장, 근거와 무관한 문장은 탈락합니다.
        self.assertFalse(_grounded_content(
            sentence_field, "1년 내 유럽 매출 50,000달러를 목표로 합니다.", evidence, "",
        ))
        self.assertFalse(_grounded_content(
            sentence_field, "북미 반도체 장비 시장의 급성장에 대응하기 위해 진출합니다.", evidence, "",
        ))

    def test_grounding_rejects_mismatched_labels_and_incomplete_choices(self):
        from app.services.llm.ljh.doc_draft_workflow import _grounded_content

        evidence = [ToolSource(
            document_id=uuid4(), version_id=uuid4(), source_type="applicant",
            excerpt=(
                "사업자등록번호 / 법인등록번호 | 505-86-00000 / 175111-0000000\n"
                "주요 생산품 | 구운 곡물스낵\n"
                "홈페이지 | https://example.com\n"
                "희망 입점 채널 | 온라인 ☑ / 오프라인 ☑"
            ),
        )]
        legal = {"field_label": "법인등록번호", "writing_rules": []}
        homepage = {"field_label": "홈페이지", "writing_rules": []}
        choice = {
            "field_label": "희망 입점 채널",
            "writing_rules": [],
            "fill_target": {"slot_kind": "choice", "options": ["온라인", "오프라인"]},
        }
        self.assertFalse(_grounded_content(legal, "505-86-00000", evidence, "사업자등록번호"))
        self.assertTrue(_grounded_content(legal, "175111-0000000", evidence, "법인등록번호"))
        self.assertFalse(_grounded_content(homepage, "구운 곡물스낵", evidence, "주요 생산품"))
        self.assertTrue(_grounded_content(homepage, "https://example.com", evidence, "홈페이지"))
        self.assertFalse(_grounded_content(choice, "오프라인", evidence, "희망 입점 채널"))
        self.assertTrue(_grounded_content(choice, "온라인, 오프라인", evidence, "희망 입점 채널"))
        prefix = "홈페이지 | https://example."
        value = "https://example." + "x" * (500 - len(prefix))
        truncated = evidence[0].model_copy(update={"excerpt": "홈페이지 | " + value})
        self.assertEqual(len(truncated.excerpt), 500)
        self.assertFalse(_grounded_content(homepage, value, [truncated], "홈페이지"))
        prose = evidence[0].model_copy(update={"excerpt": "홈페이지 https://example.com"})
        self.assertFalse(_grounded_content(homepage, "https://example", [prose], "홈페이지"))

    def test_recovery_requires_unambiguous_complete_labeled_values(self):
        from app.services.llm.ljh.doc_draft_workflow import _recover_labeled_value

        def source(excerpt):
            return ToolSource(document_id=uuid4(), version_id=uuid4(),
                              source_type="applicant", excerpt=excerpt)

        field = {
            "field_label": "기업명", "writing_rules": [],
            "fill_target": {"kind": "table_cell"},
        }
        same = [source("기업명 | 가나다"), source("회사명: 가나다")]
        self.assertEqual(_recover_labeled_value(field, same), ("가나다", [0, 1]))
        self.assertIsNone(_recover_labeled_value(field, [*same, source("기업명 | 다른회사")]))
        self.assertIsNone(_recover_labeled_value(field, [source("기업명 | 가나다\n회사명 | 다른회사")]))
        self.assertIsNone(_recover_labeled_value(field, [source("담당자 | 가나다")]))
        self.assertIsNone(_recover_labeled_value({**field, "fill_target": None}, same))
        self.assertIsNone(_recover_labeled_value({
            **field, "fill_target": {"slot_kind": "choice", "options": ["가나다"]},
        }, same))
        birthday = {**field, "field_label": "대표자생년월일"}
        self.assertEqual(_recover_labeled_value(
            birthday, [source("대표자명 / 생년월일 | 최은서 / 1984. 07. 19.")],
        ), ("1984. 07. 19.", [0]))
        self.assertIsNone(_recover_labeled_value(
            birthday, [source("담당자명 / 생년월일 | 최은서 / 1984. 07. 19.")],
        ))
        website = {**field, "field_label": "홈페이지"}
        self.assertIsNone(_recover_labeled_value(
            website, [source("홈페이지 | https://example.")],
        ))

    def test_hierarchical_label_uses_leaf_for_exact_evidence_check(self):
        from app.services.llm.ljh.doc_draft_workflow import _grounded_content

        source = ToolSource(
            document_id=uuid4(), version_id=uuid4(), source_type="company",
            excerpt="전화: 010-1234-5678",
        )
        field = {
            "field_label": "기업 정보 > 업무 담당자 > 전화",
            "label_path": ["기업 정보", "업무 담당자", "전화"],
        }
        self.assertTrue(_grounded_content(field, "010-1234-5678", [source], ""))
        self.assertFalse(_grounded_content(field, "010-1234", [source], ""))

    def test_nested_table_slots_get_parent_path_without_the_model_and_are_rendered(self):
        # 칸 구조를 아는 한글 표는 모델 없이 코드(form_slots)가 입력 자리와 이름을 정합니다.
        from tempfile import TemporaryDirectory
        from hwpx import HwpxDocument

        original, tables = self._nested_form()
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"] = []
        for index, table in enumerate(tables):
            block_id = uuid4()
            helper.state["form_blocks"].append({
                "block_id": block_id, "native_block_id": block_id, "block_index": index,
                "page_number": None, "block_type": "table", "content": table["content"],
                "table_data": table["table_data"], "native_structure": table["structure"],
                "source_locator": {"section_index": 0, "table_index_in_section": index},
            })
        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=AssertionError("표만 있는 양식은 모델을 부르지 않습니다"),
        ):
            result = extract_form_fields_node(helper.state)

        labels = [field["field_label"] for field in result["form_fields"]]
        self.assertIn("기업 정보 > 업무 담당자 > 전화", labels)
        # 속에 표가 든 칸은 빈 칸처럼 보여도 입력 자리가 아닙니다.
        self.assertNotIn("기업 정보 > 업무 담당자", labels)
        field = result["form_fields"][labels.index("기업 정보 > 업무 담당자 > 전화")]
        self.assertEqual(field["fill_target"]["source_locator"]["table_index_in_section"], 1)
        self.assertEqual((field["fill_target"]["row"], field["fill_target"]["column"]), (0, 1))
        with TemporaryDirectory() as directory:
            template = Path(directory) / "nested.hwpx"
            template.write_bytes(original)
            payload, _, _, _, applied = render_draft_file(template, "Draft", [{
                "field_label": field["field_label"], "content": "010-1234-5678",
                "fill_target": field["fill_target"], "value_status": "blank",
            }])
            self.assertEqual(applied, 1)
            document = HwpxDocument.open(payload)
            self.assertEqual(document.tables[0].cell(1, 2).tables[0].cell(0, 1).text, "010-1234-5678")

    @patch.dict("os.environ", {"DRAFT_FORM_SLOTS": "0"})
    def test_nested_hierarchy_reaches_model_and_validated_cell_is_rendered(self):
        # DRAFT_FORM_SLOTS=0이면 예전처럼 모델이 표를 읽습니다.
        from tempfile import TemporaryDirectory
        from hwpx import HwpxDocument

        original, tables = self._nested_form()
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.llm.context = 8192
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"] = []
        for index, table in enumerate(tables):
            block_id = uuid4()
            helper.state["form_blocks"].append({
                "block_id": block_id, "native_block_id": block_id, "block_index": index,
                "page_number": None, "block_type": "table", "content": table["content"],
                "table_data": table["table_data"], "native_structure": table["structure"],
                "source_locator": {"section_index": 0, "table_index_in_section": index},
            })
        real_client = httpx.Client
        seen_context = []

        def respond(request):
            payload = json.loads(request.content)
            blocks = json.loads(payload["messages"][1]["content"].split("신청서 블록:\n", 1)[1])["blocks"]
            nested = next((block for block in blocks if block["block_index"] == 1), None)
            if nested is None:
                fields = []
            else:
                seen_context.extend(
                    cell["text"] for ancestor in nested["ancestor_context"] for cell in ancestor["cells"]
                )
                fields = [{
                    "label": "전화", "label_path": ["기업 정보", "업무 담당자", "전화"],
                    "value_status": "blank", "source_block_indexes": [1],
                    "target_block_index": 1, "target_row": 0, "target_column": 1,
                }]
            return httpx.Response(200, json={
                "done": True, "message": {"content": json.dumps({"fields": fields}, ensure_ascii=False)},
            })

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            result = extract_form_fields_node(helper.state)

        self.assertIn("기업 정보", seen_context)
        self.assertIn("업무 담당자", seen_context)
        field = result["form_fields"][0]
        self.assertEqual(field["field_label"], "기업 정보 > 업무 담당자 > 전화")
        self.assertEqual(len(field["sources"]), 2)
        with TemporaryDirectory() as directory:
            template = Path(directory) / "nested.hwpx"
            template.write_bytes(original)
            payload, _, _, _, applied = render_draft_file(template, "Draft", [{
                "field_label": field["field_label"], "content": "010-1234-5678",
                "fill_target": field["fill_target"], "value_status": "blank",
            }])
            self.assertEqual(applied, 1)
            document = HwpxDocument.open(payload)
            self.assertEqual(document.tables[0].cell(1, 2).tables[0].cell(0, 1).text, "010-1234-5678")
            self.assertEqual(template.read_bytes(), original)

    @patch.dict("os.environ", {"DRAFT_FORM_SLOTS": "0"})
    def test_fabricated_hierarchy_is_rejected_and_unclear_hierarchy_is_not_filled(self):
        _, tables = self._nested_form()
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"] = []
        for index, table in enumerate(tables):
            block_id = uuid4()
            helper.state["form_blocks"].append({
                "block_id": block_id, "native_block_id": block_id, "block_index": index,
                "page_number": None, "block_type": "table", "content": table["content"],
                "table_data": table["table_data"], "native_structure": table["structure"],
                "source_locator": {"section_index": 0, "table_index_in_section": index},
            })
        field = {
            "label": "전화", "label_path": ["없는 부서", "전화"],
            "value_status": "blank", "source_block_indexes": [1],
            "target_block_index": 1, "target_row": 0, "target_column": 1,
        }
        real_client = httpx.Client

        def run_extraction():
            def respond(request):
                payload = json.loads(request.content)
                blocks = json.loads(payload["messages"][1]["content"].split("신청서 블록:\n", 1)[1])["blocks"]
                fields = [field] if any(block["block_index"] == 1 for block in blocks) else []
                return httpx.Response(200, json={
                    "done": True, "message": {"content": json.dumps({"fields": fields}, ensure_ascii=False)},
                })

            with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
                "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
                side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
            ):
                return extract_form_fields_node(helper.state)

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="ERROR"):
            result = run_extraction()
        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertTrue(result["form_extraction_warnings"])

        field["label_path"] = ["기업 정보", "업무 담당자", "전화"]
        field["hierarchy_unclear"] = True
        result = run_extraction()
        self.assertIsNone(result["form_fields"][0]["fill_target"])
        self.assertIn("상위 항목", result["form_extraction_warnings"][0])

        field.pop("hierarchy_unclear")
        field.pop("label_path")
        result = run_extraction()
        self.assertIsNone(result["form_fields"][0]["fill_target"])

        field["label_path"] = ["전화"]
        result = run_extraction()
        self.assertIsNone(result["form_fields"][0]["fill_target"])

        field["label_path"] = ["기업 정보", "업무 담당자", "전화"]
        field["value_status"] = "filled"
        field["existing_value"] = "기업 정보"
        result = run_extraction()
        self.assertEqual(result["form_fields"][0]["value_status"], "unclear")
        self.assertIsNone(result["form_fields"][0]["existing_value"])

    def test_native_table_field_keeps_native_source_and_writable_cell(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        native_id = uuid4()
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"][0].update(
            block_type="table",
            native_block_id=native_id,
            block_id=native_id,
            table_data={"rows": [["회사명", ""]], "writable_cells": [[0, 1]]},
            source_locator={"section_index": 0, "table_index_in_section": 2},
        )
        field = {
            "label": "회사명", "value_status": "blank",
            "source_block_indexes": [0], "target_block_index": 0,
            "target_row": 0, "target_column": 1,
        }
        result = helper.run_extraction([field])["form_fields"][0]
        self.assertEqual(result["fill_target"]["source_locator"]["table_index_in_section"], 2)
        self.assertIsNone(result["sources"][0].block_id)
        self.assertEqual(result["sources"][0].native_block_id, native_id)
        helper.state["form_blocks"][0]["table_data"]["writable_cells"] = []
        result = helper.run_extraction([field])["form_fields"][0]
        self.assertIsNone(result["fill_target"])

    def test_native_table_structure_markers_are_not_form_fields(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"][0].update(
            block_type="table", native_block_id=uuid4(),
            table_data={"rows": [["회사명", ""]], "writable_cells": [[0, 1]]},
        )
        field = {
            "label": "[입력 위치 확인 불가]", "value_status": "blank",
            "source_block_indexes": [0],
        }
        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"):
            result = helper.run_extraction([field])
        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertIn("표 구조 표식", result["form_extraction_warnings"][0])

    def test_native_prompt_limits_writable_cells_to_the_current_fragment(self):
        from app.services.llm.ljh.doc_draft_workflow import _form_extraction_prompt

        block = {
            "block_index": 1, "block_type": "table", "row_offset": 1,
            "rows": [["a", "", ""]], "column_start": 1, "column_end": 2,
            "writable_cells": [[0, 1], [1, 0], [1, 1], [1, 2], [2, 1]],
        }
        prompt = _form_extraction_prompt([block], [])
        data = json.loads(prompt.split("신청서 블록:\n", 1)[1])
        self.assertEqual(data["blocks"][0]["writable_cells"], [[1, 1]])
        self.assertEqual(data["blocks"][0]["column_offset"], 0)
        self.assertEqual(data["blocks"][0]["row_numbers"], [1])

    def test_native_table_schema_disallows_non_table_targets(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"][0].update(
            block_type="table", native_block_id=uuid4(),
            table_data={"rows": [["회사명", ""]], "writable_cells": [[0, 1]]},
        )
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            properties = payload["format"]["$defs"]["ParsedFormField"]["properties"]
            self.assertEqual(properties["target_row"]["enum"], [0, None])
            self.assertNotIn("target_marker", properties)
            self.assertNotIn("target_acro_field", properties)
            return httpx.Response(200, json={
                "done": True, "message": {"content": '{"fields": []}'},
            })

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            extract_form_fields_node(helper.state)

    def test_dense_native_chunk_gets_more_output_only_with_context_headroom(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"][0].update(
            block_type="table", native_block_id=uuid4(),
            table_data={
                "rows": [["회사명", "", "대표자", "", "주소", ""]],
                "writable_cells": [[0, 1], [0, 3], [0, 5]],
            },
        )
        real_client = httpx.Client
        limits = []

        def respond(request):
            payload = json.loads(request.content)
            limits.append(payload["options"]["num_predict"])
            return httpx.Response(200, json={
                "done": True, "done_reason": "stop",
                "prompt_eval_count": 123, "eval_count": 12,
                "load_duration": 2000000, "prompt_eval_duration": 3000000,
                "eval_duration": 4000000,
                "message": {"content": '{"fields": []}'},
            })

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ), self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="INFO") as logs:
            helper.llm.context = 8192
            extract_form_fields_node(helper.state)
            helper.llm.context = 2048
            extract_form_fields_node(helper.state)
            helper.llm.context = 8192
            helper.state["form_blocks"][0]["table_data"]["writable_cells"] = [[0, 1], [0, 3]]
            extract_form_fields_node(helper.state)

        self.assertEqual(limits, [1024, 512, 512])
        output = "\n".join(logs.output)
        self.assertIn("draft_model_call_finished", output)
        self.assertIn("stage=form_extraction", output)
        self.assertIn("load_ms=2.0", output)
        self.assertIn("prompt_eval_ms=3.0", output)
        self.assertIn("eval_ms=4.0", output)
        self.assertNotIn("회사명", output)

    def test_dense_native_chunk_avoids_truncated_retry_with_more_output(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"][0].update(
            block_type="table", native_block_id=uuid4(),
            table_data={
                "rows": [["회사명", "", "대표자", "", "주소", ""]],
                "writable_cells": [[0, 1], [0, 3], [0, 5]],
            },
            source_locator={"section_index": 0, "table_index_in_section": 0},
        )
        real_client = httpx.Client
        requests = []
        force_truncation = False

        def respond(request):
            payload = json.loads(request.content)
            block = json.loads(payload["messages"][1]["content"].split("신청서 블록:\n", 1)[1])["blocks"][0]
            requests.append(payload["options"]["num_predict"])
            if "column_start" not in block and (
                payload["options"]["num_predict"] == 512 or force_truncation
            ):
                return httpx.Response(200, json={
                    "done": True, "done_reason": "length",
                    "message": {"content": '{"fields": ['},
                })
            start, end = block.get("column_start", 0), block.get("column_end", 6)
            fields = [
                {"label": label, "value_status": "blank", "source_block_indexes": [0],
                 "target_block_index": 0, "target_row": 0, "target_column": column}
                for label, column in (("회사명", 1), ("대표자", 3), ("주소", 5))
                if start <= column < end
            ]
            return httpx.Response(200, json={
                "done": True, "done_reason": "stop",
                "message": {"content": json.dumps({"fields": fields}, ensure_ascii=False)},
            })

        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
        ):
            helper.llm.context = 8192
            optimized = extract_form_fields_node(helper.state)
            optimized_calls = len(requests)
            requests.clear()
            helper.llm.context = 2048
            with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"):
                baseline = extract_form_fields_node(helper.state)
            baseline_calls = len(requests)
            requests.clear()
            helper.llm.context = 8192
            force_truncation = True
            with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING"):
                truncated = extract_form_fields_node(helper.state)
            truncated_calls = len(requests)

        self.assertEqual((optimized_calls, baseline_calls, truncated_calls), (1, 3, 3))
        expected = [(field["field_label"], field["fill_target"]["column"]) for field in optimized["form_fields"]]
        for result in (baseline, truncated):
            self.assertEqual(
                [(field["field_label"], field["fill_target"]["column"]) for field in result["form_fields"]],
                expected,
            )

    def test_native_single_column_prompt_omits_distant_cells(self):
        from app.services.llm.ljh.doc_draft_workflow import _form_extraction_prompt

        row = [f"cell-{index}-" + "x" * 100 for index in range(24)]
        row[12] = ""
        block = {
            "block_index": 3, "block_type": "table", "row_offset": 6,
            "rows": [row], "column_start": 12, "column_end": 13,
            "writable_cells": [[6, 12], [6, 20]],
        }
        prompt = _form_extraction_prompt([block], [])
        fragment = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
        self.assertEqual(fragment["column_offset"], 11)
        self.assertEqual(fragment["rows"], [row[11:14]])
        self.assertEqual(fragment["writable_cells"], [[6, 12]])
        self.assertNotIn(row[0], prompt)
        self.assertNotIn(row[23], prompt)

    def test_large_input_row_splits_columns_without_mixing_other_blocks(self):
        from app.services.llm.ljh.doc_draft_workflow import (
            _chunk_form_prompt_blocks, _form_extraction_prompt,
        )

        row = [f"cell-{index}-" + "x" * 120 for index in range(24)]
        blocks = [
            {"block_index": 0, "block_type": "paragraph", "content": "other"},
            {"block_index": 3, "block_type": "table", "row_offset": 6, "rows": [row]},
        ]
        chunks, oversized = _chunk_form_prompt_blocks(blocks, [], 2200)
        self.assertEqual(oversized, [])
        fragments = [chunk[0] for chunk in chunks if "column_start" in chunk[0]]
        self.assertGreater(len(fragments), 1)
        self.assertTrue(all(len(chunk) == 1 for chunk in chunks if "column_start" in chunk[0]))
        self.assertTrue(all(len(_form_extraction_prompt(chunk, [])) <= 2200 for chunk in chunks))
        covered = [
            column for block in fragments
            for column in range(block["column_start"], block["column_end"])
        ]
        self.assertEqual(covered, list(range(24)))

    def test_column_fragment_rejects_label_outside_visible_context(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["form_blocks"][0].update(
            block_type="table",
            table_data={"rows": [[""] * 23 + ["Distant label"]]},
        )
        field = {
            "label": "Distant label", "writing_rules": [],
            "source_block_indexes": [0], "value_status": "blank",
            "target_block_index": 0, "target_row": 0, "target_column": 0,
        }
        real_client = httpx.Client

        def respond(request):
            payload = json.loads(request.content)
            prompt = payload["messages"][1]["content"]
            block = json.loads(prompt.split("신청서 블록:\n", 1)[1])["blocks"][0]
            limited = "column_start" not in block
            fields = [field] if not limited and block["column_start"] == 0 else []
            return httpx.Response(200, json={
                "done": True, "done_reason": "length" if limited else "stop",
                "message": {"content": json.dumps({"fields": fields})},
            })

        with self.assertLogs("app.services.llm.ljh.doc_draft_workflow", level="WARNING") as captured, patch(
            "app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm
        ), patch("app.services.llm.ljh.doc_draft_workflow.httpx.Client",
                 side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond))):
            result = extract_form_fields_node(helper.state)

        self.assertEqual(result["form_field_extraction_status"], "no_fields")
        self.assertIn("target_kind=column_label", "\n".join(captured.output))
        self.assertNotIn("Distant label", "\n".join(captured.output))

    def test_inconsistent_filled_status_does_not_hide_a_verified_blank_target(self):
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwpx"
        helper.state["form_blocks"][0].update(
            block_type="table", native_block_id=uuid4(),
            table_data={"rows": [["회사명", ""]], "writable_cells": [[0, 1]]},
            source_locator={"section_index": 0, "table_index_in_section": 0},
        )
        field = {
            "label": "회사명", "value_status": "filled", "existing_value": None,
            "source_block_indexes": [0], "target_block_index": 0,
            "target_row": 0, "target_column": 1,
        }
        result = helper.run_extraction([field])["form_fields"][0]
        self.assertEqual(result["value_status"], "unclear")
        self.assertIsNotNone(result["fill_target"])

    def test_merged_and_nested_cells_are_addressed_in_native_order(self):
        from hwpx import HwpxDocument
        from tempfile import TemporaryDirectory
        from app.services.llm.ljh.doc_draft_hancom import native_form_tables

        doc = HwpxDocument.new()
        outer = doc.add_table(2, 3)
        outer.cell(0, 0).set_text("회사명")
        outer.merge_cells(0, 0, 0, 1)
        outer.cell(1, 0).set_text("담당자")
        inner = outer.cell(1, 2).add_table(1, 2)
        inner.cell(0, 0).set_text("내부 항목")
        doc.add_table(1, 2).cell(0, 0).set_text("다음 표")
        output = BytesIO()
        doc.save_to_stream(output)
        tables, skipped = native_form_tables(output.getvalue(), ".hwpx")
        self.assertEqual(skipped, 0)
        self.assertEqual([table["table_index"] for table in tables], [0, 1, 2])
        outer_data, inner_data = (table["table_data"] for table in tables[:2])
        self.assertNotIn([0, 1], outer_data["writable_cells"])
        self.assertNotIn([1, 2], outer_data["writable_cells"])
        self.assertIn([1, 1], outer_data["writable_cells"])
        self.assertIn([0, 1], inner_data["writable_cells"])
        self.assertEqual(inner_data["rows"][0][0], "내부 항목")
        with TemporaryDirectory() as directory:
            template = Path(directory) / "application.hwpx"
            template.write_bytes(output.getvalue())
            target = {
                "kind": "table_cell", "row": 0, "column": 1,
                "source_locator": {"section_index": 0, "table_index_in_section": 1},
            }
            section = {"field_label": "내부 항목", "content": "값", "fill_target": target}
            payload, _, _, _, applied = render_draft_file(template, "Draft", [section])
            result = HwpxDocument.open(payload)
            self.assertEqual(applied, 1)
            self.assertEqual(result.tables[0].cell(1, 2).tables[0].cell(0, 1).text, "값")
            self.assertEqual(result.tables[0].cell(0, 0).text, "회사명")
            for row, column in ((0, 1), (1, 2)):
                section["fill_target"] = {
                    **target, "row": row, "column": column,
                    "source_locator": {"section_index": 0, "table_index_in_section": 0},
                }
                with self.assertRaises(ToolFailure):
                    render_draft_file(template, "Draft", [section])

    def test_original_hwp_and_hwpx_cells_are_filled_without_overwriting_other_cells(self):
        from hwpx import HwpxDocument
        from tempfile import TemporaryDirectory
        from app.services.llm.ljh.doc_draft_hancom import as_hwpx, native_form_tables

        for suffix in (".hwp", ".hwpx"):
            with self.subTest(suffix=suffix), TemporaryDirectory() as directory:
                template = Path(directory) / ("application" + suffix)
                doc = HwpxDocument.new()
                table = doc.add_table(1, 2)
                table.cell(0, 0).set_text("회사명")
                doc.save_to_path(template, fallback="error")
                original = template.read_bytes()
                tables, skipped = native_form_tables(original, suffix)
                self.assertEqual(skipped, 0)
                self.assertIn([0, 1], tables[0]["table_data"]["writable_cells"])
                target = {
                    "kind": "table_cell", "row": 0, "column": 1,
                    "source_locator": {"section_index": 0, "table_index_in_section": 0},
                }
                section = {"field_label": "회사명", "content": "가나다\n둘째 줄\n마지막 줄", "fill_target": target}
                payload, _, actual_suffix, _, applied = render_draft_file(template, "Draft", [section])
                self.assertEqual((actual_suffix, applied), (suffix, 1))
                self.assertEqual(template.read_bytes(), original)
                if suffix == ".hwp":
                    self.assertTrue(payload.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"))
                reopened = HwpxDocument.open(as_hwpx(payload, suffix))
                self.assertEqual(reopened.tables[0].cell(0, 0).text.strip(), "회사명")
                self.assertEqual(reopened.tables[0].cell(0, 1).text.strip(), "가나다\n둘째 줄\n마지막 줄")
                section["fill_target"] = {**target, "column": 0}
                with self.assertRaises(ToolFailure):
                    render_draft_file(template, "Draft", [section])

    @unittest.skipUnless(os.getenv("RUN_DB_TESTS") == "1", "Requires local PostgreSQL")
    def test_native_block_persistence_and_file_creation(self):
        import hashlib
        from tempfile import TemporaryDirectory
        from hwpx import HwpxDocument
        from sqlalchemy import insert, select
        from sqlalchemy.orm import sessionmaker
        from app.database import get_engine
        from app.models import (
            Announcement, Document, DocumentBlock, DocumentVersion, DraftSection, DraftSectionSource,
            Folder, NativeFormBlock, Preparation, User,
        )
        from app.services.llm.ljh.doc_draft_persistence import (
            create_draft_file_node, persist_draft_node,
        )
        from app.services.llm.ljh.doc_draft_workflow import load_selected_form_node

        user, folder, prep, doc_id, version_id, block_id = [uuid4() for _ in range(6)]
        notice = "NATIVE_TEST_" + uuid4().hex
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["context"] = helper.state["context"].model_copy(
            update={"user_id": user, "announcement_id": notice}
        )
        connection = get_engine().connect()
        transaction = connection.begin()
        try:
            with TemporaryDirectory() as directory:
                root = Path(directory)
                template = root / "original.hwpx"
                document = HwpxDocument.new()
                table = document.add_table(1, 2)
                table.cell(0, 0).set_text("회사명")
                document.save_to_path(template)
                before = template.read_bytes()
                connection.execute(insert(User).values(id=user, username="native-" + user.hex, password_hash="test"))
                connection.execute(insert(Announcement).values(id=notice, title="Native form test"))
                root_folder = connection.scalar(
                    select(Folder.id).where(Folder.owner_id == user, Folder.parent_id.is_(None))
                )
                connection.execute(insert(Folder).values(id=folder, owner_id=user, parent_id=root_folder, name="Test"))
                connection.execute(insert(Preparation).values(id=prep, owner_id=user, folder_id=folder, announcement_id=notice))
                connection.execute(insert(Document).values(
                    id=doc_id, owner_id=user, folder_id=folder, preparation_id=prep,
                    source_type="user_upload", name="original.hwpx", relative_path="original.hwpx",
                ))
                connection.execute(insert(DocumentVersion).values(
                    id=version_id, document_id=doc_id, version_number=1,
                    sha256=hashlib.sha256(before).hexdigest(), storage_key="original.hwpx",
                    mime_type="application/vnd.hancom.hwpx", byte_size=len(before),
                    is_current=True, extraction_status="completed",
                ))
                connection.execute(insert(DocumentBlock).values(
                    id=block_id, version_id=version_id, block_index=0,
                    block_type="table", content="PDF coordinates",
                    table_data={"rows": [["회사명", ""]]}, source_locator={},
                    extraction_method="direct",
                ))
                factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
                scope = SimpleNamespace(id=prep, folder_id=folder)
                with patch("app.database.get_session_factory", return_value=factory), patch(
                    "app.services.llm.ljh.doc_draft_workflow._require_current_scope", return_value=scope
                ), patch(
                    "app.services.llm.ljh.doc_draft_persistence._require_current_scope", return_value=scope
                ), patch(
                    "app.services.document_readiness.completed_embedding_version_ids", return_value={version_id}
                ), patch("app.services.notice_store.storage_path", side_effect=lambda key: root / key):
                    load_state = {"context": helper.state["context"], "form_document_id": doc_id}
                    loaded = load_selected_form_node(load_state)
                    again = load_selected_form_node(load_state)
                    native = loaded["form_blocks"][0]
                    self.assertEqual(native["native_block_id"], again["form_blocks"][0]["native_block_id"])
                    self.assertEqual(
                        connection.scalar(select(NativeFormBlock.id).where(NativeFormBlock.version_id == version_id)),
                        native["native_block_id"],
                    )
                    self.assertEqual(
                        connection.scalar(select(DocumentBlock.id).where(DocumentBlock.version_id == version_id)),
                        block_id,
                    )
                    helper.state.update(loaded)
                    def location_response(_client, payload, **_kwargs):
                        locations = json.loads(payload["messages"][1]["content"])["locations"]
                        decisions = [{
                            "target_id": item["target"]["target_id"],
                            "write": item["target"].get("location_kind") == "table_cell"
                                     and item["target"].get("row") == 0
                                     and item["target"].get("column") == 1,
                            "field_meaning": "회사명", "writing_rules": [],
                        } for item in locations]
                        return {"done": True, "message": {"content": json.dumps({"locations": decisions})}}

                    with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
                        "app.services.llm.ljh.doc_draft_workflow._draft_model_call", side_effect=location_response
                    ):
                        extracted = extract_form_fields_node(helper.state)
                    field = extracted["form_fields"][0]
                    sections = [{
                        "field_key": field["field_key"], "field_label": field["field_label"],
                        "position": 0, "writing_rules": {}, "value_status": "blank",
                        "fill_target": field["fill_target"], "content": "가나다",
                        "original_fill_target": field["fill_target"], "verification_status": "failed",
                        "allow_unverified": True, "sources": field["sources"],
                        "missing_information": ["미검증 값 확인"], "status": "needs_input",
                    }]
                    saved = persist_draft_node(helper.state["context"], {
                        "preparation_id": prep, "selected_form": loaded["selected_form"],
                        "sections": sections, "missing_information": [],
                    })
                    foreign_source = field["sources"][0].model_copy(update={"version_id": uuid4()})
                    with self.assertRaises(ToolFailure):
                        persist_draft_node(
                            helper.state["context"].model_copy(update={"request_id": uuid4()}),
                            {
                                "preparation_id": prep, "selected_form": loaded["selected_form"],
                                "sections": [{**sections[0], "sources": [foreign_source]}],
                                "missing_information": [],
                            },
                        )
                    stored_source = connection.execute(
                        select(DraftSectionSource).where(DraftSectionSource.version_id == version_id)
                    ).first()
                    self.assertEqual(stored_source.native_block_id, native["native_block_id"])
                    stored_rules = connection.scalar(
                        select(DraftSection.writing_rules).where(DraftSection.draft_id == UUID(saved["draft_id"]))
                    )
                    self.assertTrue(stored_rules["draft_validation"]["allow_unverified"])
                    self.assertEqual(stored_rules["draft_validation"]["verification_status"], "failed")
                    self.assertTrue(saved["sections"][0]["allow_unverified"])
                    output = create_draft_file_node(helper.state["context"], UUID(saved["draft_id"]), saved["sections"])
                    generated = connection.execute(
                        select(DocumentVersion.storage_key).where(
                            DocumentVersion.document_id == UUID(output["output_document_id"]),
                            DocumentVersion.is_current.is_(True),
                        )
                    ).scalar_one()
                    filled = HwpxDocument.open(root / generated)
                    self.assertEqual(filled.tables[0].cell(0, 1).text, "가나다")
                    self.assertEqual(template.read_bytes(), before)
        finally:
            transaction.rollback()
            connection.close()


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


class FormSlotDraftTests(unittest.TestCase):
    """표 입력 자리를 코드(form_slots)로 찾아 초안 항목·파일 입력까지 이어지는지 봅니다."""

    def _docx_form(self):
        from docx import Document as DocxDocument

        document = DocxDocument()
        document.add_paragraph("□ 신청기업 현황")
        table = document.add_table(rows=4, cols=3)
        table.cell(0, 0).text = "기업명"
        table.cell(1, 0).text = "기업구분"
        table.cell(1, 1).text = "□중소기업 □중견기업 □대기업"
        table.cell(2, 0).text = "대표 전화"
        table.cell(2, 1).text = "010-"
        table.cell(3, 0).text = "합계"
        table.cell(3, 1).text = "신청 (    )건"
        table.cell(0, 1).merge(table.cell(0, 2))
        table.cell(1, 1).merge(table.cell(1, 2))
        table.cell(2, 1).merge(table.cell(2, 2))
        table.cell(3, 1).merge(table.cell(3, 2))
        output = BytesIO()
        document.save(output)
        return output.getvalue()

    def _docx_state(self, directory):
        from app.services.llm.ljh.doc_draft_slots import docx_slot_structures

        template = Path(directory) / "application.docx"
        template.write_bytes(self._docx_form())
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["form_blocks"] = [{
            "block_id": uuid4(), "block_index": 0, "block_type": "table", "page_number": 1,
            "content": "기업명 | ", "table_data": [["기업명", "", ""]],
            "source_locator": {"table_index": 0},
            "slot_structure": docx_slot_structures(template)[0],
        }]
        return helper, template

    @unittest.skipUnless(os.getenv("RUN_DB_TESTS") == "1", "Requires local PostgreSQL")
    def test_pdf_extracted_docx_uses_original_table_coordinates_and_sources(self):
        import hashlib
        from tempfile import TemporaryDirectory
        from docx import Document as DocxDocument
        from sqlalchemy import insert, select
        from sqlalchemy.orm import sessionmaker
        from app.database import get_engine
        from app.models import (
            Announcement, Document, DocumentBlock, DocumentVersion, DraftSection, DraftSectionSource, Folder,
            NativeFormBlock, Preparation, User,
        )
        from app.services.llm.ljh.doc_draft_persistence import persist_draft_node
        from app.services.llm.ljh.doc_draft_workflow import load_selected_form_node

        user, folder, prep, doc_id, version_id = [uuid4() for _ in range(5)]
        notice = "DOCX_NATIVE_" + uuid4().hex
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["context"] = helper.state["context"].model_copy(
            update={"user_id": user, "announcement_id": notice}
        )
        connection = get_engine().connect()
        transaction = connection.begin()
        try:
            with TemporaryDirectory() as directory:
                root = Path(directory)
                template = root / "original.docx"
                document = DocxDocument()
                for label in ("기업명", "담당자"):
                    table = document.add_table(rows=1, cols=2)
                    table.cell(0, 0).text = label
                document.save(template)
                original = template.read_bytes()
                connection.execute(insert(User).values(id=user, username="docx-" + user.hex, password_hash="test"))
                connection.execute(insert(Announcement).values(id=notice, title="DOCX form test"))
                root_folder = connection.scalar(
                    select(Folder.id).where(Folder.owner_id == user, Folder.parent_id.is_(None))
                )
                connection.execute(insert(Folder).values(id=folder, owner_id=user, parent_id=root_folder, name="Test"))
                connection.execute(insert(Preparation).values(id=prep, owner_id=user, folder_id=folder, announcement_id=notice))
                connection.execute(insert(Document).values(
                    id=doc_id, owner_id=user, folder_id=folder, preparation_id=prep,
                    source_type="user_upload", name="original.docx", relative_path="original.docx",
                ))
                connection.execute(insert(DocumentVersion).values(
                    id=version_id, document_id=doc_id, version_number=1,
                    sha256=hashlib.sha256(original).hexdigest(), storage_key="original.docx",
                    mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    byte_size=len(original), is_current=True, extraction_status="completed",
                ))
                for index, content in enumerate(("기업명 | ", "담당자 | ")):
                    connection.execute(insert(DocumentBlock).values(
                        id=uuid4(), version_id=version_id, block_index=index,
                        block_type="table", page_number=index + 1, content=content,
                        table_data={"rows": [[content, ""]]},
                        source_locator={"table_index": 0, "page_number": index + 1},
                        extraction_method="direct",
                    ))
                connection.execute(insert(DocumentBlock).values(
                    id=uuid4(), version_id=version_id, block_index=2,
                    block_type="paragraph", page_number=2, content="서명 ____",
                    source_locator={"paragraph_index": 0, "page_number": 2},
                    extraction_method="direct",
                ))
                factory = sessionmaker(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
                with patch("app.database.get_session_factory", return_value=factory), patch(
                    "app.services.llm.ljh.doc_draft_workflow._require_current_scope",
                    return_value=SimpleNamespace(id=prep, folder_id=folder),
                ), patch("app.services.document_readiness.completed_embedding_version_ids",
                    return_value={version_id}
                ), patch("app.services.notice_store.storage_path", side_effect=lambda key: root / key), patch(
                    "app.services.llm.ljh.doc_draft_persistence._require_current_scope",
                    return_value=SimpleNamespace(id=prep, folder_id=folder),
                ):
                    state = {"context": helper.state["context"], "form_document_id": doc_id}
                    loaded = load_selected_form_node(state)
                    repeated = load_selected_form_node(state)
                    native = [block for block in loaded["form_blocks"] if block["block_type"] == "table"]
                    self.assertEqual(len(native), 2)
                    self.assertEqual([block["source_locator"]["table_index"] for block in native], [0, 1])
                    self.assertEqual(
                        [block["native_block_id"] for block in native],
                        [block["native_block_id"] for block in repeated["form_blocks"] if block["block_type"] == "table"],
                    )
                    self.assertEqual(
                        len(connection.scalars(select(NativeFormBlock).where(NativeFormBlock.version_id == version_id)).all()),
                        2,
                    )
                    helper.state.update(loaded)
                    extracted = helper.run_extraction([{
                        "label": "서명", "value_status": "blank", "source_block_indexes": [2],
                        "target_block_index": 2, "target_marker": "____",
                    }])
                    fields = {field["field_label"]: field for field in extracted["form_fields"]}
                    self.assertIsNone(fields["서명"]["fill_target"])
                    self.assertEqual(fields["기업명"]["sources"][0].native_block_id, native[0]["native_block_id"])
                    self.assertEqual(fields["담당자"]["sources"][0].native_block_id, native[1]["native_block_id"])
                    sections = [
                        {"field_key": fields[label]["field_key"], "field_label": label,
                         "position": position, "writing_rules": {}, "content": value,
                         "value_status": "blank", "fill_target": fields[label]["fill_target"],
                         "sources": fields[label]["sources"], "missing_information": [], "status": "generated"}
                        for position, (label, value) in enumerate((("기업명", "가나다"), ("담당자", "홍길동")))
                    ]
                    sections[0].update(
                        verification_status="failed", allow_unverified=True,
                        status="needs_input", missing_information=["직접 확인 필요"],
                    )
                    saved = persist_draft_node(helper.state["context"], {
                        "preparation_id": prep, "selected_form": loaded["selected_form"],
                        "sections": sections, "missing_information": [],
                    })
                    stored_sources = connection.execute(
                        select(DraftSectionSource).where(DraftSectionSource.version_id == version_id)
                    ).all()
                    self.assertEqual(
                        {source.native_block_id for source in stored_sources},
                        {block["native_block_id"] for block in native},
                    )
                    stored_section = connection.execute(
                        select(DraftSection).where(
                            DraftSection.draft_id == UUID(saved["draft_id"]),
                            DraftSection.field_key == sections[0]["field_key"],
                        )
                    ).first()
                    self.assertTrue(stored_section.writing_rules["draft_validation"]["allow_unverified"])
                    self.assertTrue(saved["sections"][0]["allow_unverified"])
                    payload, _, _, _, applied = render_draft_file(template, "Draft", saved["sections"])
                    rendered = DocxDocument(BytesIO(payload))
                    self.assertEqual(applied, 2)
                    self.assertEqual(rendered.tables[0].cell(0, 1).text, "가나다")
                    self.assertEqual(rendered.tables[1].cell(0, 1).text, "홍길동")
                    self.assertEqual(template.read_bytes(), original)
        finally:
            transaction.rollback()
            connection.close()

    def test_docx_table_slots_skip_the_model_and_fill_choice_placeholder_and_inline(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            helper, template = self._docx_state(directory)
            with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
                "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
                side_effect=AssertionError("표만 있는 양식은 모델을 부르지 않습니다"),
            ):
                result = extract_form_fields_node(helper.state)
            fields = {field["field_label"]: field for field in result["form_fields"]}
            self.assertEqual(list(fields), [
                "신청기업 현황 > 기업명",
                "신청기업 현황 > 기업구분",
                "신청기업 현황 > 대표 전화 > 전화번호",
                "신청기업 현황 > 합계 > 신청 (건)",
            ])
            choice = fields["신청기업 현황 > 기업구분"]
            self.assertEqual(choice["fill_target"]["options"], ["중소기업", "중견기업", "대기업"])
            self.assertIn("중소기업 / 중견기업 / 대기업", choice["writing_rules"][0])
            values = {
                "신청기업 현황 > 기업명": "솔여울계측",
                "신청기업 현황 > 기업구분": "중소기업",
                "신청기업 현황 > 대표 전화 > 전화번호": "010-1234-5678",
                "신청기업 현황 > 합계 > 신청 (건)": "2",
            }
            sections = [
                {"field_label": label, "content": values[label],
                 "fill_target": field["fill_target"], "value_status": "blank"}
                for label, field in fields.items()
            ]
            payload, _, _, _, applied = render_draft_file(template, "Draft", sections)
        from docx import Document as DocxDocument

        self.assertEqual(applied, 4)
        table = DocxDocument(BytesIO(payload)).tables[0]
        self.assertEqual(table.cell(0, 1).text, "솔여울계측")
        self.assertEqual(table.cell(1, 1).text, "■중소기업 □중견기업 □대기업")
        self.assertEqual(table.cell(2, 1).text, "010-1234-5678")
        self.assertEqual(table.cell(3, 1).text, "신청 ( 2 )건")

    def test_choice_answer_outside_the_options_is_kept_but_not_written_to_the_file(self):
        source = ToolSource(document_id=uuid4(), version_id=uuid4(), page_number=1,
                            excerpt="기업구분: 중소기업\n인증: 사회적기업",
                            source_type="applicant")
        field = {
            "field_key": "field_001", "field_label": "기업구분", "label_path": ["기업구분"],
            "position": 0, "writing_rules": ["선택지 중 …: 중소기업 / 중견기업"],
            "required": None, "value_status": "blank", "existing_value": None,
            "fill_target": {"kind": "table_cell", "slot_kind": "choice", "row": 1, "column": 1,
                            "options": ["중소기업", "중견기업"], "cells": [],
                            "source_locator": {"table_index": 0}},
            "sources": [],
        }
        helper = FormFieldExtractionTests()
        helper.setUp()
        real_client = httpx.Client

        def run(content):
            state = {"context": helper.state["context"], "form_fields": [dict(field)],
                     "field_evidence": [[source]]}

            def respond(request):
                return httpx.Response(200, json={"done": True, "message": {"content": json.dumps(
                    {"sections": [{"content": content, "evidence_indexes": [0]}]},
                    ensure_ascii=False)}})

            with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
                "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
                side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
            ):
                return generate_grounded_sections_node(state)["sections"][0]

        accepted = run("중소기업")
        self.assertIsNotNone(accepted["fill_target"])
        rejected = run("사회적기업")
        self.assertEqual(rejected["content"], "사회적기업")
        self.assertIsNone(rejected["fill_target"])
        self.assertIn("선택지에 없는 값", rejected["missing_information"][0])

    def test_hancom_placeholder_choice_and_inline_cells_are_filled_in_place(self):
        from tempfile import TemporaryDirectory
        from hwpx import HwpxDocument
        from app.services.llm.ljh.doc_draft_hancom import native_form_tables
        from app.services.llm.ljh.doc_draft_slots import slot_form_fields

        doc = HwpxDocument.new()
        table = doc.add_table(3, 2)
        table.cell(0, 0).set_text("업태")
        table.cell(0, 1).set_text("□제조업 □무역(유통) □기타")
        table.cell(1, 0).set_text("국내 매출")
        table.cell(1, 1).set_text("ㅇ국내 매출      % (주요고객 :        )")
        table.cell(2, 0).set_text("대표 전화")
        table.cell(2, 1).set_text("010-")
        output = BytesIO()
        doc.save_to_stream(output)
        original = output.getvalue()
        tables, _ = native_form_tables(original, ".hwpx")
        block_id = uuid4()
        blocks = [{
            "block_id": block_id, "native_block_id": block_id, "block_index": 0,
            "block_type": "table", "page_number": None, "content": tables[0]["content"],
            "table_data": tables[0]["table_data"], "native_structure": tables[0]["structure"],
            "source_locator": {"section_index": 0, "table_index_in_section": 0},
        }]
        fields, handled = slot_form_fields(
            blocks, {"name": "a.hwpx", "document_id": uuid4(), "version_id": uuid4()}
        )
        self.assertEqual(handled, {0})
        labels = [field["field_label"] for field in fields]
        self.assertEqual(labels, [
            "업태", "국내 매출 > 국내 매출 (%)", "국내 매출 > 주요고객", "대표 전화 > 전화번호",
        ])
        values = ["무역(유통)", "79", "독일 유통사", "010-1234-5678"]
        sections = [
            {"field_label": field["field_label"], "content": value,
             "fill_target": field["fill_target"], "value_status": "blank"}
            for field, value in zip(fields, values)
        ]
        with TemporaryDirectory() as directory:
            template = Path(directory) / "form.hwpx"
            template.write_bytes(original)
            payload, _, _, _, applied = render_draft_file(template, "Draft", sections)
        self.assertEqual(applied, 4)
        filled = HwpxDocument.open(payload).tables[0]
        self.assertEqual(filled.cell(0, 1).text, "□제조업 ■무역(유통) □기타")
        self.assertEqual(filled.cell(1, 1).text, "ㅇ국내 매출 79 % (주요고객 : 독일 유통사 )")
        self.assertEqual(filled.cell(2, 1).text, "010-1234-5678")

    @patch.dict("os.environ", {"DRAFT_FORM_SLOTS": "0"})
    def test_slots_can_be_turned_off(self):
        from tempfile import TemporaryDirectory
        from app.services.llm.ljh.doc_draft_slots import slot_form_fields

        with TemporaryDirectory() as directory:
            helper, _ = self._docx_state(directory)
            calls = []
            real_client = httpx.Client

            def respond(request):
                calls.append(1)
                return httpx.Response(200, json={"done": True, "message": {"content": '{"fields": []}'}})

            with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
                "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
                side_effect=lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(respond)),
            ):
                extract_form_fields_node(helper.state)
            self.assertTrue(calls)

    def test_hancom_paragraphs_are_not_sent_to_the_model_when_tables_have_slots(self):
        # 한글은 표 칸에만 값을 넣을 수 있어 표 밖 문단은 모델로 분석하지 않습니다.
        from hwpx import HwpxDocument
        from app.services.llm.ljh.doc_draft_hancom import native_form_tables

        doc = HwpxDocument.new()
        table = doc.add_table(1, 2)
        table.cell(0, 0).set_text("기업명")
        output = BytesIO()
        doc.save_to_stream(output)
        tables, _ = native_form_tables(output.getvalue(), ".hwpx")
        helper = FormFieldExtractionTests()
        helper.setUp()
        helper.state["selected_form"]["name"] = "application.hwp"
        block_id = uuid4()
        helper.state["form_blocks"].append({
            "block_id": block_id, "native_block_id": block_id, "block_index": 1,
            "page_number": None, "block_type": "table", "content": tables[0]["content"],
            "table_data": tables[0]["table_data"], "native_structure": tables[0]["structure"],
            "source_locator": {"section_index": 0, "table_index_in_section": 0},
        })
        with patch("app.services.llm.ljh.doc_draft_workflow.get_agent_llm", return_value=helper.llm), patch(
            "app.services.llm.ljh.doc_draft_workflow.httpx.Client",
            side_effect=AssertionError("한글 문단은 모델로 보내지 않습니다"),
        ):
            result = extract_form_fields_node(helper.state)
        self.assertEqual([field["field_label"] for field in result["form_fields"]], ["기업명"])

    def test_slot_values_reject_template_echo_evidence_dumps_and_unconverted_money(self):
        from app.services.llm.ljh.doc_draft_slots import slot_content_problem
        from app.services.llm.ljh.doc_draft_workflow import _grounded_content

        source = ToolSource(
            document_id=uuid4(), version_id=uuid4(), source_type="applicant",
            excerpt=("시지원금 50백만원, 민간현금 20백만원, 총사업비 70백만원으로 계획한다.\n"
                     "기술개발 로드맵과 위험관리\n수행기간: 협약 후 ~ 2027.5 / 상세 일정은 협약에 맞춰 조정"),
        )
        address = {"fill_target": {"slot_kind": "placeholder", "cells": [{"text": "(00000)"}]}}
        self.assertIn("견본 글자", slot_content_problem(address, "(00000)", [source]))
        self.assertIsNone(slot_content_problem(address, "창원시 성산구", [source]))
        title = {"fill_target": {"slot_kind": "placeholder", "cells": [{"text": "※ 간결히 표현"}]}}
        dump = "기술개발 로드맵과 위험관리\n수행기간: 협약 후 ~ 2027.5 / 상세 일정은 협약에 맞춰 조정"
        self.assertIn("그대로 옮겼", slot_content_problem(title, dump, [source]))
        money = {"field_label": "사업비 (단위 : 천원) > 현금(라)", "label_path": [], "writing_rules": []}
        self.assertTrue(_grounded_content(money, "20,000", [source], ""))
        self.assertFalse(_grounded_content(money, "20", [source], ""))

    def test_slot_values_written_in_company_prose_are_grounded_by_nearby_label_words(self):
        # 회사 자료는 "기관명: …"이 아니라 문장으로 씁니다. 값 앞뒤 토막의 낱말로 자리를 확인합니다.
        from app.services.llm.ljh.doc_draft_workflow import _grounded_content

        texts = [
            "주식회사 가온메디모듈 / 시작품 연구개발 지원 / 2026.11.20",
            "가온메디모듈은 2020년 3월 설립하고 2021년 6월부터 창원시 성산구 소재 본사·공장을 운영한다.\n"
            "상시근로자는 12명, 연구개발인력은 5명이다. 대표는 김하린, 과제책임자는 정규직 개발팀장 이도현으로 설정한다.",
            "시지원금 50백만원, 민간현금 20백만원, 총사업비 70백만원으로 계획한다.",
        ]
        sources = [ToolSource(document_id=uuid4(), version_id=uuid4(), source_type="applicant", excerpt=text)
                   for text in texts]

        def field(*path, kind="blank", options=()):
            return {"field_label": " > ".join(path), "label_path": list(path), "writing_rules": [],
                    "fill_target": {"slot_kind": kind, "options": list(options)}}

        money = ("사업비 (단위 : 천원)",)
        accepted = [
            (field("주관기관", "기관명"), "주식회사 가온메디모듈"),
            (field("주관기관", "설립년월일", kind="placeholder"), "2020. 03."),
            (field("주관기관", "상시근로자수(명)"), "12"),
            (field("주관기관", "대표자 성명"), "김하린"),
            (field("과제책임자", "성명"), "이도현"),
            (field("과제책임자", "직위"), "개발팀장"),
            (field(*money, "시 지원금액(나)", "선정금액"), "50,000"),
            (field(*money, "민간(기업) 부담금액", "현금(라)"), "20,000"),
            (field("지원 신청·분야", "제품개발", kind="choice",
                   options=("시작품 연구개발 지원", "고도화 연구개발 지원")), "시작품 연구개발 지원"),
        ]
        rejected = [
            (field("주관기관", "대표자 성명"), "이도현"),
            (field("과제책임자", "성명"), "김하린"),
            (field("주관기관", "상시근로자수(명)"), "5"),
            (field(*money, "시 지원금액(나)", "선정금액"), "20,000"),
            (field("지원 신청·분야", "제품개발", kind="choice",
                   options=("시작품 연구개발 지원", "고도화 연구개발 지원")), "고도화 연구개발 지원"),
        ]
        for item, value in accepted:
            self.assertTrue(_grounded_content(item, value, sources, ""), (item["field_label"], value))
        for item, value in rejected:
            self.assertFalse(_grounded_content(item, value, sources, ""), (item["field_label"], value))
