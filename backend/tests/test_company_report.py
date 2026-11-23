import unittest
from app.services.company_information.report import (render_requirements, repeated_lines, strip_repeated,
                                                       has_requirement_records)

FOOTER = '주식회사 설악바이오푸드 | 사내 자료관리 {}'


def record(title, status, parts=(), quote='공고 문구'):
    return {'requirement': {'title': title, 'requirement_quote': quote}, 'status': status, 'parts': list(parts)}


class RepeatedLineTests(unittest.TestCase):
    def test_footer_with_changing_page_number_is_detected(self):
        paragraphs = [(1, '회의 안건\n' + FOOTER.format(1)), (2, '신청 품목\n' + FOOTER.format(2)), (3, '후속 지시\n' + FOOTER.format(3))]
        repeated = repeated_lines(paragraphs)
        self.assertEqual(strip_repeated('신청 품목은 버섯죽이다.\n' + FOOTER.format(7), repeated), '신청 품목은 버섯죽이다.')
        self.assertEqual(strip_repeated('회의 안건', repeated), '회의 안건')

    def test_single_page_or_rare_lines_are_never_removed(self):
        self.assertEqual(repeated_lines([(1, FOOTER.format(1)), (1, FOOTER.format(1))]), set())
        pages = [(i, f'본문 {chr(0xAC00 + i)}') for i in range(1, 7)] + [(1, '공통 문장'), (2, '공통 문장')]
        self.assertNotIn('공통 문장', repeated_lines(pages))   # 2 of 6 pages: content, not a footer


class RenderTests(unittest.TestCase):
    def test_sections_quote_only_cited_lines_grouped_by_status(self):
        sources = {'p1': {'document_name': '13_회의록.pdf', 'page_number': 1}}
        requirements = [
            record('수출 실적', 'budget_exhausted'),
            record('기업 정보', 'supported', [dict(part='기업명 |', status='supported', source_id='p1',
                                                quote='기업명: 주식회사 설악바이오푸드 / 사업자번호: 681-86-20437')]),
            record('희망 수출국', 'missing_evidence'),
            record('개인정보 보유 기간', 'not_applicable'),
        ]
        text = '\n'.join(render_requirements(requirements, sources))
        self.assertIn('공고 요구사항 3개 — 회사 자료로 작성 1 · 직접 작성 1 · 시간 한도로 미확인 1', text)
        # Evidence strength is not printed: no per-item verdict labels, no "(일부)" marks.
        self.assertIn('## 기업 정보\n', text + '\n')
        for word in ('근거 있음', '일부 근거', '(일부)'):
            self.assertNotIn(word, text)
        self.assertIn('제외', text)
        # Items without evidence are a title list, not a section with a "not found" sentence each.
        self.assertNotIn('## 희망 수출국', text)
        self.assertNotIn('근거 없음', text)
        self.assertNotIn('찾지 못했습니다', text)
        self.assertIn('- 희망 수출국', text.split('## 직접 작성할 항목 (1개)')[1].split('## 아직 확인하지')[0])
        # Unchecked requirements are one list at the end, not an empty section each.
        self.assertNotIn('## 수출 실적', text)
        self.assertIn('## 아직 확인하지 못한 항목 (1개)', text)
        self.assertIn('- 수출 실적', text.split('## 아직 확인하지 못한 항목')[1])
        self.assertIn('1. 기업명: “기업명: 주식회사 설악바이오푸드 / 사업자번호: 681-86-20437” — 13_회의록.pdf 1쪽', text)
        self.assertIn('- 개인정보 보유 기간', text.split('## 제외된 공고 문구')[1])

    def test_wrapped_quote_is_widened_to_its_sentence_and_form_cells_deduplicated(self):
        paragraph = ('담당자와 등록정보 관리\n\n전시 총괄 담당자는 이서연 팀장이며, 영문 상담과 바이어\n'
                     '후속 연락을 담당한다. 기술 상담은 박준호 책임연구원이 지원한다.')
        sources = {'p1': {'document_name': '01.pdf', 'page_number': 1, 'text': paragraph}}
        req = record('담당자 정보', 'supported', [dict(part='담당자 | (국문) | (국문)', status='supported', source_id='p1',
                                                  quote='전시 총괄 담당자는 이서연 팀장이며, 영문 상담과 바이어')],
                     quote='담당자 | (국문) | (국문)')
        text = '\n'.join(render_requirements([req], sources))
        self.assertIn('공고: 담당자 | (국문)', text)
        self.assertIn('“전시 총괄 담당자는 이서연 팀장이며, 영문 상담과 바이어 후속 연락을 담당한다.” — 01.pdf 1쪽', text)
        self.assertNotIn('기술 상담', text)
        self.assertNotIn('담당자 | (국문): “', text)   # the part repeats the notice line: no label

    def test_accepted_statement_comes_first_with_its_evidence_numbers(self):
        sources = {'p1': {'document_name': '01.pdf', 'page_number': 2, 'text': '2025년 수출액은 980,000달러이다.'}}
        req = record('수출 실적', 'supported',
                     [dict(part='수출 실적', status='supported', source_id='p1', quote='2025년 수출액은 980,000달러이다.')])
        req['statements'] = [{'text': '회사의 2025년 수출액은 980,000달러이다.', 'parts': ['수출 실적']}]
        text = '\n'.join(render_requirements([req], sources))
        self.assertIn('회사의 2025년 수출액은 980,000달러이다. [1]', text)
        self.assertLess(text.index('[1]'), text.index('근거 원문:'))
        self.assertIn('1. 수출 실적: “2025년 수출액은 980,000달러이다.” — 01.pdf 2쪽', text)

    def test_supported_without_a_quotable_sentence_counts_as_missing(self):
        repeated = repeated_lines([(1, FOOTER.format(1)), (2, FOOTER.format(2))])
        req = record('기업 정보', 'supported', [dict(part='기업명', status='supported', source_id='p', quote=FOOTER.format(1))])
        text = '\n'.join(render_requirements([req], {}, repeated))
        self.assertIn('공고 요구사항 1개 — 직접 작성 1', text)
        self.assertNotIn('## 기업 정보', text)
        self.assertIn('- 기업 정보', text.split('## 직접 작성할 항목 (1개)')[1])

    def test_quoted_footer_is_dropped(self):
        repeated = repeated_lines([(1, FOOTER.format(1)), (2, FOOTER.format(2))])
        req = record('기업 정보', 'partial', [dict(part='기업명', status='partial', source_id='p', quote=FOOTER.format(1))])
        text = '\n'.join(render_requirements([req], {}, repeated))
        self.assertNotIn('사내 자료관리', text)

    def test_only_bounded_records_use_the_requirement_report(self):
        self.assertTrue(has_requirement_records([record('a', 'supported')]))
        self.assertFalse(has_requirement_records([]))
        self.assertFalse(has_requirement_records([{'status': 'supported', 'requirement': {}}]))


if __name__ == '__main__':
    unittest.main()
