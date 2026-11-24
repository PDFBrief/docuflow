# 공고별 자동 문서 분류

기본 OFF. 상세페이지에서 ON으로 설정하면 해당 사용자·공고 준비 공간의 기존/신규 업로드를
별도 단일 워커가 분류한다. 카테고리 이름·설명·목록 순서(대표 태그 우선순위)를 공고별로 저장한다.
한 파일은 복수 태그를 가질 수 있고, 상세 내역에서 단락별 태그·근거·쪽을 확인하고 수정할 수 있다.

원문·임베딩·문서 A·초안 검색에는 분류를 적용하지 않는다. 분류 실패는 기존 문서 처리를 실패시키지 않는다.
OFF는 다음 LLM 요청을 막으며, 이미 실행 중인 호출은 끝날 수 있으나 OFF 확인 후 결과를 게시하지 않는다.
ON 복귀/서버 재시작은 완료한 입력 묶음을 재사용한다. 실패는 자동 반복하지 않고 화면에서 재시도한다.
카테고리 또는 모델 변경은 새 분류 서명으로 재처리하며, 문서 내용 변경은 새 버전에 대해 처리한다.
텍스트 추출 뒤 단락이 준비되면 처리한다. 단락이 없는 문서는 분석 대기로 남는다.

## 배포

```bash
sudo docker compose build backend migrate web
sudo docker compose run --rm migrate
sudo docker compose up -d backend web
```

서비스 이름은 해당 배포의 Compose 구성에 맞춘다. 마이그레이션 0014 적용 후 backend를 시작한다.
분류 워커는 backend 수명 주기에서 실행되며 PostgreSQL advisory lock으로 중복 실행을 막는다.

선택 환경변수:

```ini
# 미설정이면 LLM_MODEL_NAME 사용. 학습된 요구사항 추출 모델과는 무관.
DOCUMENT_CLASSIFICATION_MODEL=qwen3:1.7b
DOCUMENT_CLASSIFICATION_TIMEOUT=90
```

실행 상태/결과는 document_classification_runs, 공고별 설정은 preparations.classification_settings에 저장한다.
원문은 로그에 기록하지 않는다. ON일 때 LLM을 사용하므로 GPU 자원은 다른 기능과 공유한다.
