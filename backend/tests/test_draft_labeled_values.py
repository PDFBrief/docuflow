"""표 입력값의 주체와 원문 보존에 대한 회귀 검증입니다."""
from uuid import uuid4

from app.services.llm.contracts import ToolSource
from app.services.llm.ljh.doc_draft_workflow import (
    _slot_labeled_candidates, _canonical_slot_value, _generation_evidence, _money_grounded,
)


def field(*path):
    return {'field_label': ' > '.join(path), 'label_path': list(path), 'writing_rules': []}


def test_role_scoped_phone_and_company():
    text = '과제책임자 휴대전화: 010-0000-0002\n참여기관 휴대전화: 010-0000-0003\n주관기관명: 주식회사 창원메디센서\n참여기관: 가상바이오시험연구센터 / 연구기관'
    assert _slot_labeled_candidates(field('과제책임자', '휴대전화'), [text]) == ['010-0000-0002']
    assert _slot_labeled_candidates(field('참여기관', '기관명'), [text]) == ['가상바이오시험연구센터']


def test_classification_order_and_date_precision():
    text = '산업분류: 제조업 / 정밀기기 제조업 / 의료용 기기 제조업'
    assert _slot_labeled_candidates(field('산업분류', '소분류'), [text]) == ['의료용 기기 제조업']
    assert _canonical_slot_value('2021. 04. 15.') == _canonical_slot_value('2021-04-15')
    assert _canonical_slot_value('2021.04.15') != _canonical_slot_value('2021.04.16')


def test_original_value_after_excerpt_boundary_is_delivered():
    original = '소개\n' + '설명 내용\n' * 120 + '설립년월일: 2021.04.15\n'
    source = ToolSource(document_id=uuid4(), version_id=uuid4(), excerpt=original[:500], original_text=original)
    assert '2021.04.15' in _generation_evidence(field('주관기관', '설립년월일'), source)
    assert 'original_text' not in source.model_dump()


def test_declared_money_unit_uses_matching_amount_label():
    text = '사업비 단위: 천원. 총사업비 50,000. 민간부담금 10,000.'
    assert _money_grounded([text], '50000', '천원', {'총사업비'})
    assert not _money_grounded([text], '10000', '천원', {'총사업비'})


def test_conflict_deduplication_and_budget_arithmetic():
    from app.services.llm.ljh.doc_draft_validation import conflicting_values, budget_relation_errors
    assert not conflicting_values([('a', 'A', 'doc1'), ('a', 'A', 'doc2')])
    assert len(conflicting_values([('a', 'A', 'doc1'), ('b', 'B', 'doc2')])) == 2
    assert not budget_relation_errors({'total': '50,000', 'support': '40000', 'private': '10000', 'cash': 10000, 'inkind': 0})
    assert budget_relation_errors({'total': 70000, 'support': 40000, 'private': 10000}) == [('total', ('support', 'private'))]


def test_compound_identity_fields_and_units():
    text = '대표자: 김가온 / 1982.03.12 / 남\n과제책임자: 이도윤 / 1987.06.21 / 연구개발팀장\n상시근로자수: 18명\n참여기관 부문책임자: 박서진 / 선임연구원\n실무담당자: 최하늘 / 경영지원팀 대리'
    cases = [(('주관기관', '대표자 성명'), '김가온'),
             (('과제책임자', '성명'), '이도윤'), (('과제책임자', '직위'), '연구개발팀장'),
             (('참여기관', '부문책임자'), '박서진'), (('참여기관', '직위/직급'), '선임연구원'),
             (('주관기관 실무담당자', '부서·직위'), '경영지원팀 대리'),
             (('주관기관', '상시근로자수(명)'), '18명')]
    for path, expected in cases:
        assert _slot_labeled_candidates(field(*path), [text]) == [expected]


def test_budget_validation_preserves_original_location():
    from app.services.llm.ljh.doc_draft_validation import validate_budget_sections
    sections = []
    for label, amount in [('총사업비', '70000'), ('시 지원금액', '40000'), ('민간 부담 총액', '10000')]:
        sections.append({'field_label': '사업비 (단위 : 천원) > ' + label, 'content': amount,
                         'verification_status': 'passed', 'fill_target': {'source_locator': {'table_index': 0}},
                         'original_fill_target': {'source_locator': {'table_index': 0}},
                         'missing_information': [], 'review_items': []})
    validate_budget_sections(sections)
    assert sections[0]['verification_status'] == 'conflict'
    assert sections[0]['fill_target'] is None
    assert sections[0]['original_fill_target']['source_locator']['table_index'] == 0


def test_render_blocks_conflict_and_allows_explicit_user_edit(tmp_path):
    from unittest.mock import patch
    from app.services.llm.ljh.doc_draft_rendering import render_draft_file
    target = {'kind': 'table_cell', 'row': 0, 'column': 0}
    sections = [
        {'fill_target': target, 'content': '정상', 'verification_status': 'passed'},
        {'fill_target': target, 'content': '충돌', 'verification_status': 'conflict'},
        {'fill_target': target, 'content': '수정', 'verification_status': 'failed', 'status': 'user_edited'},
    ]
    seen = []
    def renderer(path, values):
        seen.extend(values)
        return b'file', 'text', 2
    with patch('app.services.llm.ljh.doc_draft_rendering._render_docx_filled', renderer):
        render_draft_file(tmp_path / 'form.docx', '초안', sections)
    assert seen[0]['fill_target'] == target
    assert seen[1]['fill_target'] is None
    assert seen[2]['fill_target'] == target
    assert sections[1]['fill_target'] == target


def test_narrative_repair_rechecks_evidence_and_limits_attempts(monkeypatch):
    """실패한 서술형만 재작성하고 재검증한 결과를 채택합니다."""
    monkeypatch.setenv('DRAFT_ALLOW_UNVERIFIED_VALUES', '0')
    import json
    from unittest.mock import patch
    from test_doc_draft_tool import DraftGenerationBatchTests
    from app.services.llm.ljh.doc_draft_workflow import generate_grounded_sections_node
    helper = DraftGenerationBatchTests()
    helper.setUp()
    state = helper.fields_state(4)
    correct = '센서 회로 설계와 신호 처리 기능을 개발한다.'
    wrong = '해외 공장 설립과 신규 의료 장비 수출을 추진한다.'
    for source_list in state['field_evidence']:
        source_list[0].original_text = '연구목표: ' + correct
        source_list[0].excerpt = '연구목표: ' + correct
    for item in state['form_fields']:
        item['field_label'] = '연구목표'
        item['writing_rules'] = ['개발 내용을 서술한다']
    calls = []
    def respond(client, payload, **metadata):
        calls.append(metadata['stage'])
        section = {'content': correct if metadata['stage'] == 'section_repair' else wrong,
                   'evidence_label': '연구목표', 'evidence_indexes': [0], 'missing_information': []}
        data = section if metadata['stage'] == 'section_repair' else {'sections': [section for _ in json.loads(payload['messages'][1]['content'])['fields']]}
        return {'done': True, 'done_reason': 'stop', 'message': {'content': json.dumps(data, ensure_ascii=False)}}
    with patch('app.services.llm.ljh.doc_draft_workflow.get_agent_llm', return_value=helper.llm), patch('app.services.llm.ljh.doc_draft_workflow._draft_model_call', side_effect=respond):
        result = generate_grounded_sections_node(state)
    assert calls.count('section_repair') == 3
    assert [s['verification_status'] for s in result['sections']] == ['passed', 'passed', 'passed', 'failed']


def test_snapshot_roundtrip_and_actual_file_regeneration(tmp_path):
    """저장 스냅샷을 복원해 생성한 파일을 다시 읽고 칸별 반영을 확인합니다."""
    import json
    from io import BytesIO
    from docx import Document
    from app.services.llm.ljh.doc_draft_rendering import render_draft_file
    from app.services.llm.ys.files import _render
    document = Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = '기관명'
    table.cell(1, 0).text = '담당자'
    path = tmp_path / 'form.docx'
    document.save(path)
    sections = []
    for row, (label, content, state) in enumerate([('기관명', '주식회사 창원메디센서', 'passed'), ('담당자', '잘못된 값', 'conflict')]):
        target = {'kind': 'table_cell', 'row': row, 'column': 1, 'source_locator': {'table_index': 0}}
        sections.append({'field_key': str(row), 'field_label': label, 'content': content,
                         'fill_target': target if state == 'passed' else None, 'original_fill_target': target,
                         'verification_status': state, 'value_status': 'blank', 'status': 'generated'})
    restored = json.loads(json.dumps(sections, ensure_ascii=False))
    output, _, _, _, applied = render_draft_file(path, '초안', restored)
    result = Document(BytesIO(output))
    assert applied == 1
    assert result.tables[0].cell(0, 1).text == '주식회사 창원메디센서'
    assert result.tables[0].cell(1, 1).text == ''
    restored[1].update(status='user_edited', verification_status='user_edited', content='이도윤', fill_target=restored[1]['original_fill_target'])
    output, _, _, _ = _render(path, '초안', restored)
    assert Document(BytesIO(output)).tables[0].cell(1, 1).text == '이도윤'


def test_latest_signature_phone_email_regressions():
    text = '과제책임자: 이도윤 / 1987.06.21 / 연구개발팀장\n과제책임자 전화: 055-000-0002\n과제책임자 휴대전화: 010-0000-0002\n대표자 이메일: ceo@medisensor.example'
    assert _slot_labeled_candidates(field('과제책임자'), [text]) == ['이도윤']
    assert _slot_labeled_candidates(field('과제책임자', '전화'), [text]) == ['055-000-0002']
    assert _slot_labeled_candidates(field('주관기관', '대표자 e-mail'), [text]) == ['ceo@medisensor.example']


def test_literal_retrieval_ranks_foundation_date_before_unrelated_paragraphs():
    from sqlalchemy import create_engine, MetaData, Table, Column, Integer, String, select
    from app.services.llm.ljh.doc_draft_workflow import _literal_evidence_priority
    engine = create_engine('sqlite://')
    table = Table('paragraphs', MetaData(), Column('id', Integer, primary_key=True), Column('content', String))
    table.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(table.insert(), [{'id': 1, 'content': '사업화 계획과 시험평가'}, {'id': 2, 'content': '설립년월일: 2021.04.15'}])
        ids = connection.scalars(select(table.c.id).order_by(_literal_evidence_priority(field('주관기관', '설립년월일'), table.c.content))).all()
    assert ids == [2, 1]
