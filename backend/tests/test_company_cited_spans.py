import unittest
from unittest.mock import Mock
from app.services.company_information.payload import build_source_payload, evidence_spans, span_text

PARAGRAPH = ('담당자와 등록정보 관리\n\n전시 총괄 담당자는 해외사업팀 이서연 팀장이며, 영문 상담과 바이어\n'
             '후속 연락을 담당한다. 기술 상담은 박준호 책임연구원이 지원한다. 담당자 전화·팩스\n'
             '와 본사 상세 주소는 대외 제출 전 확정한다.')
TABLE = '연도 | 전체 매출 원 | 수출액 USD\n2024 | 3,720,000,000 | 740,000\n2025 | 4,680,000,000 | 980,000'


def row(content, pid='p1'):
    return dict(document_id='d', owner_id='u', paragraph_id=pid, version_id='v', name='01.pdf', page_number=1,
                paragraph_index=0, content=content, embedding_text='문맥\n' + content, model_name='m', dimensions=2,
                vector=[1.0, 0.0])


def section(source, quote, title='담당자'):
    return dict(owner_id='u', title=title, requirement={'title': title},
                source_hits=[{**source, 'relevance_review': dict(relevance='direct', reason='r', answer_quote=quote)}])


REPORTS = [dict(announcement_id='a', paragraph_matches=[dict(owner_id='u')])]
EMBED = Mock(return_value=dict(model='m', dimensions=2, embedding=[0.0, 1.0]))


class EvidenceSpanTests(unittest.TestCase):
    def test_wrapped_line_becomes_its_whole_sentence_only(self):
        spans = evidence_spans(PARAGRAPH, '전시 총괄 담당자는 해외사업팀 이서연 팀장이며, 영문 상담과 바이어')
        self.assertEqual(span_text(PARAGRAPH, spans),
                         '전시 총괄 담당자는 해외사업팀 이서연 팀장이며, 영문 상담과 바이어\n후속 연락을 담당한다.')

    def test_table_row_keeps_its_header_row(self):
        spans = evidence_spans(TABLE, '2025 | 4,680,000,000 | 980,000')
        self.assertEqual(span_text(TABLE, spans), '연도 | 전체 매출 원 | 수출액 USD\n2025 | 4,680,000,000 | 980,000')

    def test_unlocatable_quote_keeps_whole_paragraph(self):
        self.assertIsNone(evidence_spans(PARAGRAPH, '원문에 없는 문장'))


class CitedUnitTests(unittest.TestCase):
    def test_unit_is_the_cited_sentence_with_its_own_vector(self):
        source = row(PARAGRAPH)
        payload, evidence, errors = build_source_payload(
            [section(source, '전시 총괄 담당자는 해외사업팀 이서연 팀장이며, 영문 상담과 바이어')], [source], REPORTS, EMBED)
        self.assertFalse(errors)
        unit = payload['units'][0]
        self.assertEqual(unit['body'], '전시 총괄 담당자는 해외사업팀 이서연 팀장이며, 영문 상담과 바이어\n후속 연락을 담당한다.')
        self.assertNotIn('본사 상세 주소', unit['body'])
        self.assertEqual(unit['context'], source['embedding_text'])
        self.assertEqual(unit['embedding_text'], unit['body'])
        self.assertFalse(unit['embedding_reused'])
        ref = evidence[unit['source_ids'][0]]
        self.assertEqual(span_text(PARAGRAPH, [tuple(s) for s in ref['source_spans']]), unit['body'])

    def test_overlapping_citations_of_one_paragraph_become_one_unit(self):
        source = row(PARAGRAPH)
        sections = [section(source, '전시 총괄 담당자는 해외사업팀 이서연 팀장이며, 영문 상담과 바이어', '담당자'),
                    section(source, '후속 연락을 담당한다. 기술 상담은 박준호 책임연구원이 지원한다. 담당자 전화·팩스', '기술 상담')]
        payload, _, _ = build_source_payload(sections, [source], REPORTS, EMBED)
        self.assertEqual(len(payload['units']), 1)
        unit = payload['units'][0]
        self.assertEqual(unit['related_topics'], ['기술 상담', '담당자'])
        self.assertEqual(len(unit['requirement_links']), 2)
        self.assertNotIn('담당자와 등록정보 관리', unit['body'])

    def test_without_an_embedding_the_verified_paragraph_is_kept_whole(self):
        source = row(PARAGRAPH)
        failing = Mock(side_effect=RuntimeError('embedding server down'))
        payload, evidence, errors = build_source_payload(
            [section(source, '전시 총괄 담당자는 해외사업팀 이서연 팀장이며, 영문 상담과 바이어')], [source], REPORTS, failing)
        self.assertFalse(errors)
        self.assertEqual(payload['units'][0]['body'], PARAGRAPH)
        self.assertTrue(payload['units'][0]['embedding_reused'])
        self.assertNotIn('source_spans', evidence[payload['units'][0]['source_ids'][0]])


if __name__ == '__main__':
    unittest.main()
