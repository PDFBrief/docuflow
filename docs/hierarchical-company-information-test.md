# 초안 작성용 A — 개요 기반 원문 재검색 테스트

현재 기본 `outline`은 **공고 요구사항·개요 생성 → 항목별 검색문 임베딩 → 추가 검색·관련성 선별 → 원문 단락 구성** 방식입니다. 회사정보 본문을 새로 요약·작성하지 않으며 크리틱 수정 루프를 호출하지 않습니다. 개요는 검색 방향과 메타데이터일 뿐 회사 사실이나 A 임베딩 입력에 합치지 않습니다.

## 전체 실행 전에 짧게 검증하기

저장된 자료에서 요구사항 유효성·근거 충족·누락 재확인만 검사하는 경로를 추가했습니다. DB·새 임베딩 호출 없이 최대 2개 요구사항을 확인합니다.

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_document_page_similarity.py --audit-snapshot backend/storage/document-page-similarity/2e4a8fcede97 --audit-limit 2 --validation-max-calls 4 --validation-seconds 90 --output backend/storage/document-page-similarity/coverage-audit
```

- 숫자·페이지 목록만 있는 공고 근거는 모델 호출 없이 무효 처리합니다.
- 요구사항 검증 모델은 회사자료에 어떤 답이 필요한지 판정하고, 원문의 구절 ID를 선택합니다. 모델이 원문을 재작성해 요구사항으로 만들지 않습니다.
- 근거 검사는 요구사항의 각 확인 항목에 실제 답이 있는지 평가하고 정확한 회사 원문 인용을 요구합니다. 제목이 관련 있다는 이유만으로 충족시키지 않습니다.
- 초기 후보를 먼저 확인하고, 부족하면 남은 회사 원문을 중복 제거 후 재확인합니다. 전부 검사한 경우에만 `not_found_in_uploaded_sources`를 허용합니다.
- 일부 확인은 `partial`, 호출·시간 예산 초과나 오류·긴 원문 누락은 `validation_incomplete`입니다. 단순 미검색을 자료 부재로 확정하지 않습니다.
- 결과는 `coverage_audit.json`입니다. 일부 요구사항을 검사한 보고서이므로 전체 A를 승인하지 않습니다.

`--validation-max-calls`는 기본 6회, `--validation-seconds`는 기본 90초입니다. 짧은 검사는 개요를 다시 생성하거나 A를 다시 임베딩하지 않습니다. 실제 모델의 의미 판단 정확도는 별도 확인 대상입니다. 기존 실패 사례의 숫자 목록 두 항목을 모델 호출 0회로 차단한 결과는 `2e4a8fcede97-coverage-audit`에 남겼습니다. 이는 해당 오류를 재현한 검사이며 다른 공고의 품질 평가가 아닙니다.

## 전체 실행의 충족·누락 판정

전체 `outline` 실행에도 동일한 검사를 연결했습니다. `requirement_coverage.json`에 항목별 실제 인용·확인된 부분·미확인 부분·확인 범위를 저장합니다. A에는 이 검사에서 supported/partial로 확인된 출처 원문만 넣습니다.

요구사항 검증 실패·미완료가 있으면 `ready_for_search=false`로 표시합니다. 확인된 정보가 있지만 다른 정보가 부족하면 `partial_information`이며 `ready_for_draft=false`입니다. 요구사항 추출에서 누락·오류·항목 제한이 있으면 전체 초안 작성 준비가 끝났다고 표시하지 않습니다. ready_for_draft 역시 모델 판정 범위의 상태로 외부 사실 정확도를 보증하지 않습니다.

전체 재실행에는 기존 공고 분석 호출이 여전히 포함되므로, 먼저 위의 짧은 검사로 유효성을 확인해야 합니다.

## 실행

프로젝트 루트 PowerShell:

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_document_page_similarity.py --remote-docuflow --validation-mode --pipeline outline --owner-id 64f33fb7-c21c-4c44-9610-f30e45bede2d --preview-md
```

`--preview-md`는 선택 사항입니다. 기본 A 데이터는 `company_information.json`입니다. `--critic-rounds`는 과거 명령 호환용으로만 남아 있으며 현재 흐름에는 영향을 주지 않습니다. 운영 DB는 읽기 전용이며 A를 INSERT하거나 테이블을 변경하지 않습니다.

## A의 저장 단위

- `body`: 저장된 원문 단락과 정확히 같은 텍스트. 문장·표·목록·조건·부정·가상자료·목표를 새로 해석하지 않습니다.
- `context`: 저장된 제목·머리글·연도·단위 등을 포함한 원문 문맥
- `topic`, `related_topics`, `requirement_links`: 개요 항목과 공고 인용·관련성 판단의 연결 정보. 하나의 원문이 여러 항목과 연결돼도 검색 단위는 하나입니다.
- `owner_id`, `announcement_ids`, `source_ids`: 사용자·공고 범위와 원본 출처 연결
- `embedding_text`, `input_hash`, `embedding_model`, `dimensions`, `embedding`: 검색 입력과 벡터
- `embedding_reused`: 입력이 저장된 원문 임베딩 입력과 같으면 기존 벡터를 재사용합니다. 원문이 기존 문맥에 빠져 있어 입력을 보완해야 할 때만 해당 단위에 새 임베딩을 요청합니다.
- `status=source_relevance_selected`: 검색·관련성 선별된 원문이라는 뜻입니다. 회사 사실·실적·지원 자격을 검증했다는 뜻은 아닙니다.

같은 사용자·원본 버전·단락을 여러 항목에서 찾으면 본문과 벡터를 중복 저장하지 않고 항목 연결만 합칩니다. 다른 회사·문서의 서로 다른 단락을 문장으로 합치지 않습니다. 주체가 원문에 불명확하면 그대로 불명확한 자료이며, 회사명이 새로 확정되는 것은 아닙니다.

## 검색 흐름과 한계

1. 기존 전체 → 페이지 → 단락 검색은 최초 근거와 비교 결과 확인용으로 유지합니다.
2. 공고 첨부 전체 원문에서 요구사항을 추출합니다. 특정 양식 항목명이나 예시 회사명은 고정하지 않습니다. 정확한 공고 인용이 없으면 제외합니다.
3. 항목별 두 검색 표현으로 선택한 사용자의 업로드 전체 단락을 검색합니다. 검색문과 같은 모델명·차원의 벡터만 비교합니다.
4. 코사인 후보를 요구사항에 직접 답하는지 재검토하고 상위 `--top-k`(기본 3)개의 직접/부분 관련 원문을 선택합니다. 모델이 무관하다고 판단하거나 관련성 검토에 실패하면 자동 선별하지 않습니다.
5. 선택한 원문의 본문·문맥·출처·벡터로 A 데이터를 구성합니다. **본문 생성, 문장별 검수, 수정·재검수 호출은 없습니다.**

코사인을 인위적으로 높이지 않습니다. 원래 점수·RRF·모델 관련성 판단을 구분해 기록합니다. 기존 요구사항 추출이나 관련성 판단의 오류는 남을 수 있습니다. 원문을 보존하는 것은 재작성에 의한 의미 왜곡을 피하는 방법이며, 검색 적합성과 원본 내용의 참 여부를 보증하지 않습니다.

## 결과

- `company_information.json`: A 저장 대상 데이터. `schema_version=source-company-information-v1`, `mode=outline_guided_original_sources`
- `evidence.json`: 선택한 원문 및 위치. A 단위의 `source_ids`로 연결
- `review_needed.json`: 요구사항 추출·근거 부족·원문/벡터 검증 실패
- `company_information.md`: `--preview-md`일 때 원문 단락과 출처를 읽는 미리보기
- `retrieval_review.md`: `--preview-md`일 때 항목별 원문·후보 확인 자료
- `outline.json`, `notice_corpus.json`: 공고 요구사항과 원문 스냅샷
- `expanded_retrieval.json`: 검색문별 코사인·후보·재정렬·새로 검색된 단락
- `paragraph_corpus.json`: 추가 검색에 사용한 전체 회사 단락·벡터 스냅샷
- `query_embeddings.json`: 검색문 벡터
- `requirement_coverage.json`: 요구사항별 충족·부분 확인·미확인·검증 미완료와 실제 검사 범위
- `quality_report.json`: 항목별 근거 충족, 중복 제거 전 수, 추가 근거, 벡터 재사용 통계
- `pipeline_metrics.json`: 단계별 함수 호출 수와 실제 경과 시간. 캐시 반환도 호출에 포함되므로 외부 LLM 요청 수와 같지는 않습니다.
- `chain_status.json`: 실행 상태

`ready_for_search`는 유효한 원문·벡터 및 요구사항 검사 상태를 반영합니다. `ready_for_draft`는 요구사항 전체 충족 여부를 별도로 나타냅니다. 자동 신청서 작성의 정확도 인증이 아닙니다. 검색 단위가 없거나 실행이 실패하면 `not_ready`가 됩니다.

## 기존 검색 결과로 재개

원격 DB·새 임베딩 호출 없이도 스냅샷을 재사용할 수 있습니다. 필요한 검색문 벡터를 생성할 때에는 Ollama 연결이 필요합니다. 다른 출력 폴더를 지정해도, 모델·프롬프트·스키마·입력이 정확히 같은 개요/관련성 캐시는 원래 실행 폴더에서 읽을 수 있습니다.

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_document_page_similarity.py --resume-retrieval backend/storage/document-page-similarity/9db9c6009e18/retrieval.json --pipeline outline --output backend/storage/document-page-similarity/새결과폴더 --preview-md
```

모델 가중치를 같은 태그로 교체했다면 기존 캐시를 재사용하지 말고 새 실행으로 비교하세요. 예전 실행에 notice_corpus.json이 없으면 선택된 공고 단락만 사용했다는 제한을 기록합니다.

자동 선택은 최초 개발 공고 126791, 125562와 동일 첨부 해시를 제외하고, 같은 사용자·공고에 비교 가능한 파일이 2개 이상인 후보 중 파일 수가 많은 대상을 선택합니다. `--exclude-announcement-id`로 추가 제외합니다. 이미 분석한 공고 재실행은 회귀 검사이며 독립 품질 평가가 아닙니다.

## 이번 원문 구성 회귀 확인

`9db9c6009e18-original-sources`에 기존 실행의 개요·관련성 캐시와 저장된 검색문 벡터만으로 원문 A를 실제 구성했습니다. 새 LLM/임베딩 요청을 금지한 상태에서 **원문 8단위, 기존 벡터 8개 재사용**을 확인했습니다. 새로운 공고의 품질 검증은 아니며 기존 요구사항 선별 결과의 한계도 유지됩니다. `replay_note.json`에 재현 범위를 기록했습니다.

## 검사

```powershell
.\backend\.venv\Scripts\python.exe -m unittest discover -s backend/tests -p "test_*company*.py" -v
```

`test_company_source_payload.py`는 원문·표·부정·목표 보존, 개요 제목의 임베딩 입력 제외, 다중 항목 중복 제거, 기존 벡터 재사용, 잘못된 사용자·벡터 차단을 검사합니다. 기존 작성·크리틱 모듈의 단위 검사는 남아 있지만 현재 outline 실행 경로에서 해당 모듈을 호출하지 않습니다. SQL 검사는 `RUN_HIERARCHY_DB_TESTS=1`일 때 로컬 PostgreSQL 임시 테이블을 사용하고 롤백합니다.


## 이번 짧은 실제 모델 검사 범위

기존 실패 데이터에서 수동으로 고른 공고 요구사항 1개와 회사 원문 2개(제목/본문)를 사용해 로컬 LLM을 검사했습니다. 초기 검사에서는 요구와 답의 혼동·구절 복사 오류로 미완료/거부가 발생했습니다. 요구 구절은 ID로 선택하고 코드가 원문을 연결하도록 보완한 뒤, `coverage-model-probe-v3/probe.json`에서 모델 호출 2회·약 28.3초에 회사 기본현황 본문을 근거로 연결했습니다.

이는 개발 데이터의 진단 검사이며 자동 요구사항 추출 전체를 통과시킨 것이 아닙니다. 다른 공고에 대한 독립 품질 평가 또는 전체 A 승인으로 해석하면 안 됩니다. 이 파일의 ready_for_draft는 수동으로 지정한 단일 질문의 검사 범위입니다. 일반 snapshot audit는 entire_A_approved=false를 명시합니다.
