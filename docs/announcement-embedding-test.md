# 공고 임베딩 단독 실험

서비스 API·수집기·스케줄러에서 호출하지 않는 독립 스크립트입니다.
첨부파일을 읽지 않고 announcements의 제목·분류·지원 대상·설명만 사용합니다.

backend 폴더에서 실행합니다. DB 연결은 기존 .env를 사용하며,
announcement_embeddings 마이그레이션이 적용되어 있어야 합니다.

```powershell
# 선택 의존성 설치: 기존 서비스 requirements.txt에는 추가하지 않음
.\.venv\Scripts\python.exe -m pip install -r requirements-embedding-test.txt

# 실제 Qwen3-Embedding-0.6B CPU 임베딩 → DB 입력 → 재조회 검증 → 롤백
.\.venv\Scripts\python.exe scripts/test_announcement_embeddings.py --limit 5

# 실제 벡터를 DB 관리 도구에서도 확인하려면 명시적으로 저장
.\.venv\Scripts\python.exe scripts/test_announcement_embeddings.py --limit 5 --commit

# 모델 다운로드 없이 DB 입력 경로만 검증 (가짜 벡터, 항상 롤백)
.\.venv\Scripts\python.exe scripts/test_announcement_embeddings.py --mock
```

첫 실제 실행은 모델을 다운로드합니다. --revision에 커밋을 지정할 수 있습니다.
모델 준비와 임베딩 시간을 따로 출력합니다. CPU 메모리에 모델을 올리며 GPU·Vultr API는 사용하지 않습니다.

실행마다 embedding-test-로 시작하는 별도 model_id를 등록하므로 기존 벡터를 덮어쓰지 않습니다.
모델 revision은 실제 Hugging Face 커밋에 테스트 실행 식별자를 붙여 기록합니다.
기본 실행의 INSERT 결과는 같은 트랜잭션 안에서만 확인할 수 있고 종료 시 롤백합니다.
--commit은 embedding_models와 announcement_embeddings의 테스트 행을 모두 유지합니다.

저장 후 출력된 model_id를 대입해 조회할 수 있습니다.

```sql
SELECT announcement_id, model_id, dimensions, content, content_hash,
       vector_dims(embedding) AS stored_dimensions, created_at
FROM announcement_embeddings
WHERE model_id = '출력된 model_id';
```

이 실험은 저장 검증용이며 검색 API나 검색 순위 평가는 포함하지 않습니다.
