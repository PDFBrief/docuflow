"""Adaptive notice reading, shared notice-only results and requirement priority."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from app.services.company_information.builder import (
    estimate_tokens, extract_requirements, notice_char_budget, outline_batch_limit, select_notice_paragraphs)
from app.services.company_information.bounded import prioritize_requirements


class FakeConnection:
    def __init__(self, vectors):
        self.vectors = vectors

    def execute(self, sql, params):
        rows = [{'id': i, 'vector': json.dumps(self.vectors[i])} for i in params['ids'] if i in self.vectors]
        return NS(mappings=lambda: rows)


def embed(_):
    return {'model': 'fixture', 'dimensions': 2, 'embedding': [1., 0.]}


def notices():
    rows = [dict(id='notice', document_id='d-notice', text='신청 기업은 수출 실적을 제출한다. ' * 40),
            dict(id='form', document_id='d-form', text='기업명 | 담당자 | 수출품목 ' * 40),
            dict(id='consent', document_id='d-consent', text='개인정보 수집 이용 동의 ' * 40)]
    # A long reference report: 40 paragraphs, ~20x the median attachment.
    rows += [dict(id=f'r{i}', document_id='d-report', text=f'시장 동향 분석 문장 {i} ' * 200) for i in range(40)]
    return rows


class SelectionTests(unittest.TestCase):
    def test_short_attachments_are_read_fully_and_long_ones_selectively(self):
        vectors = {f'r{i}': [1., 0.] if i in (5, 17, 30) else [0., 1.] for i in range(40)}
        result = select_notice_paragraphs(FakeConnection(vectors), notices(), embed)
        full = [r['id'] for r in result if r['selection'] == 'full']
        selected = [r['id'] for r in result if r['selection'] == 'selected']
        self.assertEqual(full, ['notice', 'form', 'consent'])
        self.assertEqual(len(selected), 4)                     # max(3, ceil(10% of 40))
        self.assertTrue({'r5', 'r17', 'r30'} <= set(selected))  # most similar paragraphs
        self.assertEqual([r['id'] for r in result], [r['id'] for r in notices() if r['id'] in full + selected])

    def test_without_an_outlier_everything_is_read(self):
        rows = notices()[:3]
        self.assertTrue(all(r['selection'] == 'full' for r in select_notice_paragraphs(FakeConnection({}), rows, embed)))

    def test_two_attachments_are_compared_and_the_long_one_is_read_selectively(self):
        # The notice plus one huge reference attachment (e.g. an industry code table):
        # with only two documents left the long one used to be read entirely.
        vectors = {f'r{i}': [1., 0.] if i in (5, 17, 30) else [0., 1.] for i in range(40)}
        rows = [notices()[0]] + notices()[3:]
        result = select_notice_paragraphs(FakeConnection(vectors), rows, embed)
        self.assertEqual([r['id'] for r in result if r['selection'] == 'full'], ['notice'])
        selected = [r['id'] for r in result if r['selection'] == 'selected']
        self.assertEqual(len(selected), 4)
        self.assertTrue({'r5', 'r17', 'r30'} <= set(selected))

    def test_a_single_attachment_over_the_budget_is_read_selectively(self):
        rows = notices()[3:]
        result = select_notice_paragraphs(FakeConnection({}), rows, embed)
        self.assertTrue(result)
        self.assertTrue(all(r['selection'] == 'selected' for r in result))
        self.assertLessEqual(sum(len(r['text']) for r in result), notice_char_budget())

    def test_similarity_failure_falls_back_to_keywords_without_reading_everything(self):
        def broken(_):
            raise RuntimeError('ollama down')
        rows = notices()
        rows[10] = {**rows[10], 'text': rows[10]['text'] + ' 제출 서류'}
        result = select_notice_paragraphs(FakeConnection({}), rows, broken)
        selected = [r['id'] for r in result if r['selection'] == 'selected']
        self.assertIn(rows[10]['id'], selected)
        self.assertEqual(len(selected), 4)

    def test_short_attachments_over_the_budget_still_leave_room_for_long_ones(self):
        # Short attachments that only overflow together compete by score; the best paragraph
        # of a long attachment is no longer dropped because nothing was left for it.
        rows = notices()[:3] + [dict(id=f'r{i}', document_id='d-report', text=f'시장 동향 {i} ' * 40)
                                for i in range(40)]
        vectors = {'r5': [1., 0.]}
        with patch.dict('os.environ', {'COMPANY_INFORMATION_NOTICE_MAX_CHARS': '1800'}):
            result = select_notice_paragraphs(FakeConnection(vectors), rows, embed)
        ids = [r['id'] for r in result]
        self.assertIn('r5', ids)
        self.assertIn('notice', ids)            # keyword hit outranks the unrelated short ones
        self.assertTrue(all(r['selection'] == 'selected' for r in result))
        self.assertLessEqual(sum(len(r['text']) for r in result), 1800)

    def test_real_batches_are_trimmed_to_the_time_target(self):
        vectors = {f'r{i}': [1., 0.] for i in range(40)}
        rows = [notices()[0]] + notices()[3:]
        env = {'COMPANY_INFORMATION_OUTLINE_MAX_SECONDS': str(27*1.4*3),   # 3 batches
               'COMPANY_INFORMATION_OUTLINE_CHARS_PER_BATCH': '100000'}  # characters never bind here
        one_batch_per_row = lambda result, args: [[r] for r in result]
        with patch.dict('os.environ', env), \
                patch('app.services.company_information.builder.outline_batches', one_batch_per_row):
            self.assertEqual(outline_batch_limit(), 3)
            result = select_notice_paragraphs(FakeConnection(vectors), rows, embed, args=NS())
        self.assertEqual(len(result), 3)
        self.assertEqual(result[0]['id'], 'notice')   # full documents are kept

    def test_budget_is_derived_from_the_time_target(self):
        with patch.dict('os.environ', {}, clear=False):
            for key in ('COMPANY_INFORMATION_OUTLINE_MAX_SECONDS', 'COMPANY_INFORMATION_OUTLINE_SECONDS_PER_BATCH',
                        'COMPANY_INFORMATION_OUTLINE_SAFETY', 'COMPANY_INFORMATION_OUTLINE_CHARS_PER_BATCH',
                        'COMPANY_INFORMATION_NOTICE_MAX_CHARS'):
                os.environ.pop(key, None)
            self.assertEqual(outline_batch_limit(), 15)            # 600 / (27 x 1.4)
            self.assertEqual(notice_char_budget(), 15*2770)
        with patch.dict('os.environ', {'COMPANY_INFORMATION_NOTICE_MAX_CHARS': '1234'}):
            self.assertEqual(notice_char_budget(), 1234)


class PriorityTests(unittest.TestCase):
    def test_identical_quotes_merge_and_full_documents_come_first(self):
        scoped = [dict(id='r', selection='selected'), dict(id='n', selection='full')]
        requirements = [dict(title='A', requirement_quote='시장 규모', notice_ids=['r']),
                        dict(title='B', requirement_quote='수출 실적 제출', notice_ids=['n']),
                        dict(title='C', requirement_quote='수출  실적 제출', notice_ids=['r'])]
        result = prioritize_requirements(requirements, scoped)
        self.assertEqual([r['title'] for r in result], ['B', 'A'])
        self.assertEqual(result[0]['duplicate_source_refs'][0]['notice_id'], 'r')


class TokenEstimateTests(unittest.TestCase):
    def test_korean_is_counted_below_utf8_bytes_and_ascii_is_unchanged(self):
        self.assertEqual(estimate_tokens('abc 123'), 7)
        self.assertAlmostEqual(estimate_tokens('가나다'), 2.4)
        with patch.dict('os.environ', {'COMPANY_INFORMATION_TOKENS_PER_CHAR': '1.5'}):
            self.assertEqual(estimate_tokens('가나다'), 4.5)
        self.assertLess(estimate_tokens('가나다'), len('가나다'.encode()))


class SharedNoticeResultTests(unittest.TestCase):
    def test_second_user_reuses_outline_and_screening(self):
        from app.services.company_information.builder import run_chain
        from test_company_outline_chain import fixture
        calls = []
        def generate(stage, payload, schema):
            calls.append(stage)
            if stage == 'outline':
                return {'sections': [dict(category='applicant_requirement', title='Activity', query='Activity',
                        notice_ids=['n1'], requirement_quote=payload['quote_options'][0]['id'])]}
            if stage == 'requirement_check':
                return dict(answer_kind='applicant_response', valid=True, question='What activity?',
                            required_parts=['P1'], reason='Demand')
            if stage == 'rerank':
                return {'judgments': [dict(source_id=r['id'], relevance='direct', reason='x') for r in payload['company_sources']]}
            if stage == 'coverage_check':
                return {'answers': [dict(part=payload['required_parts'][0], status='not_found', source_id='', quote='', reason='x')]}
            self.fail(stage)
        with tempfile.TemporaryDirectory() as shared, tempfile.TemporaryDirectory() as first, \
                tempfile.TemporaryDirectory() as second:
            for output in (first, second):
                reports, corpus = fixture()
                args = NS(output=Path(output), notice_cache_dir=Path(shared), bounded_validation=True, top_k=3,
                          generation_context=20000, chain_max_sections=8, validation_max_calls=12,
                          validation_seconds=180, generation_attempts=2)
                run_chain(reports, corpus, args, generate=generate,
                          embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0., 1.]),
                          notice_corpus=[dict(id='n1', version_id='nv', text='Describe the company activity.')])
                if output == first:
                    first_calls = list(calls); calls.clear()
        self.assertIn('outline', first_calls)
        self.assertIn('requirement_check', first_calls)
        self.assertNotIn('outline', calls)
        self.assertNotIn('requirement_check', calls)
        self.assertIn('coverage_check', calls)   # company evidence is always per user


class OutlineSourceTests(unittest.TestCase):
    def test_miscited_notice_id_keeps_the_requirement_with_the_quote_source(self):
        def generate(stage, payload, schema):
            return {'sections': [dict(category='applicant_requirement', title='T', query='Q', notice_ids=['a'],
                    requirement_quote=[q['id'] for q in payload['quote_options'] if q['source_id'] == 'b'][0])]}
        result = extract_requirements([dict(id='a', text='첫 문단 설명'), dict(id='b', text='수출 실적을 제출한다')],
                                      NS(generation_context=20000, chain_max_sections=8), generate, [])
        self.assertEqual(result[0]['notice_ids'], ['b'])

    def test_invalid_answer_for_one_batch_is_retried_in_halves_not_fatal(self):
        notices = [dict(id=i, text=f'{i} 문단: 수출 실적을 제출한다') for i in 'abcd']
        seen = []
        def generate(stage, payload, schema):
            ids = [s['id'] for s in payload['announcement_sources']]
            seen.append(ids)
            if 'c' in ids:   # this paragraph always yields an unusable answer
                raise ValueError('outline 응답 검증 실패: Incomplete model response')
            return {'sections': [dict(category='applicant_requirement', title=f'T{i}', query='Q', notice_ids=[i],
                    requirement_quote=next(q['id'] for q in payload['quote_options'] if q['source_id'] == i)) for i in ids]}
        reviews = []
        result = extract_requirements(notices, NS(generation_context=20000, chain_max_sections=8), generate, reviews)
        self.assertEqual(sorted(r['title'] for r in result), ['Ta', 'Tb', 'Td'])
        self.assertEqual(seen[0], ['a', 'b', 'c', 'd'])
        self.assertIn(['c'], seen)
        self.assertTrue(any(r['reason'] == 'notice_paragraph_skipped_after_invalid_answer' and r['notice_ids'] == ['c'] for r in reviews))

    def test_transport_errors_still_fail_extraction(self):
        def generate(stage, payload, schema):
            raise TimeoutError('model server down')
        with self.assertRaises(TimeoutError):
            extract_requirements([dict(id='a', text='수출 실적을 제출한다')],
                                 NS(generation_context=20000, chain_max_sections=8), generate, [])


if __name__ == '__main__':
    unittest.main()
