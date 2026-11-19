"""Eligibility table and submission checklist: generic rules over any notice."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.llm.yhs import checklists
from app.services.llm.yhs.presentation import for_model


def record(title, quote, category="eligibility", parts=()):
    return {"status": "supported" if parts else "missing_evidence",
            "requirement": {"category": category, "title": title, "requirement_quote": quote},
            "parts": [{"quote": q, "source_id": sid, "status": "supported"} for q, sid in parts]}


REQUIREMENTS = [
    record("소재지 요건", "○○시에 본사를 둔 기업", parts=[("본사 소재지 ○○시 △△구", "p1")]),
    record("체납 제외", "국세·지방세 체납 기업 제외"),
    record("고용 현황", "근로자 수 기재", category="applicant_requirement", parts=[("근로자 47명", "p2")]),
    record("업력 요건", "창업 3년 이상", parts=[("설립일 2018년", "p3"), ("설립일 2018년", "p3")]),
]
SOURCES = {"p1": {"document": "회사소개서.pdf", "page": 1}, "p3": {"document": "등기부.pdf", "page": 2}}


def run(coroutine):
    return asyncio.run(coroutine)


def answering(*answers):
    calls = []
    async def ask(system, payload, schema, **kw):
        calls.append(payload)
        return answers[len(calls) - 1](payload)
    ask.calls = calls
    return ask


class EligibilityTests(unittest.TestCase):
    def test_only_eligibility_items_with_their_own_evidence(self):
        items = checklists.eligibility_items(REQUIREMENTS, SOURCES)
        self.assertEqual([i["title"] for i in items], ["소재지 요건", "체납 제외", "업력 요건"])
        self.assertEqual(items[0]["evidence"][0], {"id": "Q1-1", "text": "본사 소재지 ○○시 △△구",
                                                    "document": "회사소개서.pdf", "page": 1})
        self.assertEqual(items[1]["evidence"], [])
        self.assertEqual(len(items[2]["evidence"]), 1)   # repeated quote kept once

    def test_verdicts_need_cited_evidence_whatever_the_model_says(self):
        items = checklists.eligibility_items(REQUIREMENTS, SOURCES)
        def judge(payload):
            return {"judgments": [
                {"item_id": "Q1", "condition_type": "required", "verdict": "met", "evidence_ids": ["Q1-1"], "reason": "소재지 일치"},
                # Silence in the uploads is not proof that an exclusion does not apply.
                {"item_id": "Q2", "condition_type": "exclusion", "verdict": "met", "evidence_ids": [], "reason": "체납 언급 없음"},
                # Another item's evidence cannot support this item.
                {"item_id": "Q3", "condition_type": "required", "verdict": "met", "evidence_ids": ["Q1-1"], "reason": "x"}]}
        rows = run(checklists.judge_eligibility(items, ask=answering(judge)))
        self.assertEqual([r["verdict"] for r in rows], ["met", "unknown", "unknown"])
        self.assertEqual(rows[0]["evidence"][0]["document"], "회사소개서.pdf")
        self.assertEqual(rows[1]["condition_type"], "exclusion")
        self.assertEqual(checklists.eligibility_summary(rows), {"total": 3, "met": 1, "not_met": 0, "unknown": 2})

    def test_missing_or_repeated_judgment_is_unknown(self):
        items = checklists.eligibility_items(REQUIREMENTS, SOURCES)
        judged = {"item_id": "Q1", "condition_type": "required", "verdict": "not_met", "evidence_ids": ["Q1-1"], "reason": "r"}
        rows = run(checklists.judge_eligibility(items, ask=answering(lambda p: {"judgments": [judged, judged]})))
        self.assertEqual([r["verdict"] for r in rows], ["unknown"] * 3)
        self.assertTrue(all(r["reason"] for r in rows))

    def test_labels_shown_to_the_model_are_korean(self):
        shown = for_model({"items": [{"verdict": "unknown", "condition_type": "exclusion"}],
                           "eligibility_summary": {"total": 1, "met": 0, "not_met": 0, "unknown": 1}})
        self.assertEqual(shown["items"][0]["verdict"], "확인 필요")
        self.assertEqual(shown["eligibility_summary"]["확인 필요"], 1)


PARAGRAPHS = [
    {"id": "a", "document": "공고.hwp", "page": 3, "distance": 0.2, "text": "제출서류 | 1 | 신청서 [서식 1] | 2 | 사업자등록증 사본"},
    {"id": "b", "document": "공고.pdf", "page": 3, "distance": 0.21, "text": "제출서류 | 1 | 신청서 [서식 1] | 2 | 사업자등록증 사본"},
    {"id": "c", "document": "공고.pdf", "page": 4, "distance": 0.4, "text": "※ 국세·지방세 완납증명서 (홈택스 발급)"},
]


class SubmissionTests(unittest.TestCase):
    def test_same_text_in_two_attachments_is_read_once(self):
        self.assertEqual([r["id"] for r in checklists.notice_selection(PARAGRAPHS)], ["a", "c"])

    def test_documents_must_quote_the_notice(self):
        selected = checklists.notice_selection(PARAGRAPHS)
        def extract(payload):
            return {"documents": [
                {"name": "신청서", "form": "서식 1", "requirement": "required", "issuer": "", "paragraph_id": "P1", "quote": "신청서 [서식 1]"},
                {"name": "신청서", "form": "", "requirement": "required", "issuer": "", "paragraph_id": "P1", "quote": "신청서"},
                {"name": "완납증명서", "form": "", "requirement": "required", "issuer": "홈택스", "paragraph_id": "P2", "quote": "국세·지방세 완납증명서"},
                {"name": "재무제표", "form": "", "requirement": "required", "issuer": "", "paragraph_id": "P2", "quote": "표준재무제표"}]}
        documents = run(checklists.extract_submission_documents(selected, ask=answering(extract)))
        self.assertEqual([d["name"] for d in documents], ["신청서", "완납증명서"])
        self.assertEqual(documents[1]["notice_page"], 4)

    def test_upload_status_from_matches(self):
        documents = [{"name": "신청서", "form": "서식 1", "necessity": "required"},
                     {"name": "사업자등록증", "form": "", "necessity": "required"},
                     {"name": "완납증명서", "form": "", "necessity": "required"}]
        files = [{"id": "f1", "name": "신청서_우리회사.hwp", "preview": "지원신청서"},
                 {"id": "f2", "name": "scan001.pdf", "preview": "등록번호"}]
        def match(payload):
            return {"matches": [{"doc_id": "D1", "file_ids": ["F1"], "confidence": "high"},
                                {"doc_id": "D2", "file_ids": ["F2"], "confidence": "low"},
                                {"doc_id": "D3", "file_ids": [], "confidence": "high"}]}
        rows = run(checklists.match_uploads(documents, files, ask=answering(match)))
        self.assertEqual([r["submission_status"] for r in rows], ["uploaded", "check", "missing"])
        self.assertEqual(rows[0]["files"], ["신청서_우리회사.hwp"])
        self.assertEqual(checklists.submission_summary(rows), {"total": 3, "uploaded": 1, "check": 1, "missing": 1})

    def test_no_uploads_means_every_document_is_missing_without_asking(self):
        ask = answering()
        rows = run(checklists.match_uploads([{"name": "신청서", "form": "", "necessity": "required"}], [], ask=ask))
        self.assertEqual(rows[0]["submission_status"], "missing")
        self.assertEqual(ask.calls, [])


class FakeRepository:
    def __init__(self):
        self.embed_query = None
    async def get_check_inputs(self, owner_id):
        return {"document_id": "doc-1", "preparation_id": "prep-1", "document_status": "ready", "requirements": REQUIREMENTS}
    async def get_paragraph_sources(self, owner_id, ids):
        return SOURCES


class ToolTests(unittest.TestCase):
    def test_eligibility_table_is_judged_once_per_A_and_then_reused(self):
        from app.services.llm.yhs.tools import InformationRetrievalTools
        tools = InformationRetrievalTools(company_repository=FakeRepository(), announcement_gateway=None)
        judged = []
        async def judge(items, ask=None):
            judged.append(len(items))
            return [checklists.settle_eligibility(item, None) for item in items]
        with tempfile.TemporaryDirectory() as root, \
                patch("app.services.llm.yhs.tools._storage", return_value=Path(root)), \
                patch.object(checklists, "judge_eligibility", judge):
            first = run(tools.get_eligibility_table("owner-1"))
            second = run(tools.get_eligibility_table("owner-1"))
            cached = list((Path(root) / "company-information" / "owner-1" / "prep-1" / "doc-1").glob("eligibility-*.json"))
        self.assertEqual(judged, [3])
        self.assertEqual(len(cached), 1)
        self.assertEqual(first["eligibility_summary"], second["eligibility_summary"])
        self.assertIn("공고에서 뽑은 지원 자격 3개", first["note"])

    def test_registered_for_the_agent(self):
        from app.services.llm.yhs.registry import TOOL_MODELS, TOOL_DESCRIPTIONS
        from app.services.llm.yhs.runtime import COMPANY_TOOL_NAMES
        for name in ("get_eligibility_table", "get_submission_checklist"):
            self.assertIn(name, TOOL_MODELS)
            self.assertIn(name, TOOL_DESCRIPTIONS)
            self.assertIn(name, COMPANY_TOOL_NAMES)
