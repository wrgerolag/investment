"""选股 / 选基审查修复的回归测试（2026-11-14 报告，37 项）。

只读或内存 SQLite 镜像，不依赖生产 PostgreSQL。
重点钉住那些「文档说有用、生产静默失效」以及「两处口径打架」的缺陷，
避免以后再退化回去。
"""

from __future__ import annotations

import time
from datetime import date
from types import SimpleNamespace

from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

# ---------------------------------------------------------------------------
# 1. 资产类型分离的风险闸门（H-7 的根因）
# ---------------------------------------------------------------------------


def test_risk_limits_are_asset_specific():
    from app.analysis.screener import ScreenSettings

    cfg = ScreenSettings()
    fund = cfg.risk_limits_for("fund")
    stock = cfg.risk_limits_for("stock")
    assert stock[0] < fund[0], "个股回撤上限必须比基金宽松，否则股票候选全灭"
    assert stock[1] > fund[1], "个股波动上限必须比基金宽松"
    assert stock[2] <= fund[2], "个股日线历史更短，门槛不能更高"
    params = cfg.to_dict()
    for key in ("反追高动作", "反追高分位", "股票回撤上限", "股票波动上限"):
        assert key in params, f"参数必须下发给前端：{key}"


def test_execution_settings_apply_even_when_screen_is_passed():
    """019：所有生产调用点都显式传 ScreenSettings()，旧注入分支永不执行。"""
    from app.analysis.screener import InstrumentScreener, ScreenSettings
    from app.config import load_settings

    settings = load_settings()
    settings.execution.overheat_ret_1y = 0.42
    screener = InstrumentScreener(settings, ScreenSettings())
    assert screener.screen.overheated_ret_1y == 0.42

    # 调用方明确自定义过的值不能被配置覆盖
    custom = InstrumentScreener(settings, ScreenSettings(overheated_ret_1y=0.55))
    assert custom.screen.overheated_ret_1y == 0.55


# ---------------------------------------------------------------------------
# 2. 反追高：样本不足时不能谎称「进入同类前 15%」
# ---------------------------------------------------------------------------


def test_overheat_reason_does_not_claim_percentile_without_pool():
    from app.analysis.screener import ScreenSettings, score_candidate

    row = {
        "ret_1m": 0.02, "ret_3m": 0.10, "ret_6m": 0.20,
        "ret_1y": 0.55, "ret_3y": 0.30, "pos_5y": None, "bars_5y": 0,
    }
    score, reasons, _risks = score_candidate(
        row, ScreenSettings(), None, sorted_pool=[0.40, 0.45], pool_p85=None
    )
    joined = "；".join(reasons)
    assert "未做横截面分位校准" in joined
    assert "进入同类前" not in joined, "样本不足时不能声称算了分位"


def test_overheat_reason_mentions_percentile_when_calibrated():
    from app.analysis.screener import ScreenSettings, score_candidate

    row = {
        "ret_1m": 0.02, "ret_3m": 0.10, "ret_6m": 0.20,
        "ret_1y": 0.90, "ret_3y": 0.30, "pos_5y": None, "bars_5y": 0,
    }
    pool = [0.10, 0.12, 0.15, 0.18, 0.20, 0.22, 0.25, 0.28]
    score, reasons, risks = score_candidate(
        row, ScreenSettings(), None, sorted_pool=pool, pool_p85=0.26
    )
    assert score <= -1e8, "默认 reject 应直接剔除"
    assert any("同类前" in r for r in reasons)
    assert any("剔除" in r for r in risks)


# ---------------------------------------------------------------------------
# 3. 漏斗真实计数与参数下发
# ---------------------------------------------------------------------------


def test_screen_report_exposes_counts_params_and_data_date():
    from app.analysis.screener import ScreenReport, ScreenSettings

    report = ScreenReport(
        as_of=date(2026, 11, 15),
        scanned=5193,
        passed_screen=468,
        priced=12,
        data_as_of=date(2026, 10, 20),
        params=ScreenSettings().to_dict(),
        counts={"池子行数": 5193, "通过粗筛": 468},
    )
    payload = report.to_dict()
    assert payload["数据日期"] == "2026-10-20"
    assert payload["扫描标的数"] == 5193 and payload["通过粗筛"] == 468
    assert payload["层级计数"]["池子行数"] == 5193
    assert payload["参数"]["反追高动作"] == "reject"


def test_price_series_uses_adjust_aware_loader(monkeypatch):
    """_price_series 不能再直读 daily_bars 混用 none/qfq 两套口径。"""
    import pandas as pd

    import app.analysis.prices as prices_module
    from app.analysis.screener import InstrumentScreener, ScreenSettings
    from app.config import load_settings

    calls: list[str] = []

    def fake_load(settings, code):
        calls.append(code)
        return pd.DataFrame(
            {
                "trade_date": pd.to_datetime(["2026-10-20", "2026-10-21"]),
                "close": [1.0, 1.01],
            }
        )

    monkeypatch.setattr(prices_module, "load_price_frame", fake_load)
    screener = InstrumentScreener(load_settings(), ScreenSettings())
    series = screener._price_series("510300")
    assert calls == ["510300"]
    assert len(series) == 2


# ---------------------------------------------------------------------------
# 4. 方案落库：唯一键含 asset_type（H-7 修复的硬前置）
# ---------------------------------------------------------------------------


def test_action_plan_unique_key_includes_asset_type():
    from app.models import action_plan

    constraints = {c.name: c for c in action_plan.constraints if hasattr(c, "columns")}
    key = constraints.get("uq_action_plan_key")
    assert key is not None
    names = {c.name for c in key.columns}
    assert names == {"plan_date", "action", "code", "asset_type"}


def test_save_action_plan_uses_four_column_key(monkeypatch):
    import app.analysis.action_plan as ap
    import app.db as db_module

    captured: dict[str, object] = {}

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_upsert(table, rows, keys, update_cols, *, conn=None):
        captured["keys"] = list(keys)
        captured["rows"] = rows
        captured["update"] = list(update_cols)
        return len(rows)

    monkeypatch.setattr(db_module, "get_engine", lambda *a, **k: object())
    monkeypatch.setattr(db_module, "transaction", lambda engine: _Conn())
    monkeypatch.setattr(db_module, "upsert", fake_upsert)

    report = ap.ActionPlanReport(plan_date=date(2026, 11, 15))
    report.items.append(
        ap.ActionItem(action="watch", code="000411", name="示例", asset_type="stock")
    )
    written = ap.save_action_plan(None, report, score_basis="screen_coarse")
    assert written == 1
    assert captured["keys"] == ["plan_date", "action", "code", "asset_type"]
    assert "score_basis" in captured["update"]
    assert captured["rows"][0]["score_basis"] == "screen_coarse"


# ---------------------------------------------------------------------------
# 5. 两线生成器（选股页方案恒空的回归）
# ---------------------------------------------------------------------------


def test_action_plan_generation_runs_both_lines(monkeypatch):
    import app.analysis.action_plan as ap
    import app.analysis.screener as screener_module
    import app.web.plan_job as plan_job

    seen: list[tuple] = []

    class _FakeScreener:
        def __init__(self, settings, screen):
            pass

        def run(self, **kwargs):
            seen.append(tuple(kwargs.get("asset_types") or []))
            return SimpleNamespace(candidates={}, to_dict=lambda: {})

    class _FakeBuilder:
        def __init__(self, settings, action_settings):
            pass

        def run(self, **kwargs):
            seen.append(("builder", tuple(kwargs.get("asset_types") or [])))
            return SimpleNamespace(items=[], plan_date=date.today())

    def fake_save(settings, report, **kwargs):
        return 1

    monkeypatch.setattr(screener_module, "InstrumentScreener", _FakeScreener)
    monkeypatch.setattr(ap, "ActionPlanBuilder", _FakeBuilder)
    monkeypatch.setattr(ap, "save_action_plan", fake_save)

    result = plan_job.generate_action_plans_by_kind(None)
    # ETF-only（2026-11-23）：mode 键 "fund" 仍保留（前端 /pick/funds 还在传它），
    # 但它现在筛的是 ETF：MODE_ASSET_TYPES = {"stock": ["stock"], "fund": ["etf"]}。
    assert set(result) == {"stock", "fund"}
    assert ("stock",) in seen
    assert ("etf",) in seen
    assert ("builder", ("stock",)) in seen
    assert ("builder", ("etf",)) in seen


def test_api_plans_generate_validates_mode():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web.api import router

    app = FastAPI()
    app.state.settings = SimpleNamespace()
    app.include_router(router)
    client = TestClient(app)
    resp = client.post("/api/plans/generate", json={"mode": "bogus"})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bad_request"


def test_plan_gen_status_times_out(monkeypatch):
    import app.web.plan_job as plan_job

    manager = plan_job.PlanGenManager()
    manager._state = plan_job.PlanGenStatus(running=True, started_at="x")
    # 相对当前单调时钟取值，避免依赖机器已开机多久（Windows 的 monotonic 是开机时长，
    # 刚开机时 0.0 未必超过 MAX_RUN_SECONDS）。
    manager._progress_monotonic = time.monotonic() - plan_job.MAX_RUN_SECONDS - 1
    manager._thread = SimpleNamespace(is_alive=lambda: True)
    state = manager.status().to_dict()
    assert state["timed_out"] is True
    assert state["running"] is False
    assert "超时" in state["error"]


# ---------------------------------------------------------------------------
# 6. 方案读取：终态方案不再混进「当前可执行」
# ---------------------------------------------------------------------------


def test_load_action_plans_filters_terminal_status(monkeypatch):
    import app.db as db_module
    from app.web.routes import _load_action_plans

    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.begin() as conn:
        conn.execute(
            text(
                """CREATE TABLE action_plan (
                    plan_date DATE, action VARCHAR(16), code VARCHAR(32),
                    name VARCHAR(128), asset_type VARCHAR(16), category VARCHAR(32),
                    amount NUMERIC, suggested_weight NUMERIC, current_weight NUMERIC,
                    dca_period VARCHAR(16), dca_amount NUMERIC, dca_times INTEGER,
                    trigger_value NUMERIC, stop_loss NUMERIC, take_profit NUMERIC,
                    score NUMERIC, reason TEXT, risk TEXT, status VARCHAR(16),
                    priority INTEGER
                )"""
            )
        )
        for status, name in (
            ("pending", "待执行"), ("cancelled", "已取消"), ("expired", "已过期"),
            ("skipped", "已跳过"), ("done", "已执行"),
        ):
            conn.execute(
                text(
                    """INSERT INTO action_plan
                    (plan_date, action, code, name, asset_type, status, priority)
                    VALUES (date('now'), 'watch', '000001', :n, 'fund', :s, 0)"""
                ),
                {"n": name, "s": status},
            )
    monkeypatch.setattr(db_module, "get_engine", lambda *a, **k: engine)
    rows = _load_action_plans(None, days=7)
    assert {r["name"] for r in rows} == {"待执行", "已执行"}


# ---------------------------------------------------------------------------
# 7. 基金可执行性闸门已停用（ETF-only）：候选原样通过
# ---------------------------------------------------------------------------


def test_execution_gate_is_passthrough_after_etf_only():
    """场外基金撤出主链路后不再查 fund_profile，闸门保留为兼容旧调用方。

    2026-11-23 ETF-only：暂停申购 / 超限购是场外基金独有的约束，ETF 没有；
    `_apply_execution_gate` 现在直接原样返回候选（方法名保留给旧测试/旧调用方）。
    """
    import app.analysis.action_plan as ap

    builder = ap.ActionPlanBuilder(
        SimpleNamespace(), ap.ActionSettings(portfolio_size=100_000.0)
    )
    report = ap.ActionPlanReport(plan_date=date.today())
    cand = ap.Candidate(
        code="000001", name="示例基金", category="权益主动", asset_type="fund"
    )
    out = builder._apply_execution_gate({"权益主动": [cand]}, report)
    assert out["权益主动"] == [cand]
    assert report.notes == []
