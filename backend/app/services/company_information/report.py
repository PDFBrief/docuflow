"""Readable A report: one section per notice requirement, quoting only the cited lines.

The stored units stay the full original paragraphs (search and drafting need them);
this module only decides what the person reads.
"""
import re

STATUS_LABELS = {
    # "Evidence found", not "requirement met": the cited text may say an item is missing.
    'supported': '근거 있음',
    'partial': '일부 근거',
    'missing_evidence': '직접 작성',
    'budget_exhausted': '시간 한도로 미확인',
    'validation_error': '확인 중 오류',
    'screening_unresolved': '판정 보류',
}
STATUS_ORDER = ['supported', 'partial', 'missing_evidence', 'budget_exhausted', 'validation_error', 'screening_unresolved']
EXCLUDED = ('not_applicable', 'invalid_requirement')
# Listed by title at the end instead of one empty section each.
COLLAPSED = ('budget_exhausted',)
# Items the uploaded documents do not answer are listed by title only, as a to-write list:
# an empty section per item with a "not found" sentence adds nothing for the reader.
LISTED = ('missing_evidence',)
STATUS_NOTES = {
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


SENTENCE_END = re.compile(r'(?:다\.|[.!?])(?=\s|$)|\n\s*\n')


def clean_cells(text):
    """A form row repeats one placeholder per cell: '회사명 | (영문) | (영문)' -> '회사명 | (영문)'."""
    if '|' not in text:
        return text
    cells = list(dict.fromkeys(c.strip() for c in text.split('|') if c.strip()))
    return ' | '.join(cells)


def expand_quote(paragraph, quote, limit=600):
    """The whole sentence(s) around a cited line.

    Quotes are single extracted lines, and PDF lines wrap mid-sentence. A table row is
    already a complete unit; prose is widened to the surrounding sentence boundaries.
    """
    start = paragraph.find(quote) if paragraph and quote else -1
    if start < 0:
        return quote
    end = start + len(quote)
    line_start = paragraph.rfind('\n', 0, start) + 1
    line_end = paragraph.find('\n', end); line_end = len(paragraph) if line_end < 0 else line_end
    if '|' in paragraph[line_start:line_end]:
        return paragraph[line_start:line_end]
    stops = [m.end() for m in SENTENCE_END.finditer(paragraph)]
    left = max([e for e in stops if e <= start], default=0)
    right = min([e for e in stops if e >= end], default=len(paragraph))
    if right - left > limit:
        return paragraph[line_start:line_end]
    return paragraph[left:right]


def _source_for(sources, part):
    source = sources.get(str(part.get('source_id')), {})
    if isinstance(source, list):
        # A paragraph may hold several cited ranges: use the one containing the quote.
        source = next((r for r in source if part.get('quote', '') in r.get('text', '')), source[0] if source else {})
    return source


def _evidence_lines(record, sources, repeated):
    """(part name -> evidence number, markdown lines) for the quotable cited sentences."""
    requirement = record.get('requirement', {})
    notice = clean_cells(requirement.get('requirement_quote', ''))
    numbers, lines = {}, []
    for part in record.get('parts', []):
        if not strip_repeated(part.get('quote', ''), repeated):
            continue
        source = _source_for(sources, part)
        paragraph = strip_repeated(source.get('text', ''), repeated)
        quote = expand_quote(paragraph, part.get('quote', ''))
        where = source.get('document_name', '업로드 자료')
        if source.get('page_number') is not None:
            where += f" {source['page_number']}쪽"
        label = clean_cells(part.get('part', ''))
        # The part is usually the notice line itself; repeating it adds nothing.
        # Full vs partial support is kept in the data, not printed: a "(일부)" mark reads as
        # doubt about the whole document.
        prefix = '' if ' '.join(label.split()) == ' '.join(notice.split()) else f'{one_line(label, 80)}: '
        numbers[part.get('part')] = len(lines) + 1
        lines.append(f"{len(lines) + 1}. {prefix}“{one_line(clean_cells(quote), 600)}” — {where}")
    return numbers, lines


def render_requirements(requirements, sources, repeated=frozenset()):
    """Markdown lines for bounded-v1 requirement records.

    Per requirement: the statement the chain wrote and the critic agent accepted, then
    the cited original sentences it rests on. `sources` maps paragraph_id -> ref(s).
    """
    shown = [r for r in requirements if r.get('status') not in EXCLUDED]
    # Checklist items (section extraction: submission documents, exclusion conditions) are stored
    # as excluded so every completion rule treats them as done. They are not listed in the
    # document; the header only counts them and points to the notice.
    checklist = [r for r in requirements if r.get('status') in EXCLUDED and is_checklist(r)]
    excluded = [r for r in requirements if r.get('status') in EXCLUDED and not is_checklist(r)]
    rendered = []
    for record in shown:
        status = record.get('status')
        numbers, evidence = _evidence_lines(record, sources, repeated)
        if status in ('supported', 'partial') and not evidence:
            status = 'missing_evidence_unquotable'   # only a page header was cited: not evidence
        rendered.append((record, status, numbers, evidence))
    effective = lambda st: 'missing_evidence' if st == 'missing_evidence_unquotable' else st
    counts = {s: sum(effective(st) == s for _, st, _, _ in rendered) for s in STATUS_ORDER}
    # Evidence strength is not labelled for the reader ("근거 있음" / "일부 근거" made every other
    # item look unsupported); the summary only says what was written and what is left to write.
    written = counts.pop('supported') + counts.pop('partial')
    summary = ' · '.join([f'회사 자료로 작성 {written}'] * bool(written) +
                         [f'{STATUS_LABELS[s]} {n}' for s, n in counts.items() if n])
    lines = ['', f'공고 요구사항 {len(shown)}개 — {summary}' if shown else '확인할 공고 요구사항이 없습니다.']
    notes = ([f'제출서류·신청 제외 조건 {len(checklist)}개는 공고문에서 확인'] if checklist else []) + \
            ([f'회사자료로 확인할 항목이 아닌 {len(excluded)}개 제외'] if excluded else [])
    if notes:
        lines[-1] += ' (' + ', '.join(notes) + ')'
    rank = {status: i for i, status in enumerate(STATUS_ORDER)}
    detailed = [item for item in rendered if effective(item[1]) not in COLLAPSED + LISTED]
    for record, status, numbers, evidence in sorted(detailed, key=lambda item: rank.get(effective(item[1]), len(rank))):
        requirement = record.get('requirement', {})
        label = '' if effective(status) in ('supported', 'partial') else f" — {STATUS_LABELS.get(effective(status), status)}"
        lines += ['', f"## {requirement.get('title') or '요구사항'}{label}"]
        notice = clean_cells(requirement.get('requirement_quote', ''))
        if notice:
            lines += ['', f"공고: {one_line(notice)}"]
        if status == 'missing_evidence_unquotable':
            lines += ['', '인용할 수 있는 근거 문장이 없어 근거로 보지 않았습니다.']
            continue
        statements = [s for s in record.get('statements', []) if s.get('text', '').strip()]
        if statements and evidence:
            written = []
            for statement in statements:
                refs = sorted({numbers[p] for p in statement.get('parts', []) if p in numbers})
                written.append(statement['text'].strip() + (' ' + ''.join(f'[{n}]' for n in refs) if refs else ''))
            lines += ['', ' '.join(written)]
        if evidence:
            lines += ['', '근거 원문:'] + evidence
        elif STATUS_NOTES.get(status):
            lines += ['', STATUS_NOTES[status]]
    to_write = [record for record, status, _, _ in rendered if effective(status) in LISTED]
    if to_write:
        lines += ['', f'## 직접 작성할 항목 ({len(to_write)}개)', '']
        lines += [f"- {one_line(r.get('requirement', {}).get('title') or r.get('requirement', {}).get('requirement_quote', ''), 80)}"
                  for r in to_write]
    unchecked = [record for record, status, _, _ in rendered if effective(status) in COLLAPSED]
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


def is_checklist(record):
    return (record.get('requirement') or {}).get('group') == 'checklist'


def has_requirement_records(requirements):
    return bool(requirements) and all(isinstance(r, dict) and 'parts' in r and 'status' in r for r in requirements)
