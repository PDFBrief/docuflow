"""Authenticated per-preparation classification settings and display results."""
from uuid import UUID
from fastapi import APIRouter, Depends, Response, HTTPException
from sqlalchemy.orm import Session
from app.core.auth import validate_auth_origin
from app.dependencies import get_db, get_current_user
from app.models import User

router = APIRouter(prefix="/api/preparations", tags=["classification"])


def private(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie"


from app.services.document_classification import ClassificationSettings, ParagraphLabels


@router.get('/{announcement_id}/classification')
def classification_status(announcement_id: str, response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.document_classification import owned, view
    private(response)
    return view(db, owned(db, user.id, announcement_id))


@router.put('/{announcement_id}/classification', dependencies=[Depends(validate_auth_origin)])
def classification_settings(announcement_id: str, body: ClassificationSettings, response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.document_classification import owned, view
    private(response)
    prep = owned(db, user.id, announcement_id)
    prep.classification_settings = body.model_dump()
    db.commit()
    return view(db, prep)


@router.post('/{announcement_id}/classification/retry', dependencies=[Depends(validate_auth_origin)])
def retry_classification(announcement_id: str, response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.document_classification import owned, versions, signature, view
    from app.models import DocumentClassificationRun
    private(response)
    prep = owned(db, user.id, announcement_id)
    for _, version in versions(db, prep):
        run = db.get(DocumentClassificationRun, version.id)
        if run and run.signature == signature(prep) and run.status in ('failed', 'needs_review'):
            run.status, run.error = 'queued', None
    db.commit()
    return view(db, prep)


@router.patch('/{announcement_id}/classification/{document_id}', dependencies=[Depends(validate_auth_origin)])
def edit_classification(announcement_id: str, document_id: UUID, body: ParagraphLabels, response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.document_classification import owned, versions, settings, signature, view
    from app.models import DocumentClassificationRun
    private(response)
    prep = owned(db, user.id, announcement_id)
    version = next((v for d, v in versions(db, prep) if d.id == document_id), None)
    run = db.get(DocumentClassificationRun, version.id) if version else None
    if not run or run.signature != signature(prep):
        raise HTTPException(404, '현재 문서의 분류 결과가 없습니다.')
    if run.status not in ('completed', 'needs_review'):
        raise HTTPException(409, '분류 완료 후 수정할 수 있습니다.')
    if not set(body.labels) <= {c['name'] for c in settings(prep)['categories']}:
        raise HTTPException(422, '설정된 카테고리만 선택할 수 있습니다.')
    if not any(r['id'] == body.paragraph_id for r in run.result):
        raise HTTPException(404, '해당 단락의 분류 결과가 없습니다.')
    run.result = [{**r, 'labels': list(dict.fromkeys(body.labels)), 'reviewed': True, 'needs_review': False, 'error': None}
                  if r['id'] == body.paragraph_id else r for r in run.result]
    run.status = 'needs_review' if any(r.get('needs_review') for r in run.result) else 'completed'
    db.commit()
    return view(db, prep)

