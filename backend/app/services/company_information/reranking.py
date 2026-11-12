"""Bounded, strict LLM reranking with explicit skipped/error outcomes."""
import httpx
from .budget import BudgetLimit


def rerank(candidates, requirement, args, budget, generate, *, state=None, persist=lambda:None):
    from .builder import rerank_candidates
    from .progress_logging import emit
    state=state if state is not None else {}
    def finish(**values):
        state.update(values);persist();return state
    if state.get('status')=='completed':
        by_id={str(row['paragraph_id']):row for row in candidates}
        ordered=[by_id[pid] for pid in state['ordered_source_ids']]
        return ordered,state
    if state.get('status')=='failed': return candidates,state
    if not candidates:
        return candidates, finish(status='not_applicable',attempts=0)
    errors=state.setdefault('errors',[])
    for attempt in range(state.get('attempts',0),2):
        calls, seconds = budget.remaining('rerank')
        minimum = getattr(args,'rerank_min_seconds',10.)
        # A cached completed result is restored by the task checkpoint before this call.
        if calls <= 0 or seconds < minimum:
            emit(args,'rerank','skipped',reason='remaining_time_too_short' if seconds < minimum else 'call_limit',**budget.log_fields('rerank'))
            return candidates, finish(status='failed' if errors else 'skipped',attempts=attempt,
                reason='rerank_failed' if errors else 'insufficient_rerank_budget', errors=errors)
        def request(stage,payload,schema):
            count,remaining=budget.remaining('rerank')
            if count<=0 or remaining<minimum:
                raise BudgetLimit('재정렬 요청을 시작할 충분한 예산이 없습니다.',phase='rerank',kind='stage_time' if remaining<minimum else 'stage_calls')
            if attempt:
                payload={**payload,'rerank_retry':1,'correction':'Return exactly one judgment for each supplied source_id; do not omit or duplicate IDs.'}
            return budget.request(generate,stage,payload,schema)
        state['attempts']=attempt+1;persist()
        try:
            ranked, judgments = rerank_candidates(candidates,requirement,args,request,strict=True)
            by_id={str(row['paragraph_id']):row for row in ranked}
            # Keep every candidate for later evidence checks; the ranked subset comes first.
            ordered=ranked+[row for row in candidates if str(row['paragraph_id']) not in by_id]
            return ordered, finish(status='completed',attempts=attempt+1,judgments=judgments,
                ordered_source_ids=[str(row['paragraph_id']) for row in ordered])
        except BudgetLimit:
            return candidates, finish(status='failed' if errors else 'skipped',attempts=state.get('attempts',attempt),
                reason='insufficient_rerank_budget',errors=errors)
        except (httpx.HTTPError, ValueError, TimeoutError, ConnectionError) as error:
            errors.append({'type':type(error).__name__,'attempt':attempt+1});persist()
            emit(args,'rerank','retry' if attempt==0 else 'fallback',error_type=type(error).__name__,attempt=attempt+1,**budget.log_fields('rerank'))
    return candidates, finish(status='failed',attempts=state.get('attempts',2),reason='rerank_failed',errors=errors)
