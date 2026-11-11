"""Original-source A preserves raw data independently of formats and names."""

from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
import json
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.company_information_payload import build_source_payload
from scripts.company_information_payload import export_payload


def fixture(body="General source.\nA | 年度 | value\nService | 2035 | 7 units"):
    row = dict(
        document_id="d",
        owner_id="u",
        paragraph_id="p",
        version_id="v",
        name="Arbitrary",
        page_number=2,
        paragraph_index=0,
        content=body,
        embedding_text="原文文脈\n" + body,
        model_name="m",
        dimensions=2,
        vector=[1.0, 0.0],
    )
    hit = {**row, "relevance_review": dict(relevance="direct", reason="model judgment")}
    sections = [
        dict(
            owner_id="u",
            title="Generated search topic",
            requirement={"query": "q"},
            source_hits=[hit],
        )
    ]
    reports = [dict(announcement_id="a", paragraph_matches=[dict(owner_id="u")])]
    return row, sections, reports


class SourcePayloadTests(unittest.TestCase):
    def test_valid_vector_cannot_override_failed_requirement_validation(self):
        row, sections, reports = fixture()
        payload, evidence, reviews = build_source_payload(
            sections, [row], reports, Mock()
        )
        payload["selection_validation"] = {
            "ready_for_draft": False,
            "requirements": [
                {"status": "invalid_requirement", "requirement": {"title": "Invalid"}}
            ],
        }
        with tempfile.TemporaryDirectory() as folder:
            result = export_payload(
                Path(folder), payload, evidence, reviews, state="completed"
            )
            self.assertFalse(result["ready_for_search"])
            self.assertFalse(result["ready_for_draft"])
            self.assertEqual(result["status"], "not_ready")

    def test_keeps_exact_original_not_generated_heading_and_reuses_vector(self):
        row, sections, reports = fixture()
        embed = Mock(side_effect=AssertionError("Existing vector should be reused"))
        payload, evidence, errors = build_source_payload(
            sections, [row], reports, embed, expected=dict(model="m", dimensions=2)
        )
        unit = payload["units"][0]
        self.assertEqual(unit["body"], row["content"])
        self.assertEqual(unit["embedding_text"], row["embedding_text"])
        self.assertNotIn("Generated search topic", unit["embedding_text"])
        self.assertTrue(unit["embedding_reused"])
        self.assertEqual(unit["embedding"], row["vector"])
        self.assertEqual(evidence[unit["source_ids"][0]]["text"], unit["body"])
        self.assertEqual(unit["status"], "source_relevance_selected")
        self.assertFalse(unit["verification"]["real_world_verified"])
        self.assertFalse(errors)
        embed.assert_not_called()

    def test_one_original_paragraph_linked_to_multiple_topics_has_one_vector(self):
        row, sections, reports = fixture()
        sections.append({**sections[0], "title": "Second topic"})
        payload, _, _ = build_source_payload(sections, [row], reports, Mock())
        self.assertEqual(len(payload["units"]), 1)
        self.assertEqual(len(payload["units"][0]["requirement_links"]), 2)
        self.assertEqual(
            set(payload["units"][0]["related_topics"]),
            {"Generated search topic", "Second topic"},
        )

    def test_hit_text_cannot_replace_canonical_original(self):
        row, sections, reports = fixture()
        sections[0]["source_hits"][0]["content"] = "Invented qualification"
        payload, _, _ = build_source_payload(sections, [row], reports, Mock())
        self.assertEqual(payload["units"][0]["body"], row["content"])

    def test_missing_original_in_stored_context_requires_one_fresh_embedding(self):
        row, sections, reports = fixture()
        row["embedding_text"] = "Only heading"
        embed = Mock(return_value=dict(model="m", dimensions=2, embedding=[0.2, 0.8]))
        payload, _, _ = build_source_payload(sections, [row], reports, embed)
        self.assertEqual(embed.call_count, 1)
        self.assertEqual(embed.call_args.args[0], row["content"] + "\nOnly heading")
        self.assertFalse(payload["units"][0]["embedding_reused"])

    def test_wrong_owner_irrelevant_or_invalid_vector_is_excluded(self):
        for case in ["owner", "irrelevant", "vector"]:
            row, sections, reports = fixture()
            if case == "owner":
                row["owner_id"] = "other"
            if case == "irrelevant":
                sections[0]["source_hits"][0]["relevance_review"][
                    "relevance"
                ] = "irrelevant"
            if case == "vector":
                row["vector"] = [0.0, 0.0]
            payload, _, errors = build_source_payload(sections, [row], reports, Mock())
            self.assertFalse(payload["units"])
            self.assertTrue(errors)

    def test_generic_negation_tables_and_targets_are_not_rewritten(self):
        for raw in [
            "Not yet certified.\nCertification is a target.",
            "項目 | 年 | 目標\n雇用 | 2035 | 7人",
            "조건 충족 시에만 제공하며, 현재 실적이 아닌 가상 계획이다.",
        ]:
            row, sections, reports = fixture(raw)
            payload, _, _ = build_source_payload(sections, [row], reports, Mock())
            self.assertEqual(payload["units"][0]["body"], raw)


    def test_unverified_units_remain_stored_but_are_not_exported_as_searchable(self):
        row,sections,reports=fixture()
        sections[0]['source_hits'][0]['relevance_review']={'relevance':'candidate','reason':'Embedding match'}
        payload,evidence,errors=build_source_payload(sections,[row],reports,Mock(),allow_candidates=True)
        payload['selection_policy']='bounded_candidates_v1'
        payload['selection_validation']={'ready_for_draft':False,'requirements':[]}
        with tempfile.TemporaryDirectory() as folder:
            result=export_payload(Path(folder),payload,evidence,errors,state='completed',preview=True)
            preview=(Path(folder)/'company_information.md').read_text(encoding='utf-8')
        self.assertEqual(result['status'],'candidates_saved')
        self.assertEqual(len(result['units']),1)
        self.assertEqual(result['searchable_unit_ids'],[])
        self.assertEqual(result['pending_unit_ids'],[result['units'][0]['id']])
        self.assertIn('pending',preview)


if __name__ == "__main__":
    unittest.main()
