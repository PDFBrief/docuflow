"""Hierarchy and company drafting contract, using explicitly synthetic evidence."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

spec = importlib.util.spec_from_file_location(
    "company_hierarchy_script",
    Path(__file__).parents[1] / "scripts/test_document_page_similarity.py",
)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def evidence(owner="owner1", score=0.8):
    return dict(
        owner_id=owner,
        notice_version_id="av",
        notice_paragraph_id="ap",
        notice_name="공고",
        notice_page=1,
        notice_content="제품을 설명하세요.",
        company_paragraph_id="bp",
        company_content="회사는 재생 원단 제품을 제조한다.",
        company_name="회사소개서",
        company_page=1,
        similarity=score,
    )


def selected(source_id, quote):
    return {"source_id": source_id, "quote": quote}


def pipeline(
    directory, rows, *, kind="descriptive", relevant=True, context=True, meaning=True
):
    calls = []

    def generate(payload):
        calls.append(payload)
        return {
            "reviews": [
                dict(
                    candidate_id=c["id"],
                    relevant=relevant,
                    context_complete=context,
                    meaning_preserved=meaning,
                    kind=kind,
                    reason="synthetic verdict",
                )
                for c in payload["candidates"]
            ]
        }

    args = NS(output=Path(directory), top_k=3, retrieval_only=False)
    script.write_company_information(
        [{"paragraph_matches": rows}], args, generate=generate
    )
    return (
        json.loads((args.output / "company_facts.json").read_text(encoding="utf-8")),
        calls,
    )


class DraftTests(unittest.TestCase):
    def test_short_snapshot_audit_does_not_connect_to_database(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            requirement = dict(
                title="bad", query="bad", notice_ids=["n"], requirement_quote="1\n2"
            )
            for filename, value in [
                ("outline", [dict(owner_id="u", sections=[requirement])]),
                ("notice_corpus", [dict(id="n", text="1\n2")]),
                ("paragraph_corpus", []),
            ]:
                (folder / (filename + ".json")).write_text(
                    json.dumps(value), encoding="utf-8"
                )
            with patch(
                "sys.argv",
                [
                    "script",
                    "--audit-snapshot",
                    str(folder),
                    "--output",
                    str(folder / "audit"),
                ],
            ), patch.object(
                script,
                "get_engine",
                side_effect=AssertionError("Audit must not use DB"),
            ):
                script.main()
            report = json.loads(
                (folder / "audit/coverage_audit.json").read_text(encoding="utf-8")
            )
            self.assertFalse(report["entire_A_approved"])
            self.assertEqual(report["audits"][0]["model_calls"], 0)

    def test_automatic_selection_prefers_multiple_files_over_pdfbrief(self):
        rows = [
            dict(
                announcement_id="PDF",
                owner_id="other",
                uploaded=1,
                files=["PDFBrief.pptx"],
            ),
            dict(
                announcement_id="COMPANY",
                owner_id="2398",
                uploaded=4,
                files=["소개서", "재무", "실적", "계획"],
            ),
        ]
        chosen = script.choose_validation_candidate(rows)
        self.assertEqual(chosen["announcement_id"], "COMPANY")
        self.assertEqual(chosen["owner_id"], "2398")
        self.assertNotIn("PBLN_000000000127476", script.DEVELOPMENT_ANNOUNCEMENTS)
        self.assertNotIn("PBLN_000000000127627", script.DEVELOPMENT_ANNOUNCEMENTS)

    def test_single_file_never_silently_becomes_automatic_validation_target(self):
        with self.assertRaises(ValueError):
            script.choose_validation_candidate(
                [
                    dict(
                        announcement_id="PDF",
                        owner_id="other",
                        uploaded=1,
                        files=["PDFBrief.pptx"],
                    )
                ]
            )

    def test_review_retry_and_cache_do_not_reuse_old_extraction_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            args = NS(
                output=Path(directory), generation_context=8192, generation_attempts=2
            )
            answer = {
                "reviews": [
                    dict(
                        candidate_id="F1",
                        relevant=True,
                        context_complete=True,
                        meaning_preserved=True,
                        kind="descriptive",
                        reason="fixture",
                    )
                ]
            }
            llm = NS(
                model="fixture",
                gpu_layers=0,
                keep_alive="1m",
                _post=Mock(
                    side_effect=[
                        {"done": True, "response": '{"wrong": []}'},
                        {"done": True, "response": json.dumps(answer)},
                    ]
                ),
            )
            payload = {
                "_phase": "review",
                "company_sources": {"S1": {"text": "원문 기반 회사정보"}},
                "candidates": [{"id": "F1"}],
            }
            self.assertEqual(
                script.generate_company_response(llm, payload, args), answer
            )
            self.assertEqual(
                script.generate_company_response(llm, payload, args), answer
            )
            self.assertEqual(llm._post.call_count, 2)
            self.assertEqual(script.FACT_RECIPE, "source-paragraph-v3")
            self.assertNotIn(
                "quote",
                script.response_schema("review", payload)["properties"]["reviews"][
                    "items"
                ]["properties"],
            )

    def test_wrong_source_invented_numbers_and_instruction_quotes_rejected(self):
        source = {"text": "수출을 하지 않는다. 매출액은 검토 중이다.", "reference": {}}
        for fact in [
            selected("wrong", "수출을 하지 않는다."),
            selected("S1", "매출액 3억 원"),
            selected("S1", "회사 원문에서 완결된 사실을 추출한다."),
        ]:
            self.assertTrue(script.check_candidate(fact, {"S1": source})[0])
        errors, ref = script.check_candidate(
            selected("S1", "수출을 하지 않는다."), {"S1": source}
        )
        self.assertFalse(errors)
        self.assertEqual(
            source["text"][ref["source_start"] : ref["source_end"]], ref["quote"]
        )

    def test_generic_prose_bullets_table_and_negation_keep_full_context(self):
        for text in [
            "• Overseas sales are not offered.",
            "견적은 미확정이며 변경될 수 있다.",
            "指標 | 2032目標 | 2033目標\n雇用 | 7人 | 11人",
            "12.5 kg / 건, 확정 실적 아님.",
        ]:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                row = {
                    **evidence(),
                    "company_content": text,
                    "company_input": "머리글\n" + text,
                }
                report, _ = pipeline(directory, [row])
                fact = report["facts"][0]
                self.assertEqual(fact["quote"], text)
                self.assertIn(text, fact["evidence"][0]["context"])
                self.assertIn("머리글", fact["evidence"][0]["context"])
                self.assertFalse(fact["checks"]["real_world_verified"])

    def test_unknown_classification_is_pending_not_discarded_or_confirmed(self):
        with tempfile.TemporaryDirectory() as directory:
            report, _ = pipeline(directory, [evidence()], kind="unknown")
            self.assertFalse(report["facts"])
            self.assertEqual(len(report["pending_facts"]), 1)
            self.assertEqual(
                report["pending_facts"][0]["quote"], evidence()["company_content"]
            )
            md = (Path(directory) / "company_information.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("확인 필요 근거 — 확정 실적으로 사용 금지", md)
            self.assertIn(evidence()["company_content"], md)

    def test_review_format_failure_keeps_exact_quote_as_pending(self):
        with tempfile.TemporaryDirectory() as directory:

            def generate(payload):
                if payload["_phase"] == "review":
                    return {"reviews": "invalid"}
                sid, source = next(iter(payload["company_sources"].items()))
                return {"facts": [selected(sid, source["text"])]}

            args = NS(output=Path(directory), top_k=3, retrieval_only=False)
            script.write_company_information(
                [{"paragraph_matches": [evidence()]}], args, generate=generate
            )
            report = json.loads(
                (args.output / "company_facts.json").read_text(encoding="utf-8")
            )
            self.assertFalse(report["facts"])
            self.assertEqual(
                report["pending_facts"][0]["quote"], evidence()["company_content"]
            )

    def test_empty_model_response_cannot_make_nonempty_source_document_empty(self):
        for answer in [{"facts": []}, {"reviews": []}]:
            with tempfile.TemporaryDirectory() as directory:
                args = NS(output=Path(directory), top_k=3, retrieval_only=False)
                calls = []

                def generate(payload):
                    calls.append(payload["_phase"])
                    return answer

                script.write_company_information(
                    [{"paragraph_matches": [evidence()]}], args, generate=generate
                )
                report = json.loads(
                    (args.output / "company_facts.json").read_text(encoding="utf-8")
                )
                self.assertFalse(report["facts"])
                self.assertEqual(
                    report["pending_facts"][0]["quote"], evidence()["company_content"]
                )
                self.assertIn(
                    evidence()["company_content"],
                    (args.output / "company_information.md").read_text(
                        encoding="utf-8"
                    ),
                )
                self.assertEqual(calls, ["review"])

    def test_model_connection_failure_retains_original_and_context(self):
        with tempfile.TemporaryDirectory() as directory:
            args = NS(output=Path(directory), top_k=3, retrieval_only=False)
            script.write_company_information(
                [{"paragraph_matches": [evidence()]}],
                args,
                generate=Mock(side_effect=script.httpx.ConnectError("fixture offline")),
            )
            report = json.loads(
                (args.output / "company_facts.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                report["pending_facts"][0]["quote"], evidence()["company_content"]
            )
            self.assertFalse(
                report["pending_facts"][0]["checks"]["real_world_verified"]
            )

    def test_old_failure_extra_metadata_does_not_block_exact_selection(self):
        # Reproduce the failure mechanism without using a real notice as holdout data.
        source = {"text": "기간 | 작업\n1분기 | 규격 확정", "reference": {}}
        old = dict(
            source_id="S1",
            quote="1분기 | 규격 확정",
            kind="unknown",
            scope="회사 원문",
            qualifiers=["document: invented.docx"],
        )
        self.assertFalse(script.check_candidate(old, {"S1": source})[0])
        # The obsolete model fields are never persisted as company facts in v2.
        self.assertNotIn("qualifiers", script.check_candidate(old, {"S1": source})[1])

    def test_context_or_negation_failure_never_becomes_confirmed(self):
        for checks in [{"context": False}, {"meaning": False}]:
            with tempfile.TemporaryDirectory() as directory:
                report, _ = pipeline(directory, [evidence()], **checks)
                self.assertFalse(report["facts"])
                self.assertEqual(len(report["pending_facts"]), 1)
                self.assertEqual(report["pending_facts"][0]["kind"], "unknown")

    def test_plan_and_target_are_preserved_as_such(self):
        for kind in ["plan", "target"]:
            with tempfile.TemporaryDirectory() as directory:
                report, _ = pipeline(
                    directory,
                    [{**evidence(), "company_content": "2033년 채용 목표는 11명이다."}],
                    kind=kind,
                )
                self.assertEqual(report["facts"][0]["kind"], kind)
                self.assertNotEqual(report["facts"][0]["kind"], "actual")

    def test_irrelevant_sources_do_not_enter_company_document(self):
        with tempfile.TemporaryDirectory() as directory:
            report, _ = pipeline(directory, [evidence()], relevant=False)
            self.assertFalse(report["facts"])
            self.assertFalse(report["pending_facts"])

    def test_review_once_per_source_without_extraction_even_with_multiple_notice_paths(
        self,
    ):
        rows = [
            evidence(),
            {**evidence(), "notice_paragraph_id": "ap2"},
            evidence(score=0.6),
        ]
        with tempfile.TemporaryDirectory() as directory:
            report, calls = pipeline(directory, rows)
            self.assertEqual([p["_phase"] for p in calls], ["review"])
            self.assertEqual(len(report["facts"]), 1)
            self.assertEqual(len(report["facts"][0]["notice_references"]), 2)
            source = next(iter(calls[0]["company_sources"].values()))
            self.assertEqual(set(source), {"text", "context"})
            self.assertNotIn("document", source)

    def test_owners_never_merge(self):
        with tempfile.TemporaryDirectory() as directory:
            report, calls = pipeline(directory, [evidence(), evidence("owner2")])
            self.assertEqual(len(report["facts"]), 2)
            self.assertEqual(len(calls), 2)

    def test_resume_retrieval_only_does_not_use_database_or_confirm_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "retrieval.json"
            path.write_text(
                json.dumps(
                    {
                        "top_k_per_stage": 3,
                        "documents": [{"paragraph_matches": [evidence()]}],
                    }
                ),
                encoding="utf-8",
            )
            with patch(
                "sys.argv",
                ["script", "--resume-retrieval", str(path), "--retrieval-only"],
            ), patch.object(
                script, "get_engine", side_effect=AssertionError("DB must not be used")
            ):
                script.main()
            report = json.loads(
                (path.parent / "company_facts.json").read_text(encoding="utf-8")
            )
            self.assertFalse(report["facts"])
            self.assertEqual(len(report["pending_facts"]), 1)
            self.assertIn(
                evidence()["company_content"],
                (path.parent / "company_information.md").read_text(encoding="utf-8"),
            )
            self.assertTrue(report["sources"])

    def test_holdout_rejects_all_notices_used_for_development_or_duplicate_files(self):
        manifest = {
            "announcement_id": "UNSEEN",
            "excluded_announcement_ids": list(script.DEVELOPMENT_ANNOUNCEMENTS),
            "excluded_attachment_sha256": ["same-file"],
        }
        for ann, checksum in [(a, "new") for a in script.DEVELOPMENT_ANNOUNCEMENTS] + [
            ("UNSEEN", "same-file")
        ]:
            with self.assertRaises(ValueError):
                script.validate_holdout_reports(
                    [
                        {
                            "announcement_id": ann,
                            "document_matches": [
                                {"announcement_id": ann, "notice_file_hash": checksum}
                            ],
                        }
                    ],
                    manifest,
                )
        script.validate_holdout_reports(
            [
                {
                    "announcement_id": "UNSEEN",
                    "document_matches": [
                        {"announcement_id": "UNSEEN", "notice_file_hash": "different"}
                    ],
                }
            ],
            manifest,
        )


@unittest.skipUnless(
    os.getenv("RUN_HIERARCHY_DB_TESTS") == "1",
    "Local PostgreSQL temporary table test opt-in",
)
class HierarchySQLTests(unittest.TestCase):
    def test_each_stage_stays_inside_previous_top_three_candidates(self):
        from sqlalchemy import create_engine, text
        from app.core.config import get_database_url

        engine = create_engine(get_database_url(), hide_parameters=True)
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                definitions = {
                    "users": "id uuid,username text",
                    "announcements": "id text,title text",
                    "documents": "id uuid,name text,owner_id uuid,preparation_id uuid,source_type text,announcement_id text,deleted_at timestamptz",
                    "document_versions": "id uuid,document_id uuid,is_current boolean,artifacts jsonb,sha256 text",
                    "embeddings": "id uuid,version_id uuid,model_id text,dimensions integer",
                    "embedding_models": "id text,model_name text,revision text",
                    "embedding_vectors": "embedding_id uuid,embedding vector",
                    "preparations": "id uuid,owner_id uuid,announcement_id text",
                    "document_page_embeddings": "version_id uuid,page_number integer,summary text,embedding_model text,dimensions integer,embedding vector",
                    "document_paragraphs": "id uuid,version_id uuid,page_number integer,paragraph_index integer,content text,embedding_text text,input_hash text",
                    "document_paragraph_embeddings": "paragraph_id uuid,model_id text,dimensions integer,embedding vector,input_hash text",
                    "document_paragraph_blocks": "paragraph_id uuid,block_id uuid,source_role text,source_start integer,source_end integer,source_order integer",
                }
                for table, columns in definitions.items():
                    connection.exec_driver_sql(
                        f"CREATE TEMP TABLE {table} ({columns}) ON COMMIT DROP"
                    )
                connection.execute(
                    text(
                        "INSERT INTO embedding_models VALUES ('same','fixture','revision1')"
                    )
                )
                owner = uuid4()
                versions = {}
                for name, side, vector in [
                    ("B", "user_upload", [1, 0]),
                    ("B2", "user_upload", [1, 0]),
                    ("A1", "announcement", [1, 0]),
                    ("A2", "announcement", [0.8, 0.6]),
                    ("A3", "announcement", [0, 1]),
                    ("A4", "announcement", [-1, 0]),
                ]:
                    did, vid, eid, pid = uuid4(), uuid4(), uuid4(), uuid4()
                    versions[name] = vid
                    if name == "B":
                        source_id = did
                    params = dict(
                        d=did,
                        v=vid,
                        e=eid,
                        p=pid,
                        n=name,
                        s=side,
                        o=owner,
                        vec=json.dumps(vector),
                        content=(
                            "회사는 재생 원단 제품을 제조한다."
                            if name == "B"
                            else "제품 설명"
                        ),
                    )
                    connection.execute(
                        text(
                            "INSERT INTO documents VALUES (:d,:n,:o,NULL,:s,'TEST',NULL)"
                        ),
                        params,
                    )
                    connection.execute(
                        text(
                            "INSERT INTO document_versions VALUES (:v,:d,true,'{}'::jsonb,CAST(:v AS text))"
                        ),
                        params,
                    )
                    connection.execute(
                        text("INSERT INTO embeddings VALUES (:e,:v,'same',2)"), params
                    )
                    connection.execute(
                        text(
                            "INSERT INTO embedding_vectors VALUES (:e,CAST(:vec AS vector))"
                        ),
                        params,
                    )
                    connection.execute(
                        text(
                            "INSERT INTO document_page_embeddings VALUES (:v,1,:content,'fixture',2,CAST(:vec AS vector))"
                        ),
                        params,
                    )
                    connection.execute(
                        text(
                            "INSERT INTO document_paragraphs VALUES (:p,:v,1,0,:content,:content,'h')"
                        ),
                        params,
                    )
                    connection.execute(
                        text(
                            "INSERT INTO document_paragraph_embeddings VALUES (:p,'same',2,CAST(:vec AS vector),'h')"
                        ),
                        params,
                    )
                prep = uuid4()
                connection.execute(
                    text("INSERT INTO preparations VALUES (:p,:o,'TEST')"),
                    {"p": prep, "o": owner},
                )
                connection.execute(
                    text(
                        "UPDATE documents SET preparation_id=:p WHERE source_type='user_upload'"
                    ),
                    {"p": prep},
                )
                connection.execute(
                    text("INSERT INTO users VALUES (:o,'test-user')"), {"o": owner}
                )
                connection.execute(
                    text(
                        "INSERT INTO announcements VALUES ('TEST','새로운  공고 제목')"
                    )
                )
                named = NS(
                    username="TEST-USER",
                    owner_id=None,
                    announcement_title="새로운 공고 제목",
                    announcement_id=None,
                )
                script.resolve_named_target(connection, named)
                self.assertEqual(named.owner_id, owner)
                self.assertEqual(named.announcement_id, "TEST")
                connection.execute(
                    text(
                        "UPDATE announcements SET title='[지역] 새로운-공고 제목' WHERE id='TEST'"
                    )
                )
                prefixed = NS(
                    username="test-user",
                    owner_id=None,
                    announcement_title="새로운 공고 제목",
                    announcement_id=None,
                )
                script.resolve_named_target(connection, prefixed)
                self.assertEqual(prefixed.announcement_id, "TEST")
                missing_owner = NS(
                    username=None,
                    owner_id=uuid4(),
                    announcement_title="새로운 공고 제목",
                    announcement_id=None,
                )
                with self.assertRaises(ValueError):
                    script.resolve_named_target(connection, missing_owner)
                selection = NS(
                    announcement_id=None, owner_id=None, exclude_announcement_id=[]
                )
                script.setup_holdout(connection, selection)
                self.assertEqual(selection.announcement_id, "TEST")
                self.assertEqual(selection.owner_id, owner)
                from scripts.company_outline_chain import load_corpus

                corpus = load_corpus(connection, [source_id])
                self.assertTrue(corpus)
                self.assertEqual({r["document_id"] for r in corpus}, {str(source_id)})
                self.assertEqual({r["owner_id"] for r in corpus}, {str(owner)})
                self.assertEqual(corpus[0]["vector"], [1.0, 0.0])
                from scripts.company_outline_chain import load_notice_corpus

                notice_rows = load_notice_corpus(
                    connection, [{"announcement_id": "TEST"}]
                )
                self.assertEqual(
                    {r["document"] for r in notice_rows}, {"A1", "A2", "A3", "A4"}
                )
                self.assertTrue(
                    all(r["announcement_id"] == "TEST" for r in notice_rows)
                )
                args = NS(announcement_id="TEST", top_k=3, preview_length=50)
                report = script.hierarchical_compare(connection, source_id, args)
                allowed = {versions["A1"], versions["A2"], versions["A3"]}
                self.assertEqual(
                    {r["notice_version_id"] for r in report["document_matches"]},
                    allowed,
                )
                self.assertEqual(len(report["page_matches"]), 3)
                self.assertEqual(
                    {r["notice_version_id"] for r in report["page_matches"]}, allowed
                )
                self.assertEqual(
                    {r["notice_version_id"] for r in report["paragraph_matches"]},
                    allowed,
                )
                self.assertTrue(
                    all(
                        r["company_content"].startswith("회사")
                        for r in report["paragraph_matches"]
                    )
                )
                args.excluded_hashes = [str(versions["A1"])]
                held_out = script.hierarchical_compare(connection, source_id, args)
                self.assertNotIn(
                    versions["A1"],
                    {r["notice_version_id"] for r in held_out["document_matches"]},
                )
                self.assertEqual(len(held_out["document_matches"]), 3)
                connection.execute(text("DELETE FROM document_page_embeddings"))
                empty = script.hierarchical_compare(connection, source_id, args)
                self.assertFalse(empty["paragraph_matches"])
                self.assertTrue(
                    any(
                        "no_comparable_page_vectors" in reason
                        for reason in empty["missing"]
                    )
                )
            finally:
                transaction.rollback()
        engine.dispose()
