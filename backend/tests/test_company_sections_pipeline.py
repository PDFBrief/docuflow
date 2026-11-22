"""Section extraction inside the bounded pipeline: checklist items are never searched, and a
failed section extraction falls back to the line-by-line outline. Never calls Ollama."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from app.services.company_information.builder import run_chain
from test_company_outline_chain import fixture
from chain_fixtures import CHAIN_STAGES, chain_answer

NOTICE = [dict(id='n1', version_id='nv', text='□ 지원요건\n- 창원시 관내 본사 보유 기업\n- 국세 체납 기업\n'
               '❍ 제출서류\n| 1 | 사업자등록증 | 필 수')]
VERDICT = dict(answer_kind='applicant_response', valid=True, question='회사 소재지는?', required_parts=['P1'], reason='요구')


class SectionPipelineTest(unittest.TestCase):
    def run_pipeline(self, broken_sections=False):
        calls, checked = [], []

        def generate(stage, payload, schema):
            calls.append(stage)
            if stage == 'section_classify':
                if broken_sections:
                    raise ValueError('section_classify 응답 검증 실패: Missing or unexpected response fields.')
                kinds = {'□ 지원요건': 'eligibility', '❍ 제출서류': 'documents'}
                return {'judgments': [dict(id=i['id'], kind=kinds.get(i['heading'], 'other'), reason='')
                                      for i in payload['items']]}
            if stage == 'section_eligibility':
                return {'items': [dict(title=l['text'].lstrip('- '), query=l['text'], line_ids=[l['id']],
                                       condition='excluded' if '체납' in l['text'] else 'required')
                                  for l in payload['lines'] if l['text'].startswith('-')]}
            if stage == 'section_documents':
                return {'items': [dict(title='사업자등록증', query='사업자등록증', line_ids=[l['id']])
                                  for l in payload['lines'] if '|' in l['text']]}
            if stage == 'outline':
                q = payload['quote_options'][0]
                return {'sections': [dict(category='applicant_requirement', title='소재지', query='소재지',
                                          notice_ids=[q['source_id']], requirement_quote=q['id'])]}
            if stage == 'requirement_check':
                checked.append(payload['requirement']['source_quote'])
                return VERDICT
            if stage == 'requirement_check_batch':
                checked.extend(i['requirement']['source_quote'] for i in payload['items'])
                return {'judgments': [dict(id=i['id'], verdict=VERDICT) for i in payload['items']]}
            if stage == 'coverage_check':
                return {'answers': [dict(part=payload['required_parts'][0], status='not_found', source_id='', quote='', reason='')]}
            if stage in CHAIN_STAGES:
                return chain_answer(stage, payload)
            self.fail(stage)

        reports, corpus = fixture()
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {'COMPANY_INFORMATION_SECTION_EXTRACTION': 'true'}):
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            result = run_chain(reports, corpus, args, generate=generate,
                               embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0., 1.]), notice_corpus=NOTICE)
        return result, calls, checked

    def test_checklist_items_are_never_screened_or_searched(self):
        result, calls, checked = self.run_pipeline()
        self.assertNotIn('generation_failure', result)
        self.assertNotIn('outline', calls)
        records = {r['requirement']['title']: r for r in result['selection_validation']['requirements']}
        self.assertEqual(records['국세 체납 기업']['status'], 'not_applicable')
        self.assertEqual(records['국세 체납 기업']['requirement']['group'], 'checklist')
        self.assertEqual(records['사업자등록증']['requirement']['group'], 'checklist')
        self.assertEqual(records['창원시 관내 본사 보유 기업']['requirement']['group'], 'write')
        self.assertNotEqual(records['창원시 관내 본사 보유 기업']['status'], 'not_applicable')
        # Only the requirement to write was screened.
        self.assertEqual(checked, ['- 창원시 관내 본사 보유 기업'])

    def test_failed_section_extraction_falls_back_to_the_outline(self):
        result, calls, _ = self.run_pipeline(broken_sections=True)
        self.assertNotIn('generation_failure', result)
        self.assertIn('section_classify', calls)
        self.assertIn('outline', calls)
        self.assertTrue(result['selection_validation']['requirements'])


if __name__ == '__main__':
    unittest.main()
