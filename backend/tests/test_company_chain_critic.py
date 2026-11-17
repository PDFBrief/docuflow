import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from app.services.company_information import chain
from app.services.company_information.builder import run_chain
from chain_fixtures import CHAIN_STAGES, chain_answer
from test_company_outline_chain import fixture

ARGS = NS(generation_context=20000)


def item(rid, evidence):
    return {'id': rid, 'title': f'항목 {rid}', 'question': '질문', 'evidence': [
        {'id': f'{rid}-E{j}', 'document': '01.pdf', 'text': text} for j, text in enumerate(evidence, 1)]}


class ReviewRequirementTests(unittest.TestCase):
    def test_other_programs_schedule_is_rejected_and_its_sentence_dropped(self):
        items = [item('R1', ['대표자는 윤서하이며 1990년생이다.', 'aT 수출지원시스템 접수 마감은 11.16이다.'])]
        def checked(stage, payload, schema):
            if stage == chain.DRAFT:
                return {'statements': [{'requirement_id': 'R1', 'sentences': [
                    {'text': '대표자는 1990년생 윤서하이다.', 'evidence_ids': ['R1-E1']},
                    {'text': '접수 마감은 11월 16일이다.', 'evidence_ids': ['R1-E2']}]}]}
            return {'reviews': [{'requirement_id': 'R1', 'faithful': True, 'reason': 'r', 'correction': '',
                                 'evidence': [{'evidence_id': 'R1-E1', 'answers': True}, {'evidence_id': 'R1-E2', 'answers': False}]}]}
        verdict = chain.review_requirements(items, checked, ARGS)['R1']
        self.assertEqual(verdict['accepted_evidence'], ['R1-E1'])
        self.assertEqual(verdict['rejected_evidence'], ['R1-E2'])
        self.assertEqual([s['text'] for s in verdict['sentences']], ['대표자는 1990년생 윤서하이다.'])

    def test_missing_or_repeated_verdict_never_approves(self):
        items = [item('R1', ['가']), item('R2', ['나'])]
        def checked(stage, payload, schema):
            if stage == chain.DRAFT:
                return chain_answer(stage, payload)
            ok = {'faithful': True, 'reason': 'r', 'correction': ''}
            return {'reviews': [{'requirement_id': 'R1', 'evidence': [{'evidence_id': 'R1-E1', 'answers': True}], **ok},
                                {'requirement_id': 'R1', 'evidence': [{'evidence_id': 'R1-E1', 'answers': True}], **ok}]}
        verdicts = chain.review_requirements(items, checked, ARGS)
        self.assertIn('error', verdicts['R1'])
        self.assertIn('error', verdicts['R2'])

    def test_sentence_citing_another_requirements_evidence_is_dropped(self):
        items = [item('R1', ['가']), item('R2', ['나'])]
        def checked(stage, payload, schema):
            if stage == chain.DRAFT:
                return {'statements': [{'requirement_id': 'R1', 'sentences': [{'text': '섞인 문장', 'evidence_ids': ['R2-E1']}]},
                                       {'requirement_id': 'R2', 'sentences': [{'text': '나 문장', 'evidence_ids': ['R2-E1']}]}]}
            return chain_answer(stage, payload)
        verdicts = chain.review_requirements(items, checked, ARGS)
        self.assertEqual(verdicts['R1']['sentences'], [])
        self.assertEqual([s['text'] for s in verdicts['R2']['sentences']], ['나 문장'])

    def test_requirements_are_batched_within_the_context(self):
        items = [item(f'R{i}', ['가' * 400]) for i in range(1, 7)]
        self.assertEqual(len(chain.fit_batches(items, NS(generation_context=100000))), 1)
        self.assertGreater(len(chain.fit_batches(items, NS(generation_context=7000))), 1)


class StatementUnitTests(unittest.TestCase):
    def test_accepted_statement_is_stored_as_a_unit_citing_the_evidence_unit(self):
        reports, corpus = fixture()
        notices = [dict(id='n1', version_id='nv', text='시험 비용을 제시한다.')]

        def generate(stage, payload, schema):
            if stage == 'outline':
                return {'sections': [dict(category='applicant_requirement', title='시험 비용', query='비용', notice_ids=['n1'],
                                          requirement_quote=payload['quote_options'][0]['id'])]}
            if stage == 'requirement_check':
                return dict(answer_kind='company_fact', valid=True, question='시험 비용은?', reason='r', required_parts=['P1'])
            if stage == 'coverage_check':
                quote = next(q for q in payload['quote_options'] if '30만 원' in q['text'])
                return {'answers': [dict(part=payload['required_parts'][0], status='supported', source_id=quote['source_id'],
                                         quote=quote['id'], reason='r')]}
            if stage in CHAIN_STAGES:
                return chain_answer(stage, payload, text='신규 제품 시험 비용은 30만 원이다.')
            self.fail(stage)

        with tempfile.TemporaryDirectory() as folder:
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            result = run_chain(reports, corpus, args, generate=generate,
                               embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0.5, 0.5]), notice_corpus=notices)
        statements = [u for u in result['units'] if u.get('kind') == 'statement']
        evidence_units = [u for u in result['units'] if u.get('kind') != 'statement']
        self.assertEqual(len(statements), 1)
        self.assertEqual(statements[0]['body'], '신규 제품 시험 비용은 30만 원이다.')
        self.assertEqual(statements[0]['source_ids'], evidence_units[0]['source_ids'])
        self.assertEqual(statements[0]['requirement_links'][0]['unit_kind'], 'statement')


if __name__ == '__main__':
    unittest.main()
