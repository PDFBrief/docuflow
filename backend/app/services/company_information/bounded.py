"""Candidate-limited A assembly. Exhausted checks are results, never continuations."""
import hashlib
import json
import time
from pathlib import Path
from .budget import WorkBudget, BudgetLimit
from .validation import coverage_schema, generation_model_key
import httpx

# Model-server/transport failures invalidate a run; malformed model answers do not.
SCREEN_CHUNK = 4  # requirements screened together, then verified before the next chunk
INFRASTRUCTURE_ERRORS = (httpx.TransportError, httpx.HTTPStatusError, TimeoutError, ConnectionError)
INFRASTRUCTURE_ERROR_NAMES = {'ReadTimeout', 'WriteTimeout', 'ConnectTimeout', 'PoolTimeout', 'TimeoutException',
                              'ConnectError', 'ReadError', 'WriteError', 'RemoteProtocolError', 'NetworkError',
                              'HTTPStatusError', 'TimeoutError', 'ConnectionError'}


OUTLINE_CACHE_VERSION = 'notice-outline-v4'  # v2: applicant filter verdicts; v3: section-based extraction; v4: screening criteria


def search_text_of(question, requirement):
    """Embedding/rerank text. Screening questions are phrased about the notice; section-extracted
    requirements also carry a company-oriented query from the extractor, so both are searched."""
    extra = (requirement or {}).get('query', '').strip() if (requirement or {}).get('section_kind') else ''
    return '\n'.join(dict.fromkeys(t for t in (question.strip(), extra) if t)) or question


def notice_outline_path(args, scoped):
    """Shared outline result: depends only on notice text, model, prompt and settings."""
    directory = getattr(args, 'notice_cache_dir', None)
    if directory is None:
        return None
    from .builder import request_system, estimate_tokens
    from . import applicant_filter, sections
    import os
    # Results of a dedicated extraction model are cached apart from the general model's.
    model = os.getenv('COMPANY_INFORMATION_OUTLINE_MODEL') or generation_model_key()
    # The filter runs on the general model; its prompts and on/off state are part of the result.
    filtering = [generation_model_key(), request_system('applicant_filter'), request_system('applicant_check')] \
        if applicant_filter.enabled() else None
    # Section extraction replaces the outline when enabled; its prompts decide the result.
    by_section = [sections.model_override() or generation_model_key(), sections.MAX_ITEMS, sections.SEGMENT_CHARS,
                  *[request_system(stage) for stage in sections.STAGES]] if sections.enabled() else None
    key = hashlib.sha256(json.dumps([OUTLINE_CACHE_VERSION, [[str(r['id']), r['text']] for r in scoped],
        model, args.generation_context, args.chain_max_sections, request_system('outline'),
        estimate_tokens('가'), filtering, by_section], ensure_ascii=False).encode()).hexdigest()
    return Path(directory) / 'outline' / (key + '.json')


def rank_by_company_match(requirements, reports, owner):
    """Verify first what the uploaded documents most likely answer.

    Retrieval already compared the company documents with the notice: a notice
    paragraph matched by company paragraphs, or a notice document similar to them,
    ranks earlier. Requirements of unrelated attachments (e.g. a platform manual) fall
    to the end, so a time limit cuts those instead of the application form. Stable for
    ties, so the order is reproducible and earlier runs' answers keep matching.
    """
    paragraph, document = {}, {}
    for report in reports:
        for row in report.get('paragraph_matches', []):
            if str(row.get('owner_id')) != owner:
                continue
            key = str(row.get('notice_paragraph_id'))
            paragraph[key] = max(paragraph.get(key, 0.), float(row.get('similarity') or 0.))
            version = str(row.get('notice_version_id'))
            document[version] = max(document.get(version, 0.), float(row.get('document_score') or 0.))
    def score(item):
        notice = str(item['notice_ids'][0])
        version = str(item.get('notice_version_id') or '')
        return (paragraph.get(notice, 0.), document.get(version, 0.))
    return sorted(requirements, key=score, reverse=True)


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
    from . import applicant_filter
    from . import sections as section_reader  # "sections" is the verified-items list below
    args.output.mkdir(parents=True, exist_ok=True)
    owners = sorted({str(r['owner_id']) for d in reports for r in d.get('paragraph_matches',[])} |
                    {str(d['owner_id']) for d in reports if d.get('owner_id')})
    if not owners:
        raise ValueError('No authorized upload owner in retrieval reports')
    signature_inputs = [reports, corpus, notice_corpus, generation_model_key(), args.generation_context]
    section_model = section_reader.model_override() if section_reader.enabled() else None
    if section_model:
        signature_inputs.append(section_model)
    signature = hashlib.sha256(json.dumps(signature_inputs, sort_keys=True, ensure_ascii=False,
                                          default=str).encode()).hexdigest()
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
                requirements = None
                if section_reader.enabled():
                    # Read by section; a malformed answer falls back to the line-by-line outline.
                    try:
                        requirements = prioritize_requirements(
                            section_reader.extract_requirements(scoped, extract_generate, reviews, progress), scoped)
                        emit(args,'outline','section_extraction',budget_exempt=True,
                             write=sum(not section_reader.is_checklist(r) for r in requirements),
                             checklist=sum(section_reader.is_checklist(r) for r in requirements))
                    except ValueError as error:  # SectionExtractionError or a model answer that failed validation
                        if isinstance(error, BudgetLimit):
                            raise
                        reviews.append({'reason': 'section_extraction_fallback', 'error': str(error)[:300]})
                        emit(args,'outline','section_fallback',budget_exempt=True,error=str(error)[:200])
                if requirements is None:
                    requirements = prioritize_requirements(
                        extract_requirements(scoped, args, extract_generate, reviews, progress), scoped)
                    if applicant_filter.enabled():
                        # Once per notice and cached with the outline: exempt from the work budget.
                        requirements = applicant_filter.filter_requirements(requirements, extract_generate, reviews)
                        emit(args,'outline','applicant_filter',budget_exempt=True,
                             kept=sum(not applicant_filter.excluded(r) for r in requirements),
                             excluded=sum(applicant_filter.excluded(r) for r in requirements))
                if shared is not None:
                    save(shared, {'requirements': requirements, 'extraction_reviews': list(reviews)})
            versions_by_notice = {str(row['id']): str(row.get('version_id') or '') for row in scoped}
            requirements = rank_by_company_match(
                [{**item, 'notice_version_id': versions_by_notice.get(str(item['notice_ids'][0]), '')} for item in requirements],
                reports, owner)
            owned['requirements'] = requirements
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
    # Hierarchical comparison (document -> page -> paragraph) already paired notice
    # paragraphs with company paragraphs; those pairs are a requirement's first candidates.
    paired = {}
    for report in reports:
        for match in report.get('paragraph_matches', []):
            key = (str(match.get('owner_id')), str(match.get('notice_paragraph_id')))
            pid = str(match.get('company_paragraph_id'))
            if (key[0], pid) in paragraph_rows:
                best = paired.setdefault(key, {})
                best[pid] = max(best.get(pid, -1.), float(match.get('similarity') or 0.))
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
                # State written before the critic agent replaced the per-quote check.
                for decision, _source in task['pending']:
                    old = task['best'].get(decision['part'])
                    if old is None or decision['status'] == 'supported': task['best'][decision['part']] = decision
                task['pending'] = []
            else:
                rows = [{'id': str(r['paragraph_id']), 'document': r['name'], 'text': r['content']} for r in task['candidates']]
                # The original text is sent once, as quote options; sources carry only IDs
                # and document names. Sending it twice halved how many candidates fit.
                payload = lambda batch: {'question': question, 'required_parts': parts,
                    'company_sources': [{k: v for k, v in r.items() if k != 'text'} for r in batch],
                    'quote_options': outline_options(batch)}
                schema = lambda batch: coverage_schema([r['id'] for r in batch], parts, [q['id'] for q in outline_options(batch)])
                batches = fitted_batches('coverage_check', rows, payload, schema, args)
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
                    decision = {**decision, 'quote': quote['text']}
                    # Candidate evidence; the critic agent reviews it before anything is published.
                    old = task['best'].get(decision['part'])
                    if old is None or (decision['status'] == 'supported' and old['status'] != 'supported'):
                        task['best'][decision['part']] = decision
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

    def evidence_items(section, rid):
        """The cited company sentences of one requirement, numbered for the chain and critic."""
        from .payload import evidence_spans, span_text
        items = []
        for j, part in enumerate(section['_task']['best'].values(), 1):
            row = paragraph_rows.get((section['owner_id'], str(part['source_id'])))
            spans = evidence_spans(row['content'], part['quote']) if row else None
            items.append({'id': f'{rid}-E{j}', 'document': row['name'] if row else '',
                          'text': span_text(row['content'], spans) if spans else part['quote'], '_part': part['part']})
        return items

    def review_chunk(chunk):
        """Chain writes statements, the critic agent reviews them, for one chunk at once."""
        from . import chain
        todo = [section for section in chunk if section['_task']['done'] and section['_task']['best']
                and not section['_task'].get('critic', {}).get('done')]
        if not todo:
            return
        items = []
        for i, section in enumerate(todo, 1):
            task = section['_task']
            items.append({'id': f'R{i}', 'title': section['title'], 'question': task['question'],
                          'evidence': evidence_items(section, f'R{i}')})
        public = [{**item, 'evidence': [{k: e[k] for k in ('id', 'document', 'text')} for e in item['evidence']]} for item in items]
        try:
            verdicts = chain.review_requirements(public, checked, args)
        except BudgetLimit:
            save(state_path, state)
            return
        except Exception as error:
            if isinstance(error, INFRASTRUCTURE_ERRORS):
                generation_errors.append({'stage': 'critic', 'error_type': type(error).__name__})
            verdicts = {item['id']: {'error': str(error)} for item in items}
        for item, section in zip(items, todo):
            verdict = verdicts.get(item['id'])
            if verdict is None:
                continue
            parts_by_id = {e['id']: e['_part'] for e in item['evidence']}
            section['_task']['critic'] = {
                'done': True, 'error': verdict.get('error'),
                'rejected_parts': [parts_by_id[eid] for eid in verdict.get('rejected_evidence', [])],
                'statements': [{'text': s['text'], 'parts': [parts_by_id[eid] for eid in s['evidence_ids']]}
                               for s in verdict.get('sentences', [])],
                'review': verdict.get('review')}
        save(state_path, state)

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
                for i in todo:
                    requirement = requirements_list[i]
                    if section_reader.is_checklist(requirement):
                        # Submission documents and exclusions no company file shows: listed for the
                        # applicant to tick, never searched or verified. 'not_applicable' keeps every
                        # completion rule treating them as done; the report lists them separately.
                        screened_map[str(i)] = {'requirement': requirement, 'status': 'not_applicable', 'done': True,
                                                'reason': '제출서류·신청 제외 조건: 회사 자료 검색·검증 없이 결과 문서에서 뺍니다.'}
                    elif applicant_filter.enabled() and applicant_filter.excluded(requirement):
                        # Excluded by the applicant filter: listed as excluded, never searched or verified.
                        reason = requirement['applicant_filter'].get('reason', '')
                        screened_map[str(i)] = {'requirement': requirement, 'status': 'not_applicable',
                                                'reason': ('회사자료로 작성·입증할 항목이 아니라고 판정했습니다. ' + reason).strip(),
                                                'done': True}
                todo = [i for i in todo if str(i) not in screened_map]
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
                chunk_sections = []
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
                        search_text = search_text_of(query, requirement)
                        try:
                            vector = bounded_embed(search_text)
                        except Exception as error:
                            if not isinstance(error,BudgetLimit):generation_errors.append({'stage':'embedding','error_type':type(error).__name__})
                            records.append({'requirement': requirement, 'status': 'budget_exhausted' if isinstance(error,BudgetLimit) else 'validation_error',
                                            'parts': [], 'reason': str(error), 'scan_complete': False})
                            continue
                        queries.append({'owner_id': owner, 'query': search_text, **vector})
                        expected=state.setdefault('expected', {'model':vector['model'],'dimensions':vector['dimensions']})
                        if expected != {'model':vector['model'],'dimensions':vector['dimensions']}:
                            raise ValueError('Query embedding model/dimensions changed during A generation')
                        # Wide embedding pool -> dedicated reranker -> the LLM verifies the best 6.
                        pool = cross_reranker.pool_size(owner_paragraphs[owner], cross_reranker.device())
                        hits = [{**hit, 'rrf_score':1/(60+rank)} for rank,hit in enumerate(search(corpus, owner, vector, pool),1)]
                        notice_ids = [str(i) for i in requirement.get('notice_ids', [])] + \
                            [str(ref['notice_id']) for ref in requirement.get('duplicate_source_refs', [])]
                        pair_scores = {}
                        for notice_id in notice_ids:
                            for pid, similarity in paired.get((owner, notice_id), {}).items():
                                pair_scores[pid] = max(pair_scores.get(pid, -1.), similarity)
                        pairs = [{**paragraph_rows[(owner, pid)], 'pair_similarity': similarity}
                                 for pid, similarity in sorted(pair_scores.items(), key=lambda item: -item[1])]
                        # De-duplicate overlap-equivalent original paragraphs, preserving rank:
                        # paired paragraphs first, then the wider embedding search.
                        seen = set(); candidates = []
                        for hit in pairs + hits:
                            key = ' '.join(hit['content'].split())
                            if key not in seen:
                                candidates.append(hit); seen.add(key)
                        # The parts to verify sharpen reranking beyond the one-line question.
                        rerank_query = '\n'.join([search_text, *item['required_parts']])
                        selected, reserve, reranked = cross_reranker.rerank(rerank_query, candidates, cross_reranker.SELECTED,
                                                                            budget.remaining('coverage')[1])
                        # Only IDs of the remainder are persisted; the state is saved after every step.
                        task.update(candidates=selected, reserve_ids=[str(r['paragraph_id']) for r in reserve], rerank=reranked, question=query,
                                    required_parts=item['required_parts'],
                                    initial_source_ids=[str(r['paragraph_id']) for r in selected])
                        save(state_path, state)
                        emit(args,'retrieval','candidates_selected',requirement_index=index+1,requirements_total=total,
                             pool=len(candidates),paired=len(pairs),candidates=len(task['candidates']),rerank=reranked['status'],
                             **budget.log_fields('coverage'))
                    section['_task'] = task
                    sections.append(section)
                    verify(section)
                    chunk_sections.append(section)
                    if progress: progress('validation', finished(), total)
                review_chunk(chunk_sections)
        save(args.output/'query_embeddings.json', queries)
        for section in sections:
            task = section.pop('_task')
            section['_rerank_status']='not_applicable'
            critic = task.get('critic') or {}
            found = list(task['best'].values())
            # Evidence the critic agent has not reviewed (time ran out) is never published.
            reviewed = task['done'] and (not found or critic.get('done'))
            error = task.get('error') or critic.get('error')
            parts = [] if not reviewed or error else [p for p in found if p['part'] not in critic.get('rejected_parts', [])]
            accepted = {p['part']: p for p in parts}
            supported = bool(parts) and all(accepted.get(p, {}).get('status') == 'supported' for p in task['required_parts'])
            status = ('validation_error' if error else 'budget_exhausted' if not reviewed
                      else 'supported' if supported else 'partial' if parts else 'missing_evidence')
            statements = [] if status in ('validation_error', 'budget_exhausted') else critic.get('statements', [])
            section['statements'] = statements
            record = {'requirement': section['requirement'], 'status': status, 'parts': parts, 'statements': statements,
                      'critic_review': critic.get('review'), 'scan_complete': False,
                      'search_complete': task['done'], 'additional_searches': int(task['extra_searched']),
                      'reason': error or ('' if supported else '허용된 검색·검증 범위 안에서 충분한 근거를 확인하지 못했습니다.'),
                      'scope': 'retrieved_candidates_only'}
            records.append(record)
            for part in parts:
                source = next(r for r in corpus if str(r['owner_id']) == section['owner_id'] and str(r['paragraph_id']) == part['source_id'])
                section['source_hits'].append({**source, 'relevance_review': {'relevance': 'direct' if part['status']=='supported' else 'partial', 'reason': part['reason'], 'answer_quote': part['quote']}})
            section['coverage'] = record
            section['requirement']['coverage_status'] = status
            section['evidence'] = [reference(hit) for hit in section['source_hits']]
        expected = state.get('expected')
        def assembly_embed(text):
            # Cited sentences get their own vectors after verification. They take well
            # under a second each and run inside the storage reserve, not the work budget.
            from app.services.summary_embedding import embedding_timeout
            key=hashlib.sha256(text.encode()).hexdigest()
            path=args.output/'bounded-query-cache'/(key+'.json')
            if path.exists():return json.loads(path.read_text(encoding='utf-8'))
            with operation(args,'embedding',timeout=45.):
                with embedding_timeout(45.):
                    value=embed(text)
            save(path,value)
            return value
        payload, evidence, errors = build_source_payload(sections, corpus, reports, assembly_embed, expected=expected)
        from .payload import build_statement_units
        # Statements accepted by the critic agent are stored next to their cited sentences.
        reviews.extend(build_statement_units(sections, payload, evidence, assembly_embed, expected=expected))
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
