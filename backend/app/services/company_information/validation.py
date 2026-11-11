"""Resumable, bounded requirement coverage with independent evidence checks."""
import hashlib
import json
import os
import time


class BudgetExceeded(ValueError):
    pass


class ValidationPending(RuntimeError):
    """Legacy interruption signal; A workers terminate without re-enqueueing."""


def object_schema(fields):
    return {'type':'object','required':list(fields),'additionalProperties':False,'properties':fields}


def requirement_schema(ids):
    return object_schema({'answer_kind':{'type':'string','enum':['applicant_response','company_fact','notice_rule','writing_instruction','heading','ambiguous']},'valid':{'type':'boolean'},'question':{'type':'string','maxLength':300},'reason':{'type':'string','maxLength':300},
        'required_parts':{'type':'array','maxItems':6,'items':{'type':'string','enum':ids}}})


def coverage_schema(ids, parts, quote_ids=None):
    return object_schema({'answers':{'type':'array','minItems':1,'maxItems':len(parts),'items':object_schema({
        'part':{'type':'string','enum':parts},'status':{'type':'string','enum':['supported','partial','not_found']},
        'source_id':{'type':'string','enum':['',*ids]},'quote':{'type':'string','enum':['',*quote_ids]} if quote_ids is not None else {'type':'string'},'reason':{'type':'string','maxLength':300}})}})


def evidence_schema():
    return object_schema({**{key:{'type':'boolean'} for key in
        ('answers_question','all_parts_supported','context_preserved')},'reason':{'type':'string','maxLength':300}})


def text_key(value):
    return ' '.join(value.split())


def generation_model_key():
    return os.getenv('COMPANY_INFORMATION_MODEL') or os.getenv('LLM_MODEL_NAME','qwen3:1.7b')


def requirement_key(item):
    return hashlib.sha256(json.dumps([item.get('notice_ids',[]),item.get('requirement_quote',''),item.get('query','')],ensure_ascii=False).encode()).hexdigest()


def validate_requirements(requirements, notices, corpus, owner, args, generate, *, candidates=None, progress=None, screen_only=False, selected_only=False):
    from app.services.company_information.builder import fitted_batches, validate_shape, request_size, save, outline_options
    start=time.monotonic();calls=0
    budget_path=None;budget=None
    if selected_only:
        from datetime import datetime,timezone
        maximum_total=max(0,getattr(args,'validation_max_calls',12))
        seconds_total=max(0.,getattr(args,'validation_seconds',180.))
        if getattr(args,'output',None):
            budget_path=args.output/'candidate-verification-budget.json'
        budget=json.loads(budget_path.read_text(encoding='utf-8')) if budget_path and budget_path.exists() else {
            'calls':0,'started_at':datetime.now(timezone.utc).timestamp(),'limit':maximum_total,'seconds':seconds_total}
        # Persist the initial limits; retries cannot increase this job's allowance.
        maximum_total=min(maximum_total,budget['limit']);seconds_total=min(seconds_total,budget['seconds'])
        if budget_path:save(budget_path,budget)

    maximum=getattr(args,'validation_max_calls',6);seconds=getattr(args,'validation_seconds',90.)
    if selected_only:
        maximum=max(0,maximum_total-budget['calls'])
        seconds=max(0.,seconds_total-(time.time()-budget['started_at']))
    previous_timeout=getattr(args,'request_timeout_seconds',None)
    previous_deadline=getattr(args,'validation_deadline',None)
    args.validation_deadline=start+seconds
    unique={};duplicates=[]
    for row in corpus:
        if str(row['owner_id'])!=str(owner):continue
        key=(str(row['document_id']),text_key(row['content']))
        if key in unique:duplicates.append(str(row['paragraph_id']));continue
        unique[key]=row
    sources={str(r['paragraph_id']):r for r in unique.values()}
    notice_map={str(r['id']):r['text'] for r in notices}
    # Scope cache to recipe, owner, exact notice, company snapshot and model context.
    fingerprint=hashlib.sha256(json.dumps(['selected-candidates-v1' if selected_only else 'coverage-v5',str(owner),notices,corpus,
        args.generation_context,generation_model_key()],sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()
    cache={};path=None
    if getattr(args,'output',None):
        path=args.output/'validation-checkpoints'/f'{fingerprint[:24]}.json'
        if path.exists():cache=json.loads(path.read_text(encoding='utf-8'))
    def persist():
        if path:save(path,cache)
    def request(stage,payload,schema):
        nonlocal calls
        key=hashlib.sha256(json.dumps([stage,payload,schema],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        if key in cache:return cache[key]
        if request_size(stage,payload,schema)>args.generation_context:
            raise ValueError(stage+': question/schema exceeds configured context')
        remaining=seconds-(time.monotonic()-start)
        if calls>=maximum or remaining<=0:raise BudgetExceeded('다음 처리 구간에서 검증을 이어갑니다.')
        calls+=1
        if selected_only:
            budget['calls']+=1
            if budget_path:save(budget_path,budget)
        args.request_timeout_seconds=min(previous_timeout or 30.,remaining)
        try:answer=generate(stage,payload,schema)
        except (TimeoutError,ConnectionError) as error:raise BudgetExceeded('모델 응답 지연으로 다음 처리 구간에서 재시도합니다.') from error
        except Exception as error:
            import httpx
            if isinstance(error,(httpx.TimeoutException,httpx.NetworkError)):
                raise BudgetExceeded('모델 연결 지연으로 다음 처리 구간에서 재시도합니다.') from error
            raise
        validate_shape(answer,schema)
        cache[key]=answer;persist()
        return answer
    outcomes=[];pending=False
    try:
        for requirement_index,item in enumerate(requirements):
            if progress:progress('validation',requirement_index,len(requirements))
            record={'requirement':item,'status':'validation_incomplete','parts':[],
                'scanned_source_ids':[],'total_unique_sources':len(sources),'scan_complete':False}
            outcomes.append(record)
            quote=item.get('requirement_quote','')
            cited=[notice_map[i] for i in item.get('notice_ids',[]) if i in notice_map]
            if not quote.strip() or not any(quote in t for t in cited) or not any(c.isalpha() for c in quote):
                record.update(status='invalid_requirement',reason='Requirement quotation is not in the cited notice or is uninformative');continue
            try:
                # Do not send an entire form/table again: the extracted atomic quote is sufficient.
                clauses=list(dict.fromkeys(line.strip() for line in quote.splitlines() if any(c.isalpha() for c in line)))
                options={f'P{i+1}':line for i,line in enumerate(clauses)}
                clean={'category':item.get('category','applicant_requirement'),'source_quote':quote}
                context=item.get('program_context')
                if context:
                    text=notice_map.get(context.get('notice_id'),'')
                    if not context.get('text') or context['text'] not in text:raise ValueError('Program context is not in the cited notice')
                    clean['program_context']=context
                screened=item.get('_screened_verdict') if item.get('_screened_policy')=='applicant-response-v5' and item.get('_screened_model')==generation_model_key() else None
                verdict=screened or request('requirement_check',{'requirement':clean,'notice_context':[quote],
                    'criteria':[{'id':k,'text':v} for k,v in options.items()]},requirement_schema(list(options)))
                if not verdict['valid'] or verdict['answer_kind'] not in ('applicant_response','company_fact'):
                    record.update(status='not_applicable',reason=verdict['reason']);continue
                parts=list(dict.fromkeys(options[k] for k in verdict['required_parts']))
                if not verdict['question'].strip() or not parts:raise ValueError('Requirement checker did not return grounded criteria')
                record.update(question=verdict['question'],required_parts=parts,screened_verdict=verdict)
                if screen_only:
                    record['status']='screened';continue
                best={part:{'part':part,'status':'not_found','source_id':'','quote':'','reason':'Not yet checked'} for part in parts}
                selected_ids=[p for p in (candidates or {}).get(requirement_key(item),(candidates or {}).get(item['title'],[])) if p in sources]
                ordered=list(dict.fromkeys(selected_ids+([] if selected_only else list(sources))))
                record['search_scope']='selected_candidates' if selected_only else 'all_uploaded_sources'
                record['selected_source_count']=len(ordered)
                # Quote the source body, not synthetic heading text added to embedding input.
                rows=[{'id':pid,'document':sources[pid]['name'],'text':sources[pid]['content']} for pid in ordered]
                payload=lambda batch:{'question':verdict['question'],'required_parts':parts,'company_sources':batch,'quote_options':outline_options(batch)}
                schema=lambda batch:coverage_schema([r['id'] for r in batch],parts,[q['id'] for q in outline_options(batch)])
                def review_fits(batch):
                    return all(request_size('evidence_check',{'question':verdict['question'],'required_part':part,
                        'proposed_answer':{'part':part,'status':'supported','source_id':row['id'],'quote':row['text'],'reason':'x'*1200},
                        'company_source':row},evidence_schema())<=args.generation_context for row in batch for part in parts)
                batches=fitted_batches('coverage_check',rows,payload,schema,args,extra_fits=review_fits)
                checked=0;failed=False;errors=[]
                for batch in batches:
                    try:
                        answer=request('coverage_check',payload(batch),schema(batch))
                        by_part={part:[a for a in answer['answers'] if a['part']==part] for part in parts}
                        if any(len(a)!=1 for a in by_part.values()):raise ValueError('Coverage must assess each part exactly once')
                        quote_options={q['id']:q for q in outline_options(batch)}
                        decisions=[]
                        for part,entries in by_part.items():
                            candidate=dict(entries[0])
                            if candidate['status']!='not_found':
                                selected=quote_options.get(candidate['quote'])
                                if selected is None or selected['source_id']!=candidate['source_id']:raise ValueError('Answer quote option does not belong to the selected source')
                                candidate['quote']=selected['text']
                                source=next((r for r in batch if r['id']==candidate['source_id']),None)
                                if source is None or not candidate['quote'].strip() or candidate['quote'] not in source['text']:
                                    raise ValueError('Answer quotation is not in the selected original source')
                                if not any(c.isalpha() for c in candidate['quote']):raise ValueError('Answer is numbering, not company evidence')
                                # Separate semantic decision. Only the cited contiguous fragment is sent,
                                # with its actual company/document context, never a generated claim.
                                review_payload={'question':verdict['question'],'required_part':part,
                                    'proposed_answer':candidate,'company_source':source}
                                # If a coverage fragment is too long with the extra envelope, split before
                                # coverage so the subsequent evidence check still has room.
                                review=request('evidence_check',review_payload,evidence_schema())
                                if not review['answers_question'] or not review['context_preserved']:
                                    candidate.update(status='not_found',source_id='',quote='',reason=review['reason'])
                                elif not review['all_parts_supported']:candidate.update(status='partial',reason=review['reason'])
                                candidate['independent_check']=review
                            decisions.append(candidate)
                        for candidate in decisions:
                            part=candidate['part'];priority={'not_found':0,'partial':1,'supported':2}
                            if priority[candidate['status']]>=priority[best[part]['status']]:best[part]=candidate
                        checked+=1
                        record['scanned_source_ids']=list(dict.fromkeys(record['scanned_source_ids']+[r['id'] for r in batch]))
                        record['parts']=list(best.values())
                        if all(v['status']=='supported' for v in best.values()):break
                    except BudgetExceeded:raise
                    except Exception as error:
                        failed=True;errors.append(str(error))
                record['scan_complete']=bool(ordered) and not failed and checked==len(batches)
                statuses=[v['status'] for v in best.values()]
                if all(s=='supported' for s in statuses):record['status']='supported'
                elif any(s in ('supported','partial') for s in statuses):record['status']='partial'
                elif record['scan_complete']:record['status']='not_found_in_selected_sources' if selected_only else 'not_found_in_uploaded_sources'
                if errors:record['reason']='; '.join(dict.fromkeys(errors));record['error_code']='evidence_validation_failed'
            except BudgetExceeded as error:
                pending=True;record.update(reason='검증 한도에 도달하여 후보로 보관합니다.' if selected_only else str(error),error_code='verification_limit' if selected_only else 'continuation_pending',continuation_pending=not selected_only)
                if record['parts'] and any(p['status']!='not_found' for p in record['parts']):record['status']='partial'
            except Exception as error:
                record.update(reason=str(error),error_code='validation_error')
    finally:
        args.validation_deadline=previous_deadline
        args.request_timeout_seconds=previous_timeout
    if progress:progress('validation',sum(r['status'] in ('supported','not_applicable','screened') or r['scan_complete'] for r in outcomes),len(requirements))
    valid=[r for r in outcomes if r['status']!='not_applicable']
    ready=bool(valid) and all(r['status']=='supported' for r in valid)
    return {'requirements':outcomes,'ready_for_draft':ready,'continuation_pending':pending and not selected_only,'verification_limit_reached':pending if selected_only else False,'model_calls':calls,
        'total_verification_calls':budget['calls'] if selected_only else calls,
        'elapsed_seconds':time.monotonic()-start,'max_calls':maximum,'time_budget_seconds':seconds,
        'checkpoint_entries':len(cache),'duplicate_source_ids':duplicates,
        'judgment_limit':'Two model judgments with exact source quotes; not independent fact validation.'}

def audit_snapshot(path,args):
    from app.services.company_information.builder import model_request,save
    outlines=json.loads((path/'outline.json').read_text(encoding='utf-8'))
    notices=json.loads((path/'notice_corpus.json').read_text(encoding='utf-8'))
    corpus=json.loads((path/'paragraph_corpus.json').read_text(encoding='utf-8'))
    args.output.mkdir(parents=True,exist_ok=True)
    result=[]
    for outline in outlines[:1]:
        requirements=outline['sections'][:args.audit_limit]
        result.append(validate_requirements(requirements,notices,corpus,outline['owner_id'],args,
            lambda stage,payload,schema:model_request(stage,payload,schema,args)))
    save(args.output/'coverage_audit.json',{'scope':'limited_requirement_audit', 'entire_A_approved':False, 'audits':result})
    print(f'짧은 검증 결과: {args.output / "coverage_audit.json"}',flush=True)
