import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from app.services.company_information.screening import screen_requirements


def verdict(**overrides):
    return dict(answer_kind='applicant_response', valid=True, question='What information does the applicant provide?',
                required_parts=['P1'], reason='Explicit requirement', **overrides) if not overrides else {**verdict(), **overrides}


class ScreeningTests(unittest.TestCase):
    def run_screen(self, requirements, notices, generate, **kwargs):
        return screen_requirements(requirements, notices, 'owner', self.args, generate, **kwargs)

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.args=NS(output=Path(self.temp.name),generation_context=20000,validation_max_calls=12,
                     validation_seconds=30,request_timeout_seconds=5)
        self.notices=[dict(id='n',version_id='v',text='Parent question: describe the intended activity.\nChoice or answer\nFollowing instruction')]
        self.req=dict(title='Activity',query='Activity',requirement_quote='Choice or answer',notice_ids=['n'],category='applicant_requirement')

    def test_context_and_single_repair_are_recorded(self):
        seen=[]
        def generate(stage,payload,schema):
            seen.append(payload)
            self.assertIn('Parent question',payload['notice_context'][0]['text'])
            return verdict(required_parts=[]) if len(seen)==1 else verdict(valid=False,answer_kind='notice_rule',required_parts=[])
        result=self.run_screen([self.req],self.notices,generate)
        self.assertEqual(result['model_calls'],2)
        self.assertEqual(result['requirements'][0]['status'],'not_applicable')
        self.assertIn('previous_answer',seen[1])
        data=json.loads(next((self.args.output/'screening').glob('*.json')).read_text(encoding='utf-8'))
        self.assertEqual(len(data['requests']),2)
        self.assertTrue(all('input' in r and 'answer' in r and 'system' in r for r in data['requests'].values()))

    def test_cleaned_criteria_are_used_while_the_quote_stays_exact(self):
        quote='부채비율이 500% 미만인\n기업\n(8) | 점'
        notices=[dict(id='n',version_id='v',text='자격\n'+quote)]
        req={**self.req,'requirement_quote':quote,'criteria':['부채비율이 500% 미만인 기업']}
        seen=[]
        def generate(stage,payload,schema):
            seen.append(payload);return verdict()
        result=self.run_screen([req],notices,generate)
        self.assertEqual(seen[0]['criteria'],[{'id':'P1','text':'부채비율이 500% 미만인 기업'}])
        self.assertEqual(seen[0]['requirement']['source_quote'],quote)
        self.assertEqual(result['requirements'][0]['required_parts'],['부채비율이 500% 미만인 기업'])

    def test_bad_item_does_not_discard_good_batch_item(self):
        other={**self.req,'title':'Other','requirement_quote':'Following instruction'}
        calls=[]
        def generate(stage,payload,schema):
            calls.append(stage)
            if stage=='requirement_check_batch':
                return {'judgments':[{'id':r['id'],'verdict':verdict(required_parts=[] if r['id']=='0' else ['P1'])} for r in payload['items']]}
            return verdict(required_parts=[])
        result=self.run_screen([self.req,other],self.notices,generate)
        self.assertEqual([r['status'] for r in result['requirements']],['screening_unresolved','screened'])
        self.assertEqual(calls,['requirement_check_batch','requirement_check'])

    def test_batch_reduces_calls_and_never_mixes_ids(self):
        requirements=[{**self.req,'title':str(i)} for i in range(4)]
        def generate(stage,payload,schema):
            self.assertEqual(stage,'requirement_check_batch')
            return {'judgments':[{'id':r['id'],'verdict':verdict()} for r in payload['items']]}
        result=self.run_screen(requirements,self.notices,generate)
        self.assertEqual(result['model_calls'],1)
        self.assertTrue(all(r['status']=='screened' for r in result['requirements']))

    def test_resume_does_not_repeat_initial_failed_attempt(self):
        self.args.validation_max_calls=1
        seen=[]
        def generate(stage,payload,schema):
            seen.append(payload)
            return verdict(required_parts=[]) if 'previous_answer' not in payload else verdict()
        first=self.run_screen([self.req],self.notices,generate)
        self.assertTrue(first['continuation_pending'])
        second=self.run_screen([self.req],self.notices,generate)
        self.assertFalse(second['continuation_pending'])
        self.assertEqual(second['requirements'][0]['status'],'screened')
        self.assertEqual(len(seen),2)
        third=self.run_screen([self.req],self.notices,generate)
        self.assertEqual(third['model_calls'],0)

    def test_ambiguous_is_unresolved_not_confirmed_exclusion(self):
        result=self.run_screen([self.req],self.notices,lambda *a: verdict(valid=False,answer_kind='ambiguous',required_parts=[]))
        self.assertEqual(result['requirements'][0]['status'],'screening_unresolved')
        self.assertEqual(result['model_calls'],2)

    def test_invalid_batch_id_cannot_assign_another_items_verdict(self):
        other={**self.req,'title':'Other','requirement_quote':'Following instruction'}
        def generate(stage,payload,schema):
            if stage=='requirement_check_batch':return {'judgments':[{'id':'0','verdict':verdict()},{'id':'0','verdict':verdict()}]}
            return verdict()
        result=self.run_screen([self.req,other],self.notices,generate)
        self.assertTrue(all(r.get('rechecked') for r in result['requirements']))

    def test_invalid_quote_does_not_call_model(self):
        def generate(*args): self.fail('Invalid source must not reach the model')
        result=self.run_screen([{**self.req,'requirement_quote':'invented'}],self.notices,generate)
        self.assertEqual(result['requirements'][0]['status'],'invalid_requirement')

    def test_screening_budget_stop_does_not_enter_repair_or_dispatch_more_items(self):
        from app.services.company_information.budget import BudgetLimit
        calls=[]
        def generate(stage,payload,schema):
            calls.append((stage,payload))
            raise BudgetLimit('screening allowance exhausted',phase='screening',kind='stage_calls')
        requirements=[{**self.req,'title':str(i)} for i in range(9)]
        result=self.run_screen(requirements,self.notices,generate)
        self.assertEqual(len(calls),1)
        self.assertEqual(result['model_calls'],0)
        self.assertFalse(result['continuation_pending'])
        for record in result['requirements']:
            self.assertEqual(record['status'],'budget_exhausted')
            self.assertEqual(record['budget_stop']['phase'],'screening')
            self.assertNotIn('rechecked',record)
        resumed=self.run_screen(requirements,self.notices,generate)
        self.assertEqual(len(calls),1)

    def test_repair_budget_stop_preserves_error_and_allows_fresh_screening(self):
        from app.services.company_information.budget import BudgetLimit
        calls=[]
        def generate(stage,payload,schema):
            calls.append((stage,payload))
            if 'previous_answer' in payload:
                raise BudgetLimit('repair allowance exhausted',phase='repair',kind='stage_calls')
            if stage=='requirement_check_batch':
                first=payload['items'][0]['id']=='0'
                return {'judgments':[{'id':row['id'],'verdict':verdict(required_parts=[] if first else ['P1'])} for row in payload['items']]}
            return verdict()
        result=self.run_screen([{**self.req,'title':str(i)} for i in range(9)],self.notices,generate)
        self.assertEqual(sum('previous_answer' in payload for _,payload in calls),1)
        self.assertEqual([r['status'] for r in result['requirements']],['budget_exhausted']*4+['screened']*5)
        self.assertIn('nonempty',result['requirements'][0]['initial_error'])
        self.assertFalse(result['continuation_pending'])

    def test_global_stop_during_repair_also_stops_fresh_screening(self):
        from app.services.company_information.budget import BudgetLimit
        calls=[]
        def generate(stage,payload,schema):
            calls.append(stage)
            if 'previous_answer' in payload:
                raise BudgetLimit('total budget exhausted',phase='repair',kind='total_calls')
            return {'judgments':[{'id':row['id'],'verdict':verdict(required_parts=[])} for row in payload['items']]}
        result=self.run_screen([{**self.req,'title':str(i)} for i in range(9)],self.notices,generate)
        self.assertEqual(len(calls),2)
        self.assertTrue(all(r['status']=='budget_exhausted' for r in result['requirements']))
        self.assertTrue(all(r['budget_stop']['kind']=='total_calls' for r in result['requirements']))
