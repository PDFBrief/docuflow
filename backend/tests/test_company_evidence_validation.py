"""Coverage tests exercise evidence vs. absence vs. incomplete search."""
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
import tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from scripts.company_evidence_validation import validate_requirements


def fixture():
    item=dict(title='任意情報',query='Company establishment',notice_ids=['n'],requirement_quote='企業の設立日を記載する。')
    notices=[dict(id='n',text=item['requirement_quote'])]
    corpus=[dict(owner_id='u',document_id='d',paragraph_id='p',name='source',content='Established 2031.',embedding_text='Established 2031.')]
    return item,notices,corpus


def args(calls=6):return NS(validation_max_calls=calls,validation_seconds=10,generation_context=8192)


def verdict(stage,payload,schema,status='supported',quote='Established 2031.'):
    if stage=='requirement_check':return dict(answer_kind='company_fact',valid=True,question='When was the entity established?',reason='required',required_parts=['P1'])
    if stage=='evidence_check':return dict(answers_question=True,all_parts_supported=True,context_preserved=True,reason='Confirmed establishment')
    return {'answers':[dict(part=payload['required_parts'][0],status=status,source_id='p' if status!='not_found' else '',
        quote=next((q['id'] for q in payload.get('quote_options',[]) if q['text']==quote),quote) if status!='not_found' else '',reason='fixture')]}


class CoverageTests(unittest.TestCase):
    def test_number_only_notice_is_invalid_without_any_model_calls(self):
        item,notices,corpus=fixture();item['requirement_quote']='1\n2\n3';notices[0]['text']='1\n2\n3'
        result=validate_requirements([item],notices,corpus,'u',args(),lambda *a:self.fail('No model call allowed'))
        self.assertEqual(result['requirements'][0]['status'],'invalid_requirement')
        self.assertEqual(result['model_calls'],0);self.assertFalse(result['ready_for_draft'])

    def test_supported_requires_exact_answer_quote_and_all_required_parts(self):
        item,notices,corpus=fixture()
        result=validate_requirements([item],notices,corpus,'u',args(),verdict)
        self.assertEqual(result['requirements'][0]['status'],'supported')
        self.assertTrue(result['ready_for_draft'])

    def test_unquoted_or_fabricated_answer_does_not_count_as_supported(self):
        item,notices,corpus=fixture()
        result=validate_requirements([item],notices,corpus,'u',args(),lambda s,p,f:verdict(s,p,f,quote='Invented result'))
        self.assertEqual(result['requirements'][0]['status'],'validation_incomplete')
        self.assertFalse(result['ready_for_draft'])

    def test_no_absence_conclusion_after_budget_exhaustion(self):
        item,notices,corpus=fixture()
        result=validate_requirements([item],notices,corpus,'u',args(1),verdict)
        self.assertEqual(result['requirements'][0]['status'],'validation_incomplete')
        self.assertFalse(result['requirements'][0]['scan_complete'])
        self.assertEqual(result['model_calls'],1)

    def test_not_found_only_after_every_original_source_checked(self):
        item,notices,corpus=fixture()
        corpus.append({**corpus[0],'paragraph_id':'repeat'})
        result=validate_requirements([item],notices,corpus,'u',args(),lambda s,p,f:verdict(s,p,f,status='not_found'))
        record=result['requirements'][0]
        self.assertTrue(record['scan_complete'])
        self.assertEqual(record['status'],'not_found_in_uploaded_sources')
        self.assertEqual(record['total_unique_sources'],1)
        self.assertEqual(result['duplicate_source_ids'],['repeat'])

    def test_recheck_finds_answer_outside_initial_candidates(self):
        item,notices,corpus=fixture()
        corpus.insert(0,{**corpus[0],'paragraph_id':'header','content':'Heading','embedding_text':'Heading'})
        result=validate_requirements([item],notices,corpus,'u',args(),verdict,candidates={item['title']:['header']})
        self.assertEqual(result['requirements'][0]['status'],'supported')
        self.assertEqual(result['requirements'][0]['parts'][0]['source_id'],'p')

    def test_partial_evidence_remains_partial(self):
        item,notices,corpus=fixture()
        result=validate_requirements([item],notices,corpus,'u',args(),lambda s,p,f:verdict(s,p,f,status='partial'))
        self.assertEqual(result['requirements'][0]['status'],'partial')
        self.assertFalse(result['ready_for_draft'])

    def test_required_parts_must_be_grounded_in_notice(self):
        item,notices,corpus=fixture()
        def invalid(stage,payload,schema):return dict(answer_kind='company_fact',valid=True,question='Invented question',reason='fixture',required_parts=['not in notice'])
        result=validate_requirements([item],notices,corpus,'u',args(),invalid)
        self.assertEqual(result['requirements'][0]['status'],'validation_incomplete')


    def test_one_call_slices_resume_without_repeating_completed_model_calls(self):
        item,notices,corpus=fixture();seen=[]
        def generate(stage,payload,schema):
            seen.append(stage);return verdict(stage,payload,schema)
        with tempfile.TemporaryDirectory() as directory:
            settings=args(1);settings.output=Path(directory)
            first=validate_requirements([item],notices,corpus,'u',settings,generate)
            self.assertTrue(first['continuation_pending'])
            self.assertFalse(first['requirements'][0]['scan_complete'])
            second=validate_requirements([item],notices,corpus,'u',settings,generate)
            self.assertTrue(second['continuation_pending'])
            third=validate_requirements([item],notices,corpus,'u',settings,generate)
            self.assertTrue(third['ready_for_draft']);self.assertFalse(third['continuation_pending'])
            self.assertEqual(seen,['requirement_check','coverage_check','evidence_check'])

    def test_exact_but_irrelevant_quote_is_rejected_by_separate_evidence_check(self):
        item,notices,corpus=fixture()
        corpus[0]['content']=corpus[0]['embedding_text']='Financial statements must be obtained.'
        def generate(stage,payload,schema):
            if stage=='evidence_check':return dict(answers_question=False,all_parts_supported=False,
                context_preserved=True,reason='Does not give the establishment date')
            return verdict(stage,payload,schema,quote=corpus[0]['content'])
        result=validate_requirements([item],notices,corpus,'u',args(),generate)
        record=result['requirements'][0]
        self.assertEqual(record['status'],'not_found_in_uploaded_sources')
        self.assertTrue(record['scan_complete']);self.assertEqual(record['parts'][0]['quote'],'')

    def test_plan_cannot_pass_when_independent_check_detects_lost_context(self):
        item,notices,corpus=fixture()
        def generate(stage,payload,schema):
            if stage=='evidence_check':return dict(answers_question=True,all_parts_supported=True,
                context_preserved=False,reason='Future goal is not an achieved result')
            return verdict(stage,payload,schema)
        record=validate_requirements([item],notices,corpus,'u',args(),generate)['requirements'][0]
        self.assertNotEqual(record['status'],'supported')

    def test_long_source_is_split_and_absence_waits_for_all_fragments(self):
        from app.services.company_information.builder import request_size
        item,notices,corpus=fixture()
        original=('col1 | col2 | col3\nNothing answering this question.\n'*200)
        corpus[0]['content']=corpus[0]['embedding_text']=original
        pieces=[]
        def generate(stage,payload,schema):
            self.assertLessEqual(request_size(stage,payload,schema),8192)
            if stage=='coverage_check':pieces.extend(r['text'] for r in payload['company_sources'])
            return verdict(stage,payload,schema,status='not_found')
        with tempfile.TemporaryDirectory() as directory:
            settings=args(2);settings.output=Path(directory)
            for _ in range(50):
                result=validate_requirements([item],notices,corpus,'u',settings,generate)
                if not result['continuation_pending']:break
            else:self.fail('Long source did not finish')
        self.assertGreater(len(pieces),1);self.assertEqual(''.join(pieces),original)
        self.assertEqual(result['requirements'][0]['status'],'not_found_in_uploaded_sources')
        self.assertEqual(result['requirements'][0]['scanned_source_ids'],['p'])

    def test_snapshot_change_invalidates_completed_validation_cache(self):
        item,notices,corpus=fixture();calls=[]
        def generate(stage,payload,schema):calls.append(stage);return verdict(stage,payload,schema)
        with tempfile.TemporaryDirectory() as directory:
            settings=args();settings.output=Path(directory)
            validate_requirements([item],notices,corpus,'u',settings,generate)
            calls.clear();corpus[0]['content']='No establishment information.'
            validate_requirements([item],notices,corpus,'u',settings,generate)
        self.assertIn('requirement_check',calls)

    def test_invalid_question_is_excluded_without_company_search(self):
        item,notices,corpus=fixture();calls=[]
        def generate(stage,payload,schema):
            calls.append(stage)
            return dict(answer_kind='heading',valid=False,question='',reason='Writing instruction',required_parts=[])
        result=validate_requirements([item],notices,corpus,'u',args(),generate)
        self.assertEqual(calls,['requirement_check'])
        self.assertEqual(result['requirements'][0]['status'],'not_applicable')
        self.assertFalse(result['ready_for_draft'])

    def test_timeout_is_pending_and_does_not_claim_missing_information(self):
        item,notices,corpus=fixture()
        def generate(*args):raise TimeoutError('slow model')
        result=validate_requirements([item],notices,corpus,'u',args(),generate)
        self.assertTrue(result['continuation_pending'])
        self.assertEqual(result['requirements'][0]['status'],'validation_incomplete')

    def test_validation_restores_deadline_and_timeout_for_later_pipeline_stages(self):
        item,notices,corpus=fixture();settings=args();settings.request_timeout_seconds=45
        validate_requirements([item],notices,corpus,'u',settings,verdict)
        self.assertEqual(settings.request_timeout_seconds,45)
        self.assertIsNone(settings.validation_deadline)


    def test_quote_option_from_another_source_cannot_be_adopted(self):
        item,notices,corpus=fixture()
        corpus.append({**corpus[0],'paragraph_id':'other','content':'Another statement.','embedding_text':'Another statement.'})
        def generate(stage,payload,schema):
            result=verdict(stage,payload,schema)
            if stage=='coverage_check':
                result['answers'][0]['quote']=next(q['id'] for q in payload['quote_options'] if q['source_id']=='other')
            return result
        record=validate_requirements([item],notices,corpus,'u',args(),generate)['requirements'][0]
        self.assertEqual(record['status'],'validation_incomplete')
        self.assertFalse(record['scan_complete'])
        self.assertIn('does not belong',record['reason'])


    def test_documented_plan_is_valid_without_being_treated_as_past_performance(self):
        item,notices,corpus=fixture()
        item.update(category='applicant_requirement',requirement_quote='Describe the proposed implementation schedule.')
        notices[0]['text']=item['requirement_quote']
        original='The company plans a pilot next year; no pilot has been completed.'
        corpus[0]['content']=corpus[0]['embedding_text']=original
        def generate(stage,payload,schema):
            if stage=='requirement_check':return dict(answer_kind='applicant_response',valid=True,
                question='What implementation schedule does the applicant propose?',reason='Required plan',required_parts=['P1'])
            return verdict(stage,payload,schema,quote=original)
        record=validate_requirements([item],notices,corpus,'u',args(),generate)['requirements'][0]
        self.assertEqual(record['status'],'supported')
        self.assertEqual(record['parts'][0]['quote'],original)

    def test_program_context_guides_screening_but_does_not_replace_company_evidence(self):
        item,notices,corpus=fixture()
        context={'notice_id':'context','text':'The program funds a future market entry plan.'}
        item['program_context']=context
        notices.append(dict(id='context',text=context['text']))
        def generate(stage,payload,schema):
            if stage=='requirement_check':self.assertEqual(payload['requirement']['program_context'],context)
            if stage=='coverage_check':
                self.assertTrue(all(r['id']!='context' for r in payload['company_sources']))
                return verdict(stage,payload,schema,status='not_found')
            return verdict(stage,payload,schema)
        record=validate_requirements([item],notices,corpus,'u',args(),generate)['requirements'][0]
        self.assertEqual(record['status'],'not_found_in_uploaded_sources')
        self.assertEqual(record['parts'][0]['quote'],'')

    def test_fabricated_program_context_is_rejected_before_model_call(self):
        item,notices,corpus=fixture()
        item['program_context']={'notice_id':'n','text':'Invented program purpose'}
        record=validate_requirements([item],notices,corpus,'u',args(),lambda *a:self.fail('No model call'))['requirements'][0]
        self.assertEqual(record['status'],'validation_incomplete')
        self.assertIn('Program context',record['reason'])


    def test_resume_skips_processed_source_fragments_even_if_response_cache_is_evicted(self):
        item,notices,corpus=fixture()
        corpus[0]['content']=corpus[0]['embedding_text']=''.join(f'Row {i} | no establishment answer here.\n' for i in range(600))
        observed=[];stages=[]
        def generate(stage,payload,schema):
            stages.append(stage)
            if stage=='coverage_check':observed.extend(r['source_start'] for r in payload['company_sources'])
            return verdict(stage,payload,schema,status='not_found')
        with tempfile.TemporaryDirectory() as directory:
            settings=args(2);settings.output=Path(directory)
            first=validate_requirements([item],notices,corpus,'u',settings,generate)
            self.assertTrue(first['continuation_pending'])
            self.assertEqual(first['verification_progress']['processed_batches'],1)
            first_start=observed[0]
            for f in (settings.output/'validation-checkpoints').glob('*.json'):f.unlink()
            for _ in range(50):
                result=validate_requirements([item],notices,corpus,'u',settings,generate)
                if not result['continuation_pending']:break
            else:self.fail('Finite input never finished')
        self.assertEqual(stages.count('requirement_check'),1)
        self.assertEqual(observed.count(first_start),1)
        self.assertEqual(observed,sorted(set(observed)))
        self.assertEqual(result['requirements'][0]['status'],'not_found_in_uploaded_sources')

    def test_progress_counts_finished_requirements_instead_of_loop_position(self):
        item,notices,corpus=fixture();second={**item,'title':'Second','query':'Second question'}
        with tempfile.TemporaryDirectory() as directory:
            settings=args(1);settings.output=Path(directory);events=[]
            result=validate_requirements([item,second],notices,corpus,'u',settings,verdict,
                progress=lambda stage,done,total:events.append((done,total)))
            self.assertTrue(result['continuation_pending'])
            self.assertEqual(events[-1],(0,2))
            self.assertEqual(result['verification_progress']['completed_requirements'],0)
            for _ in range(6):
                result=validate_requirements([item,second],notices,corpus,'u',settings,verdict)
                if not result['continuation_pending']:break
            self.assertEqual(result['verification_progress']['completed_requirements'],2)
            self.assertTrue(result['ready_for_draft'])


if __name__=='__main__':unittest.main()
