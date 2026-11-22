"""Applicant filter: two-question exclusion; never calls Ollama."""
import ast
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services.company_information import applicant_filter as af


def requirement(quote):
    return {'category': 'applicant_requirement', 'title': quote[:10], 'query': quote,
            'notice_ids': ['n1'], 'requirement_quote': quote}


class FakeModel:
    """provider: quote -> notice/applicant/procedure; about: quote -> second-look answer."""
    def __init__(self, provider, about=None, broken=()):
        self.provider, self.about, self.broken, self.calls = provider, about or {}, set(broken), []

    def __call__(self, stage, payload, schema):
        self.calls.append((stage, [item['source_quote'] for item in payload['items']]))
        items = payload['items']
        if stage == 'applicant_filter':
            if any(item['source_quote'] in self.broken for item in items):
                raise ValueError('applicant_filter 응답 검증 실패: Missing or unexpected response fields.')
            return {'judgments': [{'id': item['id'], 'provider': self.provider[item['source_quote']], 'question': '',
                                   'answerable_from_notice': False, 'reason': 'r1'} for item in items]}
        assert stage == 'applicant_check'
        return {'judgments': [{'id': item['id'], 'about_applicant': self.about.get(item['source_quote'], False),
                               'reason': 'r2'} for item in items]}


class ApplicantFilterTest(unittest.TestCase):
    def test_applicant_items_are_kept_without_a_second_look(self):
        model = FakeModel({'부채비율 1,000% 이상 기업 제외': 'applicant'})
        result = af.filter_requirements([requirement('부채비율 1,000% 이상 기업 제외')], model)
        self.assertFalse(af.excluded(result[0]))
        self.assertEqual([stage for stage, _ in model.calls], ['applicant_filter'])

    def test_exclusion_needs_both_questions_to_say_no(self):
        quotes = ['평가위원회는 비공개로 운영', '체납 기업은 제외', '사업계획서 작성']
        model = FakeModel({quotes[0]: 'notice', quotes[1]: 'notice', quotes[2]: 'applicant'},
                          about={quotes[1]: True})
        result = af.filter_requirements([requirement(q) for q in quotes], model)
        self.assertEqual([af.excluded(r) for r in result], [True, False, False])
        # Only what the first question would exclude is looked at again.
        self.assertEqual(model.calls[1], ('applicant_check', quotes[:2]))
        self.assertEqual(result[0]['applicant_filter']['provider'], 'notice')

    def test_failed_batch_keeps_its_items_and_is_recorded(self):
        quotes = ['a 제출서류 반환 안내', 'b', 'c', 'd', 'e 점수 산정 방식']
        model = FakeModel({q: 'notice' for q in quotes}, broken={'a 제출서류 반환 안내'})
        reviews = []
        result = af.filter_requirements([requirement(q) for q in quotes], model, reviews)
        self.assertEqual([af.excluded(r) for r in result], [False, False, False, False, True])
        self.assertEqual(reviews[0]['reason'], 'applicant_filter_failed')
        self.assertEqual(len(reviews[0]['titles']), af.BATCH)

    def test_input_is_not_mutated_and_batches_match_measurement(self):
        items = [requirement(f'항목 {i}') for i in range(9)]
        model = FakeModel({r['requirement_quote']: 'applicant' for r in items})
        af.filter_requirements(items, model)
        self.assertTrue(all('applicant_filter' not in r for r in items))
        self.assertEqual([len(q) for _, q in model.calls], [4, 4, 1])

    def test_switch(self):
        with mock.patch.dict(os.environ, {'COMPANY_INFORMATION_APPLICANT_FILTER': 'false'}):
            self.assertFalse(af.enabled())
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(af.enabled())

    def test_production_prompts_are_the_measured_ones(self):
        builder = ast.parse((ROOT / 'app/services/company_information/builder.py').read_text(encoding='utf-8'))
        namespace = {}
        exec(compile(ast.Module(body=[n for n in builder.body if isinstance(n, ast.FunctionDef) and n.name == 'request_system'],
                                type_ignores=[]), 'builder', 'exec'), namespace)
        script = ast.parse((ROOT / 'scripts/eval_screening.py').read_text(encoding='utf-8'))
        measured = {n.targets[0].id: ast.literal_eval(n.value) for n in script.body
                    if isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') in ('NEW_SYSTEM', 'CHECK_SYSTEM')}
        self.assertEqual(namespace['request_system']('applicant_filter'), measured['NEW_SYSTEM'])
        self.assertEqual(namespace['request_system']('applicant_check'), measured['CHECK_SYSTEM'])


if __name__ == '__main__':
    unittest.main()
