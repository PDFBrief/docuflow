"""Readable A report: one section per notice requirement, quoting only the cited lines.

The stored units stay the full original paragraphs (search and drafting need them);
this module only decides what the person reads.
"""
import re

STATUS_LABELS = {
    'supported': '확인됨',
    'partial': '일부 확인',
    'missing_evidence': '근거 없음',
    'budget_exhausted': '시간 한도로 미확인',
    'validation_error': '확인 중 오류',
    'screening_unresolved': '판정 보류',
}
STATUS_ORDER = ['supported', 'partial', 'missing_evidence', 'budget_exhausted', 'validation_error', 'screening_unresolved']
EXCLUDED = ('not_applicable', 'invalid_requirement')
# Listed by title at the end instead of one empty section each.
COLLAPSED = ('budget_exhausted',)
STATUS_NOTES = {
    'missing_evidence': '업로드한 자료에서 이 항목에 답하는 내용을 찾지 못했습니다.',
    'validation_error': '확인 중 오류가 발생했습니다.',
    'screening_unresolved': '회사자료로 확인할 항목인지 판정하지 못했습니다.',
}


def normalize_line(line):
    """Page numbers and dates differ per page; the repeated header/footer text does not."""
    return re.sub(r'\s+', ' ', re.sub(r'\d+', '#', line)).strip()


def repeated_lines(paragraphs):
    """Lines repeated on many pages of one document: page headers and footers.

    `paragraphs` are (page_number, content) pairs of one document version. A line
    counts when it appears on at least two pages and on at least half of the pages,
    so the rule follows each document's own layout rather than fixed phrases.
    """
    pages = {}
    for page, content in paragraphs:
        if page is None:
            continue
        for line in content.splitlines():
            key = normalize_line(line)
            if key and any(c.isalpha() for c in key):
                pages.setdefault(key, set()).add(page)
    total = len({page for page, _ in paragraphs if page is not None})
    if total < 2:
        return set()
    return {key for key, seen in pages.items() if len(seen) >= 2 and len(seen) * 2 >= total}


def strip_repeated(text, repeated):
    return '\n'.join(line for line in text.splitlines() if normalize_line(line) not in repeated).strip()


def one_line(text, limit=160):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def render_requirements(requirements, sources, repeated=frozenset()):
    """Markdown lines for bounded-v1 requirement records.

    `sources` maps paragraph_id -> {'document_name', 'page_number'} of the cited originals.
    """
    shown = [r for r in requirements if r.get('status') not in EXCLUDED]
    excluded = [r for r in requirements if r.get('status') in EXCLUDED]
    counts = {status: sum(r.get('status') == status for r in shown) for status in STATUS_ORDER}
    summary = ' · '.join(f'{STATUS_LABELS[s]} {n}' for s, n in counts.items() if n)
    lines = ['', f'공고 요구사항 {len(shown)}개 — {summary}' if shown else '확인할 공고 요구사항이 없습니다.']
    if excluded:
        lines[-1] += f' (회사자료로 확인할 항목이 아닌 {len(excluded)}개 제외)'
    rank = {status: i for i, status in enumerate(STATUS_ORDER)}
    detailed = [r for r in shown if r.get('status') not in COLLAPSED]
    for record in sorted(detailed, key=lambda r: rank.get(r.get('status'), len(rank))):
        requirement = record.get('requirement', {})
        status = record.get('status')
        lines += ['', f"## {requirement.get('title') or '요구사항'} — {STATUS_LABELS.get(status, status)}"]
        if requirement.get('requirement_quote'):
            lines += ['', f"공고: {one_line(requirement['requirement_quote'])}"]
        quoted = []
        for part in record.get('parts', []):
            quote = strip_repeated(part.get('quote', ''), repeated)
            if not quote:
                continue
            source = sources.get(str(part.get('source_id')), {})
            where = source.get('document_name', '업로드 자료')
            if source.get('page_number') is not None:
                where += f" {source['page_number']}쪽"
            mark = '' if part.get('status') == 'supported' else ' (일부)'
            quoted.append(f"- {one_line(part.get('part', ''), 80)}{mark}: “{one_line(quote, 400)}” — {where}")
        if quoted:
            lines += [''] + quoted
        elif STATUS_NOTES.get(status):
            lines += ['', STATUS_NOTES[status]]
    unchecked = [r for r in shown if r.get('status') in COLLAPSED]
    if unchecked:
        lines += ['', f'## 아직 확인하지 못한 항목 ({len(unchecked)}개)', '',
                  '처리 시간 한도로 이번에는 확인하지 못했습니다. 다시 생성하면 이미 확인한 항목은 건너뛰고 이어서 확인합니다.', '']
        lines += [f"- {one_line(r.get('requirement', {}).get('title') or r.get('requirement', {}).get('requirement_quote', ''), 80)}"
                  for r in unchecked]
    if excluded:
        lines += ['', '## 제외된 공고 문구', '',
                  '지원 내용 안내, 동의서 고지 문구, 서명·날짜 칸처럼 회사자료로 답할 내용이 아니라고 판정한 항목입니다.', '']
        lines += [f"- {one_line(r.get('requirement', {}).get('title') or r.get('requirement', {}).get('requirement_quote', ''), 80)}"
                  for r in excluded]
    return lines


def has_requirement_records(requirements):
    return bool(requirements) and all(isinstance(r, dict) and 'parts' in r and 'status' in r for r in requirements)
