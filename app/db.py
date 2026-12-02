"""SQLite 连接与表结构。

金额一律使用整数「分」（INTEGER），持仓/成交张数使用整数（张）。
连接关闭自动提交事务的隐式行为，业务代码统一使用显式
``BEGIN IMMEDIATE`` / ``COMMIT``，保证每个结算组要么整组生效、
要么完全不生效，进程中断后可安全续办。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,              -- 账户代码，如 A
    name TEXT NOT NULL,                     -- 账户名称
    opening_holding INTEGER NOT NULL DEFAULT 0 CHECK (opening_holding >= 0),  -- 期初持仓（张）
    provision_cents INTEGER NOT NULL DEFAULT 0 CHECK (provision_cents >= 0),   -- 备付款余额（分）
    topup_cents INTEGER NOT NULL DEFAULT 0 CHECK (topup_cents >= 0),           -- 累计补款（分）
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trade (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT NOT NULL UNIQUE,               -- 成交编号，如 T01
    buyer_id INTEGER NOT NULL REFERENCES account(id),
    seller_id INTEGER NOT NULL REFERENCES account(id),
    qty INTEGER NOT NULL CHECK (qty > 0),   -- 成交张数
    status TEXT NOT NULL DEFAULT 'recorded'
        CHECK (status IN ('recorded', 'transferred')),
    created_at TEXT NOT NULL,
    transferred_at TEXT,
    transfer_phase TEXT CHECK (transfer_phase IN ('before_freeze', 'after_freeze')),
    coupon_per_bond_cents INTEGER,          -- 冻结时每张票息快照（分/张）
    makeup_cents INTEGER NOT NULL DEFAULT 0,-- 该笔成交对应的补息金额（分）
    makeup_status TEXT NOT NULL DEFAULT 'none'
        CHECK (makeup_status IN ('none', 'pending', 'settled')),
    group_id INTEGER REFERENCES settlement_group(id)
);

CREATE TABLE IF NOT EXISTS transfer_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER NOT NULL REFERENCES trade(id),
    reported_at TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('before_freeze', 'after_freeze')),
    note TEXT
);

-- 冻结时点的付息名册：按实有持仓核算的发行票息
CREATE TABLE IF NOT EXISTS coupon_entitlement (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL UNIQUE REFERENCES account(id),
    registered_holding INTEGER NOT NULL CHECK (registered_holding >= 0),
    coupon_per_bond_cents INTEGER NOT NULL,
    coupon_cents INTEGER NOT NULL CHECK (coupon_cents >= 0)
);

CREATE TABLE IF NOT EXISTS settlement_group (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL UNIQUE,             -- G1、G2 ...
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'short', 'settled')),
    created_at TEXT NOT NULL,
    settled_at TEXT
);

-- 组内每户的毛应付/毛应收与轧差净额（net > 0 为净付款户）
CREATE TABLE IF NOT EXISTS group_account (
    group_id INTEGER NOT NULL REFERENCES settlement_group(id),
    account_id INTEGER NOT NULL REFERENCES account(id),
    gross_pay_cents INTEGER NOT NULL DEFAULT 0,
    gross_receive_cents INTEGER NOT NULL DEFAULT 0,
    net_cents INTEGER NOT NULL,             -- = gross_pay - gross_receive
    shortfall_cents INTEGER NOT NULL DEFAULT 0 CHECK (shortfall_cents >= 0),
    PRIMARY KEY (group_id, account_id)
);

-- 补息义务：冻结时对「尚未过户」的成交逐笔生成（卖方 -> 买方）
CREATE TABLE IF NOT EXISTS makeup_item (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER NOT NULL UNIQUE REFERENCES trade(id),
    group_id INTEGER NOT NULL REFERENCES settlement_group(id),
    payer_id INTEGER NOT NULL REFERENCES account(id),   -- 卖方
    payee_id INTEGER NOT NULL REFERENCES account(id),    -- 买方
    qty INTEGER NOT NULL CHECK (qty > 0),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'settled')),
    settlement_id INTEGER
);

CREATE TABLE IF NOT EXISTS settlement (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL UNIQUE REFERENCES settlement_group(id),
    created_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS settlement_line (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_id INTEGER NOT NULL REFERENCES settlement(id),
    account_id INTEGER NOT NULL REFERENCES account(id),
    delta_cents INTEGER NOT NULL,           -- 负=备付款付出，正=收入，0=净额为零
    balance_after_cents INTEGER NOT NULL CHECK (balance_after_cents >= 0)
);

CREATE TABLE IF NOT EXISTS cash_movement (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES account(id),
    kind TEXT NOT NULL CHECK (kind IN ('init_provision', 'topup', 'settle_net')),
    delta_cents INTEGER NOT NULL,          -- 带符号变动
    balance_after_cents INTEGER NOT NULL CHECK (balance_after_cents >= 0),
    ref TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trade_buyer ON trade(buyer_id);
CREATE INDEX IF NOT EXISTS idx_trade_seller ON trade(seller_id);
CREATE INDEX IF NOT EXISTS idx_makeup_group ON makeup_item(group_id);
CREATE INDEX IF NOT EXISTS idx_line_settlement ON settlement_line(settlement_id);
CREATE INDEX IF NOT EXISTS idx_movement_account ON cash_movement(account_id);
"""

# 重置时按依赖逆序删除的表
DROP_ORDER = [
    "settlement_line",
    "settlement",
    "makeup_item",
    "group_account",
    "settlement_group",
    "transfer_log",
    "trade",
    "coupon_entitlement",
    "cash_movement",
    "event_log",
    "account",
    "meta",
]


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开一个 SQLite 连接（autocommit 模式，事务由业务层显式控制）。"""
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        # 某些文件系统不支持 WAL，退回默认 rollback journal
        pass
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def init_database(db_path: str | Path) -> None:
    conn = connect(db_path)
    try:
        init_schema(conn)
    finally:
        conn.close()


def reset_schema(conn: sqlite3.Connection) -> None:
    """删除全部业务表并重建空结构（保留连接）。"""
    conn.execute("PRAGMA foreign_keys=OFF")
    for table in DROP_ORDER:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.execute("PRAGMA foreign_keys=ON")
    init_schema(conn)


def table_count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"])
