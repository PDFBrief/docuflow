import ast
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import (CONTRACT, aggregate_metrics, citation_counts, quote_options, read_jsonl,
                  schema_for, split_rows, training_tokens, validate_answer, validate_rows)
from prepare_annotations import prepare


class DataTests(unittest.TestCase):
    def setUp(self): self.rows = read_jsonl(ROOT / 'demo_annotations.jsonl')

    def test_review_required_and_source_mismatch_rejected(self):
        validate_rows(self.rows)
        self.rows[0]['reviewed'] = False
        with self.assertRaises(ValueError): validate_rows(self.rows)
        self.rows[0]['reviewed'] = True
        self.rows[0]['answer']['sections'][0]['notice_ids'] = ['not-in-input']
        with self.assertRaises(Exception): validate_rows(self.rows)

    def test_empty_negative_answer_is_valid(self):
        row = self.rows[0]
        validate_answer({'sections': []}, row['input'])

    def test_group_split_is_deterministic_and_disjoint(self):
        splits = split_rows(self.rows)
        self.assertEqual(splits, split_rows(self.rows))
        self.assertTrue(all(splits.values()))
        self.assertEqual(sum(len(values) for values in splits.values()), len(self.rows))
        groups = [{r['split_group'] for r in rows} for rows in splits.values()]
        for i, group in enumerate(groups):
            for other in groups[i+1:]: self.assertFalse(group & other)

    def test_same_notice_or_duplicate_content_cannot_leak(self):
        duplicate = copy.deepcopy(self.rows[0])
        duplicate.update(id='new', split_group='other')
        with self.assertRaises(ValueError): split_rows(self.rows + [duplicate])
        duplicate['notice_id'] = 'different-notice'
        with self.assertRaises(ValueError): split_rows(self.rows + [duplicate])

    def test_quote_generator_matches_production_ast_contract(self):
        source = ROOT.parents[1] / 'backend/app/services/company_information/builder.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {'outline_options', 'request_system', 'schema_for'}]
        namespace = {}
        exec(compile(ast.Module(body=functions, type_ignores=[]), '<production>', 'exec'), namespace)
        sources = [{'id': 'P', 'text': '필수 서류 표\n' + '긴 문장' * 200 + '\n12345'}]
        self.assertEqual(quote_options(sources), namespace['outline_options'](sources))
        self.assertEqual(CONTRACT['system'], namespace['request_system']('outline'))
        payload = {'announcement_sources': [{'id': 'P'}], 'quote_options': quote_options(sources)}
        self.assertEqual(schema_for(payload), namespace['schema_for']('outline', ['P'], 8, [q['id'] for q in payload['quote_options']]))

    def test_bad_prediction_and_duplicates_affect_counts(self):
        answer = self.rows[0]['answer']
        counts = citation_counts(answer, {'sections': []})
        self.assertEqual(counts, {'tp': 0, 'fp': 0, 'fn': 1})
        repeated = {'sections': answer['sections'] * 2}
        self.assertEqual(citation_counts(answer, repeated), {'tp': 1, 'fp': 1, 'fn': 0})
        metrics = aggregate_metrics([{'valid': False, 'counts': counts}])
        self.assertEqual(metrics['quote_category_recall'], 0)
        self.assertEqual(metrics['schema_valid_rate'], 0)

    def test_annotation_drafts_are_unreviewed_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'annotations.jsonl'
            prepare(ROOT / 'sources.example.jsonl', output)
            rows = read_jsonl(output)
            self.assertFalse(rows[0]['reviewed'])
            self.assertIsNone(rows[0]['answer'])
            with self.assertRaises(ValueError): validate_rows(rows)
            with self.assertRaises(ValueError): prepare(ROOT / 'sources.example.jsonl', output)

    def test_masking_and_oversized_samples_fail_without_truncation(self):
        class Tokenizer:
            def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=False):
                text = ''.join(m['role'] + ':' + m['content'] + '\n' for m in messages)
                return text + ('assistant:' if add_generation_prompt else '')
            def __call__(self, text, **kwargs): return {'input_ids': [ord(c) for c in text]}
        row = self.rows[0]
        encoded = training_tokens(Tokenizer(), row, 10000, 1000)
        prefix = encoded['labels'].index(next(x for x in encoded['labels'] if x != -100))
        self.assertGreater(prefix, 0)
        self.assertTrue(all(x == -100 for x in encoded['labels'][:prefix]))
        self.assertEqual(encoded['labels'][prefix:], encoded['input_ids'][prefix:])
        with self.assertRaises(ValueError): training_tokens(Tokenizer(), row, 50, 10)

    def test_notebook_cells_compile_and_embedded_files_are_current(self):
        notebook = json.loads((ROOT / 'company_requirements_qlora.ipynb').read_text(encoding='utf-8'))
        for i, cell in enumerate(notebook['cells']):
            if cell['cell_type'] == 'code':
                compile(''.join(cell['source']), f'notebook-cell-{i}', 'exec')
        bootstrap = ast.parse(''.join(next(c for c in notebook['cells'] if c['cell_type'] == 'code')['source']))
        files = next(ast.literal_eval(n.value) for n in bootstrap.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'BUNDLED_FILES' for t in n.targets))
        for name, text in files.items(): self.assertEqual(text, (ROOT / name).read_text(encoding='utf-8-sig'))

    def test_explicit_output_schema_and_ai_review_opt_in(self):
        from core import prompt_messages
        row = copy.deepcopy(self.rows[0])
        messages = prompt_messages(row)
        request = json.loads(messages[1]['content'])
        self.assertEqual(request['input'], row['input'])
        self.assertEqual(request['output_schema'], schema_for(row['input']))
        self.assertIn('문자열 배열이 아니라 객체 배열', messages[0]['content'])
        row.update(reviewed=False, ai_review_status='text_review_passed',
                   ai_review_version='test-v1', ai_review_notes='AI-only source text check')
        with self.assertRaises(ValueError): validate_rows([row])
        validate_rows([row], allow_ai_reviewed=True)
        row.pop('ai_review_notes')
        with self.assertRaises(ValueError): validate_rows([row], allow_ai_reviewed=True)

    def test_prediction_error_diagnostics(self):
        import jsonschema
        from core import prediction_error_kind
        self.assertEqual(prediction_error_kind(json.JSONDecodeError('bad', '', 0)), 'invalid_json')
        row = self.rows[0]
        with self.assertRaises(jsonschema.ValidationError) as caught:
            validate_answer({'sections': ['wrong']}, row['input'])
        self.assertEqual(prediction_error_kind(caught.exception), 'schema_error')
        self.assertEqual(prediction_error_kind(ValueError('출력 한도 도달')), 'output_truncated')
        self.assertEqual(prediction_error_kind(ValueError('인용과 출처 ID가 다릅니다.')), 'source_error')

if __name__ == '__main__': unittest.main()
