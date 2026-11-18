# Jenkins 자동 배포

develop 브랜치에 머지되면 Vultr 서버에 자동으로 배포한다.

```
develop에 push/merge
  → GitHub webhook → https://documentsflow-ci.duckdns.org/github-webhook/
  → Caddy(web)가 이 경로만 Jenkins로 전달, 나머지 경로는 404
  → Jenkins가 서버에 SSH 접속 (이 키로는 deploy/deploy.sh만 실행 가능)
  → deploy.sh: git pull → 실행 중 작업 대기 → backend·web 빌드/재시작(마이그레이션 포함)
               → 백엔드 정상 확인 → 사이트 응답 확인 → 오래된 이미지 정리
```

## 파일

| 파일 | 역할 |
|---|---|
| deploy/deploy.sh | 서버에서 실제 배포. 손으로도 실행 가능: `bash deploy/deploy.sh [--force]` |
| deploy/Jenkinsfile | Jenkins 작업 정의. 배포 스크립트를 SSH로 호출만 한다 |
| deploy/jenkins/compose.yaml | Jenkins 컨테이너. 화면은 서버 안(127.0.0.1:8081)에서만 열린다 |
| deploy/caddy-ci/ci.caddy | CI 주소의 webhook 경로만 Jenkins로 전달 |
| frontend/Caddyfile, compose.yaml | 위 Caddy 설정을 서버에서만 불러오도록 연결. 로컬 개발에는 영향 없음 |

## 안전장치

- Jenkins 관리 화면은 인터넷에 공개하지 않는다. SSH 터널로만 접속한다.
- webhook은 비밀값(HMAC)으로 GitHub가 보낸 요청만 받는다.
- Jenkins에는 Docker 권한을 주지 않는다. 서버 SSH 키에 `command=`를 걸어 배포 스크립트만 실행된다.
- 서버 저장소에 수정된 파일이 있거나 develop이 아니면 배포하지 않는다.
- 실행 중인 회사정보 A 생성·문서 처리는 최대 15분 기다린다(DEPLOY_WAIT_SECONDS).
- db, ollama, 변환 서버는 다시 만들지 않는다. 모델과 DB 주소가 유지된다.
- 이미 배포한 커밋은 다시 빌드하지 않는다. 다시 하려면 Jenkins에서 FORCE로 실행한다.

## 처음 설정 (한 번만)

### 1. 서버 저장소를 키로 pull하게 하기

```bash
ssh-keygen -t ed25519 -f ~/.ssh/docuflow_deploy -N "" -C "docuflow-deploy"
cat ~/.ssh/docuflow_deploy.pub   # GitHub 저장소 Settings > Deploy keys에 등록 (쓰기 권한 없음)
cat >> ~/.ssh/config <<'CFG'
Host github.com
    IdentityFile ~/.ssh/docuflow_deploy
    IdentitiesOnly yes
CFG
chmod 600 ~/.ssh/config
cd ~/docuflow
git remote set-url origin git@github.com:PDFBrief/docuflow.git
git checkout develop && git pull
```

### 2. 서버 .env에 추가하고 CI 주소 열기

```bash
cat >> ~/docuflow/.env <<'ENV'
CI_SITE_ADDRESS=documentsflow-ci.duckdns.org
CADDY_EXTRA_DIR=./deploy/caddy-ci
DEPLOY_BRANCH=develop
DEPLOY_SITE_URL=https://documentsflow.duckdns.org
ENV
cd ~/docuflow && sudo docker compose up -d --build web
sudo docker compose logs web --tail 30          # 두 주소 모두 certificate obtained
sudo usermod -aG docker adminuser               # 배포 스크립트가 sudo 없이 docker 사용. 다시 로그인해야 적용
```

### 3. Jenkins 실행

```bash
docker network ls | grep docuflow_default        # 이름이 다르면 deploy/jenkins/compose.yaml 수정
cd ~/docuflow/deploy/jenkins && docker compose -p docuflow-jenkins up -d
docker exec docuflow-jenkins-jenkins-1 cat /var/jenkins_home/secrets/initialAdminPassword
```

PC에서 터널을 열고 브라우저로 `http://localhost:8081` 접속:

```powershell
ssh -i "$env:USERPROFILE\.ssh\id_ed25519" -o IdentitiesOnly=yes -L 8081:127.0.0.1:8081 adminuser@149.28.23.31
```

초기 비밀번호 입력 → "Install suggested plugins" → 관리자 계정 생성(강한 비밀번호).

### 4. Jenkins가 서버에 배포를 요청할 키

```bash
ssh-keygen -t ed25519 -f ~/jenkins_deploy -N "" -C "jenkins-deploy"
echo "command=\"bash /home/adminuser/docuflow/deploy/deploy.sh\",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty $(cat ~/jenkins_deploy.pub)" >> ~/.ssh/authorized_keys
cat ~/jenkins_deploy          # Jenkins에 등록할 개인키. 등록 후 아래로 삭제
cat ~/.ssh/docuflow_deploy    # Jenkins가 저장소를 읽을 개인키
```

Jenkins > Manage Jenkins > Credentials > System > Global > Add Credentials, 종류 "SSH Username with private key"로 두 개 등록:

| ID | Username | Private Key |
|---|---|---|
| docuflow-server-deploy | adminuser | ~/jenkins_deploy 내용 |
| docuflow-github | git | ~/.ssh/docuflow_deploy 내용 |

등록 후 `rm ~/jenkins_deploy ~/jenkins_deploy.pub`.

### 5. Jenkins 작업 만들기

New Item → 이름 `docuflow-deploy` → Pipeline

- Triggers: "GitHub hook trigger for GITScm polling" 체크
- Pipeline: "Pipeline script from SCM", SCM Git
  - Repository URL: `git@github.com:PDFBrief/docuflow.git`, Credentials: docuflow-github
  - Branch: `*/develop`, Script Path: `deploy/Jenkinsfile`
- Manage Jenkins > Security > Git Host Key Verification: "Accept first connection"

저장 후 "Build Now"로 한 번 실행해 배포가 되는지 확인한다.

### 6. webhook 비밀값과 GitHub 등록

```bash
openssl rand -hex 32   # 비밀값
```

- Jenkins > Manage Jenkins > System > GitHub > Advanced > Shared secrets: "Secret text" 자격 증명으로 위 값 등록
- GitHub 저장소 Settings > Webhooks > Add webhook
  - Payload URL: `https://documentsflow-ci.duckdns.org/github-webhook/`
  - Content type: `application/json`, Secret: 위 값
  - Events: Just the push event

GitHub의 Recent Deliveries에서 응답 200을 확인한다.

## 운영

- 결과: Jenkins 화면의 docuflow-deploy 작업 로그
- 손으로 배포: `bash ~/docuflow/deploy/deploy.sh` (같은 커밋도 다시: `--force`)
- 자동 배포 잠시 중단: Jenkins 작업 Disable
- 일회성 스크립트(예: migrate_page_signature.py)는 자동 배포에 넣지 않고 사람이 실행한다.
