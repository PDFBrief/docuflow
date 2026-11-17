"""Create UNREVIEWED annotation requests from exported notice texts (no DB access)."""
import argparse
import json
from pathlib import Path
from core import canonical, quote_options, validate_payload


def prepare(source_path, output_path, max_chars=3500):
    target = Path(output_path)
    if target.exists(): raise ValueError('정답 초안을 덮어쓰지 않습니다.')
    result = []
    for line in Path(source_path).read_text(encoding='utf-8-sig').splitlines():
        if not line.strip(): continue
        notice = json.loads(line)
        if not notice.get('notice_id') or not notice.get('split_group'):
            raise ValueError('notice_id와 같은 양식군의 split_group이 필요합니다.')
        batch, size = [], 0
        def emit():
            if not batch: return
            quotes = quote_options(batch)
            if not quotes: return
            payload = {'announcement_sources': [{'id': s['id']} for s in batch], 'quote_options': quotes}
            validate_payload(payload)
            result.append({'id': f'{notice["notice_id"]}-batch-{len(result)+1}',
                'notice_id': notice['notice_id'], 'split_group': notice['split_group'],
                'reviewed': False, 'maximum': 8, 'input': payload, 'answer': None,
                'provenance': [{k: source.get(k) for k in ('id', 'document_name', 'page_number')} for source in batch],
                'review_notes': '원문 PDF와 표 머리글/적용 조건을 대조하고 정답 작성 후 reviewed=true. 요구가 8개를 넘으면 입력+정답을 함께 분할.'})
        for source in notice['sources']:
            if not isinstance(source.get('text'), str) or not source.get('id'):
                raise ValueError('출처 id/text가 필요합니다.')
            if len(source['text']) > max_chars:
                raise ValueError(f'{source["id"]}: 긴 블록. 표 머리글과 조건을 보존해 사람이 분할하세요.')
            if batch and size + len(source['text']) > max_chars:
                emit(); batch, size = [], 0
            batch.append(source); size += len(source['text'])
        emit()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('\n'.join(canonical(row) for row in result) + '\n', encoding='utf-8')
    print(f'{len(result)}개 검토 초안 작성. 아직 학습 가능한 정답 데이터가 아닙니다.')

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--sources', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--max-chars', type=int, default=3500)
    args = parser.parse_args()
    prepare(args.sources, args.output, args.max_chars)
