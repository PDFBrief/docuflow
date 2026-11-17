import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from app.services.company_information.budget import WorkBudget, BudgetLimit
from app.services.company_information.builder import run_chain
from test_company_outline_chain import fixture


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.time=[0.]
        self.args=NS(output=Path(self.temp.name),work_max_calls=30,work_seconds=300.,request_timeout_seconds=45,generation_attempts=2)
    def test_calls_are_limited_by_time_only_and_cached_calls_are_free(self):
        budget=WorkBudget(self.args,lambda:self.time[0])
        schema={'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok']}
        calls=[]
        def generate(*args):calls.append(args);return {'ok':True}
        for i in range(60):budget.request(generate,'coverage_check',{'item':i},schema)
        self.assertEqual(len(calls),60)                       # no per-phase call quota
        budget.data['call_seconds']=[10.]                     # measured calls take ~10s
        self.time[0]=600-15-1.                                # 1s left before the storage reserve
        with self.assertRaises(BudgetLimit):budget.request(generate,'coverage_check',{'item':99},schema)
        budget.request(generate,'coverage_check',{'item':0},schema)   # cached: free after the deadline
        self.assertEqual(len(calls),60)
    def test_verification_time_is_what_extraction_left_with_a_floor(self):
        self.assertEqual(WorkBudget(self.args,lambda:0.,spent_before=200.).data['limits']['seconds'],400.)
        other=NS(**{**vars(self.args),'output':Path(self.temp.name)/'other'});other.output.mkdir()
        self.assertEqual(WorkBudget(other,lambda:0.,spent_before=590.).data['limits']['seconds'],120.)
    def test_call_is_not_started_when_it_would_not_finish(self):
        budget=WorkBudget(self.args,lambda:self.time[0]);budget.data['call_seconds']=[30.]
        schema={'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok']}
        self.time[0]=600-15-20.                               # 20s left, calls take 30s
        with self.assertRaises(BudgetLimit):budget.request(lambda *a:self.fail('Must not dispatch'),'coverage_check',{},schema)
    def test_earlier_run_answers_are_reused_without_a_call(self):
        earlier=Path(self.temp.name)/'earlier';earlier.mkdir()
        schema={'type':'object','properties':{'ok':{'type':'boolean'}},'required':['ok']}
        first=NS(**{**vars(self.args),'output':earlier})
        WorkBudget(first,lambda:0.).request(lambda *a:{'ok':True},'coverage_check',{'item':1},schema)
        current=NS(**{**vars(self.args),'output':Path(self.temp.name)/'current','previous_outputs':[earlier]});current.output.mkdir()
        budget=WorkBudget(current,lambda:0.);budget.base=600.   # no time left: only cached answers can return
        self.assertEqual(budget.request(lambda *a:self.fail('Must not dispatch'),'coverage_check',{'item':1},schema),{'ok':True})
        with self.assertRaises(BudgetLimit):budget.request(lambda *a:{'ok':True},'coverage_check',{'item':2},schema)
    def test_time_survives_restart(self):
        budget=WorkBudget(self.args,lambda:self.time[0]);self.time[0]=120.
        self.assertEqual(budget.remaining('coverage')[1],600-15-120.)
        budget.save();self.time[0]=1000.
        restored=WorkBudget(self.args,lambda:self.time[0])
        self.assertEqual(restored.remaining('coverage')[1],600-15-120.)
    def test_embedding_timeout_is_scoped_and_restored(self):
        from unittest.mock import patch
        from app.services.summary_embedding import embedding_timeout, _request_timeout
        import os
        with patch.dict(os.environ, {'LLM_TIMEOUT_SECONDS':'180'}):
            self.assertEqual(_request_timeout(),180.)
            with embedding_timeout(12.):
                self.assertEqual(_request_timeout(),12.)
            self.assertEqual(_request_timeout(),180.)

    def test_interrupted_call_charges_reserved_time_without_charging_downtime(self):
        budget=WorkBudget(self.args,lambda:self.time[0]);budget.data['inflight_timeout']=45;budget.save()
        restored=WorkBudget(self.args,lambda:self.time[0])
        self.assertEqual(restored.elapsed(),45.)


class BoundedPipelineTests(unittest.TestCase):
    def run_case(self, mode, screening_budget=False):
        reports,corpus=fixture(); calls=[]
        notices=[dict(id='n1',version_id='nv',text='Describe the proposed company activity.')]
        def generate(stage,payload,schema):
            calls.append(stage)
            if stage=='outline':return {'sections':[dict(category='applicant_requirement',title='Activity',query='Activity',notice_ids=['n1'],requirement_quote=payload['quote_options'][0]['id'])]}
            if stage=='requirement_check':return dict(answer_kind='applicant_response',valid=True,question='What activity does the company propose?',required_parts=['P1'],reason='Explicit demand')
            if stage=='rerank':return {'judgments':[dict(source_id=r['id'],relevance='direct',reason='Candidate') for r in payload['company_sources']]}
            if stage=='coverage_check':
                if mode=='wrong_source':
                    # Valid quote ID of the first source, but the model cites another source.
                    return {'answers':[dict(part=payload['required_parts'][0],status='supported',source_id=payload['company_sources'][-1]['id'],quote=payload['quote_options'][0]['id'],reason='Mis-cited source')]}
                if mode=='bad_quote':
                    return {'answers':[dict(part=payload['required_parts'][0],status='supported',source_id=payload['company_sources'][0]['id'],quote='Q999',reason='Unknown quote')]}
                if mode=='model_error':raise ValueError('fixture malformed model answer')
                if mode=='timeout':
                    import httpx
                    raise httpx.ReadTimeout('fixture model server timeout')
                status='not_found' if mode=='none' else 'partial' if mode=='partial' else 'supported'
                return {'answers':[dict(part=payload['required_parts'][0],status=status,source_id='' if status=='not_found' else payload['company_sources'][0]['id'],quote='' if status=='not_found' else payload['quote_options'][0]['id'],reason='Fixture decision')]}
            if stage=='evidence_check':return dict(answers_question=True,all_parts_supported=mode!='partial',context_preserved=True,reason='Exact quote and preserved context')
            self.fail(stage)
        with tempfile.TemporaryDirectory() as folder:
            args=NS(output=Path(folder),bounded_validation=True,top_k=3,generation_context=20000,chain_max_sections=8,validation_max_calls=12,validation_seconds=180,generation_attempts=2)
            if screening_budget:
                from unittest.mock import patch
                from app.services.company_information.screening import screen_requirements as original
                def with_unchecked(*values, **kwargs):
                    response=original(*values, **kwargs)
                    response['requirements'].append(dict(requirement={**response['requirements'][0]['requirement'],'title':'Not inspected'},
                        status='budget_exhausted',reason='screening budget exhausted',blocked_stage='screening',
                        budget_stop={'phase':'screening','kind':'stage_calls','reason':'screening budget exhausted'}))
                    return response
                with patch('app.services.company_information.screening.screen_requirements',side_effect=with_unchecked):
                    result=run_chain(reports,corpus,args,generate=generate,embed=lambda q:dict(model='fixture',dimensions=2,embedding=[0.,1.]),notice_corpus=notices)
            else:
                result=run_chain(reports,corpus,args,generate=generate,embed=lambda q:dict(model='fixture',dimensions=2,embedding=[0.,1.]),notice_corpus=notices)
            first_calls=list(calls)
            run_chain(reports,corpus,args,generate=generate,embed=lambda q:dict(model='fixture',dimensions=2,embedding=[0.,1.]),notice_corpus=notices)
            self.assertEqual(calls,first_calls,'Restart should reuse extraction and inference results')
            budget=json.loads((Path(folder)/'work-budget.json').read_text(encoding='utf-8'))
        self.assertNotIn('outline',budget['calls'])
        self.assertLessEqual(sum(budget['calls'].values()),30)
        self.assertFalse(result['selection_validation']['continuation_pending'])
        return result,calls
    def test_sufficient_evidence_finishes_verified(self):
        result,_=self.run_case('full');self.assertTrue(result['units'])
        self.assertTrue(result['selection_validation']['ready_for_draft'])
        self.assertTrue(all(unit['owner_id']=='owner' for unit in result['units']))
    def test_partial_evidence_is_preserved_and_reported(self):
        result,_=self.run_case('partial');self.assertTrue(result['units'])
        self.assertEqual(result['selection_validation']['outcome'],'partial')
        self.assertFalse(result['selection_validation']['ready_for_draft'])
    def test_miscited_source_is_corrected_and_still_independently_checked(self):
        result,calls=self.run_case('wrong_source')
        self.assertNotIn('generation_failure',result)
        self.assertIn('evidence_check',calls)
        self.assertEqual(result['selection_validation']['requirements'][0]['status'],'supported')
        self.assertTrue(result['units'])
    def test_unknown_quote_fails_only_its_requirement(self):
        # The schema enum rejects an unknown quote ID before the decision loop.
        result,_=self.run_case('bad_quote')
        self.assertNotIn('generation_failure',result)
        self.assertEqual(result['selection_validation']['requirements'][0]['status'],'validation_error')
    def test_malformed_model_answer_fails_only_its_requirement(self):
        result,_=self.run_case('model_error')
        self.assertNotIn('generation_failure',result)
        self.assertEqual(result['selection_validation']['requirements'][0]['status'],'validation_error')
    def test_model_server_failure_still_fails_the_run(self):
        result,_=self.run_case('timeout')
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['generation_failure']['stage'],'validation')
    def test_no_evidence_finishes_without_endless_requeue(self):
        result,calls=self.run_case('none');self.assertFalse(result['units'])
        self.assertEqual(result['selection_validation']['outcome'],'needs_input')
        self.assertEqual(result['selection_validation']['requirements'][0]['status'],'missing_evidence')

    def test_extraction_never_sends_an_empty_quote_enum(self):
        from app.services.company_information.builder import extract_requirements
        sent=[]
        def generate(stage,payload,schema):
            enum=schema['properties']['sections']['items']['properties']['requirement_quote']['enum']
            self.assertTrue(enum,'Ollama rejects an empty enum with HTTP 400')
            sent.extend(row['id'] for row in payload['announcement_sources'])
            return {'sections':[dict(category='applicant_requirement',title='Activity',query='Activity',notice_ids=['n2'],requirement_quote=payload['quote_options'][0]['id'])]}
        args=NS(generation_context=20000,chain_max_sections=8)
        notices=[dict(id='n1',text='2026. 11. 16 / 3'),dict(id='n2',text='Describe the company activity.')]
        reviews=[]
        requirements=extract_requirements(notices,args,generate,reviews)
        self.assertEqual(sent,['n2'])
        self.assertEqual(len(requirements),1)
        with self.assertRaises(ValueError):
            extract_requirements([dict(id='n1',text='12 - 345')],args,lambda *a:self.fail('No outline call without quotable text'),[])

    def test_extraction_reads_every_notice_even_when_more_than_eight_calls(self):
        reports,corpus=fixture();seen=set();extraction_calls=[]
        notices=[dict(id='n'+str(i),version_id='nv',text=('Requirement '+str(i)+' detailed company activity. ')*90) for i in range(10)]
        def generate(stage,payload,schema):
            if stage=='outline':
                extraction_calls.append(stage)
                seen.update(row['id'] for row in payload['announcement_sources'])
                q=payload['quote_options'][0]
                return {'sections':[dict(category='applicant_requirement',title=q['source_id'],query='Company activity',notice_ids=[q['source_id']],requirement_quote=q['id'])]}
            if stage=='requirement_check_batch':
                return {'judgments':[dict(id=r['id'],verdict=dict(answer_kind='notice_rule',valid=False,question='',required_parts=[],reason='Context only')) for r in payload['items']]}
            if stage=='requirement_check':return dict(answer_kind='notice_rule',valid=False,question='',required_parts=[],reason='Context only')
            self.fail(stage)
        with tempfile.TemporaryDirectory() as folder:
            args=NS(output=Path(folder),bounded_validation=True,top_k=3,generation_context=8192,chain_max_sections=4,validation_max_calls=12,validation_seconds=180,generation_attempts=2)
            result=run_chain(reports,corpus,args,generate=generate,embed=lambda q:dict(model='fixture',dimensions=2,embedding=[0.,1.]),notice_corpus=notices)
        self.assertEqual(seen,{row['id'] for row in notices})
        self.assertGreater(len(extraction_calls),8)
        self.assertFalse(result['selection_validation']['continuation_pending'])

    def test_candidate_inspection_never_falls_back_to_entire_corpus(self):
        reports,base=fixture()
        corpus=[{**base[0], 'paragraph_id':f'p{i:02}', 'content':f'Company data {i}', 'embedding_text':f'Company data {i}'} for i in range(25)]
        inspected=set()
        def generate(stage,payload,schema):
            if stage=='outline':return {'sections':[dict(category='applicant_requirement',title='Activity',query='Activity',notice_ids=['n1'],requirement_quote=payload['quote_options'][0]['id'])]}
            if stage=='requirement_check':return dict(answer_kind='applicant_response',valid=True,question='Activity?',required_parts=['P1'],reason='Demand')
            if stage=='rerank':return {'judgments':[dict(source_id=r['id'],relevance='partial',reason='Candidate') for r in payload['company_sources']]}
            if stage=='coverage_check':
                inspected.update(row['id'] for row in payload['company_sources'])
                return {'answers':[dict(part=payload['required_parts'][0],status='not_found',source_id='',quote='',reason='No evidence')]}
            self.fail(stage)
        with tempfile.TemporaryDirectory() as folder:
            args=NS(output=Path(folder),bounded_validation=True,top_k=3,generation_context=20000,chain_max_sections=4,validation_max_calls=12,validation_seconds=180,generation_attempts=2)
            result=run_chain(reports,corpus,args,generate=generate,embed=lambda q:dict(model='fixture',dimensions=2,embedding=[1.,0.]),notice_corpus=[dict(id='n1',version_id='nv',text='Describe the activity.')])
        self.assertEqual(len(inspected),9)
        self.assertEqual(result['selection_validation']['requirements'][0]['additional_searches'],1)
        self.assertNotIn('p24',inspected)

    def test_screening_budget_metadata_survives_assembly_and_good_evidence_still_publishes(self):
        from unittest.mock import patch
        from app.services.company_information.screening import screen_requirements as original
        reports,corpus=fixture()
        notices=[dict(id='n1',version_id='nv',text='Describe the proposed company activity.\nExplain the export plan.')]
        verdict=dict(answer_kind='applicant_response',valid=True,question='What activity does the company propose?',required_parts=['P1'],reason='Explicit demand')
        def generate(stage,payload,schema):
            if stage=='outline':
                q=payload['quote_options']
                return {'sections':[dict(category='applicant_requirement',title='Activity',query='Activity',notice_ids=['n1'],requirement_quote=q[0]['id']),
                                    dict(category='applicant_requirement',title='Not inspected',query='Plan',notice_ids=['n1'],requirement_quote=q[1]['id'])]}
            if stage=='requirement_check':return verdict
            if stage=='requirement_check_batch':return {'judgments':[dict(id=i['id'],verdict=verdict) for i in payload['items']]}
            if stage=='coverage_check':
                return {'answers':[dict(part=payload['required_parts'][0],status='supported',source_id=payload['company_sources'][0]['id'],quote=payload['quote_options'][0]['id'],reason='Fixture decision')]}
            if stage=='evidence_check':return dict(answers_question=True,all_parts_supported=True,context_preserved=True,reason='Exact quote')
            self.fail(stage)
        def with_budget_stop(requirements,*values,**kwargs):
            response=original(requirements,*values,**kwargs)
            for item in response['requirements']:
                if item['requirement']['title']=='Not inspected':
                    item.update(status='budget_exhausted',reason='screening budget exhausted',blocked_stage='screening',
                                budget_stop={'phase':'screening','kind':'stage_calls','reason':'screening budget exhausted'})
            return response
        with tempfile.TemporaryDirectory() as folder:
            args=NS(output=Path(folder),bounded_validation=True,top_k=3,generation_context=20000,chain_max_sections=8,validation_max_calls=12,validation_seconds=180,generation_attempts=2)
            with patch('app.services.company_information.screening.screen_requirements',side_effect=with_budget_stop):
                result=run_chain(reports,corpus,args,generate=generate,embed=lambda q:dict(model='fixture',dimensions=2,embedding=[0.,1.]),notice_corpus=notices)
        self.assertTrue(result['units'])
        assessment=result['selection_validation']
        self.assertFalse(assessment['continuation_pending'])
        self.assertFalse(assessment['ready_for_draft'])
        stopped=next(r for r in assessment['requirements'] if r['requirement']['title']=='Not inspected')
        self.assertEqual(stopped['status'],'budget_exhausted')
        self.assertEqual(stopped['budget_stop']['phase'],'screening')
        self.assertEqual(stopped['blocked_stage'],'screening')
