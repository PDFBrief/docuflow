"""Contextual, batched pre-screening; failures remain explicit review items."""
import hashlib
import json
import time
from pathlib import Path
from .validation import BudgetExceeded, generation_model_key, object_schema, requirement_schema

from .budget import BudgetLimit

POLICY = 'context-screen-v4'


def screen_requirements(requirements, notices, owner, args, generate, progress=None):
    from .builder import save, request_size, validate_shape, request_system
    started = time.monotonic()
    calls = 0
    limit = getattr(args, 'validation_max_calls', 6)
    seconds = getattr(args, 'validation_seconds', 90.)
    old_timeout = getattr(args, 'request_timeout_seconds', None)
    rows = {str(row['id']): row for row in notices}
    fingerprint = hashlib.sha256(json.dumps([POLICY, str(owner), requirements, notices,
        generation_model_key(), args.generation_context], sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:24]
    path = args.output / 'screening' / (fingerprint + '.json')
    state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    records = state.setdefault('records', {})
    traces = state.setdefault('requests', {})
    items = []
    for index, requirement in enumerate(requirements):
        quote = requirement.get('requirement_quote', '')
        source = next((rows[str(i)] for i in requirement.get('notice_ids', [])
                       if str(i) in rows and quote.strip() and quote in rows[str(i)]['text']), None)
        # Section-extracted requirements carry cleaned criteria (wrapped lines rejoined, score cells
        # dropped); the exact quote still goes to the screener as source_quote.
        clauses = list(dict.fromkeys(requirement.get('criteria') or
                                     (line.strip() for line in quote.splitlines() if any(c.isalpha() for c in line))))
        # Context informs interpretation; only quoted criteria may establish a requirement.
        context = []
        if source:
            text = source['text']; offset = text.find(quote)
            context.append({'notice_id': str(source['id']), 'text': text[max(0, offset-200):offset+len(quote)+200]})
            pos = notices.index(source)
            for neighbour in notices[max(0, pos-1):pos+2]:
                if neighbour is source or not source.get('version_id') or neighbour.get('version_id') != source.get('version_id'):
                    continue
                context.append({'notice_id': str(neighbour['id']), 'text': neighbour['text'][:200]})
        options = {f'P{i+1}': line for i, line in enumerate(clauses)}
        clean = {'category': requirement.get('category', 'applicant_requirement'), 'source_quote': quote}
        if requirement.get('program_context'):
            clean['program_context'] = requirement['program_context']
        payload = {'requirement': clean, 'notice_context': context,
                   'criteria': [{'id': key, 'text': value} for key, value in options.items()]}
        key = str(index)
        items.append((key, requirement, payload, options))
        if not source or not options:
            records[key] = {'status': 'invalid_requirement', 'reason': 'No informative, exact source quotation', 'done': True}
    # Notice-only verdicts are shared across users of the same announcement. Only
    # final model verdicts are shared; budget stops and failures never are.
    shared_dir = getattr(args, 'notice_cache_dir', None)
    shared_path = Path(shared_dir) / 'screening' / (POLICY + '.json') if shared_dir is not None else None
    shared = json.loads(shared_path.read_text(encoding='utf-8')) if shared_path is not None and shared_path.exists() else {}
    def share_key(item):
        return hashlib.sha256(json.dumps([POLICY, item[2], sorted(item[3].items()), generation_model_key(),
            args.generation_context], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    for item in items:
        cached = shared.get(share_key(item))
        if cached and not records.get(item[0], {}).get('done'):
            records[item[0]] = {**cached, 'shared_cache': True}
    def persist():
        save(path, state)
    def mark_budget(affected, error, phase):
        stop = {'phase':error.phase or phase, 'kind':error.kind or 'stage_calls', 'reason':str(error)}
        state.setdefault('budget_stops', {}).setdefault(phase, stop)
        # Total stops block both stages. Repair time expires after the initial screening window.
        if stop['kind'] in ('total_calls','total_time') or (stop['kind']=='stage_time' and stop['phase']=='repair'):
            state['budget_stops'].setdefault('screening', stop)
            state['budget_stops'].setdefault('repair', stop)
        for item in affected:
            old = records.get(item[0], {})
            if old.get('done'): continue
            records[item[0]] = {**old, 'status':'budget_exhausted', 'done':True,
                'reason':str(error), 'budget_stop':stop, 'blocked_stage':phase,
                **({'initial_error':old['reason']} if old.get('reason') else {})}
        persist(); report()
    def stopped(phase):
        value=state.get('budget_stops',{}).get(phase)
        return BudgetLimit(value['reason'],phase=value['phase'],kind=value['kind']) if value else None
    def report():
        if progress:
            progress('requirements', sum(bool(r.get('done')) for r in records.values()), len(items))
    def request(stage, payload, schema):
        nonlocal calls
        key = hashlib.sha256(json.dumps([stage, payload, schema], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        trace = traces.setdefault(key, {'stage': stage, 'input': payload, 'schema': schema, 'system': request_system(stage)})
        if 'answer' in trace:
            return trace['answer']
        remaining = seconds - (time.monotonic() - started)
        if calls >= limit or remaining <= 0:
            raise BudgetExceeded('남은 요구사항 사전 검사를 다음 구간에서 진행합니다.')
        if request_size(stage, payload, schema) > args.generation_context:
            raise ValueError('Requirement input exceeds model context')
        persist()
        calls += 1
        args.request_timeout_seconds = min(old_timeout or 30., remaining)
        try:
            answer = generate(stage, payload, schema)
            trace['answer'] = answer
            validate_shape(answer, schema)
            return answer
        except BudgetLimit as error:
            calls -= 1  # No model request was dispatched by the budget guard.
            trace['budget_stop']={'phase':error.phase,'kind':error.kind,'reason':str(error)}
            raise
        except Exception as error:
            trace['error'] = type(error).__name__ + ': ' + str(error)
            raise
        finally:
            persist()
    def accept(item, answer):
        key, _, _, options = item
        validate_shape(answer, requirement_schema(list(options)))
        if answer['answer_kind']=='ambiguous':
            raise ValueError('Requirement is ambiguous')
        if answer['valid'] != (answer['answer_kind'] in ('applicant_response','company_fact')):
            raise ValueError('Requirement validity contradicts answer kind')
        if answer['valid'] and answer['answer_kind'] in ('applicant_response', 'company_fact'):
            if not answer['question'].strip() or not answer['required_parts']:
                raise ValueError('valid=true requires a nonempty question and grounded criteria')
            return {'status': 'screened', 'question': answer['question'], 'screened_verdict': answer,
                    'required_parts': [options[k] for k in answer['required_parts']], 'done': True}
        return {'status': 'not_applicable', 'reason': answer['reason'], 'screened_verdict': answer, 'done': True}
    def schema(batch):
        return object_schema({'judgments': {'type': 'array', 'minItems': len(batch), 'maxItems': len(batch),
            'items': object_schema({'id': {'type': 'string', 'enum': [i[0] for i in batch]},
                'verdict': requirement_schema(sorted({k for i in batch for k in i[3]}))})}})
    pending = False
    try:
        report()
        todo = [item for item in items if not records.get(item[0], {}).get('done')]
        while todo:
            batch = []
            for item in todo[:4]:
                trial = batch + [item]
                if len(trial) > 1 and request_size('requirement_check_batch',
                    {'items': [{'id': i[0], **i[2]} for i in trial]}, schema(trial)) > args.generation_context:
                    break
                batch = trial
            todo = todo[len(batch):]
            fresh = [i for i in batch if not records.get(i[0], {}).get('initial_attempted')]
            if fresh and stopped('screening'):
                mark_budget(fresh,stopped('screening'),'screening')
                fresh=[]
            if fresh:
                try:
                    if len(fresh) == 1:
                        answers = {fresh[0][0]: request('requirement_check', fresh[0][2], requirement_schema(list(fresh[0][3])))}
                    else:
                        result = request('requirement_check_batch', {'items': [{'id': i[0], **i[2]} for i in fresh]}, schema(fresh))
                        answers = {i[0]: [v['verdict'] for v in result['judgments'] if v['id'] == i[0]] for i in fresh}
                        answers = {key: values[0] for key, values in answers.items() if len(values) == 1}
                    for item in fresh:
                        try:
                            records[item[0]] = accept(item, answers[item[0]])
                        except Exception as error:
                            records[item[0]] = {'initial_attempted': True, 'initial_answer': answers.get(item[0]), 'reason': str(error)}
                except BudgetLimit as error:
                    mark_budget(fresh,error,'screening')
                except BudgetExceeded:
                    raise
                except Exception as error:
                    for item in fresh:
                        records[item[0]] = {'initial_attempted': True, 'reason': str(error)}
                persist(); report()
            for item in batch:
                record = records.get(item[0], {})
                if record.get('done'):
                    continue
                if stopped('repair'):
                    mark_budget([item],stopped('repair'),'repair')
                    continue
                repair = {**item[2], 'previous_answer': record.get('initial_answer'),
                          'correction': 'Previous output was invalid: ' + record.get('reason', '') +
                          '. Reassess using surrounding context. valid=true needs a concrete question and nonempty criteria; if ambiguous use valid=false and answer_kind=ambiguous.'}
                try:
                    answer = request('requirement_check', repair, requirement_schema(list(item[3])))
                    corrected = accept(item, answer)
                    # An ambiguous judgment is not a confirmed exclusion.
                    if answer['answer_kind'] == 'ambiguous':
                        raise ValueError('Requirement remains ambiguous after one retry')
                    records[item[0]] = {**record, **corrected, 'rechecked': True}
                except BudgetLimit as error:
                    mark_budget([item],error,'repair')
                except BudgetExceeded:
                    raise
                except Exception as error:
                    records[item[0]] = {**record, 'status': 'screening_unresolved', 'reason': str(error), 'done': True, 'rechecked': True}
                persist(); report()
    except BudgetExceeded:
        if getattr(args,'bounded_validation',False):
            mark_budget(items,BudgetLimit('사전 판정 처리 구간의 호출 또는 시간 한도에 도달했습니다.',phase='screening',kind='stage_time'),'screening')
        else:
            pending = True
    finally:
        args.request_timeout_seconds = old_timeout
    if shared_path is not None:
        for item in items:
            record = records.get(item[0], {})
            if record.get('done') and record.get('status') in ('screened', 'not_applicable') and not record.get('shared_cache'):
                shared[share_key(item)] = {k: v for k, v in record.items() if k in
                    ('status', 'question', 'screened_verdict', 'required_parts', 'reason', 'done', 'rechecked')}
        save(shared_path, shared)
    outcomes = [{**records.get(key, {'status': 'validation_incomplete'}), 'requirement': requirement}
                for key, requirement, _, _ in items]
    return {'requirements': outcomes, 'continuation_pending': pending, 'model_calls': calls,
            'elapsed_seconds': time.monotonic()-started, 'completed_work': sum(bool(r.get('done')) + bool(r.get('initial_attempted')) for r in records.values()),
            'checkpoint_entries': len(traces)}
