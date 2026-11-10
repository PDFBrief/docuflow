# 회사정보 준비: UI → 작업 → DB → 초안 검색

## 사용자 흐름

공고 준비 화면의 업로드 목록 아래 **회사정보 준비** 버튼을 누릅니다. 사용자/공고에 연결된 현재 파일들의 전체·페이지·단락 임베딩이 끝났는지 확인한 뒤 스냅샷을 확정하고 큐에 넣습니다. 버튼 HTTP 요청은 LLM 처리 완료를 기다리지 않습니다.

작업은 API가 감독하는 별도 프로세스에서 실행합니다. 화면을 닫아도 계속 진행하고 서버 재시작으로 중단된 running 작업은 임대 만료 후 재시도합니다(최대 3회). 중복 클릭은 같은 활성 작업을 반환합니다. 완료 뒤 다시 준비하면 새 버전을 만들고 이전 버전은 삭제하지 않습니다.

현재 생성 방식은 **공고 요구사항/개요 → 회사 원문 재검색 → 근거 충족/누락 확인 → 원문 단락과 출처·벡터 저장**입니다. 회사 원문을 LLM으로 재작성하거나 생성 문장의 수정 루프를 실행하지 않습니다. 공고가 신청 기업에게 설명·입증·작성하도록 요구하는 항목 전체를 검색 대상으로 삼습니다. 현황·자격 외에 계획·필요성·전략·예산·기대효과 등도 포함하며 고정 목록으로 제한하지 않습니다. 단순 편집·접수 안내는 제외하고 사업 설명은 원문 근거가 있는 검색 문맥으로 활용합니다. 사업 설명만으로 기업 사실이나 새로운 작성 의무를 만들지는 않습니다. 이 질문 판정을 이후 근거 검사에서도 재사용합니다. 각 질문을 구체적으로 분리하고, 정확한 인용 확인 뒤 별도 LLM 호출에서 질문에 답하는지·전체 요구를 충족하는지·조건과 주체가 보존되는지를 확인합니다. 동일 모델의 역할 분리 검수이며 독립적인 사실 인증은 아닙니다. 같은 입력의 벡터는 재사용합니다. 테스트 스크립트와 API 작업은 `app/services/company_information/`의 공통 구현을 사용합니다.

## 새 테이블

- `company_information_documents`: 사용자·준비공간·공고·버전, 작업 상태, 입력 스냅샷/해시, 요구사항·부족 정보·진단, 단위 수, 임대/재시도 이력
- `company_information_units`: A 원문 내용·문맥·실제 임베딩 입력/해시·모델·차원·pgvector, 원본 출처와 요구사항 연결. 각 행이 한 검색 단위

기존 chunks/chunk_blocks 및 원본 문서·임베딩 테이블은 변경하지 않습니다. 마이그레이션은 `0010_company_information`입니다. JSON 파일만 생성하는 테스트와 달리, 실제 작업은 결과와 벡터를 이 두 테이블에 원자적으로 저장합니다.

`ready`는 유효한 원문/벡터가 저장됐고, 요구사항이 확인됐거나 부족한 정보에 대한 원문 재확인이 완료된 상태입니다. 알려진 부족 정보는 `missing_information`에 남습니다. 작성 안내로 재판정된 항목은 `not_applicable`로 제외하며 부족 정보로 표시하지 않습니다. 요구사항 추출이나 근거 검증이 미완료/실패하면 `needs_review`이며 자동 초안 검색에 노출하지 않습니다. 이는 외부 사실·지원 자격의 인증이 아닙니다.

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

## 요구사항·근거 검증 v3

- 공고 요구사항과 회사 근거의 인용은 LLM이 문구를 복사하지 않고 코드가 분리한 원문 구절 ID를 선택합니다. ID와 원본 문서가 일치하는지 확인한 뒤 원문을 직접 연결합니다. 따옴표·기호 변형으로 인한 허위 인용과 다른 출처의 구절 선택을 차단합니다.
- 전체 system/payload/schema와 출력 여유를 포함하여 입력 크기를 계산합니다. 긴 공고·회사 원문은 연속 구간으로 나누고 원본 ID·문자 범위·시작 문맥을 전달합니다. A에는 원본 단락과 벡터를 보존합니다. 쪼갠 일부만 확인한 상태로 전체 자료에 정보가 없다고 판정하지 않습니다.
- `COMPANY_INFORMATION_MAX_SECTIONS`는 한 추출 응답의 최대 항목 수입니다. 전체 문서에서 추출한 질문을 이 수로 잘라 버리지 않습니다. 모델의 추출 누락 자체가 사라진다는 의미는 아닙니다.
- `COMPANY_INFORMATION_VALIDATION_CALLS`와 `...VALIDATION_SECONDS`는 전체 작업의 최종 제한이 아니라 한 처리 구간의 제한입니다. 응답별 체크포인트를 저장한 뒤 같은 작업을 queued로 돌려 자동으로 이어갑니다. 다음 작업에서는 저장된 요구사항 판정·자료 묶음 판정·별도 근거 판정을 재사용합니다. 질문 검색 벡터도 재사용합니다. 정상적인 구간 전환은 임대 유실 재시도 횟수를 소모하지 않습니다.
- 체크포인트는 기존 영속 storage 볼륨의 `company-information/{owner}/{preparation}/{job}/validation-checkpoints/`에 저장합니다. 정책 버전·사용자·공고와 회사 원문 스냅샷·모델명·컨텍스트로 구분합니다. 단일 파일은 임시 파일에서 교체하여 저장합니다. 운영 중 storage 볼륨을 삭제하면 이어서 처리할 근거도 사라집니다.
- 저장된 결과 수가 세 구간 연속 증가하지 않을 때만 자동 재시도를 멈추고 `needs_review`로 둡니다. 원문에 없는 인용·입력 설정 오류 등도 부족 정보로 바꾸지 않습니다. 실제 미완료 항목과 원인이 `error`에 표시됩니다.
- 상태 API `progress`는 단계별 진행률입니다. 자동 재개 구간에서는 `남은 근거 자동 검증 중`으로 표시하며 작업 완료 전에는 100%가 아닙니다.
- 생성 레시피가 v3로 바뀌므로 이전 레시피 A는 stale로 취급합니다. 배포 후 회사정보 준비를 다시 눌러 새 결과를 만들어야 합니다. 기존 needs_review 행이 배포만으로 자동 재실행되지는 않습니다. DB 컬럼 변경이나 추가 마이그레이션은 없습니다.

검증: 다른 언어·본문·표·반복 구간·긴 원문·근거 없는 제목·일부 답·관련 없는 정확한 인용·시간 초과·한 호출씩 재개하는 테스트 및 실제 DB 큐→여러 처리 구간→원문/벡터 저장을 검사합니다. 테스트 더블 검증과 실제 LLM 의미 품질 검증은 구분해야 합니다.

회사정보 전용 생성·판정 모델은 선택 설정 `COMPANY_INFORMATION_MODEL`로 지정할 수 있습니다. 미설정 시 기존 `LLM_MODEL_NAME`을 유지합니다. 서버 Ollama에 설치된 모델명을 사용해야 하며 자동 다운로드나 기본 모델 변경은 하지 않습니다. 모델명 변경도 A 스냅샷 및 검증 캐시를 구분합니다. 작은 모델의 의미 오판은 입력 분할이나 정확 인용만으로 해결되지 않으므로 실제 회사정보 결과를 따로 평가해야 합니다.

검색 범위 정책 v3: `applicant_requirement`와 사전 판정 `applicant_response`를 추가합니다. 사업 설명은 가장 가까운 공고 구절을 문맥으로 연결해 검색어 확장에 사용하며, 회사 원문이나 요구사항 충족 근거로 저장하지 않습니다. 기존 회사정보/자격 분류도 호환합니다. 이전의 좁은 분류 결과를 재사용하지 않도록 판정·검색 캐시 정책 및 A 스냅샷 레시피를 갱신했습니다.
