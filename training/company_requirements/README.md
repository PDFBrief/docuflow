# 회사정보 A 요구사항 추출용 Colab 학습 패키지

운영 코드를 변경하지 않는 독립 학습 도구입니다. 현재 `builder.py`의 outline 기본 프롬프트·JSON 형식·인용 생성 규칙을 별도 파일로 고정하고 학습 전용 출력 설명을 보강했습니다. 운영 코드에 이 프롬프트가 자동 적용되는 것은 아닙니다.

## 가장 먼저 실행할 파일

`company_requirements_qlora.ipynb` 하나를 Google Colab에 업로드하면 됩니다.
노트북 안에 실행 보조 파일이 들어 있으므로 GitHub 연결이나 프로젝트 전체 업로드는 필요 없습니다.

1. GPU 런타임을 선택합니다.
2. 노트북 위에서 아래로 실행합니다.
3. 사람이 검토한 `annotations.jsonl`을 업로드합니다.
4. 새 `RUN_NAME`을 정하고 데이터 검사/분할을 수행합니다.
5. 원본 모델 평가 → QLoRA 학습 → 같은 validation 평가를 실행합니다.
6. 검토가 끝난 뒤 최종 test와 GGUF 변환을 명시적으로 켭니다.

**현재 원본 PDF만으로 바로 학습되는 것은 아닙니다.** 실제 교정 정답은 사용자가 준비해야 합니다.
가상 데이터 6건은 파이프라인 작동 점검에만 사용합니다. `SMOKE_TEST=False`가 기본값이며, 소량 예제로 성능 개선을 주장하지 않습니다.

## 파일 구성

| 파일 | 역할 |
|---|---|
| `company_requirements_qlora.ipynb` | Colab 전체 실행 절차. helper 코드를 내장한 단독 노트북 |
| `contract.json` | 현재 운영 outline 프롬프트와 JSON 스키마의 고정 사본 |
| `core.py` | 출처/정답 검증, 양식 그룹별 분할, 프롬프트 생성, 정답만 loss 계산, 평가 지표 |
| `prepare_annotations.py` | DB에서 별도로 내보낸 원문 JSONL을 사람이 교정할 미검토 초안으로 변환 |
| `pipeline.py` | prepare / baseline / train / evaluate / merge 명령 |
| `export_gguf.py` | 고정 llama.cpp commit으로 병합 모델을 GGUF 변환·양자화 |
| `evaluate_ollama.py` | 운영과 같은 `/api/generate`·동적 JSON schema 조건으로 평가 |
| `requirements-colab.txt` | 학습 의존성 기준 버전. PyTorch는 Colab 제공 버전 유지 |
| `config.example.json` | 실험 설정 예제 |
| `demo_annotations.jsonl` | 학습 데이터 형식과 작동 확인용 가상 예제 |
| `sources.example.jsonl` | 원문 내보내기 형식 예제 |
| `refresh_notebook.py` | helper 수정 후 노트북 내장 파일 갱신 |
| `tests/test_data.py` | 운영 계약 일치·누출 차단·정답 mask·노트북 구문 테스트 |

## 정답 데이터 작성

한 줄에 한 입력 묶음이며 다음 구조를 사용합니다.

```json
{
  "id": "notice-001-batch-001",
  "notice_id": "공고ID",
  "split_group": "같은기관_동일양식군_개정본포함",
  "reviewed": true,
  "maximum": 8,
  "input": {
    "announcement_sources": [{"id": "P1"}],
    "quote_options": [{"id": "Q1", "source_id": "P1", "text": "최근 2개년 수출실적증명서를 제출한다."}]
  },
  "answer": {
    "sections": [{
      "category": "eligibility",
      "title": "최근 2개년 수출실적 증빙",
      "query": "최근 2개년 수출실적과 기관발급 증빙",
      "notice_ids": ["P1"],
      "requirement_quote": "Q1"
    }]
  }
}
```

- `category`는 운영 형식 5개 중 선택: `applicant_requirement`, `company_information`, `eligibility`, `writing_instruction`, `program_description`.
- 요구사항이 없는 입력은 `{"sections": []}`. 불필요한 요구를 만들지 않는 음성 사례도 필요합니다.
- 서명·동의·로그인·날짜 안내를 어떤 작업에서도 항상 제외한다고 학습시키지 않습니다. 여기서는 **회사자료를 검색해 A를 구성하는 작업**의 대상 여부를 판단합니다.
- 필수·선택·조건부·연도·금액·부정·예외가 원문 인용과 title/query에서 사라지지 않도록 사람이 확인합니다. 운영 스키마에 없는 새 필드를 정답에 추가하면 오류가 납니다.
- 모호한 원문은 임의 정답으로 만들지 말고 review_notes에 보류 이유를 적고 reviewed=false로 둡니다. 검토 완료 전에는 학습할 수 없습니다.
- 한 인용에 여러 요구가 있으면 같은 Q ID를 인용한 여러 section을 만들 수 있습니다. 8개를 넘으면 해당 입력 묶음과 정답을 함께 다시 나누고 Q ID도 재연결합니다.
- 같은 공고의 모든 페이지와 유사 양식/개정본은 같은 split_group을 사용합니다. 양식 유사성 자동 탐지는 완전하지 않으므로 사람이 그룹을 검토해야 합니다.
- 현재 모델 출력은 정답 후보일 뿐이며 검토 없이 학습시키지 않습니다.
- 자료 선정 단계에서 빠진 단락은 모델 학습으로 복원할 수 없습니다. 정답 기준은 전체 원문을 보고 만들고, 실제 A 생성 흐름도 별도로 평가해야 합니다.

원문 텍스트 내보내기를 마련한 경우(이 패키지는 운영 DB에 접속하지 않습니다):

```bash
python prepare_annotations.py --sources sources.jsonl --output annotations-draft.jsonl
```

이 명령은 **정답을 자동 생성하지 않습니다**. answer=null, reviewed=false인 교정 초안을 만듭니다.
표 머리글/인접 조건을 먼저 원문에 보존하세요. 긴 블록은 자동으로 잘라 의미를 잃게 하지 않고 오류로 중단합니다.

## 실험 재현성과 분할

- 원본 `Qwen/Qwen3-4B-Instruct-2507`의 commit SHA를 모델 다운로드 전에 고정합니다. 현재 운영 Ollama 태그와 정확히 대응하는 원본인지는 서버에서도 확인해야 합니다.
- 공고/양식 그룹을 70/15/15에 가깝게 나누고 분할 목록을 저장합니다. 같은 공고 또는 정확히 같은 입력이 다른 그룹에 들어가면 차단합니다.
- 기본적으로 최소 20개 그룹을 요구합니다. 이는 데이터 부족을 줄이기 위한 시작 가드이지 통계적으로 충분한 양을 보장하는 기준은 아닙니다.
- 실제 tokenizer로 프롬프트+정답 길이와 생성 여유를 검사합니다. 초과 샘플을 자동 삭제/절단하지 않습니다.
- 입력은 같은 채팅 템플릿을 사용하고, 프롬프트와 패딩은 -100으로 masking합니다. 정답과 EOS만 학습합니다.
- 학습/검증에 test를 쓰지 않습니다. test는 모델·설정 선택이 끝난 후 실행합니다.
- 런타임 재시작 시 기존 RUN_NAME과 데이터/설정을 유지하면 체크포인트를 찾아 재개합니다. SHA/길이/학습률 변경은 새 실험으로 수행합니다.
- 동작 시험용 synthetic_demo 데이터는 본 학습/평가로 사용할 수 없도록 차단합니다.

## 실행 명령(Colab/Linux)

```bash
python pipeline.py prepare --config config.json
python pipeline.py baseline --config config.json
python pipeline.py train --config config.json
# 중단 후:
python pipeline.py train --config config.json --resume
python pipeline.py evaluate --config config.json
# 최종 모델 선정 후:
python pipeline.py baseline --config config.json --split test
python pipeline.py evaluate --config config.json --split test
python pipeline.py merge --config config.json
python export_gguf.py --config config.json --llama-revision <40자리commitSHA>
```

## 결과와 해석

실험 폴더에 `prepared/manifest.json`, `config.lock.json`, `versions.json`, `evaluation/`, `checkpoints/`, `adapter/`가 저장됩니다.
옵션 실행 후 `merged/`와 `ollama/`가 추가됩니다.

- schema_valid_rate: JSON·분류·인용 ID·출처 ID 검증 통과율
- quote_category_precision/recall/F1: 회사정보 관련 분류+인용 ID의 다중집합 일치. **의미 정확도 지표가 아닙니다.**
- 형식 오류/잘린 응답도 평가에서 제외하지 않고 실패로 기록합니다.
- `review.csv`: 요구 분해, 필수·조건·부정 보존, 제목/검색어가 실제로 유용한지 사람이 검토합니다.
- 같은 인용에서 다른 의미를 만들거나 조건을 누락해도 자동 점수는 높게 나올 수 있습니다. 수동 검토를 생략하면 안 됩니다.
- Transformers 비교는 JSON 강제 디코딩 없이 수행합니다. Ollama 비교는 운영과 같은 JSON schema 강제 조건이므로 서로 다른 평가로 기록합니다.
- 기존 Ollama baseline과 원본 revision/양자화가 다르면 학습 효과 외의 차이가 섞입니다. 엄밀 비교는 동일 SHA에서 baseline GGUF도 만들어 평가합니다.

## 배포 경계

학습 후 GPU가 없어도 CPU RAM이 충분한 환경에서 원본 FP16 병합·GGUF 변환을 수행할 수 있습니다.
4B FP16 가중치 자체가 약 8GB이고 병합·직렬화에 추가 RAM이 필요합니다. 디스크도 여러 중간파일을 보관할 공간이 필요합니다.

Vultr/Ollama 모델명은 `company-requirements-v1`처럼 별도로 등록합니다.
**현재 COMPANY_INFORMATION_MODEL을 학습 모델로 바로 바꾸지 마세요.** 이 설정은 요구사항 추출뿐 아니라 다른 판정 단계에도 사용됩니다.
요구사항 추출 단계 전용 모델 설정과 캐시/스냅샷 버전 분리는 이후 별도 운영 코드 작업입니다. 이 패키지는 환경변수/DB/기존 모델을 변경하지 않습니다.

실제 Colab GPU 학습·Ollama 변환·Vultr 검증은 사용 환경에서 수행해야 합니다. 로컬 데이터/구문 테스트가 학습 성공이나 품질 개선을 증명하지는 않습니다.

## 공식 참고자료

- https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507
- https://huggingface.co/docs/peft/developer_guides/quantization
- https://huggingface.co/docs/transformers/main_classes/trainer
- https://github.com/ggml-org/llama.cpp
- https://docs.ollama.com/import

## v2 학습 계약 및 v3 데이터 사용
- 모델 입력에 동적 output_schema와 허용 출처/Q ID를 함께 제공합니다. 최상위 sections만, 항목은 객체 배열로 명시합니다.
- 접수·파일 편집 안내와 기업정보 요구를 구분하고, 단순 문의처·운영기관 내부업무는 제외합니다.
- 장비 작성요구 예시를 applicant_requirement로 정정했습니다. 내장 가상 예제는 6개이며 성능 주장용이 아닙니다.
- 학습 전후에는 동일한 추가학습 전용 프롬프트를 사용합니다. Ollama 평가도 동일 프롬프트+강제 schema 조건을 사용합니다. 운영과 요청 형식은 같지만 프롬프트까지 기존 운영과 동일하다는 뜻은 아닙니다.
- 평가에 error_kind/error_counts를 저장하며 JSON 구문·schema·분류 enum·출처·출력 한도를 구분합니다. 분류가 허용 enum 안이지만 정답과 다른 경우는 citation mismatch로 표시됩니다. 이 지표는 의미 판정이 아닙니다.
- 출력 계약이 변경되어 이전 실험은 재개할 수 없습니다. 새 RUN_NAME으로 prepare부터 다시 실행하세요.
- 노트북은 매번 실제 annotations.jsonl을 선택하고 데이터 해시·전체 수·분할 수·예제 모드를 표시합니다.
- 프로젝트 밖 notice-requirements-v3/annotations.jsonl은 332개 AI 텍스트 검토본입니다. 사람 검토본은 아닙니다.
- 이 데이터로 실험하려면 SMOKE_TEST=False, ALLOW_AI_REVIEWED=True를 직접 선택하세요. 기본 False에서는 사람 검토만 허용합니다.
- reviewed=true를 일괄 지정하지 않습니다. allow_ai_reviewed=True는 ai_review_status/ai_review_version/ai_review_notes가 모두 있는 행만 허용합니다.
- held_for_context.jsonl의 39개는 학습에서 제외합니다. 원본 첨부 시각 대조·tokenizer 검사는 별도로 필요합니다.
- CUDA 13.0 호환 bitsandbytes 0.49.0 및 실제 NF4 순전파/역전파 사전검사를 포함합니다.

## 중단된 최종 평가 재개
- 같은 계정 Drive에 저장된 실험을 사용합니다. 재학습·데이터 재분할·이전 결과 삭제는 하지 않습니다.
- 노트북의 파일 준비/설치/GPU·Drive 연결 후 `런타임 중단 후 기존 시험 평가 복원` 셀을 실행합니다.
- RESUME_EXISTING_EVALUATION=True, RESUME_RUN_NAME=실제 기존 폴더명(예: requirements-v3-run-1).
- 9단계를 RUN_FINAL_TEST=True로 실행합니다. baseline/evaluate 모두 --resume을 사용하므로 완료된 원본 평가는 그대로 유지하고 나머지만 평가합니다.
- CLI: python pipeline.py evaluate --config config.json --split test --resume
- 재개 시 저장 표본의 ID·순서·정답·원시 출력·점수를 검사합니다. 기존 predictions는 별도 백업하며 새 결과는 임시파일 작성 후 교체합니다.
- 이후 평가부터 모델·설정·데이터·계약·어댑터 해시를 evaluation-state.json에 기록합니다.
- 이전 평가의 어댑터 해시는 소급 확인할 수 없으므로 legacy_results_adopted를 결과에 명시합니다. 같은 실험 폴더의 변경되지 않은 어댑터를 사용하세요.
- 원본 프롬프트·데이터·모델을 바꾸면 같은 평가로 이어 붙이지 않습니다.
- CPU 평가는 추가하지 않았습니다. GPU 런타임을 사용하세요.
