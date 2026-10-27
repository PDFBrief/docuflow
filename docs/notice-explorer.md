# 공고 탐색 UI 개편

## 변경 구조

- frontend/src/components/layout: 300px 개인 파일 사이드바, 로그인 안내, 모바일 드로어·포커스 복원.
- frontend/src/components/common: FileBadge와 OcrIndicator 공통 컴포넌트 추가.
- frontend/src/features/notices: NoticeFilters, NoticeCard, NoticeListPage, noticeQuery. 개인 파일 트리는 features/preparation/PersonalFileTree.tsx와 fileTree.ts.
- frontend/src/hooks: useNoticeExplorer는 API·URL·필터 관리, useWorkspace는 기존 준비 공간 관리.
- frontend/src/services/notices.ts: 백엔드의 정규화된 응답만 사용.
- frontend/src/styles/explorer.css: 시안 색상·간격·반응형 스타일.
- backend/app/routers/notices.py: GET /api/notices와 페이지·입력 검증.
- backend/app/services/notices.py: 기업마당 호출, 메모리 캐시, 정규화·필터·정렬.
- backend/app/schemas/notices.py: 응답 스키마.
- backend/tests/test_notices.py: 정규화·날짜·중복·필터·캐시·페이지 검사.

## 실행

backend 폴더에서 .venv를 활성화한 다음 실행합니다.

    python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

frontend 폴더에서 실행합니다.

    npm run dev

## 백엔드 설정

backend/.env.example을 참고해 backend/.env에 BIZINFO_API_KEY를 지정합니다.
키는 백엔드에서만 읽으며 프론트·코드·로그에 포함하지 않습니다.
실제 연결 검증에서는 사용자의 명시적 허용을 받아 기존 테스트 키를 재사용했습니다.
키가 없으면 503, 외부 API 실패 시 키가 없는 안내 메시지로 502를 반환합니다.

기본 조회 범위는 최근 500건이며 BIZINFO_NOTICE_LIMIT로 100~2000건을 설정할 수 있습니다.
100건씩 나눠 수집하고 공고 ID로 중복을 제거한 뒤 5분간 프로세스 메모리에 캐시합니다.
지역·분야·지원 대상·상태·파일·검색 필터와 정렬·20건 단위 페이지 이동은 이 범위 안에서 수행합니다.
필터 변경마다 외부 API를 재호출하지 않습니다. 화면에 최근 N건 검색 범위를 표시합니다.
전체 과거 공고 검색을 의미하지 않습니다. 전체 이력은 추후 수집 DB로 전환해야 합니다.

응답의 sourceTotal은 외부 API가 알려준 전체 건수, scannedCount는 실제 가져온 건수입니다.
truncated가 true이면 전체 외부 목록의 일부만 조회한 것입니다.
필터 결과 total은 이 조회 범위에서 필터에 맞는 공고 수입니다.
트리는 메인 공고 페이지와 독립적이며, 로그인한 사용자가 파일을 추가한 준비 공고만 표시합니다.

## 동작과 가정

- 날짜는 Asia/Seoul에 해당하는 UTC+9 날짜로 비교하며 마감 당일은 D-0입니다.
- 접수중 필터는 마감 임박을 포함합니다. 기본 목록은 마감 공고를 제외합니다.
- 비정상·빈 신청기간은 상시/미정으로 표시하고 기본 목록에 포함합니다.
- HWP 필터는 HWPX도 포함합니다.
- 지역의 전남·광주는 명세에 맞춰 전남광주로 묶습니다.
- 파일명 또는 URL이 같으면 첨부·본문출력파일을 한 항목으로 합칩니다.
- 파일 확장자는 URL이 아니라 파일명에서 읽습니다.
- 파일 링크는 공식 API의 원본 URL을 새 창으로 엽니다.
- 공고 제목은 공식 상세 페이지로 연결합니다.
- 로컬 예시 공고는 제거했으며 실제 API 실패를 예시 데이터로 숨기지 않습니다.
- 이전 화면의 준비 목록·서류 추가·수동 카테고리 변경은 유지합니다.

## TODO / 미연결

- OCR 상태 저장소가 아직 없어 모든 공식 첨부는 pending입니다. 완료 필터는 결과 없음이 정상입니다.
- 초안 작성 버튼은 비활성화하고 TODO로 남겼습니다.
- 개인 트리의 파일을 선택하면 해당 준비 공간을 열고 파일 행을 강조합니다. 파일 내용 뷰어는 구현 전입니다.
- 준비 목록·파일 정보의 DB 영속화와 실제 업로드는 기존처럼 미구현 상태입니다.
- 공고 수집·전체 검색 DB, 인증·권한, OCR·임베딩·RAG·Agent는 이번 변경 범위 밖입니다.

## 검증

    cd backend
    python -m unittest discover -s tests -v

    cd frontend
    npm run build
    npm run lint

추가로 실제 API와 Edge 헤드리스 브라우저에서 트리 키보드 탐색, URL 복원,
다중 필터, 페이지 이동, 준비 목록과 파일 추가, API 오류·재시도,
390px 모바일 화면의 가로 넘침과 드로어·Escape·포커스 복원을 확인했습니다.

## 개인 파일 트리 변경

- 공고 탐색 메뉴는 사이드바에서 제거했습니다. 로고를 누르면 공개 공고 목록으로 이동합니다.
- 비로그인 상태에는 로그인 안내·버튼만 표시합니다.
- 로그인 상태에서만 내 준비 목록, 개인 파일 트리, 계정·로그아웃을 표시합니다.
- 파일이 한 개 이상 있는 공고만 트리에 표시하고, 마지막 파일 삭제 시 루트도 사라집니다.
- 트리 데이터는 useWorkspace.documents이며 기업마당 Notice.files를 사용하지 않습니다.
- 분류를 지정한 파일은 분류 폴더 아래에, 폴더 선택 파일은 상대 경로를 보존해 표시합니다.
- ZIP 내부 압축 해제는 이번 UI 변경에서 구현하지 않았습니다.
- 개인 트리 검색은 공고명·파일명·분류 기준이며 메인 검색·필터·페이지와 무관합니다.
- 로그인 폼과 세션 확인 훅은 PostgreSQL 기반 인증 API와 연결되어 있습니다.
- 실제 계정으로 로그인하며 브라우저 저장소에 비밀번호나 세션 토큰을 저장하지 않습니다.
