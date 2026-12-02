"""命令行演练/运维入口。

示例
----
python -m app.cli init                 # 建表
python -m app.cli seed                 # 重置并载入合成样例
python -m app.cli freeze --coupon 400  # 冻结名册并核算
python -m app.cli settle --fault-after 1   # 办理并在第 1 组结清后模拟中断（退出码 3）
python -m app.cli settle               # 重启后续办（幂等）
python -m app.cli topup G 27000        # 给 G 补款 27000 分
python -m app.cli transfer T02         # 按成交编号逐笔报过户
python -m app.cli status              # 打印完整看板 JSON
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import db as dbmod
from . import domain, seed

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "drill.db"


def _db_path() -> str:
    return os.environ.get("DRILL_DB", str(DEFAULT_DB_PATH))


def _open_db():
    conn = dbmod.connect(_db_path())
    dbmod.init_schema(conn)
    return conn


def _find_account(conn, code: str):
    row = conn.execute("SELECT * FROM account WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise SystemExit(f"账户代码 {code} 不存在")
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="债券补息演练台 CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="创建/校验表结构")
    sub.add_parser("seed", help="重置账套并载入内置合成样例")
    sub.add_parser("reset", help="清空账套")
    sub.add_parser("count-accounts", help="打印账户数（容器入口判断是否需要播种）")

    p_freeze = sub.add_parser("freeze", help="冻结付息名册并核算补息分组")
    p_freeze.add_argument("--coupon", type=int, default=None, help="每张票息（整数分）")

    p_transfer = sub.add_parser("transfer", help="按成交编号报过户")
    p_transfer.add_argument("ref")

    p_topup = sub.add_parser("topup", help="按账户代码补款")
    p_topup.add_argument("code")
    p_topup.add_argument("amount_cents", type=int)

    p_settle = sub.add_parser("settle", help="逐组办理净额结算")
    p_settle.add_argument("--fault-after", type=int, default=None, help="结清 N 组后模拟中断")

    sub.add_parser("status", help="输出看板 JSON")

    args = parser.parse_args(argv)
    conn = _open_db()

    if args.cmd == "init":
        print(f"schema ready: {_db_path()}")
        return 0

    if args.cmd == "seed":
        seed.load_sample(conn)
        print(f"sample loaded into {_db_path()}")
        return 0

    if args.cmd == "reset":
        domain.reset_database(conn)
        print("database reset")
        return 0

    if args.cmd == "count-accounts":
        print(dbmod.table_count(conn, "account"))
        return 0

    if args.cmd == "freeze":
        result = domain.freeze(conn, args.coupon)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.cmd == "transfer":
        row = conn.execute("SELECT id FROM trade WHERE ref = ?", (args.ref,)).fetchone()
        if row is None:
            print(f"成交 {args.ref} 不存在", file=sys.stderr)
            return 2
        result = domain.report_transfer(conn, int(row["id"]), note="CLI 报过户")
        print(json.dumps(result, ensure_ascii=False))
        return 0

    if args.cmd == "topup":
        acc = _find_account(conn, args.code)
        balance = domain.topup(conn, int(acc["id"]), args.amount_cents)
        print(f"account {args.code} new provision balance: {balance} cents")
        return 0

    if args.cmd == "settle":
        try:
            results = domain.run_all(conn, fault_after=args.fault_after)
        except domain.SettlementInterrupted as exc:
            print(f"INTERRUPTED: {exc}", file=sys.stderr)
            return 3
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.cmd == "status":
        print(json.dumps(domain.dashboard(conn), ensure_ascii=False, indent=2, default=str))
        return 0

    parser.error(f"未知命令 {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
