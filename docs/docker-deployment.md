# Vultr A16 Docker 배포

이 구성은 Vultr Ubuntu 24.04/A16 서버용이다. 로컬 개발의 backend/.env와
requirements.txt는 변경하지 않는다. 서버에서는 프로젝트 루트 .env를 사용한다.

## 파일별 역할

| 파일 | 역할 |
|---|---|
| backend/Dockerfile | Python 3.12, GPU용 PyTorch/PaddlePaddle, 백엔드 설치 |
| backend/requirements-server.txt | 서버에서 사용할 직접 의존성과 GPU 엔진 버전 |
| frontend/Dockerfile | npm ci와 React 빌드 후 Caddy 이미지에 결과만 복사 |
| 각 .dockerignore | 비밀번호, 로컬 가상환경, node_modules, 문서 원본을 빌드에서 제외 |
| frontend/Caddyfile | React 화면 제공, /api 경로를 유지해 백엔드로 전달 |
| compose.yaml | DB, Ollama, DB 마이그레이션, 백엔드, 웹 실행 및 저장공간 연결 |
| 루트 .env.example | SSH 터널용 설정과 이후 공개 배포에 필요한 설정 예시 |
| backend/scripts/check_gpu.py | PyTorch와 Paddle에서 실제 CUDA 텐서 연산 확인 |

백엔드와 Ollama가 모두 GPU를 사용한다. 백엔드는 MODEL_RUNTIME=vultr-gpu로 실행한다.
공고 검색과 워커는 같은 모델을 각 프로세스에 로드할 수 있어 VRAM을 공유/중복 소비한다.
GPU 메모리 약 15GB는 모든 컨테이너가 공유한다. 현재 구성은 전체 작업에 대한 전역
대기열이나 메모리 분할을 제공하지 않는다. 초기 배치는 1, Ollama 병렬 요청/상주 모델은 1,
요약 모델 keep-alive는 0으로 시작한다. 동시 문서 처리량은 실제 부하로 확인해야 한다.

## 1. 선행 조건

서버에서 아래가 정상이어야 한다. 현재 대화에서 Docker GPU 연결까지 확인했다.

```bash
git --version
docker compose version
nvidia-smi
sudo docker run --rm --gpus all ubuntu:24.04 nvidia-smi
```

설치 참고: [Docker Ubuntu](https://docs.docker.com/engine/install/ubuntu/),
[NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).
호스트 NVIDIA 드라이버를 이미지의 CUDA 버전과 같은 숫자로 바꿀 필요는 없다.
현재 드라이버와 선택한 CUDA 런타임의 호환성은 GPU 검사로 확인한다.

## 2. 코드와 비밀 설정

배포 파일을 원격 develop에 반영한 뒤, Ubuntu의 SSH 접속 창에서 실행한다.

```bash
cd ~/docuflow
git pull --ff-only origin develop
cp .env.example .env
chmod 600 .env
openssl rand -hex 32
nano .env
```

.env가 이미 있으면 cp로 덮어쓰지 말고 기존 설정을 갱신한다.
출력된 64자리 16진수 문자열을 POSTGRES_PASSWORD에 입력한다.
이 비밀번호는 DB URL에도 들어가므로 안내한 URL 안전 형식을 사용한다.
BIZINFO_API_KEY에 기존 기업마당 API 키를 입력한다.
DB_PASSWORD나 API 키는 Git에 올리지 않는다. frontend의 VITE_ 변수에도 넣지 않는다.
Compose의 config 전체 출력에는 비밀값이 포함되므로 공유하지 않는다.

처음에는 .env.example의 localhost 설정과 자동 수집/임베딩 꺼짐 상태를 유지한다.
DB와 Ollama 연결 주소, 문서 경로, MODEL_RUNTIME은 Compose에서 지정한다.

## 3. 빌드와 모델 준비

이하 명령은 모두 Ubuntu 서버의 ~/docuflow에서 실행한다.

```bash
sudo docker compose config --quiet
sudo docker compose build
sudo docker compose run --rm --no-deps backend python scripts/check_gpu.py
sudo docker compose up -d --wait db ollama
sudo docker compose exec ollama ollama pull qwen3:1.7b
sudo docker compose exec ollama ollama pull bge-m3:latest
sudo docker compose run --rm --no-deps backend python scripts/embed_announcements.py --download-model
sudo docker compose run --rm --no-deps backend python -c 'from app.services.paddle_ocr_service import PaddleOCRService; service = PaddleOCRService(); print(type(service.engine).__name__)'
```

첫 빌드는 패키지/모델 다운로드 때문에 오래 걸린다. 각 명령이 성공한 뒤 다음으로 진행한다.
check_gpu.py에서 PyTorch/Paddle GPU가 모두 확인돼야 한다. OCR 초기화도 성공해야 한다.
공고 모델 다운로드는 CPU에서 준비만 하며, 서비스의 실제 임베딩은 GPU에서 실행된다.
모델 이름을 .env에서 바꿨다면 해당 모델을 pull해야 한다.

패키지 목록은 로컬 전체 freeze 대신 직접 의존성을 고정했다. 간접 의존성까지 완전한
잠금 파일은 아니므로 최초 Linux 빌드와 기능 검증이 필요하다. 빌드 중 pip check가
실패하면 진행하지 않는다. Docker/GPU 실행은 실제 서버에서 최종 검증해야 한다.

PyTorch는 2.10.0+cu126을 명시하고 PaddlePaddle은 공식 cu118 휠 URL로 고정한다.
두 엔진의 cu126 빌드는 cuDNN/NCCL 등 동일 패키지에 다른 정확한 버전을 요구한다.
따라서 Paddle은 cu11 패키지, PyTorch는 cu12 패키지를 사용하도록 분리했다.
이를 임의로 일반 PyPI torch==2.10.0이나 Paddle cu126으로 바꾸면 충돌이 재발할 수 있다.
한 번의 pip 해석으로 설치하며 --no-deps로 충돌 검사를 우회하지 않는다.
실제 공존/실행은 위 check_gpu.py와 실제 OCR/검색/대화 요청으로 확인한다.

cu11/cu12 NCCL 휠은 둘 다 nvidia/nccl/lib/libnccl.so.2에 설치되어 덮어쓸 수 있다.
import 순서만 바꿔서는 파일 덮어쓰기를 해결할 수 없다. Docker는 PyTorch에 필요한
NCCL 2.27.5를 /opt/torch-nccl에 별도로 설치하고 LD_PRELOAD로 먼저 로드한다.
이 경로는 site-packages와 분리해 이후 패키지 설치의 영향을 피한다.
빌드에서 ncclCommShrink 심볼과 Torch import를 검사한다. 일반 Docker 빌드에는 호스트
드라이버의 libcuda.so.1이 전달되지 않으므로 Paddle import는 빌드 중 실행하지 않는다.
Paddle import와 두 엔진의 CUDA 연산/공존은 GPU 장치가 연결된 컨테이너에서
check_gpu.py와 실제 문서로 확인한다. 호스트 드라이버를 이미지에 복사하지 않는다.
이는 현재 단일 A16 추론 배포용 구성이다. 멀티 GPU 분산 연산은 별도 검증이 필요하다.

Paddle 휠은 약 1.38GB다. download_paddle_wheel.py가 공식 주소에서 다운로드하고
HTTP 상태/전송 크기/ZIP CRC/메타데이터를 확인한 다음 pip에 로컬 파일로 전달한다.
전송이나 검증 실패 시 최대 3번 다시 시도하며 오류 원인을 로그에 남긴다.
검증된 휠은 BuildKit 캐시에 보관해 후속 패키지 설치가 실패해도 재사용한다.
requirements-server.txt의 /opt/gpu-wheels 경로는 Docker 빌드 전용이므로 호스트에서
이 목록을 그대로 pip install하지 않는다. 로컬 개발은 기존 requirements.txt를 사용한다.

## 4. DB 초기화와 실행

이 절차는 새 DB로 시작한다. 기존 데이터 이전은 아래 별도 절차를 먼저 수행한다.

```bash
sudo docker compose run --rm migrate
sudo docker compose up -d
sudo docker compose ps -a
curl -f http://127.0.0.1:8080/api/health
```

migrate가 종료 코드 0으로 끝나고 backend/web/db/ollama가 실행돼야 한다.
마이그레이션 실패 시 앱이 시작되지 않도록 의존성을 설정했다.
기존 FastAPI 내장 수집 스케줄러 중복을 피하려고 API worker는 1개다.
health는 API 생존 확인이며 모든 모델의 준비나 전체 기능 성공까지 보장하지 않는다.

## 5. 내 PC에서 SSH 터널

이 명령만 Ubuntu가 아닌 내 Windows PowerShell의 새 창에서 실행한다.

```powershell
ssh -i "$env:USERPROFILE\.ssh\vultr_team" -o IdentitiesOnly=yes -L 8080:127.0.0.1:8080 adminuser@149.28.23.31
```

창을 열어둔 채 http://localhost:8080 접속. 로컬 8080이 이미 사용 중이면 해당 프로그램을
종료하거나, 다른 로컬 포트와 AUTH_ALLOWED_ORIGINS를 함께 맞춘다.
팀원도 자신의 서버 계정/개인키로 터널을 연다. 웹서비스 로그인 계정은 SSH 계정과 별개다.
Vultr 방화벽은 TCP 22만 유지해도 된다. 웹 포트는 서버의 127.0.0.1에만 연결돼 있다.

회원가입/로그인, 파일 업로드/다운로드, OCR, 대화, 검색을 확인한다.
OCR 라우터의 하드코딩된 테스트 파일은 Docker 이미지에 포함하지 않는다.
OCR 검증은 실제 업로드 문서 처리 경로로 한다.
작업 도중 서버에서 다음으로 GPU 사용을 확인한다.

```bash
nvidia-smi
sudo docker compose exec ollama ollama ps
sudo docker compose logs --tail=100 backend
```

`MODEL_RUNTIME=vultr-gpu`에서만 공고 첨부파일을 기본 5개 작업자가 각각 별도 DB 세션으로 처리한다.
`NOTICE_FILE_WORKERS`로 파일 수, `LLM_MAX_CONCURRENCY`로 요약 동시 요청 수,
`SUMMARY_EMBEDDING_MAX_CONCURRENCY`로 임베딩 동시 요청 수를 조절한다.
GPU 기본값은 각각 5, 5, 2이며 OCR은 공유 엔진에서 한 번에 하나씩 실행한다.
CPU 환경은 위 설정값에 관계없이 파일·요약·임베딩을 각각 1개씩 실행한다.
파일 처리는 추가 스레드 풀 없이 순차 실행하며, 로컬 `.env`는 `MODEL_RUNTIME=`로 둔다.
페이지 작업자를 추가로 생성하지 않아 파일 수에 비례해 요청 수가 중첩되지 않는다.

Ollama 서비스는 `OLLAMA_NUM_PARALLEL=5`, `OLLAMA_MAX_LOADED_MODELS=2`가 기본이다.
이 값은 FastAPI가 아닌 Ollama 서비스에 적용되어야 한다. 루트 `.env`에서 변경한 후
`sudo docker compose up -d --build backend ollama`로 반영한다.
모델은 각 파일 처리 후 해제하지 않고 기본 10분 유지한다. 환경 설정은
`LLM_KEEP_ALIVE`, `SUMMARY_EMBEDDING_KEEP_ALIVE`로 조절한다.
메모리가 부족하거나 전체 처리 시간이 늘어나면 동시 요청 수를 줄여 비교한다.

## 6. 자동 수집과 공고 임베딩 활성화

모델과 DB 준비가 끝나면 루트 .env를 수정한다.

```dotenv
NOTICE_SYNC_ENABLED=true
ANNOUNCEMENT_EMBEDDING_ENABLED=true
```

```bash
sudo docker compose up -d backend
sudo docker compose logs --tail=100 -f backend
```

자동 수집은 시작 시 누락된 일정을 수행할 수 있다. 공고 벡터가 생성돼야 의미 검색을
검증할 수 있다. GPU OOM이 발생하면 동시 작업을 줄이고 로그를 확인한다.
모델 파일과 계정/비밀 설정은 컨테이너를 재시작해도 볼륨/.env에 남는다.

## 기존 PC의 DB와 문서 이전

Git clone과 Docker 빌드는 기존 DB/업로드 파일을 옮기지 않는다.
기존 백엔드 작업을 멈추고 DB 덤프와 backend/storage 전체를 같은 시점으로 백업한다.
로컬 PostgreSQL 18의 pg_dump -Fc로 docuflow.dump를 만든다.
이를 서버 ~/docuflow/docuflow.dump에, storage 전체를 ~/docuflow/backend/storage에 안전하게 전송한다.
덤프에는 개인정보/세션/비밀번호 해시가 들어갈 수 있으므로 공개 Git에 올리지 않는다.

아직 마이그레이션하지 않은 빈 새 DB에만 아래 절차를 사용한다.
이미 데이터가 있으면 덮어쓰거나 볼륨을 지우지 말고 이전 계획을 별도로 세운다.

```bash
sudo docker compose up -d --wait db
sudo docker compose exec -T db pg_restore -U docuflow -d docuflow --no-owner --no-acl --exit-on-error < docuflow.dump
sudo docker compose run --rm --no-deps --user root -v "$PWD/backend/storage:/source:ro" backend sh -c 'cp -a /source/. /app/storage/ && chown -R 10001:10001 /app/storage'
sudo docker compose run --rm migrate
sudo docker compose up -d
```

## 7. 나중에 도메인/HTTPS 공개

도메인 A 레코드를 새 서버 IPv4에 연결한다. IPv6 접속을 준비하지 않았다면 AAAA는 두지 않는다.
루트 .env의 다음 항목을 변경한다(example.com은 실제 도메인으로 교체).

```dotenv
WEB_BIND=0.0.0.0
WEB_HTTP_PORT=80
WEB_HTTPS_PORT=443
SITE_ADDRESS=example.com
SESSION_COOKIE_SECURE=true
AUTH_ALLOWED_ORIGINS=https://example.com
```

Vultr 방화벽에서 TCP 80/443을 허용한 다음 실행한다.

```bash
sudo docker compose up -d
sudo docker compose logs --tail=100 web
```

Caddy가 인증서를 발급/갱신한다. https://example.com 에서 로그인과 업로드를 다시 확인한다.
DB 5432, API 8000, Ollama 11434는 공개하지 않는다.
외부 공개 전 가입 허용 범위와 요청량 제한, 백업/복구도 검토한다.

## 업데이트/중지/백업

업데이트 전 DB와 문서를 백업한다. 마이그레이션은 기존 데이터 삭제 없이 적용하지만
스키마 변경을 이전 이미지로 되돌리는 작업까지 자동화하지는 않는다.

```bash
git pull --ff-only origin develop
sudo docker compose build
sudo docker compose stop web backend
sudo docker compose run --rm migrate
sudo docker compose up -d
sudo docker compose ps -a
curl -f http://127.0.0.1:8080/api/health
```

공개 배포 후 상태 확인 주소는 https://실제도메인/api/health로 바꾼다.
migrate가 실패하면 후속 up을 실행하지 말고 로그를 확인한다.
짧은 서비스 중단이 생기는 수동 배포이며 무중단 배포 구성은 아니다.
검증된 운영 이미지(Ollama, Caddy 등)는 이후 digest로 고정해 재현성을 높일 수 있다.

일시 중지/재시작:

```bash
sudo docker compose stop
sudo docker compose start
```

백업 예시(서버, ~/docuflow에서 실행):

```bash
mkdir -p backups
chmod 700 backups
sudo docker compose stop web backend
sudo docker compose exec -T db pg_dump -U docuflow -d docuflow -Fc > backups/docuflow.dump
sudo docker compose run --rm --no-deps --user root -v "$PWD/backups:/backup" backend tar czf /backup/documents.tar.gz -C /app/storage .
sudo docker compose start backend web
```

성공 여부를 확인한 후 덤프/문서 백업과 .env를 암호화해 서버 밖에 보관한다.
DB 복원은 빈 DB에 pg_restore, 문서는 documents 볼륨에 복구하고 UID 10001 소유권을 맞춘다.
모델은 재다운로드할 수 있지만 DB와 업로드 문서는 별도 백업이 필수다.
down -v는 볼륨을 삭제한다. 평소 중지/업데이트에 사용하지 않는다.
Vultr Destroy는 이 서버의 로컬 볼륨도 삭제한다. 컨테이너가 없어져도 볼륨이 유지되는 것과 다르다.
