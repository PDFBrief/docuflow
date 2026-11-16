"""Candidate-limited A assembly. Exhausted checks are results, never continuations."""
import hashlib
import json
import time
from pathlib import Path
from collections import deque
from .budget import WorkBudget, BudgetLimit
from .validation import coverage_schema, evidence_schema, generation_model_key
import httpx

# Model-server/transport failures invalidate a run; malformed model answers do not.
INFRASTRUCTURE_ERRORS = (httpx.TransportError, httpx.HTTPStatusError, TimeoutError, ConnectionError)
INFRASTRUCTURE_ERROR_NAMES = {'ReadTimeout', 'WriteTimeout', 'ConnectTimeout', 'PoolTimeout', 'TimeoutException',
                              'ConnectError', 'ReadError', 'WriteError', 'RemoteProtocolError', 'NetworkError',
                              'HTTPStatusError', 'TimeoutError', 'ConnectionError'}


OUTLINE_CACHE_VERSION = 'notice-outline-v1'


def notice_outline_path(args, scoped):
    """Shared outline result: depends only on notice text, model, prompt and settings."""
    directory = getattr(args, 'notice_cache_dir', None)
    if directory is None:
        return None
    from .builder import request_system, estimate_tokens
    key = hashlib.sha256(json.dumps([OUTLINE_CACHE_VERSION, [[str(r['id']), r['text']] for r in scoped],
        generation_model_key(), args.generation_context, args.chain_max_sections, request_system('outline'),
        estimate_tokens('가')], ensure_ascii=False).encode()).hexdigest()
    return Path(directory) / 'outline' / (key + '.json')


def prioritize_requirements(requirements, scoped):
    """Merge identical quotes and screen fully read attachments' requirements first."""
    selection = {str(row['id']): row.get('selection', 'full') for row in scoped}
    merged, seen = [], {}
    for item in requirements:
        key = ' '.join(item['requirement_quote'].split())
        if key in seen:
            seen[key].setdefault('duplicate_source_refs', []).append(
                {'notice_id': item['notice_ids'][0], 'quote': item['requirement_quote']})
            continue
        seen[key] = item; merged.append(item)
    # Stable: original order is kept inside each group.
    return sorted(merged, key=lambda item: selection.get(str(item['notice_ids'][0]), 'full') != 'full')


def run_bounded_chain(reports, corpus, args, *, generate, embed, notice_corpus, progress=None):
    try:
        return _run_bounded_chain(reports,corpus,args,generate=generate,embed=embed,notice_corpus=notice_corpus,progress=progress)
    except Exception as error:
        from .partial import failed_result
        return failed_result(reports,corpus,args,error,state={'owners':{}} if 'Bounded A input changed' in str(error) else None)


def _run_bounded_chain(reports, corpus, args, *, generate, embed, notice_corpus, progress=None):
    from .builder import (extract_requirements, save, search, reference, fitted_batches,
                          outline_options, request_size, rerank_candidates)
    from .screening import screen_requirements
    from .progress_logging import emit, operation
    from .payload import build_source_payload, export_payload
    args.output.mkdir(parents=True, exist_ok=True)
    owners = sorted({str(r['owner_id']) for d in reports for r in d.get('paragraph_matches',[])} |
                    {str(d['owner_id']) for d in reports if d.get('owner_id')})
    if not owners:
        raise ValueError('No authorized upload owner in retrieval reports')
    signature = hashlib.sha256(json.dumps([reports, corpus, notice_corpus, generation_model_key(),
        args.generation_context], sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    state_path = args.output / 'bounded-state.json'
    state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {'signature': signature, 'owners': {}}
    if state['signature'] != signature:
        raise ValueError('Bounded A input changed; use a new job output directory')
    save(args.output/'notice_corpus.json', notice_corpus)
    save(args.output/'paragraph_corpus.json', corpus)
    reviews = []
    generation_errors=state.setdefault('generation_errors',[])
    callback=progress
    budget=None
    def progress(stage,completed,total):
        fields={'completed':completed,'total':total}
        if budget is not None: fields.update(budget.log_fields('screening' if stage=='requirements' else 'coverage'))
        else: fields.update(budget_seconds_remaining=None, note='요구사항 추출은 시간 한도 제외; 완료 예상 시간이 아닙니다.')
        emit(args,stage,'progress',**fields)
        if callback: callback(stage,completed,total)
    # Extraction always visits every notice batch; the downstream allowance cannot cut it off.
    for owner in owners:
        owned = state['owners'].setdefault(owner, {})
        versions={str(r['notice_version_id']) for d in reports for r in d.get('paragraph_matches',[]) if str(r['owner_id'])==owner}
        documents={str(r['document_id']) for r in corpus if str(r['owner_id'])==owner}
        announcements={str(d['announcement_id']) for d in reports if d.get('announcement_id') and
                       (str(d.get('document_id')) in documents or any(str(r['owner_id'])==owner for r in d.get('paragraph_matches',[])))}
        scoped=[row for row in notice_corpus if str(row.get('announcement_id','')) in announcements or
                (not row.get('announcement_id') and str(row.get('version_id')) in versions)]
        if not scoped:
            raise ValueError('No authorized notice sources for upload owner')
        owned['notice_ids']=[str(row['id']) for row in scoped]
        if 'requirements' not in owned:
            started=time.monotonic(); invocations=[]
            def extract_generate(stage,payload,schema):
                invocations.append(stage)
                with operation(args,stage,timeout=(getattr(args,'request_timeout_seconds',None) * getattr(args,'generation_attempts',2)) if getattr(args,'request_timeout_seconds',None) else None,
                               max_attempts=getattr(args,'generation_attempts',2),notice_fragments=len(payload.get('announcement_sources',[])),budget_exempt=True):
                    try:return generate(stage,payload,schema)
                    except Exception as error:
                        error.company_stage=stage
                        raise
            shared = notice_outline_path(args, scoped)
            if shared is not None and shared.exists():
                cached = json.loads(shared.read_text(encoding='utf-8'))
                requirements, reviews[:] = cached['requirements'], cached['extraction_reviews']
                emit(args,'outline','shared_cache_hit',requirements=len(requirements),budget_exempt=True)
            else:
                requirements = prioritize_requirements(
                    extract_requirements(scoped, args, extract_generate, reviews, progress), scoped)
                if shared is not None:
                    save(shared, {'requirements': requirements, 'extraction_reviews': list(reviews)})
            owned['requirements'] = requirements
            owned['extraction_metrics']={'elapsed_seconds':time.monotonic()-started,'invocations':len(invocations),
                                         'note':'Includes cached responses; excluded from downstream work budget'}
            owned['extraction_reviews'] = list(reviews)
            save(state_path, state)
            emit(args,'outline','extraction_summary',requirements=len(owned['requirements']),**owned['extraction_metrics'])
        else:
            emit(args,'outline','cache_hit',requirements=len(owned['requirements']),budget_exempt=True)
    budget = WorkBudget(args)
    emit(args,'validation','budget_started',**budget.log_fields('coverage'))
    checked = lambda stage, payload, schema: budget.request(generate, stage, payload, schema)
    records, sections, queries = [], [], []
    def bounded_embed(text):
        from app.services.summary_embedding import embedding_timeout
        key=hashlib.sha256(text.encode()).hexdigest()
        path=args.output/'bounded-query-cache'/(key+'.json')
        if path.exists():
            emit(args,'embedding','cache_hit',**budget.log_fields('coverage'))
            return json.loads(path.read_text(encoding='utf-8'))
        remaining=budget.remaining('coverage')[1]
        if remaining<=0: raise BudgetLimit('검색 처리 시간 한도에 도달했습니다.')
        budget.save()
        try:
            with operation(args,'embedding',snapshot=lambda:budget.log_fields('coverage'),timeout=min(45.,remaining)):
                with embedding_timeout(min(45.,remaining)):
                    value=embed(text)
            save(path,value)
            return value
        finally:
            budget.save()
    try:
        for owner in owners:
            owned = state['owners'][owner]
            reviews.extend(owned.get('extraction_reviews', []))
            if 'screened' not in owned:
                old_calls, old_seconds = getattr(args, 'validation_max_calls', 6), getattr(args, 'validation_seconds', 90.)
                args.validation_max_calls = max(1, len(owned['requirements']) * 3)
                args.validation_seconds = max(1., budget.remaining('screening')[1])
                try:
                    screened = screen_requirements(owned['requirements'], [r for r in notice_corpus if str(r['id']) in owned['notice_ids']], owner, args, checked, progress)
                finally:
                    args.validation_max_calls, args.validation_seconds = old_calls, old_seconds
                for item in screened['requirements']:
                    if item['status'] not in ('screened', 'not_applicable', 'budget_exhausted'):
                        item.update(status='screening_unresolved', reason=item.get('reason', '사전 판정 한도로 확인하지 못했습니다.'))
                owned['screened'] = screened['requirements']
                save(state_path, state)
            for index, item in enumerate(owned['screened']):
                requirement = item['requirement']
                if item['status'] != 'screened':
                    records.append({**{k:item[k] for k in ('budget_stop','blocked_stage','initial_error') if k in item},
                                    'requirement': requirement, 'status': item['status'], 'parts': [],
                                    'reason': item.get('reason', ''), 'scan_complete': False})
                    continue
                task = owned.setdefault('tasks', {}).setdefault(str(index), {'cursor': 0, 'best': {}, 'pending': [], 'extra_searched': False, 'done': False})
                section = {'owner_id': owner, 'title': requirement['title'], 'requirement': requirement, 'source_hits': [], 'evidence': [], 'accepted': []}
                if 'candidates' not in task:
                    query = item['question']
                    try:
                        vector = bounded_embed(query)
                    except Exception as error:
                        if not isinstance(error,BudgetLimit):generation_errors.append({'stage':'embedding','error_type':type(error).__name__})
                        records.append({'requirement': requirement, 'status': 'budget_exhausted' if isinstance(error,BudgetLimit) else 'validation_error',
                                        'parts': [], 'reason': str(error), 'scan_complete': False})
                        continue
                    queries.append({'owner_id': owner, 'query': query, **vector})
                    expected=state.setdefault('expected', {'model':vector['model'],'dimensions':vector['dimensions']})
                    if expected != {'model':vector['model'],'dimensions':vector['dimensions']}:
                        raise ValueError('Query embedding model/dimensions changed during A generation')
                    hits = [{**hit, 'rrf_score':1/(60+rank)} for rank,hit in enumerate(search(corpus, owner, vector, 6),1)]
                    # De-duplicate overlap-equivalent original paragraphs, preserving rank.
                    seen = set(); candidates = []
                    for hit in hits:
                        key = ' '.join(hit['content'].split())
                        if key not in seen:
                            candidates.append(hit); seen.add(key)
                    task.update(candidates=candidates[:6], question=query, required_parts=item['required_parts'],
                                initial_source_ids=[str(r['paragraph_id']) for r in candidates[:6]])
                    save(state_path, state)
                    emit(args,'retrieval','candidates_selected',requirement_index=index+1,requirements_total=len(owned['screened']),
                         candidates=len(task['candidates']),**budget.log_fields('coverage'))
                from .reranking import rerank
                task['candidates'],ranked=rerank(task['candidates'],requirement,args,budget,generate,
                    state=task.setdefault('rerank',{}),persist=lambda:save(state_path,state))
                save(state_path,state)
                if ranked['status']=='failed' and any(e.get('type') in INFRASTRUCTURE_ERROR_NAMES for e in ranked.get('errors',[])):
                    failure={'stage':'rerank','error_type':(ranked.get('errors') or [{'type':'InterruptedRerank'}])[-1]['type'],
                             'requirement_index':index,'owner_id':owner}
                    if failure not in generation_errors:generation_errors.append(failure)
                section['_task'] = task
                sections.append(section)
        save(args.output/'query_embeddings.json', queries)
        queue = deque(sections)
        if progress: progress('validation', sum(s['_task']['done'] for s in sections), len(sections))
        while queue:
            section = queue.popleft(); task = section['_task']
            if task['done']:
                continue
            question, parts = task['question'], task['required_parts']
            blocked = False
            try:
                if task['pending']:
                    decision, source = task['pending'][0]
                    review = checked('evidence_check', {'question': question, 'required_part': decision['part'],
                        'proposed_answer': decision, 'company_source': source}, evidence_schema())
                    task['pending'].pop(0)
                    if review['answers_question'] and review['context_preserved']:
                        decision['independent_check'] = review
                        if not review['all_parts_supported']: decision['status'] = 'partial'
                        old = task['best'].get(decision['part'])
                        if old is None or decision['status'] == 'supported': task['best'][decision['part']] = decision
                else:
                    rows = [{'id': str(r['paragraph_id']), 'document': r['name'], 'text': r['content']} for r in task['candidates']]
                    payload = lambda batch: {'question': question, 'required_parts': parts, 'company_sources': batch, 'quote_options': outline_options(batch)}
                    schema = lambda batch: coverage_schema([r['id'] for r in batch], parts, [q['id'] for q in outline_options(batch)])
                    def review_fits(batch):
                        return all(request_size('evidence_check', {'question': question, 'required_part': part,
                            'proposed_answer': {'part': part, 'status': 'supported', 'source_id': row['id'], 'quote': row['text'], 'reason': 'x'*1200},
                            'company_source': row}, evidence_schema()) <= args.generation_context for row in batch for part in parts)
                    batches = fitted_batches('coverage_check', rows, payload, schema, args, extra_fits=review_fits)
                    if task['cursor'] >= len(batches):
                        if not task['extra_searched']:
                            task['extra_searched'] = True
                            extra_query = section['requirement']['title'] + ' ' + section['requirement']['requirement_quote']
                            vector = bounded_embed(extra_query)
                            already = {str(r['paragraph_id']) for r in task['candidates']}
                            texts = {' '.join(r['content'].split()) for r in task['candidates']}
                            extra = []
                            for hit in search(corpus, section['owner_id'], vector, 9):
                                key = ' '.join(hit['content'].split())
                                if str(hit['paragraph_id']) not in already and key not in texts:
                                    extra.append(hit); texts.add(key)
                                if len(extra) == 3: break
                            emit(args,'retrieval','additional_search',new_candidates=len(extra),searches_used=1,searches_limit=1,**budget.log_fields('coverage'))
                            # Separate round avoids re-batching or rechecking initial fragments.
                            task['previous_candidates'] = task['candidates']
                            task['candidates'] = extra; task['cursor'] = 0
                            save(state_path, state)
                            queue.append(section)
                            continue
                        task['done'] = True
                        save(state_path, state)
                        continue
                    batch = batches[task['cursor']]
                    answer = checked('coverage_check', payload(batch), schema(batch))
                    options = {q['id']: q for q in outline_options(batch)}
                    seen_parts = set()
                    for decision in answer['answers']:
                        # A malformed model decision is corrected or discarded for this
                        # requirement only; it must never fail the whole A.
                        # Missing parts stay unanswered (same as not_found); duplicates keep the first.
                        if decision['part'] not in parts or decision['part'] in seen_parts:
                            task.setdefault('discarded', []).append({'part': decision['part'], 'reason': 'unknown_or_duplicate_part'})
                            continue
                        seen_parts.add(decision['part'])
                        if decision['status'] == 'not_found': continue
                        quote = options.get(decision['quote'])
                        if not quote:
                            task.setdefault('discarded', []).append({'part': decision['part'], 'reason': 'unknown_quote'})
                            continue
                        if quote['source_id'] != decision['source_id']:
                            # The quote ID is an exact span of one real source: cite that source.
                            # evidence_check below still verifies it independently against it.
                            task.setdefault('discarded', []).append({'part': decision['part'], 'reason': 'source_id_corrected',
                                                                     'model_source_id': decision['source_id']})
                            decision = {**decision, 'source_id': quote['source_id']}
                        source = next(r for r in batch if r['id'] == decision['source_id'])
                        decision = {**decision, 'quote': quote['text']}
                        task['pending'].append([decision, source])
                    task['cursor'] += 1
                    # One independent check per turn prevents one requirement consuming all reviews.
                    if task['pending']: queue.appendleft(section)
                if all(task['best'].get(part, {}).get('status') == 'supported' for part in parts):
                    task['done'] = True; task['pending'] = []
            except BudgetLimit:
                blocked = True
            except Exception as error:
                task['error'] = str(error); task['done'] = True
                # A bad model answer is recorded as this requirement's validation_error.
                # Only model-server/transport failures make the whole run unreliable.
                if isinstance(error, INFRASTRUCTURE_ERRORS):
                    generation_errors.append({'stage':'validation','error_type':type(error).__name__})
            save(state_path, state)
            if progress: progress('validation', sum(s['_task']['done'] for s in sections), len(sections))
            if not task['done'] and not blocked and (not queue or queue[0] is not section): queue.append(section)
        for section in sections:
            task = section.pop('_task')
            section['_rerank_status']=task.get('rerank',{}).get('status','skipped')
            parts = list(task['best'].values())
            supported = all(task['best'].get(p, {}).get('status') == 'supported' for p in task['required_parts'])
            status = 'supported' if supported else 'validation_error' if task.get('error') else 'partial' if parts else 'missing_evidence' if task['done'] else 'budget_exhausted'
            record = {'requirement': section['requirement'], 'status': status, 'parts': parts, 'scan_complete': False,
                      'search_complete': task['done'], 'additional_searches': int(task['extra_searched']),
                      'reason': task.get('error') or ('' if supported else '허용된 검색·검증 범위 안에서 충분한 근거를 확인하지 못했습니다.'),
                      'scope': 'retrieved_candidates_only'}
            records.append(record)
            for part in parts:
                source = next(r for r in corpus if str(r['owner_id']) == section['owner_id'] and str(r['paragraph_id']) == part['source_id'])
                section['source_hits'].append({**source, 'relevance_review': {'relevance': 'direct' if part['status']=='supported' else 'partial', 'reason': part['reason'], 'answer_quote': part['quote']}})
            section['coverage'] = record
            section['requirement']['coverage_status'] = status
            section['evidence'] = [reference(hit) for hit in section['source_hits']]
        expected = state.get('expected')
        payload, evidence, errors = build_source_payload(sections, corpus, reports, bounded_embed, expected=expected)
        payload['selection_validation'] = {'policy': 'bounded-v1', 'terminal': True,
            'requirements': records, 'ready_for_draft': bool(records) and all(r['status'] in ('supported','not_applicable') for r in records) and all(s.get('_rerank_status') in ('completed','not_applicable') for s in sections),
            'screening_unresolved': [r for r in records if r['status']=='screening_unresolved'],
            'extraction_incomplete': any(r.get('reason') in ('notice_paragraphs_exceed_context','requirement_quote_not_in_notice') for r in reviews),
            'continuation_pending': False, 'budget': budget.data,
            'rerank_complete':all(s['_rerank_status'] in ('completed','not_applicable') for s in sections),
            'rerank_results':[{'status':s['_rerank_status'],'topic':s['title']} for s in sections],
            'outcome': 'completed' if payload['units'] and records and all(r['status'] in ('supported','not_applicable') for r in records) else 'partial' if payload['units'] else 'needs_input'}
        reviews.extend(errors)
        if errors:generation_errors.append({'stage':'assembly','error_type':'InvalidSourceOrEmbedding'})
        reviews.extend({'reason': 'bounded_requirement_unresolved', 'coverage': r} for r in records if r['status'] not in ('supported','not_applicable'))
        save(args.output/'requirement_coverage.json', records)
        save(args.output/'bounded-state.json', state)
        if generation_errors:
            from .partial import failed_result
            error=RuntimeError('Document generation did not complete');error.company_stage=generation_errors[0]['stage']
            error.company_error_type=generation_errors[0]['error_type']
            return failed_result(reports,corpus,args,error,existing=(payload,evidence),state=state)
        if not payload['units'] and any(r['status']=='budget_exhausted' for r in records):
            from .partial import budget_result
            error=BudgetLimit('검증 예산 한도에 도달했습니다.',phase=budget.data.get('last_limit','coverage'))
            error.company_stage=error.phase
            return budget_result(reports,corpus,args,error,existing=(payload,evidence),state=state)
        with operation(args,'storage',snapshot=lambda:budget.log_fields('coverage')):
            result = export_payload(args.output, payload, evidence, reviews, state='completed_with_review_items' if reviews else 'completed', preview=getattr(args,'preview_md',False))
        emit(args,'storage','result',units=len(payload['units']),requirements=len(records),
             verified_requirements=sum(r['status']=='supported' for r in records),
             review_requirements=sum(r['status'] not in ('supported','not_applicable') for r in records),
             outcome=payload['selection_validation']['outcome'],**budget.log_fields('coverage'))
        return result
    finally:
        budget.save()
