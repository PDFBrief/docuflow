"""Outline-chain behavior with synthetic sources; never calls remote DB or Ollama."""

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import company_outline_chain as chain


def fixture():
    reports = [
        {
            "paragraph_matches": [
                dict(
                    owner_id="owner",
                    company_paragraph_id="p1",
                    company_name="기업소개",
                    company_page=1,
                    company_content="포장 제품을 제조한다.",
                    notice_content="시험과 인증에 필요한 사업 내용을 설명한다.",
                    notice_paragraph_id="n1",
                    notice_version_id="nv",
                    notice_name="요구사항",
                    notice_page=1,
                )
            ]
        }
    ]
    corpus = [
        dict(
            document_id="d",
            owner_id="owner",
            name="기업소개",
            paragraph_id="p1",
            version_id="v",
            page_number=1,
            paragraph_index=0,
            content="포장 제품을 제조한다.",
            embedding_text="포장 제품을 제조한다.",
            model_name="fixture",
            dimensions=2,
            vector=[1.0, 0.0],
        ),
        dict(
            document_id="d",
            owner_id="owner",
            name="기업소개",
            paragraph_id="p2",
            version_id="v",
            page_number=9,
            paragraph_index=2,
            content="신규 제품 시험 비용은 30만 원이다.",
            embedding_text="가상 자료. 신규 제품 시험 비용은 30만 원이다.",
            model_name="fixture",
            dimensions=2,
            vector=[0.0, 1.0],
        ),
    ]
    corpus.append({**corpus[1], "paragraph_id": "secret", "owner_id": "another-owner"})
    return reports, corpus


class ChainTests(unittest.TestCase):
    def run_fixture(
        self,
        directory,
        *,
        bad_number=False,
        unsupported=False,
        fake_id=False,
        off_topic=False,
        subject_missing=False,
    ):
        reports, corpus = fixture()
        calls = []

        def generate(stage, payload, schema):
            calls.append(stage)
            if stage == "outline":
                return {
                    "sections": [
                        dict(
                            title="시험 준비 비용",
                            query="신규 제품 시험 비용",
                            notice_ids=["n1"],
                            requirement_quote="시험과 인증에 필요한 사업 내용을 설명한다.",
                        )
                    ]
                }
            if stage == "rerank":
                return {
                    "judgments": [
                        dict(
                            source_id=r["id"],
                            relevance="direct" if r["id"] == "p2" else "partial",
                            reason="fixture",
                        )
                        for r in payload["company_sources"]
                    ]
                }
            if stage == "requirement_check":
                return dict(
                    valid=True,
                    question="시험에 필요한 회사 비용은?",
                    reason="정보 요구",
                    required_parts=["P1"],
                )
            if stage == "coverage_check":
                return {
                    "answers": [
                        dict(
                            part=payload["required_parts"][0],
                            status="supported",
                            source_id="p2",
                            quote="가상 자료. 신규 제품 시험 비용은 30만 원이다.",
                            reason="비용 근거",
                        )
                    ]
                }
            raise AssertionError("Source pipeline must not call " + stage)

        args = NS(
            output=Path(directory),
            top_k=1,
            generation_context=8192,
            chain_max_sections=4,
            preview_md=True,
        )
        embedded = []

        def embed(query):
            embedded.append(query)
            return {"model": "fixture", "dimensions": 2, "embedding": [0.0, 1.0]}

        chain.run_chain(reports, corpus, args, generate=generate, embed=embed)
        return calls, embedded

    def test_outline_query_searches_outside_initial_page_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as directory:
            calls, embedded = self.run_fixture(directory)
            p = Path(directory)
            self.assertEqual(
                calls, ["outline", "rerank", "requirement_check", "coverage_check"]
            )
            self.assertEqual(
                embedded,
                [
                    "신규 제품 시험 비용",
                    "시험 준비 비용 시험과 인증에 필요한 사업 내용을 설명한다.",
                ],
            )
            hits = json.loads(
                (p / "expanded_retrieval.json").read_text(encoding="utf-8")
            )[0]
            self.assertEqual(hits["new_paragraph_ids"], ["p2"])
            self.assertEqual(hits["hits"][0]["page_number"], 9)
            self.assertNotIn("secret", json.dumps(hits))
            md = (p / "company_information.md").read_text(encoding="utf-8")
            self.assertIn("신규 제품 시험 비용은 30만 원이다.", md)
            self.assertEqual(
                result_mode := json.loads(
                    (p / "company_information.json").read_text(encoding="utf-8")
                )["mode"],
                "outline_guided_original_sources",
            )
            self.assertNotIn("출처 원문", md)
            result = json.loads(
                (p / "company_information.json").read_text(encoding="utf-8")
            )
            self.assertTrue(result["ready_for_search"])
            self.assertEqual(len(result["units"]), 1)
            self.assertEqual(result["units"][0]["embedding"], [0.0, 1.0])
            self.assertNotIn("evidence", result["units"][0])
            evidence = json.loads((p / "evidence.json").read_text(encoding="utf-8"))[
                "sources"
            ]
            self.assertEqual(len(evidence), 1)
            self.assertTrue(
                all(sid in evidence for sid in result["units"][0]["source_ids"])
            )
            self.assertTrue((p / "query_embeddings.json").exists())
            self.assertEqual(
                json.loads((p / "chain_status.json").read_text(encoding="utf-8"))[
                    "status"
                ],
                "completed",
            )

    def test_original_text_and_existing_vectors_are_reused_without_generation_calls(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            calls, embedded = self.run_fixture(directory)
            result = json.loads(
                (Path(directory) / "company_information.json").read_text(
                    encoding="utf-8"
                )
            )
            unit = result["units"][0]
            self.assertEqual(unit["body"], "신규 제품 시험 비용은 30만 원이다.")
            self.assertEqual(
                unit["embedding_text"], "가상 자료. 신규 제품 시험 비용은 30만 원이다."
            )
            self.assertTrue(unit["embedding_reused"])
            self.assertEqual(len(embedded), 2)
            self.assertEqual(
                calls, ["outline", "rerank", "requirement_check", "coverage_check"]
            )

    def test_empty_outline_fails_explicitly_but_keeps_source_document(self):
        reports, corpus = fixture()
        with tempfile.TemporaryDirectory() as directory:
            args = NS(
                output=Path(directory),
                top_k=1,
                generation_context=8192,
                chain_max_sections=4,
                preview_md=True,
            )
            with self.assertRaises(ValueError):
                chain.run_chain(
                    reports,
                    corpus,
                    args,
                    generate=lambda *a: {"sections": []},
                    embed=lambda q: None,
                )
            p = Path(directory)
            self.assertEqual(
                json.loads((p / "chain_status.json").read_text(encoding="utf-8"))[
                    "status"
                ],
                "failed",
            )
            self.assertIn(
                "포장 제품을 제조한다.",
                (p / "retrieval_review.md").read_text(encoding="utf-8"),
            )

    def test_search_enforces_owner_model_dimension_and_nonzero_vectors(self):
        _, corpus = fixture()
        for query in [
            dict(model="different", dimensions=2, embedding=[0.0, 1.0]),
            dict(model="fixture", dimensions=3, embedding=[0.0, 1.0]),
            dict(model="fixture", dimensions=2, embedding=[0.0, 0.0]),
        ]:
            with self.assertRaises(ValueError):
                chain.search(corpus, "owner", query, 3)

    def test_claim_review_requires_exactly_one_decision_per_claim(self):
        schema = chain.schema_for("review", ["C1"])
        with self.assertRaises(ValueError):
            chain.validate_shape(
                {
                    "checks": [
                        dict(
                            claim_id="C2",
                            supported=True,
                            kind_preserved=True,
                            reason="bad",
                        )
                    ]
                },
                schema,
            )

    def test_requirements_must_quote_notice_not_company_heading(self):
        args = NS(generation_context=8192, chain_max_sections=4)
        notices = [dict(id="n", text="시험 비용을 제시한다.")]

        def bad(stage, payload, schema):
            return {
                "sections": [
                    dict(
                        title="연혁",
                        query="연혁",
                        notice_ids=["n"],
                        requirement_quote="회사 연혁",
                    )
                ]
            }

        reviews = []
        with self.assertRaises(ValueError):
            chain.extract_requirements(notices, args, bad, reviews)
        self.assertEqual(reviews[0]["reason"], "requirement_quote_not_in_notice")

    def test_rerank_rejects_high_cosine_but_off_topic_source(self):
        _, corpus = fixture()
        candidates = [
            {**corpus[0], "cosine": 0.99, "rrf_score": 0.05},
            {**corpus[1], "cosine": 0.4, "rrf_score": 0.02},
        ]
        requirement = dict(
            title="試験費", query="cost", requirement_quote="cost", notice_ids=["n"]
        )

        def generate(stage, payload, schema):
            return {
                "judgments": [
                    dict(
                        source_id=r["id"],
                        relevance="irrelevant" if r["id"] == "p1" else "direct",
                        reason="fixture",
                    )
                    for r in payload["company_sources"]
                ]
            }

        hits, _ = chain.rerank_candidates(
            candidates, requirement, NS(generation_context=8192), generate
        )
        self.assertEqual([h["paragraph_id"] for h in hits], ["p2"])
        self.assertEqual(hits[0]["cosine"], 0.4)

    def test_missing_rerank_decision_does_not_admit_candidate(self):
        _, corpus = fixture()
        candidates = [{**corpus[0], "cosine": 0.9, "rrf_score": 0.1}]
        hits, judgments = chain.rerank_candidates(
            candidates,
            dict(title="free"),
            NS(generation_context=8192),
            lambda *a: {"judgments": []},
        )
        self.assertFalse(hits)
        self.assertEqual(judgments[0]["relevance"], "unreviewed")


if __name__ == "__main__":
    unittest.main()
