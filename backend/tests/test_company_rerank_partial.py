import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
import httpx
from app.services.company_information.budget import WorkBudget
from app.services.company_information.reranking import rerank
from app.services.company_information.builder import run_chain
from test_company_outline_chain import fixture


class RerankTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory();self.addCleanup(self.folder.cleanup)
        self.args=NS(output=Path(self.folder.name),generation_context=20000,generation_attempts=2)
        self.budget=WorkBudget(self.args)
        self.rows=[dict(paragraph_id='p0',name='one',embedding_text='first text',rrf_score=1.),dict(paragraph_id='p1',name='two',embedding_text='second text',rrf_score=.5)]
        self.req=dict(title='Requirement',query='Requirement')
    def response(self,payload):
        return {'judgments':[dict(source_id=row['id'],relevance='direct' if row['id']=='p1' else 'partial',reason='Candidate relatedness') for row in payload['company_sources']]}
    def test_short_time_skips_without_dispatch(self):
        budget=NS(remaining=lambda phase:(4,2.8),log_fields=lambda phase:{})
        rows,status=rerank(self.rows,self.req,self.args,budget,lambda *args:self.fail('Must not dispatch'))
        self.assertEqual(rows,self.rows);self.assertEqual(status['status'],'skipped')
    def test_timeout_retries_once_and_applies_order_and_checkpoint(self):
        calls=[];state={}
        def generate(stage,payload,schema):
            calls.append(payload)
            if len(calls)==1:raise httpx.ReadTimeout('fixture timeout')
            return self.response(payload)
        rows,status=rerank(self.rows,self.req,self.args,self.budget,generate,state=state)
        self.assertEqual([row['paragraph_id'] for row in rows],['p1','p0'])
        self.assertEqual(status['status'],'completed');self.assertEqual(status['attempts'],2)
        self.assertIn('rerank_retry',calls[1])
        restored,_=rerank(self.rows,self.req,self.args,self.budget,generate,state=state)
        self.assertEqual([r['paragraph_id'] for r in restored],['p1','p0']);self.assertEqual(len(calls),2)
    def test_duplicate_ids_never_mark_rerank_complete(self):
        calls=[];state={}
        def generate(stage,payload,schema):
            calls.append(payload)
            return {'judgments':[dict(source_id='p0',relevance='direct',reason='wrong')]*2}
        rows,status=rerank(self.rows,self.req,self.args,self.budget,generate,state=state)
        self.assertEqual(status['status'],'failed');self.assertEqual(rows,self.rows);self.assertEqual(len(calls),2)
        rerank(self.rows,self.req,self.args,self.budget,generate,state=state)
        self.assertEqual(len(calls),2)
    def test_rerank_time_survives_screening_time_exhaustion(self):
        clock=[0.];budget=WorkBudget(self.args,lambda:clock[0]);clock[0]=45.
        self.assertEqual(budget.remaining('screening')[1],0.)
        self.assertGreaterEqual(budget.remaining('rerank')[1],60.)
        self.assertEqual(budget.remaining('repair')[1],15.)


class PartialOutputTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory();self.addCleanup(self.folder.cleanup)
        self.args=NS(output=Path(self.folder.name),bounded_validation=True,top_k=3,generation_context=20000,chain_max_sections=8,validation_max_calls=12,validation_seconds=180,generation_attempts=2,preview_md=False)
        self.reports,self.corpus=fixture()
        self.notices=[dict(id='n1',version_id='nv',text='Describe company activity.')]
    def run_pipeline(self,generate):
        return run_chain(self.reports,self.corpus,self.args,generate=generate,embed=lambda q:dict(model='fixture',dimensions=2,embedding=[0.,1.]),notice_corpus=self.notices)
    def test_extraction_failure_preserves_retrieved_sources_with_warning(self):
        def generate(*args):raise RuntimeError('fixture extraction failure')
        result=self.run_pipeline(generate)
        self.assertEqual(result['status'],'failed');self.assertFalse(result['ready_for_search']);self.assertTrue(result['units'])
        self.assertTrue(all(unit['owner_id']=='owner' for unit in result['units']))
        self.assertTrue(all(link['verification_status']=='pending' for unit in result['units'] for link in unit['requirement_links']))
        self.assertIn('오류로 인해 완성되지 않은 문서',result['warning'])
        self.assertIn('오류로 인해 완성되지 않은 문서',(self.args.output/'company_information.md').read_text(encoding='utf-8'))
    def test_rerank_timeout_preserves_verified_and_unverified_content_and_failed_status(self):
        attempts=[]
        def generate(stage,payload,schema):
            if stage=='outline':return {'sections':[dict(category='applicant_requirement',title='Activity',query='Activity',notice_ids=['n1'],requirement_quote=payload['quote_options'][0]['id'])]}
            if stage=='requirement_check':return dict(answer_kind='applicant_response',valid=True,question='What is the activity?',required_parts=['P1'],reason='Demand')
            if stage=='rerank':attempts.append(stage);raise httpx.ReadTimeout('fixture')
            if stage=='coverage_check':return {'answers':[dict(part=payload['required_parts'][0],status='supported',source_id=payload['company_sources'][0]['id'],quote=payload['quote_options'][0]['id'],reason='Exact source')]}
            if stage=='evidence_check':return dict(answers_question=True,all_parts_supported=True,context_preserved=True,reason='Verified')
            self.fail(stage)
        result=self.run_pipeline(generate)
        self.assertEqual(attempts,['rerank','rerank']);self.assertEqual(result['status'],'failed')
        self.assertTrue(result['incomplete']);self.assertFalse(result['ready_for_draft'])
        statuses={link['verification_status'] for unit in result['units'] for link in unit['requirement_links']}
        self.assertEqual(statuses,{'verified','pending'})
        self.assertEqual(result['generation_failure']['stage'],'rerank')

    def test_budget_stop_with_zero_verified_units_preserves_pending_candidates(self):
        from unittest.mock import patch
        from app.services.company_information.budget import BudgetLimit, WorkBudget
        original=WorkBudget.request
        def request(budget,generate,stage,payload,schema):
            if stage=='coverage_check':
                budget.data['calls']={'screening':8,'rerank':6,'coverage':16}
                raise BudgetLimit('coverage limit',phase='coverage',kind='total_calls')
            return original(budget,generate,stage,payload,schema)
        def generate(stage,payload,schema):
            if stage=='outline':return {'sections':[dict(category='applicant_requirement',title='Activity',query='Activity',notice_ids=['n1'],requirement_quote=payload['quote_options'][0]['id'])]}
            if stage=='requirement_check':return dict(answer_kind='applicant_response',valid=True,question='Activity?',required_parts=['P1'],reason='Demand')
            if stage=='rerank':return {'judgments':[dict(source_id=r['id'],relevance='direct',reason='Candidate') for r in payload['company_sources']]}
            self.fail(stage)
        with patch.object(WorkBudget,'request',request):result=self.run_pipeline(generate)
        self.assertTrue(result['units'])
        self.assertTrue(all(link['verification_status']=='pending' for unit in result['units'] for link in unit['requirement_links']))
        self.assertNotIn('generation_failure',result)
        self.assertFalse(result['ready_for_search'])
        self.assertEqual(result['selection_validation']['outcome'],'budget_exhausted')
        self.assertIn('검증 예산 한도',result['warning'])
