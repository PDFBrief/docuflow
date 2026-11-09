# 단락 원문 임베딩

`paragraph-embedding` 브랜치에서 전체·페이지 임베딩 다음에 세 번째 단락 임베딩 단계를 실행합니다. 기존 `chunks`, `chunk_blocks`, 전체·페이지 벡터와 지원 공고 검색 방식은 유지합니다.

## 동작

- 공고 수집: 추출 → 기존 페이지·전체 요약 벡터 → 원문 단락 벡터. 완료된 단계는 재사용합니다.
- 새로고침: 수집 대상 처리 후, 이번 수집 API 응답에 없는 기존 DB 공고도 단락 누락분을 확인합니다. 기존 블록만 사용하며 이 추가 단계에서 다운로드·OCR·요약을 실행하지 않습니다.
- ZIP: 원본과 추출된 하위 문서가 정상이라면 다시 풀지 않고 하위 문서의 임베딩을 보완합니다.
- 업로드: 현재 업로드 처리 경로의 기존 임베딩 이후에 단락 벡터를 생성합니다. 동일 파일 재업로드 시 누락 단계도 확인합니다.
- 목록: 공고와 개인 업로드는 적용 가능한 전체·페이지·단락 벡터가 모두 있어야 표시됩니다. 실제 페이지 정보가 없는 형식은 페이지 단계를 생략할 수 있습니다.
- 한 문서 버전의 단락 저장은 트랜잭션 단위입니다. 실패 시 해당 단계가 롤백되고, 별도 커밋된 전체·페이지 결과는 재사용됩니다. 한 문서 안에서 실패 직전 새로 만든 단락 벡터까지 부분 커밋하는 방식은 아닙니다.
- 재추출 시 기존 단락 데이터와 완료 표시를 무효화하고 새 블록으로 다시 만듭니다. 원본 블록을 대체하는 기존 `chunks` 재생성 방식은 변경하지 않습니다.

## 저장 테이블

| 테이블 | 내용 |
|---|---|
| `document_paragraphs` | 문서 버전, 순서, 저장 페이지, 원문, 실제 임베딩 입력, 해시, 규칙 서명, 문맥 메타데이터 |
| `document_paragraph_blocks` | 본문 및 반복 제목·표 머리글의 블록 출처, 연결 순서, 시작·끝 문자 위치 |
| `document_paragraph_embeddings` | 단락·모델별 벡터, 차원, 입력 해시, 생성·갱신 시각 |

위치는 Python 문자 기준 0부터 시작하고 끝은 제외합니다. `context_metadata`의 `review_flags`에는 불명확한 제목·표 머리글 등의 검토 표시가 남습니다. 문자 수는 모델 토큰 수가 아닙니다. 표·문서 제목을 임의로 생성하지 않으며, 추출 읽기 순서나 OCR 오류를 복구하지는 않습니다.

기본값은 최대 입력 1,000자, 오버랩 목표 150자입니다. `PARAGRAPH_CHUNK_SIZE`, `PARAGRAPH_CHUNK_OVERLAP`으로 조절하며 제목을 포함한 최종 입력 길이에 적용합니다. 문장·항목·행을 유지하므로 실제 오버랩 길이는 달라질 수 있습니다. 기존 테스트 미리보기와 운영 서비스가 같은 생성 함수를 사용합니다.

## 확인 순서

1. 프로젝트 루트에서 DB 없이 기본 검사를 실행합니다.

```powershell
Push-Location backend
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_document_paragraphs.py" -v
Pop-Location
```

2. 운영 반영 시 먼저 **대상 DB의 마이그레이션을 적용**합니다. 프로젝트 Docker Compose의 `migrate` 서비스는 `scripts/init_db.py --with-vectors`로 새 Alembic head를 적용합니다. 서버 배포 경로에서 실행합니다.

```bash
docker compose build backend migrate
docker compose run --rm migrate
docker compose up -d backend
```

Docker 권한이 필요한 서버에서는 기존 배포 계정의 권한을 사용합니다. 아직 이 브랜치를 서버에 배포하지 않았다면 서버의 코드를 먼저 동일 브랜치로 반영해야 합니다. 마이그레이션은 테이블만 추가하며 모델 추론을 시작하지 않습니다.

3. DBeaver에서 `document_versions`의 현재 버전 ID 하나를 고른 뒤, 서버에서 해당 문서만 처리합니다.

```bash
docker compose exec backend python scripts/embed_document_paragraphs.py --source-type announcement --version-id 실제문서버전UUID
```

사용자 업로드는 `--source-type user_upload`와 선택적으로 `--owner-id UUID`를 사용합니다. 같은 명령을 반복해도 완료된 결과는 건너뜁니다. 이 배치는 신규 단락 단계만 실행하며, 전체·페이지 벡터가 원래 없는 문서를 목록 표시 가능한 상태로 만들지는 않습니다.

로컬에서 SSH로 원격 DB를 처리하려면 `--remote-docuflow`를 추가할 수 있습니다. DB 비밀번호는 터미널에서 입력하며, 임베딩 서버는 로컬 `.env`의 `OLLAMA_BASE_URL` 또는 `--embedding-base-url`을 사용합니다. DB 터널만으로 원격 Ollama에 접속되는 것은 아닙니다.

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/embed_document_paragraphs.py --remote-docuflow --source-type announcement --version-id 실제문서버전UUID
```

4. DBeaver에서 아래 SQL로 확인합니다. UUID는 실제 값으로 교체합니다.

```sql
SELECT p.version_id, p.paragraph_index, p.page_number,
       p.content, p.embedding_text,
       m.model_name, e.dimensions, vector_dims(e.embedding) AS actual_dimensions,
       e.input_hash = p.input_hash AS input_matches
FROM document_paragraphs p
JOIN document_paragraph_embeddings e ON e.paragraph_id = p.id
JOIN embedding_models m ON m.id = e.model_id
WHERE p.version_id = '실제문서버전UUID'::uuid
ORDER BY p.paragraph_index;

SELECT p.paragraph_index, b.block_index, l.source_role,
       l.source_order, l.source_start, l.source_end
FROM document_paragraphs p
JOIN document_paragraph_blocks l ON l.paragraph_id = p.id
JOIN document_blocks b ON b.id = l.block_id
WHERE p.version_id = '실제문서버전UUID'::uuid
ORDER BY p.paragraph_index, l.source_order;

SELECT artifacts -> 'paragraph_embedding'
FROM document_versions WHERE id = '실제문서버전UUID'::uuid;
```

5. 문서 1개가 정상 처리되는 것을 확인한 후 공고 새로고침을 실행하면 기존 DB 공고의 누락 단락을 순차 보완합니다. 사용자 기존 자료는 아래 배치를 별도로 실행합니다.

```bash
docker compose exec backend python scripts/embed_document_paragraphs.py --source-type user_upload
```

주의: 새 목록 완료 조건은 단락이 없는 기존 문서도 숨깁니다. 실제 반영 시 전체 백필 소요시간을 고려해야 합니다. 서버 시작만으로 백필을 실행하는 별도 워커는 추가하지 않았습니다.
