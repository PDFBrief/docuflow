# 첨부파일 처리 실패 분석 및 진단 로그

분석 대상: 2026-11-04~05 수집 실행의 backend-errors.log. 여러 실행의 기록이 포함되어 있어 로그 건수를 최종 실패 공고 수와 동일시하지 않는다.

## 확인한 발생 경로

- OCR: preparations.save_document_blocks가 이미지별 OCR 예외를 RuntimeError로 감싼다. 원래 예외는 __cause__에 있으나 기존 수집 로그는 예외 이름/요약만 출력해 Paddle 내부 원인을 잃었다. 이미지 크기 조정 경고만으로 GPU 메모리 부족을 확정할 수 없다.
- DB: process_uploaded_version의 except 블록이 실패한 flush 이후 다시 db.flush()를 호출했다. 비활성 세션에서 발생한 PendingRollbackError가 최초 psycopg 예외를 가렸다. 호출자가 트랜잭션을 롤백하도록 두고 실패한 세션에는 추가 쓰기를 하지 않는다.
- 임베딩 검증: UUID 검사와 실제 페이지/문서 임베딩이 같은 try 블록에 있어 ValueError/TypeError/AttributeError를 invalid_version_id로 무시했다. UUID 검사만 별도로 처리한다.
- Ollama: /api/generate의 HTTP 500이 확인됐다. raise_for_status의 기본 메시지는 서버 오류 응답 본문을 포함하지 않아 서버 측 원인을 확인할 수 없었다.
- HWP: text_extractor._extract_hwp_hwpx의 convert_hwp5가 예외를 발생시키면 Invalid or corrupted HWP file로 감싼다. 변환기 원래 예외와 원본 파일 검사 없이 손상을 확정할 수 없다.
- HWPX: 확장자를 기준으로 ZipFile을 열기 때문에 실제 데이터가 ZIP이 아니거나 손상되면 BadZipFile이 발생한다.
- ZIP: 내부 파일의 변환 실패는 DownloadError로 감싸진다. 빈 파일/미지원 형식도 ZIP 처리를 중단한다. 이번 변경은 기존 처리 정책을 유지한다.
- 의존성/형식: jbig2dec 실행 파일 누락, xlrd 미설치, .doc 미지원이 로그에 명시돼 있다. Dockerfile의 apt 목록에는 jbig2dec가 없고 requirements에도 xlrd가 없다. 이 변경은 패키지나 지원 형식을 추가하지 않는다.
- PDF: Unexpected EOF 및 Stream has ended unexpectedly는 PDF 읽기 단계에서 발생한다. XLSX IndexError 역시 상세 traceback으로 실제 라이브러리 위치를 확인해야 한다.

## 변경 후 로그

- 문서 처리 실패: version, source, 전체 traceback 및 연결된 원인 예외.
- 이미지 OCR 실패: version, block, image, strict, 전체 traceback. 비엄격 OCR에서 예외를 무시하고 진행할 때도 기록.
- document_extract_failed / notice_file_failed: 기존 공고/파일/단계 필드와 전체 traceback. reason의 200자 제한과 별개로 원래 예외를 확인 가능.
- Ollama HTTP 실패: endpoint, model, status, 응답 본문 최대 2000자. 입력 문서/프롬프트는 추가 기록하지 않음.

서버에 변경을 배포한 뒤 실패 파일을 재처리해야 기존 로그에서 가려진 OCR/DB 원인을 확인할 수 있다. 이 변경 자체로 원본 손상, 누락 의존성, Ollama 서버 오류를 해결했다고 간주하지 않는다.

## 단계별 진단 보완

오류 확인용 공통 모듈 processing_diagnostics.py에서 ContextVar로 파일별 식별자를 전달한다. 동기 호출 내부의 중첩 단계는 상위 announcement_id/document_id/filename을 상속하고 version_id/page/image_path/model을 추가한다. 병렬 작업 간 문맥은 공유하지 않는다. 모든 진단 추가 위치에 오류 확인용 주석을 표시했다.

단계: attachment, download, document_processing, uploaded_document, extract_and_store_blocks, document_parse, image_ocr, summary_request, embedding_request, page_pipeline, page_summary, page_embedding, page_vector_store, document_summary_pipeline, document_summary, document_embedding, document_vector_store, database_commit.

각 단계는 started/completed/failed와 elapsed_seconds를 기록한다. completed는 해당 함수/블록의 정상 종료를 뜻하며, 전체 문서 처리 성공이나 트랜잭션 commit을 의미하지 않는다. 상위 단계가 나중에 실패할 수 있다. 원인 분석은 가장 안쪽 failed 단계의 traceback부터 시작한다. skipped 결과도 정상 반환이므로 completed로 표시되고 기존 업무 로그/반환값에 skip 사유가 남는다.

HTTP 오류에는 상태 코드를, DB 오류에는 드라이버 원래 메시지와 SQLSTATE(제공된 경우)를 추가한다. 다운로드 URL은 쿼리/인증 정보를 제외한 호스트와 경로만 기록한다. HTTP 응답 본문은 기존처럼 최대 2000자로 제한하고 문서 본문/프롬프트를 새로 기록하지 않는다. traceback에는 라이브러리가 제공하는 요청 URL 또는 SQL 매개변수가 포함될 수 있으므로 서버 로그 접근 권한을 유지해야 한다.

다운로드/문서 파싱/OCR/요약/임베딩/SQL 실행/commit 실패와 예외 연결, 문맥 초기화 및 병렬 격리를 테스트한다. 외부 서버 내부 상태, 프로세스 강제 종료나 호스트 장애처럼 Python 예외로 전달되지 않는 원인은 이 로그만으로 확정할 수 없다.
