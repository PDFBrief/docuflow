"""Optional classification tested without Ollama, GPU or a production database."""
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import patch
import json
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, ARRAY, TSVECTOR
from sqlalchemy.orm import sessionmaker
from fastapi import HTTPException, FastAPI
from fastapi.testclient import TestClient
from app.models import Preparation, Document, DocumentVersion, DocumentParagraph, DocumentClassificationRun
from app.services import document_classification as svc
from app.services.document_classification_worker import work_once


@pytest.fixture
def scope():
    engine = sa.create_engine('sqlite://', poolclass=sa.pool.StaticPool, connect_args={'check_same_thread': False})
    metadata = sa.MetaData()
    for model in (Preparation, Document, DocumentVersion, DocumentParagraph, DocumentClassificationRun):
        sa.Table(model.__tablename__, metadata, *[sa.Column(c.name,
            sa.JSON() if isinstance(c.type, (JSONB, ARRAY)) else sa.Text() if isinstance(c.type, TSVECTOR) else c.type,
            primary_key=c.primary_key, nullable=True) for c in model.__table__.columns])
    metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    owner, prep_id, doc_id, version_id = [uuid4() for _ in range(4)]
    with factory() as db:
        db.add(Preparation(id=prep_id, owner_id=owner, announcement_id='notice', status='preparing',
                           classification_settings={}, created_at=datetime.now(timezone.utc)))
        db.add(Document(id=doc_id, owner_id=owner, preparation_id=prep_id, source_type='user_upload', name='회사.pdf'))
        db.add(DocumentVersion(id=version_id, document_id=doc_id, is_current=True, extraction_status='completed'))
        db.add(DocumentParagraph(id=uuid4(), version_id=version_id, paragraph_index=0, page_number=1,
                                 content='제품의 기능과 매출 정보', embedding_text='원문', input_hash='a', chunking_signature='b'))
        db.commit()
    yield factory, owner, prep_id, doc_id, version_id
    engine.dispose()


def enable(factory, prep_id, enabled=True):
    with factory() as db:
        prep = db.get(Preparation, prep_id)
        prep.classification_settings = {'enabled': enabled, 'categories': svc.DEFAULT_CATEGORIES}
        db.commit()


def answer(batch, categories):
    return [{'id': r['id'], 'labels': ['제품·기술'], 'quote': r['text'][:10], 'page': r['page']} for r in batch]


def test_default_off_never_calls_model(scope):
    factory, _, prep_id, _, _ = scope
    def fail(*args):
        pytest.fail('OFF must not invoke LLM')
    assert not work_once(factory, fail)
    with factory() as db:
        assert svc.settings(db.get(Preparation, prep_id))['enabled'] is False


def test_on_classifies_existing_files_and_reuses_completed_result(scope):
    factory, _, prep_id, _, version_id = scope
    enable(factory, prep_id)
    assert work_once(factory, answer)
    with factory() as db:
        result = svc.view(db, db.get(Preparation, prep_id))
        assert result['items'][0]['tags'] == ['제품·기술']
        assert db.get(DocumentClassificationRun, version_id).status == 'completed'
        assert db.get(DocumentVersion, version_id).extraction_status == 'completed'
    enable(factory, prep_id, False)
    enable(factory, prep_id)
    assert not work_once(factory, lambda *a: pytest.fail('must reuse'))


def test_off_during_request_discards_result_and_resumes_later(scope):
    factory, _, prep_id, _, version_id = scope
    enable(factory, prep_id)
    def stop(batch, categories):
        enable(factory, prep_id, False)
        return answer(batch, categories)
    assert work_once(factory, stop)
    with factory() as db:
        assert db.get(DocumentClassificationRun, version_id).result == []
    enable(factory, prep_id)
    assert work_once(factory, answer)


def test_failure_is_isolated_and_not_automatically_repeated(scope):
    factory, _, prep_id, _, version_id = scope
    enable(factory, prep_id)
    def fail(*args):
        raise TimeoutError('private details')
    assert work_once(factory, fail)
    assert not work_once(factory, fail)
    with factory() as db:
        run = db.get(DocumentClassificationRun, version_id)
        assert (run.status, run.error) == ('failed', 'TimeoutError')
        assert db.get(DocumentVersion, version_id).extraction_status == 'completed'


def test_category_change_invalidates_completed_results(scope):
    factory, _, prep_id, _, _ = scope
    enable(factory, prep_id)
    work_once(factory, answer)
    with factory() as db:
        prep = db.get(Preparation, prep_id)
        prep.classification_settings = {'enabled': True, 'categories': [{'name': '제품', 'description': '제품 설명'}]}
        db.commit()
        assert svc.view(db, prep)['items'][0]['tags'] == []
    def new_answer(batch, categories):
        return [{**r, 'labels': ['제품']} for r in answer(batch, categories)]
    assert work_once(factory, new_answer)


def test_owner_scope_and_generated_files_excluded(scope):
    factory, owner, prep_id, doc_id, _ = scope
    with factory() as db:
        with pytest.raises(HTTPException) as exc:
            svc.owned(db, uuid4(), 'notice')
        assert exc.value.status_code == 404
        db.get(Document, doc_id).source_type = 'generated'
        db.commit()
        assert svc.versions(db, db.get(Preparation, prep_id)) == []


def test_completed_batch_checkpoint_survives_failure(scope):
    factory, _, prep_id, _, version_id = scope
    with factory() as db:
        p = db.scalar(sa.select(DocumentParagraph))
        p.content = '가' * 2800
        db.commit()
    enable(factory, prep_id)
    calls = []
    def fail_second(batch, categories):
        calls.append(batch)
        if len(calls) == 2:
            raise TimeoutError()
        return answer(batch, categories)
    work_once(factory, fail_second)
    with factory() as db:
        run = db.get(DocumentClassificationRun, version_id)
        assert len(run.result) == 1
        run.status = 'queued'
        db.commit()
    calls.clear()
    def resume(batch, categories):
        calls.append(batch)
        return answer(batch, categories)
    work_once(factory, resume)
    assert len(calls) == 1


def test_model_selects_short_ids_and_code_restores_original_quote():
    p = {'id': str(uuid4()), 'text': '제품 기능과 매출액', 'page': 1}
    response = {'done': True, 'response': json.dumps({'items': [{'id': 'P1', 'labels': ['C2'], 'quote_ids': ['Q1']}]})}
    from app.services.llm.loader import Ollama
    llm = Ollama('test', 'http://unused', 8192, 99, '0', 90)
    with patch('app.services.llm.loader.get_llm', return_value=llm), patch.object(Ollama, '_post', return_value=response) as post:
        result = svc.classify_request([p], svc.DEFAULT_CATEGORIES)[0]
        assert result['labels'] == ['제품·기술']
        assert result['id'] == p['id'] and result['quote'] == p['text']
        assert p['id'] not in post.call_args.args[0]['prompt']
        assert post.call_args.args[0]['format']['properties']['items']['items']['properties']['labels']['maxItems'] == 1
        # 분류를 여러 개 고른 답은 받지 않습니다.
        response['response'] = json.dumps({'items': [{'id': 'P1', 'labels': ['C2', 'C3'], 'quote_ids': ['Q1']}]})
        with pytest.raises(ValueError):
            svc.classify_request([p], svc.DEFAULT_CATEGORIES)
        response['response'] = json.dumps({'items': [{'id': 'P1', 'labels': ['C2'], 'quote_ids': []}]})
        with pytest.raises(ValueError, match='missing_quote'):
            svc.classify_request([p], svc.DEFAULT_CATEGORIES)


def test_wrong_paragraph_citation_rejected():
    from app.services.llm.loader import Ollama
    rows = [{'id': 'a', 'text': '제품', 'page': 1}, {'id': 'b', 'text': '매출', 'page': 2}]
    response = {'done': True, 'response': json.dumps({'items': [
        {'id': 'P1', 'labels': ['C2'], 'quote_ids': ['Q2']}, {'id': 'P2', 'labels': [], 'quote_ids': []}]})}
    with patch('app.services.llm.loader.get_llm', return_value=Ollama('test', '', 8192, 0, '0', 90)), patch.object(Ollama, '_post', return_value=response):
        with pytest.raises(ValueError, match='quote_source_mismatch'):
            svc.classify_request(rows, svc.DEFAULT_CATEGORIES)


def test_bad_batch_splits_and_preserves_good_paragraphs():
    rows = [{'id': str(i), 'text': '자료', 'page': 1} for i in range(4)]
    calls = []
    def request(batch, categories):
        calls.append(batch)
        if len(batch) > 1 or batch[0]['id'] == '2':
            raise ValueError('bad response')
        return answer(batch, categories)
    with patch.object(svc, 'classify_request', side_effect=request):
        result = svc.classify(rows, svc.DEFAULT_CATEGORIES)
    assert len(calls) == 7
    assert len(result) == 4
    assert [r['id'] for r in result if r.get('needs_review')] == ['2']
    assert len([r for r in result if r['labels']]) == 3


def test_off_between_subdivision_calls_stops_retries():
    rows = [{'id': str(i), 'text': '자료', 'page': 1} for i in range(2)]
    with patch.object(svc, 'classify_request', side_effect=ValueError('bad')) as request:
        checks = iter([True, False])
        with pytest.raises(svc.ClassificationPaused):
            svc.classify(rows, svc.DEFAULT_CATEGORIES, should_continue=lambda: next(checks))
        assert request.call_count == 1


def test_truncated_response_becomes_review_needed_without_crashing():
    with patch.object(svc, 'classify_request', side_effect=ValueError('incomplete_response')):
        result = svc.classify([{'id': 'p', 'text': '자료', 'page': 1}], svc.DEFAULT_CATEGORIES)
    assert result[0]['needs_review'] and not result[0]['labels']


def test_worker_review_retry_preserves_successful_paragraphs(scope):
    factory, _, prep_id, _, version_id = scope
    with factory() as db:
        db.add(DocumentParagraph(id=uuid4(), version_id=version_id, paragraph_index=1, page_number=2,
                                content='다른 자료', embedding_text='다른 원문', input_hash='c', chunking_signature='b'))
        db.commit()
    enable(factory, prep_id)
    def partial(batch, categories):
        result = answer(batch, categories)
        result[-1].update(labels=[], needs_review=True)
        return result
    work_once(factory, partial)
    with factory() as db:
        assert db.get(DocumentClassificationRun, version_id).status == 'needs_review'
        db.get(DocumentClassificationRun, version_id).status = 'queued'
        db.commit()
    seen = []
    def repair(batch, categories):
        seen.extend(batch)
        return answer(batch, categories)
    work_once(factory, repair)
    assert len(seen) == 1
    with factory() as db:
        assert db.get(DocumentClassificationRun, version_id).status == 'completed'
        assert len(db.get(DocumentClassificationRun, version_id).result) == 2


def test_api_toggle_validation_manual_edit_and_scope(scope):
    factory, owner, prep_id, doc_id, _ = scope
    from app.routers.document_classification import router, validate_auth_origin
    from app.dependencies import get_db, get_current_user
    app = FastAPI()
    app.include_router(router)
    def dependency():
        with factory() as db:
            yield db
    app.dependency_overrides[get_db] = dependency
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=owner)
    app.dependency_overrides[validate_auth_origin] = lambda: None
    with TestClient(app) as client:
        url = '/api/preparations/notice/classification'
        assert client.get(url).json()['enabled'] is False
        body = {'enabled': True, 'categories': svc.DEFAULT_CATEGORIES}
        assert client.put(url, json=body).status_code == 200
        work_once(factory, answer)
        item = client.get(url).json()['items'][0]
        r = client.patch(url + '/' + str(doc_id), json={'paragraph_id': item['paragraphs'][0]['id'], 'labels': ['기업정보']})
        assert r.status_code == 200
        assert r.json()['items'][0]['tags'] == ['기업정보']
        assert client.get('/api/preparations/other/classification').status_code == 404
        body['categories'] = [svc.DEFAULT_CATEGORIES[0], svc.DEFAULT_CATEGORIES[0]]
        assert client.put(url, json=body).status_code == 422


def test_file_tag_is_the_most_common_paragraph_label_and_ties_follow_category_order(scope):
    factory, _, prep_id, _, version_id = scope
    enable(factory, prep_id)
    with factory() as db:
        prep = db.get(Preparation, prep_id)
        db.add(DocumentClassificationRun(version_id=version_id, signature=svc.signature(prep), status='completed', result=[
            {'id': 'a', 'labels': ['신청 양식'], 'quote': '', 'page': 1},
            {'id': 'b', 'labels': ['기업정보'], 'quote': '', 'page': 1},
            {'id': 'c', 'labels': ['신청 양식'], 'quote': '', 'page': 2},
            {'id': 'e', 'labels': ['신청 양식'], 'quote': '', 'page': 2},
            # 한 단락이 두 조각으로 나뉘어 각각 다른 분류를 받은 경우: 앞선 분류 하나만 남습니다.
            {'id': 'd', 'labels': ['재무·실적'], 'quote': '', 'page': 3},
            {'id': 'd', 'labels': ['기업정보'], 'quote': '', 'page': 3},
        ]))
        db.commit()
        item = svc.view(db, db.get(Preparation, prep_id))['items'][0]
    assert item['tags'] == ['신청 양식']
    assert {p['id']: p['labels'] for p in item['paragraphs']}['d'] == ['기업정보']
    assert svc.closest(['재무·실적', '기업정보'], [c['name'] for c in svc.DEFAULT_CATEGORIES]) == ['기업정보']


def test_manual_edit_accepts_one_label_only():
    with pytest.raises(ValueError):
        svc.ParagraphLabels(paragraph_id='p', labels=['기업정보', '신청 양식'])
