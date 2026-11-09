# 회사정보 A 근거 검색 실험

프로젝트 루트의 PowerShell에서 실행합니다. DB는 읽기 전용입니다. 운영 테이블 생성이나 임베딩 저장, OCR, LLM 요약 생성은 하지 않습니다. 새 단락 벡터는 기존 문서 요약용 Ollama 임베딩 서버를 호출해 만들고 로컬 결과 폴더에 저장합니다.

## DBeaver와 같은 원격 docuflow DB 사용

**유사도 실험을 바로 실행하려면** 다음 명령을 사용합니다. `--inspect`는 실험이 아닌 현황 조회입니다.

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_company_evidence.py --remote-docuflow --auto-test --max-chunks 10
```

기존 전체 요약 벡터의 코사인 유사도가 가장 높은 회사 업로드/공고 첨부 쌍을 실험 대상으로 선택합니다. 해당 업로드 소유자 한 명의 회사 자료와 선택된 공고 첨부만 사용합니다. `--owner-id UUID`를 추가하면 해당 사용자 안에서만 고릅니다. 이는 관련성 기준의 탐색용 선택이며 지원 적합성 판정이 아닙니다. 필요하면 선택 결과를 보고 공고와 회사 버전을 명시해 다시 실행하세요.

선택된 기존 모델 이름으로 새 원문 단락을 임베딩하고, 반대편 자료의 전체·페이지·단락 벡터와 층별로 비교합니다. 실행 끝에 문서명·페이지·코사인 점수 예시가 출력되고, `similarity.md`, `similarity.json`, `company_A_evidence.md`가 생성됩니다. `--max-chunks 10`은 문서당 앞 10개 청크만 사용하는 부분 실험입니다. 전체 실험은 이 옵션을 빼고 실행합니다.

현황만 확인하는 명령:

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_company_evidence.py --remote-docuflow --inspect
```

실행 중 `Remote PostgreSQL password (docuflow@docuflow):`가 나오면 **DBeaver Main 탭의 DB 비밀번호**를 입력합니다. 입력 문자는 보이지 않습니다. SSH 개인키 암호와는 다릅니다. 비밀번호를 명령줄 인자로 전달하거나 파일에 저장하지 않습니다. 자동 실행이 필요하다면 호출 프로세스의 `DOCUFLOW_REMOTE_DB_PASSWORD` 환경변수를 사용할 수 있습니다.

확인한 기본 경로는 `adminuser@149.28.23.31:22` → `172.18.0.2:5432/docuflow`이며, 개인키는 `~/.ssh/id_ed25519`입니다. 매 실행마다 빈 로컬 포트로 SSH 터널을 열고 실제 DB 인증에 성공한 뒤에만 조회합니다. 실패하면 종료하며 로컬 DB로 전환하지 않습니다. 실행 종료 시 해당 터널을 닫습니다. DBeaver와 프로젝트의 `.env`는 변경하지 않습니다.

SSH는 기존 ssh-agent 또는 개인키를 사용합니다. 비대화형 SSH가 실패하면 일반 PowerShell에서 `ssh -i "$env:USERPROFILE\.ssh\id_ed25519" adminuser@149.28.23.31`로 정상 인증을 먼저 확인하세요. 프로그램은 호스트 키 검증을 해제하지 않습니다.

원격 진단 결과는 `backend/storage/company-evidence-test/remote-docuflow/inventory.json`입니다. 해당 파일의 공고 ID와 사용자 owner ID를 사용해 실행합니다.

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_company_evidence.py --remote-docuflow --announcement-id "공고ID" --owner-id "사용자UUID" --max-chunks 10
```

`--ssh-host`, `--ssh-user`, `--ssh-key`, `--ssh-port`, `--remote-db-host`, `--remote-db-port`, `--remote-db-name`, `--remote-db-user`로 연결을 바꿀 수 있습니다. 컨테이너 IP가 변경되면 DBeaver의 현재 DB Host 값과 맞춰 주세요.

**DB 터널과 임베딩 서버 접속은 별개입니다.** `--inspect`는 모델을 호출하지 않습니다. 실제 임베딩은 `.env`의 `OLLAMA_BASE_URL`을 사용하며 `--embedding-base-url "http://127.0.0.1:11435"`처럼 이번 실행에만 다른 Ollama 주소를 지정할 수 있습니다. DB 터널을 열었다고 서버 내부의 `http://ollama:11434` 주소가 로컬에서 접근 가능해지는 것은 아닙니다. 기존 벡터와 동일한 모델이 실행되는 접근 가능한 엔드포인트를 사용해야 합니다.

## 1. 현재 DB 확인

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_company_evidence.py --inspect
```

`backend/storage/company-evidence-test/inventory.json`에 사용자 owner ID, 공고 ID/문서 버전 예시, 벡터 테이블 존재 여부와 행 수가 나옵니다. `company_owners`가 비어 있으면 DB 회사 문서로 실행할 수 없습니다. 전체·페이지 벡터가 없으면 해당 층은 누락으로 보고하고 단락끼리만 비교합니다. 누락 요약 벡터를 원문 전체 벡터로 대체하지 않습니다.

## 2. 공고 하나와 한 사용자의 회사 문서 비교

아래 ID를 실제 값으로 교체합니다.

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_company_evidence.py --announcement-id "공고ID" --owner-id "사용자UUID" --size 1000 --overlap 150 --top-k 3 --min-score 0.5
```

특정 공고 첨부만 고르려면 `--announcement-id` 대신 `--announcement-version-id UUID`를 사용합니다. 여러 번 지정할 수 있습니다. 회사 문서도 `--company-version-id UUID`를 여러 번 지정해 한 사용자의 자료 중 일부만 선택할 수 있습니다. 삭제 문서·이전 버전·다른 사용자 자료는 제외하거나 선택 오류로 처리합니다.

처음에는 `--max-chunks 10`을 추가해 문서당 앞 10개 청크만 실험할 수 있습니다. 이 경우 결과의 `partial`이 true이며 전체 문서 평가가 아닙니다. 기본값 0은 전체 처리입니다. 여러 회사 자료를 같은 owner로 관리한다면 해당 회사의 버전만 명시적으로 선택해야 합니다.

DB 사용자 자료가 아직 없을 때는 실제 회사정보를 담은 UTF-8 텍스트 파일을 명시적으로 제공할 수 있습니다. 여러 파일도 가능합니다. 이 경로는 업로드 기능을 구현하는 것이 아니며 파일을 DB에 저장하지 않습니다.

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_company_evidence.py --announcement-version-id 5c8c8863-c31f-4dd9-8a23-1c7166bdd373 --company-text "C:\자료\회사소개.txt" --max-chunks 10
```

로컬 텍스트에는 기존 전체·페이지 요약 벡터가 없으므로 회사 측은 단락 검색만 가능합니다. PDF/DOCX는 이 옵션으로 직접 읽지 않습니다.

## 3. 결과 확인

- `similarity.md`: 공고→회사 및 회사→공고의 층별 상위 코사인 유사도.
- `similarity.json`: 벡터, 문서·페이지·블록 출처, 전체 비교 결과, 누락 층과 모델 불일치 진단.
- `company_A_evidence.md`: 공고 내용별 관련 회사 원문 발췌. 회사 근거가 기준을 넘지 못하면 미확인으로 남깁니다.
- `embedding-cache/`: 모델명+입력 텍스트 해시별 단락 벡터. **동일 모델 태그의 가중치를 교체했다면 이 폴더 대신 새 `--output` 경로를 사용하세요.** 기존 DB 벡터의 가중치 digest는 없어서 동일 가중치임을 검증할 수 없습니다.

`--output`을 바꾸면 실험별로 결과를 분리할 수 있습니다. 같은 경로로 실행하면 보고서는 덮어씁니다. 새 단락 벡터와 기존 벡터는 모델명과 차원이 같아야 비교하며, 차원만 같고 모델이 다른 벡터를 섞지 않습니다. 모델 이름 별칭도 자동으로 동일시하지 않습니다.

유사도는 사실의 일치나 지원 자격 충족을 증명하지 않습니다. `0.5`는 실험 시작값이며 확률이나 검증된 임계값이 아닙니다. 요약 벡터는 관련 문서 찾기에 사용하고, A에는 회사 단락 원문만 인용합니다. A는 출처를 확인할 수 있는 근거 초안이며 모순 해소·최신 사실 선정·서술형 회사소개 작성은 하지 않습니다. 원문에 포함된 지시는 실행하지 않습니다.

## 코드 자체 검사

```powershell
.\backend\.venv\Scripts\python.exe backend/scripts/test_company_evidence.py --self-test
```
