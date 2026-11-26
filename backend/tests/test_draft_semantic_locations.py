"""위치 기반 새 경로의 계약·원문 인용·저장 반영을 검증합니다.

모델 응답은 스텁입니다. 의미 추론 품질을 실제 모델로 검증했다고 간주하지 않습니다.
"""
import json
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
from hwpx import HwpxDocument

from app.services.llm.contracts import ToolSource
from app.services.llm.ljh.doc_draft_locations import location_inventory, apply_locations
from app.services.llm.ljh.doc_draft_semantic import extract_locations, generate_locations, evidence_windows
from app.services.llm.ljh.doc_draft_rendering import render_draft_file


def template(label='☎️', suffix='.hwpx'):
    doc = HwpxDocument.new()
    doc.add_paragraph('대표자 정보')
    table = doc.add_table(2, 2)
    table.cell(0, 0).set_text(label)
    table.cell(1, 0).set_text('은행정보')
    table.cell(1, 1).set_text('(    )은행\n계좌번호 :\n예금주 : (    )')
    doc.add_paragraph('제품 개요')
    doc.add_paragraph('')
    doc.add_paragraph('다음 제목')
    output = BytesIO()
    doc.save_to_stream(output, format=suffix[1:], fallback='error')
    return output.getvalue()


def source(text):
    return ToolSource(document_id=uuid4(), version_id=uuid4(), block_id=uuid4(),
                      source_type='applicant', excerpt=text[:500], original_text=text)


def context():
    return SimpleNamespace(request_id=uuid4())


def llm():
    return SimpleNamespace(model='stub', context=16384, max_output_tokens=2048,
                           base_url='http://example.invalid', timeout=1)


def fixture_state(label='☎️', suffix='.hwpx'):
    data, version = template(label, suffix), str(uuid4())
    inventory = location_inventory(data, suffix, version)
    for location in inventory:
        location['template_source'] = source('양식').model_copy(update={'source_type': 'template'}).model_dump(mode='json')
    return data, {'context': context(), 'selected_form': {'version_id': version, 'location_targets': inventory},
                  'instruction': '초안 작성'}


class ModelStub:
    def __init__(self, *, content='010-0000-2601', reject=False, forged=False, conflict=False,
                 no_selection=False, wrong_target=False, unsafe=False, no_citations=False,
                 bad_safety_target=False, bad_selection=False):
        self.content, self.reject, self.forged, self.conflict = content, reject, forged, conflict
        self.no_selection, self.wrong_target, self.unsafe = no_selection, wrong_target, unsafe
        self.no_citations, self.bad_safety_target, self.bad_selection = no_citations, bad_safety_target, bad_selection
        self.calls = []

    def __call__(self, client, payload, **kwargs):
        stage = kwargs['stage']
        data = json.loads(payload['messages'][1]['content'])
        self.calls.append((stage, data))
        if stage == 'location_extraction':
            result = {'locations': [{
                'target_id': loc['target']['target_id'],
                'write': loc['target'].get('location_kind') == 'table_cell'
                         and (loc['target']['row'], loc['target']['column']) == (0, 1),
                'field_meaning': '대표자 전화번호', 'writing_rules': [],
            } for loc in data['locations']]}
        elif stage == 'location_evidence_selection':
            result = {'evidence': [{'evidence_id': e['evidence_id'], 'source_quote': e['text']}
                                   for e in data['evidence'] if not self.no_selection]}
            if self.bad_selection:
                result['evidence'][0]['source_quote'] = '원문에 없는 인용'
        elif stage == 'location_generation':
            result = {'target_id': 'wrong' if self.wrong_target else data['target']['target_id'], 'content': self.content,
                      'missing_information': []}
            if 'evidence' in payload['format']['properties']:
                result['evidence'] = [] if self.no_citations else data['evidence']
                if self.forged:
                    result['evidence'][0]['source_quote'] = '원문에 없는 인용'
        elif stage == 'location_structure_verification':
            result = {'target_id': 'wrong' if self.bad_safety_target else data['target']['target_id'],
                      'passed': not self.unsafe,
                      'reason': '구조 검증'}
        else:
            assert stage == 'location_verification'
            result = {'target_id': data['target']['target_id'], 'passed': not self.reject,
                      'conflict': self.conflict, 'reason': '주체 검증'}
        return {'done': True, 'message': {'content': json.dumps(result, ensure_ascii=False)}}


@pytest.mark.parametrize('label', ['연락처', 'Tel', '☎️'])
def test_table_cells_and_paragraphs_are_not_chosen_by_the_model(label, monkeypatch):
    """표 셀·본문 문단의 입력 위치는 form_slots·body_regions가 정합니다.

    모델이 항목명 셀을 쓰기 대상으로 골라 덮어쓰던 문제를 막기 위해,
    위치 ID 판정은 한글 누름틀에만 씁니다.
    """
    from app.services.llm.ljh import doc_draft_workflow as workflow
    data, state = fixture_state(label)
    stub = ModelStub()
    monkeypatch.setattr(workflow, 'get_agent_llm', llm)
    monkeypatch.setattr(workflow, '_draft_model_call', stub)
    monkeypatch.setattr(workflow, '_extract_form_fields', lambda s: {
        'form_field_extraction_status': 'no_fields', 'form_fields': [], 'form_extraction_warnings': []})
    state['form_blocks'] = [{'block_index': 0}]
    state['selected_form'].update(name='form.hwpx')
    result = workflow.extract_form_fields_node(state)
    assert result['form_fields'] == []
    assert not [call for call in stub.calls if call[0] == 'location_extraction']


@pytest.mark.parametrize('suffix', ['.hwp', '.hwpx'])
def test_full_cell_and_body_roundtrip(tmp_path, suffix):
    data, state = fixture_state(suffix=suffix)
    version = state['selected_form']['version_id']
    locations = state['selected_form']['location_targets']
    bank = next(l['target'] for l in locations if l['target'].get('row') == 1 and l['target'].get('column') == 1)
    body = next(l['target'] for l in locations if l['target']['location_kind'] == 'paragraph' and not l['target']['original_text'])
    items = [(bank, '( 하나 )은행\n계좌번호 : 000-000000-00261\n예금주 : ( 한서린 )'),
             (body, '광학 신호 측정 모듈을 개발한다.\n시제품을 검증한다.')]
    sections = [{'field_label': '작성 항목', 'content': content,
                 'fill_target': {**target, 'version_id': version}, 'verification_status': 'passed'}
                for target, content in items]
    path = tmp_path / ('form'+suffix)
    path.write_bytes(data)
    rendered, _, ext, _, applied = render_draft_file(path, '초안', sections)
    assert ext == suffix and applied == 2
    saved = {l['target']['target_id']: l['target'] for l in location_inventory(rendered, suffix, version)}
    for target, content in items:
        assert saved[target['target_id']]['original_text'].rstrip('\n') == content
    for location in locations:
        target = location['target']
        if target['target_id'] not in {t['target_id'] for t, _ in items}:
            assert saved[target['target_id']]['original_text'] == target['original_text']


def test_unknown_stale_duplicate_and_forged_coordinates_are_rejected():
    data, state = fixture_state()
    version = state['selected_form']['version_id']
    target = state['selected_form']['location_targets'][1]['target']
    for items in [[({**target, 'target_id': 'unknown'}, 'x')],
                  [({**target, 'original_text': 'changed'}, 'x')],
                  [({**target, 'row': 99}, 'x')], [(target, 'x'), (target, 'y')]]:
        with pytest.raises(ValueError):
            apply_locations(data, '.hwpx', items, version)
    with pytest.raises(ValueError):
        apply_locations(data, '.hwpx', [(target, 'x')], 'another-version')


@pytest.mark.parametrize('options,status', [({'reject': True}, 'failed'),
                                          ({'forged': True}, 'failed'), ({'conflict': True}, 'conflict')])
def test_invalid_evidence_or_meaning_is_never_rendered(tmp_path, options, status):
    data, state = fixture_state()
    stub = ModelStub(**options)
    state.update(extract_locations(state, llm(), stub))
    state['field_evidence'] = [[source('직원 phone: 010-0000-2602')]]
    result = generate_locations(state, llm(), stub)
    assert result['sections'][0]['verification_status'] == status
    assert result['sections'][0]['original_fill_target']['target_id']
    path = tmp_path / 'form.hwpx'
    path.write_bytes(data)
    serial = [{**s, 'sources': [source.model_dump(mode='json') for source in s['sources']]} for s in result['sections']]
    rendered, _, _, _, applied = render_draft_file(path, '초안', serial)
    assert applied == 0 and rendered == data


@pytest.mark.parametrize('suffix', ['.hwpx', '.hwp'])
def test_default_unverified_mode_skips_evidence_and_semantic_checks(tmp_path, monkeypatch, suffix):
    from app.services.llm.ljh import doc_draft_workflow as workflow
    data, state = fixture_state(suffix=suffix)
    stub = ModelStub()
    state.update(extract_locations(state, llm(), stub))
    state['field_evidence'] = [[source('대표자 Tel: 010-0000-2601'), source('다른 자료')]]
    stub.calls.clear()
    monkeypatch.delenv('DRAFT_ALLOW_UNVERIFIED_VALUES', raising=False)
    monkeypatch.setattr(workflow, 'get_agent_llm', llm)
    monkeypatch.setattr(workflow, '_draft_model_call', stub)
    section = workflow.generate_grounded_sections_node(state)['sections'][0]
    assert [stage for stage, _ in stub.calls] == ['location_generation', 'location_structure_verification']
    assert section['verification_status'] == 'not_checked'
    assert section['allow_unverified'] is True
    assert not section['sources']
    assert section['missing_information'] and section['review_items']
    path = tmp_path / ('form' + suffix)
    path.write_bytes(data)
    rendered, _, _, _, applied = render_draft_file(path, '초안', [section])
    assert applied == 1
    saved = {loc['target']['target_id']: loc['target']['original_text']
             for loc in location_inventory(rendered, suffix, state['selected_form']['version_id'])}
    assert saved[section['fill_target']['target_id']] == stub.content


def test_unverified_generation_without_sources_is_not_claimed_as_verified(tmp_path, monkeypatch):
    from app.services.llm.ljh import doc_draft_workflow as workflow
    data, state = fixture_state()
    stub = ModelStub()
    state.update(extract_locations(state, llm(), stub))
    state['field_evidence'] = [[]]
    monkeypatch.delenv('DRAFT_ALLOW_UNVERIFIED_VALUES', raising=False)
    monkeypatch.setattr(workflow, 'get_agent_llm', llm)
    monkeypatch.setattr(workflow, '_draft_model_call', stub)
    section = workflow.generate_grounded_sections_node(state)['sections'][0]
    assert section['verification_status'] == 'not_checked'
    assert section['allow_unverified'] is True
    assert section['missing_information'] and section['review_items']
    assert not section['sources']
    path = tmp_path / 'form.hwpx'
    path.write_bytes(data)
    serial = {**section, 'sources': [s.model_dump(mode='json') for s in section['sources']]}
    rendered, _, _, _, applied = render_draft_file(path, '초안', [serial])
    assert applied == 1
    saved = {loc['target']['target_id']: loc['target']['original_text']
             for loc in location_inventory(rendered, '.hwpx', state['selected_form']['version_id'])}
    assert saved[section['fill_target']['target_id']] == stub.content


def test_unverified_overlong_input_reports_failure_without_silent_truncation():
    _, state = fixture_state()
    stub = ModelStub()
    state.update(extract_locations(state, llm(), stub))
    state['field_evidence'] = [[source('x' * 40000)]]
    stub.calls.clear()
    result = generate_locations(state, llm(), stub, allow_unverified=True)
    section = result['sections'][0]
    assert not stub.calls
    assert not section['allow_unverified'] and not section['content']
    assert section['missing_information']
    assert section['writing_rules']['semantic_errors']


@pytest.mark.parametrize('setting', ['0', '1'])
def test_native_consent_prompt_is_not_sent_for_generation(monkeypatch, setting):
    from app.services.llm.ljh import doc_draft_workflow as workflow
    _, state = fixture_state()
    stub = ModelStub()
    state.update(extract_locations(state, llm(), stub))
    field = state['form_fields'][0]
    field['field_label'] = '확인'
    field['fill_target']['context']['native_field'] = {'name': 'approval', 'prompt': '개인정보 수집 동의'}
    state['field_evidence'] = [[]]
    stub.calls.clear()
    monkeypatch.setenv('DRAFT_ALLOW_UNVERIFIED_VALUES', setting)
    monkeypatch.setattr(workflow, 'get_agent_llm', lambda: pytest.fail('모델 호출 불필요'))
    monkeypatch.setattr(workflow, '_draft_model_call', stub)
    section = workflow.generate_grounded_sections_node(state)['sections'][0]
    assert not stub.calls
    assert section['content'] == '' and section['fill_target'] is None
    assert section['status'] == 'needs_input' and section['missing_information']


@pytest.mark.parametrize('suffix', ['.hwp', '.hwpx'])
@pytest.mark.parametrize('setting', ['0', '1'])
def test_signature_in_full_cell_preserves_original(tmp_path, monkeypatch, suffix, setting):
    from app.services.llm.ljh import doc_draft_workflow as workflow
    document = HwpxDocument.new()
    table = document.add_table(1, 1)
    table.cell(0, 0).set_text('대표자: (      ) (인)')
    stream = BytesIO()
    document.save_to_stream(stream, format=suffix[1:], fallback='error')
    data = stream.getvalue()
    version = str(uuid4())
    target = next(item['target'] for item in location_inventory(data, suffix, version)
                  if item['target'].get('location_kind') == 'table_cell')
    field = {'field_key': 'field_001', 'field_label': '대표자 이름', 'position': 0,
             'writing_rules': [], 'required': None, 'value_status': 'blank',
             'existing_value': None, 'fill_target': {**target, 'version_id': version}, 'sources': []}
    monkeypatch.setenv('DRAFT_ALLOW_UNVERIFIED_VALUES', setting)
    monkeypatch.setattr(workflow, 'get_agent_llm', lambda: pytest.fail('모델 호출 불필요'))
    result = workflow.generate_grounded_sections_node(
        {'context': context(), 'form_fields': [field], 'field_evidence': [[]]})
    section = result['sections'][0]
    assert section['original_fill_target'] == field['fill_target']
    assert section['fill_target'] is None and section['missing_information']
    path = tmp_path / ('form' + suffix)
    path.write_bytes(data)
    rendered, _, _, _, applied = render_draft_file(path, '초안', [section])
    assert applied == 0 and rendered == data


@pytest.mark.parametrize('setting,options', [
    ('0', {'reject': True}),
    ('0', {'no_citations': True}),
    ('1', {'wrong_target': True}),
    ('1', {'unsafe': True}),
    ('1', {'bad_safety_target': True}),
    ('1', {'content': ''}),
])
def test_unverified_location_respects_strict_mode_and_safety(
        tmp_path, monkeypatch, setting, options):
    from app.services.llm.ljh import doc_draft_workflow as workflow
    data, state = fixture_state()
    stub = ModelStub(**options)
    state.update(extract_locations(state, llm(), stub))
    state['field_evidence'] = [[source('직원 phone: 010-0000-2602')]]
    monkeypatch.setenv('DRAFT_ALLOW_UNVERIFIED_VALUES', setting)
    monkeypatch.setattr(workflow, 'get_agent_llm', llm)
    monkeypatch.setattr(workflow, '_draft_model_call', stub)
    section = workflow.generate_grounded_sections_node(state)['sections'][0]
    assert not section.get('allow_unverified')
    assert section['missing_information']
    path = tmp_path / 'form.hwpx'
    path.write_bytes(data)
    serial = {**section, 'sources': [s.model_dump(mode='json') for s in section['sources']]}
    rendered, _, _, _, applied = render_draft_file(path, '초안', [serial])
    assert applied == 0 and rendered == data


def test_multiple_sources_are_combined_and_tail_is_not_lost():
    _, state = fixture_state()
    stub = ModelStub()
    state.update(extract_locations(state, llm(), stub))
    state['field_evidence'] = [[source('사업장 정보\n대표자 Tel: 010-0000-2601'), source('신청인 phone: 010-0000-2601')]]
    result = generate_locations(state, llm(), stub)
    assert result['sections'][0]['verification_status'] == 'passed'
    proposal = next(data for stage, data in stub.calls if stage == 'location_generation')
    assert len(proposal['evidence']) == 2
    trace = result['sections'][0]['writing_rules']['semantic_evidence']
    assert trace[0]['source']['document_id'] == str(state['field_evidence'][0][0].document_id)
    assert trace[1]['source']['block_id'] == str(state['field_evidence'][0][1].block_id)
    windows = list(evidence_windows([source('설명'*1800 + '\n대표자 Tel: 010-0000-2601')]))
    assert any('010-0000-2601' in w['text'] for w in windows)


def test_extraction_rejects_unknown_id():
    _, state = fixture_state()
    def forged(*args, **kwargs):
        return {'done': True, 'message': {'content': json.dumps({'locations': [
            {'target_id': 'invented', 'write': True, 'field_meaning': '전화', 'writing_rules': []}]})}}
    result = extract_locations(state, llm(), forged)
    assert not result['form_fields']
    assert result['form_extraction_warnings']


@pytest.mark.parametrize('suffix', ['.hwpx', '.hwp'])
def test_native_named_field_uses_library_fill(suffix):
    doc = HwpxDocument.new()
    paragraph = doc.add_paragraph('')
    doc.fields.add('contact', prompt='☎️', paragraph=paragraph)
    out = BytesIO()
    doc.save_to_stream(out, format=suffix[1:], fallback='error')
    data = out.getvalue()
    inventory = location_inventory(data, suffix, 'v1')
    target = next(loc['target'] for loc in inventory if loc['target']['location_kind'] == 'native_field')
    result = apply_locations(data, suffix, [(target, '010-0000-2601')], 'v1')
    fields = HwpxDocument.open(result).fields.all
    assert len(fields) == 1 and fields[0].value == '010-0000-2601'


def test_missing_model_value_is_no_evidence():
    _, state = fixture_state()
    stub = ModelStub(content='')
    state.update(extract_locations(state, llm(), stub))
    state['field_evidence'] = [[source('사업장 정보만 존재')]]
    result = generate_locations(state, llm(), stub)
    assert result['sections'][0]['verification_status'] == 'no_evidence'


@pytest.mark.parametrize('suffix', ['.hwpx', '.hwp'])
def test_unchanged_cell_does_not_fail_applied_count_check(suffix):
    data, state = fixture_state(suffix=suffix)
    locations = state['selected_form']['location_targets']
    label = next(l['target'] for l in locations if l['target'].get('row') == 0 and l['target'].get('column') == 0)
    blank = next(l['target'] for l in locations if l['target'].get('row') == 0 and l['target'].get('column') == 1)
    version = state['selected_form']['version_id']
    for items in [[(label, label['original_text'])], [(label, label['original_text']), (blank, '010-0000-2601')]]:
        result = apply_locations(data, suffix, items, version)
        saved = {l['target']['target_id']: l['target']['original_text'] for l in location_inventory(result, suffix, version)}
        for target, value in items:
            assert saved[target['target_id']] == value


def test_unreported_write_failure_is_caught_by_readback(monkeypatch):
    import hwpx.table_patch
    data, state = fixture_state()
    blank = next(l['target'] for l in state['selected_form']['location_targets']
                 if l['target'].get('row') == 0 and l['target'].get('column') == 1)
    monkeypatch.setattr(hwpx.table_patch, 'fill_cells', lambda *args: SimpleNamespace(data=args[0], applied=(), skipped=()))
    with pytest.raises(ValueError, match='저장 후 입력 내용'):
        apply_locations(data, '.hwpx', [(blank, '010-0000-2601')], state['selected_form']['version_id'])


def test_skipped_write_reports_coordinates_and_reason(monkeypatch):
    import hwpx.table_patch
    from hwpx.table_patch import CellSkipped
    data, state = fixture_state()
    blank = next(l['target'] for l in state['selected_form']['location_targets']
                 if l['target'].get('row') == 0 and l['target'].get('column') == 1)
    skipped = CellSkipped('Contents/section0.xml', 0, 0, 1, 'cell has no paragraph')
    monkeypatch.setattr(hwpx.table_patch, 'fill_cells', lambda *args: SimpleNamespace(data=args[0], applied=(), skipped=(skipped,)))
    with pytest.raises(ValueError, match='표 1, 1행 2열: cell has no paragraph'):
        apply_locations(data, '.hwpx', [(blank, '010-0000-2601')], state['selected_form']['version_id'])
