"""Candidate-limited A assembly. Exhausted checks are results, never continuations."""
import hashlib
import json
import time
from pathlib import Path
from .budget import WorkBudget, BudgetLimit
from .validation import coverage_schema, evidence_schema, generation_model_key
import httpx

# Model-server/transport failures invalidate a run; malformed model answers do not.
SCREEN_CHUNK = 4  # requirements screened together, then verified before the next chunk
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


def evidence_batch_payload(question, group):
    return {'question': question, 'checks': [
        {'id': f'C{i+1}', 'required_part': decision['part'], 'proposed_answer': decision, 'company_source': source}
        for i, (decision, source) in enumerate(group)]}


def evidence_batch_schema(count):
    from .validation import object_schema
    verdict = evidence_schema()['properties']
    return object_schema({'judgments': {'type': 'array', 'minItems': count, 'maxItems': count, 'items': object_schema(
        {'id': {'type': 'string', 'enum': [f'C{i+1}' for i in range(count)]}, **verdict})}})


def fit_evidence_group(question, pending, args):
    """The longest prefix of pending answers whose joint review fits the model context."""
    from .builder import request_size
    group = [pending[0]]
    for item in pending[1:]:
        trial = group + [item]
        if request_size('evidence_check_batch', evidence_batch_payload(question, trial),
                        evidence_batch_schema(len(trial))) > args.generation_context:
            break
        group = trial
    return group


def merge_by_source(requirements, scoped, args):
    """Merge requirements quoted from the same notice paragraph into one requirement.

    A form table or one notice paragraph yields many one-line requirements (company
    name, revenue, buyers ...). They describe one topic, so they become one requirement
    whose quote spans them; screening then selects each line as a part to verify, and
    one coverage request checks all of them. Only the paragraph structure decides this:
    no topic keywords. A merge is kept only while its screening request still fits the
    model context; otherwise a new group starts.
    """
    from .builder import request_size
    from .validation import requirement_schema
    texts = {str(row['id']): row['text'] for row in scoped}
    def fits(source_id, start, end):
        text = texts[source_id]; span = text[start:end]
        lines = list(dict.fromkeys(l.strip() for l in span.splitlines() if any(c.isalpha() for c in l)))
        payload = {'requirement': {'category': 'applicant_requirement', 'source_quote': span},
                   'notice_context': [{'notice_id': source_id, 'text': text[max(0, start-200):end+200]}],
                   'criteria': [{'id': f'P{i+1}', 'text': line} for i, line in enumerate(lines)]}
        return request_size('requirement_check', payload, requirement_schema([f'P{i+1}' for i in range(len(lines))])) <= args.generation_context
    groups, order = {}, []
    for item in requirements:
        source_id = str(item['notice_ids'][0])
        text = texts.get(source_id)
        start = text.find(item['requirement_quote']) if text is not None else -1
        if start < 0:
            order.append(('single', item)); continue
        if source_id not in groups:
            groups[source_id] = []; order.append(('group', source_id))
        groups[source_id].append((start, start + len(item['requirement_quote']), item))
    merged = []
    for kind, value in order:
        if kind == 'single':
            merged.append(value); continue
        members = sorted(groups[value], key=lambda m: m[0])
        clusters = [[members[0]]]
        for member in members[1:]:
            current = clusters[-1]
            start, end = current[0][0], max(m[1] for m in current + [member])
            if fits(value, start, end): current.append(member)
            else: clusters.append([member])
        for cluster in clusters:
            if len(cluster) == 1:
                merged.append(cluster[0][2]); continue
            first = cluster[0][2]
            start, end = cluster[0][0], max(m[1] for m in cluster)
            titles = list(dict.fromkeys(m[2]['title'] for m in cluster))
            merged.append({**first, 'title': ' · '.join(titles), 'requirement_quote': texts[value][start:end],
                'merged_requirements': [{k: m[2][k] for k in ('title', 'query', 'requirement_quote') if k in m[2]} for m in cluster],
                'duplicate_source_refs': [ref for m in cluster for ref in m[2].get('duplicate_source_refs', [])]})
    return merged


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
            before = len(requirements)
            requirements = merge_by_source(requirements, scoped, args)
            owned['requirements'] = requirements
            emit(args,'outline','requirements_merged',before=before,after=len(requirements),budget_exempt=True)
            owned['extraction_metrics']={'elapsed_seconds':time.monotonic()-started,'invocations':len(invocations),
                                         'note':'Includes cached responses; excluded from downstream work budget'}
            owned['extraction_reviews'] = list(reviews)
            save(state_path, state)
            emit(args,'outline','extraction_summary',requirements=len(owned['requirements']),**owned['extraction_metrics'])
        else:
            emit(args,'outline','cache_hit',requirements=len(owned['requirements']),budget_exempt=True)
    from . import cross_reranker
    owner_paragraphs = {owner: len({str(r['paragraph_id']) for r in corpus if str(r['owner_id']) == owner}) for owner in owners}
    paragraph_rows = {}
    for row in corpus:
        paragraph_rows.setdefault((str(row['owner_id']), str(row['paragraph_id'])), {k: v for k, v in row.items() if k != 'vector'})
    spent = sum(state['owners'][o].get('extraction_metrics', {}).get('elapsed_seconds', 0.) for o in owners)
    budget = WorkBudget(args, spent_before=spent)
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
        # An embedding takes a second or two; never start one that would be cut off.
        if remaining<5: raise BudgetLimit('검색 처리 시간 한도에 도달했습니다.')
        budget.save()
        try:
            with operation(args,'embedding',snapshot=lambda:budget.log_fields('coverage'),timeout=45.):
                with embedding_timeout(45.):
                    value=embed(text)
            save(path,value)
            return value
        finally:
            budget.save()
    def advance(section):
        """One verification step of one requirement; 'blocked' when time ran out."""
        task = section['_task']
        question, parts = task['question'], task['required_parts']
        try:
            if task['pending']:
                # All proposed answers of this requirement are reviewed together when they
                # fit one request; each still gets its own independent verdict.
                group = fit_evidence_group(question, task['pending'], args)
                if len(group) == 1:
                    decision, source = group[0]
                    reviews_by_index = {0: checked('evidence_check', {'question': question, 'required_part': decision['part'],
                        'proposed_answer': decision, 'company_source': source}, evidence_schema())}
                else:
                    answer = checked('evidence_check_batch', evidence_batch_payload(question, group),
                                     evidence_batch_schema(len(group)))
                    reviews_by_index = {}
                    for judgment in answer['judgments']:
                        index = int(judgment['id'][1:]) - 1
                        # A missing or repeated verdict never approves an answer.
                        reviews_by_index[index] = None if index in reviews_by_index else {
                            k: v for k, v in judgment.items() if k != 'id'}
                del task['pending'][:len(group)]
                for index, (decision, source) in enumerate(group):
                    review = reviews_by_index.get(index)
                    if not review or not (review['answers_question'] and review['context_preserved']):
                        continue
                    decision['independent_check'] = review
                    if not review['all_parts_supported']: decision['status'] = 'partial'
                    old = task['best'].get(decision['part'])
                    if old is None or decision['status'] == 'supported': task['best'][decision['part']] = decision
            else:
                rows = [{'id': str(r['paragraph_id']), 'document': r['name'], 'text': r['content']} for r in task['candidates']]
                # The original text is sent once, as quote options; sources carry only IDs
                # and document names. Sending it twice halved how many candidates fit.
                payload = lambda batch: {'question': question, 'required_parts': parts,
                    'company_sources': [{k: v for k, v in r.items() if k != 'text'} for r in batch],
                    'quote_options': outline_options(batch)}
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
                        # Unseen candidates: a second search with another query, then the first
                        # pool's remainder (the order matters only when no reranker is available).
                        pool = []
                        owner_id = section['owner_id']
                        reserve = [paragraph_rows[(owner_id, pid)] for pid in task.get('reserve_ids', []) if (owner_id, pid) in paragraph_rows]
                        for hit in search(corpus, owner_id, vector, cross_reranker.pool_size(owner_paragraphs[owner_id], cross_reranker.device())) + reserve:
                            key = ' '.join(hit['content'].split())
                            if str(hit['paragraph_id']) not in already and key not in texts:
                                pool.append(hit); texts.add(key)
                        extra, _, reranked = cross_reranker.rerank(question, pool, 3, budget.remaining('coverage')[1])
                        emit(args,'retrieval','additional_search',pool=len(pool),new_candidates=len(extra),rerank=reranked['status'],
                             searches_used=1,searches_limit=1,**budget.log_fields('coverage'))
                        # Separate round avoids re-batching or rechecking initial fragments.
                        task['previous_candidates'] = task['candidates']
                        task['candidates'] = extra; task['cursor'] = 0
                        save(state_path, state)
                        return None
                    task['done'] = True
                    save(state_path, state)
                    return None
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
            if all(task['best'].get(part, {}).get('status') == 'supported' for part in parts):
                task['done'] = True; task['pending'] = []
        except BudgetLimit:
            save(state_path, state)
            return 'blocked'
        except Exception as error:
            task['error'] = str(error); task['done'] = True
            # A bad model answer is recorded as this requirement's validation_error.
            # Only model-server/transport failures make the whole run unreliable.
            if isinstance(error, INFRASTRUCTURE_ERRORS):
                generation_errors.append({'stage':'validation','error_type':type(error).__name__})
        save(state_path, state)
        return None

    def verify(section):
        task = section['_task']
        while not task['done']:
            if advance(section) == 'blocked':
                return

    try:
        for owner in owners:
            owned = state['owners'][owner]
            reviews.extend(owned.get('extraction_reviews', []))
            requirements_list = owned['requirements']
            if isinstance(owned.get('screened'), list):  # state written before chunked screening
                owned['screened_by_index'] = {str(i): item for i, item in enumerate(owned.pop('screened'))}
            screened_map = owned.setdefault('screened_by_index', {})
            owner_notices = [r for r in notice_corpus if str(r['id']) in owned['notice_ids']]
            total = len(requirements_list)
            def finished():
                return sum(1 for key, item in screened_map.items() if item['status'] != 'screened'
                           or owned.get('tasks', {}).get(key, {}).get('done'))
            # Depth-first: screen a small chunk in priority order, then verify each of its
            # requirements to a final verdict before the next chunk. When time runs out,
            # the earliest (most important) requirements are finished instead of every
            # requirement being half-checked.
            for start in range(0, total, SCREEN_CHUNK):
                indexes = list(range(start, min(start + SCREEN_CHUNK, total)))
                todo = [i for i in indexes if str(i) not in screened_map]
                if todo:
                    if budget.remaining('screening')[1] < budget.expected_call_seconds():
                        for i in todo:
                            screened_map[str(i)] = {'requirement': requirements_list[i], 'status': 'budget_exhausted',
                                                    'reason': '작업 시간 한도에 도달해 확인하지 못했습니다.', 'done': True}
                    else:
                        old_calls, old_seconds = getattr(args, 'validation_max_calls', 6), getattr(args, 'validation_seconds', 90.)
                        args.validation_max_calls = max(1, len(todo) * 3)
                        args.validation_seconds = max(1., budget.remaining('screening')[1])
                        try:
                            screened = screen_requirements([requirements_list[i] for i in todo], owner_notices, owner, args, checked, None)
                        finally:
                            args.validation_max_calls, args.validation_seconds = old_calls, old_seconds
                        for i, item in zip(todo, screened['requirements']):
                            if item['status'] not in ('screened', 'not_applicable', 'budget_exhausted', 'invalid_requirement'):
                                item.update(status='screening_unresolved', reason=item.get('reason', '사전 판정 한도로 확인하지 못했습니다.'))
                            screened_map[str(i)] = item
                    save(state_path, state)
                for index in indexes:
                    item = screened_map[str(index)]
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
                        # Wide embedding pool -> dedicated reranker -> the LLM verifies the best 6.
                        pool = cross_reranker.pool_size(owner_paragraphs[owner], cross_reranker.device())
                        hits = [{**hit, 'rrf_score':1/(60+rank)} for rank,hit in enumerate(search(corpus, owner, vector, pool),1)]
                        # De-duplicate overlap-equivalent original paragraphs, preserving rank.
                        seen = set(); candidates = []
                        for hit in hits:
                            key = ' '.join(hit['content'].split())
                            if key not in seen:
                                candidates.append(hit); seen.add(key)
                        # A requirement with many parts (e.g. one form table) needs more than
                        # the default handful of candidates; the parts also sharpen reranking.
                        keep = max(cross_reranker.SELECTED, len(item['required_parts']))
                        rerank_query = '\n'.join([query, *item['required_parts']])
                        selected, reserve, reranked = cross_reranker.rerank(rerank_query, candidates, keep,
                                                                            budget.remaining('coverage')[1])
                        # Only IDs of the remainder are persisted; the state is saved after every step.
                        task.update(candidates=selected, reserve_ids=[str(r['paragraph_id']) for r in reserve], rerank=reranked, question=query,
                                    required_parts=item['required_parts'],
                                    initial_source_ids=[str(r['paragraph_id']) for r in selected])
                        save(state_path, state)
                        emit(args,'retrieval','candidates_selected',requirement_index=index+1,requirements_total=total,
                             pool=len(candidates),candidates=len(task['candidates']),rerank=reranked['status'],
                             **budget.log_fields('coverage'))
                    section['_task'] = task
                    sections.append(section)
                    verify(section)
                    if progress: progress('validation', finished(), total)
        save(args.output/'query_embeddings.json', queries)
        for section in sections:
            task = section.pop('_task')
            section['_rerank_status']='not_applicable'
            parts = list(task['best'].values())
            supported = all(task['best'].get(p, {}).get('status') == 'supported' for p in task['required_parts'])
            # Found parts of an unfinished requirement are kept, but it is not final.
            status = ('supported' if supported else 'validation_error' if task.get('error')
                      else ('partial' if parts else 'missing_evidence') if task['done'] else 'budget_exhausted')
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
