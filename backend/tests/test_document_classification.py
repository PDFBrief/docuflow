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
    return [{'id': r['id'], 'labels': ['제품·기술', '재무·실적'], 'quote': r['text'][:10], 'page': r['page']} for r in batch]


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
        assert result['items'][0]['tags'] == ['제품·기술', '재무·실적']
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


def test_model_requires_grounded_quote_and_handles_mixed_content():
    p = {'id': 'p', 'text': '제품 기능과 매출액', 'page': 1}
    response = {'done': True, 'response': json.dumps({'items': [{'id': 'p', 'labels': ['제품·기술', '재무·실적'], 'quote': '제품 기능'}]})}
    # Real Ollama dataclass preserves replace() behavior; only transport is stubbed.
    from app.services.llm.loader import Ollama
    llm = Ollama('test', 'http://unused', 8192, 99, '0', 90)
    with patch('app.services.llm.loader.get_llm', return_value=llm), patch.object(Ollama, '_post', return_value=response):
        assert len(svc.classify([p], svc.DEFAULT_CATEGORIES)[0]['labels']) == 2
        response['response'] = json.dumps({'items': [{'id': 'p', 'labels': ['제품·기술'], 'quote': '없는 원문'}]})
        with pytest.raises(ValueError, match='근거'):
            svc.classify([p], svc.DEFAULT_CATEGORIES)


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
