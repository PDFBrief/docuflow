"""Durable post-extraction inference budget; cached responses cost no new call."""
import json
import time


class BudgetLimit(ValueError):
    def __init__(self, message, *, phase=None, kind=None):
        super().__init__(message)
        self.phase, self.kind = phase, kind



class WorkBudget:
    def __init__(self, args, clock=time.monotonic):
        self.args, self.clock = args, clock
        self.path = args.output / 'work-budget.json'
        self.data = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {
            'calls': {}, 'active_seconds': 0., 'limits': {
                    'calls': 50,       # 전체 LLM 호출 횟수
                    'seconds': 600.,   # 전체 처리 시간: 30분
                    'screening': 24,    # 요구사항 사전 판정
                    'rerank': 5,       # 검색 후보 재정렬
                    'coverage': 16,     # 근거 충족 검증
                    'repair': 3,        # 잘못된 결과 재검증
                }}
        if self.data['limits']['calls'] < 30:
            raise ValueError('work_max_calls must be at least 30 to preserve reserved phase budgets')
        if self.data['limits']['seconds'] <= 0:
            raise ValueError('work_seconds must be positive')
        # Charge an interrupted request's reserved timeout, not server downtime.
        reserved = self.data.pop('inflight_timeout', 0.)
        self.base = self.data['active_seconds'] + reserved
        self.started = clock()
        self.phase = 'screening'
        self.save()

    def elapsed(self):
        return self.base + self.clock() - self.started

    def save(self):
        from .builder import save
        self.data['active_seconds'] = self.elapsed()
        save(self.path, self.data)

    def remaining(self, phase):
        limits, calls = self.data['limits'], self.data['calls']
        total = sum(calls.values())
        capacity = limits['calls'] - total
        if phase == 'screening':
            capacity = min(capacity, limits['screening'] - calls.get(phase, 0))
        elif phase == 'rerank':
            capacity = min(capacity, limits['rerank'] + max(0, limits['screening'] - calls.get('screening', 0)) - calls.get(phase, 0))
        elif phase == 'repair':
            capacity = min(capacity, limits['repair'] - calls.get(phase, 0))
        seconds = limits['seconds'] - self.elapsed()
        # Reserve time for later phases: defaults 45s screening / 15s repair /
        # 60s reranking / 180s evidence. Unused earlier time flows forward.
        protected = {'screening': .6, 'repair': .55, 'rerank': .3}.get(phase, 0.)
        seconds = max(0., seconds - limits['seconds'] * protected)
        return max(0, capacity), max(0., seconds)

    def log_fields(self, phase):
        calls,seconds=self.remaining(phase)
        return {'budget_phase':phase,'calls_used':sum(self.data['calls'].values()),'calls_limit':self.data['limits']['calls'],
                'stage_calls_remaining':calls,'active_elapsed_seconds':round(self.elapsed(),1),
                'budget_seconds_remaining':round(max(0.,self.data['limits']['seconds']-self.elapsed()),1),
                'stage_seconds_remaining':round(seconds,1)}

    def request(self, generate, stage, payload, schema):
        from .builder import save, validate_shape
        from .progress_logging import emit, operation
        import hashlib
        key = hashlib.sha256(json.dumps([stage, payload, schema], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        path = self.args.output / 'bounded-responses' / (key + '.json')
        phase = ('repair' if 'previous_answer' in payload else 'screening') if stage.startswith('requirement_check') else 'rerank' if stage == 'rerank' else 'coverage'
        if path.exists():
            emit(self.args,stage,'cache_hit',**self.log_fields(phase))
            value = json.loads(path.read_text(encoding='utf-8')); validate_shape(value, schema)
            return value
        count, seconds = self.remaining(phase)
        if count <= 0 or seconds <= 0:
            self.data['last_limit'] = phase; self.save()
            emit(self.args,stage,'limit_reached',**self.log_fields(phase))
            kind = ('total_calls' if sum(self.data['calls'].values()) >= self.data['limits']['calls']
                    else 'total_time' if self.elapsed() >= self.data['limits']['seconds']
                    else 'stage_calls' if count <= 0 else 'stage_time')
            raise BudgetLimit('작업의 호출 또는 시간 한도에 도달했습니다: ' + phase, phase=phase, kind=kind)
        old_timeout = getattr(self.args, 'request_timeout_seconds', None)
        old_attempts = getattr(self.args, 'generation_attempts', 1)
        # Per-request limit comes from COMPANY_INFORMATION_REQUEST_TIMEOUT (default 45s),
        # never longer than the remaining phase time.
        self.args.request_timeout_seconds = min(old_timeout or 45., seconds)
        self.args.generation_attempts = 1  # Retries must consume the explicit repair allocation.
        self.data['calls'][phase] = self.data['calls'].get(phase, 0) + 1
        self.data['inflight_timeout'] = self.args.request_timeout_seconds
        self.save()
        try:
            with operation(self.args,stage,snapshot=lambda:self.log_fields(phase),timeout=self.args.request_timeout_seconds,
                           batch_items=len(payload.get('items',payload.get('company_sources',[]))) or 1):
                value = generate(stage, payload, schema)
                validate_shape(value, schema)
            save(path, value)
            return value
        finally:
            self.args.request_timeout_seconds = old_timeout
            self.args.generation_attempts = old_attempts
            self.data.pop('inflight_timeout', None)
            self.save()
