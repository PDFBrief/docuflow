"""Offline data contract, grouped split and conservative extraction metrics. No GPU imports."""
import copy
import hashlib
import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONTRACT = json.loads((ROOT / 'contract.json').read_text(encoding='utf-8'))
REQUIREMENT_CATEGORIES = {'applicant_requirement', 'company_information', 'eligibility'}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def read_jsonl(path):
    rows = []
    for number, line in enumerate(Path(path).read_text(encoding='utf-8-sig').splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                raise ValueError(f'{path}:{number}: JSON 오류') from exc
    return rows


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def quote_options(sources):
    """Same exact line/400-character span rule as production outline_options."""
    result = []
    for source in sources:
        for line in source['text'].splitlines(keepends=True):
            for start in range(0, len(line), 400):
                quote = line[start:start + 400].strip()
                if any(c.isalpha() for c in quote):
                    result.append({'id': f'Q{len(result)+1}', 'source_id': source['id'], 'text': quote})
    return result


def schema_for(payload, maximum=8):
    schema = copy.deepcopy(CONTRACT['template_schema'])
    sections = schema['properties']['sections']
    sections['maxItems'] = maximum
    props = sections['items']['properties']
    props['notice_ids']['items']['enum'] = [s['id'] for s in payload['announcement_sources']]
    props['requirement_quote']['enum'] = [q['id'] for q in payload['quote_options']]
    return schema


def validate_payload(payload):
    if not isinstance(payload, dict) or set(payload) != {'announcement_sources', 'quote_options'}:
        raise ValueError('input에는 announcement_sources와 quote_options만 허용됩니다.')
    sources = payload['announcement_sources']
    quotes = payload['quote_options']
    if not isinstance(sources, list) or not sources or not isinstance(quotes, list) or not quotes:
        raise ValueError('출처 또는 인용 선택지가 비었습니다.')
    if any(not isinstance(s, dict) or set(s) != {'id'} or not isinstance(s['id'], str) or not s['id'].strip() for s in sources):
        raise ValueError('잘못된 출처 ID')
    ids = [s['id'] for s in sources]
    if len(ids) != len(set(ids)):
        raise ValueError('중복 출처 ID')
    seen = set()
    for quote in quotes:
        if not isinstance(quote, dict) or set(quote) != {'id', 'source_id', 'text'}:
            raise ValueError('잘못된 인용 선택지')
        if (not isinstance(quote['id'], str) or not quote['id'].strip() or quote['id'] in seen
                or quote['source_id'] not in ids or not isinstance(quote['text'], str)
                or not any(c.isalpha() for c in quote['text'])):
            raise ValueError('중복 인용 ID / 잘못된 출처 / 빈 원문')
        seen.add(quote['id'])


def validate_answer(answer, payload, maximum=8):
    import jsonschema
    jsonschema.validate(answer, schema_for(payload, maximum))
    options = {q['id']: q for q in payload['quote_options']}
    for section in answer['sections']:
        for field in ('title', 'query'):
            if not section[field].strip():
                raise ValueError('빈 제목/검색어')
        source = options[section['requirement_quote']]['source_id']
        if section['notice_ids'] != [source]:
            raise ValueError('인용과 출처 ID가 다릅니다. 정확한 단일 출처를 지정하세요.')
    keys = [(s['category'], s['requirement_quote'], s['title']) for s in answer['sections']]
    if len(keys) != len(set(keys)):
        raise ValueError('중복 추출 정답')


def validate_rows(rows, require_review=True, allow_ai_reviewed=False):
    seen = set()
    if not rows:
        raise ValueError('데이터가 없습니다.')
    for row in rows:
        for key in ('id', 'notice_id', 'split_group'):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f'필수 식별자 누락: {key}')
        if row['id'] in seen:
            raise ValueError('중복 sample ID: ' + row['id'])
        seen.add(row['id'])
        if require_review and row.get('reviewed') is not True:
            if not (allow_ai_reviewed and row.get('ai_review_status') == 'text_review_passed'
                    and row.get('ai_review_version') and row.get('ai_review_notes')):
                raise ValueError('사람 검토 미완료: ' + row['id'] + ' (AI 검토본 실험은 allow_ai_reviewed를 명시적으로 켜야 합니다.)')
        if row.get('maximum', 8) != 8:
            raise ValueError('운영 형식과 일치하도록 묶음당 maximum=8을 사용하세요.')
        validate_payload(row['input'])
        validate_answer(row['answer'], row['input'])


def split_rows(rows, seed=42, allow_ai_reviewed=False):
    """Split entire template families. Fail on known cross-family duplicates."""
    validate_rows(rows, allow_ai_reviewed=allow_ai_reviewed)
    groups = sorted({r['split_group'] for r in rows})
    if len(groups) < 3:
        raise ValueError('학습/검증/시험 분리를 위해 최소 3개 양식 그룹이 필요합니다.')
    notice_groups, fingerprints = {}, {}
    for row in rows:
        group = row['split_group']
        if row['notice_id'] in notice_groups and notice_groups[row['notice_id']] != group:
            raise ValueError('같은 공고가 여러 split_group에 있습니다.')
        notice_groups[row['notice_id']] = group
        # Normalise away arbitrary source/quote IDs; exact duplicate source batches
        # across different families must be grouped together or removed by a human.
        fingerprint = digest([' '.join(q['text'].split()) for q in row['input']['quote_options']])
        if fingerprint in fingerprints and fingerprints[fingerprint] != group:
            raise ValueError('서로 다른 그룹에 동일 원문 묶음이 있습니다. split_group을 통합하세요.')
        fingerprints[fingerprint] = group
    random.Random(seed).shuffle(groups)
    test_count = max(1, round(len(groups) * .15))
    val_count = max(1, round(len(groups) * .15))
    membership = {g: ('test' if i < test_count else 'validation' if i < test_count + val_count else 'train') for i, g in enumerate(groups)}
    result = {name: [r for r in rows if membership[r['split_group']] == name] for name in ('train', 'validation', 'test')}
    if not all(result.values()):
        raise ValueError('빈 split이 있습니다.')
    return result


def prompt_messages(row):
    return [{'role': 'system', 'content': extraction_system()},
            {'role': 'user', 'content': canonical({
                'input': row['input'],
                'output_schema': schema_for(row['input'], row.get('maximum', 8)),
                'instruction': 'output_schema를 따르는 JSON 객체 하나만 반환하세요. 정답 필드 외 설명과 코드 펜스를 넣지 마세요.'})}]


def extraction_system():
    return CONTRACT['system'] + '\n' + CONTRACT.get('training_instructions', '')


def prediction_error_kind(error):
    """Stable categories for diagnostics; this is not a semantic judge."""
    import jsonschema
    if isinstance(error, json.JSONDecodeError):
        return 'invalid_json'
    if isinstance(error, jsonschema.ValidationError):
        return 'category_mismatch' if error.validator == 'enum' and 'category' in list(error.absolute_path) else 'schema_error'
    message = str(error)
    if '출력 한도' in message or '미완성' in message:
        return 'output_truncated'
    if '출처' in message or '인용' in message:
        return 'source_error'
    return 'answer_validation_error'


def render_prompt(tokenizer, row):
    return tokenizer.apply_chat_template(prompt_messages(row), tokenize=False, add_generation_prompt=True)


def training_tokens(tokenizer, row, max_length, max_new_tokens):
    prompt = render_prompt(tokenizer, row)
    full = tokenizer.apply_chat_template(prompt_messages(row) + [
        {'role': 'assistant', 'content': canonical(row['answer'])}], tokenize=False, add_generation_prompt=False)
    prefix = tokenizer(prompt, add_special_tokens=False)['input_ids']
    ids = tokenizer(full, add_special_tokens=False)['input_ids']
    if ids[:len(prefix)] != prefix:
        raise ValueError('채팅 템플릿의 prompt/assistant 경계가 일치하지 않습니다.')
    if len(ids) > max_length or len(prefix) + max_new_tokens > max_length:
        raise ValueError(f'{row["id"]}: 토큰 초과. 원문과 정답을 함께 검토해 작은 묶음으로 재작성하세요. 자동 절단하지 않습니다.')
    if len(ids) - len(prefix) > max_new_tokens:
        raise ValueError(f'{row["id"]}: 정답이 생성 한도보다 깁니다.')
    labels = [-100] * len(prefix) + ids[len(prefix):]
    if not any(value != -100 for value in labels):
        raise ValueError('학습할 정답 토큰이 없습니다.')
    return {'input_ids': ids, 'attention_mask': [1] * len(ids), 'labels': labels}


def citation_counts(gold, prediction):
    """Quote-level multiset matching; not a semantic requirement correctness score."""
    from collections import Counter
    def keys(answer):
        return Counter((s['category'], s['requirement_quote']) for s in answer['sections']
                       if s['category'] in REQUIREMENT_CATEGORIES)
    g, p = keys(gold), keys(prediction)
    tp = sum((g & p).values())
    return {'tp': tp, 'fp': sum(p.values()) - tp, 'fn': sum(g.values()) - tp}


def aggregate_metrics(records):
    tp = sum(r['counts']['tp'] for r in records)
    fp = sum(r['counts']['fp'] for r in records)
    fn = sum(r['counts']['fn'] for r in records)
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    return {'samples': len(records), 'schema_valid_rate': sum(r['valid'] for r in records) / len(records) if records else None,
            'quote_category_precision': precision, 'quote_category_recall': recall,
            'quote_category_f1': 2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else None,
            'tp': tp, 'fp': fp, 'fn': fn,
            'warning': '자동 점수는 인용+분류 일치만 평가합니다. 요구 분해·조건 보존·검색어 품질은 review.csv를 사람이 평가하세요.'}
