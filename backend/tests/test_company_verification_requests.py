import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from app.services.company_information.bounded import rank_by_company_match
from chain_fixtures import CHAIN_STAGES, chain_answer
from app.services.company_information.builder import run_chain
from app.services.company_information.validation import requirement_schema
from test_company_outline_chain import fixture


NOTICE = [dict(id='n1', version_id='nv', text='회사 개요\n주요 제품과 시험 비용을 적는다.\n주요 제품 |\n시험 비용 |')]


def outline(payload):
    q = {o['text']: o['id'] for o in payload['quote_options']}
    return {'sections': [dict(category='applicant_requirement', title='제품과 비용', query='제품 비용',
                              notice_ids=['n1'], requirement_quote=q['주요 제품과 시험 비용을 적는다.'])]}


class SchemaTests(unittest.TestCase):
    def test_screening_parts_stay_bounded_and_unreadable_is_a_verdict(self):
        schema = requirement_schema([f'P{i}' for i in range(1, 10)])
        self.assertEqual(schema['properties']['required_parts']['maxItems'], 6)
        self.assertIn('unreadable', schema['properties']['answer_kind']['enum'])


class RankTests(unittest.TestCase):
    def test_requirements_the_company_documents_match_come_first(self):
        req = lambda name, notice, version: dict(title=name, notice_ids=[notice], notice_version_id=version)
        requirements = [req('manual image size', 'm1', 'manual'), req('company name', 'f1', 'form'),
                        req('form other', 'f2', 'form'), req('manual password', 'm2', 'manual')]
        reports = [{'paragraph_matches': [
            dict(owner_id='o', notice_paragraph_id='f1', notice_version_id='form', similarity=0.7, document_score=0.5),
            dict(owner_id='o', notice_paragraph_id='m1', notice_version_id='manual', similarity=0.4, document_score=0.3),
            dict(owner_id='x', notice_paragraph_id='m2', notice_version_id='manual', similarity=0.9, document_score=0.9)]}]
        ranked = [r['title'] for r in rank_by_company_match(requirements, reports, 'o')]
        # Paragraph match first, then the better matching document; another owner's matches are ignored.
        self.assertEqual(ranked, ['company name', 'manual image size', 'form other', 'manual password'])


class PairedCandidateTests(unittest.TestCase):
    def test_hierarchically_paired_paragraph_is_the_first_candidate(self):
        reports, corpus = fixture()   # pairs notice paragraph n1 with company paragraph p1
        notices = [dict(id='n1', version_id='nv', text='시험과 인증에 필요한 사업 내용을 설명한다.')]
        first_sources = []

        def generate(stage, payload, schema):
            if stage == 'outline':
                return {'sections': [dict(category='applicant_requirement', title='사업 내용', query='사업 내용',
                                          notice_ids=['n1'], requirement_quote=payload['quote_options'][0]['id'])]}
            if stage == 'requirement_check':
                return dict(answer_kind='company_fact', valid=True, question='회사 사업 내용은?', reason='r', required_parts=['P1'])
            if stage == 'coverage_check':
                first_sources.append([s['id'] for s in payload['company_sources']])
                return {'answers': [dict(part=payload['required_parts'][0], status='not_found', source_id='', quote='', reason='')]}
            return chain_answer(stage, payload)

        with tempfile.TemporaryDirectory() as folder:
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            # The query vector favours p2; without the pair p1 would come second.
            run_chain(reports, corpus, args, generate=generate,
                      embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0., 1.]), notice_corpus=notices)
        self.assertEqual(first_sources[0][0], 'p1')


class VerificationRequestTests(unittest.TestCase):
    def run_case(self, evidence_answer):
        reports, corpus = fixture()
        calls = []
        calls_by_stage = {}

        def generate(stage, payload, schema):
            calls.append(stage)
            if stage == 'outline':
                return outline(payload)
            if stage == 'requirement_check':
                return dict(answer_kind='company_fact', valid=True, question='회사 제품과 시험 비용은?', reason='양식', required_parts=['P1'])
            if stage == 'coverage_check':
                # Source text is sent once: in quote_options, not in company_sources.
                self.assertTrue(all('text' not in source for source in payload['company_sources']))
                self.assertTrue(payload['quote_options'])
                quotes = {o['text']: o for o in payload['quote_options']}
                part = payload['required_parts'][0]
                answers = [dict(part=part, status='supported', source_id=quotes[t]['source_id'], quote=quotes[t]['id'], reason='근거')
                           for t in ('신규 제품 시험 비용은 30만 원이다.',) if t in quotes]
                return {'answers': answers or [dict(part=part, status='not_found', source_id='', quote='', reason='')]}
            if stage in CHAIN_STAGES:
                calls_by_stage.setdefault(stage, 0)
                calls_by_stage[stage] += 1
                return chain_answer(stage, payload, **evidence_answer)
            self.fail(stage)

        with tempfile.TemporaryDirectory() as folder:
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            result = run_chain(reports, corpus, args, generate=generate,
                               embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0.5, 0.5]), notice_corpus=NOTICE)
        return result['selection_validation']['requirements'][0], calls

    def test_all_candidates_fit_one_coverage_request(self):
        record, calls = self.run_case(dict(accept=True))
        self.assertEqual(record['status'], 'supported')
        self.assertEqual(calls.count('coverage_check'), 1)
        # Chain writes, the critic agent reviews: no separate per-quote evidence check.
        self.assertEqual([c for c in calls if c in CHAIN_STAGES], ['draft_statements', 'critique_statements'])
        self.assertEqual(record['statements'][0]['text'], '회사 원문에 따른 요약 문장')

    def test_rejected_evidence_is_not_published(self):
        record, _ = self.run_case(dict(accept=False))
        self.assertEqual(record['status'], 'missing_evidence')
        self.assertEqual(record['parts'], [])
        self.assertEqual(record['statements'], [])

    def test_unfaithful_statement_is_repaired_once_then_dropped_but_evidence_kept(self):
        record, calls = self.run_case(dict(accept=True, faithful=False))
        self.assertEqual([c for c in calls if c in CHAIN_STAGES],
                         ['draft_statements', 'critique_statements', 'repair_statements', 'critique_statements'])
        self.assertEqual(record['status'], 'supported')
        self.assertEqual(record['statements'], [])


if __name__ == '__main__':
    unittest.main()
