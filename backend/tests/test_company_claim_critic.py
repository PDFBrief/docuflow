"""Critic correction tests use synthetic, format-independent evidence."""

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.company_claim_critic import revise_section, quote_errors


class CriticTests(unittest.TestCase):
    def test_corrects_failed_relation_after_retrieval_and_rechecks_new_source(self):
        with tempfile.TemporaryDirectory() as directory:
            args = NS(
                output=Path(directory),
                critic_rounds=1,
                top_k=1,
                generation_context=8192,
            )
            initial = [dict(id="p1", document="자료", context="Orion plans a pilot.")]
            corpus = [
                dict(
                    paragraph_id="p2",
                    owner_id="owner",
                    model_name="m",
                    dimensions=2,
                    vector=[1.0, 0.0],
                    name="보충자료",
                    version_id="v",
                    page_number=9,
                    content="Orion plans a pilot; it does not operate the program.",
                    embedding_text="Orion plans a pilot; it does not operate the program.",
                )
            ]
            section = dict(
                owner_id="owner",
                title="Implementation",
                requirement=dict(query="pilot", title="Implementation"),
                evidence=[dict(id="p1")],
                accepted=[],
            )
            stages = []

            def generate(stage, payload, schema):
                stages.append(stage)
                if stage == "draft":
                    return {
                        "claims": [
                            dict(
                                text="Orion operates the program.", evidence_ids=["p1"]
                            )
                        ]
                    }
                if stage == "rerank":
                    return {
                        "judgments": [
                            dict(source_id="p2", relevance="direct", reason="direct")
                        ]
                    }
                if stage == "repair":
                    self.assertTrue(payload["critic_feedback"])
                    self.assertIn("p2", [s["id"] for s in payload["company_evidence"]])
                    return {
                        "claims": [
                            dict(
                                text="Orion plans a pilot; it does not operate the program.",
                                evidence_ids=["p2"],
                            )
                        ]
                    }
                claim = payload["claims"][0]
                passed = "does not operate" in claim["text"]
                return {
                    "checks": [
                        dict(
                            claim_id=claim["id"],
                            supported=passed,
                            kind_preserved=passed,
                            topic_relevant=True,
                            subject_explicit=True,
                            reason=(
                                "relation unsupported" if not passed else "supported"
                            ),
                            correction="Keep plans distinct from operating a program.",
                            search_query="pilot operator" if not passed else "",
                            supporting_quotes=[
                                dict(
                                    source_id="p2" if passed else "p1",
                                    quote=(
                                        corpus[0]["embedding_text"]
                                        if passed
                                        else initial[0]["context"]
                                    ),
                                )
                            ],
                        )
                    ]
                }

            reviews = []
            queries = []
            revise_section(
                section,
                initial,
                corpus,
                args,
                generate,
                lambda text: dict(model="m", dimensions=2, embedding=[1.0, 0.0]),
                queries,
                reviews,
            )
            self.assertEqual(stages, ["draft", "review", "rerank", "repair", "review"])
            self.assertEqual(len(section["accepted"]), 1)
            self.assertIn("does not operate", section["accepted"][0]["text"])
            self.assertTrue(section["accepted"][0]["checks"]["exact_quotes_verified"])
            self.assertEqual(queries[0]["phase"], "critic_retrieval")
            self.assertFalse(reviews)
            history = json.loads(
                (Path(directory) / "critic_history.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(history), 2)
            self.assertTrue(history[0]["feedback"])

    def test_false_positive_critic_with_invented_quote_cannot_pass_or_loop_forever(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            args = NS(
                output=Path(directory),
                critic_rounds=1,
                top_k=1,
                generation_context=8192,
            )
            section = dict(
                owner_id="owner",
                title="Topic",
                requirement=dict(query="q"),
                evidence=[],
                accepted=[],
            )
            sources = [dict(id="p", document="D", context="Original fact.")]
            stages = []

            def generate(stage, payload, schema):
                stages.append(stage)
                if stage in ("draft", "repair"):
                    return {
                        "claims": [dict(text="Invented relation.", evidence_ids=["p"])]
                    }
                return {
                    "checks": [
                        dict(
                            claim_id=payload["claims"][0]["id"],
                            supported=True,
                            kind_preserved=True,
                            topic_relevant=True,
                            subject_explicit=True,
                            reason="wrong acceptance",
                            correction="",
                            search_query="",
                            supporting_quotes=[
                                dict(source_id="p", quote="Not in original source.")
                            ],
                        )
                    ]
                }

            reviews = []

            def offline(query):
                raise ValueError("fixture unavailable")

            revise_section(section, sources, [], args, generate, offline, [], reviews)
            self.assertFalse(section["accepted"])
            self.assertEqual(stages, ["draft", "review", "repair", "review"])
            self.assertEqual(reviews[-1]["reason"], "critic_unresolved_after_limit")

    def test_no_correction_when_disabled_or_already_valid(self):
        for valid in (True, False):
            with tempfile.TemporaryDirectory() as directory:
                args = NS(
                    output=Path(directory),
                    critic_rounds=0,
                    top_k=1,
                    generation_context=8192,
                )
                section = dict(
                    owner_id="u",
                    title="Topic",
                    requirement=dict(query="q"),
                    evidence=[],
                    accepted=[],
                )

                def generate(stage, payload, schema):
                    if stage == "draft":
                        return {
                            "claims": [
                                dict(text="Firm plans a test.", evidence_ids=["p"])
                            ]
                        }
                    self.assertEqual(stage, "review")
                    return {
                        "checks": [
                            dict(
                                claim_id=payload["claims"][0]["id"],
                                supported=valid,
                                kind_preserved=True,
                                topic_relevant=True,
                                subject_explicit=True,
                                reason="fixture",
                                correction="",
                                search_query="",
                                supporting_quotes=[
                                    dict(source_id="p", quote="Firm plans a test.")
                                ],
                            )
                        ]
                    }

                revise_section(
                    section,
                    [dict(id="p", document="D", context="Firm plans a test.")],
                    [],
                    args,
                    generate,
                    None,
                    [],
                    [],
                )
                self.assertEqual(len(section["accepted"]), int(valid))

    def test_supporting_quote_must_cover_numbers_and_cited_sources(self):
        errors = quote_errors(
            dict(text="Company target is 42.", evidence_ids=["p"]),
            dict(supporting_quotes=[dict(source_id="p", quote="Company target")]),
            {"p": dict(context="Company target is 42.")},
        )
        self.assertIn("critic_quote_does_not_support_numbers", errors)


if __name__ == "__main__":
    unittest.main()
