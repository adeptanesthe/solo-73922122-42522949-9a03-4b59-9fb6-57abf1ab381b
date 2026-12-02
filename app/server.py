"""Flask 应用工厂与网页/API 路由。

所有写操作均为普通 HTML 表单 POST（PRG 模式，302 回首页），
同时提供 ``GET /api/state`` 只读 JSON 供自动化演练与核对。
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from flask import Flask, flash, g, jsonify, redirect, render_template, request, url_for

from . import db as dbmod
from . import domain, seed

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "drill.db"


def _yuan_filter(cents: Any) -> str:
    return domain.yuan(int(cents or 0))


def _fen_filter(value: Any) -> str:
    return f"{int(value or 0):,}"


def create_app(config: dict[str, Any] | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        DB_PATH=os.environ.get("DRILL_DB", str(DEFAULT_DB_PATH)),
        SECRET_KEY=os.environ.get("FLASK_SECRET", "bond-coupon-drill-dev-secret"),
        JSON_AS_ASCII=False,
        MAX_CONTENT_LENGTH=1_000_000,
    )
    if config:
        app.config.update(config)

    dbmod.init_database(app.config["DB_PATH"])

    app.jinja_env.filters["yuan"] = _yuan_filter
    app.jinja_env.filters["fen"] = _fen_filter

    def get_db():
        if "db" not in g:
            g.db = dbmod.connect(app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ------------------------------------------------------------------
    # 只读：健康检查、首页看板、JSON 状态
    # ------------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "service": "bond-coupon-drill"})

    @app.get("/")
    def index():
        data = domain.dashboard(get_db())
        return render_template("index.html", d=data)

    @app.get("/api/state")
    def api_state():
        return jsonify(domain.dashboard(get_db()))

    # ------------------------------------------------------------------
    # 账套管理
    # ------------------------------------------------------------------

    @app.post("/admin/load-sample")
    def admin_load_sample():
        seed.load_sample(get_db())
        flash("已载入内置合成样例并重置当前账套：8 户 / 6 笔成交，可从「冻结名册」开始演练", "ok")
        return redirect(url_for("index"))

    @app.post("/admin/reset")
    def admin_reset():
        domain.reset_database(get_db())
        flash("已清空全部账目并重建空账套，可自行填写账户、备付款与每张票息", "ok")
        return redirect(url_for("index"))

    @app.post("/admin/shutdown")
    def admin_shutdown():
        """演练专用：让 Web 进程自行退出，用于「中断 -> 重启 -> 续办」自动化。

        默认关闭；只有显式设置环境变量 ``DRILL_ALLOW_SHUTDOWN=1`` 才可用。
        Docker Compose 交付配置不开启此开关。
        """
        if os.environ.get("DRILL_ALLOW_SHUTDOWN") != "1":
            return jsonify({"ok": False, "error": "shutdown endpoint disabled"}), 403

        def _exit_soon() -> None:
            time.sleep(0.3)  # 先把 HTTP 响应发出去
            os._exit(0)

        threading.Thread(target=_exit_soon, daemon=True).start()
        return jsonify({"ok": True, "shutting_down": True})

    # ------------------------------------------------------------------
    # 账户 / 备付款 / 票息参数
    # ------------------------------------------------------------------

    @app.post("/accounts/add")
    def account_add():
        try:
            domain.add_account(
                get_db(),
                request.form.get("code", ""),
                request.form.get("name", ""),
                request.form.get("opening_qty", "0"),
                request.form.get("provision_cents", "0"),
            )
            flash("账户已添加", "ok")
        except domain.DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/accounts/<int:account_id>/setup")
    def account_setup(account_id: int):
        try:
            domain.update_account_setup(
                get_db(),
                account_id,
                request.form.get("opening_qty", "0"),
                request.form.get("provision_cents", "0"),
            )
            flash("账户期初参数已保存", "ok")
        except domain.DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/accounts/<int:account_id>/topup")
    def account_topup(account_id: int):
        try:
            new_balance = domain.topup(get_db(), account_id, request.form.get("amount_cents"))
            flash(f"补款成功，该账户备付款余额现为 {new_balance} 分；可点击「逐组办理 / 续办」", "ok")
        except domain.DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/params/coupon")
    def params_coupon():
        try:
            coupon = domain.save_coupon(get_db(), request.form.get("coupon_cents"))
            flash(f"每张票息已保存为 {coupon} 分/张（{domain.yuan(coupon)} 元/张）", "ok")
        except domain.DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    # ------------------------------------------------------------------
    # 成交与逐笔过户
    # ------------------------------------------------------------------

    @app.post("/trades/add")
    def trade_add():
        try:
            domain.add_trade(
                get_db(),
                request.form.get("ref", ""),
                request.form.get("buyer_id", ""),
                request.form.get("seller_id", ""),
                request.form.get("qty", ""),
            )
            flash("含息成交已录入（尚未过户）", "ok")
        except domain.DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    @app.post("/trades/<int:trade_id>/transfer")
    def trade_transfer(trade_id: int):
        try:
            result = domain.report_transfer(
                get_db(), trade_id, note=request.form.get("note", "")
            )
            phase_text = "冻结前过户" if result["phase"] == "before_freeze" else "冻结后跨登记过户"
            flash(f"成交 {result['ref']} 已逐笔报过户（{phase_text}）", "ok")
        except domain.DrillError as exc:
            flash(str(exc), "error")
        return redirect(url_for("index"))

    # ------------------------------------------------------------------
    # 冻结与结算
    # ------------------------------------------------------------------

    @app.post("/freeze")
    def freeze():
        try:
            result = domain.freeze(get_db(), request.form.get("coupon_cents"))
            flash(
                f"名册已冻结：票息合计 {result['coupon_total_cents']} 分，"
                f"补息合计 {result['makeup_total_cents']} 分，"
                f"划分 {len(result['groups'])} 个结算组",
                "ok",
            )
        except domain.DrillError as exc:
            flash(f"冻结失败：{exc}", "error")
        return redirect(url_for("index"))

    @app.post("/settle/run")
    def settle_run():
        raw = (request.form.get("fault_after") or "").strip()
        fault_after: int | None = None
        if raw:
            if not raw.isdigit() or int(raw) < 1:
                flash("「模拟中断组数」必须是正整数，或留空一次办完", "error")
                return redirect(url_for("index"))
            fault_after = int(raw)
        try:
            results = domain.run_all(get_db(), fault_after=fault_after)
            settled = [r for r in results if r.get("settled") and not r.get("skipped")]
            blocked = [r for r in results if not r.get("settled")]
            if blocked:
                labels = "、".join(r["label"] for r in blocked)
                flash(f"本轮办结 {len(settled)} 组；{labels} 因缺款整组待付，补款后续办", "warn")
            else:
                flash(f"办理完成：本轮结清 {len(settled)} 个组；已结清组重复办理不会再次付款", "ok")
        except domain.SettlementInterrupted as exc:
            flash(str(exc), "warn")
        except domain.DrillError as exc:
            flash(f"办理中止：{exc}", "error")
        return redirect(url_for("index"))

    return app


app = create_app()
