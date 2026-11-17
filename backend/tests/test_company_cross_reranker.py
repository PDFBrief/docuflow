"""Wide embedding pool -> dedicated reranker -> the LLM verifies the best candidates."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from app.services.company_information import cross_reranker
from app.services.company_information.builder import run_chain
from test_company_outline_chain import fixture


class FakeModel:
    def predict(self, pairs, **_):
        return [1. if 'ANSWER' in text else 0. for _, text in pairs]


class PoolTests(unittest.TestCase):
    def test_pool_grows_with_the_users_paragraphs_within_bounds(self):
        self.assertEqual([cross_reranker.pool_size(n, 'cuda') for n in (10, 100, 600, 5000)], [20, 20, 30, 40])

    def test_cpu_pool_is_smaller(self):
        self.assertEqual([cross_reranker.pool_size(n, 'cpu') for n in (10, 300, 5000)], [10, 15, 20])


class RerankTests(unittest.TestCase):
    rows = [dict(paragraph_id=f'p{i}', content=f'text {i}', embedding_text=f'text {i}') for i in range(5)]

    def test_without_a_model_embedding_order_is_kept(self):
        with patch.object(cross_reranker, 'get_reranker', return_value=None):
            selected, rest, info = cross_reranker.rerank('q', self.rows, 2)
        self.assertEqual([r['paragraph_id'] for r in selected], ['p0', 'p1'])
        self.assertEqual([r['paragraph_id'] for r in rest], ['p2', 'p3', 'p4'])
        self.assertEqual(info['status'], 'embedding_order')

    def test_model_scores_reorder_candidates(self):
        rows = [*self.rows[:3], dict(paragraph_id='a', content='ANSWER', embedding_text='heading\nANSWER')]
        with patch.object(cross_reranker, 'get_reranker', return_value=FakeModel()):
            selected, rest, info = cross_reranker.rerank('q', rows, 2)
        self.assertEqual([r['paragraph_id'] for r in selected], ['a', 'p0'])
        self.assertEqual(info['status'], 'completed')

    def test_reranking_is_skipped_when_the_remaining_time_cannot_cover_it(self):
        with patch.object(cross_reranker, 'get_reranker', return_value=FakeModel()), \
                patch.object(cross_reranker, '_measured', [1.0]):          # 1s per candidate (CPU-like)
            selected, _, info = cross_reranker.rerank('q', self.rows, 2, remaining_seconds=10.)
            self.assertEqual(info['reason'], 'not_enough_time')
            self.assertEqual([r['paragraph_id'] for r in selected], ['p0', 'p1'])
            _, _, info = cross_reranker.rerank('q', self.rows, 2, remaining_seconds=300.)
            self.assertEqual(info['status'], 'completed')

    def test_a_failing_model_falls_back_to_embedding_order(self):
        broken = NS(predict=lambda *a, **k: (_ for _ in ()).throw(RuntimeError('cuda error')))
        with patch.object(cross_reranker, 'get_reranker', return_value=broken):
            selected, _, info = cross_reranker.rerank('q', self.rows, 2)
        self.assertEqual([r['paragraph_id'] for r in selected], ['p0', 'p1'])
        self.assertEqual(info['reason'], 'RuntimeError')


class PipelineTests(unittest.TestCase):
    def run_case(self):
        reports, corpus = fixture()
        base = {k: v for k, v in corpus[0].items() if k not in ('paragraph_id', 'content', 'embedding_text', 'vector')}
        corpus += [{**base, 'paragraph_id': f'd{i}', 'paragraph_index': 10+i, 'content': f'Unrelated activity {i}.',
                    'embedding_text': f'Unrelated activity {i}.', 'vector': [0.1, 1.]} for i in range(10)]
        # The answer is the least similar paragraph by embedding: outside the first 6.
        corpus.append({**base, 'paragraph_id': 'answer', 'paragraph_index': 99, 'content': 'ANSWER: we export rice snacks.',
                       'embedding_text': 'ANSWER: we export rice snacks.', 'vector': [1., 0.2]})
        def generate(stage, payload, schema):
            if stage == 'outline':
                return {'sections': [dict(category='applicant_requirement', title='Export item', query='Export item',
                        notice_ids=['n1'], requirement_quote=payload['quote_options'][0]['id'])]}
            if stage == 'requirement_check':
                return dict(answer_kind='applicant_response', valid=True, question='What does the company export?',
                            required_parts=['P1'], reason='Demand')
            if stage == 'coverage_check':
                hit = next((q for q in payload['quote_options'] if 'ANSWER' in q['text']), None)
                return {'answers': [dict(part=payload['required_parts'][0], status='supported' if hit else 'not_found',
                        source_id=hit['source_id'] if hit else '', quote=hit['id'] if hit else '', reason='x')]}
            if stage == 'evidence_check':
                return dict(answers_question=True, all_parts_supported=True, context_preserved=True, reason='x')
            self.fail(stage)
        with tempfile.TemporaryDirectory() as folder:
            args = NS(output=Path(folder), bounded_validation=True, top_k=3, generation_context=20000, chain_max_sections=8,
                      validation_max_calls=12, validation_seconds=180, generation_attempts=2)
            return run_chain(reports, corpus, args, generate=generate,
                             embed=lambda q: dict(model='fixture', dimensions=2, embedding=[0., 1.]),
                             notice_corpus=[dict(id='n1', version_id='nv', text='State the export item.')])

    def test_reranker_brings_a_low_embedding_rank_answer_to_the_llm(self):
        with patch.object(cross_reranker, 'get_reranker', return_value=FakeModel()):
            result = self.run_case()
        self.assertEqual(result['selection_validation']['requirements'][0]['status'], 'supported')
        self.assertIn('ANSWER: we export rice snacks.', [u['body'] for u in result['units']])

    def test_without_the_reranker_the_pipeline_still_completes_in_embedding_order(self):
        with patch.object(cross_reranker, 'get_reranker', return_value=None):
            result = self.run_case()
        self.assertNotIn('generation_failure', result)
        self.assertEqual(result['selection_validation']['requirements'][0]['status'], 'missing_evidence')


if __name__ == '__main__':
    unittest.main()
