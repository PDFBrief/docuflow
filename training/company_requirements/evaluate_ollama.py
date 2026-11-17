"""Evaluate an Ollama model with production /api/generate schema (read-only, no app/DB)."""
import argparse
import csv
import json
import time
import urllib.request
from pathlib import Path
from core import CONTRACT, aggregate_metrics, canonical, citation_counts, read_jsonl, schema_for, validate_answer, validate_rows, write_json, prompt_messages, prediction_error_kind


def evaluate(url, model, data, output, num_ctx=8192, num_predict=1800, allow_ai_reviewed=False):
    rows = read_jsonl(data)
    validate_rows(rows, allow_ai_reviewed=allow_ai_reviewed)
    folder = Path(output)
    if folder.exists(): raise ValueError('새 평가 디렉터리를 지정하세요.')
    folder.mkdir(parents=True)
    results = []
    for row in rows:
        messages = prompt_messages(row)
        payload = {'model': model, 'system': messages[0]['content'], 'prompt': messages[1]['content'],
                   'format': schema_for(row['input']), 'stream': False, 'think': False,
                   'options': {'num_ctx': num_ctx, 'num_predict': num_predict, 'temperature': 0}}
        started = time.perf_counter()
        # HTTP and timeout errors propagate: infrastructure errors are not model-quality scores.
        request = urllib.request.Request(url.rstrip('/') + '/api/generate',
            data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=300) as response:
            value = json.load(response)
        raw, answer, valid, error, error_kind = value.get('response', ''), None, False, None, None
        try:
            if value.get('done') is not True or value.get('done_reason') == 'length':
                raise ValueError('미완성 응답')
            answer = json.loads(raw)
            validate_answer(answer, row['input'])
            valid = True
        except Exception as exc:
            error = str(exc).splitlines()[0]
            error_kind = prediction_error_kind(exc)
        results.append({'id': row['id'], 'gold': row['answer'], 'prediction': answer, 'raw': raw,
            'valid': valid, 'error': error, 'error_kind': error_kind, 'done_reason': value.get('done_reason'),
            'elapsed_seconds': time.perf_counter()-started,
            'counts': citation_counts(row['answer'], answer if valid else {'sections': []})})
        write_json(folder / 'predictions.json', results)
    metrics = aggregate_metrics(results)
    from collections import Counter
    metrics['error_counts'] = dict(Counter(r['error_kind'] for r in results if r['error_kind']))
    metrics.update(model=model, constrained_decoding=True, num_ctx=num_ctx, num_predict=num_predict)
    write_json(folder / 'metrics.json', metrics)
    with (folder / 'review.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=['id', 'gold', 'prediction', 'notes'])
        writer.writeheader()
        for row in results: writer.writerow({'id': row['id'], 'gold': canonical(row['gold']), 'prediction': row['raw']})
    print(json.dumps(metrics, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', default='http://localhost:11434')
    parser.add_argument('--model', required=True)
    parser.add_argument('--data', required=True, help='prepared/validation.jsonl or test.jsonl')
    parser.add_argument('--output', required=True)
    parser.add_argument('--num-ctx', type=int, default=8192)
    parser.add_argument('--num-predict', type=int, default=1800)
    parser.add_argument('--allow-ai-reviewed', action='store_true', help='Explicitly allow AI text-reviewed experimental labels; not human ground truth.')
    args = parser.parse_args()
    evaluate(args.url, args.model, args.data, args.output, args.num_ctx, args.num_predict, args.allow_ai_reviewed)
