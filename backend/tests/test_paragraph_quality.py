"""Information-free paragraph filtering and spreadsheet row compaction."""
import unittest
from unittest.mock import patch

from app.services.paragraph_quality import is_meaningful_paragraph


class ParagraphQualityTests(unittest.TestCase):
    def test_information_free_paragraphs_are_rejected(self):
        for content in [
            " |  |  |  |  | \n |  |  |  |  | ",  # empty spreadsheet rows
            "← ← ←\n↓", "· · ·\n·", "⇨ ⇨ ⇨ ⇨", "Ⅰ", "▶ ▶ ▶",
            "- 68 -", "-25-", "p. 5", "Page 12",          # decorated page numbers
            "19", "2 | \n | ",                            # bare numbers without a label
            "", "   ",
        ]:
            with self.subTest(content=content):
                self.assertFalse(is_meaningful_paragraph(content, content))

    def test_decorated_page_number_is_rejected_even_with_a_heading(self):
        self.assertFalse(is_meaningful_paragraph("- 5 -", "Ⅲ. 지원내용\n- 5 -"))

    def test_data_paragraphs_are_kept(self):
        for content in [
            "306-44, 306-46, 306-47, 306-51,\n306-52, 306-53",  # land lot numbers
            "276 | 875,300 | 788,300 | 875,300",                # amount table
            "000-00-00000", "ㆍ1962.04~1978.08", "2026.3 | ~", "3/20", "2025.03.03",
            "신청 기업은 수출 실적을 제출한다",
        ]:
            with self.subTest(content=content):
                self.assertTrue(is_meaningful_paragraph(content, content))

    def test_bare_number_with_any_label_is_kept(self):
        for label in ["2025년 수출액", "2025.03.03 수출액", "2025.03.03"]:
            with self.subTest(label=label):
                self.assertTrue(is_meaningful_paragraph("500", label + "\n500"))


class CompactRowsTests(unittest.TestCase):
    def test_empty_rows_and_trailing_columns_are_removed_but_inner_gaps_kept(self):
        from app.services.text_extractor import _compact_rows
        rows = [
            ("528", "875,300", "", "", "", "", "", ""),
            ("", "", "", "", "", "", "", ""),
            ("529", "", "", "", "500", "", "", ""),
            ("", "", "", "", "", "", "", ""),
        ]
        self.assertEqual(_compact_rows(rows), (
            ("528", "875,300", "", "", ""),
            ("529", "", "", "", "500"),
        ))
        self.assertEqual(_compact_rows([("", ""), ("", "")]), ())
        self.assertEqual(_compact_rows([("", "", "값")]), (("", "", "값"),))


class ParagraphPlanTests(unittest.TestCase):
    def plan(self, contents):
        from app.services import document_paragraph_embedding as module
        chunks = [dict(content=c, embedding_text=c, kind="body", start=0, end=len(c),
                       overlap_characters=0, context_sources=[], review_flags=[],
                       unit_end_reasons=[], source_blocks=[]) for c in contents]
        records = [dict(page_number=1, id="b", block_index=0, block_type="text", content="x")]
        with patch.object(module, "chunk_page", return_value={"chunks": chunks}):
            planned, _ = module.plan_paragraph_records("00000000-0000-0000-0000-000000000001", records)
        return planned

    def test_skipped_paragraphs_keep_surviving_ids_and_indexes(self):
        unfiltered = self.plan(["본문 A", "본문 B"])
        filtered = self.plan(["본문 A", "- 3 -", "본문 B"])
        self.assertEqual([p["content"] for p in filtered], ["본문 A", "본문 B"])
        self.assertEqual([p["paragraph_index"] for p in filtered], [0, 2])
        self.assertEqual(filtered[0]["id"], unfiltered[0]["id"])

    def test_document_with_only_information_free_paragraphs_is_not_emptied(self):
        planned = self.plan([" |  | ", "- 1 -"])
        self.assertEqual(len(planned), 2)


if __name__ == "__main__":
    unittest.main()
