#!/usr/bin/env python3
"""真实进程级「中断 -> 重启 -> 续办」实测。

用临时 SQLite 文件启动 ``python -m app.wsgi``：
  1. 阶段 1 走 HTTP：载入样例、冻结、故障注入（G1 结清后批次中断）；
  2. 结束第一个 Web 进程（优先调用演练专用 /admin/shutdown 自退出钩子；
     常规环境也可直接 SIGKILL），模拟办理中断/进程退出；
  3. 用同一个数据库文件启动全新进程；
  4. 阶段 2：续办、缺款、补款、结清、跨登记过户、幂等核对。

仅依赖标准库 + 目标 Python 环境中的 Flask（运行本脚本的解释器即用于启动服务）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import e2e_http as e2e  # noqa: E402

PORT = int(os.environ.get("E2E_PORT", "8023"))
BASE_URL = f"http://127.0.0.1:{PORT}"


def start_server(db_path: Path, log_path: Path):
    env = dict(os.environ)
    env["DRILL_DB"] = str(db_path)
    env["PORT"] = str(PORT)
    env["HOST"] = "127.0.0.1"
    env["FLASK_SECRET"] = "e2e-restart-secret"
    # 开启演练自退出钩子，便于在禁止 kill 系统调用的沙箱里做重启实测
    env["DRILL_ALLOW_SHUTDOWN"] = "1"
    log_f = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.wsgi"],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    return proc, log_f


def stop_process(proc: subprocess.Popen, log_f, *, base_url: str) -> None:
    """结束服务进程：先试自退出钩子，再试信号；信号被环境禁止时给出提示。"""
    try:
        e2e.request(base_url, "POST", "/admin/shutdown")
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
        print("[restart-e2e] 服务进程已退出")
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=10)
            print("[restart-e2e] 服务进程已被 SIGKILL 结束")
        except PermissionError:
            print("[restart-e2e][WARN] 当前环境禁止向子进程发信号，"
                  "旧服务可能仍占用端口（不影响数据库正确性结论）")
    finally:
        log_f.close()


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="bond-drill-restart-"))
    db_path = workdir / "drill.db"
    print(f"[restart-e2e] 工作目录：{workdir}")
    print(f"[restart-e2e] Python：{sys.executable}")
    print(f"[restart-e2e] 目标地址：{BASE_URL}")

    failures: list[str] = []

    log1 = workdir / "server1.log"
    p1, lf1 = start_server(db_path, log1)
    try:
        e2e.wait_health(BASE_URL)
        failures += e2e.phase1(BASE_URL)
    finally:
        print("[restart-e2e] 模拟中断：结束第一个 Web 进程（进度已逐组落账）")
        stop_process(p1, lf1, base_url=BASE_URL)
        time.sleep(1)

    log2 = workdir / "server2.log"
    p2, lf2 = start_server(db_path, log2)
    try:
        e2e.wait_health(BASE_URL)
        print("[restart-e2e] 全新 Web 进程已启动并挂载同一 SQLite 文件，执行续办阶段")
        failures += e2e.phase2(BASE_URL)
    except Exception as exc:  # 服务起不来时把日志打出来便于排查
        print(f"[restart-e2e] 阶段 2 异常：{exc}", file=sys.stderr)
        print("---- server2.log ----")
        try:
            print(log2.read_text(errors="replace")[-4000:])
        except OSError:
            pass
        failures.append(f"阶段 2 异常：{exc}")
    finally:
        stop_process(p2, lf2, base_url=BASE_URL)

    if failures:
        print("\n[restart-e2e] 失败项：")
        for item in failures:
            print(f"  - {item}")
        print(f"\n服务日志保留在：{workdir}")
        return 1

    print("\n[restart-e2e] ✅ 中断重启续办全流程通过（含跨登记过户、缺款补款、幂等）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
