"""한글 원본의 편집 가능한 위치를 ID로 관리하고 검증된 내용만 반영합니다.

위치 추출에는 항목명 사전이나 빈칸 정규식을 사용하지 않습니다.
라이브러리로 읽은 셀·문단의 전체 텍스트와 주변 구조를 모델에 제공합니다.
초안 작성에서는 한글 누름틀(필드) 위치에만 씁니다. 표 셀·본문 문단은 form_slots·body_regions가 정합니다.
"""
import hashlib
import logging
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from hwpx.opc.security import guard_xml_bytes, guard_zip_file, read_member

from .doc_draft_hancom import (
    as_hwpx, native_form_tables, _name, _paragraph_text, _SECTION, _SAFE_PARAGRAPH_TAGS,
)

log = logging.getLogger(__name__)


def _identity(version_id, locator):
    return hashlib.sha256(f"{version_id}:{locator}".encode()).hexdigest()[:24]


def location_inventory(data: bytes, suffix: str, version_id: str) -> list[dict]:
    """원본의 편집 가능한 모든 셀과 최상위 문단을 구조 좌표로 식별합니다."""
    source = as_hwpx(data, suffix)
    tables, _ = native_form_tables(source, '.hwpx')
    locations = []
    for table in tables:
        si, ti = table['section_index'], table['table_index']
        structure = table['structure']
        for cell in structure['cells']:
            row, col = cell['row'], cell['column']
            if [row, col] not in structure['editable_cells']:
                continue
            target = {
                'kind': 'hancom_location', 'location_kind': 'table_cell',
                'section_index': si, 'table_index': ti, 'row': row, 'column': col,
                'original_text': cell['text'],
            }
            target['target_id'] = _identity(version_id, f's{si}/t{ti}/r{row}/c{col}')
            locations.append({
                'target': target, 'context': {
                    'table_title': structure.get('title'), 'parent_table': structure.get('parent'),
                    'nearby_cells': [c for c in structure['cells'] if c != cell and (
                        abs(c['row'] - row) <= 1 or (c['column'] <= col < c['column'] + c['column_span']
                                                   and c['row'] < row))][-16:],
                },
            })
    with ZipFile(BytesIO(source)) as archive:
        guard_zip_file(archive)
        for path in sorted(archive.namelist()):
            match = _SECTION.fullmatch(path)
            if not match:
                continue
            xml = read_member(archive, path)
            guard_xml_bytes(xml, part_name=path)
            children = list(ET.fromstring(xml))
            for index, node in enumerate(children):
                if (_name(node) != 'p' or not any(_name(e) == 'run' for e in node)
                        or any(_name(e) not in _SAFE_PARAGRAPH_TAGS for e in node.iter())):
                    continue
                target = {
                    'kind': 'hancom_location', 'location_kind': 'paragraph',
                    'section_index': int(match[1]), 'paragraph_index': index,
                    'original_text': _paragraph_text(node),
                }
                target['target_id'] = _identity(version_id, f's{match[1]}/p{index}')
                locations.append({'target': target, 'context': {'nearby_paragraphs': [
                    {'index': i, 'text': ''.join(_paragraph_text(c) if _name(c) == 'p' else '')}
                    for i, c in enumerate(children) if abs(i - index) <= 3 and i != index
                ]}})
    from hwpx import HwpxDocument
    document = HwpxDocument.open(source)
    for index, field in enumerate(document.fields.all):
        if not field.editable or not field.has_end:
            continue
        target = {
            'kind': 'hancom_location', 'location_kind': 'native_field',
            'section_index': field.location.section_index,
            'field_index': index, 'field_id': field.field_id, 'field_name': field.name,
            'original_text': field.value,
            'target_id': _identity(version_id, f'field/{index}/{field.field_id}'),
        }
        locations.append({'target': target, 'context': {
            'native_field': {'name': field.name, 'prompt': field.prompt, 'memo': field.memo},
            'nearby_paragraphs': [],
        }})
    return locations


def apply_locations(data: bytes, suffix: str, items: list[tuple[dict, str]], version_id: str) -> bytes:
    """제공한 위치 ID·좌표·원문을 대조한 뒤 셀 또는 문단 전체에 내용을 씁니다."""
    from hwpx import HwpxDocument
    from hwpx.table_patch import fill_cells
    inventory = {loc['target']['target_id']: loc['target'] for loc in location_inventory(data, suffix, version_id)}
    seen = set()
    for target, _ in items:
        identity = target.get('target_id')
        expected = inventory.get(identity)
        if expected is None or any(target.get(k) != v for k, v in expected.items()) or identity in seen:
            raise ValueError('원본 위치 ID·좌표·내용이 일치하지 않거나 같은 위치가 중복되었습니다.')
        seen.add(identity)
    source = as_hwpx(data, suffix)
    cell_items = [{
        'section_path': f"Contents/section{t['section_index']}.xml",
        'table_index': t['table_index'], 'row': t['row'], 'col': t['column'],
        # 문단 수가 적어 뒷줄이 잘리지 않도록 명시적 줄바꿈으로 전달합니다.
        'text': content.replace('\r\n', '\n').replace('\r', '\n').replace('\n', '\r'),
    } for t, content in items if t['location_kind'] == 'table_cell']
    if cell_items:
        result = fill_cells(source, cell_items)
        # applied는 요청 수가 아니라 실제로 변경된 셀 목록입니다.
        # 원본과 같은 값을 다시 쓴 경우 목록에 없으므로 개수로 성공을 판단하면 안 됩니다.
        if result.skipped:
            failures = []
            for skipped in result.skipped:
                log.warning('draft_location_write_skipped section=%s table=%d row=%d col=%d reason=%s',
                            skipped.section_path, skipped.table_index, skipped.row, skipped.col, skipped.reason)
                failures.append(f'표 {skipped.table_index + 1}, {skipped.row + 1}행 {skipped.col + 1}열: {skipped.reason}')
            raise ValueError('원본 셀 입력 실패 — ' + '; '.join(failures[:3]))
        log.info('draft_location_cells_patched requested=%d changed=%d', len(cell_items), len(result.applied))
        source = result.data
    paragraphs = [(t, c) for t, c in items if t['location_kind'] == 'paragraph']
    if paragraphs:
        output = BytesIO()
        with ZipFile(BytesIO(source)) as archive, ZipFile(output, 'w') as result:
            for info in archive.infolist():
                raw = archive.read(info.filename)
                edits = [(t, c) for t, c in paragraphs if info.filename == f"Contents/section{t['section_index']}.xml"]
                if edits:
                    root = ET.fromstring(raw)
                    for target, content in edits:
                        paragraph = list(root)[target['paragraph_index']]
                        runs = [e for e in paragraph if _name(e) == 'run']
                        for run in runs:
                            for child in list(run):
                                run.remove(child)
                        ns = runs[0].tag.rsplit('}', 1)[0] + '}'
                        text = ET.SubElement(runs[0], ns + 't')
                        lines = content.replace('\r\n', '\n').replace('\r', '\n').split('\n')
                        text.text = lines[0]
                        for line in lines[1:]:
                            ET.SubElement(text, ns + 'lineBreak').tail = line
                        for child in list(paragraph):
                            if _name(child) == 'linesegarray':
                                paragraph.remove(child)
                    raw = ET.tostring(root, encoding='utf-8', xml_declaration=True)
                result.writestr(info, raw)
        source = output.getvalue()
    native_fields = [(t, c) for t, c in items if t['location_kind'] == 'native_field']
    if native_fields:
        document = HwpxDocument.open(source)
        # 필드 내용이 여러 문단에 걸쳐 있어도 라이브러리의 필드 채우기로 처리합니다.
        for target, content in sorted(native_fields, key=lambda item: item[0]['field_index'], reverse=True):
            document.fields.fill(content, field_index=target['field_index'])
        output = BytesIO()
        document.save_to_stream(output)
        source = output.getvalue()
    if suffix == '.hwp':
        output = BytesIO()
        HwpxDocument.open(source).save_to_stream(output, format='hwp', fallback='error')
        source = output.getvalue()
    saved = {loc['target']['target_id']: loc['target']['original_text']
             for loc in location_inventory(source, suffix, version_id)}
    for target, content in items:
        if (target['target_id'] not in saved
                or saved[target['target_id']].rstrip('\n') != content.replace('\r\n', '\n').replace('\r', '\n').rstrip('\n')):
            log.warning('draft_location_write_mismatch target_id=%s kind=%s section=%s table=%s row=%s col=%s paragraph=%s',
                        target['target_id'], target['location_kind'], target['section_index'],
                        target.get('table_index'), target.get('row'), target.get('column'), target.get('paragraph_index'))
            raise ValueError(f"한글 파일 저장 후 입력 내용이 일치하지 않습니다 (위치 ID: {target['target_id']}).")
    return source
