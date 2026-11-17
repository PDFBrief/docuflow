import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from app.services.company_information.bounded import merge_by_source, fit_evidence_group
from app.services.company_information.builder import run_chain
from app.services.company_information.validation import requirement_schema
from test_company_outline_chain import fixture


def req(title, quote, notice):
    return dict(category='applicant_requirement', title=title, query=title, notice_ids=[notice], requirement_quote=quote)


class MergeBySourceTests(unittest.TestCase):
    table = '회사 개요\n기업명 | | 사업자등록번호 |\n매출액 | 백만원 |\n주요 바이어 | 국내 | 국외 |'

    def test_requirements_of_one_paragraph_become_one_requirement(self):
        notices = [dict(id='n1', text=self.table), dict(id='n2', text='원단 공급 지속성을 설명한다.')]
        requirements = [req('기업 정보', '기업명 | | 사업자등록번호 |', 'n1'),
                        req('바이어', '주요 바이어 | 국내 | 국외 |', 'n1'),
                        req('공급 지속성', '원단 공급 지속성을 설명한다.', 'n2'),
                        req('매출', '매출액 | 백만원 |', 'n1')]
        merged = merge_by_source(requirements, notices, NS(generation_context=8192))
        self.assertEqual(len(merged), 2)
        table = merged[0]
        # The quote spans the members in document order, so every line can be a part.
        self.assertEqual(table['requirement_quote'], '기업명 | | 사업자등록번호 |\n매출액 | 백만원 |\n주요 바이어 | 국내 | 국외 |')
        self.assertIn(table['requirement_quote'], self.table)
        self.assertEqual(table['title'], '기업 정보 · 매출 · 바이어')
        self.assertEqual(len(table['merged_requirements']), 3)
        self.assertEqual(merged[1]['title'], '공급 지속성')

    def test_merge_stops_where_the_screening_request_would_not_fit(self):
        long_text = ('가' * 2500) + '\n' + ('나' * 2500)
        notices = [dict(id='n1', text=long_text)]
        requirements = [req('앞', '가' * 2500, 'n1'), req('뒤', '나' * 2500, 'n1')]
        self.assertEqual(len(merge_by_source(requirements, notices, NS(generation_context=8192))), 2)
        self.assertEqual(len(merge_by_source(requirements, notices, NS(generation_context=30000))), 1)

    def test_unlocatable_quote_is_kept_unchanged(self):
        item = req('외부', '원문에 없는 문장', 'n1')
        self.assertEqual(merge_by_source([item], [dict(id='n1', text='다른 내용')], NS(generation_context=8192)), [item])

    def test_screening_may_select_every_line_of_a_merged_quote(self):
        ids = [f'P{i}' for i in range(1, 10)]
        self.assertEqual(requirement_schema(ids)['properties']['required_parts']['maxItems'], 9)
        self.assertIn('unreadable', requirement_schema(ids)['properties']['answer_kind']['enum'])


class EvidenceGroupTests(unittest.TestCase):
    def test_group_is_the_prefix_that_fits(self):
        pending = [[dict(part=f'part{i}', status='supported', source_id='p', quote='가' * 1500, reason='r'),
                    dict(id='p', document='d', text='가' * 1500)] for i in range(4)]
        self.assertEqual(len(fit_evidence_group('질문', pending, NS(generation_context=100000))), 4)
        small = fit_evidence_group('질문', pending, NS(generation_context=9000))
        self.assertTrue(1 <= len(small) < 4)


class SinglePassVerificationTests(unittest.TestCase):
    def test_all_parts_are_checked_in_one_coverage_and_one_evidence_request(self):
        reports, corpus = fixture()
        notices = [dict(id='n1', version_id='nv', text='회사 개요\n주요 제품 |\n시험 비용 |')]
        calls = []

        def generate(stage, payload, schema):
            calls.append(stage)
            if stage == 'outline':
                q = {o['text']: o['id'] for o in payload['quote_options']}
                return {'sections': [dict(category='applicant_requirement', title='제품', query='제품', notice_ids=['n1'], requirement_quote=q['주요 제품 |']),
                                     dict(category='applicant_requirement', title='시험 비용', query='비용', notice_ids=['n1'], requirement_quote=q['시험 비용 |'])]}
            if stage in ('requirement_check', 'requirement_check_batch'):
                self.assertNotIn('requirement_check_batch', calls[:-1])
                verdict = dict(answer_kind='company_fact', valid=True, question='회사 제품과 시험 비용은?', reason='양식', required_parts=['P1', 'P2'])
                if stage == 'requirement_check':
                    self.assertEqual(len(payload['criteria']), 2)   # merged: one requirement
                    return verdict
                return {'judgments': [dict(id=i['id'], verdict=verdict) for i in payload['items']]}
            if stage == 'coverage_check':
                # Source text is sent once: in quote_options, not in company_sources.
                self.assertTrue(all('text' not in source for source in payload['company_sources']))
                quotes = {o['text']: o for o in payload['quote_options']}
                product, cost = quotes['포장 제품을 제조한다.'], quotes['신규 제품 시험 비용은 30만 원이다.']
                return {'answers': [dict(part='주요 제품 |', status='supported', source_id=product['source_id'], quote=product['id'], reason='제품'),
                                    dict(part='시험 비용 |', status='supported', source_id=cost['source_id'], quote=cost['id'], reason='비용')]}
            if stage == 'evidence_check_batch':
                self.assertEqual(len(payload['checks']), 2)
                return {'judgments': [dict(id=c['id'], answers_question=True, all_parts_supported=True, context_preserved=True, reason='ok')
                                      for c in payload['checks']]}
            self.fail(stage)

        with tempfile.TemporaryDirectory() as folder:
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            result = run_chain(reports, corpus, args, generate=generate,
                               embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0.5, 0.5]), notice_corpus=notices)
        records = result['selection_validation']['requirements']
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['status'], 'supported')
        self.assertEqual(calls.count('coverage_check'), 1)
        self.assertEqual(calls.count('evidence_check_batch'), 1)
        self.assertNotIn('evidence_check', calls)

    def test_missing_batch_verdict_does_not_approve_an_answer(self):
        reports, corpus = fixture()
        notices = [dict(id='n1', version_id='nv', text='회사 개요\n주요 제품 |\n시험 비용 |')]

        def generate(stage, payload, schema):
            if stage == 'outline':
                q = {o['text']: o['id'] for o in payload['quote_options']}
                return {'sections': [dict(category='applicant_requirement', title='제품', query='제품', notice_ids=['n1'], requirement_quote=q['주요 제품 |']),
                                     dict(category='applicant_requirement', title='시험 비용', query='비용', notice_ids=['n1'], requirement_quote=q['시험 비용 |'])]}
            if stage == 'requirement_check':
                return dict(answer_kind='company_fact', valid=True, question='회사 제품과 시험 비용은?', reason='양식', required_parts=['P1', 'P2'])
            if stage == 'coverage_check':
                quotes = {o['text']: o for o in payload['quote_options']}
                product, cost = quotes['포장 제품을 제조한다.'], quotes['신규 제품 시험 비용은 30만 원이다.']
                return {'answers': [dict(part='주요 제품 |', status='supported', source_id=product['source_id'], quote=product['id'], reason='제품'),
                                    dict(part='시험 비용 |', status='supported', source_id=cost['source_id'], quote=cost['id'], reason='비용')]}
            if stage == 'evidence_check_batch':
                ok = dict(answers_question=True, all_parts_supported=True, context_preserved=True, reason='ok')
                return {'judgments': [dict(id='C1', **ok), dict(id='C1', **ok)]}   # C2 missing, C1 repeated
            self.fail(stage)

        with tempfile.TemporaryDirectory() as folder:
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            result = run_chain(reports, corpus, args, generate=generate,
                               embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0.5, 0.5]), notice_corpus=notices)
        record = result['selection_validation']['requirements'][0]
        self.assertNotEqual(record['status'], 'supported')
        self.assertEqual(record['parts'], [])


if __name__ == '__main__':
    unittest.main()
