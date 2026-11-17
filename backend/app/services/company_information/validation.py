"""Resumable, bounded requirement coverage with independent evidence checks."""
import hashlib
import json
import os
import time


class BudgetExceeded(ValueError):
    pass


class ValidationPending(RuntimeError):
    """A work slice finished; the durable worker should enqueue the remainder."""


def object_schema(fields):
    return {'type':'object','required':list(fields),'additionalProperties':False,'properties':fields}


def requirement_schema(ids):
    return object_schema({'answer_kind':{'type':'string','enum':['applicant_response','company_fact','notice_rule','writing_instruction','heading','unreadable','ambiguous']},'valid':{'type':'boolean'},'question':{'type':'string','maxLength':300},'reason':{'type':'string','maxLength':300},
        'required_parts':{'type':'array','maxItems':max(1,len(ids)),'items':{'type':'string','enum':ids}}})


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


def validate_requirements(requirements, notices, corpus, owner, args, generate, *, candidates=None, progress=None, screen_only=False):
    from app.services.company_information.builder import fitted_batches, validate_shape, request_size, save, outline_options
    start=time.monotonic();calls=0
    maximum=getattr(args,'validation_max_calls',6);seconds=getattr(args,'validation_seconds',90.)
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
    fingerprint=hashlib.sha256(json.dumps(['coverage-v5',str(owner),notices,corpus,
        args.generation_context,generation_model_key()],sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()
    cache={};path=None
    if getattr(args,'output',None):
        path=args.output/'validation-checkpoints'/f'{fingerprint[:24]}.json'
        if path.exists():cache=json.loads(path.read_text(encoding='utf-8'))
    state_path=args.output/'validation-progress'/f'{fingerprint[:24]}.json' if getattr(args,'output',None) else None
    states=json.loads(state_path.read_text(encoding='utf-8')) if state_path and state_path.exists() else {}
    def persist_states():
        if state_path:save(state_path,states)
    def work_done():
        return sum(len(v.get('markers',[]))+v.get('cursor',0)+int(v.get('done',False)) for k in keys for v in [states.get(k,{})])
    def report():
        completed=sum(bool(states.get(k,{}).get('done')) for k in keys)
        args.validation_progress={'completed_requirements':completed,'total_requirements':len(requirements),
            'processed_batches':sum(states.get(k,{}).get('cursor',0) for k in keys),
            'known_batches':sum(states.get(k,{}).get('total_batches',0) for k in keys),
            'completed_work':work_done()}
        if progress:progress('validation',completed,len(requirements))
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
        calls+=1;args.request_timeout_seconds=min(previous_timeout or 30.,remaining)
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
    keys=[hashlib.sha256(json.dumps([{k:v for k,v in item.items() if k!='coverage_status'},
        (candidates or {}).get(requirement_key(item),(candidates or {}).get(item['title'],[]))],sort_keys=True,ensure_ascii=False).encode()).hexdigest() for item in requirements]
    outcomes=[];pending=False
    report()
    try:
        for requirement_index,item in enumerate(requirements):
            state=states.setdefault(keys[requirement_index],{'cursor':0,'markers':[],'done':False})
            record={'requirement':item,'status':'validation_incomplete','parts':[],
                'scanned_source_ids':[],'total_unique_sources':len(sources),'scan_complete':False}
            if state.get('record'):
                record={**state['record'],'requirement':item}
            outcomes.append(record)
            def checkpoint(marker=None,done=False):
                if marker and marker not in state['markers']:state['markers'].append(marker)
                state['record']={k:v for k,v in record.items() if k!='requirement'}
                state['done']=done
                persist_states();report()
            if state.get('done'):continue
            if pending:
                record.update(reason='다음 구간에서 남은 검증을 이어갑니다.',error_code='continuation_pending',continuation_pending=True)
                checkpoint();continue
            quote=item.get('requirement_quote','')
            cited=[notice_map[i] for i in item.get('notice_ids',[]) if i in notice_map]
            if not quote.strip() or not any(quote in t for t in cited) or not any(c.isalpha() for c in quote):
                record.update(status='invalid_requirement',reason='Requirement quotation is not in the cited notice or is uninformative');checkpoint(done=True);continue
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
                verdict=screened or record.get('screened_verdict') or request('requirement_check',{'requirement':clean,'notice_context':[quote],
                    'criteria':[{'id':k,'text':v} for k,v in options.items()]},requirement_schema(list(options)))
                if not verdict['valid'] or verdict['answer_kind'] not in ('applicant_response','company_fact'):
                    record.update(status='not_applicable',reason=verdict['reason']);checkpoint('classified',done=True);continue
                parts=list(dict.fromkeys(options[k] for k in verdict['required_parts']))
                if not verdict['question'].strip() or not parts:raise ValueError('Requirement checker did not return grounded criteria')
                record.update(question=verdict['question'],required_parts=parts,screened_verdict=verdict)
                if screen_only:
                    record['status']='screened';checkpoint('classified',done=True);continue
                checkpoint('classified')
                best={part:{'part':part,'status':'not_found','source_id':'','quote':'','reason':'Not yet checked'} for part in parts}
                ordered=list(dict.fromkeys([p for p in (candidates or {}).get(requirement_key(item),(candidates or {}).get(item['title'],[])) if p in sources]+list(sources)))
                # Quote the source body, not synthetic heading text added to embedding input.
                rows=[{'id':pid,'document':sources[pid]['name'],'text':sources[pid]['content']} for pid in ordered]
                payload=lambda batch:{'question':verdict['question'],'required_parts':parts,'company_sources':batch,'quote_options':outline_options(batch)}
                schema=lambda batch:coverage_schema([r['id'] for r in batch],parts,[q['id'] for q in outline_options(batch)])
                def review_fits(batch):
                    return all(request_size('evidence_check',{'question':verdict['question'],'required_part':part,
                        'proposed_answer':{'part':part,'status':'supported','source_id':row['id'],'quote':row['text'],'reason':'x'*1200},
                        'company_source':row},evidence_schema())<=args.generation_context for row in batch for part in parts)
                batches=fitted_batches('coverage_check',rows,payload,schema,args,extra_fits=review_fits)
                plan_hash=hashlib.sha256(json.dumps([verdict['question'],parts,batches],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                if state.get('plan_hash')!=plan_hash:
                    state.update(plan_hash=plan_hash,cursor=0,checked=0,failed=False,errors=[],best=best)
                    state['markers']=['classified']
                    record.update(parts=[],scanned_source_ids=[])
                best=state.get('best',best);checked=state.get('checked',0);failed=state.get('failed',False);errors=list(state.get('errors',[]))
                state['total_batches']=len(batches)
                checkpoint()
                for batch_index in range(state['cursor'],len(batches)):
                    batch=batches[batch_index]
                    report()
                    try:
                        answer=request('coverage_check',payload(batch),schema(batch))
                        by_part={part:[a for a in answer['answers'] if a['part']==part] for part in parts}
                        if any(len(a)!=1 for a in by_part.values()):raise ValueError('Coverage must assess each part exactly once')
                        checkpoint('coverage:'+str(batch_index))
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
                                checkpoint('evidence:'+str(batch_index)+':'+part)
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
                        state.update(cursor=batch_index+1,checked=checked,best=best,failed=failed,errors=errors)
                        checkpoint()
                        if all(v['status']=='supported' for v in best.values()):break
                    except BudgetExceeded:raise
                    except Exception as error:
                        failed=True;errors.append(str(error))
                        state.update(cursor=batch_index+1,checked=checked,best=best,failed=failed,errors=errors)
                        checkpoint()
                record['scan_complete']=bool(sources) and not failed and checked==len(batches)
                statuses=[v['status'] for v in best.values()]
                if all(s=='supported' for s in statuses):record['status']='supported'
                elif any(s in ('supported','partial') for s in statuses):record['status']='partial'
                elif record['scan_complete']:record['status']='not_found_in_uploaded_sources'
                record.pop('continuation_pending',None);record.pop('reason',None);record.pop('error_code',None)
                if errors:record['reason']='; '.join(dict.fromkeys(errors));record['error_code']='evidence_validation_failed'
                checkpoint(done=True)
            except BudgetExceeded as error:
                pending=True;record.update(reason=str(error),error_code='continuation_pending',continuation_pending=True)
                if record['parts'] and any(p['status']!='not_found' for p in record['parts']):record['status']='partial'
                checkpoint()
            except Exception as error:
                record.update(reason=str(error),error_code='validation_error')
                checkpoint(done=True)
    finally:
        args.validation_deadline=previous_deadline
        args.request_timeout_seconds=previous_timeout
    report()
    valid=[r for r in outcomes if r['status']!='not_applicable']
    ready=bool(valid) and all(r['status']=='supported' for r in valid)
    return {'requirements':outcomes,'ready_for_draft':ready,'continuation_pending':pending,'model_calls':calls,
        'elapsed_seconds':time.monotonic()-start,'max_calls':maximum,'time_budget_seconds':seconds,
        'checkpoint_entries':len(cache),'completed_work':work_done(),'verification_progress':args.validation_progress,'duplicate_source_ids':duplicates,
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
