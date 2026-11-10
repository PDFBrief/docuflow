"""Storage data tests independent of real companies, forms and filenames."""

import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.company_information_payload import build_payload, export_payload


def fixture():
    corpus = [
        dict(
            owner_id="u",
            paragraph_id="p",
            document_id="d",
            version_id="v",
            name="任意資料",
            page_number=7,
            paragraph_index=4,
            content="Original body",
            embedding_text="SOURCE-ONLY context and units. Original body",
        )
    ]
    sections = [
        dict(
            owner_id="u",
            title="Free topic",
            accepted=[
                dict(
                    text="Grounded company information",
                    evidence_ids=["p"],
                    checks=dict(
                        supported=True,
                        kind_preserved=True,
                        topic_relevant=True,
                        subject_explicit=True,
                        exact_quotes_verified=True,
                        reason="fixture",
                    ),
                )
            ],
        )
    ]
    reports = [dict(announcement_id="notice", paragraph_matches=[dict(owner_id="u")])]
    return sections, corpus, reports


def embed(text):
    return dict(model="fixture", dimensions=2, embedding=[0.5, 0.2])


class PayloadTests(unittest.TestCase):
    def test_embeds_body_only_and_keeps_original_sources_separate(self):
        sections, corpus, reports = fixture()
        call = Mock(side_effect=embed)
        payload, evidence, reviews = build_payload(sections, corpus, reports, call)
        unit = payload["units"][0]
        self.assertEqual(
            call.call_args.args[0], "Free topic\nGrounded company information"
        )
        self.assertNotIn("SOURCE-ONLY", json.dumps(payload))
        self.assertEqual(unit["announcement_ids"], ["notice"])
        self.assertEqual(unit["owner_id"], "u")
        self.assertTrue(unit["input_hash"])
        self.assertTrue(unit["embedding"])
        self.assertFalse(unit["verification"]["real_world_verified"])
        self.assertEqual(
            evidence[unit["source_ids"][0]]["context"], corpus[0]["embedding_text"]
        )
        self.assertEqual(evidence[unit["source_ids"][0]]["paragraph_index"], 4)
        self.assertEqual(unit["version_id"], payload["documents"][0]["version_id"])
        self.assertFalse(reviews)

    def test_bad_or_wrong_owner_sources_never_become_searchable(self):
        for pid in ["unknown", "p"]:
            sections, corpus, reports = fixture()
            sections[0]["accepted"][0]["evidence_ids"] = [pid]
            if pid == "p":
                corpus[0]["owner_id"] = "someone-else"
            call = Mock(side_effect=embed)
            payload, evidence, reviews = build_payload(sections, corpus, reports, call)
            self.assertFalse(payload["units"])
            self.assertFalse(evidence)
            self.assertTrue(reviews)
            call.assert_not_called()

    def test_passing_checks_are_required_not_just_membership_in_accepted_list(self):
        sections, corpus, reports = fixture()
        sections[0]["accepted"][0]["checks"]["kind_preserved"] = False
        payload, evidence, reviews = build_payload(sections, corpus, reports, embed)
        self.assertFalse(payload["units"])
        self.assertTrue(reviews)

    def test_invalid_or_mismatched_embedding_is_not_exported(self):
        for result in [
            dict(model="fixture", dimensions=2, embedding=[0, 0]),
            dict(model="fixture", dimensions=2, embedding=[float("nan"), 1]),
            dict(model="fixture", dimensions=3, embedding=[1, 2]),
            dict(model="other", dimensions=2, embedding=[1, 2]),
            dict(model="fixture", dimensions=True, embedding=[1]),
        ]:
            sections, corpus, reports = fixture()
            payload, _, reviews = build_payload(
                sections,
                corpus,
                reports,
                lambda text: result,
                expected=dict(model="fixture", dimensions=2),
            )
            self.assertFalse(payload["units"])
            self.assertTrue(reviews)

    def test_duplicates_do_not_create_duplicate_vectors_and_ids_are_stable(self):
        sections, corpus, reports = fixture()
        call = Mock(side_effect=embed)
        a, _, _ = build_payload(sections * 2, corpus, reports, call)
        b, _, _ = build_payload(sections, corpus, reports, embed)
        self.assertEqual(len(a["units"]), 1)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(a, b)

    def test_same_body_in_different_sections_gets_one_vector(self):
        sections, corpus, reports = fixture()
        sections.append({**sections[0], "title": "Another relevant topic"})
        call = Mock(side_effect=embed)
        payload, evidence, reviews = build_payload(sections, corpus, reports, call)
        self.assertEqual(len(payload["units"]), 1)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(
            set(payload["units"][0]["related_topics"]),
            {"Free topic", "Another relevant topic"},
        )

    def test_owner_announcement_scopes_do_not_mix(self):
        sections, corpus, reports = fixture()
        sections.append({**sections[0], "owner_id": "second"})
        corpus.append({**corpus[0], "owner_id": "second", "version_id": "v2"})
        reports.append(
            dict(
                announcement_id="second-notice",
                paragraph_matches=[dict(owner_id="second")],
            )
        )
        payload, evidence, _ = build_payload(sections, corpus, reports, embed)
        self.assertEqual(len(payload["documents"]), 2)
        for unit in payload["units"]:
            self.assertEqual(
                unit["announcement_ids"],
                ["notice"] if unit["owner_id"] == "u" else ["second-notice"],
            )
            self.assertTrue(
                all(
                    evidence[s]["owner_id"] == unit["owner_id"]
                    for s in unit["source_ids"]
                )
            )

    def test_export_zero_units_is_not_ready_and_md_is_optional(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            export_payload(
                output,
                {
                    "schema_version": "company-information-v1",
                    "documents": [],
                    "units": [],
                },
                {},
                [],
                state="completed",
            )
            result = json.loads(
                (output / "company_information.json").read_text(encoding="utf-8")
            )
            self.assertFalse(result["ready_for_search"])
            self.assertEqual(result["status"], "not_ready")
            self.assertFalse((output / "company_information.md").exists())
            self.assertEqual(
                json.loads((output / "evidence.json").read_text(encoding="utf-8")),
                {"sources": {}},
            )


if __name__ == "__main__":
    unittest.main()
