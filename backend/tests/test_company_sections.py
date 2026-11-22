"""Section-based notice extraction with a scripted model; never calls Ollama or a database."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.company_information import sections as s
from app.services.company_information.report import render_requirements

ROWS = [
    {'id': 'p1', 'document': '공고문.hwpx', 'text': '1 사업개요\n❍ 사업기간 : 2026. 2월 ~ 12월\n□ 지원요건\n'
        '① 기업요건 | 울산시 소재 본사 또는 주사업장(공장) 중소기업\n- 국세·지방세 체납 기업\n- 부채비율 1,000% 이상 기업'},
    # Overlapping paragraph: the parser stored the last two lines again.
    {'id': 'p2', 'document': '공고문.hwpx', 'text': '- 국세·지방세 체납 기업\n- 부채비율 1,000% 이상 기업\n❍ 제출서류\n'
        '| 1 | 사업자등록증(사본) | 국세청\n※ 모든서류는 한 개의 pdf파일로 제출'},
    {'id': 'p3', 'document': '공고문.hwpx', 'text': '❍ 정량평가 기준\n(30) | 청년직원 비율\n| ① 10%이상 | 15점 | ② 5%이상 | 10점\n'
        '3. 선정평가\n❍ 평가위원회는 비공개로 운영'},
    {'id': 'p4', 'document': '공고문.hwpx', 'text': '【서식 1】 신청서\n업 체 명 |  | 대 표 자 |\n1 | (예시) | 김세종\n'
        '【서식 2】 개인정보 동의서\n개인정보 수집 목적 | 지원사업 관리'},
    {'id': 'p5', 'document': '공고문.hwpx', 'text': '붙임 1 지원대상 업종\n제조업\n45 자동차 및 부품 판매업'},
]

KIND_BY_WORD = [('지원요건', 'eligibility'), ('제출서류', 'documents'), ('평가', 'evaluation'),  # "3. 선정평가" wrongly too
                ('서식', 'form'),  # "【서식 2】 개인정보 동의서" wrongly a form, as the 4B model did
                ('업종', 'sector_list')]


class Model:
    def __init__(self, broken=None):
        self.calls, self.broken = [], broken

    def __call__(self, stage, payload, schema):
        self.calls.append(stage)
        if stage == self.broken:
            return {'judgments': []} if stage == 'section_classify' else {'items': []}
        if stage == 'section_classify':
            return {'judgments': [{'id': i['id'], 'reason': '',
                                   'kind': next((k for w, k in KIND_BY_WORD if w in i['heading']), 'other')}
                                  for i in payload['items']]}
        items = []
        for line in payload['lines']:
            text = line['text']
            if stage == 'section_eligibility' and text.startswith(('①', '-')):
                items.append({'title': text.strip('- ①'), 'query': text, 'line_ids': [line['id']],
                              'condition': 'excluded' if text.startswith('-') else 'required'})
            elif stage == 'section_documents' and ('|' in text or text.startswith('※')):
                items.append({'title': '사업자등록증' if '|' in text else '제출 서류', 'query': text, 'line_ids': [line['id']]})
            elif stage == 'section_evaluation' and '청년직원' in text:
                # Real figures recombined into a wrong rule, as seen in the trial.
                items.append({'title': '청년직원 비율 15% 이상이면 5점', 'query': '청년 비율', 'line_ids': [line['id']]})
            elif stage == 'section_form' and '|' in text:
                items.append({'title': '명단 예시' if '예시' in text else '기업 기본정보', 'query': text,
                              'line_ids': [line['id']]})
            elif stage == 'section_form' and '개인정보' in text:
                items.append({'title': '개인정보 동의', 'query': text, 'line_ids': [line['id']]})
        return {'items': items}


def extract(model=None):
    reviews = []
    return s.extract_requirements(ROWS, model or Model(), reviews), reviews


class SectionExtractionTest(unittest.TestCase):
    def test_overlapping_paragraph_lines_are_read_once_with_exact_offsets(self):
        lines = s.document_lines(ROWS)
        texts = [l['text'] for l in lines]
        self.assertEqual(texts.count('- 국세·지방세 체납 기업'), 1)
        rows = {r['id']: r['text'] for r in ROWS}
        self.assertTrue(all(rows[l['row']][l['start']:l['end']] == l['text'] for l in lines))

    def test_heading_candidates_skip_table_rows_codes_and_scores(self):
        headings = [c['heading'] for c in s.candidates(s.document_lines(ROWS))]
        self.assertIn('□ 지원요건', headings)
        self.assertIn('❍ 제출서류', headings)
        self.assertIn('붙임 1 지원대상 업종', headings)
        self.assertNotIn('45 자동차 및 부품 판매업', headings)
        self.assertFalse(any('|' in h for h in headings))

    def test_requirements_are_grouped_and_rules_fix_the_models_mistakes(self):
        requirements, reviews = extract()
        by_title = {r['title']: r for r in requirements}
        # Kept to write from company documents
        self.assertEqual(by_title['기업요건 | 울산시 소재 본사 또는 주사업장(공장) 중소기업']['group'], 'write')
        self.assertEqual(by_title['부채비율 1,000% 이상 기업']['group'], 'write')       # a figure the documents show
        self.assertEqual(by_title['청년직원 비율']['group'], 'write')                    # invented score replaced
        self.assertEqual(by_title['지원 대상 업종 해당 여부']['group'], 'write')         # one item for the table
        self.assertEqual(by_title['기업 기본정보']['section_kind'], 'form')
        # Checklist
        self.assertEqual(by_title['국세·지방세 체납 기업']['group'], 'checklist')
        self.assertEqual(by_title['사업자등록증']['group'], 'checklist')
        # Noise and rule-overridden sections
        self.assertNotIn('제출 서류', by_title)          # ※ note, not a document
        self.assertNotIn('명단 예시', by_title)          # example row
        self.assertNotIn('개인정보 동의', by_title)      # consent form is not a form to fill
        self.assertFalse(any('위원회' in r['requirement_quote'] for r in requirements))
        summary = next(r for r in reviews if r['reason'] == 'section_extraction')
        self.assertIn({'heading': '3. 선정평가', 'kind': 'other', 'rule': 'evaluation->other'}, summary['sections'])

    def test_quotes_are_exact_spans_of_the_cited_paragraph(self):
        requirements, _ = extract()
        rows = {r['id']: r['text'] for r in ROWS}
        for requirement in requirements:
            self.assertEqual(len(requirement['notice_ids']), 1)
            self.assertIn(requirement['requirement_quote'], rows[requirement['notice_ids'][0]])
            self.assertIn(requirement['category'], ('eligibility', 'applicant_requirement'))

    def test_incomplete_classification_raises_for_the_fallback(self):
        with self.assertRaises(s.SectionExtractionError):
            extract(Model(broken='section_classify'))

    def test_nothing_to_write_raises_for_the_fallback(self):
        class OnlyDocuments(Model):
            def __call__(self, stage, payload, schema):
                answer = super().__call__(stage, payload, schema)
                return answer if stage in ('section_classify', 'section_documents') else {'items': []}
        with self.assertRaises(s.SectionExtractionError):
            s.extract_requirements([r for r in ROWS if r['id'] != 'p5'], OnlyDocuments(), [])

    def test_switch(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {'COMPANY_INFORMATION_SECTION_EXTRACTION': 'false'}):
            self.assertFalse(s.enabled())
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(s.enabled())


class CriteriaTest(unittest.TestCase):
    """Screening criteria are cleaned; the quote shown in the result stays the exact span."""
    def test_wrapped_sentence_is_rejoined_and_score_cells_are_dropped(self):
        quote = ('❍ 신청일 기준 최근 결산 부채비율이 500% 미만인\n기업으로서 자본잠식 상태가 아닌 기업\n'
                 '(8) | 점\n| | | 이상 | | 미만 |')
        self.assertEqual(s.criteria_of(quote),
                         ['❍ 신청일 기준 최근 결산 부채비율이 500% 미만인 기업으로서 자본잠식 상태가 아닌 기업'])

    def test_bullets_stay_separate_and_score_bands_are_removed(self):
        self.assertEqual(s.criteria_of('(30) | 청년직원 비율\n| ① 10%이상 | 15점 | ② 5%이상 | 10점'), ['청년직원 비율'])
        self.assertEqual(s.criteria_of('- 국세·지방세 체납 기업\n- 부채비율 1,000% 이상 기업\n1. 업력 3년 이상'),
                         ['- 국세·지방세 체납 기업', '- 부채비율 1,000% 이상 기업', '1. 업력 3년 이상'])

    def test_falls_back_to_the_quote_lines(self):
        self.assertEqual(s.criteria_of('(8) | 점'), ['(8) | 점'])

    def test_extracted_requirements_carry_criteria_without_changing_the_quote(self):
        requirements, _ = extract()
        rows = {r['id']: r['text'] for r in ROWS}
        for requirement in requirements:
            self.assertTrue(requirement['criteria'])
            self.assertIn(requirement['requirement_quote'], rows[requirement['notice_ids'][0]])
        self.assertFalse(any('15점' in c for r in requirements for c in r['criteria']))


class SearchTextTest(unittest.TestCase):
    def test_section_requirements_also_search_with_the_company_query(self):
        try:
            from app.services.company_information.bounded import search_text_of
        except ImportError as error:  # bounded needs httpx; runs in the backend venv
            self.skipTest(str(error))
        section = {'section_kind': 'eligibility', 'query': '회사의 부채비율, 재무상태표'}
        self.assertEqual(search_text_of('부채비율 기준은 무엇인가요?', section),
                         '부채비율 기준은 무엇인가요?\n회사의 부채비율, 재무상태표')
        self.assertEqual(search_text_of('질문', {'query': '줄 단위 추출'}), '질문')
        self.assertEqual(search_text_of('질문', {'section_kind': 'form', 'query': '질문'}), '질문')


class BoundedWiringTest(unittest.TestCase):
    def test_modules_imported_in_the_bounded_chain_are_never_reassigned(self):
        """Regression: 'sections' (module) was later reused as the verified-items list -> AttributeError."""
        import ast
        source = (Path(__file__).resolve().parents[1] / 'app/services/company_information/bounded.py').read_text(encoding='utf-8')
        function = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == '_run_bounded_chain')
        imported = {alias.asname or alias.name for node in ast.walk(function) if isinstance(node, ast.ImportFrom)
                    for alias in node.names}
        assigned = {node.id for node in ast.walk(function) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
        assigned |= {node.name for node in ast.walk(function) if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node is not function}
        self.assertIn('section_reader', imported)
        self.assertEqual(imported & assigned, set())


class ChecklistReportTest(unittest.TestCase):
    def test_checklist_is_listed_apart_from_excluded_notice_text(self):
        def record(title, status, **requirement):
            return {'requirement': {'title': title, 'requirement_quote': title, **requirement}, 'status': status, 'parts': []}
        records = [record('청년직원 비율', 'missing_evidence'),
                   record('사업자등록증', 'not_applicable', group='checklist', section_kind='documents'),
                   record('국세 체납 기업', 'not_applicable', group='checklist', section_kind='eligibility'),
                   record('개인정보 보유 기간', 'not_applicable')]
        text = '\n'.join(render_requirements(records, {}))
        self.assertIn('공고 요구사항 1개', text)
        self.assertIn('직접 확인할 체크리스트 2개 별도', text)
        checklist = text.split('## 체크리스트')[1].split('## 제외된 공고 문구')[0]
        self.assertIn('- [ ] 사업자등록증', checklist.split('### 해당하면')[0])
        self.assertIn('- [ ] 국세 체납 기업', checklist.split('### 해당하면')[1])
        self.assertIn('- 개인정보 보유 기간', text.split('## 제외된 공고 문구')[1])
        self.assertNotIn('사업자등록증', text.split('## 제외된 공고 문구')[1])


if __name__ == '__main__':
    unittest.main()
