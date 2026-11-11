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
        # A validation slice must never restart the whole A-generation pipeline.
        with factory() as db:
            row=db.scalar(select(A).where(A.id==identifier,A.status=='running',A.locked_by==token).with_for_update())
            if row:
                row.status='needs_review';row.locked_by=None;row.lease_expires_at=None;row.finished_at=now()
                row.error_message='처리를 완료하지 못했습니다. 저장된 후보는 유지하며 자동 반복 실행은 하지 않습니다.'
                row.diagnostics={**(row.diagnostics or {}),'stage':'needs_review','error_type':type(error).__name__}
            db.commit()
    except Exception as error:
        log.exception('회사정보 생성 실패 | id=%s',identifier)
        with factory() as db:
            row=db.scalar(select(A).where(A.id==identifier,A.status=='running',A.locked_by==token).with_for_update())
            if row:
                row.status='failed';row.locked_by=None;row.finished_at=now()
                row.error_message=error.detail if hasattr(error,'detail') else ('회사정보 처리 미완료: '+str(error) if isinstance(error,ValueError) else '회사정보 생성 중 오류가 발생했습니다. 서버 진단을 확인해 주세요.')
                row.diagnostics={**(row.diagnostics or {}),'stage':'failed','error_type':type(error).__name__}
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
