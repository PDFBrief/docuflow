"""Colab CLI: prepare -> baseline -> train -> evaluate -> merge. Heavy imports are lazy."""
import argparse
import csv
import gc
import importlib.metadata
import json
import os
import random
import time
from pathlib import Path
from core import (CONTRACT, aggregate_metrics, canonical, citation_counts, digest, read_jsonl,
                  render_prompt, split_rows, training_tokens, validate_answer, validate_rows, write_json, prediction_error_kind)


def configuration(path):
    config = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if config['max_new_tokens'] >= config['max_length']:
        raise ValueError('max_new_tokens must be smaller than max_length')
    if not config.get('base_revision') or config['base_revision'] == 'main':
        raise ValueError('먼저 원본 모델의 commit SHA를 고정하세요.')
    return config


def tokenizer_for(config):
    from transformers import AutoTokenizer
    tokenizer = AutoTokenizer.from_pretrained(config['base_model'], revision=config['base_revision'])
    if not tokenizer.chat_template or tokenizer.eos_token_id is None:
        raise ValueError('모델의 채팅 템플릿/EOS가 필요합니다.')
    tokenizer.pad_token = tokenizer.eos_token
    tokenizer.padding_side = 'right'
    return tokenizer


def prepared(config):
    folder = Path(config['output_dir']) / 'prepared'
    manifest = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    if manifest['config_fingerprint'] != config_fingerprint(config) or manifest['contract'] != digest(CONTRACT):
        raise ValueError('모델·데이터·길이 설정이 바뀌었습니다. 새 output_dir에서 prepare를 실행하세요.')
    raw = read_jsonl(config['data_path'])
    if manifest['data_digest'] != digest(raw):
        raise ValueError('데이터가 prepare 이후 바뀌었습니다. 새 실험 디렉터리를 사용하세요.')
    splits = {name: read_jsonl(folder / f'{name}.jsonl') for name in ('train', 'validation', 'test')}
    return splits, manifest


def config_fingerprint(config):
    return digest({k: v for k, v in config.items() if k not in ('data_path', 'output_dir')})


def prepare(config):
    rows = read_jsonl(config['data_path'])
    validate_rows(rows, allow_ai_reviewed=config.get('allow_ai_reviewed', False))
    if len({r['split_group'] for r in rows}) < 20 and not config.get('smoke_test', False):
        raise ValueError('본 실험은 최소 20개 양식 그룹으로 시작하세요. 작동 확인만 하려면 smoke_test=true. 이는 충분한 학습량 보장이 아닙니다.')
    if any(r.get('synthetic_demo') for r in rows) and not config.get('smoke_test'):
        raise ValueError('가상 예제는 본 학습/성능 주장에 사용할 수 없습니다.')
    splits = split_rows(rows, config['seed'], allow_ai_reviewed=config.get('allow_ai_reviewed', False))
    tokenizer = tokenizer_for(config)
    lengths = []
    for row in rows:
        encoded = training_tokens(tokenizer, row, config['max_length'], config['max_new_tokens'])
        lengths.append({'id': row['id'], 'tokens': len(encoded['input_ids']),
                        'completion_tokens': sum(x != -100 for x in encoded['labels'])})
    folder = Path(config['output_dir']) / 'prepared'
    if (folder / 'manifest.json').exists():
        raise ValueError('이미 준비된 실험입니다. 덮어쓰기 대신 새 output_dir를 사용하세요.')
    folder.mkdir(parents=True, exist_ok=True)
    for name, values in splits.items():
        (folder / f'{name}.jsonl').write_text('\n'.join(canonical(r) for r in values) + '\n', encoding='utf-8')
    manifest = {'config_fingerprint': config_fingerprint(config), 'data_digest': digest(rows),
                'contract': digest(CONTRACT), 'base_model': config['base_model'], 'revision': config['base_revision'],
                'seed': config['seed'], 'split_groups': {name: sorted({r['split_group'] for r in values}) for name, values in splits.items()},
                'sample_counts': {name: len(values) for name, values in splits.items()}, 'lengths': lengths,
                'smoke_test': bool(config.get('smoke_test')), 'review_policy': 'ai_text_review_allowed' if config.get('allow_ai_reviewed') else 'human_review_required',
                'human_reviewed_samples': sum(r.get('reviewed') is True for r in rows),
                'ai_reviewed_samples': sum(r.get('ai_review_status') == 'text_review_passed' for r in rows)}
    write_json(folder / 'manifest.json', manifest)
    write_json(Path(config['output_dir']) / 'config.lock.json', config)
    versions = {}
    for name in ('torch', 'transformers', 'peft', 'accelerate', 'bitsandbytes', 'datasets', 'jsonschema'):
        versions[name] = importlib.metadata.version(name)
    write_json(Path(config['output_dir']) / 'versions.json', versions)
    print(json.dumps(manifest['sample_counts'], ensure_ascii=False))


def load_model(config, training=False, adapter=False):
    import torch
    from transformers import AutoModelForCausalLM, BitsAndBytesConfig
    from peft import PeftModel, prepare_model_for_kbit_training, LoraConfig, get_peft_model
    if not torch.cuda.is_available():
        raise RuntimeError('GPU 런타임으로 변경하세요. CPU 학습은 시작하지 않습니다.')
    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    model = AutoModelForCausalLM.from_pretrained(
        config['base_model'], revision=config['base_revision'], device_map={'': 0},
        quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type='nf4',
            bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype),
        torch_dtype=dtype, attn_implementation='sdpa')
    if training:
        model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
        model = get_peft_model(model, LoraConfig(r=config['lora_r'], lora_alpha=config['lora_alpha'],
            lora_dropout=.05, target_modules=['q_proj', 'k_proj', 'v_proj', 'o_proj', 'gate_proj', 'up_proj', 'down_proj'],
            bias='none', task_type='CAUSAL_LM'))
        model.config.use_cache = False
    elif adapter:
        model = PeftModel.from_pretrained(model, str(Path(config['output_dir']) / 'adapter'))
    return model, dtype


def evaluation_identity(config, manifest, kind, split):
    import hashlib
    identity = {key: manifest[key] for key in ('config_fingerprint', 'contract', 'data_digest')}
    identity.update(kind=kind, split=split, model_revision=config['base_revision'])
    if kind == 'finetuned':
        folder = Path(config['output_dir']) / 'adapter'
        files = sorted(p for p in folder.iterdir() if p.name == 'adapter_config.json' or p.suffix in ('.safetensors', '.bin'))
        if not any(p.suffix in ('.safetensors', '.bin') for p in files):
            raise ValueError('저장된 학습 어댑터 가중치가 없습니다.')
        hashes = {}
        for path in files:
            sha = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    sha.update(chunk)
            hashes[path.name] = sha.hexdigest()
        identity['adapter_hashes'] = hashes
    return identity


def resume_predictions(folder, rows, identity, resume=False):
    """Validate the exact saved prefix; never skip or repair an unknown sample."""
    if folder.exists() and not resume:
        raise ValueError('평가 결과를 덮어쓰지 않습니다. 중단된 평가는 --resume으로 재개하세요: ' + str(folder))
    path = folder / 'predictions.json'
    metadata = folder / 'evaluation-state.json'
    legacy = folder.exists() and not metadata.exists()
    if metadata.exists():
        state = json.loads(metadata.read_text(encoding='utf-8'))
        if state['identity'] != identity:
            raise ValueError('기존 평가의 데이터·모델·프롬프트 또는 어댑터가 다릅니다. 재개를 중단합니다.')
        legacy = state.get('legacy_results_adopted', False)
    saved = json.loads(path.read_text(encoding='utf-8')) if path.exists() else []
    if not isinstance(saved, list) or len(saved) > len(rows):
        raise ValueError('저장된 평가 결과의 형식·개수가 잘못되었습니다.')
    for record, row in zip(saved, rows):
        if any(record.get(key) != row.get(key) for key in ('id', 'notice_id', 'split_group')) or record.get('gold') != row['answer']:
            raise ValueError('저장 결과의 표본 순서·정답이 현재 시험 자료와 다릅니다.')
        if not isinstance(record.get('raw'), str) or not isinstance(record.get('valid'), bool):
            raise ValueError('저장 결과가 불완전합니다.')
        if record['valid']:
            parsed = json.loads(record['raw'])
            validate_answer(parsed, row['input'])
            if parsed != record.get('prediction'):
                raise ValueError('저장된 원시 출력과 prediction이 다릅니다.')
        expected = citation_counts(row['answer'], record['prediction'] if record['valid'] else {'sections': []})
        if expected != record.get('counts'):
            raise ValueError('저장된 평가 점수가 원본 결과와 다릅니다.')
        record.setdefault('error_kind', 'legacy_validation_error' if not record['valid'] else None)
    metrics_path = folder / 'metrics.json'
    if metrics_path.exists():
        metrics = json.loads(metrics_path.read_text(encoding='utf-8'))
        if len(saved) != len(rows) or metrics.get('samples') != len(rows) or any(
            metrics.get(key) != identity[key] for key in ('kind', 'split', 'model_revision', 'data_digest')):
            raise ValueError('완료된 평가 지표가 현재 결과·설정과 다릅니다.')
    folder.mkdir(parents=True, exist_ok=True)
    if resume and saved and not metrics_path.exists():
        import shutil
        shutil.copy2(path, folder / f'predictions-before-resume-{time.time_ns()}.json')
    write_json(metadata, {'identity': identity, 'legacy_results_adopted': legacy,
                         'note': '이전 버전 결과는 표본·정답·원시출력·점수를 대조해 인계했습니다. 당시 어댑터 해시는 기록되지 않아 소급 입증할 수 없습니다.' if legacy else None})
    return saved, legacy, metrics_path.exists()


def evaluate(config, kind='baseline', split='validation', model=None, tokenizer=None, destination=None, resume=False):
    splits, manifest = prepared(config)
    folder = Path(destination or (Path(config['output_dir']) / 'evaluation' / f'{kind}-{split}'))
    identity = evaluation_identity(config, manifest, kind, split)
    predictions, legacy, completed = resume_predictions(folder, splits[split], identity, resume)
    if completed:
        print('이미 완료된 평가를 유지합니다:', folder, flush=True)
        print((folder / 'metrics.json').read_text(encoding='utf-8'))
        return
    resumed_count = len(predictions)
    print(f'평가 재개: 저장 {resumed_count} / 전체 {len(splits[split])}, 남은 {len(splits[split])-resumed_count}', flush=True)
    import torch
    from transformers import set_seed
    set_seed(config['seed'])
    tokenizer = tokenizer or tokenizer_for(config)
    owned_model = model is None
    if owned_model:
        model, _ = load_model(config, adapter=(kind == 'finetuned'))
    model.eval()
    old_cache = model.config.use_cache
    model.config.use_cache = True
    try:
        for row in splits[split][resumed_count:]:
            inputs = tokenizer(render_prompt(tokenizer, row), return_tensors='pt', add_special_tokens=False).to('cuda:0')
            if inputs['input_ids'].shape[1] + config['max_new_tokens'] > config['max_length']:
                raise ValueError('입력 길이 변경 감지: ' + row['id'])
            torch.cuda.synchronize()
            started = time.perf_counter()
            with torch.inference_mode():
                ids = model.generate(**inputs, do_sample=False, max_new_tokens=config['max_new_tokens'],
                    pad_token_id=tokenizer.pad_token_id, eos_token_id=tokenizer.eos_token_id)
            torch.cuda.synchronize()
            elapsed = time.perf_counter() - started
            generated = ids[0, inputs['input_ids'].shape[1]:]
            raw = tokenizer.decode(generated, skip_special_tokens=True)
            truncated = len(generated) >= config['max_new_tokens'] and int(generated[-1]) != tokenizer.eos_token_id
            answer, valid, error, error_kind = None, False, None, None
            try:
                if truncated:
                    raise ValueError('출력 한도 도달')
                answer = json.loads(raw)  # no auto repair: malformed output is a failure
                validate_answer(answer, row['input'])
                valid = True
            except (ValueError, TypeError, KeyError) as exc:
                error = str(exc)
                error_kind = prediction_error_kind(exc)
            except Exception as exc:
                # jsonschema validation errors; unexpected CUDA/model errors above propagate.
                import jsonschema
                if not isinstance(exc, jsonschema.ValidationError): raise
                error = str(exc).splitlines()[0]
                error_kind = prediction_error_kind(exc)
            # Invalid outputs count as missing every gold requirement; no silent skipping.
            counts = citation_counts(row['answer'], answer if valid else {'sections': []})
            predictions.append({'id': row['id'], 'notice_id': row['notice_id'], 'split_group': row['split_group'],
                'valid': valid, 'truncated': truncated, 'error': error, 'error_kind': error_kind, 'raw': raw, 'prediction': answer,
                'gold': row['answer'], 'counts': counts, 'elapsed_seconds': elapsed, 'new_tokens': len(generated)})
            write_json(folder / 'predictions.json', predictions)
            print(f'평가 저장: {len(predictions)} / {len(splits[split])} | {row["id"]} | valid={valid}', flush=True)
        metrics = aggregate_metrics(predictions)
        from collections import Counter
        metrics['error_counts'] = dict(Counter(r['error_kind'] for r in predictions if r['error_kind']))
        metrics['valid_but_citation_mismatch'] = sum(r['valid'] and (r['counts']['fp'] or r['counts']['fn']) > 0 for r in predictions)
        metrics.update(kind=kind, split=split, model_revision=config['base_revision'],
                       data_digest=manifest['data_digest'], mean_seconds=sum(r['elapsed_seconds'] for r in predictions)/len(predictions),
                       constrained_decoding=False, smoke_test=manifest['smoke_test'])
        metrics.update(resumed_samples=resumed_count, newly_evaluated_samples=len(predictions)-resumed_count,
                       legacy_results_adopted=legacy)
        write_json(folder / 'metrics.json', metrics)
        with (folder / 'review.csv').open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=['id', 'gold', 'prediction', 'valid', 'missing_requirements',
                'extra_requirements', 'conditions_preserved', 'source_correct', 'query_useful', 'error_kind', 'error', 'notes'])
            writer.writeheader()
            for row in predictions:
                writer.writerow({'id': row['id'], 'gold': canonical(row['gold']), 'prediction': row['raw'], 'valid': row['valid'], 'error_kind': row['error_kind'], 'error': row['error']})
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    finally:
        model.config.use_cache = old_cache
        if owned_model:
            del model
            gc.collect()
            torch.cuda.empty_cache()


class CompletionCollator:
    def __init__(self, pad_token_id): self.pad_token_id = pad_token_id
    def __call__(self, examples):
        import torch
        size = max(len(r['input_ids']) for r in examples)
        result = {}
        for key, pad in [('input_ids', self.pad_token_id), ('attention_mask', 0), ('labels', -100)]:
            result[key] = torch.tensor([r[key] + [pad] * (size - len(r[key])) for r in examples])
        return result


def train(config, resume=False):
    import torch
    from datasets import Dataset
    from transformers import Trainer, TrainingArguments, set_seed
    from transformers.trainer_utils import get_last_checkpoint
    splits, _ = prepared(config)
    if not (Path(config['output_dir']) / 'evaluation/baseline-validation/metrics.json').exists():
        raise ValueError('같은 데이터의 baseline 평가를 먼저 실행하세요.')
    set_seed(config['seed'])
    tokenizer = tokenizer_for(config)
    datasets = {name: Dataset.from_list([training_tokens(tokenizer, row, config['max_length'], config['max_new_tokens'])
                for row in splits[name]]) for name in ('train', 'validation')}
    model, dtype = load_model(config, training=True)
    model.print_trainable_parameters()
    training_dir = Path(config['output_dir']) / 'checkpoints'
    checkpoint = get_last_checkpoint(str(training_dir)) if training_dir.exists() else None
    if checkpoint and not resume:
        raise ValueError('체크포인트가 있습니다. --resume을 사용하세요.')
    if resume and checkpoint is None:
        raise ValueError('재개할 체크포인트가 없습니다.')
    args = TrainingArguments(
        output_dir=str(training_dir), num_train_epochs=config['epochs'],
        per_device_train_batch_size=1, per_device_eval_batch_size=1,
        gradient_accumulation_steps=config['gradient_accumulation_steps'], learning_rate=config['learning_rate'],
        warmup_ratio=.05, weight_decay=.01, lr_scheduler_type='cosine',
        bf16=dtype == torch.bfloat16, fp16=dtype == torch.float16,
        gradient_checkpointing=True, gradient_checkpointing_kwargs={'use_reentrant': False},
        optim='paged_adamw_8bit', max_grad_norm=1., logging_steps=1,
        eval_strategy='epoch', save_strategy='steps', save_steps=config['save_steps'], save_total_limit=2,
        report_to='none', prediction_loss_only=True, seed=config['seed'], data_seed=config['seed'])
    trainer = Trainer(model=model, args=args, train_dataset=datasets['train'], eval_dataset=datasets['validation'],
                      data_collator=CompletionCollator(tokenizer.pad_token_id), processing_class=tokenizer)
    trainer.train(resume_from_checkpoint=checkpoint if resume else None)
    trainer.save_model(str(Path(config['output_dir']) / 'adapter'))
    tokenizer.save_pretrained(Path(config['output_dir']) / 'adapter')
    write_json(Path(config['output_dir']) / 'train_metrics.json', trainer.state.log_history)
    print('어댑터 저장 완료. evaluate 명령으로 같은 validation을 비교하세요.')


def merge(config):
    import torch
    from transformers import AutoModelForCausalLM
    from peft import PeftModel
    prepared(config)
    destination = Path(config['output_dir']) / 'merged'
    if destination.exists(): raise ValueError('병합 모델을 덮어쓰지 않습니다.')
    # Merge into unquantized original weights, not into the NF4 training model.
    base = AutoModelForCausalLM.from_pretrained(config['base_model'], revision=config['base_revision'],
        torch_dtype=torch.float16, device_map={'': 'cpu'}, low_cpu_mem_usage=True)
    model = PeftModel.from_pretrained(base, str(Path(config['output_dir']) / 'adapter')).merge_and_unload()
    model.save_pretrained(destination, safe_serialization=True, max_shard_size='2GB')
    tokenizer_for(config).save_pretrained(destination)
    print('병합 모델 저장:', destination)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['prepare', 'baseline', 'train', 'evaluate', 'merge'])
    parser.add_argument('--config', required=True)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--split', choices=['validation', 'test'], default='validation')
    args = parser.parse_args()
    config = configuration(args.config)
    if args.action == 'prepare': prepare(config)
    elif args.action == 'train': train(config, args.resume)
    elif args.action == 'merge': merge(config)
    else: evaluate(config, 'baseline' if args.action == 'baseline' else 'finetuned', args.split, resume=args.resume)

if __name__ == '__main__': main()
