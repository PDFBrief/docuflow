"""Eligibility table and submission checklist: generic rules over any notice."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.llm.yhs import checklists
from app.services.llm.yhs.presentation import for_model


NOTICE = [
    {"id": "n1", "document": "공고.hwp", "page": 2, "distance": 0.1,
     "text": "신청자격 | ○○시에 본사를 둔 창업 3년 이상 중소기업"},
    {"id": "n2", "document": "공고.hwp", "page": 2, "distance": 0.2,
     "text": "신청 제외 대상 : 국세·지방세 체납 기업, 휴·폐업 중인 기업"},
]
CRITERIA = [
    {"title": "소재지 요건", "criterion": "○○시에 본사를 둔", "condition_type": "required", "notice_document": "공고.hwp", "notice_page": 2},
    {"title": "체납 제외", "criterion": "국세·지방세 체납 기업", "condition_type": "exclusion", "notice_document": "공고.hwp", "notice_page": 2},
    {"title": "업력 요건", "criterion": "창업 3년 이상", "condition_type": "required", "notice_document": "공고.hwp", "notice_page": 2},
]
EVIDENCE = [
    [{"text": "본사 소재지 ○○시 △△구", "document": "회사소개서.pdf", "page": 1}],
    [],
    [{"text": "설립일 2018년", "document": "등기부.pdf", "page": 2}],
]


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
    def test_criteria_must_quote_the_notice(self):
        def extract(payload):
            return {"criteria": [
                {"title": "소재지", "condition_type": "required", "paragraph_id": "P1", "quote": "○○시에 본사를 둔"},
                {"title": "체납", "condition_type": "exclusion", "paragraph_id": "P2", "quote": "국세·지방세 체납 기업"},
                {"title": "체납 중복", "condition_type": "exclusion", "paragraph_id": "P2", "quote": "국세·지방세 체납 기업"},
                # Not in the notice text: invented by the model.
                {"title": "매출", "condition_type": "required", "paragraph_id": "P1", "quote": "매출 10억 이상"}]}
        criteria = run(checklists.extract_eligibility_criteria(NOTICE, ask=answering(extract)))
        self.assertEqual([c["title"] for c in criteria], ["소재지", "체납"])
        self.assertEqual(criteria[1]["condition_type"], "exclusion")
        self.assertEqual(criteria[0]["notice_page"], 2)
        self.assertEqual(run(checklists.extract_eligibility_criteria([], ask=answering())), [])

    def test_company_evidence_prefers_original_text_and_skips_rejected(self):
        rows = [{"content": "요약", "verification_status": "verified",
                 "source_refs": [{"text": "본사 소재지 ○○시", "document_name": "소개서.pdf", "page_number": 1}]},
                {"content": "관련 없음", "verification_status": "rejected", "source_refs": []},
                {"content": "설립 2018년", "verification_status": "pending", "source_refs": []},
                {"content": "x", "verification_status": "verified",
                 "source_refs": [{"text": "본사 소재지 ○○시", "document_name": "소개서.pdf", "page_number": 1}]}]
        self.assertEqual(checklists.company_evidence(rows), [
            {"text": "본사 소재지 ○○시", "document": "소개서.pdf", "page": 1},
            {"text": "설립 2018년", "document": None, "page": None}])

    def test_verdicts_need_cited_evidence_whatever_the_model_says(self):
        items = checklists.eligibility_items(CRITERIA, EVIDENCE)
        self.assertEqual(items[0]["evidence"][0]["id"], "Q1-1")
        def judge(payload):
            return {"judgments": [
                {"item_id": "Q1", "verdict": "met", "evidence_ids": ["Q1-1"], "reason": "소재지 일치"},
                # Silence in the uploads is not proof that an exclusion does not apply.
                {"item_id": "Q2", "verdict": "met", "evidence_ids": [], "reason": "체납 언급 없음"},
                # Another item's evidence cannot support this item.
                {"item_id": "Q3", "verdict": "met", "evidence_ids": ["Q1-1"], "reason": "x"}]}
        rows = run(checklists.judge_eligibility(items, ask=answering(judge)))
        self.assertEqual([r["verdict"] for r in rows], ["met", "unknown", "unknown"])
        self.assertEqual(rows[0]["evidence"][0]["document"], "회사소개서.pdf")
        self.assertEqual(rows[1]["condition_type"], "exclusion")
        summary = checklists.eligibility_summary(rows)
        self.assertEqual(summary, {"total": 3, "met": 1, "not_met": 0, "unknown": 2})
        self.assertIn("충족 1개", checklists.eligibility_sentence(summary))

    def test_missing_or_repeated_judgment_is_unknown(self):
        items = checklists.eligibility_items(CRITERIA, EVIDENCE)
        judged = {"item_id": "Q1", "verdict": "not_met", "evidence_ids": ["Q1-1"], "reason": "r"}
        rows = run(checklists.judge_eligibility(items, ask=answering(lambda p: {"judgments": [judged, judged]})))
        self.assertEqual([r["verdict"] for r in rows], ["unknown"] * 3)
        self.assertTrue(all(r["reason"] for r in rows))

    def test_quote_check_ignores_spacing_and_symbols_but_not_words(self):
        self.assertTrue(checklists.quoted_in("제품·서비스를 보유한", "2) 제품•서비스를  보유한 창업기업"))
        self.assertFalse(checklists.quoted_in("매출 10억 이상", "2) 제품•서비스를 보유한 창업기업"))

    def test_conditions_are_chosen_among_the_requirements_of_A(self):
        requirements = [
            {"status": "partial", "requirement": {"title": "작성 항목", "requirement_quote": "2) 조건 B를 갖춘 기업"},
             "parts": [{"quote": "B 보유", "source_id": "p1", "status": "partial"}]},
            {"status": "missing_evidence", "requirement": {"title": "x", "requirement_quote": "지원금 100만원"}},
            {"status": "missing_evidence", "requirement": {"title": "y", "requirement_quote": "지원금  100만원"}},
            {"status": "invalid_requirement", "requirement": {"title": "z", "requirement_quote": "무효"}},
            {"status": "budget_exhausted", "requirement": {"title": "w", "requirement_quote": "C에 해당하는 기업 제외"}},
        ]
        candidates = checklists.requirement_candidates(requirements, {"p1": {"document": "a.pdf", "page": 2}})
        # The same quote twice is one candidate; an invalid requirement is none.
        self.assertEqual([c["quote"] for c in candidates], ["2) 조건 B를 갖춘 기업", "지원금 100만원", "C에 해당하는 기업 제외"])
        self.assertEqual(candidates[0]["evidence"], [{"text": "B 보유", "document": "a.pdf", "page": 2, "status": "partial"}])
        def classify(payload):
            return {"classifications": [
                {"item_id": "R1", "role": "required", "title": "B 보유 기업"},
                {"item_id": "R2", "role": "document", "title": "지원금"},
                {"item_id": "R3", "role": "exclusion", "title": "C 해당 제외"}]}
        criteria = run(checklists.classify_requirements(candidates, ask=answering(classify)))
        # A document to submit is not a condition: the submission checklist covers it.
        self.assertEqual([(c["title"], c["criterion"], c["condition_type"], c["quotes"]) for c in criteria], [
            ("B 보유 기업", "2) 조건 B를 갖춘 기업", "required", ["2) 조건 B를 갖춘 기업"]),
            ("C 해당 제외", "C에 해당하는 기업 제외", "exclusion", ["C에 해당하는 기업 제외"])])

    def test_exclusions_listed_in_one_paragraph_are_one_condition(self):
        def c(title, kind, paragraph):
            return {"title": title, "criterion": title + " 원문", "condition_type": kind, "quotes": [title + " 원문"], "paragraph": paragraph}
        merged = checklists.group_exclusions([c("A업", "exclusion", "n1"), c("조건", "required", "n1"), c("B업", "exclusion", "n1"),
                                              c("C업", "exclusion", "n1"), c("D업", "exclusion", "n1"), c("E", "exclusion", "n2")])
        self.assertEqual([m["title"] for m in merged], ["A업, B업, C업 외 1개", "조건", "E"])
        self.assertEqual(merged[0]["quotes"], ["A업 원문", "B업 원문", "C업 원문", "D업 원문"])

    def test_not_met_needs_evidence_verified_for_the_requirement(self):
        def item(status):
            return {"id": "Q1", "title": "t", "criterion": "c", "condition_type": "exclusion",
                    "evidence": [{"id": "Q1-1", "text": "e", "document": None, "page": None, "status": status}]}
        judged = {"item_id": "Q1", "verdict": "not_met", "evidence_ids": ["Q1-1"], "reason": "해당함"}
        self.assertEqual(checklists.settle_eligibility(item("partial"), judged)["verdict"], "unknown")
        self.assertEqual(checklists.settle_eligibility(item("supported"), judged)["verdict"], "not_met")
        met = {**judged, "verdict": "met"}
        self.assertEqual(checklists.settle_eligibility(item("partial"), met)["verdict"], "met")

    def test_repeated_classification_leaves_the_requirement_out(self):
        candidates = [{"id": "R1", "quote": "조건 A", "title": "", "evidence": []}]
        twice = {"item_id": "R1", "role": "required", "title": "A"}
        self.assertEqual(run(checklists.classify_requirements(candidates, ask=answering(lambda p: {"classifications": [twice, twice]}))), [])

    def test_neighbouring_paragraphs_are_read_in_order(self):
        hit = {"id": "n2", "document": "공고.hwp", "page": 2, "distance": 0.1, "text": "* 각주", "paragraph_index": 5}
        around = [{"anchor": "n2", "id": i, "text": t, "paragraph_index": k, "document": "공고.hwp", "page": 2}
                  for i, t, k in (("n3", "2) 조건 B", 6), ("n1", "1) 조건 A*", 4), ("n2", "* 각주", 5))]
        rows = checklists.with_neighbors([hit], around)
        self.assertEqual([r["text"] for r in rows], ["1) 조건 A*", "* 각주", "2) 조건 B"])

    def test_empty_results_come_with_a_finished_sentence(self):
        self.assertIn("찾지 못해", checklists.eligibility_sentence(checklists.eligibility_summary([])))
        self.assertIn("찾지 못해", checklists.submission_sentence(checklists.submission_summary([])))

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
                 {"id": "f2", "name": "scan001.pdf", "preview": "사업자등록증 등록번호"}]
        def match(payload):
            return {"matches": [{"doc_id": "D1", "file_ids": ["F1"], "confidence": "high"},
                                {"doc_id": "D2", "file_ids": ["F2"], "confidence": "low"},
                                {"doc_id": "D3", "file_ids": [], "confidence": "high"}]}
        rows = run(checklists.match_uploads(documents, files, ask=answering(match)))
        self.assertEqual([r["submission_status"] for r in rows], ["uploaded", "check", "missing"])
        self.assertEqual(rows[0]["files"], ["신청서_우리회사.hwp"])
        self.assertEqual(checklists.submission_summary(rows), {"total": 3, "uploaded": 1, "check": 1, "missing": 1})
        sentence = checklists.submission_sentence(checklists.submission_summary(rows), rows)
        self.assertIn("없는 서류: 완납증명서.", sentence)
        self.assertIn("확인 필요 서류: 사업자등록증.", sentence)

    def test_a_similar_file_name_alone_is_not_an_upload(self):
        documents = [{"name": "지원신청서", "form": "별첨 1", "necessity": "required"}]
        files = [{"id": "f1", "name": "05_신청서입력_제출관리_대응계획.pdf", "preview": "신청서 입력 항목별 대응 계획"},
                 {"id": "f2", "name": "scan.pdf", "preview": "[별첨 1] 지원 신청서 기업명 대표자"}]
        high = lambda file_id: (lambda p: {"matches": [{"doc_id": "D1", "file_ids": [file_id], "confidence": "high"}]})
        rows = run(checklists.match_uploads(documents, files, ask=answering(high("F1"))))
        self.assertEqual(rows[0]["submission_status"], "check")
        rows = run(checklists.match_uploads(documents, files, ask=answering(high("F2"))))
        self.assertEqual(rows[0]["submission_status"], "uploaded")

    def test_a_guess_without_the_document_in_the_file_is_missing(self):
        documents = [{"name": "공간활용계획서", "form": "별첨 2", "necessity": "required"}]
        files = [{"id": "f1", "name": "02_제품소개.pdf", "preview": "제품 소개와 국내 생산"}]
        low = lambda p: {"matches": [{"doc_id": "D1", "file_ids": ["F1"], "confidence": "low"}]}
        rows = run(checklists.match_uploads(documents, files, ask=answering(low)))
        self.assertEqual((rows[0]["submission_status"], rows[0]["files"]), ("missing", []))

    def test_a_document_only_mentioned_in_another_file_is_not_uploaded(self):
        documents = [{"name": "고용보험 사업장 자격취득자 명부", "form": "", "necessity": "required"}]
        files = [{"id": "f1", "name": "02_인사현황.docx",
                  "preview": "인사 현황 및 기숙사 입주자 명단 " + "직원 목록 " * 20 + "※ 전체 명부는 고용보험 사업장 자격취득자 명부로 대체합니다."}]
        high = lambda p: {"matches": [{"doc_id": "D1", "file_ids": ["F1"], "confidence": "high"}]}
        rows = run(checklists.match_uploads(documents, files, ask=answering(high)))
        self.assertEqual(rows[0]["submission_status"], "check")

    def test_a_question_naming_documents_shows_only_those(self):
        rows = [{"name": n, "form": "", "necessity": "required", "submission_status": "missing", "files": []}
                for n in ("기숙사 이용 전체 명단", "지원금 지급 대상 근로자 명단", "사업자등록증")]
        summary = checklists.submission_summary(rows)
        text = checklists.submission_answer(rows, summary, "기숙사 이용 전체 명단 및 지급 대상 근로자 명단 제출")
        self.assertIn("질문에 나온 서류 2개만", text)
        self.assertNotIn("사업자등록증", text)
        # A question naming no document gets the whole list.
        self.assertIn("사업자등록증", checklists.submission_answer(rows, summary, "빠진 서류 있어?"))

    def test_long_evidence_is_cut_at_a_boundary_and_marked(self):
        text = "가나다라 마바사 " * 30
        cut = checklists.shorten(text)
        self.assertTrue(cut.endswith(" …") and len(cut) <= checklists.EVIDENCE_CHARS + 2)
        self.assertTrue(text.startswith(cut[:-2]))
        self.assertEqual(checklists.shorten("짧은 근거"), "짧은 근거")

    def test_answers_are_written_from_the_rows(self):
        rows = [{"name": "지원신청서", "form": "별첨 1", "necessity": "required", "submission_status": "check",
                 "files": ["05_계획.pdf"], "notice_document": "공고.hwpx", "notice_page": 3},
                {"name": "사업자등록증", "form": "", "necessity": "required", "submission_status": "missing", "files": []}]
        text = checklists.submission_answer(rows, checklists.submission_summary(rows))
        self.assertIn("2개 중 업로드됨 0개, 확인 필요 1개, 없음 1개", text)
        self.assertIn("- 지원신청서 (별첨 1): 올린 파일 05_계획.pdf", text)
        self.assertIn("[없음]\n- 사업자등록증", text)
        self.assertNotIn("공고.hwpx", text)
        verdicts = [{"title": "청년 대표자", "condition_type": "required", "verdict": "met", "reason": "",
                     "evidence": [{"text": "대표자 1990년생", "document": "소개서.pdf", "page": 1}]},
                    {"title": "체납 제외", "condition_type": "exclusion", "verdict": "unknown", "reason": "", "evidence": []}]
        text = checklists.eligibility_answer(verdicts, checklists.eligibility_summary(verdicts))
        self.assertIn("[충족]\n- 청년 대표자 (갖춰야 하는 조건): 근거 소개서.pdf 1쪽 \"대표자 1990년생\"", text)
        self.assertIn("[확인 필요]\n- 체납 제외 (해당하면 지원할 수 없는 조건)", text)

    def test_row_fields_shown_to_the_model_name_their_place(self):
        shown = for_model({"items": [{"submission_status": "check", "notice_document": "공고.hwpx", "files": ["a.pdf"]}]})
        self.assertEqual(shown["items"][0], {"submission_status": "확인 필요", "공고 안내 문서": "공고.hwpx",
                                             "올린 파일 중 해당 후보": ["a.pdf"]})

    def test_no_uploads_means_every_document_is_missing_without_asking(self):
        ask = answering()
        rows = run(checklists.match_uploads([{"name": "신청서", "form": "", "necessity": "required"}], [], ask=ask))
        self.assertEqual(rows[0]["submission_status"], "missing")
        self.assertEqual(ask.calls, [])


class FakeRepository:
    def __init__(self, notice=NOTICE):
        self.notice = notice
        self.searches = []
        async def embed(text):
            return {"embedding": [0.1, 0.2], "model": "bge-m3", "dimensions": 2}
        self.embed_query = embed
    async def get_check_inputs(self, owner_id):
        return {"document_id": "doc-1", "preparation_id": "prep-1", "document_status": "ready", "requirements": []}
    async def get_notice_paragraphs(self, vector, model, dimensions, limit):
        return list(self.notice)
    async def search(self, owner_id, query, limit=5, include_pending=True):
        self.searches.append(query)
        return [{"content": "본사 소재지 ○○시", "verification_status": "verified", "source_refs": []}]


class ToolTests(unittest.TestCase):
    def test_eligibility_comes_from_the_notice_once_and_is_judged_once_per_A(self):
        from app.services.llm.yhs.tools import InformationRetrievalTools
        repository = FakeRepository()
        tools = InformationRetrievalTools(company_repository=repository, announcement_gateway=None)
        extracted, judged = [], []
        async def extract(paragraphs, ask=None):
            extracted.append(len(paragraphs))
            return CRITERIA
        async def judge(items, ask=None):
            judged.append(len(items))
            return [checklists.settle_eligibility(item, None) for item in items]
        with tempfile.TemporaryDirectory() as root, \
                patch("app.services.llm.yhs.tools._storage", return_value=Path(root)), \
                patch.object(checklists, "extract_eligibility_criteria", extract), \
                patch.object(checklists, "judge_eligibility", judge):
            first = run(tools.get_eligibility_table("owner-1"))
            second = run(tools.get_eligibility_table("owner-1"))
            notice = list((Path(root) / "company-information" / "_notice" / "eligibility").glob("*.json"))
            cached = list((Path(root) / "company-information" / "owner-1" / "prep-1" / "doc-1").glob("eligibility-*.json"))
        self.assertEqual(extracted, [2])
        self.assertEqual(judged, [3])
        self.assertEqual((len(notice), len(cached)), (1, 1))
        self.assertEqual(repository.searches, [])   # no search: only evidence A verified is used
        self.assertEqual(first["eligibility_summary"], second["eligibility_summary"])
        self.assertIn("조건 3개 중", first["summary_for_user"])

    def test_conditions_of_A_are_used_with_the_evidence_A_kept(self):
        from app.services.llm.yhs.tools import InformationRetrievalTools
        repository = FakeRepository()
        requirements = [{"status": "supported", "requirement": {"title": "t", "requirement_quote": "조건 A"},
                         "parts": [{"quote": "A 충족 근거", "source_id": "p1", "status": "supported"}]},
                        {"status": "missing_evidence", "requirement": {"title": "t", "requirement_quote": "조건 B"}}]
        async def inputs(owner_id):
            return {"document_id": "doc-1", "preparation_id": "prep-1", "document_status": "ready", "requirements": requirements}
        async def sources(owner_id, ids):
            return {"p1": {"document": "a.pdf", "page": 1}}
        repository.get_check_inputs, repository.get_paragraph_sources = inputs, sources
        tools = InformationRetrievalTools(company_repository=repository, announcement_gateway=None)
        classified, judged = [], []
        async def classify(candidates, ask=None):
            classified.append(len(candidates))
            return [{"title": "A", "criterion": "조건 A", "condition_type": "required"},
                    {"title": "B", "criterion": "조건 B", "condition_type": "required"}]
        async def judge(items, ask=None):
            judged.append(items)
            return [checklists.settle_eligibility(item, None) for item in items]
        async def extract(paragraphs, ask=None):
            raise AssertionError("the notice is read only when A has no conditions")
        with tempfile.TemporaryDirectory() as root, \
                patch("app.services.llm.yhs.tools._storage", return_value=Path(root)), \
                patch.object(checklists, "classify_requirements", classify), \
                patch.object(checklists, "extract_eligibility_criteria", extract), \
                patch.object(checklists, "judge_eligibility", judge):
            result = run(tools.get_eligibility_table("owner-1"))
            run(tools.get_eligibility_table("owner-1"))
        self.assertEqual(classified, [2])
        self.assertEqual(judged[0][0]["evidence"][0]["text"], "A 충족 근거")   # A's own evidence
        self.assertEqual(repository.searches, [])                               # B stays without evidence
        self.assertIn("판정한 조건: A, B.", result["summary_for_user"])

    def test_no_criteria_in_the_notice_gives_a_sentence_not_an_empty_table(self):
        from app.services.llm.yhs.tools import InformationRetrievalTools
        tools = InformationRetrievalTools(company_repository=FakeRepository(notice=[]), announcement_gateway=None)
        with tempfile.TemporaryDirectory() as root, \
                patch("app.services.llm.yhs.tools._storage", return_value=Path(root)):
            result = run(tools.get_eligibility_table("owner-1"))
        self.assertEqual(result["items"], [])
        self.assertIn("찾지 못해 판정하지 못했습니다", result["summary_for_user"])

    def test_notice_search_returns_notice_paragraphs_with_their_place(self):
        from app.services.llm.yhs.tools import InformationRetrievalTools
        tools = InformationRetrievalTools(company_repository=FakeRepository(), announcement_gateway=None)
        result = run(tools.search_notice("owner-1", "신청 자격"))
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["results"][0], {"document": "공고.hwp", "page": 2, "text": NOTICE[0]["text"]})
        empty = run(InformationRetrievalTools(company_repository=FakeRepository(notice=[]), announcement_gateway=None)
                    .search_notice("owner-1", "신청 자격"))
        self.assertEqual(empty["summary_for_user"], "공고 첨부에서 관련 내용을 찾지 못했습니다.")

    def test_registered_for_the_agent(self):
        from app.services.llm.yhs.registry import TOOL_MODELS, TOOL_DESCRIPTIONS
        from app.services.llm.yhs.runtime import COMPANY_TOOL_NAMES
        for name in ("get_eligibility_table", "get_submission_checklist", "search_notice"):
            self.assertIn(name, TOOL_MODELS)
            self.assertIn(name, TOOL_DESCRIPTIONS)
            self.assertIn(name, COMPANY_TOOL_NAMES)
