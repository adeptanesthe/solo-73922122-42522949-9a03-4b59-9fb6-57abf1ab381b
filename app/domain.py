"""演练核心领域逻辑：建账、成交/过户、冻结核算、补息分组与净额结算。

业务规则（与题目逐条对应）
--------------------------
1. 金额全部为整数分；张数为整数。
2. 冻结付息名册前可录入含息成交、可逐笔报过户；冻结后仍可逐笔报过户。
3. 冻结时按「已报过户后的实有持仓」定格名册并核算发行票息
   （票息 = 名册持仓 × 每张票息）。
4. 冻结时仍未过户的成交，按 成交张数 × 每张票息 生成卖方→买方补息。
5. 补息往来图上的连通分量（直接或间接往来）构成一个结算组；
   组内按户轧差，净付款户付出、净收款户收入，同时收付备付款。
6. 组内任一净付款户备付款不足，则整组保持待付并记录缺款；
   其他组不受影响、照常结算。补款后可续办。
7. 每个组的结算在单个 SQLite 事务内完成；组状态持久化，
   进程中断/重启后只处理未结清组，已结清组幂等跳过、只付一次。
8. 冻结之后再报过户，只更新过户流水与当前持仓，不改变名册、票息与补息。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

from . import db as dbmod


class DrillError(Exception):
    """业务校验错误（可直接展示给操作者）。"""


class SettlementInterrupted(DrillError):
    """演练用：批次在指定数量的组结清后主动中止（进度已逐组落账）。"""

    def __init__(self, message: str, results: Optional[list[dict[str, Any]]] = None):
        super().__init__(message)
        self.results = results or []


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def now_ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_INT_RE = re.compile(r"^\d+$")


def parse_int(value: Any, field: str, *, minimum: int = 0) -> int:
    """把表单值解析为非负整数；拒绝小数、负数、空白与非数字。"""
    if value is None:
        raise DrillError(f"{field}不能为空")
    text = str(value).strip()
    if not text:
        raise DrillError(f"{field}不能为空")
    if not _INT_RE.match(text):
        raise DrillError(f"{field}必须是整数（金额单位为分、持仓单位为张），收到：{text!r}")
    number = int(text)
    if number < minimum:
        raise DrillError(f"{field}不能小于 {minimum}")
    return number


def yuan(cents: int) -> str:
    """整数分 -> 元字符串（仅用于展示）。"""
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def log_event(conn, kind: str, message: str) -> None:
    conn.execute(
        "INSERT INTO event_log(ts, kind, message) VALUES (?, ?, ?)",
        (now_ts(), kind, message),
    )


def get_meta(conn, key: str, default: Optional[str] = None) -> Optional[str]:
    row = conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
    return row["v"] if row else default


def set_meta(conn, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO meta(k, v) VALUES (?, ?) "
        "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
        (key, str(value)),
    )


def get_account(conn, account_id: int):
    row = conn.execute("SELECT * FROM account WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        raise DrillError(f"账户 #{account_id} 不存在")
    return row


def holding_deltas(conn) -> dict[int, int]:
    """各账户因「已报过户」成交产生的张数净变动（买方 +、卖方 -）。"""
    rows = conn.execute(
        """
        SELECT buyer_id AS aid, qty AS q FROM trade WHERE status = 'transferred'
        UNION ALL
        SELECT seller_id AS aid, -qty AS q FROM trade WHERE status = 'transferred'
        """
    ).fetchall()
    result: dict[int, int] = {}
    for row in rows:
        result[row["aid"]] = result.get(row["aid"], 0) + int(row["q"])
    return result


# ---------------------------------------------------------------------------
# 账套维护
# ---------------------------------------------------------------------------

def reset_database(conn) -> None:
    """清空全部业务数据并重建空账套（保留连接）。"""
    dbmod.reset_schema(conn)
    set_meta(conn, "phase", "setup")
    set_meta(conn, "coupon_per_bond_cents", "400")
    set_meta(conn, "frozen_at", "")
    log_event(conn, "reset", "账套已清空并重建（空演练账套）")


def save_coupon(conn, coupon_cents: Any) -> int:
    if get_meta(conn, "phase") == "frozen":
        raise DrillError("名册已冻结，每张票息已定格，不能再修改")
    coupon = parse_int(coupon_cents, "每张票息", minimum=1)
    set_meta(conn, "coupon_per_bond_cents", coupon)
    log_event(conn, "params", f"设置每张票息 {coupon} 分/张（{yuan(coupon)} 元/张）")
    return coupon


def add_account(conn, code: str, name: str, opening_qty: Any, provision_cents: Any) -> int:
    code = (code or "").strip()
    name = (name or "").strip()
    if not code:
        raise DrillError("账户代码必填（如 A）")
    if not name:
        raise DrillError("账户名称必填")
    opening = parse_int(opening_qty, "期初持仓", minimum=0)
    provision = parse_int(provision_cents, "备付款", minimum=0)
    if conn.execute("SELECT 1 FROM account WHERE code = ?", (code,)).fetchone():
        raise DrillError(f"账户代码 {code} 已存在")
    ts = now_ts()
    cur = conn.execute(
        "INSERT INTO account(code, name, opening_holding, provision_cents, topup_cents, created_at) "
        "VALUES (?, ?, ?, ?, 0, ?)",
        (code, name, opening, provision, ts),
    )
    account_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO cash_movement(account_id, kind, delta_cents, balance_after_cents, ref, created_at) "
        "VALUES (?, 'init_provision', ?, ?, '期初备付款', ?)",
        (account_id, provision, provision, ts),
    )
    log_event(
        conn,
        "account",
        f"新增账户 {code} {name}：期初持仓 {opening} 张，备付款 {provision} 分（{yuan(provision)} 元）",
    )
    return account_id


def update_account_setup(conn, account_id: int, opening_qty: Any, provision_cents: Any) -> None:
    """冻结前可直接修改期初持仓与初始备付款（留调整流水）。"""
    if get_meta(conn, "phase") == "frozen":
        raise DrillError("名册已冻结，期初持仓与初始备付款锁定；增加备付款请使用「补款」")
    acc = get_account(conn, account_id)
    opening = parse_int(opening_qty, "期初持仓", minimum=0)
    provision = parse_int(provision_cents, "备付款", minimum=0)
    ts = now_ts()
    conn.execute("UPDATE account SET opening_holding = ? WHERE id = ?", (opening, account_id))
    delta = provision - int(acc["provision_cents"])
    conn.execute(
        "UPDATE account SET provision_cents = ? WHERE id = ?", (provision, account_id)
    )
    conn.execute(
        "INSERT INTO cash_movement(account_id, kind, delta_cents, balance_after_cents, ref, created_at) "
        "VALUES (?, 'init_provision', ?, ?, '冻结前调整备付款', ?)",
        (account_id, delta, provision, ts),
    )
    log_event(
        conn,
        "account",
        f"账户 {acc['code']} 期初参数调整：期初 {opening} 张，备付款 {provision} 分",
    )


def topup(conn, account_id: int, amount_cents: Any) -> int:
    """补款：增加账户备付款余额（任何阶段均可，主要用于缺款后续办）。"""
    acc = get_account(conn, account_id)
    amount = parse_int(amount_cents, "补款金额", minimum=1)
    ts = now_ts()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT provision_cents FROM account WHERE id = ?", (account_id,)
        ).fetchone()
        new_balance = int(row["provision_cents"]) + amount
        conn.execute(
            "UPDATE account SET provision_cents = ?, topup_cents = topup_cents + ? WHERE id = ?",
            (new_balance, amount, account_id),
        )
        conn.execute(
            "INSERT INTO cash_movement(account_id, kind, delta_cents, balance_after_cents, ref, created_at) "
            "VALUES (?, 'topup', ?, ?, '缺款补款', ?)",
            (account_id, amount, new_balance, ts),
        )
        log_event(
            conn,
            "topup",
            f"账户 {acc['code']} 补款 {amount} 分（{yuan(amount)} 元），"
            f"备付款余额 {new_balance} 分",
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return new_balance


# ---------------------------------------------------------------------------
# 成交与逐笔过户
# ---------------------------------------------------------------------------

def add_trade(conn, ref: str, buyer_id: Any, seller_id: Any, qty: Any) -> int:
    if get_meta(conn, "phase") == "frozen":
        raise DrillError("付息名册已冻结，不能再录入本付息周期的含息成交（可开始新一轮演练）")
    ref = (ref or "").strip()
    if not ref:
        raise DrillError("成交编号必填（如 T07）")
    buyer_id = parse_int(buyer_id, "买方账户", minimum=1)
    seller_id = parse_int(seller_id, "卖方账户", minimum=1)
    qty = parse_int(qty, "成交张数", minimum=1)
    if buyer_id == seller_id:
        raise DrillError("买方与卖方不能是同一账户")
    get_account(conn, buyer_id)
    get_account(conn, seller_id)
    if conn.execute("SELECT 1 FROM trade WHERE ref = ?", (ref,)).fetchone():
        raise DrillError(f"成交编号 {ref} 已存在")
    ts = now_ts()
    cur = conn.execute(
        "INSERT INTO trade(ref, buyer_id, seller_id, qty, status, created_at) "
        "VALUES (?, ?, ?, ?, 'recorded', ?)",
        (ref, buyer_id, seller_id, qty, ts),
    )
    trade_id = int(cur.lastrowid)
    buyer = conn.execute("SELECT code FROM account WHERE id=?", (buyer_id,)).fetchone()["code"]
    seller = conn.execute("SELECT code FROM account WHERE id=?", (seller_id,)).fetchone()["code"]
    log_event(conn, "trade", f"录入含息成交 {ref}：{seller} → {buyer}，{qty} 张（尚未过户）")
    return trade_id


def report_transfer(conn, trade_id: int, note: str = "") -> dict[str, Any]:
    """对一笔成交逐笔报过户。冻结前/后均可办理，阶段自动判定。"""
    trade = conn.execute("SELECT * FROM trade WHERE id = ?", (trade_id,)).fetchone()
    if trade is None:
        raise DrillError(f"成交 #{trade_id} 不存在")
    if trade["status"] == "transferred":
        raise DrillError(f"成交 {trade['ref']} 已报过户，不能重复办理")
    phase = "before_freeze" if get_meta(conn, "phase") == "setup" else "after_freeze"
    ts = now_ts()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE trade SET status = 'transferred', transferred_at = ?, transfer_phase = ? WHERE id = ?",
            (ts, phase, trade_id),
        )
        conn.execute(
            "INSERT INTO transfer_log(trade_id, reported_at, phase, note) VALUES (?, ?, ?, ?)",
            (trade_id, ts, phase, note or None),
        )
        log_event(
            conn,
            "transfer",
            f"成交 {trade['ref']} 逐笔报过户：{trade['qty']} 张，"
            f"{'冻结前过户（计入冻结名册实有持仓）' if phase == 'before_freeze' else '冻结后跨登记过户（名册与补息照旧）'}",
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"trade_id": trade_id, "ref": trade["ref"], "phase": phase, "at": ts}


# ---------------------------------------------------------------------------
# 冻结：名册票息核算 + 补息生成 + 连通分组
# ---------------------------------------------------------------------------

def _union_components(account_ids: list[int], edges: list[dict[str, Any]]) -> list[list[int]]:
    parent = {aid: aid for aid in account_ids}

    def find(x: int) -> int:
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != x:
            nxt = parent[x]
            parent[x] = root
            x = nxt
        return root

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    involved: set[int] = set()
    for edge in edges:
        union(edge["payer"], edge["payee"])
        involved.add(edge["payer"])
        involved.add(edge["payee"])

    components: dict[int, list[int]] = {}
    for aid in involved:
        components.setdefault(find(aid), []).append(aid)
    return sorted(components.values(), key=lambda members: min(members))


def freeze(conn, coupon_cents: Any = None) -> dict[str, Any]:
    """冻结付息名册并完成本轮补息核算与分组。幂等保护：已冻结则报错。"""
    if get_meta(conn, "phase") == "frozen":
        raise DrillError("付息名册已冻结，请勿重复冻结")
    if coupon_cents is not None and str(coupon_cents).strip() != "":
        coupon = parse_int(coupon_cents, "每张票息", minimum=1)
        set_meta(conn, "coupon_per_bond_cents", coupon)
    coupon = int(get_meta(conn, "coupon_per_bond_cents", "0") or 0)
    if coupon <= 0:
        raise DrillError("请先填写每张票息（正整数分/张），再冻结名册")

    accounts = conn.execute("SELECT * FROM account ORDER BY id").fetchall()
    if not accounts:
        raise DrillError("账套内还没有账户，请先添加账户")

    deltas = holding_deltas(conn)
    registered: dict[int, int] = {}
    for acc in accounts:
        holding = int(acc["opening_holding"]) + int(deltas.get(acc["id"], 0))
        if holding < 0:
            raise DrillError(
                f"账户 {acc['code']} 冻结时实有持仓为 {holding} 张（过户张数超过期初持仓），"
                "请核对过户记录后再冻结"
            )
        registered[acc["id"]] = holding

    pending_trades = conn.execute(
        "SELECT * FROM trade WHERE status = 'recorded' ORDER BY id"
    ).fetchall()
    edges: list[dict[str, Any]] = []
    for trade in pending_trades:
        amount = int(trade["qty"]) * coupon
        edges.append(
            {
                "trade_id": int(trade["id"]),
                "ref": trade["ref"],
                "payer": int(trade["seller_id"]),
                "payee": int(trade["buyer_id"]),
                "qty": int(trade["qty"]),
                "amount": amount,
            }
        )

    ts = now_ts()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 1) 定格付息名册，按实有持仓核算发行票息
        for acc in accounts:
            holding = registered[acc["id"]]
            conn.execute(
                "INSERT INTO coupon_entitlement(account_id, registered_holding, "
                "coupon_per_bond_cents, coupon_cents) VALUES (?, ?, ?, ?)",
                (acc["id"], holding, coupon, holding * coupon),
            )

        # 所有成交快照票息单价；已过户成交不产生补息
        conn.execute("UPDATE trade SET coupon_per_bond_cents = ?", (coupon,))
        conn.execute(
            "UPDATE trade SET makeup_status = 'none', makeup_cents = 0 WHERE status = 'transferred'"
        )

        # 2) 补息往来图连通分量分组（直接/间接往来同组）
        components = _union_components([a["id"] for a in accounts], edges)

        # 先把每个账户映射到分量序号，并按分量汇总毛应收/应付
        comp_index: dict[int, int] = {}
        for idx, members in enumerate(components):
            for aid in members:
                comp_index[aid] = idx
        aggregated: list[tuple[list[int], dict[int, int], dict[int, int]]] = []
        for idx, members in enumerate(components):
            gross_pay = {aid: 0 for aid in members}
            gross_recv = {aid: 0 for aid in members}
            for edge in edges:
                if comp_index[edge["payer"]] == idx:
                    gross_pay[edge["payer"]] += edge["amount"]
                    gross_recv[edge["payee"]] += edge["amount"]
            aggregated.append((members, gross_pay, gross_recv))

        group_of_account: dict[int, int] = {}
        group_summary: list[dict[str, Any]] = []

        for index, (members, gross_pay, gross_recv) in enumerate(aggregated, start=1):
            label = f"G{index}"
            cur = conn.execute(
                "INSERT INTO settlement_group(label, status, created_at) VALUES (?, 'pending', ?)",
                (label, ts),
            )
            group_id = int(cur.lastrowid)
            for aid in members:
                group_of_account[aid] = group_id

            for aid in members:
                net = gross_pay[aid] - gross_recv[aid]
                conn.execute(
                    "INSERT INTO group_account(group_id, account_id, gross_pay_cents, "
                    "gross_receive_cents, net_cents, shortfall_cents) VALUES (?, ?, ?, ?, ?, 0)",
                    (group_id, aid, gross_pay[aid], gross_recv[aid], net),
                )
            group_summary.append(
                {"group_id": group_id, "label": label, "members": list(members)}
            )

        # 3) 逐笔生成补息义务并挂到组
        for edge in edges:
            group_id = group_of_account[edge["payer"]]
            conn.execute(
                "INSERT INTO makeup_item(trade_id, group_id, payer_id, payee_id, qty, "
                "amount_cents, status) VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                (
                    edge["trade_id"],
                    group_id,
                    edge["payer"],
                    edge["payee"],
                    edge["qty"],
                    edge["amount"],
                ),
            )
            conn.execute(
                "UPDATE trade SET makeup_cents = ?, makeup_status = 'pending', group_id = ? "
                "WHERE id = ?",
                (edge["amount"], group_id, edge["trade_id"]),
            )

        set_meta(conn, "phase", "frozen")
        set_meta(conn, "frozen_at", ts)
        coupon_total = sum(h * coupon for h in registered.values())
        makeup_total = sum(e["amount"] for e in edges)
        log_event(
            conn,
            "freeze",
            f"冻结付息名册（每张票息 {coupon} 分）：{len(accounts)} 户名册持仓合计 "
            f"{sum(registered.values())} 张，核算票息 {coupon_total} 分；"
            f"{len(edges)} 笔未过户成交生成补息合计 {makeup_total} 分，"
            f"划分 {len(components)} 个结算组",
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return {
        "coupon_per_bond_cents": coupon,
        "registered_holding": registered,
        "coupon_total_cents": sum(registered.values()) * coupon,
        "makeup_total_cents": sum(e["amount"] for e in edges),
        "pending_transfer_trades": len(edges),
        "groups": group_summary,
        "frozen_at": ts,
    }


# ---------------------------------------------------------------------------
# 组净额结算（可中断、可续办、幂等）
# ---------------------------------------------------------------------------

def evaluate_group(conn, group_id: int):
    """返回 (组内账户行列表, {账户id: 缺款分})。缺款只针对净付款户。"""
    members = conn.execute(
        """
        SELECT ga.*, a.code AS account_code, a.name AS account_name,
               a.provision_cents AS provision_cents
        FROM group_account ga
        JOIN account a ON a.id = ga.account_id
        WHERE ga.group_id = ?
        ORDER BY a.id
        """,
        (group_id,),
    ).fetchall()
    shortfalls: dict[int, int] = {}
    for member in members:
        if int(member["net_cents"]) > 0:
            need = int(member["net_cents"])
            available = int(member["provision_cents"])
            if available < need:
                shortfalls[int(member["account_id"])] = need - available
    return members, shortfalls


def settle_group(conn, group_id: int) -> dict[str, Any]:
    """结算单个组（一个事务）。

    - 已结清组直接跳过（幂等，只付一次）；
    - 任一净付款户缺款：整组置为 short、记录各户缺款，不发生任何资金变动；
    - 款足：按户净额同时收付备付款，写结算单/分录/资金流水，补息置结清。
    """
    group = conn.execute(
        "SELECT * FROM settlement_group WHERE id = ?", (group_id,)
    ).fetchone()
    if group is None:
        raise DrillError(f"结算组 #{group_id} 不存在")
    if group["status"] == "settled":
        return {
            "group_id": group_id,
            "label": group["label"],
            "settled": True,
            "skipped": True,
        }

    ts = now_ts()
    conn.execute("BEGIN IMMEDIATE")
    try:
        members, shortfalls = evaluate_group(conn, group_id)

        if shortfalls:
            for member in members:
                gap = shortfalls.get(int(member["account_id"]), 0)
                conn.execute(
                    "UPDATE group_account SET shortfall_cents = ? "
                    "WHERE group_id = ? AND account_id = ?",
                    (gap, group_id, member["account_id"]),
                )
            conn.execute(
                "UPDATE settlement_group SET status = 'short' WHERE id = ?", (group_id,)
            )
            codes = ", ".join(
                conn.execute("SELECT code FROM account WHERE id=?", (aid,)).fetchone()["code"]
                + f"缺 {gap} 分"
                for aid, gap in sorted(shortfalls.items())
            )
            log_event(
                conn,
                "settle-blocked",
                f"结算组 {group['label']} 整组待付：净付款户缺款（{codes}）；"
                "补款后可续办，其他组不受影响",
            )
            conn.execute("COMMIT")
            return {
                "group_id": group_id,
                "label": group["label"],
                "settled": False,
                "shortfalls": shortfalls,
            }

        cur = conn.execute(
            "INSERT INTO settlement(group_id, created_at, note) VALUES (?, ?, ?)",
            (group_id, ts, "组内按户净额同时收付备付款"),
        )
        settlement_id = int(cur.lastrowid)
        lines: list[dict[str, Any]] = []
        for member in members:
            account_id = int(member["account_id"])
            delta = -int(member["net_cents"])  # 净付款 net>0 => delta<0
            balance_after = int(member["provision_cents"]) + delta
            if balance_after < 0:  # 防御：理论上 evaluate 已保证
                raise DrillError(
                    f"账户 {member['account_code']} 备付款不足，结算中止（不应到达此处）"
                )
            conn.execute(
                "UPDATE account SET provision_cents = ? WHERE id = ?",
                (balance_after, account_id),
            )
            conn.execute(
                "INSERT INTO settlement_line(settlement_id, account_id, delta_cents, "
                "balance_after_cents) VALUES (?, ?, ?, ?)",
                (settlement_id, account_id, delta, balance_after),
            )
            conn.execute(
                "INSERT INTO cash_movement(account_id, kind, delta_cents, "
                "balance_after_cents, ref, created_at) VALUES (?, 'settle_net', ?, ?, ?, ?)",
                (account_id, delta, balance_after, f"{group['label']}/S{settlement_id}", ts),
            )
            lines.append(
                {
                    "account_id": account_id,
                    "account_code": member["account_code"],
                    "delta_cents": delta,
                    "balance_after_cents": balance_after,
                }
            )

        conn.execute(
            "UPDATE makeup_item SET status = 'settled', settlement_id = ? "
            "WHERE group_id = ? AND status = 'pending'",
            (settlement_id, group_id),
        )
        conn.execute(
            "UPDATE trade SET makeup_status = 'settled' "
            "WHERE group_id = ? AND makeup_status = 'pending'",
            (group_id,),
        )
        conn.execute(
            "UPDATE settlement_group SET status = 'settled', settled_at = ? WHERE id = ?",
            (ts, group_id),
        )
        log_event(
            conn,
            "settle",
            f"结算组 {group['label']} 已按户净额同时收付（结算单 S{settlement_id}），"
            f"涉及 {len(lines)} 户，补息义务全部结清",
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return {
        "group_id": group_id,
        "label": group["label"],
        "settled": True,
        "skipped": False,
        "settlement_id": settlement_id,
        "lines": lines,
    }


def run_all(conn, fault_after: Optional[int] = None) -> list[dict[str, Any]]:
    """逐组办理所有未结清组。

    ``fault_after`` 仅用于演练中断：在累计结清该数量的组后主动抛出
    :class:`SettlementInterrupted`（此前各组均已独立提交落账）。
    不传则一次办完。重复调用安全：已结清组不会再次付款。
    """
    groups = conn.execute(
        "SELECT id, label FROM settlement_group WHERE status != 'settled' ORDER BY id"
    ).fetchall()
    results: list[dict[str, Any]] = []
    settled_count = 0
    for group in groups:
        result = settle_group(conn, int(group["id"]))
        results.append(result)
        if result.get("settled") and not result.get("skipped"):
            settled_count += 1
        if fault_after is not None and settled_count >= int(fault_after):
            log_event(
                conn,
                "interrupt",
                f"办理中断演练：{group['label']} 结清后批次停止，"
                f"本轮已结清 {settled_count} 组，剩余组保持待付，可重启后续办",
            )
            raise SettlementInterrupted(
                f"模拟办理中断：已结清 {settled_count} 个组（最后结清 {group['label']}）；"
                "进度已逐组落账，重启或点击「逐组办理 / 续办」即可继续，已结清组只付一次。",
                results=results,
            )
    return results


# ---------------------------------------------------------------------------
# 看板视图模型（同时供网页与 /api/state、CLI status 使用）
# ---------------------------------------------------------------------------

def dashboard(conn) -> dict[str, Any]:
    meta = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta")}
    phase = meta.get("phase", "setup")
    coupon = int(meta.get("coupon_per_bond_cents", "0") or 0)

    deltas = holding_deltas(conn)
    entitlements = {
        r["account_id"]: dict(r) for r in conn.execute("SELECT * FROM coupon_entitlement")
    }
    makeup_pay = {
        r["aid"]: int(r["v"])
        for r in conn.execute("SELECT payer_id AS aid, SUM(amount_cents) AS v FROM makeup_item GROUP BY payer_id")
    }
    makeup_recv = {
        r["aid"]: int(r["v"])
        for r in conn.execute("SELECT payee_id AS aid, SUM(amount_cents) AS v FROM makeup_item GROUP BY payee_id")
    }

    accounts: list[dict[str, Any]] = []
    for row in conn.execute("SELECT * FROM account ORDER BY id"):
        acc = dict(row)
        acc["transfer_delta"] = int(deltas.get(acc["id"], 0))
        acc["current_holding"] = int(acc["opening_holding"]) + acc["transfer_delta"]
        ent = entitlements.get(acc["id"])
        acc["entitlement"] = ent
        acc["coupon_cents"] = int(ent["coupon_cents"]) if ent else 0
        acc["registered_holding"] = int(ent["registered_holding"]) if ent else None
        acc["makeup_pay_cents"] = makeup_pay.get(acc["id"], 0)
        acc["makeup_recv_cents"] = makeup_recv.get(acc["id"], 0)
        accounts.append(acc)

    trades = [
        dict(r)
        for r in conn.execute(
            """
            SELECT t.*,
                   b.code AS buyer_code, b.name AS buyer_name,
                   s.code AS seller_code, s.name AS seller_name,
                   g.label AS group_label
            FROM trade t
            JOIN account b ON b.id = t.buyer_id
            JOIN account s ON s.id = t.seller_id
            LEFT JOIN settlement_group g ON g.id = t.group_id
            ORDER BY t.id
            """
        )
    ]

    groups: list[dict[str, Any]] = []
    net_by_account: dict[int, int] = {}
    short_by_account: dict[int, int] = {}
    for grow in conn.execute("SELECT * FROM settlement_group ORDER BY id"):
        group = dict(grow)
        members = [
            dict(r)
            for r in conn.execute(
                """
                SELECT ga.*, a.code AS account_code, a.name AS account_name,
                       a.provision_cents AS provision_cents
                FROM group_account ga
                JOIN account a ON a.id = ga.account_id
                WHERE ga.group_id = ?
                ORDER BY a.id
                """,
                (group["id"],),
            )
        ]
        # 实时缺款预判：仅对未结清组，按当前备付款与冻结净额计算；
        # 已结清组的净额已实际收付，不再用历史净额回看。
        live_short_total = 0
        for member in members:
            live_gap = 0
            if group["status"] != "settled" and int(member["net_cents"]) > 0:
                live_gap = max(
                    0, int(member["net_cents"]) - int(member["provision_cents"])
                )
            member["live_shortfall_cents"] = live_gap
            live_short_total += live_gap
            if live_gap > 0:
                short_by_account[int(member["account_id"])] = live_gap
        group["members"] = members
        group["short_total_cents"] = sum(int(m["shortfall_cents"]) for m in members)
        group["live_short_total_cents"] = live_short_total
        group["gross_total_cents"] = sum(int(m["gross_pay_cents"]) for m in members)
        groups.append(group)
        for member in members:
            net_by_account[int(member["account_id"])] = int(member["net_cents"])

    settlements = [
        dict(r)
        for r in conn.execute(
            """
            SELECT s.*, g.label AS group_label
            FROM settlement s JOIN settlement_group g ON g.id = s.group_id
            ORDER BY s.id
            """
        )
    ]
    settlement_by_group = {int(s["group_id"]): s for s in settlements}
    lines = [
        dict(r)
        for r in conn.execute(
            """
            SELECT l.*, g.label AS group_label, s.id AS settlement_pk,
                   a.code AS account_code, a.name AS account_name
            FROM settlement_line l
            JOIN settlement s ON s.id = l.settlement_id
            JOIN settlement_group g ON g.id = s.group_id
            JOIN account a ON a.id = l.account_id
            ORDER BY l.id
            """
        )
    ]
    movements = [
        dict(r)
        for r in conn.execute(
            """
            SELECT m.*, a.code AS account_code, a.name AS account_name
            FROM cash_movement m JOIN account a ON a.id = m.account_id
            ORDER BY m.id DESC LIMIT 100
            """
        )
    ]
    events = [dict(r) for r in conn.execute("SELECT * FROM event_log ORDER BY id DESC LIMIT 50")]

    stats = {
        "account_count": len(accounts),
        "trade_count": len(trades),
        "transferred_count": sum(1 for t in trades if t["status"] == "transferred"),
        "pending_transfer_count": sum(1 for t in trades if t["status"] == "recorded"),
        "group_count": len(groups),
        "settled_group_count": sum(1 for g in groups if g["status"] == "settled"),
        "short_group_count": sum(1 for g in groups if g["status"] == "short"),
        "coupon_total_cents": sum(a["coupon_cents"] for a in accounts),
        "makeup_total_cents": sum(int(t["makeup_cents"]) for t in trades),
        "short_total_cents": sum(short_by_account.values()),
        "settlement_count": len(settlements),
    }

    return {
        "meta": meta,
        "phase": phase,
        "coupon": coupon,
        "accounts": accounts,
        "trades": trades,
        "groups": groups,
        "net_by_account": net_by_account,
        "short_by_account": short_by_account,
        "settlements": settlements,
        "settlement_by_group": settlement_by_group,
        "lines": lines,
        "movements": movements,
        "events": events,
        "stats": stats,
    }
