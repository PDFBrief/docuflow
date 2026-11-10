"""Coverage tests exercise evidence vs. absence vs. incomplete search."""

from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.company_evidence_validation import validate_requirements


def fixture():
    item = dict(
        title="任意情報",
        query="Company establishment",
        notice_ids=["n"],
        requirement_quote="企業の設立日を記載する。",
    )
    notices = [dict(id="n", text=item["requirement_quote"])]
    corpus = [
        dict(
            owner_id="u",
            document_id="d",
            paragraph_id="p",
            name="source",
            content="Established 2031.",
            embedding_text="Established 2031.",
        )
    ]
    return item, notices, corpus


def args(calls=6):
    return NS(
        validation_max_calls=calls, validation_seconds=10, generation_context=8192
    )


def verdict(stage, payload, schema, status="supported", quote="Established 2031."):
    if stage == "requirement_check":
        return dict(
            valid=True,
            question="When was the entity established?",
            reason="required",
            required_parts=["P1"],
        )
    return {
        "answers": [
            dict(
                part=payload["required_parts"][0],
                status=status,
                source_id="p" if status != "not_found" else "",
                quote=quote if status != "not_found" else "",
                reason="fixture",
            )
        ]
    }


class CoverageTests(unittest.TestCase):
    def test_number_only_notice_is_invalid_without_any_model_calls(self):
        item, notices, corpus = fixture()
        item["requirement_quote"] = "1\n2\n3"
        notices[0]["text"] = "1\n2\n3"
        result = validate_requirements(
            [item],
            notices,
            corpus,
            "u",
            args(),
            lambda *a: self.fail("No model call allowed"),
        )
        self.assertEqual(result["requirements"][0]["status"], "invalid_requirement")
        self.assertEqual(result["model_calls"], 0)
        self.assertFalse(result["ready_for_draft"])

    def test_supported_requires_exact_answer_quote_and_all_required_parts(self):
        item, notices, corpus = fixture()
        result = validate_requirements([item], notices, corpus, "u", args(), verdict)
        self.assertEqual(result["requirements"][0]["status"], "supported")
        self.assertTrue(result["ready_for_draft"])

    def test_unquoted_or_fabricated_answer_does_not_count_as_supported(self):
        item, notices, corpus = fixture()
        result = validate_requirements(
            [item],
            notices,
            corpus,
            "u",
            args(),
            lambda s, p, f: verdict(s, p, f, quote="Invented result"),
        )
        self.assertEqual(result["requirements"][0]["status"], "validation_incomplete")
        self.assertFalse(result["ready_for_draft"])

    def test_no_absence_conclusion_after_budget_exhaustion(self):
        item, notices, corpus = fixture()
        result = validate_requirements([item], notices, corpus, "u", args(1), verdict)
        self.assertEqual(result["requirements"][0]["status"], "validation_incomplete")
        self.assertFalse(result["requirements"][0]["scan_complete"])
        self.assertEqual(result["model_calls"], 1)

    def test_not_found_only_after_every_original_source_checked(self):
        item, notices, corpus = fixture()
        corpus.append({**corpus[0], "paragraph_id": "repeat"})
        result = validate_requirements(
            [item],
            notices,
            corpus,
            "u",
            args(),
            lambda s, p, f: verdict(s, p, f, status="not_found"),
        )
        record = result["requirements"][0]
        self.assertTrue(record["scan_complete"])
        self.assertEqual(record["status"], "not_found_in_uploaded_sources")
        self.assertEqual(record["total_unique_sources"], 1)
        self.assertEqual(result["duplicate_source_ids"], ["repeat"])

    def test_recheck_finds_answer_outside_initial_candidates(self):
        item, notices, corpus = fixture()
        corpus.insert(
            0,
            {
                **corpus[0],
                "paragraph_id": "header",
                "content": "Heading",
                "embedding_text": "Heading",
            },
        )
        result = validate_requirements(
            [item],
            notices,
            corpus,
            "u",
            args(),
            verdict,
            candidates={item["title"]: ["header"]},
        )
        self.assertEqual(result["requirements"][0]["status"], "supported")
        self.assertEqual(result["requirements"][0]["parts"][0]["source_id"], "p")

    def test_partial_evidence_remains_partial(self):
        item, notices, corpus = fixture()
        result = validate_requirements(
            [item],
            notices,
            corpus,
            "u",
            args(),
            lambda s, p, f: verdict(s, p, f, status="partial"),
        )
        self.assertEqual(result["requirements"][0]["status"], "partial")
        self.assertFalse(result["ready_for_draft"])

    def test_required_parts_must_be_grounded_in_notice(self):
        item, notices, corpus = fixture()

        def invalid(stage, payload, schema):
            return dict(
                valid=True,
                question="Invented question",
                reason="fixture",
                required_parts=["not in notice"],
            )

        result = validate_requirements([item], notices, corpus, "u", args(), invalid)
        self.assertEqual(result["requirements"][0]["status"], "validation_incomplete")


if __name__ == "__main__":
    unittest.main()
