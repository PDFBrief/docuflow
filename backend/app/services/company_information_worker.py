"""Durable company-information worker. Supervised by the API lifespan."""
import logging
import threading
import time
from sqlalchemy import select,text
from app.database import get_session_factory,get_engine
from app.models.company_information import CompanyInformationDocument as A
from app.services.company_information_service import claim,heartbeat,process_job,now
from app.services.company_information.validation import ValidationPending

log=logging.getLogger(__name__)


def work_once(factory=None,processor=None):
    factory=factory or get_session_factory()
    with factory() as db:
        task=claim(db);db.commit()
    if task is None:return False
    identifier,token=task
    stop=threading.Event()
    def renew():
        while not stop.wait(20):
            try:
                with factory() as db:
                    owned=heartbeat(db,identifier,token);db.commit()
                    if not owned:return
            except Exception:log.exception('회사정보 작업 임대 갱신 실패')
    thread=threading.Thread(target=renew,daemon=True);thread.start()
    try:
        (processor or process_job)(identifier,token,factory)
    except ValidationPending as error:
        with factory() as db:
            row=db.scalar(select(A).where(A.id==identifier,A.status=='running',A.locked_by==token).with_for_update())
            if row:
                diagnostic=dict(row.diagnostics or {})
                entries=getattr(error,'checkpoint_entries',0)
                completed_work=getattr(error,'completed_work',0)
                phase=getattr(error,'progress_phase','unknown')
                same_phase=diagnostic.get('progress_phase',phase)==phase
                stalled=diagnostic.get('stalled_slices',0)+1 if same_phase and completed_work<=diagnostic.get('completed_work',0) else 0
                row.status='queued' if stalled<3 else 'needs_review'
                row.locked_by=None;row.lease_expires_at=None
                row.attempts=max(0,row.attempts-1)
                row.error_message=None if stalled<3 else '검증이 세 차례 진전되지 않았습니다. 모델 응답과 처리 한도 설정을 확인해야 합니다.'
                row.finished_at=None if stalled<3 else now()
                row.diagnostics={**diagnostic,'stage':'validation_continuation_pending' if stalled<3 else 'needs_review',
                    'checkpoint_entries':entries,'stalled_slices':stalled,'completed_work':completed_work,'progress_phase':phase,
                    'verification_progress':getattr(error,'verification_progress',[]),
                    'continuation_slices':diagnostic.get('continuation_slices',0)+1,
                    'progress':{**diagnostic.get('progress',{}),'label':'남은 근거 자동 검증 중' if stalled<3 else '검증 중단 — 모델 응답 확인 필요'}}
            db.commit()
    except Exception as error:
        log.exception('회사정보 생성 실패 | id=%s',identifier)
        with factory() as db:
            row=db.scalar(select(A).where(A.id==identifier,A.status=='running',A.locked_by==token).with_for_update())
            if row:
                row.status='failed';row.locked_by=None;row.finished_at=now()
                from app.services.company_information.partial import WARNING
                row.error_message=WARNING
                row.diagnostics={**(row.diagnostics or {}),'stage':'failed','error_type':type(error).__name__,'incomplete':True,
                    'generation_failure':{'error_type':type(error).__name__,'message':WARNING},
                    'progress':{**(row.diagnostics or {}).get('progress',{}),'label':'오류로 중단 · 미완성 결과 확인 필요'}}
            db.commit()
    finally:
        stop.set();thread.join(timeout=5)
    return True


def main():
    logging.basicConfig(level=logging.INFO)
    # A single company-information inference worker across API replicas.
    while True:
        try:
            with get_engine().connect() as lock:
                if not lock.execute(text('SELECT pg_try_advisory_lock(741039822)')).scalar():
                    lock.rollback();time.sleep(2);continue
                lock.commit()
                try:
                    while True:
                        if not work_once():time.sleep(2)
                finally:
                    lock.execute(text('SELECT pg_advisory_unlock(741039822)'));lock.commit()
        except Exception:
            log.exception('회사정보 워커 재시도 대기');time.sleep(5)


if __name__=='__main__':main()
