"""Materialize an explicitly incomplete result using only already available sources."""
import json
from .payload import build_source_payload, export_payload

WARNING = '오류로 인해 완성되지 않은 문서입니다. 오류 발생 전까지 확보한 자료이며, 미검증 후보가 포함될 수 있습니다.'

BUDGET_WARNING = '검증 예산 한도에 도달하여 완성되지 않은 문서입니다. 확보한 후보 원문을 보존했으며, 미검증 내용을 완료 근거로 사용할 수 없습니다.'


def preserved_result(reports, corpus, args, error, *, existing=None, state=None, budget_stop=False):
    from .builder import save
    if state is None:
        path=args.output/'bounded-state.json'
        try:state=json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'owners':{}}
        except (ValueError,OSError):state={'owners':{}}
    authorized={str(r['owner_id']) for d in reports for r in d.get('paragraph_matches',[])} | {str(d['owner_id']) for d in reports if d.get('owner_id')}
    canonical={(str(r['owner_id']),str(r['paragraph_id'])):r for r in corpus if str(r['owner_id']) in authorized}
    verified=[]; candidates={}
    def retain(owner,pid):
        row=canonical.get((str(owner),str(pid)))
        if row:candidates[(str(owner),str(pid))]=row
        return row
    for report in reports:
        for match in report.get('paragraph_matches',[]):retain(match['owner_id'],match['company_paragraph_id'])
    for owner,owned in state.get('owners',{}).items():
        if owner not in authorized:continue
        for task in owned.get('tasks',{}).values():
            for hit in task.get('candidates',[])+task.get('previous_candidates',[]):retain(owner,hit['paragraph_id'])
            critic=task.get('critic') or {}
            for part in task.get('best',{}).values():
                row=retain(owner,part['source_id'])
                # Only evidence the critic agent reviewed and accepted counts as verified.
                if row and part.get('quote','').strip() and part['quote'] in row['content'] and critic.get('done') \
                        and not critic.get('error') and part['part'] not in critic.get('rejected_parts',[]):
                    verified.append({'owner_id':owner,'title':task.get('question','확보한 근거'),'requirement':{'coverage_status':'partial'},
                        'source_hits':[{**row,'relevance_review':{'relevance':'direct' if part['status']=='supported' else 'partial','reason':part['reason'],'answer_quote':part['quote']}}]})
    def no_inference(text):raise ValueError('Incomplete output preserves existing embeddings only')
    if existing is None:
        payload,evidence,_=build_source_payload(verified,corpus,reports,no_inference,expected=state.get('expected'))
    else:
        payload,evidence=existing
    kept={(str(ref['owner_id']),str(ref['paragraph_id'])) for ref in evidence.values()}
    fallback=[{'owner_id':owner,'title':'미검증 검색 후보','requirement':{'coverage_status':'incomplete'},
               'source_hits':[{**row,'relevance_review':{'relevance':'partial','reason':'Generation stopped before verification'}}]}
              for (owner,pid),row in candidates.items() if (owner,pid) not in kept]
    extra,refs,_=build_source_payload(fallback,corpus,reports,no_inference,expected=state.get('expected'))
    for unit in extra['units']:
        for link in unit['requirement_links']:link['verification_status']='pending'
    payload['units'].extend(extra['units']);evidence.update(refs)
    payload['documents']=list({row['id']:row for row in payload.get('documents',[])+extra.get('documents',[])}.values())
    # Text still survives if a canonical vector cannot be reused safely.
    payload['unfinished_sources']=[{'owner_id':owner,'paragraph_id':pid,'text':row['content'],'context':row['embedding_text'],
        'document_id':str(row['document_id']),'version_id':str(row['version_id']),'document_name':row['name'],
        'page_number':row['page_number'],'verification_status':'pending'} for (owner,pid),row in candidates.items() if (owner,pid) not in kept]
    failure={'stage':getattr(error,'company_stage','generation'),'error_type':getattr(error,'company_error_type',type(error).__name__),
             'message':BUDGET_WARNING if budget_stop else WARNING}
    payload['incomplete_reason' if budget_stop else 'generation_failure']=failure
    payload['incomplete']=True;payload['warning']=failure['message']
    assessment=payload.setdefault('selection_validation',{'requirements':[]})
    assessment.update(ready_for_draft=False,terminal=True,outcome='budget_exhausted' if budget_stop else 'failed')
    reviews=[{'reason':'budget_exhausted' if budget_stop else 'generation_failed',**failure}]
    save(args.output/'chain_status.json',{'status':'needs_review' if budget_stop else 'failed',**failure})
    result=export_payload(args.output,payload,evidence,reviews,state='incomplete' if budget_stop else 'failed',preview=True)
    from .progress_logging import emit
    emit(args,'storage','incomplete_result_saved' if budget_stop else 'failed_result_saved',failure_stage=failure['stage'],error_type=failure['error_type'],units=len(payload['units']))
    return result


def failed_result(reports,corpus,args,error,**kwargs):
    return preserved_result(reports,corpus,args,error,**kwargs)


def budget_result(reports,corpus,args,error,**kwargs):
    return preserved_result(reports,corpus,args,error,budget_stop=True,**kwargs)
