"""演练台自动化测试（标准库 unittest，无需 pytest）。

运行：
    python -m unittest tests.test_workflow -v
或：
    python tests/test_workflow.py
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db as dbmod  # noqa: E402
from app import domain, seed  # noqa: E402
from app.server import create_app  # noqa: E402


class DrillTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="bond-drill-test-"))
        self.db_path = self.tmp / "test.db"
        self.conn = dbmod.connect(self.db_path)
        dbmod.init_schema(self.conn)
        seed.load_sample(self.conn)

    def tearDown(self) -> None:
        try:
            self.conn.close()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    # -- 便利断言 -------------------------------------------------------
    def account_id(self, code: str) -> int:
        row = self.conn.execute("SELECT id FROM account WHERE code = ?", (code,)).fetchone()
        self.assertIsNotNone(row, f"账户 {code} 不存在")
        return int(row["id"])

    def provision(self, code: str) -> int:
        return int(
            self.conn.execute("SELECT provision_cents FROM account WHERE code = ?", (code,))
            .fetchone()["provision_cents"]
        )

    def group_by_label(self, label: str):
        return self.conn.execute(
            "SELECT * FROM settlement_group WHERE label = ?", (label,)
        ).fetchone()

    def group_members(self, group_id: int):
        return {
            r["account_code"]: dict(r)
            for r in self.conn.execute(
                """
                SELECT ga.*, a.code AS account_code
                FROM group_account ga JOIN account a ON a.id = ga.account_id
                WHERE ga.group_id = ?
                """,
                (group_id,),
            ).fetchall()
        }


class TestSampleAndFreeze(DrillTestBase):
    def test_sample_baseline(self):
        d = domain.dashboard(self.conn)
        self.assertEqual(d["phase"], "setup")
        self.assertEqual(d["coupon"], 400)
        self.assertEqual(d["stats"]["account_count"], 8)
        self.assertEqual(d["stats"]["trade_count"], 6)
        self.assertEqual(d["stats"]["transferred_count"], 1)
        self.assertEqual(d["stats"]["pending_transfer_count"], 5)

        by_code = {a["code"]: a for a in d["accounts"]}
        # T01（A→B 100 张）在样例加载时已冻结前过户
        self.assertEqual(by_code["A"]["opening_holding"], 1000)
        self.assertEqual(by_code["A"]["current_holding"], 900)
        self.assertEqual(by_code["B"]["opening_holding"], 500)
        self.assertEqual(by_code["B"]["current_holding"], 600)
        t01 = next(t for t in d["trades"] if t["ref"] == "T01")
        self.assertEqual(t01["status"], "transferred")
        self.assertEqual(t01["transfer_phase"], "before_freeze")

    def test_freeze_snapshot_coupon_makeup_and_groups(self):
        result = domain.freeze(self.conn, 400)

        self.assertEqual(result["coupon_per_bond_cents"], 400)
        self.assertEqual(result["registered_holding"], {
            self.account_id("A"): 900,
            self.account_id("B"): 600,
            self.account_id("C"): 200,
            self.account_id("D"): 800,
            self.account_id("E"): 300,
            self.account_id("F"): 100,
            self.account_id("G"): 400,
            self.account_id("H"): 150,
        })
        self.assertEqual(result["coupon_total_cents"], 1_380_000)
        self.assertEqual(result["makeup_total_cents"], 128_000)
        self.assertEqual(len(result["groups"]), 3)

        d = domain.dashboard(self.conn)
        by_code = {a["code"]: a for a in d["accounts"]}
        # 冻结后、尚未办理前，看板即可实时预判 G 户缺款 27,000 分
        self.assertEqual(d["short_by_account"], {self.account_id("G"): 27_000})
        g3_view = next(g for g in d["groups"] if g["label"] == "G3")
        self.assertEqual(g3_view["live_short_total_cents"], 27_000)
        g3_g = next(m for m in g3_view["members"] if m["account_code"] == "G")
        self.assertEqual(g3_g["live_shortfall_cents"], 27_000)
        # 名册票息（整数分）
        self.assertEqual(by_code["A"]["coupon_cents"], 360_000)
        self.assertEqual(by_code["B"]["coupon_cents"], 240_000)
        self.assertEqual(by_code["C"]["coupon_cents"], 80_000)
        self.assertEqual(by_code["G"]["coupon_cents"], 160_000)

        g1 = self.group_by_label("G1")
        g2 = self.group_by_label("G2")
        g3 = self.group_by_label("G3")
        self.assertIsNotNone(g1 and g2 and g3)

        m1 = self.group_members(g1["id"])
        self.assertEqual(set(m1), {"A", "B", "C"})  # A-C-B 间接连通
        self.assertEqual(m1["A"]["gross_pay_cents"], 20_000)
        self.assertEqual(m1["A"]["net_cents"], 20_000)       # 净付款
        self.assertEqual(m1["C"]["gross_pay_cents"], 12_000)
        self.assertEqual(m1["C"]["gross_receive_cents"], 20_000)
        self.assertEqual(m1["C"]["net_cents"], -8_000)      # 净收
        self.assertEqual(m1["B"]["gross_receive_cents"], 12_000)
        self.assertEqual(m1["B"]["net_cents"], -12_000)

        m2 = self.group_members(g2["id"])
        self.assertEqual(set(m2), {"D", "E", "F"})
        self.assertEqual(m2["D"]["net_cents"], 40_000)
        self.assertEqual(m2["E"]["net_cents"], -16_000)
        self.assertEqual(m2["F"]["net_cents"], -24_000)

        m3 = self.group_members(g3["id"])
        self.assertEqual(set(m3), {"G", "H"})
        self.assertEqual(m3["G"]["net_cents"], 32_000)
        self.assertEqual(m3["H"]["net_cents"], -32_000)

        # 补息逐笔落账
        makeup = {
            r["ref"]: dict(r)
            for r in self.conn.execute(
                """
                SELECT t.ref AS ref, mi.amount_cents AS amount, mi.status AS status,
                       g.label AS label
                FROM makeup_item mi
                JOIN trade t ON t.id = mi.trade_id
                JOIN settlement_group g ON g.id = mi.group_id
                """
            )
        }
        self.assertEqual(makeup["T02"]["amount"], 20_000)
        self.assertEqual(makeup["T03"]["amount"], 12_000)
        self.assertEqual(makeup["T04"]["amount"], 40_000)
        self.assertEqual(makeup["T05"]["amount"], 24_000)
        self.assertEqual(makeup["T06"]["amount"], 32_000)
        self.assertTrue(all(v["status"] == "pending" for v in makeup.values()))

    def test_cannot_freeze_twice_or_add_trade_after_freeze(self):
        domain.freeze(self.conn, 400)
        with self.assertRaises(domain.DrillError):
            domain.freeze(self.conn, 400)
        with self.assertRaises(domain.DrillError):
            domain.add_trade(self.conn, "T99", self.account_id("A"), self.account_id("B"), 1)

    def test_zero_coupon_rejected(self):
        with self.assertRaises(domain.DrillError):
            domain.freeze(self.conn, 0)


class TestSettlementShortfall(DrillTestBase):
    def test_shortfall_blocks_whole_group_others_settle(self):
        domain.freeze(self.conn, 400)
        results = domain.run_all(self.conn)
        by_label = {r["label"]: r for r in results}

        self.assertTrue(by_label["G1"]["settled"])
        self.assertTrue(by_label["G2"]["settled"])
        self.assertFalse(by_label["G3"]["settled"])
        self.assertEqual(by_label["G3"]["shortfalls"], {self.account_id("G"): 27_000})

        # G3 整组未动资金；G1/G2 按净额收付
        self.assertEqual(self.provision("A"), 100_000)   # 120000 - 20000
        self.assertEqual(self.provision("B"), 72_000)    # 60000 + 12000
        self.assertEqual(self.provision("C"), 38_000)    # 30000 + 8000
        self.assertEqual(self.provision("D"), 160_000)   # 200000 - 40000
        self.assertEqual(self.provision("E"), 56_000)    # 40000 + 16000
        self.assertEqual(self.provision("F"), 84_000)    # 60000 + 24000
        self.assertEqual(self.provision("G"), 5_000)     # 缺款，分文未动
        self.assertEqual(self.provision("H"), 90_000)

        self.assertEqual(self.group_by_label("G1")["status"], "settled")
        self.assertEqual(self.group_by_label("G2")["status"], "settled")
        self.assertEqual(self.group_by_label("G3")["status"], "short")
        g3 = self.group_by_label("G3")
        m3 = self.group_members(g3["id"])
        self.assertEqual(m3["G"]["shortfall_cents"], 27_000)
        self.assertEqual(m3["H"]["shortfall_cents"], 0)

    def test_topup_then_resume_and_idempotent(self):
        domain.freeze(self.conn, 400)
        domain.run_all(self.conn)  # G3 缺款待付

        new_balance = domain.topup(self.conn, self.account_id("G"), 27_000)
        self.assertEqual(new_balance, 32_000)

        # 补款后、续办前：实时缺款预判应清零（组仍处于 short 状态，等待续办）
        view = domain.dashboard(self.conn)
        self.assertEqual(view["short_by_account"], {})
        g3_view = next(g for g in view["groups"] if g["label"] == "G3")
        self.assertEqual(g3_view["live_short_total_cents"], 0)
        self.assertEqual(g3_view["status"], "short")

        results = domain.run_all(self.conn)
        self.assertEqual(len(results), 1)  # 只剩 G3
        self.assertTrue(results[0]["settled"])
        self.assertEqual(results[0]["label"], "G3")

        expected = {
            "A": 100_000, "B": 72_000, "C": 38_000,
            "D": 160_000, "E": 56_000, "F": 84_000,
            "G": 0, "H": 122_000,  # 90000 + 32000
        }
        for code, balance in expected.items():
            self.assertEqual(self.provision(code), balance, f"账户 {code} 备付款不符")

        # 全部结清后再办：无新组、无新单、无重复分录
        again = domain.run_all(self.conn)
        self.assertEqual(again, [])
        self.assertEqual(dbmod.table_count(self.conn, "settlement"), 3)
        self.assertEqual(dbmod.table_count(self.conn, "settlement_line"), 8)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) c FROM cash_movement WHERE kind = 'settle_net'"
            ).fetchone()["c"],
            8,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) c FROM makeup_item WHERE status = 'settled'"
            ).fetchone()["c"],
            5,
        )
        # 每组恰好一张结算单（UNIQUE 约束 + 状态跳过双保险）
        dup = self.conn.execute(
            "SELECT group_id, COUNT(*) c FROM settlement GROUP BY group_id HAVING c > 1"
        ).fetchall()
        self.assertEqual(dup, [])


class TestInterruptionRestart(DrillTestBase):
    def test_fault_then_new_connection_resumes_once(self):
        domain.freeze(self.conn, 400)

        # 第一批：在 G1 结清后主动中断（G1 事务已提交）
        with self.assertRaises(domain.SettlementInterrupted) as ctx:
            domain.run_all(self.conn, fault_after=1)
        self.assertEqual(len(ctx.exception.results), 1)
        self.assertEqual(ctx.exception.results[0]["label"], "G1")
        self.assertTrue(ctx.exception.results[0]["settled"])

        self.assertEqual(self.group_by_label("G1")["status"], "settled")
        self.assertEqual(self.group_by_label("G2")["status"], "pending")
        self.assertEqual(self.group_by_label("G3")["status"], "pending")
        self.assertEqual(dbmod.table_count(self.conn, "settlement"), 1)
        self.assertEqual(self.provision("A"), 100_000)
        self.assertEqual(self.provision("C"), 38_000)
        self.assertEqual(self.provision("B"), 72_000)
        # G2/G3 资金未动
        self.assertEqual(self.provision("D"), 200_000)
        self.assertEqual(self.provision("G"), 5_000)

        # 模拟进程重启：关闭连接，用同一 SQLite 文件开新连接
        self.conn.close()
        self.conn = dbmod.connect(self.db_path)
        dbmod.init_schema(self.conn)

        results = domain.run_all(self.conn)
        labels = {r["label"]: r for r in results}
        self.assertTrue(labels["G2"]["settled"])
        self.assertFalse(labels["G3"]["settled"])  # 仍缺款
        self.assertEqual(labels["G3"]["shortfalls"], {self.account_id("G"): 27_000})

        domain.topup(self.conn, self.account_id("G"), 27_000)
        domain.run_all(self.conn)

        # 终态与一次性办完完全一致，且没有重复付款
        expected = {
            "A": 100_000, "B": 72_000, "C": 38_000,
            "D": 160_000, "E": 56_000, "F": 84_000,
            "G": 0, "H": 122_000,
        }
        for code, balance in expected.items():
            self.assertEqual(self.provision(code), balance)
        self.assertEqual(dbmod.table_count(self.conn, "settlement"), 3)
        self.assertEqual(dbmod.table_count(self.conn, "settlement_line"), 8)
        settled_groups = self.conn.execute(
            "SELECT COUNT(*) c FROM settlement_group WHERE status = 'settled'"
        ).fetchone()["c"]
        self.assertEqual(settled_groups, 3)


class TestCrossRegistrationTransfer(DrillTestBase):
    def test_post_freeze_transfer_keeps_register_and_makeup(self):
        domain.freeze(self.conn, 400)
        t02 = self.conn.execute("SELECT id FROM trade WHERE ref='T02'").fetchone()["id"]
        t03 = self.conn.execute("SELECT id FROM trade WHERE ref='T03'").fetchone()["id"]

        r2 = domain.report_transfer(self.conn, t02, note="跨登记过户演练")
        self.assertEqual(r2["phase"], "after_freeze")
        r3 = domain.report_transfer(self.conn, t03)
        self.assertEqual(r3["phase"], "after_freeze")

        d = domain.dashboard(self.conn)
        by_code = {a["code"]: a for a in d["accounts"]}
        # 当前持仓随过户变化
        self.assertEqual(by_code["A"]["current_holding"], 850)   # 900 - 50
        self.assertEqual(by_code["C"]["current_holding"], 220)   # 200 + 50 - 30
        self.assertEqual(by_code["B"]["current_holding"], 630)   # 600 + 30
        # 冻结名册与票息原样
        self.assertEqual(by_code["A"]["registered_holding"], 900)
        self.assertEqual(by_code["A"]["coupon_cents"], 360_000)
        self.assertEqual(by_code["C"]["registered_holding"], 200)
        self.assertEqual(by_code["C"]["coupon_cents"], 80_000)
        # 补息义务原样且仍挂 G1
        t02_row = next(t for t in d["trades"] if t["ref"] == "T02")
        self.assertEqual(t02_row["makeup_cents"], 20_000)
        self.assertEqual(t02_row["makeup_status"], "pending")
        self.assertEqual(t02_row["group_label"], "G1")

        # G1 结算后，即使 T02/T03 已跨登记过户，补息照样结清
        g1 = self.group_by_label("G1")
        res = domain.settle_group(self.conn, g1["id"])
        self.assertTrue(res["settled"])
        t02_after = self.conn.execute(
            "SELECT makeup_status FROM trade WHERE ref='T02'"
        ).fetchone()["makeup_status"]
        self.assertEqual(t02_after, "settled")
        # 过户日志两条，阶段正确
        phases = [
            r["phase"]
            for r in self.conn.execute(
                "SELECT phase FROM transfer_log ORDER BY id"
            ).fetchall()
        ]
        self.assertEqual(phases.count("before_freeze"), 1)  # 样例 T01
        self.assertEqual(phases.count("after_freeze"), 2)  # T02/T03

    def test_duplicate_transfer_rejected(self):
        domain.freeze(self.conn, 400)
        t01 = self.conn.execute("SELECT id FROM trade WHERE ref='T01'").fetchone()["id"]
        with self.assertRaises(domain.DrillError):
            domain.report_transfer(self.conn, t01)


class TestGraphAndValidation(unittest.TestCase):
    def test_transitive_group_with_zero_net_member(self):
        tmp = Path(tempfile.mkdtemp(prefix="bond-drill-graph-"))
        path = tmp / "g.db"
        conn = dbmod.connect(path)
        dbmod.init_schema(conn)
        try:
            domain.reset_database(conn)
            x = domain.add_account(conn, "X", "X户", 1000, 100_000)
            y = domain.add_account(conn, "Y", "Y户", 1000, 100_000)
            z = domain.add_account(conn, "Z", "Z户", 1000, 100_000)
            domain.add_trade(conn, "E1", y, x, 10)  # X -> Y 1000
            domain.add_trade(conn, "E2", z, y, 10)  # Y -> Z 1000
            result = domain.freeze(conn, 100)
            self.assertEqual(len(result["groups"]), 1)
            d = domain.dashboard(conn)
            g = d["groups"][0]
            self.assertEqual({m["account_code"] for m in g["members"]}, {"X", "Y", "Z"})
            nets = {m["account_code"]: m["net_cents"] for m in g["members"]}
            self.assertEqual(nets, {"X": 1000, "Y": 0, "Z": -1000})
            # Y 净零：结算后余额不变，仍写一条零额分录
            domain.run_all(conn)
            self.assertEqual(domain.yuan(100_000), "1000.00")
            y_balance = conn.execute(
                "SELECT provision_cents FROM account WHERE code='Y'"
            ).fetchone()["provision_cents"]
            self.assertEqual(y_balance, 100_000)
            zero_line = conn.execute(
                "SELECT COUNT(*) c FROM settlement_line WHERE delta_cents = 0"
            ).fetchone()["c"]
            self.assertEqual(zero_line, 1)
        finally:
            conn.close()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_integer_parsing_rejects_decimals_and_negatives(self):
        for bad in ("12.5", "-1", "abc", "", "  "):
            with self.assertRaises(domain.DrillError):
                domain.parse_int(bad, "测试金额")
        self.assertEqual(domain.parse_int("123", "测试"), 123)
        self.assertEqual(domain.parse_int(0, "测试"), 0)


class TestWebFlows(DrillTestBase):
    """通过 Flask 测试客户端走完整 HTTP 流程，并用第二个 app 模拟重启。"""

    def _client_for(self, path: Path):
        app = create_app({"DB_PATH": str(path), "SECRET_KEY": "unit-test-secret"})
        return app.test_client()

    def test_full_http_flow_with_restart_and_idempotency(self):
        client = self._client_for(self.db_path)

        resp = client.post("/admin/load-sample")
        self.assertEqual(resp.status_code, 302)
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("清源证券", page.get_data(as_text=True))
        for needle in ("冻结付息名册", "补息分组", "结算分录", "事件日志", "缺款"):
            self.assertIn(needle, page.get_data(as_text=True))

        state = client.get("/api/state").get_json()
        self.assertEqual(state["phase"], "setup")

        self.assertEqual(client.post("/freeze", data={"coupon_cents": "400"}).status_code, 302)
        state = client.get("/api/state").get_json()
        self.assertEqual(state["phase"], "frozen")
        self.assertEqual(state["stats"]["coupon_total_cents"], 1_380_000)

        # 故障注入：第 1 组结清后中断
        self.assertEqual(
            client.post("/settle/run", data={"fault_after": "1"}).status_code, 302
        )
        state = client.get("/api/state").get_json()
        statuses = {g["label"]: g["status"] for g in state["groups"]}
        self.assertEqual(statuses, {"G1": "settled", "G2": "pending", "G3": "pending"})

        # —— 模拟进程重启：新 app / 新客户端 / 同一 SQLite 文件 ——
        client2 = self._client_for(self.db_path)
        self.assertEqual(client2.get("/healthz").get_json()["ok"], True)

        client2.post("/settle/run", data={})
        state = client2.get("/api/state").get_json()
        statuses = {g["label"]: g["status"] for g in state["groups"]}
        self.assertEqual(statuses["G1"], "settled")  # 已结清跳过
        self.assertEqual(statuses["G2"], "settled")
        self.assertEqual(statuses["G3"], "short")
        self.assertEqual(state["stats"]["short_total_cents"], 27_000)

        g_id = next(a["id"] for a in state["accounts"] if a["code"] == "G")
        self.assertEqual(
            client2.post(f"/accounts/{g_id}/topup", data={"amount_cents": "27000"}).status_code,
            302,
        )
        client2.post("/settle/run", data={})
        state = client2.get("/api/state").get_json()
        self.assertEqual(state["stats"]["settled_group_count"], 3)
        self.assertEqual(state["stats"]["settlement_count"], 3)

        balances = {a["code"]: a["provision_cents"] for a in state["accounts"]}
        self.assertEqual(balances, {
            "A": 100_000, "B": 72_000, "C": 38_000, "D": 160_000,
            "E": 56_000, "F": 84_000, "G": 0, "H": 122_000,
        })

        # 跨登记过户 T02
        t02 = next(t["id"] for t in state["trades"] if t["ref"] == "T02")
        self.assertEqual(client2.post(f"/trades/{t02}/transfer", data={}).status_code, 302)
        state = client2.get("/api/state").get_json()
        t02_after = next(t for t in state["trades"] if t["ref"] == "T02")
        self.assertEqual(t02_after["status"], "transferred")
        self.assertEqual(t02_after["transfer_phase"], "after_freeze")
        a_after = next(a for a in state["accounts"] if a["code"] == "A")
        c_after = next(a for a in state["accounts"] if a["code"] == "C")
        self.assertEqual(a_after["registered_holding"], 900)
        self.assertEqual(c_after["registered_holding"], 200)
        self.assertEqual(a_after["coupon_cents"], 360_000)
        self.assertEqual(c_after["coupon_cents"], 80_000)

        # 再次办理：幂等，结算单仍为 3
        client2.post("/settle/run", data={})
        state = client2.get("/api/state").get_json()
        self.assertEqual(state["stats"]["settlement_count"], 3)
        self.assertEqual(len(state["lines"]), 8)

    def test_invalid_form_shows_error_and_does_not_crash(self):
        client = self._client_for(self.db_path)
        client.post("/admin/load-sample")
        # 重复账户代码
        resp = client.post(
            "/accounts/add",
            data={"code": "A", "name": "重复", "opening_qty": "1", "provision_cents": "1"},
        )
        self.assertEqual(resp.status_code, 302)
        # 非法金额
        resp = client.post(
            "/accounts/add",
            data={"code": "I", "name": "坏数据", "opening_qty": "1", "provision_cents": "12.5"},
        )
        self.assertEqual(resp.status_code, 302)
        state = client.get("/api/state").get_json()
        self.assertEqual(state["stats"]["account_count"], 8)
        # 坏的故障参数
        client.post("/freeze", data={"coupon_cents": "400"})
        resp = client.post("/settle/run", data={"fault_after": "abc"})
        self.assertEqual(resp.status_code, 302)


if __name__ == "__main__":
    unittest.main(verbosity=2)
