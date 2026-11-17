import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from app.services.company_information.bounded import fit_evidence_group, rank_by_company_match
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


class EvidenceGroupTests(unittest.TestCase):
    def test_group_is_the_prefix_that_fits(self):
        pending = [[dict(part=f'part{i}', status='supported', source_id='p', quote='가' * 1500, reason='r'),
                    dict(id='p', document='d', text='가' * 1500)] for i in range(4)]
        self.assertEqual(len(fit_evidence_group('질문', pending, NS(generation_context=100000))), 4)
        small = fit_evidence_group('질문', pending, NS(generation_context=7000))
        self.assertTrue(1 <= len(small) < 4)


class VerificationRequestTests(unittest.TestCase):
    def run_case(self, evidence_answer):
        reports, corpus = fixture()
        calls = []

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
            if stage == 'evidence_check':
                return evidence_answer
            self.fail(stage)

        with tempfile.TemporaryDirectory() as folder:
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            result = run_chain(reports, corpus, args, generate=generate,
                               embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0.5, 0.5]), notice_corpus=NOTICE)
        return result['selection_validation']['requirements'][0], calls

    def test_all_candidates_fit_one_coverage_request(self):
        record, calls = self.run_case(dict(answers_question=True, all_parts_supported=True, context_preserved=True, reason='ok'))
        self.assertEqual(record['status'], 'supported')
        self.assertEqual(calls.count('coverage_check'), 1)

    def test_rejected_evidence_is_not_published(self):
        record, _ = self.run_case(dict(answers_question=False, all_parts_supported=False, context_preserved=True, reason='no'))
        self.assertNotEqual(record['status'], 'supported')
        self.assertEqual(record['parts'], [])


class EvidenceBatchTests(unittest.TestCase):
    def run_batch(self, judgments):
        from app.services.company_information import bounded
        reports, corpus = fixture()
        notices = [dict(id='n1', version_id='nv', text='주요 제품과 시험 비용을 적는다.\n주요 제품 |\n시험 비용 |')]
        calls = []

        def generate(stage, payload, schema):
            calls.append(stage)
            if stage == 'outline':
                q = {o['text']: o['id'] for o in payload['quote_options']}
                return {'sections': [dict(category='applicant_requirement', title='제품과 비용', query='제품 비용',
                                          notice_ids=['n1'], requirement_quote=q['주요 제품과 시험 비용을 적는다.'])]}
            if stage == 'requirement_check':
                return dict(answer_kind='company_fact', valid=True, question='회사 제품과 시험 비용은?', reason='양식', required_parts=['P1'])
            if stage == 'coverage_check':
                quotes = {o['text']: o for o in payload['quote_options']}
                part = payload['required_parts'][0]
                # Two proposed answers for the same part from two sources.
                return {'answers': [dict(part=part, status='supported', source_id=quotes[t]['source_id'], quote=quotes[t]['id'], reason='근거')
                                    for t in ('포장 제품을 제조한다.', '신규 제품 시험 비용은 30만 원이다.') if t in quotes][:1]}
            if stage == 'evidence_check_batch':
                self.assertEqual(len(payload['checks']), 2)
                return {'judgments': judgments}
            if stage == 'evidence_check':
                return dict(answers_question=False, all_parts_supported=False, context_preserved=False, reason='no')
            self.fail(stage)

        # Force two pending answers: the second coverage batch appends to the first.
        original = bounded.fit_evidence_group
        with tempfile.TemporaryDirectory() as folder:
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            from unittest.mock import patch
            def group(question, pending, args):
                pending.append(pending[0]) if len(pending) == 1 else None
                return original(question, pending, args)
            with patch.object(bounded, 'fit_evidence_group', side_effect=group):
                result = run_chain(reports, corpus, args, generate=generate,
                                   embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0.5, 0.5]), notice_corpus=notices)
        return result['selection_validation']['requirements'][0], calls

    def test_batch_review_is_one_request(self):
        ok = dict(answers_question=True, all_parts_supported=True, context_preserved=True, reason='ok')
        record, calls = self.run_batch([dict(id='C1', **ok), dict(id='C2', **ok)])
        self.assertEqual(calls.count('evidence_check_batch'), 1)
        self.assertEqual(record['status'], 'supported')

    def test_missing_or_repeated_verdict_does_not_approve(self):
        ok = dict(answers_question=True, all_parts_supported=True, context_preserved=True, reason='ok')
        record, _ = self.run_batch([dict(id='C1', **ok), dict(id='C1', **ok)])
        self.assertNotEqual(record['status'], 'supported')


if __name__ == '__main__':
    unittest.main()
