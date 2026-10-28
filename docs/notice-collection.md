# 공고 정기 수집과 원본 저장

FastAPI가 실행되는 동안 매일 **한국시간 14:00**에 기업마당 공고를 수집합니다. 30초 이내 간격으로 시각을 확인하므로 실제 시작에는 최대 약 30초 차이가 있을 수 있습니다. 서버가 꺼져 있던 회차는 시작할 때 최신 미실행 회차를 한 번 보충합니다. 수집이 끝난 같은 회차는 재시작해도 반복하지 않으며, PostgreSQL advisory lock으로 여러 API 워커의 동시 수집을 막습니다.

현재 BIZINFO_NOTICE_LIMIT 기본값은 최신 **500건**입니다. API가 제공하는 전체 목록과는 다르며, 설정 범위는 1~10000건입니다. 한 번 저장한 이전 공고는 이후 최신 범위에서 빠져도 지우지 않아 이력이 쌓입니다. 화면 검색은 이 저장된 목록을 대상으로 합니다. 원문 웹사이트의 별도 크롤링 없이 API의 본문 요약과 원본 응답 전체를 보관합니다.

## 저장 구조

- announcements: 제목, 본문 요약, 기관, 지원 대상·기간, 상세/신청 링크, 수집 시각, 원본 JSON, 응답 해시. 공고 ID로 갱신합니다.
- documents: 공고별 공식 첨부파일 이름·URL·다운로드 상태·실패 사유. 개인 업로드와 소유권을 분리합니다.
- document_versions: 원본 SHA-256, 크기·MIME·저장 경로·버전. 내용이 같으면 버전을 늘리지 않고, 내용이 바뀌면 기존 버전을 보존합니다.
- notice_sync_state: 완료 회차 날짜, 실행 상태, 시작/종료 시각, 수집·다운로드·실패 건수와 오류 요약.
- backend/storage/announcements/<hash 앞 2자리>/<SHA-256>: 실제 파일 원본. 원본 바이너리를 PostgreSQL BYTEA에 넣지 않고 DB에서 저장 경로로 연결합니다. 저장소 폴더는 Git에서 제외합니다.

API의 @ 구분 첨부파일을 개별 파일로 나누며, 파일명이나 URL이 중복인 첨부/본문 출력 파일은 합칩니다. 공식 목록에서 제거된 첨부는 삭제 표시하고 이전 원본·버전을 보존합니다. 파일별 실패는 공고 전체를 롤백하지 않습니다. partial 회차의 실패 파일은 다음 날 수집 또는 수동 수집에서 재시도합니다. 수집 자체가 실패한 경우에는 15분 후 다시 시도합니다.

파일은 스트리밍 다운로드하고 기본 50MB 제한을 적용합니다. HTML 오류 응답을 파일로 저장하지 않으며, 다운로드 도중 중단된 임시 파일은 정리합니다. 기본 허용 다운로드 호스트는 www.bizinfo.go.kr와 bizinfo.go.kr이며 리디렉션도 검사합니다. 별도 공식 호스트가 필요한 경우에만 NOTICE_ATTACHMENT_HOSTS에 추가합니다.

## 실행

backend/.env의 DATABASE_URL과 BIZINFO_API_KEY를 설정하고 가상환경을 활성화합니다.

```bat
python scripts/init_db.py
python -m uvicorn app.main:app --reload
```

NOTICE_SYNC_ENABLED=true가 기본값입니다. 서버가 실행 중이어야 예약 수집할 수 있습니다. PC나 서버가 꺼져 있어도 실행되는 운영체제 예약 작업은 설치하지 않습니다.

최초/수동 수집은 HTTP 서버 없이도 실행할 수 있습니다.

```bat
python scripts/collect_notices.py
```

작게 확인하려면 --limit 5, 완료되지 않은 예약 회차만 보충하려면 --scheduled를 사용합니다. 예약 회차 보충은 해당 회차에서 이미 받은 원본을 재다운로드하지 않습니다. 수동 일반 수집은 파일을 다시 확인하여 같은 URL의 내용 변경도 탐지합니다.

## 설정

backend/.env.example을 참고하세요.

| 설정 | 기본값 | 의미 |
|---|---|---|
| NOTICE_SYNC_ENABLED | true | 서버 내부 스케줄러 사용 |
| BIZINFO_NOTICE_LIMIT | 500 | 매 회차 최신 공고 수집 범위 |
| DOCUMENT_STORAGE_PATH | storage | backend 기준 원본 디렉터리 또는 절대 경로 |
| NOTICE_MAX_FILE_MB | 50 | 개별 첨부 최대 크기 |
| NOTICE_ATTACHMENT_HOSTS | 빈 값 | 추가로 허용할 공식 첨부 호스트 |

AWS 배포 시 파일 저장소를 영속 볼륨에 두어야 합니다. DB 백업과 별도로 파일 원본도 보존해야 합니다. S3 연동은 아직 구현하지 않았습니다.

## 조회 API

- GET /api/notices: DB에 저장한 공고 검색·필터·정렬·페이지 이동. 조회 시 기업마당 API를 호출하지 않습니다. 마감 상태는 한국시간 현재 날짜로 계산합니다.
- GET /api/notices/files/{document_id}: 저장된 공식 첨부 원본 다운로드. 사용자 업로드 ID로는 내려받을 수 없습니다.
- POST /api/notices/refresh: 새로고침 버튼에서 기업마당 API 캐시를 우회해 공고 본문·첨부 메타데이터를 즉시 갱신합니다. 원본 바이너리 다운로드는 정기 수집에서 처리하며 예약 회차 완료 날짜는 변경하지 않습니다. 기존 수집이 실행 중이면 409를 반환합니다.
- GET /api/notices/sync/status: 한국시간 다음 실행 시각, 완료 회차, 진행 상태·건수. 원본까지 수동 재수집하려면 collect_notices.py를 사용합니다.

원본 저장이 완료된 첨부는 로컬 다운로드 API를 사용하고, 아직 저장되지 않은 첨부는 기존 공식 URL을 제공합니다. OCR/임베딩은 이 수집기에서 실행하지 않습니다.

## 마이그레이션과 검증

0001_core → 0002_notice_sync → 0003_agent_chat → 0002_vectors 순서입니다. pgvector 미설치 환경은 init_db.py가 0003_agent_chat까지 적용합니다. 0002_vectors는 선택적인 후속 마이그레이션입니다.

```bat
set RUN_DB_TESTS=1
set NOTICE_SYNC_ENABLED=false
python -m unittest discover -s tests -v
```

정기 수집 시각, 파일 구분·중복, 파일 원본 저장, 버전 변경·제거, HTML 오류·파일 크기·리디렉션 검사를 포함합니다. DB 검증 자료는 종료 시 롤백합니다.

기업마당 API의 페이지/조회 파라미터는 [공식 API 설명](https://www.bizinfo.go.kr/apiDetail.do?id=bizinfoApi)을 참고합니다.
