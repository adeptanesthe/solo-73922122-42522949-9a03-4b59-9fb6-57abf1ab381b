#!/usr/bin/env python3
"""HTTP 端到端演练驱动（仅标准库），分两阶段：

phase1：载入样例 -> 冻结 -> 故障注入（第 1 组结清后中断）-> 核对落账进度。
phase2：（可选重启服务后）续办 -> G3 缺款 27000 -> 补款 -> 全部结清
        -> T02 跨登记过户 -> 核对名册/补息不变 -> 重复办理幂等。

用法：
    python scripts/e2e_http.py --base-url http://127.0.0.1:8000 --phase all
    python scripts/e2e_http.py --base-url http://127.0.0.1:8000 --phase phase1
    python scripts/e2e_http.py --base-url http://127.0.0.1:8000 --phase phase2
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

EXPECTED_FINAL_BALANCES = {
    "A": 100_000,
    "B": 72_000,
    "C": 38_000,
    "D": 160_000,
    "E": 56_000,
    "F": 84_000,
    "G": 0,
    "H": 122_000,
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any):  # 不自动跟随 302
        return None


def _opener():
    return urllib.request.build_opener(_NoRedirect)


def request(base: str, method: str, path: str, data: dict | None = None):
    url = base.rstrip("/") + path
    body = None
    headers = {}
    if data is not None:
        body = urllib.parse.urlencode({k: str(v) for k, v in data.items()}).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _opener().open(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def post(base: str, path: str, **data: Any) -> int:
    status, _ = request(base, "POST", path, data)
    if status not in (302, 303):
        raise AssertionError(f"POST {path} 期望 302/303，实际 {status}")
    return status


def get_state(base: str) -> dict:
    status, text = request(base, "GET", "/api/state")
    if status != 200:
        raise AssertionError(f"GET /api/state 失败：HTTP {status} {text[:200]}")
    return json.loads(text)


def wait_health(base: str, timeout: int = 90) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            status, _ = request(base, "GET", "/healthz")
            if status == 200:
                print(f"[health] {base} 就绪")
                return
        except Exception as exc:  # 服务尚未起来
            last = exc
        time.sleep(1)
    raise RuntimeError(f"服务在 {timeout}s 内未就绪：{last}")


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passes = 0

    def check(self, condition: bool, message: str) -> None:
        if condition:
            self.passes += 1
            print(f"  PASS  {message}")
        else:
            self.failures.append(message)
            print(f"  FAIL  {message}")

    def expect_eq(self, actual, expected, message: str) -> None:
        self.check(actual == expected, f"{message}（实际={actual!r}，期望={expected!r}）")


def _group_map(state: dict) -> dict[str, dict]:
    return {g["label"]: g for g in state["groups"]}


def _account_map(state: dict) -> dict[str, dict]:
    return {a["code"]: a for a in state["accounts"]}


def phase1(base: str) -> list[str]:
    print("\n=== 阶段 1：样例 -> 冻结 -> 故障中断（第 1 组结清后停）===")
    c = Checker()
    wait_health(base)

    post(base, "/admin/load-sample")
    s = get_state(base)
    c.expect_eq(s["phase"], "setup", "载入样例后处于未冻结阶段")
    c.expect_eq(s["stats"]["account_count"], 8, "样例 8 个账户")
    c.expect_eq(s["stats"]["trade_count"], 6, "样例 6 笔成交")
    c.expect_eq(s["stats"]["transferred_count"], 1, "T01 已在冻结前过户")
    t01 = next(t for t in s["trades"] if t["ref"] == "T01")
    c.expect_eq(t01["transfer_phase"], "before_freeze", "T01 为冻结前过户")

    post(base, "/freeze", coupon_cents=400)
    s = get_state(base)
    c.expect_eq(s["phase"], "frozen", "冻结成功")
    c.expect_eq(s["stats"]["coupon_total_cents"], 1_380_000, "名册票息合计 1,380,000 分")
    c.expect_eq(s["stats"]["makeup_total_cents"], 128_000, "补息合计 128,000 分")
    c.expect_eq(s["stats"]["group_count"], 3, "划分 3 个结算组")
    gm = _group_map(s)
    c.expect_eq(
        {m["account_code"]: m["net_cents"] for m in gm["G1"]["members"]},
        {"A": 20_000, "C": -8_000, "B": -12_000},
        "G1（A-C-B 间接链）户净额正确",
    )
    c.expect_eq(
        {m["account_code"]: m["net_cents"] for m in gm["G3"]["members"]},
        {"G": 32_000, "H": -32_000},
        "G3 户净额正确",
    )

    post(base, "/settle/run", fault_after=1)
    s = get_state(base)
    gm = _group_map(s)
    c.expect_eq(gm["G1"]["status"], "settled", "中断前 G1 已独立结清落账")
    c.expect_eq(gm["G2"]["status"], "pending", "中断后 G2 仍待付")
    c.expect_eq(gm["G3"]["status"], "pending", "中断后 G3 仍待付")
    c.expect_eq(s["stats"]["settlement_count"], 1, "仅 1 张结算单")
    am = _account_map(s)
    c.expect_eq(am["A"]["provision_cents"], 100_000, "G1 净额收付后 A 备付款 100,000 分")
    c.expect_eq(am["G"]["provision_cents"], 5_000, "G3 未办理，G 备付款仍为 5,000 分")

    print(f"阶段 1 完成：{c.passes} 项通过，{len(c.failures)} 项失败")
    return c.failures


def phase2(base: str) -> list[str]:
    print("\n=== 阶段 2：续办 -> 缺款 -> 补款 -> 结清 -> 跨登记过户 -> 幂等 ===")
    c = Checker()

    # 续办全部待付组：G2 可结，G3 缺款整组待付
    post(base, "/settle/run")
    s = get_state(base)
    gm = _group_map(s)
    c.expect_eq(gm["G1"]["status"], "settled", "重启/续办后 G1 保持已结清（跳过）")
    c.expect_eq(gm["G2"]["status"], "settled", "G2 照常办结")
    c.expect_eq(gm["G3"]["status"], "short", "G3 因 G 缺款整组待付（short）")
    c.expect_eq(s["stats"]["short_total_cents"], 27_000, "缺款合计 27,000 分")
    g_member = next(m for m in gm["G3"]["members"] if m["account_code"] == "G")
    c.expect_eq(g_member["shortfall_cents"], 27_000, "G 户缺款 27,000 分")
    am = _account_map(s)
    c.expect_eq(am["D"]["provision_cents"], 160_000, "G2 后 D 备付款 160,000 分")
    c.expect_eq(am["G"]["provision_cents"], 5_000, "缺款组资金未动")

    # 补款 27000 后续办
    g_id = am["G"]["id"]
    post(base, f"/accounts/{g_id}/topup", amount_cents=27_000)
    post(base, "/settle/run")
    s = get_state(base)
    c.expect_eq(s["stats"]["settled_group_count"], 3, "补款续办后 3 组全部结清")
    c.expect_eq(s["stats"]["settlement_count"], 3, "结算单仍为 3 张（无重复付款）")
    am = _account_map(s)
    for code, expected in EXPECTED_FINAL_BALANCES.items():
        c.expect_eq(am[code]["provision_cents"], expected, f"账户 {code} 最终备付款")

    # 跨登记过户：T02（冻结时未过户、补息已定格）
    t02 = next(t for t in s["trades"] if t["ref"] == "T02")
    post(base, f"/trades/{t02['id']}/transfer")
    t03 = next(t for t in s["trades"] if t["ref"] == "T03")
    post(base, f"/trades/{t03['id']}/transfer")
    s = get_state(base)
    t02 = next(t for t in s["trades"] if t["ref"] == "T02")
    t03 = next(t for t in s["trades"] if t["ref"] == "T03")
    c.expect_eq(t02["status"], "transferred", "T02 冻结后逐笔报过户成功")
    c.expect_eq(t02["transfer_phase"], "after_freeze", "T02 标记为冻结后跨登记")
    c.expect_eq(t03["transfer_phase"], "after_freeze", "T03 同样为跨登记过户")
    am = _account_map(s)
    c.expect_eq(am["A"]["current_holding"], 850, "跨登记过户后 A 当前持仓 850 张")
    c.expect_eq(am["C"]["current_holding"], 220, "跨登记过户后 C 当前持仓 220 张")
    c.expect_eq(am["B"]["current_holding"], 630, "跨登记过户后 B 当前持仓 630 张")
    # 名册与补息照旧
    c.expect_eq(am["A"]["registered_holding"], 900, "冻结名册 A 仍为 900 张")
    c.expect_eq(am["C"]["registered_holding"], 200, "冻结名册 C 仍为 200 张")
    c.expect_eq(am["A"]["coupon_cents"], 360_000, "A 票息定格 360,000 分")
    c.expect_eq(am["C"]["coupon_cents"], 80_000, "C 票息定格 80,000 分")
    c.expect_eq(t02["makeup_cents"], 20_000, "T02 补息仍为 20,000 分")
    c.expect_eq(t02["makeup_status"], "settled", "T02 补息已随 G1 结清")

    # 再次办理：幂等
    post(base, "/settle/run")
    s = get_state(base)
    c.expect_eq(s["stats"]["settlement_count"], 3, "重复办理后结算单仍为 3 张")
    c.expect_eq(len(s["lines"]), 8, "结算分录仍为 8 条")
    for code, expected in EXPECTED_FINAL_BALANCES.items():
        c.expect_eq(
            _account_map(s)[code]["provision_cents"], expected,
            f"幂等重跑后账户 {code} 余额不变",
        )

    status, html = request(base, "GET", "/")
    c.expect_eq(status, 200, "首页可访问")
    for needle in ("冻结付息名册", "补息分组", "结算分录", "事件日志"):
        c.check(needle in html, f"首页包含区块「{needle}」")

    print("\n最终各户备付款余额（分）：")
    for code in sorted(EXPECTED_FINAL_BALANCES):
        a = _account_map(s)[code]
        print(f"  {code} {a['name']:<16} 备付款 {a['provision_cents']:>8,}  "
              f"票息 {a['coupon_cents']:>8,}  补息应付 {a['makeup_pay_cents']:>7,}  "
              f"补息应收 {a['makeup_recv_cents']:>7,}")

    print(f"阶段 2 完成：{c.passes} 项通过，{len(c.failures)} 项失败")
    return c.failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="债券补息演练 HTTP E2E")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--phase", choices=["phase1", "phase2", "all"], default="all")
    args = parser.parse_args(argv)

    failures: list[str] = []
    if args.phase in ("phase1", "all"):
        failures += phase1(args.base_url)
    if args.phase in ("phase2", "all"):
        failures += phase2(args.base_url)

    if failures:
        print("\nE2E 失败项：")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("\nE2E 全部断言通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
