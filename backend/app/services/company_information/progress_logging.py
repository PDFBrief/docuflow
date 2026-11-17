"""Live progress without company text, prompts, or embedding vectors."""
import json
import threading
import time
from contextlib import contextmanager

LABELS = {'outline':'공고 요구사항 추출','requirements':'요구사항 처리',
          'requirement_check':'요구사항 사전 판정','requirement_check_batch':'요구사항 묶음 판정',
          'rerank':'검색 후보 재정렬','coverage_check':'근거 충족 판정',
          'evidence_check':'인용 근거 독립 검증','embedding':'검색문 임베딩',
          'draft_statements':'체인: 회사정보 문장 작성','critique_statements':'크리틱: 문장·근거 검수',
          'repair_statements':'체인: 크리틱 지적 반영 수정',
          'retrieval':'회사 원문 후보 검색','validation':'근거 검증 진행','storage':'문서 A 결과 파일 저장','database_save':'문서 A DB 저장','loading':'문서·임베딩 데이터 준비'}


def emit(args, stage, event, **fields):
    print('[회사정보 A] ' + json.dumps({'job':args.output.name, 'stage':stage,
        'label':LABELS.get(stage,stage), 'event':event, **fields},ensure_ascii=False),flush=True)


@contextmanager
def operation(args, stage, *, snapshot=None, timeout=None, interval=15., **fields):
    started=time.monotonic(); stop=threading.Event()
    def report(event, **extra):
        elapsed=time.monotonic()-started
        values={**fields, **(snapshot() if snapshot else {}),
                'request_elapsed_seconds':round(elapsed,1), **extra}
        if timeout is not None:values['request_timeout_remaining_seconds']=round(max(0.,timeout-elapsed),1)
        emit(args,stage,event,**values)
    def waiting():
        while not stop.wait(interval): report('waiting')
    report('started')
    thread=threading.Thread(target=waiting,daemon=True);thread.start()
    try:
        yield
    except BaseException as error:
        stop.set();thread.join()
        report('failed',error_type=type(error).__name__)
        raise
    else:
        stop.set();thread.join()
        report('completed')
    finally:
        stop.set();thread.join()
