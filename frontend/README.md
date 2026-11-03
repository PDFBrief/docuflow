# 프론트엔드 구조

React + TypeScript + Vite + Tailwind CSS로 구성합니다.

```text
src/
  App.tsx                  화면 연결과 콜백 전달
  components/
    common/                공통 Button, Icon, Panel, Toast
    layout/                AppLayout, Sidebar
  features/
    notices/               공고 카드, 검색·다중 필터, 페이지 이동
    preparation/           신청 준비 화면, 업로드, 개인 파일 트리, 카테고리
  hooks/
    useWorkspace.ts        준비 목록·파일·분류·알림 상태와 처리 로직
    useNoticeExplorer.ts   공고 조회, URL 필터, 선택 강조
  data/
    notices.ts             준비 공간의 기본 분류 카테고리
  services/                백엔드 API 클라이언트
  styles/                  공고 탐색기 스타일
  types/
    workspace.ts           공고·파일·탭 공통 타입
  index.css                기존 화면 스타일과 반응형 규칙
```

## 작성 기준

- 여러 기능에서 재사용하는 UI는 `components/common`에 둡니다.
- 전체 화면 틀과 내비게이션은 `components/layout`에 둡니다.
- 특정 기능에서만 사용하는 컴포넌트는 해당 기능 폴더(`features/notices`, `features/preparation`) 바로 아래에 둡니다.
- 기능 컴포넌트는 props와 콜백을 통해 데이터를 받습니다.
- 파일 선택·카테고리 편집처럼 해당 UI에만 필요한 상태는 컴포넌트 내부에서 관리합니다.
- 작업 공간의 공유 상태와 처리 로직은 `useWorkspace`에서 관리합니다.

## 실행·검증

```sh
npm ci
npm run dev
npm run build
npm run lint
```

공고 탐색은 백엔드 GET /api/notices를 통해 DB에 저장된 기업마당 공고를 받습니다. 서버가 한국시간 매일 14시에 최신 500건과 공식 첨부 원본을 수집합니다. 상세 설정은 ../docs/notice-collection.md를 참고하세요.
필터는 URL 쿼리에 저장되며 새로고침·링크 공유 시 복원됩니다.
왼쪽 탐색기는 로그인한 사용자가 준비 목록에 담은 공고를 최상위 폴더로 표시합니다. 파일이 없어도 공고 제목과 업로드 버튼이 나타나며 선택한 파일은 해당 공고 아래에 표시됩니다.
공식 첨부파일은 개인 트리에 표시하지 않습니다. 별도의 내 준비 목록 메뉴 없이 트리에서 공고별 준비 공간을 엽니다.
트리 검색은 개인 공고·파일·분류만 검색하며 메인 공고 필터와 독립적입니다.
분류 폴더와 선택한 로컬 폴더의 상대 경로를 트리로 표시합니다.
화살표·Home·End·Enter·Space 키를 지원합니다.

준비 목록과 사용자 업로드 파일은 DB에 저장하고 원본은 서버 저장소에 보관합니다. 새로고침과 재로그인 후 복원됩니다.
파일 원본 전송·저장·다운로드·삭제를 지원합니다. ZIP 압축 해제, OCR·AI 분류, 초안 작성과 문서 내용 뷰어는 아직 연결 전입니다.

자세한 API 설정·조회 범위·검증·남은 항목은 ../docs/notice-explorer.md를 참고하세요.

## 로그인 UI

비로그인 사이드바에는 로그인 버튼만 제공하며, 준비 목록·개인 트리는 숨깁니다.
공고 상세 열람은 비로그인도 가능하고, 준비 목록에 담기·개인 업로드·채팅에는 로그인이 필요합니다.
PostgreSQL users/sessions와 연결한 실제 인증 API를 사용합니다.

- GET /api/auth/me → { user: { id, username } }
- POST /api/auth/login → { user: { id, username } }
- POST /api/auth/logout → 성공 상태

세션 쿠키는 credentials: include로 전달합니다. 서버가 확인한 사용자만 로그인 처리합니다.
테스트용 로그인이나 브라우저 저장소에 계정·비밀번호를 저장하는 로직은 없습니다.
비밀번호는 Argon2로 검증하며, HttpOnly 쿠키로 8시간 로그인 상태를 유지합니다. 로그아웃하면 DB 세션도 폐기합니다.
계정 변경·로그아웃 시 작업 공간 상태를 새로 만들어 다른 사용자의 자료가 남지 않게 합니다.
보호된 API용 get_current_user 의존성을 제공합니다. 사용자 파일·준비 목록은 현재 계정 기준으로 저장·조회하며 공개 문서와 구분합니다.

## 공고별 채팅

features/agent/AgentChatPanel.tsx와 services/chat.ts가 오른쪽 채팅창과 메시지 API를 담당합니다. 로그인 사용자·공고별로 DB에 기록을 분리하고 다시 열 때 복원합니다. 현재 실제 에이전트는 연결 전이며 메시지 저장·조회가 동작합니다. 분류 설정·분류 시작·수동 분류 선택은 제거했습니다. 상세 내용은 ../docs/agent-chat.md를 참고하세요.

개인 저장 구조와 API는 [개인 준비 목록과 업로드 저장](../docs/private-storage.md)을 참고하세요.

카드를 클릭하면 상세 화면을 열며, 미등록 공고에는 담기 버튼만 표시합니다. 담으면 업로드·채팅이 나타나고 준비 목록에서 삭제하면 다시 숨깁니다. 삭제한 준비 공간의 파일·대화는 재담기 시 복원됩니다.
