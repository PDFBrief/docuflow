# AutoDocument

## Vultr GPU 서버에 Docker로 배포

Dockerfile·Compose·Caddy 설정과 SSH 터널 확인, GPU 모델 준비, 도메인 공개 절차는
[Docker 배포 안내](docs/docker-deployment.md)를 참고하세요. 서버는 루트 `.env`를 사용하며,
기존 로컬 실행의 `backend/.env`와 `requirements.txt`는 유지합니다.

React + TypeScript + Tailwind CSS 프론트엔드와 FastAPI 백엔드 기본 프로젝트입니다.

## 실행

프로젝트 루트에서 터미널 두 개를 열어 각각 실행합니다.

### 백엔드

Python 3.12와 venv, pip를 사용합니다.

```powershell
cd backend
py -3.12 -m venv .venv --prompt .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### 프론트엔드

```powershell
cd frontend
npm ci
npm run dev
```

- 시작 화면: http://localhost:5173
- API 문서: http://127.0.0.1:8000/docs
- 상태 확인: http://127.0.0.1:8000/api/health

개발 중 /api 요청은 Vite 프록시가 백엔드로 전달합니다.
배포 환경에서도 /api 경로를 백엔드로 연결해야 합니다.

## 검증

frontend 폴더에서 npm run build 및 npm run lint로 확인합니다.
의존성 버전은 frontend/package-lock.json과 backend/requirements.txt으로 관리합니다.

현재 기본 화면과 API 연결 확인만 구현되어 있습니다.

## 패키지 목록 저장

백엔드 가상환경 활성화 후 python -m pip freeze > requirements.txt 명령으로 갱신합니다.
명령 프롬프트(cmd)에서는 .venv\Scripts\activate.bat 로 활성화합니다.



## PostgreSQL

프로젝트 DB는 docuflow입니다. 테이블 구성·마이그레이션·pgvector 설치 상태는 [DB 설계](docs/database.md)를 참고하세요.

## 공고 정기 수집

백엔드 실행 중 매일 한국시간 14시에 공고와 공식 첨부파일을 수집합니다. 본문·메타데이터는 PostgreSQL, 파일 원본은 backend/storage에 보관합니다. 화면은 저장된 공고를 조회합니다. 설정과 수동 실행은 [공고 수집 문서](docs/notice-collection.md)를 참고하세요.

## 공고 검색과 자동 임베딩

공고 검색은 텍스트 부분 일치와 의미 검색을 함께 사용합니다. 정기 수집·새로고침으로 신규 공고나 내용 변경이 저장되면 별도 CPU 워커가 자동으로 임베딩합니다. 기존 공고의 누락 임베딩도 시작 시 작업에 등록하고 배치별로 저장합니다. 모델 준비·작업 상태·수동 실행은 [공고 검색 안내](docs/announcement-search.md)를 참고하세요.

## 개인 준비 목록과 파일 저장

로그인한 사용자의 준비 공고와 업로드 파일을 저장하고 새로고침·재로그인 후 복원합니다. 원본 다운로드와 삭제도 연결되어 있습니다. [개인 저장 구조와 API](docs/private-storage.md)를 참고하세요.
