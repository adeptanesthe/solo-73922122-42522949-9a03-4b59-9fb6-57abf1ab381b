#!/usr/bin/env bash
# 容器入口：初始化 SQLite 结构；首次启动且账套为空时载入内置合成样例；
# 然后以前台 gunicorn 提供网页（单 worker + 线程，适配 SQLite 演练账套）。
set -euo pipefail

cd /app

echo "[entrypoint] initializing schema at ${DRILL_DB:-/data/drill.db}"
python -m app.cli init

if [ "${SEED_SAMPLE:-1}" = "1" ]; then
  account_count="$(python -m app.cli count-accounts || echo 0)"
  if [ "${account_count}" = "0" ]; then
    echo "[entrypoint] empty ledger -> loading built-in synthetic sample"
    python -m app.cli seed
  else
    echo "[entrypoint] ledger already has ${account_count} accounts, keeping existing data"
  fi
fi

echo "[entrypoint] starting gunicorn on 0.0.0.0:8000"
exec gunicorn \
  --workers 1 \
  --threads 8 \
  --bind 0.0.0.0:8000 \
  --access-logfile - \
  --error-logfile - \
  'app.wsgi:app'
