#!/usr/bin/env bash
# Docker Compose 实测编排（在装有 Docker 的机器上运行）：
#   构建并启动 -> phase1（含故障中断）-> docker compose restart web（真实重启）
#   -> phase2（续办/缺款/补款/跨登记/幂等）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${DRILL_PYTHON:-python3}"

if ! command -v docker >/dev/null 2>&1; then
  echo "本机没有 docker CLI；请改用 scripts/verify_local.sh（等效的本地进程重启实测）。" >&2
  exit 2
fi

cleanup() {
  echo "---- compose logs (tail) ----"
  docker compose logs --no-color --tail=120 web || true
}
trap cleanup EXIT

echo "== docker compose build & up =="
docker compose up -d --build

echo "== 等待健康检查 =="
for i in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1; then
    echo "web healthy"
    break
  fi
  sleep 2
done
curl -fsS http://127.0.0.1:8000/healthz | grep -q '"ok": true'

echo "== E2E phase1（样例/冻结/故障中断）=="
"$PY" scripts/e2e_http.py --base-url http://127.0.0.1:8000 --phase phase1

echo "== docker compose restart web（真实容器重启，SQLite 在命名卷中保留）=="
docker compose restart web
for i in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1; then
    echo "web healthy after restart"
    break
  fi
  sleep 2
done

echo "== E2E phase2（续办/缺款/补款/结清/跨登记/幂等）=="
"$PY" scripts/e2e_http.py --base-url http://127.0.0.1:8000 --phase phase2

echo "Docker Compose 全流程实测通过 ✅"
