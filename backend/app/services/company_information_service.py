"""Persistent A generation, snapshot checks, and owner-scoped draft retrieval."""
import hashlib
import json
import logging
import math
import os
import traceback
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID,uuid4
from fastapi import HTTPException
from sqlalchemy import select,func,text
from app.models import Preparation,Document,DocumentVersion,DocumentParagraph
from app.models.company_information import CompanyInformationDocument as A,CompanyInformationUnit as Unit

log = logging.getLogger("uvicorn.error")


def now():return datetime.now(timezone.utc)

def failure_log_fields(failure):
    stages=('loading','outline','requirements','requirement_check','requirement_check_batch','retrieval','rerank','coverage','coverage_check',
            'evidence_check','validation','embedding','assembly','storage','database_save','generation','selecting_sources')
    stage=failure.get('stage') if failure.get('stage') in stages else None
    error_type=failure.get('error_type')
    if not isinstance(error_type,str) or not error_type.isascii() or not error_type.isidentifier() or len(error_type)>80:error_type=None
    return stage,error_type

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
    from app.services.document_origin import agent_uploaded_document_ids,not_agent_edited
    # 에이전트 채팅에 첨부한 문서와 에이전트가 고친 버전은 회사 자료로 쓰지 않습니다(document_origin.py).
    agent_documents=agent_uploaded_document_ids(db,prep.owner_id,prep.announcement_id)
    rows=db.execute(select(Document,DocumentVersion).join(DocumentVersion,DocumentVersion.document_id==Document.id).where(
        Document.deleted_at.is_(None),DocumentVersion.is_current,
        ((Document.source_type=='user_upload')&(Document.owner_id==prep.owner_id)&(Document.preparation_id==prep.id)
         &Document.id.not_in(agent_documents)&not_agent_edited())|
        ((Document.source_type=='announcement')&(Document.announcement_id==prep.announcement_id))
    ).order_by(Document.id)).all()
    ready=completed_embedding_version_ids(db) if verify_vectors else None
    result={'company':[],'notice':[],'recipe':'company-source-a-bounded-v10','generator':os.getenv('COMPANY_INFORMATION_MODEL') or os.getenv('LLM_MODEL_NAME','qwen3:1.7b'),'model':os.getenv('SUMMARY_EMBEDDING_MODEL','bge-m3:latest'),
            'rerank_policy':{'minimum_seconds':float(os.getenv('COMPANY_INFORMATION_RERANK_MIN_SECONDS','10')),'attempts':2,'incomplete_on_error':True},
            'budget_policy':{'enabled':os.getenv('COMPANY_INFORMATION_BOUNDED_VALIDATION','true'),
                             'calls':int(os.getenv('COMPANY_INFORMATION_WORK_MAX_CALLS','30')),
                             'seconds':float(os.getenv('COMPANY_INFORMATION_WORK_SECONDS','300'))}}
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


from app.services.company_information.rounds import VIEWER_SECONDS,max_rounds,unchecked_count,next_round


def merge_diagnostics(db,job,changes):
    # Atomic jsonb merge: never overwrites what the worker wrote meanwhile.
    from sqlalchemy import update
    db.execute(update(A).where(A.id==job.id).values(diagnostics=A.diagnostics.op('||')(changes))
               .execution_options(synchronize_session=False))
    db.expire(job,['diagnostics'])


def enqueue(db,owner,announcement,*,until_complete=False):
    prep=owned_preparation(db,owner,announcement,lock=True)
    value,digest=snapshot(db,prep,verify_vectors=True);validate_snapshot(value)
    active=db.scalar(select(A).where(A.preparation_id==prep.id,A.status.in_(['queued','running'])))
    auto={'enabled':True,'round':1,'seen_at':now().isoformat(),'unchecked':None}
    if active and active.snapshot_hash==digest:
        if until_complete:
            # The running round becomes the first round of "generate to the end".
            current=(active.diagnostics or {}).get('auto_continue') or {}
            merge_diagnostics(db,active,{'auto_continue':{**auto,**{k:current[k] for k in ('round','unchecked') if k in current},
                                                          'enabled':True,'seen_at':auto['seen_at']}})
        return active
    if active:
        active.status='superseded';active.finished_at=now();active.locked_by=None
        db.flush()
    latest=db.scalar(select(A).where(A.preparation_id==prep.id).order_by(A.version.desc()).limit(1))
    row=A(id=uuid4(),owner_id=owner,preparation_id=prep.id,announcement_id=announcement,
        version=(latest.version if latest else 0)+1,status='queued',snapshot=value,snapshot_hash=digest,
        diagnostics={'auto_continue':auto} if until_complete else {})
    db.add(row);db.flush();return row


def stop_auto(db,owner,announcement):
    """Stop "generate to the end": no further round starts; the saved result stays."""
    prep=owned_preparation(db,owner,announcement,lock=True)
    active=db.scalar(select(A).where(A.preparation_id==prep.id,A.status.in_(['queued','running'])))
    auto=(active.diagnostics or {}).get('auto_continue') if active else None
    if not auto:return
    if active.status=='queued' and active.attempts==0 and auto.get('round',1)>1:
        db.delete(active)   # a follow-up round nobody started: the previous round stays the latest
        db.flush()
        previous=db.scalar(select(A).where(A.preparation_id==prep.id).order_by(A.version.desc()).limit(1))
        if previous is not None and (previous.diagnostics or {}).get('auto_continue'):
            merge_diagnostics(db,previous,{'auto_continue':{**previous.diagnostics['auto_continue'],'enabled':False,'stopped':'user'}})
    else:
        merge_diagnostics(db,active,{'auto_continue':{**auto,'enabled':False,'stopped':'user'}})
    db.flush()


def mark_viewing(db,owner,announcement):
    """The preparation screen is open: "generate to the end" may start its next round."""
    db.execute(text("UPDATE company_information_documents SET diagnostics=jsonb_set(diagnostics,'{auto_continue,seen_at}',to_jsonb(CAST(:at AS text))) "
                    "WHERE owner_id=:owner AND announcement_id=:announcement AND status IN ('queued','running') "
                    "AND diagnostics->'auto_continue'->>'enabled'='true'"),
               {'at':now().isoformat(),'owner':owner,'announcement':announcement})


def schedule_next_round(db,job,requirements,failed):
    auto=(job.diagnostics or {}).get('auto_continue')
    if not auto:return None
    go,reason=next_round(auto,requirements,now(),failed=failed)
    left=unchecked_count(requirements)
    job.diagnostics={**job.diagnostics,'auto_continue':{**auto,'enabled':False,'stopped':reason,'unchecked_after':left}}
    if not go or job.status!='needs_review':return None
    db.flush()
    latest=db.scalar(select(A.version).where(A.preparation_id==job.preparation_id).order_by(A.version.desc()).limit(1))
    row=A(id=uuid4(),owner_id=job.owner_id,preparation_id=job.preparation_id,announcement_id=job.announcement_id,
          version=latest+1,status='queued',snapshot=job.snapshot,snapshot_hash=job.snapshot_hash,
          diagnostics={'auto_continue':{'enabled':True,'round':auto.get('round',1)+1,'seen_at':auto['seen_at'],'unchecked':left},
                       'progress':{'percent':0,'label':f"끝까지 생성 {auto.get('round',1)+1}회차 대기 중"}})
    db.add(row);return row


def company_versions(value):
    """(document, version) pairs of the company uploads a snapshot was built from."""
    return {(row['document_id'],row['version_id']) for row in (value or {}).get('company',[])}


def same_inputs_except_company(stored,current):
    """Notice attachments, pipeline recipe and models are unchanged; only company uploads may differ."""
    def strip(value):
        value=dict(value or {});value.pop('company',None)
        value['notice']=sorted((r['document_id'],r['version_id']) for r in value.get('notice',[]))
        return value
    return strip(stored)==strip(current)


def available(db,prep,digest,current=None):
    """Newest usable A for the current uploads.

    An A built from exactly the current upload snapshot is used first. When
    `current` (the current snapshot) is given, an A is also usable if uploads
    were only added after it was built: every company file and version it used is
    still present, and the notice, recipe and models are unchanged. A form uploaded
    for drafting therefore does not discard the A; a deleted or replaced file
    does, so removed or outdated content never reaches a draft.
    A failed, superseded or in-progress newer attempt does not hide an older
    ready/needs_review A. Review-needed sources remain explicitly unverified.
    """
    usable=select(A).where(
        A.preparation_id==prep.id,A.owner_id==prep.owner_id,
        A.announcement_id==prep.announcement_id,
        A.status.in_(('ready','needs_review')),A.unit_count>0,
    ).order_by(A.version.desc())
    exact=db.scalar(usable.where(A.snapshot_hash==digest).limit(1))
    if exact is not None or current is None:return exact
    present=company_versions(current)
    for job in db.scalars(usable.limit(20)):
        if company_versions(job.snapshot)<=present and same_inputs_except_company(job.snapshot,current):
            return job
    return None


def unreflected_uploads(job,current):
    """Names of company uploads added after `job` was built (not in that A)."""
    if job is None:return []
    used=company_versions(job.snapshot)
    return [row['name'] for row in (current or {}).get('company',[])
            if (row['document_id'],row['version_id']) not in used]


def status_view(db,owner,announcement):
    prep=owned_preparation(db,owner,announcement)
    current,digest=snapshot(db,prep)
    latest=db.scalar(select(A).where(A.preparation_id==prep.id,A.owner_id==owner).order_by(A.version.desc()).limit(1))
    good=available(db,prep,digest,current)
    if not latest:return {'status':'not_created','readyForDraft':False,'stale':False,'unitCount':0}
    auto=(latest.diagnostics or {}).get('auto_continue')
    saved=list(good.requirements or []) if good else []
    if latest.status=='failed':
        diagnostics=latest.diagnostics or {}
        stage,error_type=failure_log_fields(diagnostics.get('generation_failure') or diagnostics)
        log.warning('company_information_failed_status job_id=%s failure_stage=%s error_type=%s units=%d',
                    latest.id,stage,error_type,latest.unit_count)
    progress=(latest.diagnostics or {}).get('progress')
    if latest.status=='needs_review':progress={**(progress or {}),'percent':100,'label':'처리 종료 · 근거 확인 필요'}
    return {'id':str(latest.id),'version':latest.version,'status':latest.status,'unitCount':latest.unit_count,
        'incomplete':latest.status in ('failed','needs_review'), 'partialResultAvailable':latest.status in ('failed','needs_review'),
        'resultDocumentId':str(latest.id),
        'readyForDraft':good is not None,'availableDocumentId':str(good.id) if good else None,
        'reviewRequired':good is not None and good.status=='needs_review',
        'stale':latest.snapshot_hash!=digest,'missingInformation':latest.missing_information,
        # Uploads added after the A a draft uses; that A stays usable, these files are not in it yet.
        'unreflectedUploads':unreflected_uploads(good,current),
        'reviewItems':latest.missing_information if (latest.diagnostics or {}).get('selection_validation',{}).get('policy')=='bounded-v1' else (latest.diagnostics or {}).get('selection_validation',{}).get('screening_unresolved',[]),
        'error':latest.error_message,'stage':(latest.diagnostics or {}).get('stage'),
        'progress':progress if progress is not None else (latest.diagnostics or {}).get('progress', {'percent':0,'label':'처리 대기 중'} if latest.status=='queued' else {'percent':100,'label':'회사정보 준비 완료'} if latest.status=='ready' else None),
        'untilComplete':{'enabled':bool(auto.get('enabled')) and latest.status in ('queued','running'),
                         'round':auto.get('round',1),'maxRounds':max_rounds(),'stopped':auto.get('stopped')} if auto else None,
        # What a draft uses right now: the newest saved round.
        'requirementCounts':{'total':len(saved),'unchecked':unchecked_count(saved)} if saved else None,
        'queue':queue_view(db,latest) if latest.status=='queued' else None,
        'createdAt':latest.created_at.isoformat(),'finishedAt':latest.finished_at.isoformat() if latest.finished_at else None}


def queue_view(db,job):
    """Place of a queued A job in the single worker's order; counts only, never other users' work."""
    from sqlalchemy import and_,or_
    ahead=db.scalar(select(func.count()).select_from(A).where(A.status=='queued',
        or_(A.created_at<job.created_at,and_(A.created_at==job.created_at,A.id<job.id))))
    running=db.scalar(select(func.count()).select_from(A).where(A.status=='running'))
    # Each job ahead runs one round of at most the job time target.
    minutes=math.ceil(float(os.getenv('COMPANY_INFORMATION_MAX_WAIT_SECONDS','600'))/60)
    return {'ahead':ahead,'running':running,'waitMinutes':(ahead+running)*minutes}


def claim(db):
    # Recover interrupted work; stop retrying after three lost leases.
    expired=db.scalars(select(A).where(A.status=='running',A.lease_expires_at<now()).with_for_update(skip_locked=True)).all()
    for job in expired:
        job.status='queued' if job.attempts<3 else 'failed'
        job.locked_by=None;job.error_message='작업이 중단되어 재시도합니다.' if job.status=='queued' else '반복 중단으로 실패했습니다. 다시 준비해 주세요.'
    db.flush()
    row=db.scalar(select(A).where(A.status=='queued').order_by(A.created_at,A.id).with_for_update(skip_locked=True).limit(1))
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
    if payload.get('generation_failure') or payload.get('incomplete') or assessment.get('rerank_complete') is False:return False
    if not payload.get('units') or not requirements or assessment.get('extraction_incomplete'):return False
    if assessment.get('policy')=='bounded-v1' and assessment.get('terminal'):
        # ready only when every requirement received a final verdict: found, not applicable,
        # invalid, or searched to the end. Time-outs, failed screening or validation errors
        # leave the A usable but needs_review.
        return all(r['status'] in ('supported','not_applicable','invalid_requirement')
                   or (r['status'] in ('partial','missing_evidence') and r.get('search_complete'))
                   for r in requirements)
    return all(r['status'] in ('supported','not_applicable') or (r['status'] in ('partial','not_found_in_uploaded_sources') and r.get('scan_complete'))
               for r in requirements)


def publish(db,identifier,token,payload,evidence):
    job=db.get(A,identifier)
    if job is None:return False
    prep=owned_preparation(db,job.owner_id,job.announcement_id,lock=True)
    job=db.scalar(select(A).where(A.id==identifier).with_for_update().execution_options(populate_existing=True))
    if job.status!='running' or job.locked_by!=token:return False
    _,digest=snapshot(db,prep)
    if digest!=job.snapshot_hash:
        job.status='superseded';job.finished_at=now();job.locked_by=None;return False
    from app.services.company_information.payload import valid_embedding,digest as input_digest,span_text,span_embedding_text,is_statement
    valid_versions={x['version_id'] for x in job.snapshot['company']}
    missing=[]
    requirements=list(payload.get('selection_validation',{}).get('requirements',[]))
    requirements.extend(r for r in payload.get('selection_validation',{}).get('screening_unresolved',[]) if r not in requirements)
    for r in requirements:
        if r['status'] not in ('supported','not_applicable'):missing.append(r)
    evidence_ids={sid for unit in payload.get('units',[]) if not is_statement(unit) for sid in unit['source_ids']}
    for position,unit in enumerate(payload.get('units',[])):
        if str(unit['owner_id'])!=str(job.owner_id):raise ValueError('Company information owner mismatch')
        if job.snapshot.get('model') and unit['embedding_model']!=job.snapshot['model']:
            raise ValueError('A embedding model differs from the source snapshot')
        valid_embedding({'model':unit['embedding_model'],'dimensions':unit['dimensions'],'embedding':unit['embedding']},None)
        if input_digest(unit['embedding_text'])!=unit['input_hash']:raise ValueError('Embedding input hash mismatch')
        refs=[evidence[sid] for sid in unit['source_ids']]
        if not refs or any(str(r['owner_id'])!=str(job.owner_id) or str(r['version_id']) not in valid_versions for r in refs):
            raise ValueError('Source reference is outside the fixed upload snapshot')
        if is_statement(unit):
            # A critic-approved statement may only cite evidence units stored in this same A.
            if not set(unit['source_ids'])<=evidence_ids or not unit['body'].strip() or unit['embedding_text']!=unit['body'] \
                    or unit['context']!='\n'.join(r['text'] for r in refs):
                raise ValueError('A statement must cite evidence stored in the same A')
            db.add(Unit(id=uuid4(),document_id=job.id,owner_id=job.owner_id,position=position,
                content=unit['body'],context=unit['context'],embedding_text=unit['embedding_text'],input_hash=unit['input_hash'],
                embedding_model=unit['embedding_model'],dimensions=unit['dimensions'],embedding=unit['embedding'],
                source_refs=refs,requirement_links=unit['requirement_links']))
            continue
        if len(refs)!=1 or unit['body']!=refs[0]['text'] or unit['context']!=refs[0]['context']:
            raise ValueError('A content must equal its original source and context')
        original=db.get(DocumentParagraph,UUID(refs[0]['paragraph_id']))
        # A unit is the whole original paragraph, or exact cited ranges of it.
        spans=[tuple(s) for s in refs[0]['source_spans']] if refs[0].get('source_spans') else None
        if original is not None and spans is not None and any(not 0<=s<e<=len(original.content) for s,e in spans):
            raise ValueError('Cited range lies outside the stored original paragraph')
        expected_body=None if original is None else original.content if spans is None else span_text(original.content,spans)
        if original is None or str(original.version_id)!=str(refs[0]['version_id']) or expected_body!=unit['body'] or original.embedding_text!=unit['context']:
            raise ValueError('Published A does not match the stored original paragraph')
        expected_input=span_embedding_text(original.content,original.embedding_text,spans)
        if unit['embedding_text']!=expected_input:raise ValueError('A vector input differs from the original context')
        source_doc=next((s['document_id'] for s in job.snapshot['company'] if s['version_id']==str(original.version_id)),None)
        if str(refs[0]['document_id'])!=source_doc:raise ValueError('Source document/version mismatch')
        db.add(Unit(id=uuid4(),document_id=job.id,owner_id=job.owner_id,position=position,
            content=unit['body'],context=unit['context'],embedding_text=unit['embedding_text'],input_hash=unit['input_hash'],
            embedding_model=unit['embedding_model'],dimensions=unit['dimensions'],embedding=unit['embedding'],
            source_refs=refs,requirement_links=unit['requirement_links']))
    job.unit_count=len(payload.get('units',[]));job.requirements=requirements;job.missing_information=missing
    failed=bool(payload.get('generation_failure'))
    job.status='failed' if failed else 'ready' if coverage_publishable(payload) else 'needs_review'
    unresolved=[r for r in requirements if r['status'] not in ('supported','not_applicable') and not (r['status'] in ('partial','not_found_in_uploaded_sources') and r.get('scan_complete'))]
    details='; '.join(r.get('requirement',{}).get('title','항목')+': '+r.get('reason','근거 확인 미완료') for r in unresolved[:3])
    job.error_message=payload['generation_failure']['message'] if failed else payload['incomplete_reason']['message'] if payload.get('incomplete_reason') else None if job.status=='ready' else ('회사정보 검증 미완료: '+(details or '요구사항 추출 또는 채택 근거를 확인하지 못했습니다.'))
    job.finished_at=now();job.locked_by=None;job.lease_expires_at=None
    unfinished=[]
    for ref in payload.get('unfinished_sources',[]):
        original=db.get(DocumentParagraph,UUID(ref['paragraph_id']))
        if (str(ref['owner_id'])!=str(job.owner_id) or str(ref['version_id']) not in valid_versions or
            original is None or str(original.version_id)!=str(ref['version_id']) or original.content!=ref['text'] or original.embedding_text!=ref['context']):
            raise ValueError('Incomplete source must match the fixed upload snapshot')
        unfinished.append(ref)
    job.diagnostics={**(job.diagnostics or {}),'stage':job.status,'selection_validation':payload.get('selection_validation',{}),
        'incomplete':bool(payload.get('incomplete')) or failed,'incomplete_reason':payload.get('incomplete_reason'),'generation_failure':payload.get('generation_failure'),'unfinished_sources':unfinished,
        'progress':{'percent':100 if job.status=='ready' else (job.diagnostics or {}).get('progress',{}).get('percent',0) if failed else 100,
                    'label':'오류로 중단 · 미완성 결과 저장' if failed else '회사정보 준비 완료' if job.status=='ready' else '처리 종료 · 근거 확인 필요'}}
    schedule_next_round(db,job,requirements,failed)
    db.flush()
    statuses=('supported','not_applicable','invalid_requirement','partial','missing_evidence',
              'not_found_in_uploaded_sources','budget_exhausted','validation_error','validation_incomplete','screening_unresolved')
    counts={status:sum(record.get('status')==status for record in requirements) for status in statuses}
    counts['other']=sum(record.get('status') not in statuses for record in requirements)
    assessment=payload.get('selection_validation') or {}
    reason=('generation_failed' if failed else 'budget_exhausted' if assessment.get('outcome')=='budget_exhausted'
            else 'incomplete' if payload.get('incomplete') else 'requirements_unresolved' if job.status=='needs_review' else 'completed')
    pending_units=sum(not any(link.get('verification_status')=='verified' for link in unit.get('requirement_links',[]))
                      for unit in payload.get('units',[]))
    unverified_reason=(reason if (pending_units or unfinished) and reason!='completed'
                       else 'no_verified_link' if pending_units
                       else 'unfinished_source' if unfinished else 'none')
    failure=payload.get('generation_failure') or payload.get('incomplete_reason') or {}
    failure_stage,error_type=failure_log_fields(failure)
    budget=assessment.get('budget') or {}
    budget_phase=budget.get('last_limit')
    if budget_phase not in ('screening','repair','rerank','coverage','embedding'):budget_phase=None
    log.info("company_information_publish_prepared job_id=%s status=%s reason=%s unverified_reason=%s failure_stage=%s error_type=%s budget_phase=%s units=%d unverified_units=%d unfinished_sources=%d requirement_status_counts=%s",
             job.id,job.status,reason,unverified_reason,failure_stage,error_type,budget_phase,job.unit_count,pending_units,
             len(unfinished),json.dumps({key:value for key,value in counts.items() if value},sort_keys=True))
    return True


def process_job(identifier,token,session_factory,*,builder=None):
    from app.services.company_information.validation import ValidationPending
    try:
        return _process_job(identifier,token,session_factory,builder=builder)
    except ValidationPending:
        raise
    except Exception as error:
        stage,_=failure_log_fields({'stage':getattr(error,'company_stage',None)})
        frames=[{'file':frame.filename,'line':frame.lineno,'function':frame.name}
                for frame in traceback.extract_tb(error.__traceback__)[-12:]]
        details={'job_id':str(identifier),'reported_stage':stage,'error_type':type(error).__name__,'traceback':frames}
        if isinstance(error,PermissionError):
            details.update(errno=error.errno,winerror=getattr(error,'winerror',None),
                           filename=error.filename,filename2=error.filename2)
        log.error('company_information_job_exception %s',json.dumps(details,ensure_ascii=False,default=str))
        # Use a fresh session after failed SQL/ORM transactions; never resume inference here.
        from app.services.company_information.partial import failed_result
        from app.services.notice_store import storage_root
        with session_factory() as db:
            job=db.get(A,identifier)
            if job is None or job.status!='running' or job.locked_by!=token:return
            output=storage_root()/'company-information'/str(job.owner_id)/str(job.preparation_id)/str(identifier)
            output.mkdir(parents=True,exist_ok=True)
            inputs_path=output/'retrieval-inputs.json'
            inputs=json.loads(inputs_path.read_text(encoding='utf-8')) if inputs_path.exists() else {}
            if inputs.get('snapshot_hash')!=job.snapshot_hash: inputs={}
            if inputs.get('reports') and not inputs.get('corpus'):
                from app.services.company_information.builder import load_corpus
                inputs['corpus']=load_corpus(db.connection(),[UUID(row['document_id']) for row in job.snapshot['company']])
            args=SimpleNamespace(output=output,preview_md=True)
            error.company_stage=(job.diagnostics or {}).get('stage','generation')
            result=failed_result(inputs.get('reports',[]),inputs.get('corpus',[]),args,error)
            evidence=json.loads((output/'evidence.json').read_text(encoding='utf-8'))['sources']
            published=publish(db,identifier,token,result,evidence);db.commit()
            log.info("company_information_publish_committed job_id=%s published=%s",identifier,published)


def _process_job(identifier,token,session_factory,*,builder=None):
    from app.services.company_information.builder import run_chain,load_corpus,load_notice_corpus,model_request,save
    from app.services.company_information.retrieval import hierarchical_compare
    from app.services.summary_embedding import embed_summary
    from app.services.notice_store import storage_root
    from app.services.company_information.progress_logging import emit, operation
    current_percent=0
    def report_progress(stage,completed,total):
        nonlocal current_percent
        stages={'loading':(1,10,'자료 확인'), 'requirements':(10,35,'공고 요구사항 분석'),
            'retrieval':(35,65,'회사자료 검색·선별'), 'validation':(65,90,'근거·부족 정보 확인'), 'storage':(90,99,'임베딩 확인·저장')}
        start,end,label=stages[stage]
        percent=start+int((end-start)*min(1,max(0,completed/max(1,total))))
        current_percent=percent if stage=='validation' else max(current_percent,percent)
        with session_factory() as progress_db:
            detail=getattr(args,'validation_progress',{}) if stage=='validation' else {}
            if not heartbeat(progress_db,identifier,token,stage,{'percent':current_percent,'label':label,'completed':completed,'total':total,**detail}):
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
            # Notice-only outline/screening results are shared by every user of an announcement.
            notice_cache_dir=storage_root()/'company-information'/'_notice',
            chain_max_sections=int(os.getenv('COMPANY_INFORMATION_MAX_SECTIONS','8')),
            generation_context=int(os.getenv('COMPANY_INFORMATION_CONTEXT','8192')),
            bounded_validation=os.getenv('COMPANY_INFORMATION_BOUNDED_VALIDATION','true').lower() in ('1','true','yes'),
            work_max_calls=int(os.getenv('COMPANY_INFORMATION_WORK_MAX_CALLS','30')),
            work_seconds=float(os.getenv('COMPANY_INFORMATION_WORK_SECONDS','300')),
            # Total active-time target of one job (budget.py); 57 of 59 requirements went unverified at 600s on a slow GPU.
            max_wait_seconds=float(os.getenv('COMPANY_INFORMATION_MAX_WAIT_SECONDS','600')),
            rerank_min_seconds=float(os.getenv('COMPANY_INFORMATION_RERANK_MIN_SECONDS','10')),
            generation_attempts=2,preview_md=False,validation_max_calls=int(os.getenv('COMPANY_INFORMATION_VALIDATION_CALLS','12')),
            validation_seconds=float(os.getenv('COMPANY_INFORMATION_VALIDATION_SECONDS','180')),
            request_timeout_seconds=float(os.getenv('COMPANY_INFORMATION_REQUEST_TIMEOUT','45')),
            output=storage_root()/'company-information'/str(owner)/str(prep_id)/str(identifier),validation_manifest=None)
        # Earlier runs of this preparation (same owner): their verified answers are reused,
        # so generating again continues the requirements a time limit left unchecked.
        earlier=db.scalars(select(A.id).where(A.preparation_id==prep_id,A.owner_id==owner,A.id!=identifier)
                           .order_by(A.version.desc()).limit(3)).all()
        args.previous_outputs=[path for path in (storage_root()/'company-information'/str(owner)/str(prep_id)/str(i) for i in earlier) if path.exists()]
        # Reuse this job's immutable, owner/version-scoped inputs on continuation.
        inputs_path=args.output/'retrieval-inputs.json'
        inputs=json.loads(inputs_path.read_text(encoding='utf-8')) if inputs_path.exists() else None
        if inputs and inputs.get('snapshot_hash')==fingerprint and inputs.get('complete',True):
            reports,corpus,notices=inputs['reports'],inputs['corpus'],inputs['notices']
            emit(args,'loading','cache_hit',documents=len(ids))
        else:
            reports=[]
            report_progress('loading',0,len(ids))
            for index,did in enumerate(ids,1):
                with operation(args,'loading',document_index=index,documents_total=len(ids)):
                    reports.append(hierarchical_compare(db.connection(),did,args))
                save(inputs_path,{'snapshot_hash':fingerprint,'complete':False,'reports':reports,'corpus':[],'notices':[]})
                report_progress('loading',index,len(ids))
            for report in reports:report['owner_id']=str(owner)
            corpus=load_corpus(db.connection(),ids);notices=load_notice_corpus(db.connection(),reports)
            from app.services.company_information.builder import select_notice_paragraphs,merge_duplicate_notices
            # The same notice attached in two formats is read once.
            notices=select_notice_paragraphs(db.connection(),merge_duplicate_notices(notices),embed_summary,args)
            save(inputs_path,{'snapshot_hash':fingerprint,'complete':True,'reports':reports,'corpus':corpus,'notices':notices})

    def check(stage):
        with session_factory() as db:
            if not heartbeat(db,identifier,token,stage):raise RuntimeError('회사정보 작업이 취소되거나 대체되었습니다.')
            db.commit()
    def generate(stage,payload,schema):
        check(stage)
        try:return model_request(stage,payload,schema,args)
        except Exception as error:
            error.company_stage=stage
            raise
    def embed(value):
        check('embedding');return embed_summary(value)
    check('selecting_sources')
    (builder or run_chain)(reports,corpus,args,generate=generate,embed=embed,notice_corpus=notices,progress=report_progress)
    report_progress('storage',1,1)
    payload=json.loads((args.output/'company_information.json').read_text(encoding='utf-8'))
    evidence=json.loads((args.output/'evidence.json').read_text(encoding='utf-8'))['sources']
    with operation(args,'database_save',units=len(payload.get('units',[]))):
        with session_factory() as db:
            published=publish(db,identifier,token,payload,evidence);db.commit()
        log.info("company_information_publish_committed job_id=%s published=%s",identifier,published)
        emit(args,'database_save','result',published=published)


def search_units(db,owner,announcement,query_vector,model,limit=5,*,exclude_source_version_id=None):
    """Search units; draft searches exclude the form and count distinct source paragraphs."""
    prep=owned_preparation(db,owner,announcement)
    current,digest=snapshot(db,prep);job=available(db,prep,digest,current)
    if job is None:raise HTTPException(409,'최신 자료로 회사정보 준비를 먼저 완료해 주세요.')
    if not query_vector or any(not math.isfinite(float(x)) for x in query_vector) or not any(query_vector):raise HTTPException(422,'유효하지 않은 검색 벡터입니다.')
    distance=Unit.embedding.cosine_distance(query_vector)
    compatible=db.scalar(select(func.count()).select_from(Unit).where(Unit.document_id==job.id,Unit.owner_id==owner,Unit.embedding_model==model,Unit.dimensions==len(query_vector)))
    if not compatible:raise HTTPException(422,'검색 벡터의 모델·차원이 회사정보 임베딩과 일치하지 않습니다.')
    query=select(Unit,(1-distance).label('similarity')).where(Unit.document_id==job.id,Unit.owner_id==owner,
        Unit.embedding_model==model,Unit.dimensions==len(query_vector)).order_by(distance,Unit.position)
    if exclude_source_version_id is None:
        rows=[(u,score,u.source_refs) for u,score in db.execute(query.limit(limit)).all()]
    else:
        rows=[]
        seen=set()
        result=db.execute(query.execution_options(yield_per=25))
        try:
            for u,score in result:
                refs=[]
                for ref in u.source_refs:
                    paragraph_id=ref.get('paragraph_id')
                    if (not paragraph_id or not ref.get('version_id')
                        or str(ref['version_id'])==str(exclude_source_version_id)
                        or str(paragraph_id) in seen):
                        continue
                    seen.add(str(paragraph_id));refs.append(ref)
                    if len(seen)>=limit:break
                if refs:rows.append((u,score,refs))
                if len(seen)>=limit:break
        finally:
            result.close()
    return {'documentId':str(job.id),'version':job.version,'documentStatus':job.status,
        'reviewRequired':job.status=='needs_review','missingInformation':job.missing_information,
        'items':[{'id':str(u.id),'content':u.content,'context':u.context,'similarity':float(score),
                  'sourceRefs':refs,'requirementLinks':u.requirement_links} for u,score,refs in rows]}


STAGE_LABELS={'loading':'문서·임베딩 데이터 준비','outline':'공고 요구사항 추출','requirements':'공고 요구사항 추출',
    'screening':'요구사항 사전 판정','requirement_check':'요구사항 사전 판정','validation':'근거 판정','coverage':'근거 판정',
    'coverage_check':'근거 판정','evidence_check':'근거 독립 검증','embedding':'검색문 임베딩','retrieval':'회사 원문 검색',
    'assembly':'결과 구성','storage':'결과 저장','generation':'생성','critic':'크리틱 검수'}


def result_view(db,owner,announcement,identifier):
    prep=owned_preparation(db,owner,announcement)
    job=db.scalar(select(A).where(A.id==identifier,A.owner_id==owner,A.preparation_id==prep.id))
    if job is None:raise HTTPException(404,'회사정보 문서를 찾을 수 없습니다.')
    if job.status in ('queued','running'):raise HTTPException(409,'아직 처리 중인 문서입니다.')
    from app.services.company_information.partial import WARNING
    units=db.scalars(select(Unit).where(Unit.document_id==job.id,Unit.owner_id==owner).order_by(Unit.position)).all()
    diagnostic=job.diagnostics or {}
    lines=['# 회사정보 A — 미완성 결과' if job.status in ('failed','needs_review') else '# 회사정보 A']
    if job.status=='failed':
        failure=diagnostic.get('generation_failure') or {}
        stage=STAGE_LABELS.get(failure.get('stage'),failure.get('stage') or '알 수 없는 단계')
        lines.extend(['',f"생성 중 오류로 중단되었습니다 (중단 단계: {stage}, 오류: {failure.get('error_type','알 수 없음')}). "
                      '아래에는 오류 전까지 공고 항목의 근거로 확인된 내용만 담았습니다. 다시 생성하면 확인한 항목은 건너뛰고 이어서 진행합니다.',''])
    elif job.status!='ready':lines.extend(['',diagnostic.get('incomplete_reason',{}).get('message','일부 처리가 완료되지 않은 문서입니다.') if diagnostic.get('incomplete_reason') else '일부 처리가 완료되지 않은 문서입니다.',''])
    from app.services.company_information.report import render_requirements,has_requirement_records,repeated_lines,strip_repeated
    # Page headers/footers are found from each cited document's own repeated lines.
    refs=[ref for unit in units for ref in unit.source_refs]+list(diagnostic.get('unfinished_sources',[]))
    versions={str(ref['version_id']) for ref in refs if ref.get('version_id')}
    repeated=set()
    for version in versions:
        rows=db.execute(select(DocumentParagraph.page_number,DocumentParagraph.content).where(DocumentParagraph.version_id==UUID(version))).all()
        repeated|=repeated_lines([(page,content) for page,content in rows])
    seen=set()
    by_requirement=diagnostic.get('selection_validation',{}).get('policy')=='bounded-v1' and has_requirement_records(job.requirements or [])
    if by_requirement:
        # One section per notice requirement, quoting only the cited lines.
        sources={}
        for ref in refs:sources.setdefault(str(ref.get('paragraph_id')),[]).append(ref)
        lines.extend(render_requirements(job.requirements,sources,repeated))
        seen.update(str(part.get('source_id')) for r in job.requirements for part in r.get('parts',[]))
    shown=0
    for unit in units:
        # Bounded reports already quote the cited lines; other units are shown once.
        if by_requirement and all(str(ref.get('paragraph_id')) in seen for ref in unit.source_refs):continue
        if any(link.get('unit_kind')=='statement' for link in unit.requirement_links):continue  # shown with its requirement
        verified=any(link.get('verification_status')=='verified' for link in unit.requirement_links)
        # Unverified retrieval candidates are kept as data for review, not shown as A content.
        if not verified and job.status=='failed':continue
        body=strip_repeated(unit.content,repeated)
        if not body:continue
        name=unit.source_refs[0].get('document_name','확보한 원문') if unit.source_refs else '확보한 원문'
        lines.extend(['', '## '+name+(' — 검증된 근거' if verified else ' — 미검증 후보'),'',body]);shown+=1
        seen.update(str(ref.get('paragraph_id')) for ref in unit.source_refs)
    if job.status!='failed':
        for ref in diagnostic.get('unfinished_sources',[]):
            body=strip_repeated(ref['text'],repeated)
            if str(ref['paragraph_id']) in seen or not body:continue
            lines.extend(['','## '+ref['document_name']+' — 미검증 후보','',body]);seen.add(str(ref['paragraph_id']));shown+=1
    if not shown and not by_requirement:
        lines.extend(['','오류 전까지 공고 항목의 근거로 확인된 회사 자료가 없습니다.' if job.status=='failed' else '저장된 회사 원문이 없습니다.'])
    return {'id':str(job.id),'status':job.status,'incomplete':job.status!='ready','content':'\n'.join(lines),
            'warning':WARNING if job.status=='failed' else (diagnostic.get('incomplete_reason') or {}).get('message'),'unitCount':job.unit_count,
            'failure':diagnostic.get('generation_failure')}
