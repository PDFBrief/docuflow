"""Durable time budget for post-extraction inference; cached responses cost nothing.

The whole company-information job targets MAX_WAIT_SECONDS of active work. The
verification budget is what remains after requirement extraction, never less than
MIN_VERIFY_SECONDS. There are no per-phase call quotas: requirements are verified
one by one in priority order until the time runs out.
"""
import json
import time

MAX_WAIT_SECONDS = 600.      # target active time for one job, extraction included
MIN_VERIFY_SECONDS = 120.    # verification time even when extraction was slow
STORAGE_RESERVE_SECONDS = 15.
DEFAULT_CALL_SECONDS = 20.   # expected model call time before any call is measured


class BudgetLimit(ValueError):
    def __init__(self, message, *, phase=None, kind=None):
        super().__init__(message)
        self.phase, self.kind = phase, kind


class WorkBudget:
    def __init__(self, args, clock=time.monotonic, *, spent_before=0.):
        self.args, self.clock = args, clock
        self.path = args.output / 'work-budget.json'
        total = float(getattr(args, 'max_wait_seconds', None) or MAX_WAIT_SECONDS)
        self.data = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {
            'calls': {}, 'active_seconds': 0., 'call_seconds': [],
            'limits': {'seconds': max(MIN_VERIFY_SECONDS, total - spent_before),
                       'job_target_seconds': total, 'extraction_seconds': spent_before}}
        if self.data['limits']['seconds'] <= 0:
            raise ValueError('work seconds must be positive')
        self.data.setdefault('call_seconds', [])
        # Charge an interrupted request's reserved timeout, not server downtime.
        reserved = self.data.pop('inflight_timeout', 0.)
        self.base = self.data['active_seconds'] + reserved
        self.started = clock()
        self.save()

    def elapsed(self):
        return self.base + self.clock() - self.started

    def save(self):
        from .builder import save
        self.data['active_seconds'] = self.elapsed()
        save(self.path, self.data)

    def expected_call_seconds(self):
        recent = self.data['call_seconds'][-10:]
        return sum(recent)/len(recent) if recent else DEFAULT_CALL_SECONDS

    def remaining(self, phase):
        """(calls, seconds) still available. Calls are unlimited; time is the limit."""
        seconds = self.data['limits']['seconds'] - STORAGE_RESERVE_SECONDS - self.elapsed()
        return (10**6 if seconds > 0 else 0), max(0., seconds)

    def log_fields(self, phase):
        _, seconds = self.remaining(phase)
        return {'budget_phase': phase, 'calls_used': sum(self.data['calls'].values()), 'calls_limit': None,
                'active_elapsed_seconds': round(self.elapsed(), 1),
                'budget_seconds_remaining': round(seconds, 1),
                'expected_call_seconds': round(self.expected_call_seconds(), 1)}

    def request(self, generate, stage, payload, schema):
        from .builder import save, validate_shape
        from .progress_logging import emit, operation
        import hashlib
        key = hashlib.sha256(json.dumps([stage, payload, schema], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        path = self.args.output / 'bounded-responses' / (key + '.json')
        phase = ('repair' if 'previous_answer' in payload else 'screening') if stage.startswith('requirement_check') else 'rerank' if stage == 'rerank' else 'coverage'
        if not path.exists():
            # A re-run of the same preparation continues where the earlier run stopped:
            # the key covers the exact request, so only identical work is reused.
            for previous in getattr(self.args, 'previous_outputs', ()) or ():
                earlier = previous / 'bounded-responses' / (key + '.json')
                if earlier.exists():
                    save(path, json.loads(earlier.read_text(encoding='utf-8')))
                    break
        if path.exists():
            emit(self.args,stage,'cache_hit',**self.log_fields(phase))
            value = json.loads(path.read_text(encoding='utf-8')); validate_shape(value, schema)
            return value
        _, seconds = self.remaining(phase)
        # Do not start a call that would most likely not finish before the deadline.
        if seconds < self.expected_call_seconds():
            self.data['last_limit'] = phase; self.save()
            emit(self.args,stage,'limit_reached',**self.log_fields(phase))
            raise BudgetLimit('작업 시간 한도에 도달했습니다: ' + phase, phase=phase, kind='total_time')
        old_timeout = getattr(self.args, 'request_timeout_seconds', None)
        old_attempts = getattr(self.args, 'generation_attempts', 1)
        # A started call keeps its full timeout: cutting it at the deadline would turn a
        # slow answer into a transport failure. The job may overrun by at most one call.
        self.args.request_timeout_seconds = old_timeout or 45.
        self.args.generation_attempts = 1
        self.data['calls'][phase] = self.data['calls'].get(phase, 0) + 1
        self.data['inflight_timeout'] = self.args.request_timeout_seconds
        self.save()
        started = time.monotonic()
        try:
            with operation(self.args,stage,snapshot=lambda:self.log_fields(phase),timeout=self.args.request_timeout_seconds,
                           batch_items=len(payload.get('items',payload.get('company_sources',[]))) or 1):
                value = generate(stage, payload, schema)
                validate_shape(value, schema)
            save(path, value)
            return value
        finally:
            self.data['call_seconds'] = (self.data['call_seconds'] + [time.monotonic() - started])[-20:]
            self.args.request_timeout_seconds = old_timeout
            self.args.generation_attempts = old_attempts
            self.data.pop('inflight_timeout', None)
            self.save()
