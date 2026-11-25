"""Single durable worker; one classification request at a time, OFF checked between calls."""
import logging
import time
from sqlalchemy import select, text, update
from app.database import get_engine, get_session_factory
from app.models import Preparation, DocumentParagraph, DocumentClassificationRun
from app.services.document_classification import settings, signature, versions, batches, classify, ClassificationPaused

log = logging.getLogger(__name__)
LOCK = 823419720114


def valid(db, prep_id, version_id, sig):
    db.expire_all()
    prep = db.get(Preparation, prep_id)
    if not prep or prep.status == 'archived' or not settings(prep)['enabled'] or signature(prep) != sig:
        return False
    return any(v.id == version_id for _, v in versions(db, prep))


def work_once(factory=None, generate=None):
    factory = factory or get_session_factory()
    target = None
    with factory() as db:
        for prep in db.scalars(select(Preparation).where(Preparation.status != 'archived').order_by(Preparation.created_at)):
            if not settings(prep)['enabled']:
                continue
            sig = signature(prep)
            for _, version in versions(db, prep):
                if version.extraction_status != 'completed':
                    continue
                # Paragraphs can be produced after extraction; wait without blocking uploads.
                paragraphs = list(db.scalars(select(DocumentParagraph).where(DocumentParagraph.version_id == version.id).order_by(DocumentParagraph.paragraph_index)))
                if not paragraphs:
                    continue
                run = db.get(DocumentClassificationRun, version.id)
                if run and run.signature == sig and run.status in ('completed', 'needs_review', 'failed'):
                    continue
                if not run:
                    run = DocumentClassificationRun(version_id=version.id, signature=sig, status='queued', result=[])
                    db.add(run)
                if run.signature != sig:
                    run.signature, run.result = sig, []
                run.status, run.error = 'running', None
                target = (prep.id, version.id, sig, settings(prep)['categories'], list(batches(paragraphs)))
                db.commit()
                break
            if target:
                break
    if not target:
        return False
    prep_id, version_id, sig, categories, parts = target
    def active():
        with factory() as db:
            return valid(db, prep_id, version_id, sig)
    try:
        for index, batch in enumerate(parts):
            with factory() as db:
                if not valid(db, prep_id, version_id, sig):
                    return True
                run = db.get(DocumentClassificationRun, version_id)
                completed = {r['id'] for r in run.result if r.get('batch') == index and not r.get('needs_review')}
                batch = [r for r in batch if r['id'] not in completed]
                if not batch:
                    continue
            answer = generate(batch, categories) if generate else classify(batch, categories, should_continue=active)
            with factory() as db:
                if not valid(db, prep_id, version_id, sig):
                    return True
                run = db.get(DocumentClassificationRun, version_id)
                replaced = {r['id'] for r in answer}
                run.result = [*[r for r in run.result if not (r.get('batch') == index and r['id'] in replaced)],
                              *[{**r, 'batch': index} for r in answer]]
                db.commit()
            log.info('document_classification_progress version=%s completed=%s total=%s', version_id, index+1, len(parts))
        with factory() as db:
            if valid(db, prep_id, version_id, sig):
                run = db.get(DocumentClassificationRun, version_id)
                run.status = 'needs_review' if any(r.get('needs_review') for r in run.result) else 'completed'
                db.commit()
    except ClassificationPaused:
        return True
    except Exception as exc:
        log.exception('document_classification_failed version=%s', version_id)
        with factory() as db:
            run = db.get(DocumentClassificationRun, version_id)
            if run and run.signature == sig:
                run.status, run.error = 'failed', type(exc).__name__
                db.commit()
    return True


def run():
    with get_engine().connect() as conn:
        if not conn.scalar(text('SELECT pg_try_advisory_lock(:key)'), {'key': LOCK}):
            return
        conn.commit()
        with get_session_factory()() as db:
            db.execute(update(DocumentClassificationRun).where(DocumentClassificationRun.status == 'running').values(status='queued'))
            db.commit()
        while True:
            conn.execute(text('SELECT 1'))
            conn.commit()
            if not work_once():
                time.sleep(5)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    run()
