"""Dedicated cross-encoder reranker for company evidence candidates.

Embedding search retrieves a wide candidate pool cheaply; this model reads each
(question, paragraph) pair together and keeps the most relevant few for the LLM.
It only chooses WHICH candidates the LLM sees: coverage_check and evidence_check
still decide what enters the A.

Device: GPU in fp16 when CUDA is available (A16: 20 candidates in about 0.5s,
about 1.6GB). Otherwise CPU in fp32 (A16 server, 2 threads: about 18s for 20
candidates), so on CPU the pool is smaller and reranking is skipped when the
remaining job time cannot cover it. Any failure keeps the embedding order.
"""
import logging
import math
import threading
import time

MODEL_NAME = 'BAAI/bge-reranker-v2-m3'
MAX_LENGTH = 512
SELECTED = 6                                       # candidates the LLM verifies (unchanged)
POOL = {'cuda': (20, 40), 'cpu': (10, 20)}         # (minimum, maximum) embedding candidates
POOL_SHARE = 0.05                                  # or 5% of the user's paragraphs when larger
SECONDS_PER_CANDIDATE = {'cuda': 0.05, 'cpu': 1.0}  # first estimate, replaced by measurements

log = logging.getLogger(__name__)
_lock = threading.Lock()
_model = None
_device = None
_unavailable = None
_measured = []   # seconds per candidate of recent reranks


def device():
    """'cuda', 'cpu' or None (no reranker). Loads the model on first use."""
    get_reranker()
    return _device


def pool_size(paragraph_count, on=None):
    """Embedding candidates handed to the reranker; grows with the user's paragraphs."""
    low, high = POOL.get(on or _device or 'cuda', POOL['cuda'])
    return min(high, max(low, math.ceil(paragraph_count*POOL_SHARE)))


def expected_seconds(count):
    per = sum(_measured[-10:])/len(_measured[-10:]) if _measured else SECONDS_PER_CANDIDATE.get(_device, 1.0)
    return per*count


def get_reranker():
    """The shared model (GPU, else CPU), or None when it cannot be loaded."""
    global _model, _device, _unavailable
    if _model is not None or _unavailable is not None:
        return _model
    with _lock:
        if _model is not None or _unavailable is not None:
            return _model
        try:
            import torch
            from sentence_transformers import CrossEncoder
            try:
                model = CrossEncoder(MODEL_NAME, device='cpu', max_length=MAX_LENGTH, local_files_only=True)
            except Exception:
                # First use on a new machine: download once into the Hugging Face cache.
                model = CrossEncoder(MODEL_NAME, device='cpu', max_length=MAX_LENGTH)
            if torch.cuda.is_available():
                try:
                    model.model.to('cuda', dtype=torch.float16)
                    _device = 'cuda'
                except Exception as error:   # e.g. GPU memory exhausted: stay on CPU
                    log.warning('company reranker could not use the GPU, using CPU | %s: %s', type(error).__name__, error)
                    model.model.to('cpu', dtype=torch.float32)
                    _device = 'cpu'
            else:
                _device = 'cpu'
            model.model.eval()
            _model = model
            log.info('company reranker loaded | model=%s device=%s', MODEL_NAME, _device)
            if _device == 'cpu':
                log.warning('company reranker runs on CPU: smaller candidate pool, slower than on a GPU')
        except Exception as error:
            _unavailable = f'{type(error).__name__}: {error}'
            log.warning('company reranker unavailable, using embedding order | %s', _unavailable)
        return _model


def rerank(question, candidates, keep, remaining_seconds=None):
    """Return (selected, rest, info). Embedding order is kept whenever reranking is not used."""
    def unchanged(reason):
        return candidates[:keep], candidates[keep:], {'status': 'embedding_order', 'reason': reason, 'device': _device}
    model = get_reranker()
    if model is None:
        return unchanged(_unavailable or 'unavailable')
    if len(candidates) <= 1:
        return unchanged('single_candidate')
    # Reranking time counts against the job's time budget: never let it eat the rest.
    if remaining_seconds is not None and expected_seconds(len(candidates)) > remaining_seconds/4:
        return unchanged('not_enough_time')
    try:
        texts = [row.get('embedding_text') or row['content'] for row in candidates]
        started = time.perf_counter()
        scores = model.predict([(question, text) for text in texts], batch_size=len(texts), show_progress_bar=False)
        _measured.append((time.perf_counter() - started)/len(texts))
        del _measured[:-20]
    except Exception as error:
        log.warning('company rerank failed, using embedding order | %s: %s', type(error).__name__, error)
        return unchanged(type(error).__name__)
    ranked = [row for _, _, row in sorted(((-float(score), index, row) for index, (score, row)
                                           in enumerate(zip(scores, candidates))), key=lambda item: item[:2])]
    scored = {str(row['paragraph_id']): float(score) for score, row in zip(scores, candidates)}
    for row in ranked:
        row['rerank_score'] = scored[str(row['paragraph_id'])]
    return ranked[:keep], ranked[keep:], {'status': 'completed', 'model': MODEL_NAME, 'device': _device,
                                          'pool': len(candidates)}
