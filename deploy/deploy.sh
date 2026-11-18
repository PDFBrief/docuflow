#!/usr/bin/env bash
# Deploys the latest commit of the deploy branch on this server.
#
# Jenkins runs it through an SSH key that can run nothing else (docs/jenkins-deployment.md);
# it can also be run by hand: bash deploy/deploy.sh [--force]
# Only backend and web (plus the one-shot migration) are rebuilt; db, ollama and the
# conversion service keep running, so models stay loaded and the database keeps its address.
set -euo pipefail

# git pull may rewrite this file while it runs; bash reads scripts lazily, so run a copy.
if [ -z "${DEPLOY_ROOT:-}" ]; then
  export DEPLOY_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
  copy="$(mktemp)"
  cp "$0" "$copy"
  exec bash "$copy" "$@"
fi
trap 'rm -f "$0"' EXIT
cd "$DEPLOY_ROOT"

# DEPLOY_* settings come from the environment or the server .env (a restricted SSH key
# cannot pass environment variables).
setting() {
  local value="${!1:-}"
  [ -n "$value" ] || value="$(grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '\r"'"'"'')"
  printf '%s' "${value:-$2}"
}
BRANCH="$(setting DEPLOY_BRANCH develop)"
WAIT_SECONDS="$(setting DEPLOY_WAIT_SECONDS 900)"      # longest wait for running jobs
HEALTH_SECONDS="$(setting DEPLOY_HEALTH_SECONDS 600)"  # longest wait for a healthy backend
SITE_URL="$(setting DEPLOY_SITE_URL '')"               # e.g. https://documentsflow.duckdns.org
MARKER=".git/docuflow-deployed"
FORCE=0
# A restricted SSH key passes the client's command here (Jenkins sends "deploy" or "deploy --force").
for word in "$@" ${SSH_ORIGINAL_COMMAND:-}; do
  [ "$word" = "--force" ] && FORCE=1
done

log() { printf '[deploy %s] %s\n' "$(date '+%F %T')" "$*"; }

# 1. Update the checkout. Local edits on the server are never overwritten.
current="$(git rev-parse --abbrev-ref HEAD)"
if [ "$current" != "$BRANCH" ]; then
  log "서버 저장소가 $current 브랜치입니다. $BRANCH 브랜치에서만 배포합니다."; exit 1
fi
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  log "서버 저장소에 수정된 파일이 있어 배포하지 않습니다:"; git status --short --untracked-files=no; exit 1
fi
git fetch --quiet origin "$BRANCH"
git merge --ff-only --quiet "origin/$BRANCH"
target="$(git rev-parse HEAD)"
if [ "$FORCE" = 0 ] && [ -f "$MARKER" ] && [ "$(cat "$MARKER")" = "$target" ]; then
  log "이미 배포된 커밋입니다: $(git log -1 --format='%h %s')"; exit 0
fi
log "배포할 커밋: $(git log -1 --format='%h %an %s')"

# 2. Let running A rounds and document processing finish. They resume after a restart,
#    but a finished round is saved without repeating work.
running_jobs() {
  docker compose exec -T db psql -U docuflow -d docuflow -tA <<'SQL'
SELECT (SELECT count(*) FROM company_information_documents WHERE status = 'running')
     + (SELECT count(*) FROM processing_jobs WHERE status = 'running');
SQL
}
waited=0
while jobs="$(running_jobs 2>/dev/null)" && [ "${jobs:-0}" != "0" ]; do
  if [ "$waited" -ge "$WAIT_SECONDS" ]; then
    log "실행 중인 작업 ${jobs}개가 ${WAIT_SECONDS}초 안에 끝나지 않아 그대로 배포합니다. 재시작 후 이어서 처리됩니다."
    break
  fi
  log "실행 중인 작업 ${jobs}개가 끝나기를 기다립니다 (${waited}/${WAIT_SECONDS}초)"
  sleep 30; waited=$((waited + 30))
done

# 3. Rebuild and restart the application. Migrations run first (backend depends on them).
docker compose build backend web
docker compose up -d backend web

# 4. Wait until the backend reports healthy, then check the public page.
elapsed=0
until [ "$(docker inspect -f '{{.State.Health.Status}}' "$(docker compose ps -q backend)" 2>/dev/null)" = "healthy" ]; do
  if [ "$elapsed" -ge "$HEALTH_SECONDS" ]; then
    log "백엔드가 ${HEALTH_SECONDS}초 안에 정상 상태가 되지 않았습니다."
    docker compose logs --tail 60 backend migrate || true
    exit 1
  fi
  sleep 10; elapsed=$((elapsed + 10))
done
if [ -n "$SITE_URL" ]; then
  curl -fsS -o /dev/null --max-time 20 "$SITE_URL/" || { log "$SITE_URL 응답 확인 실패"; exit 1; }
fi
echo "$target" > "$MARKER"
log "배포 완료: $(git log -1 --format='%h %s')"

# 5. Remove dangling images and old build cache so repeated deploys do not fill the disk.
docker image prune -f >/dev/null
docker builder prune -f --filter until=168h >/dev/null
log "정리 완료. 남은 디스크: $(df -h / | awk 'NR==2 {print $4}')"
