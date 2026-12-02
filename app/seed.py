"""内置合成样例。

场景设计（金额单位：整数分；张数为整数；每张票息 400 分 = 4.00 元）
------------------------------------------------------------------
8 个账户、6 笔冻结前录入的含息成交：

- T01  A(甲) → B(乙) 100 张：样例加载时即「冻结前已报过户」，
  冻结名册中 B 增加 100 张、A 减少 100 张，不产生补息。
- T02  A → C(丙) 50 张：冻结时未过户 → A 补 C 20,000 分；
  冻结后再报过户（跨登记过户），名册/补息不变。
- T03  C → B 30 张：冻结时未过户 → C 补 B 12,000 分。
  T02+T03 使 {A,C,B} 构成带间接往来的 G1，净额：A 净付 20,000，
  C 净收 8,000，B 净收 12,000；A 备付款充足，G1 可直接办结。
- T04  D(丁) → E(戊) 100 张：D 补 E 40,000。
- T05  E → F(己) 60 张：E 补 F 24,000。
  构成链式 G2 {D,E,F}：D 净付 40,000；E 净收 16,000；F 净收 24,000，款足。
- T06  G(庚) → H(辛) 80 张：G 补 H 32,000；G 备付款仅 5,000，
  缺款 27,000 → G3 整组待付；给 G 补款 27,000 后续办即结清。

冻结名册票息合计 1,380,000 分；补息合计 128,000 分。
"""

from __future__ import annotations

from . import domain

COUPON_CENTS = 400


def load_sample(conn) -> dict:
    """重置账套并载入合成样例（停留在 setup 阶段，T01 已冻结前过户）。"""
    domain.reset_database(conn)
    domain.set_meta(conn, "phase", "setup")
    domain.set_meta(conn, "coupon_per_bond_cents", str(COUPON_CENTS))
    domain.log_event(
        conn,
        "seed",
        "已载入内置合成样例：8 户、6 笔含息成交（T01 已在冻结前过户；"
        "G3 含缺款户 G，可演练补款续办与中断重办）",
    )

    accounts = {
        "A": domain.add_account(conn, "A", "甲 · 清源证券", 1000, 120_000),
        "B": domain.add_account(conn, "B", "乙 · 澜石基金", 500, 60_000),
        "C": domain.add_account(conn, "C", "丙 · 衡安银行", 200, 30_000),
        "D": domain.add_account(conn, "D", "丁 · 远桥保险", 800, 200_000),
        "E": domain.add_account(conn, "E", "戊 · 宁和资管", 300, 40_000),
        "F": domain.add_account(conn, "F", "己 · 盛元信托", 100, 60_000),
        "G": domain.add_account(conn, "G", "庚 · 同泰私募", 400, 5_000),
        "H": domain.add_account(conn, "H", "辛 · 嘉禾理财", 150, 90_000),
    }

    trades = {}
    # T01：冻结前已过户
    trades["T01"] = domain.add_trade(
        conn, "T01", accounts["B"], accounts["A"], 100
    )
    domain.report_transfer(conn, trades["T01"], note="合成样例：冻结前逐笔过户")

    # T02/T03：G1 链式间接补息；T02 留给冻结后做跨登记过户演练
    trades["T02"] = domain.add_trade(
        conn, "T02", accounts["C"], accounts["A"], 50
    )
    trades["T03"] = domain.add_trade(
        conn, "T03", accounts["B"], accounts["C"], 30
    )
    # T04/T05：G2 链式
    trades["T04"] = domain.add_trade(
        conn, "T04", accounts["E"], accounts["D"], 100
    )
    trades["T05"] = domain.add_trade(
        conn, "T05", accounts["F"], accounts["E"], 60
    )
    # T06：G3 缺款
    trades["T06"] = domain.add_trade(
        conn, "T06", accounts["H"], accounts["G"], 80
    )

    return {"accounts": accounts, "trades": trades, "coupon_cents": COUPON_CENTS}
