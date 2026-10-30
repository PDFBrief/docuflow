# Docuflow PostgreSQL 구조

## 현재 적용 상태

- 접속: localhost:5432 / 사용자 postgres
- 프로젝트 DB: docuflow (기본 postgres DB와 분리)
- PostgreSQL: 18.6
- 업무 테이블: 28개, 추가 관리 테이블: alembic_version
- 적용 버전: 0001_core
- 테스트 계정·문서·공고는 남기지 않았습니다.
- 비밀번호·DATABASE_URL은 Git에서 제외된 backend/.env에만 보관합니다.

DBeaver에서 기존 연결의 Database를 docuflow로 변경하거나 새 연결을 만들고,
Schemas → public → Tables를 새로고침하면 테이블을 확인할 수 있습니다.

## 테이블

| 영역 | 테이블 | 역할 |
|---|---|---|
| 계정 | users | 아이디·비밀번호 해시·활성 상태 |
| 인증 | sessions | 세션 토큰 해시·만료·폐기 |
| 폴더 | folders | 사용자별 루트·하위 폴더·공유 설정 |
| 공고 | announcements | 기업마당 ID·기간·기관·지역·원문·수집 상태 |
| 준비 목록 | preparations | 사용자와 선택한 공고·준비 폴더 연결 |
| 분류 기준 | document_categories | 카테고리 이름·설명·우선순위 |
| 문서 | documents | 소유자·공고/준비 항목·분류·상대 경로·ZIP 부모 |
| 문서 버전 | document_versions | 파일 해시·저장 위치·추출 텍스트·변환 산출물 |
| 원문 위치 | document_blocks | 페이지·문단·표·좌표·품질 |
| 검색 청크 | chunks | 문서 버전별 검색 텍스트 |
| 청크 출처 | chunk_blocks | 청크와 원문 블록 연결 |
| 임베딩 모델 | embedding_models | 모델 이름·리비전·벡터 차원·거리 방식 |
| 임베딩 정보 | embeddings | 문서 버전·모델 연결·중복 방지 (벡터 값 자체는 별도) |
| 분류 이력 | document_classifications | 모델 결과·근거·신뢰도·사용자 검토 |
| 문서 작업 | processing_jobs | 처리 단계·재시도·우선순위·임대·취소 |
| 문서 작업 로그 | processing_events | 상태·오류·이벤트 |
| Agent 실행 | agent_runs | 사용자별 실행 ID·상태·체크포인트·모델·임대 |
| Agent 단계 | agent_steps | 단계별 입력 참조·출력·시도·오류 |
| Agent 입력 | agent_run_documents | 작업에서 사용하는 정확한 문서 버전 |
| Agent 이벤트 | agent_events | 진행 상태·단계 이벤트·재연결 조회 |
| Agent 대화 | agent_messages | 작업별 질문·답변·도구 메시지 |
| 초안 | drafts | 소유자·준비 항목·양식·실행·수정 버전 |
| 초안 항목 | draft_sections | 항목별 내용·작성 지침·미확인 정보·상태 |
| 초안 근거 | draft_section_sources | 항목과 기업·공고의 원문 블록/청크 연결 |
| 초안 수정 이력 | draft_revisions | 수정 버전별 전체 스냅샷 |

## 핵심 관계

```mermaid
erDiagram
    users ||--o{ sessions : authenticates
    users ||--o{ folders : owns
    folders ||--o{ folders : contains
    users ||--o{ preparations : prepares
    announcements ||--o{ preparations : selected
    folders ||--o{ documents : contains
    preparations ||--o{ documents : collects
    announcements ||--o{ documents : attaches
    documents ||--o{ document_versions : versions
    document_versions ||--o{ document_blocks : extracts
    document_versions ||--o{ chunks : chunks
    document_versions ||--o{ embeddings : embeds
    embedding_models ||--o{ embeddings : produces
    document_versions ||--o{ processing_jobs : processes
    preparations ||--o{ agent_runs : starts
    agent_runs ||--o{ agent_steps : executes
    agent_runs ||--o{ agent_run_documents : uses
    agent_runs ||--o{ agent_messages : converses
    agent_runs ||--o{ drafts : generates
    drafts ||--o{ draft_sections : contains
    drafts ||--o{ draft_revisions : records
    draft_sections ||--o{ draft_section_sources : grounds
```

## 데이터 규칙

- users에 사용자를 등록하면 DB 트리거가 비공개 개인 루트를 생성합니다.
- 아이디는 대소문자를 구분하지 않고 유일합니다. 비밀번호는 해시만 저장합니다.
- 공유 설정은 사용자 루트에만 적용하며 하위 폴더는 해당 설정을 상속합니다.
- 공유 폴더는 별도 복제 테이블이 아니라 is_shared인 루트를 조회하는 방식입니다.
- 사용자와 공고 조합이 유일하므로 같은 공고를 중복 담지 않습니다.
- 공고 담기와 파일 업로드는 별개입니다. 개인 트리는 문서가 있는 준비 항목만 조회합니다.
- 공식 첨부는 소유자가 없고 source_type=announcement입니다. 사용자 자료는 소유 폴더가 필수입니다.
- 복합 외래키로 폴더·준비 항목·분류·초안을 다른 사용자 자료와 잘못 연결하지 못하게 합니다.
- 버전 번호·해시·현재 버전·청크 순서·문서 작업·Agent 중복 요청 키에 유일 제약을 둡니다.
- 청크·초안 출처는 같은 문서 버전의 위치만 연결할 수 있습니다.
- 최신 버전 변경은 기존 is_current를 false로 바꾸고 새 버전을 등록하는 트랜잭션으로 처리합니다.
- updated_at은 DB 트리거로 갱신하며 timezone-aware 시간을 저장합니다.
- 원본은 파일 저장소에 두고 DB에는 저장 위치·크기·해시·추출 텍스트를 저장합니다.
- 실제 HTTP·RAG 접근 제어와 공유 해제 확인은 후속 API에서 구현해야 합니다.
- 폴더 이동 시 순환 경로 방지와 준비 폴더 관계 검증도 서비스에서 수행해야 합니다.

## pgvector 설치 상태

현재 Windows PostgreSQL 18.6에는 server-side vector 확장이 없습니다.
Python pgvector 패키지 설치만으로 서버 확장이 생기지는 않습니다.
호환되지 않는 PostgreSQL 16용 패키지나 출처 불명의 DLL은 설치하지 않았습니다.

기본 마이그레이션은 업무 테이블과 임베딩 메타데이터까지만 만듭니다.
실제 벡터를 TEXT/JSON/배열로 대체하지 않았고 벡터 검색이 활성화됐다고 취급하지 않습니다.
0002_vectors는 확장 설치 후 embedding_vectors에 실제 vector 값을 저장하도록 준비했습니다.

[pgvector 공식 Windows 설치 안내](https://github.com/pgvector/pgvector#windows)

호환되는 확장을 PostgreSQL 서버에 설치한 다음:

    cd backend
    .venv\Scripts\activate.bat
    python scripts/init_db.py --with-vectors

이 명령은 CREATE EXTENSION vector와 embedding_vectors 테이블 생성을 적용합니다.
해당 테이블은 embedding_id·dimensions를 embeddings와 연결하고 실제 벡터 차원을 검사합니다.

문서 요약 임베딩은 `embeddings.version_id`로 `document_versions`에 연결합니다. 버전·모델 조합마다 하나의 임베딩만 허용하며, 실제 벡터는 `embedding_vectors`에 저장합니다. 기존 청크 단위 임베딩을 버전 단위로 전환할 때는 `alembic/sql/0006_version_embeddings.up.sql`을 실행합니다. 이 SQL은 기존 `embeddings`와 `embedding_vectors`를 삭제하므로 재임베딩이 필요합니다.
모델이 미확정이라 차원을 고정하지 않았으며 HNSW는 모델별 차원 확정 후 추가해야 합니다.

## 파일 구성

- backend/app/database.py: SQLAlchemy Base·지연 생성 Engine·세션 팩토리
- backend/app/dependencies.py: 요청별 세션 의존성
- backend/app/core/config.py: 환경변수·PostgreSQL 연결 설정
- backend/app/models/: 영역별 모델
- backend/alembic/: 버전별 마이그레이션·고정 SQL 스냅샷
- backend/scripts/init_db.py: 프로젝트 DB 최초 생성·비파괴 마이그레이션
- backend/tests/test_database_schema.py: 실제 PostgreSQL 제약 통합 검사

## 실행·검증

backend 폴더에서 기존 .venv를 활성화합니다. uv는 사용하지 않습니다.

    python -m pip install -r requirements.txt
    python scripts/init_db.py

init_db.py는 기본 postgres/template DB에 업무 테이블을 만들지 않습니다.
프로젝트 DB가 없을 때만 만들고 기존 테이블을 삭제하거나 덮어쓰지 않습니다.
이미 버전 관리되는 DB에 재실행해도 데이터가 초기화되지 않습니다.

CMD에서 DB 통합 검사 포함 실행:

    set RUN_DB_TESTS=1
    python -m unittest discover -s tests -v

검사 자료는 롤백합니다. 일반 테스트 실행은 DB 통합 검사를 건너뜁니다.
DB 통합 10개와 기존 공고 조회 검사 8개를 통과했습니다.

## 이번 범위

테이블·연결 설정·마이그레이션 구성까지 완료했습니다.
로그인과 공고 정기 수집·공식 첨부 원본 저장을 DB에 연결했습니다. 개인 준비 목록·문서 업로드·원본 다운로드·삭제도 연결했습니다. 회원가입 API와 실제 OCR·RAG·Agent 실행은 아직 연결 전입니다.

공고 수집 상태 테이블 notice_sync_state와 documents 다운로드 상태 필드는 0002_notice_sync 마이그레이션으로 추가합니다. 자세한 설정은 [공고 정기 수집](notice-collection.md)을 참고하세요.

## 로그인 API

POST /api/auth/login은 username/password를 받아 Argon2 해시를 검증합니다. GET /api/auth/me는 현재 사용자 또는 user:null을 반환하며, POST /api/auth/logout은 세션을 폐기합니다. 세션 원문은 HttpOnly/SameSite=Lax 쿠키에만 전달하고 DB에는 SHA-256 해시를 저장합니다. 기본 만료는 8시간입니다.

SESSION_TTL_SECONDS, SESSION_COOKIE_SECURE, AUTH_ALLOWED_ORIGINS로 설정합니다. HTTPS 배포 시 Secure 쿠키를 활성화하고 실제 프론트 주소를 허용 목록에 설정합니다. 로그인 시도 제한은 프로세스별 메모리 기준입니다. 여러 워커에 걸친 공유 제한은 별도 저장소가 필요합니다.

## 공고별 채팅

0003_agent_chat에 agent_conversations와 agent_conversation_messages를 추가했습니다. 사용자·공고별 독립 기록을 저장하고 기존 agent_messages(실행 로그)와 수명을 분리합니다. [채팅 설계와 API](agent-chat.md)를 참고하세요.

개인 파일과 준비 공간의 소유권·버전·원본 저장 방식은 [개인 저장 문서](private-storage.md)를 참고하세요.
