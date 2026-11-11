# 회사정보 준비: UI → 작업 → DB → 초안 검색

## 사용자 흐름

공고 준비 화면의 업로드 목록 아래 **회사정보 준비** 버튼을 누릅니다. 사용자/공고에 연결된 현재 파일들의 전체·페이지·단락 임베딩이 끝났는지 확인한 뒤 스냅샷을 확정하고 큐에 넣습니다. 버튼 HTTP 요청은 LLM 처리 완료를 기다리지 않습니다.

작업은 API가 감독하는 별도 프로세스에서 실행합니다. 화면을 닫아도 계속 진행하고 서버 재시작으로 중단된 running 작업은 임대 만료 후 재시도합니다(최대 3회). 중복 클릭은 같은 활성 작업을 반환합니다. 완료 뒤 다시 준비하면 새 버전을 만들고 이전 버전은 삭제하지 않습니다.

현재 생성 방식은 **공고 요구사항/개요 → 임베딩으로 회사 원문 후보 선별 → A 후보·출처·벡터 DB 저장 → 후보에 한정한 제한 검증 → 최종 상태 저장**입니다. 검색 전에 모든 질문을 별도 검증하거나 검색 후보마다 LLM 재정렬을 반복하지 않습니다. 원문은 재작성하지 않으며 기존 벡터를 재사용합니다. 계획·필요성·전략 등을 포함해 신청 기업이 설명·입증·작성해야 할 내용을 검색하고, 사업 설명은 회사 사실과 분리된 검색 문맥으로 활용합니다. 테스트 스크립트와 API가 공통 구현을 사용합니다.


## 새 테이블

- `company_information_documents`: 사용자·준비공간·공고·버전, 작업 상태, 입력 스냅샷/해시, 요구사항·부족 정보·진단, 단위 수, 임대/재시도 이력
- `company_information_units`: A 원문 내용·문맥·실제 임베딩 입력/해시·모델·차원·pgvector, 원본 출처와 요구사항 연결. 각 행이 한 검색 단위

기존 chunks/chunk_blocks 및 원본 문서·임베딩 테이블은 변경하지 않습니다. 마이그레이션은 `0010_company_information`입니다. JSON 파일만 생성하는 테스트와 달리, 실제 작업은 결과와 벡터를 이 두 테이블에 원자적으로 저장합니다.

원문 후보는 검증을 시작하기 전에 `company_information_units`에 저장합니다. 작업 상태는 검증 중에만 running이며, 한도에 도달하면 재개 큐에 넣지 않고 종료합니다. 각 단위의 `requirement_links[].verification_status`에 `verified`, `pending`, `rejected`를 기록합니다. 후보 보관도 원문·권한·벡터 무결성 검사를 통과해야 합니다.

`ready`는 최소 한 개의 검증된 근거가 있어 자동 초안 검색이 가능한 상태입니다. 미검증 후보가 남아도 전체 A 완료를 막지 않습니다. 검색 API는 verified 연결이 있는 단위만 SQL 단계에서 반환하며 pending/rejected는 제외합니다. 검증된 근거가 하나도 없으면 후보를 보관한 채 `needs_review`로 작업을 종료합니다. UI는 저장 수·검증 수·미검증 수·제외 수와 미확인 항목을 구분합니다. 종료한 검증 대기 상태도 진행률 100%로 표시하며, 이것은 정보 완비나 사실 인증이 아닙니다.

선별 후보에서 답을 확인하지 못한 상태는 `not_found_in_selected_sources` 또는 `validation_incomplete`로 기록합니다. 회사 원문 전체에 정보가 없다고 판정하지 않습니다. 미확인 항목은 상태 API의 `reviewItems`이며, `missingInformation`과 구분합니다.


업로드/수정/삭제 또는 공고 원본이 바뀌면 입력 스냅샷과 달라집니다. 생성 중 바뀐 작업은 `superseded`, 기존 A는 상태 조회에서 `stale=true`이며 최신 초안 검색은 409로 막습니다. 바뀐 자료를 섞어 저장하지 않습니다.

## 팀원 연동 API

모든 API는 기존 로그인 쿠키와 사용자 권한을 사용하고 응답은 no-store입니다. 다른 사용자의 A는 조회·생성·검색할 수 없습니다.

### 생성

`POST /api/preparations/{announcement_id}/company-information`

본문 없이 호출합니다. 202와 작업 상태를 반환합니다. 파일 처리 미완료는 409이며 해당 파일명을 안내합니다.

### 상태

`GET /api/preparations/{announcement_id}/company-information`

주요 필드: `id`, `version`, `status`, `unitCount`, `readyForDraft`, `availableDocumentId`, `stale`, `missingInformation`, `error`, `stage`, `verificationCounts`(verified/pending/rejected), `reviewItems`.

상태: `not_created`, `queued`, `running`, `ready`, `needs_review`, `failed`, `superseded`.

**팀원은 readyForDraft=true일 때만 초안 검색을 시작해야 합니다.** 새 버전 생성 중 동일 스냅샷의 이전 ready 버전이 있으면 기존 버전을 계속 사용할 수 있습니다. 자료가 달라지면 사용할 수 없습니다.

### 신청서 항목별 근거 검색

`POST /api/preparations/{announcement_id}/company-information/search`

```json
{
  "embedding": [0.1, 0.2],
  "model": "실제로 사용한 임베딩 모델명",
  "limit": 5
}
```

위 2차원 값은 요청 구조 설명용입니다. 실제로는 신청서 항목명+작성 안내를 A와 같은 모델(기본 bge-m3:latest)로 임베딩한 전체 벡터를 전달합니다. 모델/차원 불일치는 422, 최신 A 미준비는 409입니다.

반환: A `documentId`·버전, `missingInformation`, 그리고 `items`의 `content`, `context`, `similarity`, `sourceRefs`, `requirementLinks`. 에이전트는 본문과 원문 문맥·출처를 함께 사용하고 부족한 정보를 임의 생성하지 않습니다. A 전체 MD 파일을 임베딩하거나 파일 경로를 직접 읽는 방식이 아닙니다.

## 배포

운영 서버의 develop에 병합한 변경을 pull한 다음, 프로젝트 루트에서:

```bash
sudo docker compose build backend migrate web
sudo docker compose run --rm migrate
sudo docker compose up -d backend web
```

`migrate`는 기존 `scripts/init_db.py --with-vectors`로 새 revision을 적용합니다. 새 DB를 만들거나 데이터를 초기화할 필요는 없습니다. API를 재시작하면 회사정보 워커도 시작합니다. 운영 DB에는 아직 이 변경을 적용하지 않았습니다.

로컬에서 DB 마이그레이션만 적용할 경우 backend 디렉터리에서 올바른 DATABASE_URL을 설정하고 `python -m alembic upgrade head`를 실행합니다. 원격 DB를 자동으로 추측하거나 다른 DB로 폴백하지 않습니다.

기본 워커 활성화: `COMPANY_INFORMATION_ENABLED=true`. 생성 설정은 `COMPANY_INFORMATION_MAX_SECTIONS`(8), `COMPANY_INFORMATION_CONTEXT`(8192), `COMPANY_INFORMATION_VALIDATION_CALLS`(12), `COMPANY_INFORMATION_VALIDATION_SECONDS`(180), `COMPANY_INFORMATION_REQUEST_TIMEOUT`(45초)입니다. LLM 모델 자체는 기존 설정을 사용합니다.

## 검증 범위

프런트엔드 빌드와 격리된 로컬 PostgreSQL 스키마에서 마이그레이션 SQL, 생성 큐, 중복 요청, 작업 어댑터, 실제 pgvector 저장/코사인 검색, 소유권 차단, 원본 일치, 스냅샷 변경, 실패/재시도, 임대 복구를 검사합니다. 스키마·데이터는 테스트 트랜잭션 종료 시 롤백합니다. 새 A를 실제 운영 데이터에서 생성·배포 완료했다는 뜻이나 LLM 의미 판단 품질을 보증하는 것은 아닙니다.

## 후보 선저장·제한 검증 v4

- 관련 원문 후보를 중복 제거해 원문·출처·임베딩과 함께 DB에 먼저 저장합니다. 파일 출력에는 `candidate_information.json`에 검증 전 후보를 보존하고 `company_information.json`에 최종 상태와 단위별 검증 상태를 기록합니다.
- 검증은 검색으로 선별한 후보만 읽습니다. 답을 못 찾았다는 이유로 나머지 업로드 원문을 전체 탐색하지 않습니다.
- 기본 검증 한도는 **작업당 LLM 호출 12회 또는 검증 시작 후 180초 중 먼저 도달하는 시점**입니다. 공고 분석·임베딩 검색 시간까지 포함한 전체 A 생성 시간 제한은 아닙니다. 모델 요청에는 남은 검증 시간에 맞춘 timeout을 전달합니다.
- `candidate-verification-budget.json`에 시작 시각·최초 한도·누적 시도 수를 요청 전에 기록합니다. 실패한 호출도 차감하고, 모델 응답 재생성 시도는 검증 동안 1회로 고정합니다. 프로세스 복구나 CLI 재실행도 같은 작업 폴더에서는 한도를 초기화하지 않습니다. 성공한 동일 요청 캐시는 재사용합니다.
- 한도 도달·검증 미완료는 자동 재개 사유가 아닙니다. 검증된 단위와 미검증 후보를 구분해 최종 저장합니다. 모델 지연으로 초기 단계가 중단된 경우도 전체 파이프라인을 반복 큐에 넣지 않습니다. 기존 프로세스 임대 유실 복구는 유지합니다. 사용자 간 큐 순서나 공유 모델 자원 정책은 변경하지 않습니다.
- 공고/회사 인용은 원문 구절 ID로 연결하고, 긍정적 근거에는 별도 의미 검수를 수행합니다. 긴 입력 분할과 사용자·모델·출처 범위 검사를 유지합니다.
- DB 컬럼 추가·마이그레이션은 없습니다. 스냅샷 레시피는 `company-source-a-v4`이므로 이전 A는 새 정책 결과로 재생성해야 합니다. 배포만으로 이전 실행의 원문 후보를 새 정책으로 변환하지 않습니다.

검증은 후보 선저장, 한도 후 종료, 나머지 자료를 읽지 않음, 재시작 시 한도 유지, 검증되지 않은 후보의 SQL 검색 차단을 포함합니다. 62개 요구사항·114개 회사 단락의 합성 입력에서도 한 번의 실행으로 후보를 저장하고 검증 호출 12회 이내에 종료하는지 검사합니다. 이는 실제 LLM의 의미 판정 정확도나 운영 서버 전체 작업 시간을 보증하는 검사는 아닙니다.

회사정보 전용 생성·판정 모델은 선택 설정 `COMPANY_INFORMATION_MODEL`로 지정할 수 있습니다. 미설정 시 기존 `LLM_MODEL_NAME`을 유지합니다. 서버 Ollama에 설치된 모델명을 사용해야 하며 자동 다운로드나 기본 모델 변경은 하지 않습니다. 모델명 변경도 A 스냅샷 및 검증 캐시를 구분합니다. 작은 모델의 의미 오판은 입력 분할이나 정확 인용만으로 해결되지 않으므로 실제 회사정보 결과를 따로 평가해야 합니다.

검색 범위 정책 v3: `applicant_requirement`와 사전 판정 `applicant_response`를 추가합니다. 사업 설명은 가장 가까운 공고 구절을 문맥으로 연결해 검색어 확장에 사용하며, 회사 원문이나 요구사항 충족 근거로 저장하지 않습니다. 기존 회사정보/자격 분류도 호환합니다. 이전의 좁은 분류 결과를 재사용하지 않도록 판정·검색 캐시 정책 및 A 스냅샷 레시피를 갱신했습니다.

공고 분석의 로컬 모델 응답 지연에도 대비해, 저장된 전체·페이지·단락 임베딩 비교 결과가 있으면 LLM 호출 전에 초기 원문 후보를 DB와 `candidate_information.json`에 저장합니다. 분석 중 연결·읽기 시간 초과가 나면 이 후보를 미검증 상태로 보존해 종료합니다(`refinement_incomplete=true`). 원문 후보가 없는 경우에는 오류를 숨기지 않으며, 미검증 후보를 자동 초안 근거로 승인하지 않습니다.
