# 회사정보 준비: UI → 작업 → DB → 초안 검색

## 사용자 흐름

공고 준비 화면의 업로드 목록 아래 **회사정보 준비** 버튼을 누릅니다. 사용자/공고에 연결된 현재 파일들의 전체·페이지·단락 임베딩이 끝났는지 확인한 뒤 스냅샷을 확정하고 큐에 넣습니다. 버튼 HTTP 요청은 LLM 처리 완료를 기다리지 않습니다.

작업은 API가 감독하는 별도 프로세스에서 실행합니다. 화면을 닫아도 계속 진행하고 서버 재시작으로 중단된 running 작업은 임대 만료 후 재시도합니다(최대 3회). 중복 클릭은 같은 활성 작업을 반환합니다. 완료 뒤 다시 준비하면 새 버전을 만들고 이전 버전은 삭제하지 않습니다.

현재 생성 방식은 **공고 요구사항 추출·질문 확인 → 회사자료 추가 검색·재정렬 → 요구사항별 근거 검사 → 부족하면 나머지 업로드 원문 재확인 → 최종 A·출처·벡터 저장**입니다. 제한 검증/후보 선저장 방식에서 전체 요구사항 검증 방식으로 복원했습니다. 회사 원문은 재작성하지 않으며, 최근 프롬프트 수정과 진행률 표시는 유지합니다.


## 새 테이블

- `company_information_documents`: 사용자·준비공간·공고·버전, 작업 상태, 입력 스냅샷/해시, 요구사항·부족 정보·진단, 단위 수, 임대/재시도 이력
- `company_information_units`: A 원문 내용·문맥·실제 임베딩 입력/해시·모델·차원·pgvector, 원본 출처와 요구사항 연결. 각 행이 한 검색 단위

기존 chunks/chunk_blocks 및 원본 문서·임베딩 테이블은 변경하지 않습니다. 마이그레이션은 `0010_company_information`입니다. JSON 파일만 생성하는 테스트와 달리, 실제 작업은 결과와 벡터를 이 두 테이블에 원자적으로 저장합니다.

검증한 요구사항을 모두 판정한 뒤 최종 원문·벡터를 DB에 저장합니다. 각 요구사항에서 충분한 근거를 찾으면 그 항목의 추가 탐색을 끝내며, 충분하지 않으면 나머지 업로드 원문까지 검사합니다. 모든 단락을 무조건 검사한다는 뜻은 아닙니다.

`ready`는 원문·벡터 무결성 검사와 요구사항 판정이 완료된 상태입니다. 일부 정보만 있거나 자료 전체에 없다고 판정하려면 해당 항목의 전체 자료 재확인이 끝나야 합니다. 미완료가 있으면 완료로 게시하지 않습니다. 최종 저장된 출처 단위의 `requirement_links[].verification_status`는 `verified`이며 이는 모델 검수 결과이지 외부 사실 인증이 아닙니다. 기존 후보 선저장 방식으로 만든 A는 새 스냅샷 정책과 구분합니다.


업로드/수정/삭제 또는 공고 원본이 바뀌면 입력 스냅샷과 달라집니다. 생성 중 바뀐 작업은 `superseded`, 기존 A는 상태 조회에서 `stale=true`이며 최신 초안 검색은 409로 막습니다. 바뀐 자료를 섞어 저장하지 않습니다.

## 팀원 연동 API

모든 API는 기존 로그인 쿠키와 사용자 권한을 사용하고 응답은 no-store입니다. 다른 사용자의 A는 조회·생성·검색할 수 없습니다.

### 생성

`POST /api/preparations/{announcement_id}/company-information`

본문 없이 호출합니다. 202와 작업 상태를 반환합니다. 파일 처리 미완료는 409이며 해당 파일명을 안내합니다.

### 상태

`GET /api/preparations/{announcement_id}/company-information`

주요 필드: `id`, `version`, `status`, `unitCount`, `readyForDraft`, `availableDocumentId`, `stale`, `missingInformation`, `error`, `stage`.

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

## 전체 검증 복원: company-source-a-full-v5

- 후보 밖의 원문 재검사를 포함한 전체 요구사항 판정 흐름을 복원합니다. 처음 검색한 후보만 검사하고 종료하던 `selected_only` 검증은 실제 준비 기능에서 사용하지 않습니다.
- `COMPANY_INFORMATION_VALIDATION_CALLS`(12), `COMPANY_INFORMATION_VALIDATION_SECONDS`(180)는 **한 처리 구간**의 호출·시간 예산입니다. 작업 전체의 최종 상한이 아닙니다.
- 한 구간에 끝내지 못하면 저장된 응답과 판정을 재사용하며 같은 작업을 자동 재개합니다. 전체 재개 횟수에는 상한이 없고, 캐시 결과 수가 세 구간 연속 증가하지 않을 때 중단합니다. 이전처럼 긴 실행이 가능하므로 운영 서버에서 결과·호출 수·완료 여부를 관찰해 비교해야 합니다. 전체 검증을 했다고 의미 판정 정확도가 보장되는 것은 아닙니다.
- 원문 후보만 저장하고 완료하는 경로는 복원된 흐름에서 사용하지 않습니다. 최종 A는 검증 종료 후 저장합니다. 분석·모델 지연 시에는 저장된 캐시를 이용해 재시도합니다.
- DB 스키마 변경·마이그레이션은 없습니다. 레시피 `company-source-a-full-v5`로 구분하므로 기존 A를 새 방식으로 재생성해야 합니다. 기존 저장 데이터는 삭제하지 않습니다.
- 실제 API→워커→재개→원문/벡터 저장, 초기 후보 밖의 근거 검색, 미완료 상태의 초안 검색 차단, 정확한 출처 인용 등을 자동 검사합니다. 실제 Vultr 데이터의 의미 품질과 완료 시간은 배포 후 별도로 확인해야 합니다.

회사정보 전용 생성·판정 모델은 선택 설정 `COMPANY_INFORMATION_MODEL`로 지정할 수 있습니다. 미설정 시 기존 `LLM_MODEL_NAME`을 유지합니다. 서버 Ollama에 설치된 모델명을 사용해야 하며 자동 다운로드나 기본 모델 변경은 하지 않습니다. 모델명 변경도 A 스냅샷 및 검증 캐시를 구분합니다. 작은 모델의 의미 오판은 입력 분할이나 정확 인용만으로 해결되지 않으므로 실제 회사정보 결과를 따로 평가해야 합니다.

검색 범위 정책 v3: `applicant_requirement`와 사전 판정 `applicant_response`를 추가합니다. 사업 설명은 가장 가까운 공고 구절을 문맥으로 연결해 검색어 확장에 사용하며, 회사 원문이나 요구사항 충족 근거로 저장하지 않습니다. 기존 회사정보/자격 분류도 호환합니다. 이전의 좁은 분류 결과를 재사용하지 않도록 판정·검색 캐시 정책 및 A 스냅샷 레시피를 갱신했습니다.
