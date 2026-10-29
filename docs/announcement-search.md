# 공고 의미 검색

검색 버튼이나 Enter로 확정한 q가 있으면 Qwen3-Embedding-0.6B CPU 검색을 실행합니다.
빈 검색어는 기존 목록 조회·정렬을 사용합니다. 개인 준비 목록은 기존 로컬 필터를 유지합니다.

공고 벡터와 동일한 Hugging Face 고정 리비전 및 1024차원으로 검색어를 임베딩하고,
query 프롬프트와 정규화를 적용합니다. pgvector 코사인 거리순으로 검색한 뒤
기존 지역·접수 상태 등 필터를 적용한 결과를 페이지로 나눕니다.
검색어가 있으면 관련도순을 사용합니다.

정식 모델 ID는 announcements-qwen3-0.6b-97b0c614-1024-v1입니다.
모델 리비전은 97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3으로 고정합니다.
입력은 제목·분류·지원 대상·설명이며 공고당 1024차원 벡터 하나를 저장합니다.
테스트용 최신 등록을 자동 선택하지 않습니다. 워커 초기화 시 모델 리비전·차원·원문·해시가
모두 같은 기존 테스트 벡터만 정식 등록으로 복사해 재사용합니다. 인공 벡터는 제외합니다.

## 자동 생성·갱신

14시 정기 수집과 새로고침은 같은 upsert_notice 경로에서 공고 저장과 작업 등록을
같은 트랜잭션으로 처리합니다. ANNOUNCEMENT_EMBEDDING_ENABLED=false는 자동 워커만 끄며
작업 등록은 유지합니다. pgvector/작업 테이블이 없는 설치에서는 기존 공고 수집만 유지합니다.
조회수·수집 시각만 변경되면 다시 임베딩하지 않습니다. 신규 공고 및 입력 텍스트 변경만 등록합니다.

announcement_embedding_jobs는 공고·모델별 최신 작업 하나를 유지합니다.
API 서버 수명주기에서 별도 CPU 프로세스를 자동 실행하며, DB advisory lock으로 워커 중복을 막습니다.
워커는 시작할 때 전체 기존 공고를 100개씩 스캔해 누락 작업을 채우고, 기본 4개씩 계산·저장합니다.
실행 중 작업은 재시작 시 복구하고, 실패는 60/120초 대기 후 최대 3회 시도합니다.
종료 시 진행 중 계산은 중단될 수 있으나 작업이 DB에 남아 다음 실행에서 다시 처리합니다.
계산 도중 수정된 공고는 원문 해시를 다시 검사해 오래된 결과를 저장하지 않습니다.
새 내용의 작업이 등록된 공고는 이전 벡터를 의미 검색에서 제외하고 텍스트 검색은 유지합니다.

```powershell
cd backend
.\.venv\Scripts\python.exe scripts/init_db.py --with-vectors
# 다른 컴퓨터에서 처음 실행할 때 모델 준비
.\.venv\Scripts\python.exe scripts/embed_announcements.py --download-model
# 이후 FastAPI 시작 시 자동 워커 실행
```

수동 운영은 자동 워커를 끈 상태에서 아래 명령을 사용합니다.

```powershell
# 전체 공고 작업 등록 및 호환되는 기존 벡터 이전만
.\.venv\Scripts\python.exe scripts/embed_announcements.py --enqueue-only
# 지속 처리 (중단 후 같은 명령으로 재개)
.\.venv\Scripts\python.exe scripts/embed_announcements.py
# 실패 작업을 다시 대기열에 넣고 처리
.\.venv\Scripts\python.exe scripts/embed_announcements.py --retry-failed
```

--once는 현재 실행 가능한 작업이 없으면 종료하므로 재시도 대기 시간까지 기다리지는 않습니다.
GET /api/notices/embeddings/status에서 total/saved와 queued/running/completed/failed 개수를 확인합니다.
saved는 기존 저장 벡터 수이며 갱신 대기 중인 오래된 벡터가 포함될 수 있습니다.
배치 크기와 워커 CPU 스레드는 ANNOUNCEMENT_EMBEDDING_BATCH_SIZE(4),
ANNOUNCEMENT_EMBEDDING_THREADS(2)로 조정합니다. API 프로세스도 검색용 모델을 별도로 로드하므로
워커와 검색 모델의 메모리를 모두 확보해야 합니다.

서버 환경에 sentence-transformers가 필요합니다. 위 정식 스크립트로 모델을 미리 다운로드합니다.
검색 서버는 로컬 모델만 사용하며 첫 검색은 모델 로딩 때문에 느릴 수 있습니다.
모델은 프로세스 메모리에 보관하고 최근 검색어 128개의 벡터를 캐시합니다.
프로세스당 CPU 연산을 하나로 제한하며 추가 검색은 최대 30초 대기합니다.
동일 검색어는 앞선 검색의 캐시를 재사용하며, 30초를 초과하면 텍스트 검색으로 전환합니다.
화면 요청 취소가 이미 시작된 CPU 연산을 강제 종료하지는 않습니다.

텍스트 검색과 의미 검색을 합쳐 중복 제거 후 페이지로 나눕니다.
제목·기관·수행기관·키워드·설명·지원 대상·지역에서 대소문자를 구분하지 않는 부분 일치를 사용합니다.
제목 일치 → 기타 텍스트 일치 → 의미 검색만 일치하는 공고 순으로 표시합니다.
텍스트 일치에는 임베딩 유무나 거리 제한을 적용하지 않으며 기존 지역·상태 필터는 동일하게 적용합니다.
의미 검색 후보는 코사인 거리 0.35 미만(유사도 0.65 초과)만 허용합니다.
거리 0.35인 경계값은 제외하며, 두 검색 모두 일치하지 않으면 빈 목록과 total=0을 반환합니다.
의미 검색이 준비 중이거나 실패하면 searchMode=text_only로 텍스트 검색 결과와 안내를 반환합니다.
정상 의미 검색은 searchMode=hybrid, 검색어가 없는 목록은 browse입니다.
기본 접수 상태 필터 때문에 마감된 공고는 접수 상태에서 마감 포함 시 조회할 수 있습니다.
