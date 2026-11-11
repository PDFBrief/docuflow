"""Persistent A generation, snapshot checks, and owner-scoped draft retrieval."""
import hashlib
import json
import math
import os
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID,uuid4
from fastapi import HTTPException
from sqlalchemy import select,func,text
from app.models import Preparation,Document,DocumentVersion,DocumentParagraph
from app.models.company_information import CompanyInformationDocument as A,CompanyInformationUnit as Unit


def now():return datetime.now(timezone.utc)

def owned_preparation(db,owner,announcement,*,lock=False):
    stmt=select(Preparation).where(Preparation.owner_id==owner,Preparation.announcement_id==announcement,Preparation.status!='archived')
    if lock:
        db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,0))'),
                   {'key':'docuflow:preparation:'+str(owner)+':'+announcement})
        stmt=stmt.with_for_update()
    prep=db.scalar(stmt)
    if prep is None:raise HTTPException(404,'준비 목록의 공고를 찾을 수 없습니다.')
    return prep


def snapshot(db,prep,*,verify_vectors=False):
    from app.services.document_readiness import completed_embedding_version_ids
    rows=db.execute(select(Document,DocumentVersion).join(DocumentVersion,DocumentVersion.document_id==Document.id).where(
        Document.deleted_at.is_(None),DocumentVersion.is_current,
        ((Document.source_type=='user_upload')&(Document.owner_id==prep.owner_id)&(Document.preparation_id==prep.id))|
        ((Document.source_type=='announcement')&(Document.announcement_id==prep.announcement_id))
    ).order_by(Document.id)).all()
    ready=completed_embedding_version_ids(db) if verify_vectors else None
    result={'company':[],'notice':[],'recipe':'company-source-a-v4','generator':os.getenv('COMPANY_INFORMATION_MODEL') or os.getenv('LLM_MODEL_NAME','qwen3:1.7b'),'model':os.getenv('SUMMARY_EMBEDDING_MODEL','bge-m3:latest')}
    for doc,version in rows:
        if doc.name.lower().endswith('.zip'):continue
        result['company' if doc.source_type=='user_upload' else 'notice'].append({
            'document_id':str(doc.id),'version_id':str(version.id),'sha256':version.sha256,'name':doc.name,
            'extraction_status':version.extraction_status,
            'ready':version.extraction_status=='completed' and (version.id in ready if ready is not None else (version.artifacts or {}).get('paragraph_embedding',{}).get('status')=='completed'),
            'paragraph_marker':(version.artifacts or {}).get('paragraph_embedding',{})})
    signature={**result,**{kind:[{k:v for k,v in row.items() if k!='ready'} for row in result[kind]] for kind in ('company','notice')}}
    digest=hashlib.sha256(json.dumps(signature,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()
    return result,digest


def validate_snapshot(value):
    if not value['company']:raise HTTPException(409,'회사 자료를 먼저 업로드해 주세요.')
    if not value['notice']:raise HTTPException(409,'공고 첨부파일을 아직 준비하지 못했습니다.')
    pending=[x['name'] for kind in ('company','notice') for x in value[kind] if not x['ready']]
    if pending:raise HTTPException(409,'문서 추출·임베딩을 완료한 뒤 실행해 주세요: '+', '.join(pending[:5]))


def enqueue(db,owner,announcement):
    prep=owned_preparation(db,owner,announcement,lock=True)
    value,digest=snapshot(db,prep,verify_vectors=True);validate_snapshot(value)
    active=db.scalar(select(A).where(A.preparation_id==prep.id,A.status.in_(['queued','running'])))
    if active and active.snapshot_hash==digest:return active
    if active:
        active.status='superseded';active.finished_at=now();active.locked_by=None
        db.flush()
    latest=db.scalar(select(A).where(A.preparation_id==prep.id).order_by(A.version.desc()).limit(1))
    row=A(id=uuid4(),owner_id=owner,preparation_id=prep.id,announcement_id=announcement,
        version=(latest.version if latest else 0)+1,status='queued',snapshot=value,snapshot_hash=digest)
    db.add(row);db.flush();return row


def available(db,prep,digest):
    return db.scalar(select(A).where(A.preparation_id==prep.id,A.owner_id==prep.owner_id,A.status=='ready',
                                    A.snapshot_hash==digest).order_by(A.version.desc()).limit(1))


def status_view(db,owner,announcement):
    prep=owned_preparation(db,owner,announcement)
    _,digest=snapshot(db,prep)
    latest=db.scalar(select(A).where(A.preparation_id==prep.id,A.owner_id==owner).order_by(A.version.desc()).limit(1))
    good=available(db,prep,digest)
    if not latest:return {'status':'not_created','readyForDraft':False,'stale':False,'unitCount':0}
    return {'id':str(latest.id),'version':latest.version,'status':latest.status,'unitCount':latest.unit_count,
        'readyForDraft':good is not None,'availableDocumentId':str(good.id) if good else None,
        'stale':latest.snapshot_hash!=digest,'missingInformation':latest.missing_information,
        'verificationCounts':(latest.diagnostics or {}).get('verification_counts'),
        'reviewItems':(latest.diagnostics or {}).get('review_items',[]),
        'error':latest.error_message,'stage':(latest.diagnostics or {}).get('stage'),
        'progress':(latest.diagnostics or {}).get('progress', {'percent':0,'label':'처리 대기 중'} if latest.status=='queued' else {'percent':100,'label':'회사정보 준비 완료'} if latest.status=='ready' else None),
        'createdAt':latest.created_at.isoformat(),'finishedAt':latest.finished_at.isoformat() if latest.finished_at else None}


def claim(db):
    # Recover interrupted work; stop retrying after three lost leases.
    expired=db.scalars(select(A).where(A.status=='running',A.lease_expires_at<now()).with_for_update(skip_locked=True)).all()
    for job in expired:
        job.status='queued' if job.attempts<3 else 'failed'
        job.locked_by=None;job.error_message='작업이 중단되어 재시도합니다.' if job.status=='queued' else '반복 중단으로 실패했습니다. 다시 준비해 주세요.'
    db.flush()
    row=db.scalar(select(A).where(A.status=='queued').order_by(A.created_at).with_for_update(skip_locked=True).limit(1))
    if not row:return None
    row.status='running';row.locked_by=uuid4().hex;row.lease_expires_at=now()+timedelta(seconds=90);row.attempts+=1
    row.error_message=None
    previous=row.diagnostics or {}
    row.diagnostics={**previous,'stage':'loading','progress':previous.get('progress',{'percent':1,'label':'자료 확인'}),'attempt':row.attempts}
    db.flush();return row.id,row.locked_by


def heartbeat(db,identifier,token,stage=None,progress=None):
    from sqlalchemy import update
    values={'lease_expires_at':now()+timedelta(seconds=90)}
    changes={}
    if stage:changes['stage']=stage
    if progress is not None:changes['progress']=progress
    if changes:values['diagnostics']=A.diagnostics.op('||')(changes)
    return db.execute(update(A).where(A.id==identifier,A.locked_by==token,A.status=='running').values(**values)).rowcount==1


def coverage_publishable(payload):
    assessment=payload.get('selection_validation',{})
    requirements=assessment.get('requirements',[])
    if payload.get('selection_policy')=='bounded_candidates_v1':
        return any(any(link.get('verification_status')=='verified' for link in unit.get('requirement_links',[])) for unit in payload.get('units',[]))
    if not payload.get('units') or not requirements or assessment.get('extraction_incomplete'):return False
    return all(r['status'] in ('supported','not_applicable') or (r['status'] in ('partial','not_found_in_uploaded_sources') and r.get('scan_complete'))
               for r in requirements)


def publish(db,identifier,token,payload,evidence,*,finalize=True):
    job=db.get(A,identifier)
    if job is None:return False
    prep=owned_preparation(db,job.owner_id,job.announcement_id,lock=True)
    job=db.scalar(select(A).where(A.id==identifier).with_for_update().execution_options(populate_existing=True))
    if job.status!='running' or job.locked_by!=token:return False
    _,digest=snapshot(db,prep)
    if digest!=job.snapshot_hash:
        job.status='superseded';job.finished_at=now();job.locked_by=None;return False
    from app.services.company_information.payload import valid_embedding,digest as input_digest
    valid_versions={x['version_id'] for x in job.snapshot['company']}
    missing=[]
    requirements=payload.get('selection_validation',{}).get('requirements',[])
    for r in requirements:
        if r['status'] not in ('supported','not_applicable') and (payload.get('selection_policy')!='bounded_candidates_v1' or (r['status']=='not_found_in_uploaded_sources' and r.get('scan_complete'))):missing.append(r)
    from sqlalchemy import delete
    db.execute(delete(Unit).where(Unit.document_id==job.id,Unit.owner_id==job.owner_id))
    for position,unit in enumerate(payload.get('units',[])):
        if str(unit['owner_id'])!=str(job.owner_id):raise ValueError('Company information owner mismatch')
        if job.snapshot.get('model') and unit['embedding_model']!=job.snapshot['model']:
            raise ValueError('A embedding model differs from the source snapshot')
        valid_embedding({'model':unit['embedding_model'],'dimensions':unit['dimensions'],'embedding':unit['embedding']},None)
        if input_digest(unit['embedding_text'])!=unit['input_hash']:raise ValueError('Embedding input hash mismatch')
        refs=[evidence[sid] for sid in unit['source_ids']]
        if not refs or any(str(r['owner_id'])!=str(job.owner_id) or str(r['version_id']) not in valid_versions for r in refs):
            raise ValueError('Source reference is outside the fixed upload snapshot')
        if len(refs)!=1 or unit['body']!=refs[0]['text'] or unit['context']!=refs[0]['context']:
            raise ValueError('A content must equal its original source and context')
        original=db.get(DocumentParagraph,UUID(refs[0]['paragraph_id']))
        if original is None or str(original.version_id)!=str(refs[0]['version_id']) or original.content!=unit['body'] or original.embedding_text!=unit['context']:
            raise ValueError('Published A does not match the stored original paragraph')
        expected_input=original.embedding_text if original.content in original.embedding_text else original.content+'\n'+original.embedding_text
        if unit['embedding_text']!=expected_input:raise ValueError('A vector input differs from the original context')
        source_doc=next((s['document_id'] for s in job.snapshot['company'] if s['version_id']==str(original.version_id)),None)
        if str(refs[0]['document_id'])!=source_doc:raise ValueError('Source document/version mismatch')
        db.add(Unit(id=uuid4(),document_id=job.id,owner_id=job.owner_id,position=position,
            content=unit['body'],context=unit['context'],embedding_text=unit['embedding_text'],input_hash=unit['input_hash'],
            embedding_model=unit['embedding_model'],dimensions=unit['dimensions'],embedding=unit['embedding'],
            source_refs=refs,requirement_links=unit['requirement_links']))
    job.unit_count=len(payload.get('units',[]));job.requirements=requirements;job.missing_information=missing
    if payload.get('selection_policy')=='bounded_candidates_v1':
        counts={'verified':0,'pending':0,'rejected':0}
        for unit in payload.get('units',[]):
            states={link.get('verification_status','pending') for link in unit.get('requirement_links',[])}
            counts['verified' if 'verified' in states else 'pending' if 'pending' in states else 'rejected']+=1
        job.diagnostics={**(job.diagnostics or {}),'selection_policy':'bounded_candidates_v1',
            'verification_counts':counts,'selection_validation':payload.get('selection_validation',{}),
            'review_items':[r for r in requirements if r['status'] not in ('supported','not_applicable')]}
        if not finalize:
            job.diagnostics={**job.diagnostics,'stage':'candidates_stored'}
            db.flush();return True
    job.status='ready' if coverage_publishable(payload) else 'needs_review'
    unresolved=[r for r in requirements if r['status'] not in ('supported','not_applicable') and not (r['status'] in ('partial','not_found_in_uploaded_sources') and r.get('scan_complete'))]
    details='; '.join(r.get('requirement',{}).get('title','항목')+': '+r.get('reason','근거 확인 미완료') for r in unresolved[:3])
    job.error_message=None if job.status=='ready' else ('회사정보 검증 미완료: '+(details or '요구사항 추출 또는 채택 근거를 확인하지 못했습니다.'))
    if payload.get('selection_policy')=='bounded_candidates_v1':
        job.error_message=None if job.status=='ready' else ('관련 원문 후보는 저장했습니다. 한도 내에 검증된 근거가 없어 자동 초안 검색은 보류합니다.' if job.unit_count else '관련 원문 후보를 구성하지 못했습니다. 검색 결과와 원문 상태를 확인해 주세요.')
    job.finished_at=now();job.locked_by=None;job.lease_expires_at=None
    job.diagnostics={**(job.diagnostics or {}),'stage':job.status,'selection_validation':payload.get('selection_validation',{}),
        'progress':{'percent':100 if job.status=='ready' or payload.get('selection_policy')=='bounded_candidates_v1' else 99,'label':'회사정보 준비 완료' if job.status=='ready' else '원문 후보 저장 완료 · 검증 확인 필요'}}
    db.flush();return True


def process_job(identifier,token,session_factory,*,builder=None):
    from app.services.company_information.builder import run_chain,load_corpus,load_notice_corpus,model_request
    from app.services.company_information.retrieval import hierarchical_compare
    from app.services.summary_embedding import embed_summary
    from app.services.notice_store import storage_root
    current_percent=0
    def report_progress(stage,completed,total):
        nonlocal current_percent
        stages={'loading':(1,10,'자료 확인'), 'requirements':(10,35,'공고 요구사항 분석'),
            'retrieval':(35,65,'회사자료 검색·선별'), 'validation':(65,90,'선별 후보 한도 내 검증'), 'storage':(90,99,'임베딩 확인·저장')}
        start,end,label=stages[stage]
        percent=start+int((end-start)*min(1,max(0,completed/max(1,total))))
        current_percent=max(current_percent,percent)
        with session_factory() as progress_db:
            if not heartbeat(progress_db,identifier,token,stage,{'percent':current_percent,'label':label,'completed':completed,'total':total}):
                raise RuntimeError('회사정보 작업이 취소되거나 대체되었습니다.')
            progress_db.commit()
    with session_factory() as db:
        job=db.get(A,identifier)
        if job is None or job.locked_by!=token:return
        current_percent=(job.diagnostics or {}).get('progress',{}).get('percent',0)
        owner,announcement,fingerprint,prep_id=job.owner_id,job.announcement_id,job.snapshot_hash,job.preparation_id
        prep=owned_preparation(db,owner,announcement)
        current,current_hash=snapshot(db,prep,verify_vectors=True)
        validate_snapshot(current)
        if fingerprint!=current_hash:
            job.status='superseded';job.locked_by=None;job.finished_at=now();db.commit();return
        ids=[UUID(x['document_id']) for x in current['company']]
        args=SimpleNamespace(announcement_id=announcement,top_k=3,preview_length=0,
            chain_max_sections=int(os.getenv('COMPANY_INFORMATION_MAX_SECTIONS','8')),
            generation_context=int(os.getenv('COMPANY_INFORMATION_CONTEXT','8192')),
            generation_attempts=2,preview_md=False,validation_max_calls=int(os.getenv('COMPANY_INFORMATION_VALIDATION_CALLS','12')),
            validation_seconds=float(os.getenv('COMPANY_INFORMATION_VALIDATION_SECONDS','180')),
            request_timeout_seconds=float(os.getenv('COMPANY_INFORMATION_REQUEST_TIMEOUT','45')),
            output=storage_root()/'company-information'/str(owner)/str(prep_id)/str(identifier),validation_manifest=None)
        # Materialize only primitive records; release DB sessions before any inference.
        reports=[]
        report_progress('loading',0,len(ids))
        for index,did in enumerate(ids,1):
            reports.append(hierarchical_compare(db.connection(),did,args))
            report_progress('loading',index,len(ids))
        for report in reports:report['owner_id']=str(owner)
        corpus=load_corpus(db.connection(),ids);notices=load_notice_corpus(db.connection(),reports)
    def check(stage):
        with session_factory() as db:
            if not heartbeat(db,identifier,token,stage):raise RuntimeError('회사정보 작업이 취소되거나 대체되었습니다.')
            db.commit()
    def generate(stage,payload,schema):
        check(stage);return model_request(stage,payload,schema,args)
    def embed(value):
        check('embedding');return embed_summary(value)
    check('selecting_sources')
    def store_candidates(payload,evidence):
        with session_factory() as candidate_db:
            if not publish(candidate_db,identifier,token,payload,evidence,finalize=False):raise RuntimeError('회사정보 작업이 취소되거나 대체되었습니다.')
            candidate_db.commit()
    options={'on_candidates':store_candidates} if builder is None else {}
    (builder or run_chain)(reports,corpus,args,generate=generate,embed=embed,notice_corpus=notices,progress=report_progress,**options)
    report_progress('storage',1,1)
    payload=json.loads((args.output/'company_information.json').read_text(encoding='utf-8'))
    evidence=json.loads((args.output/'evidence.json').read_text(encoding='utf-8'))['sources']
    with session_factory() as db:
        publish(db,identifier,token,payload,evidence);db.commit()


def search_units(db,owner,announcement,query_vector,model,limit=5):
    prep=owned_preparation(db,owner,announcement)
    _,digest=snapshot(db,prep);job=available(db,prep,digest)
    if job is None:raise HTTPException(409,'최신 자료로 회사정보 준비를 먼저 완료해 주세요.')
    if not query_vector or any(not math.isfinite(float(x)) for x in query_vector) or not any(query_vector):raise HTTPException(422,'유효하지 않은 검색 벡터입니다.')
    distance=Unit.embedding.cosine_distance(query_vector)
    compatible=db.scalar(select(func.count()).select_from(Unit).where(Unit.document_id==job.id,Unit.owner_id==owner,Unit.embedding_model==model,Unit.dimensions==len(query_vector)))
    if not compatible:raise HTTPException(422,'검색 벡터의 모델·차원이 회사정보 임베딩과 일치하지 않습니다.')
    verification_filter=Unit.requirement_links.contains([{'verification_status':'verified'}]) if (job.diagnostics or {}).get('selection_policy')=='bounded_candidates_v1' else True
    rows=db.execute(select(Unit,(1-distance).label('similarity')).where(Unit.document_id==job.id,Unit.owner_id==owner,
        Unit.embedding_model==model,Unit.dimensions==len(query_vector),verification_filter).order_by(distance,Unit.position).limit(limit)).all()
    return {'documentId':str(job.id),'version':job.version,'missingInformation':job.missing_information,
        'items':[{'id':str(u.id),'content':u.content,'context':u.context,'similarity':float(score),
                  'sourceRefs':u.source_refs,'requirementLinks':u.requirement_links} for u,score in rows]}
