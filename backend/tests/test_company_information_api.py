"""New API/worker tested against an isolated transactional PostgreSQL schema."""
import copy,hashlib,json,os,tempfile,unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import Mock,patch
from fastapi import FastAPI,HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select,text,func
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable,CreateIndex
from app.database import get_engine
from app.dependencies import get_db,get_current_user
from app.routers.company_information import router,validate_auth_origin
from app.models import User,Folder,Announcement,Preparation,DocumentCategory,Document,DocumentVersion,DocumentParagraph
from app.models.company_information import CompanyInformationDocument as A,CompanyInformationUnit as Unit
from app.services import company_information_service as svc
from app.services.company_information_worker import work_once
from chain_fixtures import CHAIN_STAGES, chain_answer


class PreparationLoggingTests(unittest.TestCase):
    def setUp(self):
        app=FastAPI();app.include_router(router)
        self.db=Mock();self.user=SimpleNamespace(id=uuid4())
        app.dependency_overrides[get_db]=lambda:self.db
        app.dependency_overrides[get_current_user]=lambda:self.user
        app.dependency_overrides[validate_auth_origin]=lambda:None
        self.client=TestClient(app);self.addCleanup(self.client.close)
        self.url='/api/preparations/notice/company-information'

    def test_prepare_post_logs_request_and_committed_job(self):
        job=SimpleNamespace(id=uuid4(),status='queued')
        with self.assertLogs('uvicorn.error',level='INFO') as captured, \
             patch.object(svc,'enqueue',return_value=job), \
             patch.object(svc,'status_view',return_value={'status':'queued'}):
            response=self.client.post(self.url)
        self.assertEqual(response.status_code,202)
        self.db.commit.assert_called_once()
        output='\n'.join(captured.output)
        self.assertIn('company_information_prepare_requested',output)
        self.assertIn(f'company_information_prepare_enqueued job_id={job.id} status=queued',output)

    def test_prepare_rejection_logs_status_without_document_name(self):
        with self.assertLogs('uvicorn.error',level='INFO') as captured, \
             patch.object(svc,'enqueue',side_effect=HTTPException(409,'PRIVATE-DOCUMENT')):
            response=self.client.post(self.url)
        self.assertEqual(response.status_code,409)
        self.db.commit.assert_not_called()
        output='\n'.join(captured.output)
        self.assertIn('company_information_prepare_requested',output)
        self.assertIn('company_information_prepare_rejected status_code=409',output)
        self.assertNotIn('PRIVATE-DOCUMENT',output)

    def test_existing_failed_status_logs_safe_diagnostics(self):
        job=SimpleNamespace(id=uuid4(),version=1,status='failed',unit_count=122,
            snapshot_hash='hash',missing_information=[],error_message='PRIVATE-ERROR',
            diagnostics={'generation_failure':{'stage':'assembly','error_type':'InvalidSourceOrEmbedding',
                                                'message':'PRIVATE-ERROR'}},
            created_at=datetime.now(timezone.utc),finished_at=None)
        self.db.scalar.return_value=job
        with self.assertLogs('uvicorn.error',level='WARNING') as captured, \
             patch.object(svc,'owned_preparation',return_value=SimpleNamespace(id=uuid4())), \
             patch.object(svc,'snapshot',return_value=({},'hash')), \
             patch.object(svc,'available',return_value=None):
            response=self.client.get(self.url)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()['status'],'failed')
        output='\n'.join(captured.output)
        self.assertIn(f'company_information_failed_status job_id={job.id}',output)
        self.assertIn('failure_stage=assembly error_type=InvalidSourceOrEmbedding units=122',output)
        self.assertNotIn('PRIVATE-ERROR',output)

    def test_job_permission_failure_is_logged_before_partial_recovery(self):
        identifier=uuid4()
        error=PermissionError(13,'PRIVATE-ERROR','C:\\storage\\retrieval-inputs.json')
        error.winerror=32
        job=SimpleNamespace(status='running',locked_by='token',owner_id=uuid4(),
                            preparation_id=uuid4(),snapshot_hash='hash',
                            diagnostics={'stage':'loading'})
        db=Mock();db.get.return_value=job
        factory=Mock();factory.return_value.__enter__=Mock(return_value=db)
        factory.return_value.__exit__=Mock(return_value=False)
        with tempfile.TemporaryDirectory() as directory:
            output=Path(directory)/'company-information'/str(job.owner_id)/str(job.preparation_id)/str(identifier)
            output.mkdir(parents=True)
            (output/'evidence.json').write_text('{"sources": {}}',encoding='utf-8')
            with self.assertLogs('uvicorn.error',level='ERROR') as captured, \
                 patch.object(svc,'_process_job',side_effect=error), \
                 patch('app.services.notice_store.storage_root',return_value=Path(directory)), \
                 patch('app.services.company_information.partial.failed_result',return_value={}) as failed, \
                 patch.object(svc,'publish',return_value=True) as publish:
                svc.process_job(identifier,'token',factory)
        record=next(record for record in captured.records if 'company_information_job_exception' in record.getMessage())
        details=json.loads(record.getMessage().split(' ',1)[1])
        self.assertEqual(details['job_id'],str(identifier))
        self.assertEqual(details['error_type'],'PermissionError')
        self.assertEqual(details['errno'],13)
        self.assertEqual(details['winerror'],32)
        self.assertEqual(details['filename'],'C:\\storage\\retrieval-inputs.json')
        self.assertIsNone(details['filename2'])
        self.assertTrue(details['traceback'])
        self.assertNotIn('PRIVATE-ERROR',record.getMessage())
        self.assertEqual(error.company_stage,'loading')
        failed.assert_called_once()
        publish.assert_called_once()
        db.commit.assert_called_once()

    def test_job_exception_is_logged_even_if_recovery_session_fails(self):
        identifier=uuid4()
        with self.assertLogs('uvicorn.error',level='ERROR') as captured, \
             patch.object(svc,'_process_job',side_effect=PermissionError(13,'denied','locked.tmp')):
            with self.assertRaises(RuntimeError):
                svc.process_job(identifier,'token',Mock(side_effect=RuntimeError('db unavailable')))
        self.assertIn(str(identifier),captured.output[0])
        self.assertIn('locked.tmp',captured.output[0])

    def test_published_result_logs_unverified_reason_without_source_text(self):
        owner,prep_id,doc_id,version_id,paragraph_id,job_id=[uuid4() for _ in range(6)]
        body='PRIVATE-COMPANY-SOURCE'
        paragraph=SimpleNamespace(version_id=version_id,content=body,embedding_text=body)
        ref={'owner_id':str(owner),'document_id':str(doc_id),'version_id':str(version_id),
             'paragraph_id':str(paragraph_id),'text':body,'context':body}
        unit={'owner_id':str(owner),'body':body,'context':body,'embedding_text':body,
              'input_hash':hashlib.sha256(body.encode()).hexdigest(),'embedding_model':'fixture',
              'dimensions':2,'embedding':[1.,0.],'source_ids':['source'],
              'requirement_links':[{'verification_status':'pending'}]}
        payload={'units':[unit],'incomplete':True,
                 'incomplete_reason':{'stage':'coverage','error_type':'BudgetLimit','message':'PRIVATE-ERROR'},
                 'unfinished_sources':[ref],
                 'selection_validation':{'outcome':'budget_exhausted','budget':{'last_limit':'coverage'},
                     'requirements':[{'status':'budget_exhausted','requirement':{'title':'PRIVATE-TITLE'},
                                      'reason':'PRIVATE-REASON'}]}}
        job=SimpleNamespace(id=job_id,owner_id=owner,preparation_id=prep_id,announcement_id='notice',
                            status='running',locked_by='token',snapshot_hash='hash',
                            snapshot={'company':[{'document_id':str(doc_id),'version_id':str(version_id)}],
                                      'model':'fixture'},diagnostics={})
        self.db.get.side_effect=lambda model,key:job if model is A else paragraph
        self.db.scalar.return_value=job
        with self.assertLogs('uvicorn.error',level='INFO') as captured, \
             patch.object(svc,'owned_preparation',return_value=object()), \
             patch.object(svc,'snapshot',return_value=({},'hash')):
            self.assertTrue(svc.publish(self.db,job_id,'token',payload,{'source':ref}))
        self.assertEqual(job.status,'needs_review')
        output='\n'.join(captured.output)
        self.assertIn(f'company_information_publish_prepared job_id={job_id}',output)
        self.assertIn('status=needs_review reason=budget_exhausted',output)
        self.assertIn('unverified_reason=budget_exhausted',output)
        self.assertIn('failure_stage=coverage error_type=BudgetLimit budget_phase=coverage',output)
        self.assertIn('units=1 unverified_units=1 unfinished_sources=1',output)
        self.assertIn('"budget_exhausted": 1',output)
        for value in (body,'PRIVATE-ERROR','PRIVATE-TITLE','PRIVATE-REASON'):
            self.assertNotIn(value,output)

        payload.pop('incomplete');payload.pop('incomplete_reason');payload.pop('unfinished_sources')
        payload['selection_validation']={'requirements':[{'status':'supported','requirement':{'title':'PRIVATE-TITLE'}}]}
        for verified,expected in ((False,'no_verified_link'),(True,'none')):
            with self.subTest(verified=verified):
                job.status='running';job.locked_by='token'
                unit['requirement_links']=[{'verification_status':'verified' if verified else 'pending'}]
                with self.assertLogs('uvicorn.error',level='INFO') as captured, \
                     patch.object(svc,'owned_preparation',return_value=object()), \
                     patch.object(svc,'snapshot',return_value=({},'hash')):
                    self.assertTrue(svc.publish(self.db,job_id,'token',payload,{'source':ref}))
                output='\n'.join(captured.output)
                self.assertEqual(job.status,'ready')
                self.assertIn('status=ready reason=completed',output)
                self.assertIn(f'unverified_reason={expected}',output)
                self.assertNotIn(body,output)

        job.status='running';job.locked_by='token'
        unit['requirement_links']=[{'verification_status':'pending'}]
        payload['generation_failure']={'stage':'validation','error_type':'ReadTimeout','message':'PRIVATE-ERROR'}
        payload['selection_validation']['requirements'][0]['status']='validation_error'
        with self.assertLogs('uvicorn.error',level='INFO') as captured, \
             patch.object(svc,'owned_preparation',return_value=object()), \
             patch.object(svc,'snapshot',return_value=({},'hash')):
            self.assertTrue(svc.publish(self.db,job_id,'token',payload,{'source':ref}))
        output='\n'.join(captured.output)
        self.assertIn('status=failed reason=generation_failed unverified_reason=generation_failed',output)
        self.assertIn('failure_stage=validation error_type=ReadTimeout',output)
        self.assertNotIn('PRIVATE-ERROR',output)


@unittest.skipUnless(os.getenv('RUN_DB_TESTS')=='1','PostgreSQL opt-in')
class APITests(unittest.TestCase):
    def setUp(self):
        self.conn=get_engine().connect();self.tx=self.conn.begin()
        schema='company_test_'+uuid4().hex
        self.conn.execute(text('CREATE SCHEMA '+schema));self.conn.execute(text('SET LOCAL search_path TO '+schema+',public'))
        for model in (User,Folder,Announcement,Preparation,DocumentCategory,Document,DocumentVersion,DocumentParagraph):self.conn.execute(CreateTable(model.__table__))
        self.conn.exec_driver_sql((Path(__file__).parents[1]/'alembic/sql/0010_company_information.up.sql').read_text(encoding='utf-8'))
        self.factory=lambda:Session(bind=self.conn,join_transaction_mode='create_savepoint',expire_on_commit=False)
        self.pid=uuid4()
        self.owner,self.other,self.prep,self.did,self.vid=[uuid4() for _ in range(5)];self.notice='TEST_'+uuid4().hex
        with self.factory() as db:
            db.add_all([User(id=self.owner,username='owner',password_hash='test'),User(id=self.other,username='other',password_hash='test')]);db.flush()
            root=Folder(id=uuid4(),owner_id=self.owner,name='root');db.add(root);db.flush()
            folder=Folder(id=uuid4(),owner_id=self.owner,parent_id=root.id,name='prep');db.add(folder);db.flush()
            db.add(Announcement(id=self.notice,title='Notice'));db.flush()
            db.add(Preparation(id=self.prep,owner_id=self.owner,announcement_id=self.notice,folder_id=folder.id));db.flush()
            db.add(Document(id=self.did,owner_id=self.owner,preparation_id=self.prep,folder_id=folder.id,source_type='user_upload',name='source',relative_path='source.pdf'));db.flush()
            db.add(DocumentVersion(id=self.vid,document_id=self.did,version_number=1,sha256='a'*64,storage_key='source.pdf',mime_type='application/pdf',byte_size=12,is_current=True,extraction_status='completed'));db.flush()
            original='Company plans a pilot; this is not completed performance.'
            db.add(DocumentParagraph(id=self.pid,version_id=self.vid,paragraph_index=0,page_number=1,content=original,embedding_text=original,input_hash=hashlib.sha256(original.encode()).hexdigest(),chunking_signature='a'*64));db.commit()
        self.state={'company':[dict(document_id=str(self.did),version_id=str(self.vid),sha256='a'*64,name='source',ready=True)],
                    'notice':[dict(document_id=str(uuid4()),version_id=str(uuid4()),sha256='b'*64,name='notice',ready=True)],'recipe':'fixture'}
        def snapshot(db,prep,**kwargs):
            value=copy.deepcopy(self.state);return value,hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()
        self.stub=patch.object(svc,'snapshot',side_effect=snapshot);self.stub.start()
        self.app=FastAPI();self.app.include_router(router)
        def dependency():
            with self.factory() as db:yield db
        self.active=self.owner
        self.app.dependency_overrides[get_db]=dependency
        self.app.dependency_overrides[get_current_user]=lambda:SimpleNamespace(id=self.active)
        self.client=TestClient(self.app);self.url=f'/api/preparations/{self.notice}/company-information'

    def tearDown(self):
        self.client.close();self.stub.stop();self.tx.rollback();self.conn.close()

    def payload(self,ready=True):
        body='Company plans a pilot; this is not completed performance.'
        unit=dict(owner_id=str(self.owner),body=body,context=body,embedding_text=body,input_hash=hashlib.sha256(body.encode()).hexdigest(),embedding_model='fixture',dimensions=2,embedding=[1.,0.],source_ids=['s'],requirement_links=[{'topic':'plan'}])
        evidence={'s':dict(owner_id=str(self.owner),version_id=str(self.vid),document_id=str(self.did),paragraph_id=str(self.pid),text=body,context=body)}
        record=dict(status='supported' if ready else 'validation_incomplete',requirement={'title':'Plan'},scan_complete=False,parts=[])
        return {'units':[unit],'selection_validation':{'requirements':[record],'extraction_incomplete':False}},evidence

    def claimed(self):
        self.assertEqual(self.client.post(self.url).status_code,202)
        with self.factory() as db:task=svc.claim(db);db.commit();return task

    def ready(self):
        job,token=self.claimed();payload,evidence=self.payload()
        with self.factory() as db:self.assertTrue(svc.publish(db,job,token,payload,evidence));db.commit()
        return job

    def round_payload(self):
        payload,evidence=self.payload()
        payload['selection_validation']['requirements'].append(dict(status='budget_exhausted',requirement={'title':'Later'},parts=[]))
        return payload,evidence

    def auto_round(self):
        response=self.client.post(self.url+'?until_complete=true')
        self.assertEqual(response.status_code,202)
        self.assertEqual(response.json()['untilComplete']['round'],1)
        with self.factory() as db:task=svc.claim(db);db.commit();return task

    def test_until_complete_queues_the_next_round_while_the_screen_is_open(self):
        job,token=self.auto_round();payload,evidence=self.round_payload()
        with self.factory() as db:self.assertTrue(svc.publish(db,job,token,payload,evidence));db.commit()
        state=self.client.get(self.url).json()
        self.assertEqual(state['status'],'queued');self.assertEqual(state['untilComplete']['round'],2)
        self.assertTrue(state['untilComplete']['enabled'])
        # A draft uses the saved round, which is also what the screen shows.
        self.assertTrue(state['readyForDraft']);self.assertEqual(state['availableDocumentId'],str(job))
        self.assertEqual(state['requirementCounts'],{'total':2,'unchecked':1})
        # The next round reuses the same snapshot; manual and automatic rounds share one A history.
        with self.factory() as db:self.assertEqual(db.scalar(select(func.count()).select_from(A)),2)

    def test_until_complete_stops_when_the_screen_was_closed(self):
        job,token=self.auto_round();payload,evidence=self.round_payload()
        with self.factory() as db:
            db.execute(text("UPDATE company_information_documents SET diagnostics=jsonb_set(diagnostics,'{auto_continue,seen_at}','\"2000-01-01T00:00:00+00:00\"')"))
            self.assertTrue(svc.publish(db,job,token,payload,evidence));db.commit()
        with self.factory() as db:state=svc.status_view(db,self.owner,self.notice)
        self.assertEqual(state['status'],'needs_review');self.assertEqual(state['untilComplete']['stopped'],'viewer_left')
        self.assertFalse(state['untilComplete']['enabled'])
        with self.factory() as db:self.assertEqual(db.scalar(select(func.count()).select_from(A)),1)

    def test_polling_keeps_until_complete_alive(self):
        job,_=self.auto_round()
        with self.factory() as db:
            db.execute(text("UPDATE company_information_documents SET diagnostics=jsonb_set(diagnostics,'{auto_continue,seen_at}','\"2000-01-01T00:00:00+00:00\"')"));db.commit()
        self.client.get(self.url)
        with self.factory() as db:seen=db.get(A,job).diagnostics['auto_continue']['seen_at']
        self.assertFalse(seen.startswith('2000'))

    def test_stop_removes_the_unstarted_round_and_keeps_the_saved_one(self):
        job,token=self.auto_round();payload,evidence=self.round_payload()
        with self.factory() as db:svc.publish(db,job,token,payload,evidence);db.commit()
        state=self.client.post(self.url+'/stop').json()
        self.assertEqual(state['id'],str(job));self.assertEqual(state['status'],'needs_review')
        self.assertEqual(state['untilComplete']['stopped'],'user')
        with self.factory() as db:self.assertEqual(db.scalar(select(func.count()).select_from(A)),1)

    def test_stop_during_a_round_lets_it_finish_without_a_next_one(self):
        job,token=self.auto_round()
        self.assertFalse(self.client.post(self.url+'/stop').json()['untilComplete']['enabled'])
        payload,evidence=self.round_payload()
        with self.factory() as db:svc.publish(db,job,token,payload,evidence);db.commit()
        with self.factory() as db:self.assertEqual(db.scalar(select(func.count()).select_from(A)),1)

    def test_a_manual_round_never_continues(self):
        job,token=self.claimed();payload,evidence=self.round_payload()
        with self.factory() as db:svc.publish(db,job,token,payload,evidence);db.commit()
        state=self.client.get(self.url).json()
        self.assertEqual(state['status'],'needs_review');self.assertIsNone(state['untilComplete'])
        with self.factory() as db:self.assertEqual(db.scalar(select(func.count()).select_from(A)),1)

    def test_a_running_manual_round_can_be_upgraded(self):
        job,token=self.claimed()
        self.assertTrue(self.client.post(self.url+'?until_complete=true').json()['untilComplete']['enabled'])
        payload,evidence=self.round_payload()
        with self.factory() as db:svc.publish(db,job,token,payload,evidence);db.commit()
        with self.factory() as db:self.assertEqual(db.scalar(select(func.count()).select_from(A)),2)

    def test_queued_job_shows_jobs_ahead_and_running_without_their_details(self):
        other_notice,other_prep,other_folder='TEST_'+uuid4().hex,uuid4(),uuid4()
        with self.factory() as db:
            prep_folder=db.get(Folder,db.get(Preparation,self.prep).folder_id)
            db.add(Announcement(id=other_notice,title='Other'));db.flush()
            db.add(Folder(id=other_folder,owner_id=self.owner,parent_id=prep_folder.parent_id,name='other'));db.flush()
            db.add(Preparation(id=other_prep,owner_id=self.owner,announcement_id=other_notice,folder_id=other_folder));db.flush()
            db.add(A(id=uuid4(),owner_id=self.owner,preparation_id=other_prep,announcement_id=other_notice,version=1,
                     status='running',snapshot={},snapshot_hash='x'*64));db.commit()
        queue=self.client.post(self.url).json()['queue']
        self.assertEqual(queue['ahead'],0);self.assertEqual(queue['running'],1);self.assertGreater(queue['waitMinutes'],0)
        self.assertEqual(set(queue),{'ahead','running','waitMinutes'})
        job,_=self.claimed()
        self.assertIsNone(self.client.get(self.url).json()['queue'])

    def test_enqueue_is_idempotent_while_active(self):
        first=self.client.post(self.url);second=self.client.post(self.url)
        self.assertEqual(first.status_code,202);self.assertEqual(first.json()['id'],second.json()['id'])
        self.assertFalse(first.json()['readyForDraft'])
        with self.factory() as db:self.assertEqual(db.scalar(select(func.count()).select_from(A)),1)

    def test_vector_persist_and_search_with_provenance(self):
        job=self.ready();self.assertTrue(self.client.get(self.url).json()['readyForDraft'])
        self.assertEqual(self.client.get(self.url).json()['progress']['percent'],100)
        result=self.client.post(self.url+'/search',json={'embedding':[1.,0.],'model':'fixture'})
        self.assertEqual(result.status_code,200);self.assertEqual(result.json()['documentId'],str(job))
        item=result.json()['items'][0];self.assertAlmostEqual(item['similarity'],1.)
        self.assertIn('not completed',item['content']);self.assertEqual(item['sourceRefs'][0]['version_id'],str(self.vid))
        self.assertEqual(self.client.post(self.url+'/search',json={'embedding':[1.,0.],'model':'wrong'}).status_code,422)

    def test_unresolved_screening_is_reported_without_blocking_verified_units(self):
        job,token=self.claimed();payload,evidence=self.payload()
        unresolved=dict(status='screening_unresolved',requirement={'title':'Unclear form option'},reason='No grounded criteria after one retry')
        payload['selection_validation']['screening_unresolved']=[unresolved]
        payload['selection_validation']['ready_for_draft']=False
        with self.factory() as db:
            self.assertTrue(svc.publish(db,job,token,payload,evidence));db.commit()
        result=self.client.get(self.url).json()
        self.assertEqual(result['status'],'ready')
        self.assertEqual(result['reviewItems'],[unresolved])
        self.assertIn(unresolved,result['missingInformation'])
        response=self.client.post(self.url+'/search',json={'embedding':[1.,0.],'model':'fixture'})
        self.assertEqual(response.status_code,200)
        self.assertIn(unresolved,response.json()['missingInformation'])

    def test_failed_partial_is_persisted_downloadable_and_excluded_from_search(self):
        from app.services.company_information.partial import WARNING
        job,token=self.claimed();payload,evidence=self.payload()
        payload['generation_failure']={'stage':'rerank','error_type':'ReadTimeout','message':WARNING}
        payload['units'][0]['requirement_links']=[{'verification_status':'pending'}]
        with self.factory() as db:
            self.assertTrue(svc.publish(db,job,token,payload,evidence));db.commit()
            self.assertEqual(db.get(A,job).status,'failed')
            self.assertEqual(db.scalar(select(func.count()).select_from(Unit).where(Unit.document_id==job)),1)
        state=self.client.get(self.url).json();self.assertTrue(state['incomplete']);self.assertFalse(state['readyForDraft'])
        content=self.client.get(self.url+'/'+str(job)+'/result')
        self.assertEqual(content.status_code,200);self.assertEqual(content.json()['warning'],WARNING)
        # The failure is named; unverified candidates are kept as data but not shown as A content.
        self.assertIn('중단 단계: rerank, 오류: ReadTimeout',content.json()['content'])
        self.assertNotIn(payload['units'][0]['body'],content.json()['content'])
        self.assertIn('근거로 확인된 회사 자료가 없습니다',content.json()['content'])
        download=self.client.get(self.url+'/'+str(job)+'/result.md')
        self.assertEqual(download.status_code,200);self.assertIn('attachment',download.headers['content-disposition'])
        self.assertIn('생성 중 오류로 중단되었습니다',download.text)
        self.assertEqual(self.client.post(self.url+'/search',json={'embedding':[1.,0.],'model':'fixture'}).status_code,409)
        self.active=self.other
        self.assertEqual(self.client.get(self.url+'/'+str(job)+'/result').status_code,404)
        self.assertEqual(self.client.get(self.url+'/'+str(job)+'/result.md').status_code,404)

    def test_worker_materializes_available_sources_when_builder_crashes(self):
        self.client.post(self.url)
        with self.factory() as db:body=db.get(DocumentParagraph,self.pid).content
        report={'document_id':str(self.did),'paragraph_matches':[{'owner_id':str(self.owner),'company_paragraph_id':str(self.pid)}]}
        corpus=[dict(owner_id=str(self.owner),document_id=str(self.did),version_id=str(self.vid),paragraph_id=str(self.pid),
                     name='source.pdf',page_number=1,paragraph_index=0,content=body,embedding_text=body,model_name='fixture',dimensions=2,vector=[1.,0.])]
        def crash(*args,**kwargs):raise RuntimeError('fixture builder crash')
        with tempfile.TemporaryDirectory() as directory,patch('app.services.notice_store.storage_root',return_value=Path(directory)), \
             patch('app.services.company_information.retrieval.hierarchical_compare',return_value=report), \
             patch('app.services.company_information.builder.load_corpus',return_value=corpus), \
             patch('app.services.company_information.builder.load_notice_corpus',return_value=[]):
            self.assertTrue(work_once(self.factory,processor=lambda identifier,token,factory:svc.process_job(identifier,token,factory,builder=crash)))
        state=self.client.get(self.url).json()
        self.assertEqual(state['status'],'failed');self.assertEqual(state['unitCount'],1)
        result=self.client.get(self.url+'/'+state['id']+'/result').json()
        self.assertNotIn(body,result['content']);self.assertTrue(result['incomplete'])
        self.assertIn('생성 중 오류로 중단되었습니다',result['content'])

    def test_budget_partial_is_terminal_review_and_searchable(self):
        from app.services.company_information.partial import BUDGET_WARNING
        job,token=self.claimed();payload,evidence=self.payload()
        payload['incomplete']=True
        payload['incomplete_reason']={'message':BUDGET_WARNING,'stage':'coverage'}
        payload['units'][0]['requirement_links']=[{'verification_status':'pending'}]
        with self.factory() as db:
            self.assertTrue(svc.publish(db,job,token,payload,evidence));db.commit()
        result=self.client.get(self.url).json()
        self.assertEqual(result['status'],'needs_review');self.assertEqual(result['progress']['percent'],100)
        self.assertTrue(result['readyForDraft']);self.assertTrue(result['reviewRequired']);self.assertTrue(result['partialResultAvailable'])
        content=self.client.get(self.url+'/'+str(job)+'/result').json()
        self.assertIn(BUDGET_WARNING,content['content'])
        self.assertIn(payload['units'][0]['body'],content['content'])
        self.assertEqual(self.client.post(self.url+'/search',json={'embedding':[1.,0.],'model':'fixture'}).status_code,200)

    def test_legacy_review_progress_is_normalized_to_terminal(self):
        job,token=self.claimed();payload,evidence=self.payload(ready=False)
        with self.factory() as db:
            svc.publish(db,job,token,payload,evidence)
            row=db.get(A,job);row.diagnostics={**row.diagnostics,'progress':{'percent':99,'label':'old progress'}};db.commit()
        status=self.client.get(self.url).json()
        self.assertEqual(status['status'],'needs_review')
        self.assertEqual(status['progress']['percent'],100)
        self.assertTrue(status['readyForDraft']);self.assertTrue(status['reviewRequired'])

    def test_cross_owner_access_is_denied(self):
        self.ready();self.active=self.other
        self.assertEqual(self.client.get(self.url).status_code,404)
        self.assertEqual(self.client.post(self.url).status_code,404)
        self.assertEqual(self.client.post(self.url+'/search',json={'embedding':[1.,0.],'model':'fixture'}).status_code,404)

    def test_processing_blocks_request(self):
        self.state['company'][0]['ready']=False
        self.assertEqual(self.client.post(self.url).status_code,409)
        with self.factory() as db:self.assertEqual(db.scalar(select(func.count()).select_from(A)),0)

    def test_stale_data_blocks_search_but_retains_previous_version(self):
        old=self.ready();self.state['company'][0]['sha256']='c'*64
        state=self.client.get(self.url).json();self.assertTrue(state['stale']);self.assertFalse(state['readyForDraft'])
        self.assertEqual(self.client.post(self.url+'/search',json={'embedding':[1.,0.],'model':'fixture'}).status_code,409)
        self.assertEqual(self.client.post(self.url).json()['version'],2)
        with self.factory() as db:self.assertEqual(db.get(A,old).status,'ready')

    def test_snapshot_changed_during_build_cannot_publish(self):
        job,token=self.claimed();self.state['company'][0]['sha256']='d'*64
        payload,evidence=self.payload()
        with self.factory() as db:
            self.assertFalse(svc.publish(db,job,token,payload,evidence));db.commit()
            self.assertEqual(db.get(A,job).status,'superseded')
            self.assertEqual(db.scalar(select(func.count()).select_from(Unit)),0)

    def test_review_A_enables_draft_without_marking_verified(self):
        job,token=self.claimed();payload,evidence=self.payload(False)
        with self.factory() as db:svc.publish(db,job,token,payload,evidence);db.commit()
        self.assertEqual(self.client.get(self.url).json()['status'],'needs_review')
        state=self.client.get(self.url).json()
        self.assertTrue(state['readyForDraft']);self.assertTrue(state['reviewRequired'])
        self.assertEqual(state['progress']['percent'],100)

    def test_heartbeat_stage_updates_preserve_progress(self):
        job,token=self.claimed()
        with self.factory() as db:
            self.assertTrue(svc.heartbeat(db,job,token,'requirements',{'percent':20,'label':'공고 분석','completed':2,'total':7}))
            db.commit()
            self.assertTrue(svc.heartbeat(db,job,token,'outline'));db.commit()
        state=self.client.get(self.url).json()
        self.assertEqual(state['stage'],'outline')
        self.assertEqual(state['progress']['percent'],20)

    def test_confirmed_missing_information_can_be_ready_with_explicit_gaps(self):
        job,token=self.claimed();payload,evidence=self.payload()
        record=payload['selection_validation']['requirements'][0]
        record.update(status='partial',scan_complete=True,parts=[{'part':'unavailable supporting document','status':'not_found'}])
        with self.factory() as db:svc.publish(db,job,token,payload,evidence);db.commit()
        state=self.client.get(self.url).json()
        self.assertTrue(state['readyForDraft'])
        self.assertEqual(len(state['missingInformation']),1)

    def test_click_after_input_change_supersedes_the_running_snapshot(self):
        old,token=self.claimed();self.state['company'][0]['sha256']='e'*64
        new=self.client.post(self.url).json()
        self.assertEqual(new['version'],2)
        payload,evidence=self.payload()
        with self.factory() as db:
            self.assertFalse(svc.publish(db,old,token,payload,evidence))
            self.assertEqual(db.get(A,old).status,'superseded')

    def test_failure_and_retry(self):
        self.client.post(self.url)
        def fail(*args):raise RuntimeError('fixture')
        self.assertTrue(work_once(self.factory,fail))
        self.assertEqual(self.client.get(self.url).json()['status'],'failed')
        self.assertEqual(self.client.post(self.url).json()['version'],2)

    def test_expired_lease_cannot_be_published_by_old_worker(self):
        job,old=self.claimed()
        with self.factory() as db:
            db.get(A,job).lease_expires_at=svc.now()-timedelta(seconds=1);db.commit()
            job2,new=svc.claim(db);db.commit();self.assertEqual(job,job2);self.assertNotEqual(old,new)
            payload,evidence=self.payload();self.assertFalse(svc.publish(db,job,old,payload,evidence))

    def test_foreign_rewritten_or_hash_mismatched_data_is_rejected(self):
        job,token=self.claimed()
        for kind in ['owner','rewrite','hash','input']:
            payload,evidence=self.payload()
            if kind=='owner':evidence['s']['owner_id']=str(self.other)
            if kind=='rewrite':payload['units'][0]['body']='Invented eligibility'
            if kind=='hash':payload['units'][0]['input_hash']='0'*64
            if kind=='input':
                payload['units'][0]['embedding_text']='Unrelated text'
                payload['units'][0]['input_hash']=hashlib.sha256(b'Unrelated text').hexdigest()
            with self.factory() as db:
                with self.assertRaises(ValueError):svc.publish(db,job,token,payload,evidence)
                db.rollback()

    def test_process_adapter_to_ready(self):
        self.client.post(self.url);payload,evidence=self.payload()
        report={'document_id':self.did,'announcement_id':self.notice,'document_matches':[],'paragraph_matches':[]}
        def build(reports,corpus,args,**kwargs):
            args.output.mkdir(parents=True,exist_ok=True)
            (args.output/'company_information.json').write_text(json.dumps(payload),encoding='utf-8')
            (args.output/'evidence.json').write_text(json.dumps({'sources':evidence}),encoding='utf-8')
        with tempfile.TemporaryDirectory() as folder,patch('app.services.notice_store.storage_root',return_value=Path(folder)),patch('app.services.company_information.retrieval.hierarchical_compare',return_value=report) as compare,patch('app.services.company_information.builder.load_corpus',return_value=[]),patch('app.services.company_information.builder.load_notice_corpus',return_value=[]):
            def process(identifier,token,factory):svc.process_job(identifier,token,factory,builder=build)
            self.assertTrue(work_once(self.factory,process))
        self.assertTrue(self.client.get(self.url).json()['readyForDraft'])

    def test_shared_source_pipeline_runs_through_worker_to_real_vector_storage(self):
        self.client.post(self.url)
        payload,_=self.payload();body=payload['units'][0]['body']
        notice=dict(id='n1',version_id=self.state['notice'][0]['version_id'],announcement_id=self.notice,
                    document='Notice',page=1,text='Provide the company pilot plan.')
        paragraph=dict(owner_id=str(self.owner),company_paragraph_id=str(self.pid),company_name='source',company_page=1,
                       company_content=body,company_input=body,notice_content=notice['text'],notice_paragraph_id='n1',
                       notice_version_id=notice['version_id'],notice_name='Notice',notice_page=1)
        report=dict(document_id=self.did,announcement_id=self.notice,document_matches=[],paragraph_matches=[])
        corpus=[dict(document_id=str(self.did),owner_id=str(self.owner),name='source',paragraph_id=str(self.pid),version_id=str(self.vid),
                     page_number=1,paragraph_index=0,content=body,embedding_text=body,model_name='fixture',dimensions=2,vector=[1.,0.])]
        stages=[]
        def generate(stage,request,schema,args):
            stages.append(stage)
            if stage=='outline':return {'sections':[dict(category='company_information',title='Pilot plan',query='Company pilot plan',notice_ids=['n1'],requirement_quote=request['quote_options'][0]['id'])]}
            if stage=='rerank':return {'judgments':[dict(source_id=str(self.pid),relevance='direct',reason='Pilot plan evidence')]}
            if stage=='requirement_check':return dict(answer_kind='company_fact',valid=True,question='What is the company pilot plan?',reason='Company information required',required_parts=['P1'])
            if stage=='coverage_check':return {'answers':[dict(part=notice['text'],status='supported',source_id=str(self.pid),quote=request['quote_options'][0]['id'],reason='Original plan')]}
            if stage in CHAIN_STAGES:return chain_answer(stage,request,text='The company plans a pilot.')
            self.fail('Unexpected generation stage '+stage)
        with tempfile.TemporaryDirectory() as folder,patch.dict(os.environ,{'COMPANY_INFORMATION_VALIDATION_CALLS':'1'}),patch('app.services.notice_store.storage_root',return_value=Path(folder)), \
             patch('app.services.company_information.retrieval.hierarchical_compare',return_value=report) as compare, \
             patch('app.services.company_information.builder.load_corpus',return_value=corpus), \
             patch('app.services.company_information.builder.load_notice_corpus',return_value=[notice]), \
             patch('app.services.company_information.builder.model_request',side_effect=generate), \
             patch('app.services.summary_embedding.embed_summary',return_value={'model':'fixture','dimensions':2,'embedding':[1.,0.]}):
            self.assertTrue(work_once(self.factory))
            self.assertFalse(work_once(self.factory), 'Bounded jobs must finish without continuation slices')
        self.assertEqual(compare.call_count,1)
        self.assertEqual(stages.count('outline'),1)
        self.assertEqual(stages.count('rerank'),1)
        self.assertEqual(stages.count('requirement_check'),1)
        self.assertEqual(stages.count('coverage_check'),1)
        self.assertEqual(stages.count('critique_statements'),1)   # the critic agent replaced the per-quote check
        state=self.client.get(self.url).json()
        self.assertTrue(state['readyForDraft'],state)
        result=self.client.post(self.url+'/search',json={'embedding':[1.,0.],'model':'fixture'})
        self.assertEqual(result.json()['items'][0]['content'],body)


    def test_budget_exhaustion_requeues_same_job_then_publishes_without_new_click(self):
        from app.services.company_information.validation import ValidationPending
        self.client.post(self.url);calls=[]
        def processor(identifier,token,factory):
            calls.append(identifier)
            if len(calls)==1:
                error=ValidationPending('next slice');error.checkpoint_entries=2;raise error
            payload,evidence=self.payload()
            with factory() as db:svc.publish(db,identifier,token,payload,evidence);db.commit()
        self.assertTrue(work_once(self.factory,processor))
        state=self.client.get(self.url).json()
        self.assertEqual(state['status'],'queued');self.assertIsNone(state['error'])
        self.assertFalse(state['readyForDraft'])
        self.assertTrue(work_once(self.factory,processor))
        self.assertEqual(calls[0],calls[1])
        self.assertTrue(self.client.get(self.url).json()['readyForDraft'])

    def test_no_progress_does_not_loop_forever(self):
        from app.services.company_information.validation import ValidationPending
        self.client.post(self.url)
        def processor(*args):
            error=ValidationPending('no progress');error.checkpoint_entries=0;raise error
        for _ in range(3):self.assertTrue(work_once(self.factory,processor))
        state=self.client.get(self.url).json()
        self.assertEqual(state['status'],'needs_review')
        self.assertIn('세 차례',state['error']);self.assertFalse(state['readyForDraft'])
        self.assertFalse(work_once(self.factory,processor))


    def test_growing_response_cache_without_real_progress_does_not_retry_forever(self):
        from app.services.company_information.validation import ValidationPending
        self.client.post(self.url);entries=[0]
        def processor(*args):
            entries[0]+=100
            error=ValidationPending('cached output without a completed check')
            error.checkpoint_entries=entries[0];error.completed_work=0;error.progress_phase='coverage'
            raise error
        for _ in range(3):self.assertTrue(work_once(self.factory,processor))
        state=self.client.get(self.url).json()
        self.assertEqual(state['status'],'needs_review')
        self.assertFalse(work_once(self.factory,processor))


if __name__=='__main__':unittest.main()
