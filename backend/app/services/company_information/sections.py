"""Notice requirements read by section instead of line by line.

A notice is split at its own headings (numbered titles, 【서식】, 붙임/참고, □/❍/m titles).
The model classifies each heading with the whole table of contents in view, and only
eligibility, evaluation, submission-document and form sections are extracted, each with
its own instruction. Documents and exclusions a company file cannot show become a
checklist that is listed, not searched or verified.

Measured with a trial run on two notices (2026-11-22): 82 -> 27 and
83 -> 25 requirements to verify, with every requirement checked by hand still present.
Rules below cover the mistakes the 4B model was seen to make; see the comments.

The prompts live in builder.request_system (stages in STAGES). A malformed answer after
the model call's retries raises SectionExtractionError: the caller then falls back to the
line-by-line outline, so a failure never drops a section silently.
"""
import collections
import os
import re

STAGES = ('section_classify', 'section_eligibility', 'section_evaluation', 'section_documents', 'section_form')
KINDS = ['eligibility', 'evaluation', 'documents', 'form', 'sector_list', 'other', 'not_heading']
EXTRACTED = ('eligibility', 'evaluation', 'documents', 'form')
CATEGORY = {'eligibility': 'eligibility', 'evaluation': 'applicant_requirement', 'form': 'applicant_requirement',
            'documents': 'applicant_requirement', 'sector_list': 'eligibility'}
MAX_ITEMS = 30
SEGMENT_CHARS = 2000      # with 3000 output tokens a request stays well inside an 8192 context
CLASSIFY_BATCH = 20
SPAN_CHARS = 600          # a requirement quote spanning cited lines of one paragraph


class SectionExtractionError(ValueError):
    pass


def model_override():
    """공고 구역 분류와 추출에 사용할 전용 모델 이름을 읽는다."""
    return os.getenv('COMPANY_INFORMATION_SECTION_MODEL', '').strip() or None


def enabled():
    return os.getenv('COMPANY_INFORMATION_SECTION_EXTRACTION', 'true').strip().lower() not in ('0', 'false', 'no', 'off')


# ---------- lines and headings ----------

def document_lines(rows):
    """Lines in stored order with their paragraph and offset; repeated lines of overlapping
    paragraphs (seen in both measured notices) are dropped."""
    result, seen = [], collections.defaultdict(set)
    for row in rows:
        document = row.get('document') or ''
        text = str(row.get('text', ''))
        position = 0
        for raw in text.splitlines(keepends=True):
            stripped = raw.strip()
            start = position + (raw.find(stripped) if stripped else 0)
            position += len(raw)
            if not stripped:
                continue
            key = re.sub(r'\s+', '', stripped)
            if len(key) >= 8:
                if key in seen[document]:
                    continue
                seen[document].add(key)
            result.append({'row': str(row['id']), 'document': document, 'text': stripped,
                           'start': start, 'end': start + len(stripped)})
    return result


HEADING = [
    re.compile(r'^【\s*서식[^】]*】'),
    re.compile(r'^\[?\s*(붙임|참고|별첨|별표|첨부)\s*\d*\s*\]?\s*\S'),
    re.compile(r'^(필독\s*사항|유의\s*사항|공\s*고\s*문)'),
    re.compile(r'^(\d{1,2}|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)(\.\s*|\s+)[가-힣A-Za-z]'),  # "1 사업개요", "4. 신청방법"; not "1)" or "2점"
    re.compile(r'^<[^>]{2,20}>$'),
]
BULLET_TITLE = re.compile(r'^(?:[m❍○◎]\s*[가-힣][가-힣 ·및]{1,14}|[□■◆▣]\s*[가-힣][^.。]{1,14})$')
LABELLED = re.compile(r'^[m❍○◎□■]\s*[가-힣][가-힣 ·]{1,9}\s*[:：]')  # "m 제출서류: …", "❍ 지원대상: …"


def is_candidate(text):
    if '|' in text:
        return False
    if LABELLED.match(text):
        return len(text) <= 90
    if len(text) > 45 or ':' in text or '：' in text:
        return False
    if re.match(r'^\d{2,6}\s', text):  # industry codes such as "45 자동차 및 부품 판매업"
        return False
    return any(p.match(text) for p in HEADING) or bool(BULLET_TITLE.match(text))


def candidates(lines):
    found, last_document = [], None
    for index, line in enumerate(lines):
        if line['document'] != last_document:
            found.append({'index': index, 'heading': '[문서] ' + line['document'], 'document_start': True})
            last_document = line['document']
        if is_candidate(line['text']):
            found.append({'index': index, 'heading': line['text'], 'document_start': False})
    for i, item in enumerate(found):
        item['id'] = f'H{i+1}'
        start = item['index'] + (0 if item['document_start'] else 1)
        item['preview'] = ' / '.join(l['text'] for l in lines[start:start + 6])[:120]
        item['heading'] = item['heading'][:70]
    return found


def obj(fields):
    return {'type': 'object', 'required': list(fields), 'additionalProperties': False, 'properties': fields}


def classify_schema(ids):
    return obj({'judgments': {'type': 'array', 'minItems': len(ids), 'maxItems': len(ids), 'items': obj({
        'id': {'type': 'string', 'enum': ids}, 'kind': {'type': 'string', 'enum': KINDS},
        'reason': {'type': 'string', 'maxLength': 120}})}})


# Headings the small model put in the wrong kind. The rule decides; the model's reason is kept.
SIGN_ONLY = re.compile(r'동의서|서약서|확약서|개인정보|동의\s*거부')
PROCEDURE = re.compile(r'선정평가(?!표)|평가\s*일자|평가\s*방법|평가\s*절차|위원회|동점|선정\s*발표|선정\s*방법|결과\s*통보|추진\s*절차|일정|문의'
                       r'|자격\s*검토|사전\s*검토|지원\s*기간|사업\s*목적|사\s*업\s*명|모집\s*기간')
SELF_SCORING = re.compile(r'자가\s*진단|평가표')


def classify(found, generate):
    toc = [c['heading'] for c in found]
    verdicts = {}
    for start in range(0, len(found), CLASSIFY_BATCH):
        batch = found[start:start + CLASSIFY_BATCH]
        ids = [c['id'] for c in batch]
        payload = {'toc': toc, 'items': [{'id': c['id'], 'heading': c['heading'], 'preview': c['preview']} for c in batch]}
        answer = generate('section_classify', payload, classify_schema(ids))
        seen = [j['id'] for j in answer['judgments']]
        if sorted(seen) != sorted(ids):
            raise SectionExtractionError('구역 분류 응답이 모든 제목을 한 번씩 판정하지 않았습니다.')
        verdicts.update({j['id']: j for j in answer['judgments']})
    for c in found:
        c['kind'], c['reason'] = verdicts[c['id']]['kind'], verdicts[c['id']]['reason']
        if c['document_start'] and c['kind'] == 'not_heading':
            c['kind'] = 'other'
    has_evaluation = any(c['kind'] == 'evaluation' for c in found)
    for c in found:
        rule = None
        if c['kind'] in EXTRACTED and (SIGN_ONLY.search(c['heading']) or PROCEDURE.search(c['heading'])):
            rule = 'other'
        elif c['kind'] == 'form' and has_evaluation and SELF_SCORING.search(c['heading']):
            rule = 'other'  # self-scoring sheets repeat the evaluation table
        if rule:
            c['rule'] = f"{c['kind']}->{rule}"
            c['kind'] = rule
    return found


def segments(lines, found):
    """Accepted headings split the text; a not_heading candidate stays inside the previous
    section. The heading line stays in the body: numbered headings often carry the content."""
    starts = [c for c in found if c['kind'] != 'not_heading']
    result = []
    for i, c in enumerate(starts):
        end = starts[i + 1]['index'] if i + 1 < len(starts) else len(lines)
        result.append({**c, 'lines': lines[c['index']:end]})
    return result


def chunks(body):
    current, size = [], 0
    for line in body:
        if current and size + len(line['text']) > SEGMENT_CHARS:
            yield current
            current, size = [], 0
        current.append(line)
        size += len(line['text'])
    if current:
        yield current


# ---------- extraction and clean-up ----------

def extract_schema(kind, ids):
    fields = {'title': {'type': 'string', 'minLength': 1, 'maxLength': 120},
              'query': {'type': 'string', 'minLength': 1, 'maxLength': 200},
              'line_ids': {'type': 'array', 'minItems': 1, 'maxItems': 6, 'items': {'type': 'string', 'enum': ids}}}
    if kind == 'eligibility':
        fields['condition'] = {'type': 'string', 'enum': ['required', 'excluded']}
    return obj({'items': {'type': 'array', 'minItems': 0, 'maxItems': MAX_ITEMS, 'items': obj(fields)}})


EXAMPLE = re.compile(r'\(예시\)|^\s*예시')
FORM_NOISE = re.compile(r'\(예시\)|년\s*월\s*일|\(인\)|\(직인\)|귀하|작성 가능|전원 작성')
FORM_NOISE_TITLE = re.compile(r'예시|사례|안내|요건|서명|날짜')
# Exclusions a company document can show (figures, ratios) are checked against the documents.
MEASURABLE = re.compile(r'부채비율|자본\s*잠식|매출|인원|업력|비율|%|창업\s*후')


def invented_numbers(title, quotes):
    cited = set(re.findall(r'\d+', ' '.join(quotes)))
    return any(n not in cited for n in re.findall(r'\d+', title))


def label_from(quotes, kind):
    """A plain title taken from the cited lines themselves."""
    for quote in quotes:
        # Leading score/number and bullet marks only: "의료·바이오" keeps its dot.
        cells = [re.sub(r'^[\s○❍□■•·‣\-*※]+', '', re.sub(r'^[\s(（]*\d+[)）]\s*', '', c)).strip() for c in quote.split('|')]
        cells = [re.sub(r'\s+', ' ', c) for c in cells if re.search(r'[가-힣]{2,}', c)]
        if cells:
            if kind == 'evaluation':
                return max(cells, key=len)[:80]   # the row's descriptive cell, not "인증 등"
            return cells[0][:80] if kind == 'form' else ' '.join(cells)[:80]
    return quotes[0][:80]


def clean(kind, title, quotes, counts):
    """None when the item is noise, else the title to keep."""
    if all(EXAMPLE.search(q) for q in quotes):
        counts['example'] += 1
        return None
    notes = all(q.lstrip().startswith('※') for q in quotes)
    # A ※ row of a document table ("※ 주관기관 필수, … 재무상태표 | 필 수") is a real document.
    if notes and (kind == 'evaluation' or (kind == 'documents' and not any('|' in q for q in quotes))):
        counts['footnote'] += 1
        return None
    if kind == 'form' and (FORM_NOISE_TITLE.search(title) or all(FORM_NOISE.search(q) for q in quotes)):
        counts['form_noise'] += 1
        return None
    # Score tables: the model recombined real numbers into wrong rules ("8인 이상 8점").
    # An evaluation title needs no figures, so any figure means the row's own label is used.
    if (kind == 'evaluation' and re.search(r'\d', title)) or invented_numbers(title, quotes):
        counts['title_replaced'] += 1
        return label_from(quotes, kind)
    return title


def extract_segment(segment, generate, counts):
    stage = 'section_' + segment['kind']
    items = []
    for part in chunks(segment['lines']):
        options = {f'L{i+1}': line for i, line in enumerate(part)}
        payload = {'section': segment['heading'], 'lines': [{'id': k, 'text': v['text']} for k, v in options.items()]}
        answer = generate(stage, payload, extract_schema(segment['kind'], list(options)))
        for item in answer['items']:
            cited = [options[i] for i in item['line_ids'] if i in options]
            if not cited:
                raise SectionExtractionError('추출 응답이 구역에 없는 원문 줄을 인용했습니다.')
            quotes = [line['text'] for line in cited]
            title = clean(segment['kind'], item['title'].strip(), quotes, counts)
            if title is None:
                continue
            items.append({'kind': segment['kind'], 'section': segment['heading'], 'title': title,
                          'query': item['query'].strip(), 'cited': cited, 'condition': item.get('condition')})
    if segment['kind'] == 'form':
        # An item that only cites the form's own title repeats what the form's other items cover.
        named = [i for i in items if i['cited'][0]['text'].startswith(segment['heading'][:12])]
        others = [i for i in items if i not in named]
        if named and others:
            others[0]['title'] = named[0]['title']  # keep the readable form name on an item with fields
            items = others
            counts['form_title_merged'] += len(named)
    return items


def group(item):
    """'write': search the company documents. 'checklist': listed for the applicant to tick."""
    if item['kind'] == 'documents':
        return 'checklist'
    if item['kind'] == 'eligibility' and item.get('condition') == 'excluded' and \
            not MEASURABLE.search(item['title'] + ' ' + ' '.join(l['text'] for l in item['cited'])):
        return 'checklist'
    return 'write'


def quote_of(cited, texts):
    """(paragraph id, exact quote): the span of the cited lines when they share a paragraph."""
    first = cited[0]
    same = [l for l in cited if l['row'] == first['row']]
    start, end = min(l['start'] for l in same), max(l['end'] for l in same)
    if end - start <= SPAN_CHARS:
        return first['row'], texts[first['row']][start:end]
    return first['row'], first['text']


# Screening criteria: the quote span stays exact; only the condition list handed to the
# screener is cleaned. Wrapped sentences are rejoined and score/table-only cells dropped.
BULLET = re.compile(r'^(?:[\u2460-\u2473]|[-\u2022\u00b7\u2023*\u203b\u25cb\u274d\u25ce\u25a1\u25a0\u25a3\u25c6]|m\s'
                    r'|\d{1,2}[.)]\s*|\(\d{1,2}\)|[\uac00-\ud558][.)]\s)')
SCORE_CELL = re.compile(r'[\s\d.,~%()\-\u2013\u223c점이상미만하초과배구간]*')


def hangul(text):
    """Hangul letters that are not part of a score band word (이상, 미만, 점 ...)."""
    return len(re.findall(r'[\uac00-\ud7a3]', re.sub(r'이상|미만|이하|초과|배점|점', '', text)))


def criteria_of(quote):
    """Conditions to verify: wrapped lines rejoined, score cells removed, near-empty lines dropped."""
    joined, table = [], []
    for raw in quote.splitlines():
        line = raw.strip()
        if not line:
            continue
        if '|' in line:
            cells = [c.strip() for c in line.split('|')]
            line = ' '.join(c for c in cells if c and not SCORE_CELL.fullmatch(re.sub(r'^[\u2460-\u2473]', '', c)))
            if line:
                joined.append(line); table.append(True)
            continue
        if joined and not table[-1] and not BULLET.match(line):
            joined[-1] += ' ' + line
        else:
            joined.append(line); table.append(False)
    found = [re.sub(r'\s+', ' ', line) for line in joined if hangul(line) >= 3]
    if not found:
        found = [line.strip() for line in quote.splitlines() if any(c.isalpha() for c in line)]
    return list(dict.fromkeys(found))


def normalized(title):
    return re.sub(r'[\W_]+', '', title.replace('(해당 시)', ''))


def extract_requirements(rows, generate, reviews, progress=None):
    """Requirement dicts in the outline format, plus 'group', 'section_kind', 'section'."""
    lines = document_lines(rows)
    if not lines:
        raise SectionExtractionError('공고 원문 줄이 없습니다.')
    texts = {str(row['id']): str(row.get('text', '')) for row in rows}
    found = classify(candidates(lines), generate)
    parts = [s for s in segments(lines, found) if s['kind'] in EXTRACTED or s['kind'] == 'sector_list']
    counts = collections.Counter()
    items, sectors = [], []
    total = sum(s['kind'] in EXTRACTED for s in parts)
    done = 0
    for segment in parts:
        if segment['kind'] == 'sector_list':
            sectors.append(segment)
            continue
        if progress:
            progress('requirements', done, total)
        items.extend(extract_segment(segment, generate, counts))
        done += 1
    if progress:
        progress('requirements', done, total)
    if sectors:
        # Industry tables: one question for the company instead of one per code row.
        items.append({'kind': 'sector_list', 'section': ', '.join(s['heading'] for s in sectors),
                      'title': '지원 대상 업종 해당 여부', 'query': '회사의 업종과 산업분류코드(KSIC), 주요 사업 분야',
                      'cited': [sectors[0]['lines'][0]], 'condition': 'required'})
    requirements, seen = [], {}
    for item in items:
        key = normalized(item['title'])
        if key in seen:
            row, quote = quote_of(item['cited'], texts)
            seen[key].setdefault('duplicate_source_refs', []).append({'notice_id': row, 'quote': quote})
            counts['same_title'] += 1
            continue
        row, quote = quote_of(item['cited'], texts)
        requirement = {'category': CATEGORY[item['kind']], 'title': item['title'], 'query': item['query'],
                       'notice_ids': [row], 'requirement_quote': quote, 'group': group(item),
                       'section_kind': item['kind'], 'section': item['section'],
                       'criteria': criteria_of(quote)}
        if item.get('condition'):
            requirement['condition'] = item['condition']
        seen[key] = requirement
        requirements.append(requirement)
    if not any(r['group'] == 'write' for r in requirements):
        raise SectionExtractionError('구역 기반 추출에서 작성 항목을 찾지 못했습니다.')
    reviews.append({'reason': 'section_extraction', 'sections': [
        {'heading': c['heading'], 'kind': c['kind'], **({'rule': c['rule']} if c.get('rule') else {})}
        for c in found if c['kind'] != 'not_heading'], 'cleanup': dict(counts),
        'write': sum(r['group'] == 'write' for r in requirements),
        'checklist': sum(r['group'] == 'checklist' for r in requirements)})
    return requirements


def is_checklist(requirement):
    return (requirement or {}).get('group') == 'checklist'
