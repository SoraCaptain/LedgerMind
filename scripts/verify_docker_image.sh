#!/bin/bash
# Regression check for the backend Docker image: build it and assert the
# runtime-relevant properties — whole /app tree owned by the non-root user
# (the Dockerfile must not regress to `RUN chown -R`), HEALTHCHECK interval
# 10s, and the container actually reaching healthy on a scratch sqlite DB.
#
# Usage: scripts/verify_docker_image.sh   (from repo root or scripts/)
# Needs docker with BuildKit + network on first run; layers cache afterwards.
set -euo pipefail

cd "$(dirname "$0")/../backend"
TAG=verify-$$
CTR=lm-verify-$$

cleanup() { docker rm -f "$CTR" >/dev/null 2>&1 || true; docker rmi "ledgermind-backend:$TAG" >/dev/null 2>&1 || true; }
trap cleanup EXIT

echo "== build =="
DOCKER_BUILDKIT=1 docker build -t "ledgermind-backend:$TAG" .

echo "== HEALTHCHECK interval =="
iv=$(docker inspect --format '{{.Config.Healthcheck.Interval}}' "ledgermind-backend:$TAG")
[ "$iv" = "10s" ] || { echo "FAIL: HEALTHCHECK.Interval=$iv, want 10s"; exit 1; }
echo "ok: $iv"

echo "== container on sqlite → wait for healthy =="
# entrypoint bypassed: it runs `alembic upgrade head`, whose Postgres-only DDL
# (inline FK adds) cannot run on sqlite — app lifespan create_all covers the
# schema instead, same as pytest's sqlite mode
docker run -d --name "$CTR" --entrypoint uv -e DATABASE_URL=sqlite:////tmp/lm.db \
  "ledgermind-backend:$TAG" run uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 >/dev/null
st=
for i in $(seq 1 45); do
  st=$(docker inspect --format '{{.State.Health.Status}}' "$CTR")
  [ "$st" = healthy ] && break
  [ "$st" = unhealthy ] && { docker logs "$CTR" | tail -40; echo "FAIL: unhealthy"; exit 1; }
  sleep 2
done
[ "$st" = healthy ] || { docker logs "$CTR" | tail -40; echo "FAIL: never healthy (last: $st)"; exit 1; }
echo "ok: healthy"

echo "== /app fully owned by ledger (no chown -R regression) =="
bad=$(docker exec "$CTR" find /app -not -user ledger -print -quit)
[ -z "$bad" ] || { echo "FAIL: not ledger-owned: $bad"; exit 1; }
echo "ok: /app tree ledger-owned"

echo "== entrypoint installed executable =="
docker exec "$CTR" test -x /usr/local/bin/docker-entrypoint.sh \
  || { echo "FAIL: docker-entrypoint.sh not executable"; exit 1; }
echo "ok: entrypoint executable"

echo "== runs as non-root =="
u=$(docker exec "$CTR" id -un)
[ "$u" = ledger ] || { echo "FAIL: runtime user=$u"; exit 1; }
echo "ok: $u"

echo "== image size (informational) =="
docker images "ledgermind-backend:$TAG" --format "{{.Size}}"
echo "ALL PASS"
