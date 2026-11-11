"""Outline-chain behavior with synthetic sources; never calls remote DB or Ollama."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import company_outline_chain as chain


def fixture():
    reports = [{'paragraph_matches': [dict(owner_id='owner', company_paragraph_id='p1',
        company_name='기업소개', company_page=1, company_content='포장 제품을 제조한다.',
        notice_content='시험과 인증에 필요한 사업 내용을 설명한다.', notice_paragraph_id='n1', notice_version_id='nv', notice_name='요구사항', notice_page=1)]}]
    corpus = [dict(document_id='d', owner_id='owner', name='기업소개', paragraph_id='p1', version_id='v',
        page_number=1, paragraph_index=0, content='포장 제품을 제조한다.', embedding_text='포장 제품을 제조한다.',
        model_name='fixture', dimensions=2, vector=[1.,0.]),
        dict(document_id='d', owner_id='owner', name='기업소개', paragraph_id='p2', version_id='v',
        page_number=9, paragraph_index=2, content='신규 제품 시험 비용은 30만 원이다.',
        embedding_text='가상 자료. 신규 제품 시험 비용은 30만 원이다.', model_name='fixture', dimensions=2, vector=[0.,1.])]
    corpus.append({**corpus[1], 'paragraph_id':'secret', 'owner_id':'another-owner'})
    return reports, corpus


class ChainTests(unittest.TestCase):
    def run_fixture(self, directory, *, bad_number=False, unsupported=False, fake_id=False, off_topic=False, subject_missing=False):
        reports, corpus = fixture()
        calls=[]
        def generate(stage, payload, schema):
            calls.append(stage)
            if stage=='outline':
                return {'sections':[dict(category='company_information',title='시험 준비 비용', query='신규 제품 시험 비용', notice_ids=['n1'],requirement_quote=payload['quote_options'][0]['id'])]}
            if stage=='rerank':
                return {'judgments':[dict(source_id=r['id'],relevance='direct' if r['id']=='p2' else 'partial',reason='fixture') for r in payload['company_sources']]}
            if stage=='requirement_check':
                return dict(answer_kind='company_fact',valid=True,question='시험에 필요한 회사 비용은?',reason='정보 요구',required_parts=['P1'])
            if stage=='coverage_check':
                return {'answers':[dict(part=payload['required_parts'][0],status='supported',source_id='p2',quote=next(q['id'] for q in payload['quote_options'] if q['source_id']=='p2'),reason='비용 근거')]}
            if stage=='evidence_check':return dict(answers_question=True,all_parts_supported=True,context_preserved=True,reason='Confirmed cost')
            raise AssertionError('Source pipeline must not call '+stage)
        args=NS(output=Path(directory),top_k=1,generation_context=8192,chain_max_sections=4,preview_md=True)
        embedded=[]
        def embed(query):
            embedded.append(query)
            return {'model':'fixture','dimensions':2,'embedding':[0.,1.]}
        chain.run_chain(reports,corpus,args,generate=generate,embed=embed)
        return calls, embedded

    def test_outline_query_searches_outside_initial_page_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as directory:
            calls, embedded=self.run_fixture(directory)
            p=Path(directory)
            self.assertEqual(calls,['outline','requirement_check','coverage_check','evidence_check'])
            self.assertEqual(embedded,['신규 제품 시험 비용', '시험 준비 비용 시험과 인증에 필요한 사업 내용을 설명한다.'])
            hits=json.loads((p/'expanded_retrieval.json').read_text(encoding='utf-8'))[0]
            self.assertEqual(hits['new_paragraph_ids'],['p2'])
            self.assertEqual(hits['hits'][0]['page_number'],9)
            self.assertNotIn('secret',json.dumps(hits))
            md=(p/'company_information.md').read_text(encoding='utf-8')
            self.assertIn('신규 제품 시험 비용은 30만 원이다.',md)
            self.assertEqual(result_mode := json.loads((p/'company_information.json').read_text(encoding='utf-8'))['mode'], 'outline_guided_original_sources')
            self.assertNotIn('출처 원문', md)
            result=json.loads((p/'company_information.json').read_text(encoding='utf-8'))
            self.assertTrue(result['ready_for_search'])
            self.assertEqual(len(result['units']),1)
            self.assertEqual(result['units'][0]['embedding'],[0.,1.])
            self.assertNotIn('evidence',result['units'][0])
            evidence=json.loads((p/'evidence.json').read_text(encoding='utf-8'))['sources']
            self.assertEqual(len(evidence),1)
            self.assertTrue(all(sid in evidence for sid in result['units'][0]['source_ids']))
            self.assertTrue((p/'query_embeddings.json').exists())
            self.assertEqual(json.loads((p/'chain_status.json').read_text(encoding='utf-8'))['status'],'completed')

    def test_original_text_and_existing_vectors_are_reused_without_generation_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            calls, embedded = self.run_fixture(directory)
            result = json.loads((Path(directory)/'company_information.json').read_text(encoding='utf-8'))
            unit = result['units'][0]
            self.assertEqual(unit['body'], '신규 제품 시험 비용은 30만 원이다.')
            self.assertEqual(unit['embedding_text'], '가상 자료. 신규 제품 시험 비용은 30만 원이다.')
            self.assertTrue(unit['embedding_reused'])
            self.assertEqual(len(embedded), 2)
            self.assertEqual(calls, ['outline', 'requirement_check', 'coverage_check', 'evidence_check'])

    def test_empty_outline_fails_explicitly_but_keeps_source_document(self):
        reports,corpus=fixture()
        with tempfile.TemporaryDirectory() as directory:
            args=NS(output=Path(directory),top_k=1,generation_context=8192,chain_max_sections=4,preview_md=True)
            with self.assertRaises(ValueError):
                chain.run_chain(reports,corpus,args,generate=lambda *a:{'sections':[]},embed=lambda q:None)
            p=Path(directory)
            self.assertEqual(json.loads((p/'chain_status.json').read_text(encoding='utf-8'))['status'],'failed')
            self.assertIn('포장 제품을 제조한다.',(p/'retrieval_review.md').read_text(encoding='utf-8'))

    def test_search_enforces_owner_model_dimension_and_nonzero_vectors(self):
        _,corpus=fixture()
        for query in [dict(model='different',dimensions=2,embedding=[0.,1.]),
                      dict(model='fixture',dimensions=3,embedding=[0.,1.]),
                      dict(model='fixture',dimensions=2,embedding=[0.,0.])]:
            with self.assertRaises(ValueError):
                chain.search(corpus,'owner',query,3)

    def test_claim_review_requires_exactly_one_decision_per_claim(self):
        schema=chain.schema_for('review',['C1'])
        with self.assertRaises(ValueError):
            chain.validate_shape({'checks':[dict(claim_id='C2',supported=True,kind_preserved=True,reason='bad')]},schema)

    def test_requirements_must_quote_notice_not_company_heading(self):
        args=NS(generation_context=8192,chain_max_sections=4)
        notices=[dict(id='n',text='시험 비용을 제시한다.')]
        def bad(stage,payload,schema):
            return {'sections':[dict(category='company_information',title='연혁',query='연혁',notice_ids=['n'],requirement_quote='회사 연혁')]}
        reviews=[]
        with self.assertRaises(ValueError):
            chain.extract_requirements(notices,args,bad,reviews)
        self.assertEqual(reviews,[])  # Schema rejects text that is not a quote-option ID.

    def test_rerank_rejects_high_cosine_but_off_topic_source(self):
        _,corpus=fixture()
        candidates=[{**corpus[0],'cosine':.99,'rrf_score':.05},{**corpus[1],'cosine':.4,'rrf_score':.02}]
        requirement=dict(category='company_information',title='試験費',query='cost',requirement_quote='cost',notice_ids=['n'])
        def generate(stage,payload,schema):
            return {'judgments':[dict(source_id=r['id'],relevance='irrelevant' if r['id']=='p1' else 'direct',reason='fixture') for r in payload['company_sources']]}
        hits,_=chain.rerank_candidates(candidates,requirement,NS(generation_context=8192),generate)
        self.assertEqual([h['paragraph_id'] for h in hits],['p2'])
        self.assertEqual(hits[0]['cosine'],.4)

    def test_missing_rerank_decision_does_not_admit_candidate(self):
        _,corpus=fixture()
        candidates=[{**corpus[0],'cosine':.9,'rrf_score':.1}]
        hits,judgments=chain.rerank_candidates(candidates,dict(category='company_information',title='free'),NS(generation_context=8192),lambda *a:{'judgments':[]})
        self.assertFalse(hits)
        self.assertEqual(judgments[0]['relevance'],'unreviewed')


    def test_writing_instructions_and_program_descriptions_do_not_become_search_questions(self):
        notice=dict(id='n',text='Delete instructions before submission. State the entity address. Program offers advisory services.')
        categories=['writing_instruction','company_information','program_description']
        def generate(stage,payload,schema):
            return {'sections':[dict(category=category,title=category,query=category,notice_ids=['n'],
                requirement_quote=next(q['id'] for q in payload['quote_options'] if quote in q['text'])) for category,quote in zip(categories,[
                    'Delete instructions before submission.','State the entity address.','Program offers advisory services.'])]}
        reviews=[]
        requirements=chain.extract_requirements([notice],NS(generation_context=8192,chain_max_sections=8),generate,reviews)
        self.assertEqual(len(requirements),1)
        self.assertEqual(requirements[0]['category'],'company_information')
        self.assertEqual(len(reviews),1)
        self.assertIn('Program offers advisory services.',requirements[0]['program_context']['text'])

    def test_long_notice_has_no_discarded_text_and_every_request_fits(self):
        notice=dict(id='n',text='自由な形式の表と本文 / column | value\n'*500)
        pieces=[]
        def generate(stage,payload,schema):
            self.assertLessEqual(chain.request_size(stage,payload,schema),8192)
            pieces.extend(r['text'] for r in payload['announcement_sources'])
            return {'sections':[]}
        with self.assertRaisesRegex(ValueError,'추출하지 못했습니다'):
            chain.extract_requirements([notice],NS(generation_context=8192,chain_max_sections=8),generate,[])
        self.assertGreater(len(pieces),1);self.assertEqual(''.join(pieces),notice['text'])


    def test_invalid_requirement_is_rejected_after_candidates_are_stored(self):
        reports,corpus=fixture();calls=[];stored=[]
        def generate(stage,payload,schema):
            calls.append(stage)
            if stage=='outline':return {'sections':[dict(category='applicant_requirement',title='Form heading',query='Form heading',
                notice_ids=['n1'],requirement_quote=payload['quote_options'][0]['id'])]}
            if stage=='requirement_check':
                self.assertTrue(stored)
                return dict(answer_kind='heading',valid=False,question='',reason='Heading only',required_parts=[])
            self.fail('No evidence check for an invalid requirement')
        with tempfile.TemporaryDirectory() as directory:
            args=NS(output=Path(directory),top_k=1,generation_context=8192,chain_max_sections=8)
            chain.run_chain(reports,corpus,args,generate=generate,embed=lambda _:dict(model='fixture',dimensions=2,embedding=[0.,1.]),
                on_candidates=lambda payload,evidence:stored.append(payload))
            result=json.loads((Path(directory)/'company_information.json').read_text(encoding='utf-8'))
        self.assertEqual(calls,['outline','requirement_check'])
        self.assertTrue(stored[0]['units'])
        self.assertFalse(result['ready_for_search'])
        self.assertTrue(all(link['verification_status']=='rejected' for unit in result['units'] for link in unit['requirement_links']))


    def test_plans_needs_strategy_budget_and_unlisted_requirements_are_retained(self):
        texts=['Describe the deployment schedule.', 'Explain the problem and need for support.',
               'Present a market strategy and expected effects.', 'Specify the planned budget.',
               'Explain how community feedback changes the service.']
        notices=[dict(id=f'n{i}',text=text) for i,text in enumerate(texts)]
        def generate(stage,payload,schema):
            return {'sections':[dict(category='applicant_requirement',title=q['text'],query=q['text'],
                notice_ids=[q['source_id']],requirement_quote=q['id']) for q in payload['quote_options']]}
        result=chain.extract_requirements(notices,NS(generation_context=8192,chain_max_sections=8),generate,[])
        self.assertEqual({r['requirement_quote'] for r in result},set(texts))
        self.assertTrue(all(r['category']=='applicant_requirement' for r in result))

    def test_program_description_is_context_not_an_independent_company_requirement(self):
        notices=[dict(id='p',text='The program supports international expansion.'),
                 dict(id='r',text='Explain the applicant expansion strategy.')]
        def generate(stage,payload,schema):
            return {'sections':[dict(category='program_description' if q['source_id']=='p' else 'applicant_requirement',
                title=q['text'],query=q['text'],notice_ids=[q['source_id']],requirement_quote=q['id']) for q in payload['quote_options']]}
        reviews=[]
        result=chain.extract_requirements(notices,NS(generation_context=8192,chain_max_sections=8),generate,reviews)
        self.assertEqual(len(result),1);self.assertEqual(reviews,[])
        self.assertEqual(result[0]['notice_ids'],['r'])
        self.assertEqual(result[0]['program_context'],{'notice_id':'p','text':notices[0]['text']})


    def test_program_context_expands_search_without_entering_company_content(self):
        reports,corpus=fixture();queries=[]
        context='The program supports testing before market entry.'
        requirement=reports[0]['paragraph_matches'][0]['notice_content']
        notices=[dict(id='program',version_id='nv',text=context),dict(id='n1',version_id='nv',text=requirement)]
        def generate(stage,payload,schema):
            if stage=='outline':return {'sections':[dict(category='program_description' if q['source_id']=='program' else 'applicant_requirement',
                title='Program' if q['source_id']=='program' else 'Testing plan',query='Testing budget',
                notice_ids=[q['source_id']],requirement_quote=q['id']) for q in payload['quote_options']]}
            if stage=='requirement_check':
                self.assertEqual(payload['requirement']['program_context']['text'],context)
                return dict(answer_kind='applicant_response',valid=True,question='What testing budget does the applicant propose?',reason='Required proposal',required_parts=['P1'])
            if stage=='rerank':return {'judgments':[dict(source_id=r['id'],relevance='direct' if r['id']=='p2' else 'irrelevant',reason='Budget evidence') for r in payload['company_sources']]}
            if stage=='coverage_check':return {'answers':[dict(part=payload['required_parts'][0],status='supported',source_id='p2',
                quote=next(q['id'] for q in payload['quote_options'] if q['source_id']=='p2'),reason='Explicit budget')]}
            if stage=='evidence_check':return dict(answers_question=True,all_parts_supported=True,context_preserved=True,reason='Budget source')
            self.fail(stage)
        def embed(query):queries.append(query);return dict(model='fixture',dimensions=2,embedding=[0.,1.])
        with tempfile.TemporaryDirectory() as directory:
            settings=NS(output=Path(directory),generation_context=8192,chain_max_sections=8,top_k=1,validation_max_calls=12,validation_seconds=10)
            chain.run_chain(reports,corpus,settings,generate=generate,embed=embed,notice_corpus=notices)
            result=json.loads((Path(directory)/'company_information.json').read_text(encoding='utf-8'))
        self.assertTrue(any(context in q for q in queries))
        self.assertEqual(len(result['units']),1)
        self.assertEqual(result['units'][0]['body'],corpus[1]['content'])
        self.assertNotIn(context,result['units'][0]['body'])


    def test_62_requirements_and_114_paragraphs_finish_with_only_12_verification_calls(self):
        notices=[dict(id=f'n{i}',version_id='nv',text=f'Describe applicant proposal item {i}.') for i in range(62)]
        corpus=[dict(document_id='d',owner_id='owner',name='Company source',paragraph_id=f'p{i:03d}',version_id='v',
            page_number=i//4+1,paragraph_index=i,content=f'Company proposal evidence {i}.',embedding_text=f'Company proposal evidence {i}.',
            model_name='fixture',dimensions=2,vector=[1.,0.]) for i in range(114)]
        reports=[dict(owner_id='owner',document_id='d',paragraph_matches=[],announcement_id='notice')]
        for n in notices:n['announcement_id']='notice'
        verification=[];saved=[]
        def generate(stage,payload,schema):
            if stage=='outline':return {'sections':[dict(category='applicant_requirement',title=q['text'],query=q['text'],
                notice_ids=[q['source_id']],requirement_quote=q['id']) for q in payload['quote_options']]}
            self.assertTrue(saved,'Candidates must exist before the first verification call')
            verification.append(stage)
            if stage=='requirement_check':return dict(answer_kind='applicant_response',valid=True,question='What proposal evidence is documented?',reason='Required proposal',required_parts=['P1'])
            if stage=='coverage_check':
                self.assertTrue(all(r['id'] in ('p000','p001','p002') for r in payload['company_sources']))
                return {'answers':[dict(part=payload['required_parts'][0],status='supported',source_id='p000',
                    quote=next(q['id'] for q in payload['quote_options'] if q['source_id']=='p000'),reason='Proposal evidence')]}
            if stage=='evidence_check':return dict(answers_question=True,all_parts_supported=True,context_preserved=True,reason='Original preserved')
            self.fail(stage)
        with tempfile.TemporaryDirectory() as directory:
            args=NS(output=Path(directory),top_k=3,generation_context=8192,chain_max_sections=100,
                validation_max_calls=12,validation_seconds=180,generation_attempts=2)
            chain.run_chain(reports,corpus,args,generate=generate,embed=lambda _:dict(model='fixture',dimensions=2,embedding=[1.,0.]),
                notice_corpus=notices,on_candidates=lambda payload,evidence:saved.append(payload))
            result=json.loads((Path(directory)/'company_information.json').read_text(encoding='utf-8'))
            budget=json.loads((Path(directory)/'candidate-verification-budget.json').read_text(encoding='utf-8'))
        self.assertLessEqual(len(verification),12);self.assertEqual(budget['calls'],len(verification))
        self.assertEqual(len(result['selection_validation']['requirements']),62)
        self.assertTrue(result['ready_for_search'])
        self.assertTrue(result['selection_validation']['verification_limit_reached'])
        self.assertTrue(any(link['verification_status']=='pending' for u in result['units'] for link in u['requirement_links']))
        self.assertTrue(saved[0]['units'])


    def test_initial_embedding_candidates_survive_outline_timeout(self):
        import httpx
        from app.services.company_information.validation import ValidationPending
        reports,corpus=fixture();stored=[]
        def generate(*args):
            self.assertTrue(stored,'Stored-vector candidates must exist before outline generation')
            raise httpx.ReadTimeout('slow local model')
        with tempfile.TemporaryDirectory() as directory:
            settings=NS(output=Path(directory),generation_context=8192,chain_max_sections=8,top_k=3,preview_md=True)
            chain.run_chain(reports,corpus,settings,generate=generate,embed=lambda _:self.fail('Reuse existing vectors'),
                on_candidates=lambda payload,evidence:stored.append(payload))
            candidate=json.loads((Path(directory)/'candidate_information.json').read_text(encoding='utf-8'))
            final=json.loads((Path(directory)/'company_information.json').read_text(encoding='utf-8'))
        self.assertTrue(candidate['units']);self.assertEqual(final['units'],candidate['units'])
        self.assertEqual(final['searchable_unit_ids'],[])
        self.assertEqual(final['units'][0]['body'],corpus[0]['content'])
        self.assertEqual(final['units'][0]['status'],'pending')
        self.assertEqual(final['status'],'candidates_saved')
        self.assertFalse(final['ready_for_draft'])
        self.assertTrue(final['selection_validation']['refinement_incomplete'])


if __name__=='__main__':
    unittest.main()
