#!/usr/bin/env bash
# 本地完整核对：单元/集成测试 + 真实进程 kill/重启 的 HTTP 端到端演练。
# 若当前 python 没有 Flask，自动尝试 /tmp/drill-venv/bin/python（本机引导环境）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PY="${DRILL_PYTHON:-python3}"
if ! "$PY" -c 'import flask' >/dev/null 2>&1; then
  if [ -x /tmp/drill-venv/bin/python ]; then
    PY=/tmp/drill-venv/bin/python
  else
    echo "错误：找不到带 Flask 的 Python。请先 pip install -r requirements.txt，或设置 DRILL_PYTHON。" >&2
    exit 2
  fi
fi
echo "使用 Python：$PY ($("$PY" --version 2>&1))"

echo
echo "================ 1/2 单元与集成测试 ================"
"$PY" -m unittest tests.test_workflow -v

echo
echo "================ 2/2 进程中断-重启 HTTP E2E ================"
"$PY" scripts/e2e_restart.py

echo
echo "全部本地核对通过 ✅"
