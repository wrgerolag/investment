"""2026-11-17 全功能流程审查（docs/flow-audit-2026-11-17.md）的 P1 修复回归。

每条对应审查清单里的一个字母，测的都是**修复前会失败**的行为：

* F 基金信号读不到价（只查 daily_bars，永远空帧 → 静默「数据不足」）
* G 分红被当成亏损（波动/峰值用单位净值 → 除息日算成暴跌）
* I 未平仓市值取最早成交价（注释写「最近成交价」，实际取 rows[0]）
* M 模拟仓快照 name 恒空（名称在装载之后才补）
* N 次日跌停锚取 T-1 收盘价（涨跌停整体错开一天）
* 审计空态：0 条矛盾 ≠ 一致（没有台账时不能说「目标与成交一致」）
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from app.analysis import holding_advisor, plan_tracking, signals
from app.analysis import prices as prices_mod
from app.config import AppSettings

# ---------------------------------------------------------------------------
# F：基金信号必须走 fund_nav，且用累计净值口径
# ---------------------------------------------------------------------------


def test_fund_signal_reads_nav_not_daily_bars(monkeypatch, settings: AppSettings) -> None:
    """基金代码过去被送进只查 daily_bars 的 _load_bars，永远返回空帧。"""
    from app.analysis import market_score

    seen: dict[str, Any] = {}
    idx = pd.date_range("2024-01-01", periods=200, freq="B")
    frame = pd.DataFrame({"trade_date": idx, "close": np.linspace(1.0, 1.5, 200)})

    def fake_load_price_frame(s, code, **kw):
        seen["code"] = code
        seen["nav"] = kw.get("nav")
        return frame

    def never_bars(*a, **k):  # pragma: no cover - 走到这里就是回归
        raise AssertionError("基金不该再走 daily_bars")

    monkeypatch.setattr(prices_mod, "resolve_asset_type", lambda s, c: "fund")
    monkeypatch.setattr(prices_mod, "load_price_frame", fake_load_price_frame)
    monkeypatch.setattr(market_score, "_load_bars", never_bars)

    series = signals.load_close_series(settings, "110022")

    assert seen["code"] == "110022"
    assert seen["nav"] == "acc", "基金择时必须用全收益口径，否则除息日被当成暴跌"
    assert len(series) == 200


def test_stock_signal_still_uses_daily_bars(monkeypatch, settings: AppSettings) -> None:
    """个股/ETF 路径不变：仍走 _load_bars，不被基金分支误伤。"""
    from app.analysis import market_score

    idx = pd.date_range("2024-01-01", periods=150, freq="B")
    frame = pd.DataFrame({"trade_date": idx, "close": np.linspace(10.0, 12.0, 150)})
    monkeypatch.setattr(prices_mod, "resolve_asset_type", lambda s, c: "stock")
    monkeypatch.setattr(market_score, "_load_bars", lambda *a, **k: frame)

    assert len(signals.load_close_series(settings, "600011")) == 150


# ---------------------------------------------------------------------------
# G：波动/峰值走全收益，展示价与申赎锚点留单位净值
# ---------------------------------------------------------------------------


def _dividend_frame() -> pd.DataFrame:
    """一支「每 20 天分红一次」的基金：先涨到峰值再回落。

    unit_nav 在除息日跳跌 0.10（持有人钱没少），acc_nav 平滑。
    用 unit 算波动会把每次分红当成一次约 −15% 暴跌，止损距离被撑到 20% 上限。
    """
    n = 160
    acc = np.concatenate([np.linspace(1.20, 1.40, 120), np.linspace(1.40, 1.30, n - 120)])
    paid = (np.arange(n) // 20) * 0.10
    unit = acc - paid
    idx = pd.date_range("2024-01-01", periods=n, freq="B")
    return pd.DataFrame({"trade_date": idx, "close": acc, "unit_nav": unit})


def test_position_levels_vol_ignores_dividend_drops(monkeypatch, settings: AppSettings) -> None:
    frame = _dividend_frame()
    monkeypatch.setattr(prices_mod, "load_price_frame", lambda s, c, **kw: frame)
    cost = float(frame["unit_nav"].iloc[-1])

    lvl = holding_advisor._position_levels(
        "110022", settings, name="某消费混合", asset_type="fund", ref_price=cost
    )

    assert lvl is not None
    # 展示价必须是单位净值（申赎口径），不是含累计分红的 acc
    assert lvl["price"] == pytest.approx(cost)
    assert lvl["price"] < float(frame["close"].iloc[-1])
    # acc 平滑上行/回落，日波动远小于 1%，3×日波动落到 3% 下限。
    # 修复前用 unit：每 20 天一次 −15% 假暴跌会把 stop_dist 撑到 20% 上限。
    assert lvl["stop_price"] == pytest.approx(lvl["peak_price"] * 0.97, rel=1e-3)


def test_position_levels_peak_not_inflated_by_acc_scale(monkeypatch, settings: AppSettings) -> None:
    """峰值幅度取自 acc，但必须缩放回单位净值口径，否则与成本价对不上。"""
    frame = _dividend_frame()
    monkeypatch.setattr(prices_mod, "load_price_frame", lambda s, c, **kw: frame)
    cost = float(frame["unit_nav"].iloc[-1])

    lvl = holding_advisor._position_levels(
        "110022", settings, name="某消费混合", asset_type="fund", ref_price=cost
    )

    assert lvl is not None
    acc_peak_ratio = float(frame["close"].max()) / float(frame["close"].iloc[-1])
    assert acc_peak_ratio > 1.0, "样本必须真的回撤过，否则这条测试测不到东西"
    assert lvl["peak_price"] == pytest.approx(lvl["price"] * acc_peak_ratio, abs=1e-4)
    # 关键：峰值仍在单位净值量级，不是 acc 量级的虚高值
    assert lvl["peak_price"] < float(frame["close"].iloc[-1])


def test_asset_daily_vol_requests_acc(monkeypatch, settings: AppSettings) -> None:
    from app.analysis import portfolio

    seen: dict[str, Any] = {}

    def fake(s, code, **kw):
        seen["nav"] = kw.get("nav")
        return _dividend_frame()

    monkeypatch.setattr(portfolio, "load_price_frame", fake)
    vol = portfolio._asset_daily_vol(settings, "110022")

    assert seen["nav"] == "acc"
    assert vol is not None and vol < 0.002, "分红跳跌不该被算进波动"


# ---------------------------------------------------------------------------
# I：未平仓市值按最近成交价，不是建仓价
# ---------------------------------------------------------------------------


def test_open_position_marks_to_latest_trade(monkeypatch) -> None:
    """先 10 元买 100 股，后 12 元卖 40 股：剩 60 股应按 12 元估，不是 10 元。"""
    rows = [
        {
            "trade_id": 1, "tcode": "600011", "trade_date": date(2026, 10, 1),
            "side": "buy", "price": 10.0, "shares": 100.0, "fee": 0.0, "plan_id": 7,
            "suggested_price": None, "slippage_pct": None, "exec_source": "manual",
            "plan_date": date(2026, 9, 30), "kind": "entry", "pcode": "600011",
            "name": "华能国际", "asset_type": "stock", "action": "buy",
            "entry_trigger": 10.0, "stop_price": 9.0, "last_price": 10.0,
            "entry_limit": 10.0, "entry_style": "limit", "reasons_json": None,
            "outcome_source": "actual",
        },
        {
            "trade_id": 2, "tcode": "600011", "trade_date": date(2026, 11, 2),
            "side": "sell", "price": 12.0, "shares": 40.0, "fee": 0.0, "plan_id": 7,
            "suggested_price": None, "slippage_pct": None, "exec_source": "manual",
            "plan_date": date(2026, 9, 30), "kind": "entry", "pcode": "600011",
            "name": "华能国际", "asset_type": "stock", "action": "buy",
            "entry_trigger": 10.0, "stop_price": 9.0, "last_price": 10.0,
            "entry_limit": 10.0, "entry_style": "limit", "reasons_json": None,
            "outcome_source": "actual",
        },
    ]
    monkeypatch.setattr(plan_tracking, "read_df", lambda *a, **k: pd.DataFrame(rows))

    report = plan_tracking.actual_outcomes(
        AppSettings(), as_of=date(2026, 11, 17), engine=object()
    )

    assert len(report.outcomes) == 1
    outcome = report.outcomes[0]
    assert outcome.is_floating is True
    # 卖出净收入 480 + 剩余 60 股 × 12 = 1200，成本 1000 → +20%
    assert outcome.return_pct == pytest.approx(0.20, abs=1e-6)


# ---------------------------------------------------------------------------
# M：模拟仓快照必须带名称
# ---------------------------------------------------------------------------


def test_market_snapshot_carries_name(monkeypatch) -> None:
    """名称解析必须早于装载：add() 建快照时读 self.names，晚补就全是空串。"""
    from app.sim import engine as engine_mod

    idx = pd.date_range("2026-10-01", periods=3, freq="B")
    bars = pd.DataFrame(
        {
            "trade_date": idx,
            "open": [10.0, 10.5, 11.0],
            "high": [10.6, 11.0, 11.4],
            "low": [9.9, 10.4, 10.9],
            "close": [10.5, 11.0, 11.3],
            "volume": [1000.0, 1100.0, 1200.0],
            "amount": [1e6, 1.1e6, 1.2e6],
        }
    )

    def fake_read_df(stmt, params=None, **kw):
        sql = str(stmt)
        if "FROM instruments" in sql:
            return pd.DataFrame([{"code": "600011", "name": "华能国际"}])
        return bars

    monkeypatch.setattr(engine_mod, "read_df", fake_read_df)
    monkeypatch.setattr(engine_mod, "get_engine", lambda s: object())
    monkeypatch.setattr(engine_mod, "resolve_asset_type", lambda s, c: "stock")

    market = engine_mod.load_market_data(
        AppSettings(), ["600011"], start=date(2026, 10, 1), end=date(2026, 10, 10)
    )

    snap = market.snapshot("600011", idx[-1].date())
    assert snap is not None
    assert snap.name == "华能国际", "快照名称为空 → 模拟仓成交/持仓/日志只显示代码"


# ---------------------------------------------------------------------------
# N：次日跌停锚是最新收盘价
# ---------------------------------------------------------------------------


def test_limit_down_anchor_is_latest_close() -> None:
    """T 日收 10.0、T-1 日收 20.0：次日跌停按 10.0 算，不是 20.0。"""
    from app.analysis.indicators import a_share_price_limits

    latest_low, _ = a_share_price_limits(10.0, "600011", "华能国际")
    stale_low, _ = a_share_price_limits(20.0, "600011", "华能国际")

    assert latest_low == pytest.approx(9.0, abs=0.01)
    assert stale_low == pytest.approx(18.0, abs=0.01)
    assert latest_low != stale_low, "锚点错一天，跌停价会差一倍"


def test_order_plan_uses_last_close_for_limit(monkeypatch) -> None:
    """把 close 序列的倒数第二根设成极端值，跌停锚不应受影响。"""
    from app.analysis import order_plan

    captured: list[float] = []
    real_limits = order_plan.a_share_price_limits

    def spy(prev_close, code="", name=""):
        captured.append(float(prev_close))
        return real_limits(prev_close, code, name)

    monkeypatch.setattr(order_plan, "a_share_price_limits", spy)

    n = 60
    closes = [10.0] * n
    closes[-2] = 20.0  # 倒数第二根是异常值；最新价仍是 10.0
    idx = pd.date_range("2026-08-01", periods=n, freq="B")
    bars = pd.DataFrame(
        {
            "trade_date": idx,
            "open": closes,
            "high": [c * 1.01 for c in closes],
            "low": [c * 0.99 for c in closes],
            "close": closes,
        }
    )
    plan = order_plan.build_order_plan(
        code="600011",
        name="华能国际",
        asset_type="stock",
        action="buy",
        bars=bars,
        as_of=idx[-1].date(),
        equity=100_000.0,
        cash=100_000.0,
        settings=AppSettings(),
    )

    assert captured, "应当调用涨跌停约束"
    assert all(value == pytest.approx(10.0) for value in captured), (
        f"跌停锚必须是最新收盘价 10.0，实际用了 {captured}"
    )
    assert plan.last_price == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# 审计空态：checked 让「无矛盾」与「没东西可审」分得开
# ---------------------------------------------------------------------------


def test_sim_audit_reports_checked_count(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    monkeypatch.setattr("app.analysis.decision_audit.audit_range", lambda *a, **k: [])
    monkeypatch.setattr("app.web.api_evidence.fetch_scalar", lambda *a, **k: 0)
    # get_engine 是 fetch_scalar 的实参，会**先于**桩被执行；
    # 全套跑时前面的用例把环境配置指向不可达的库，这里必须一并挡掉。
    monkeypatch.setattr("app.web.api_evidence.get_engine", lambda *a, **k: None)

    response = TestClient(create_app(AppSettings())).get("/api/sim/audit?days=30")

    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert body["findings"] == []
    assert body["checked"] == 0, "没有台账时必须给 0，前端据此改口径而不是宣称一致"


def test_sim_audit_checked_counts_rows(monkeypatch) -> None:
    """有台账时 checked 必须如实给天数，否则前端会把「有台账无矛盾」也说成没东西可审。"""
    from fastapi.testclient import TestClient

    from app.web.app import create_app

    monkeypatch.setattr("app.analysis.decision_audit.audit_range", lambda *a, **k: [])
    monkeypatch.setattr("app.web.api_evidence.fetch_scalar", lambda *a, **k: 12)
    monkeypatch.setattr("app.web.api_evidence.get_engine", lambda *a, **k: None)

    body = TestClient(create_app(AppSettings())).get("/api/sim/audit?days=30").json()["data"]

    assert body["checked"] == 12

# ---------------------------------------------------------------------------
# P0-F：模拟仓结算 horizon 必须「最差的那只说话」，不是「任一有行情就推进」
# ---------------------------------------------------------------------------


def _horizon_market(series: dict[str, list[tuple[date, float]]], kinds: dict[str, str]):
    from app.sim.engine import MarketData

    market = MarketData()
    for code, points in series.items():
        frame = pd.DataFrame(
            {"trade_date": [d for d, _ in points], "close": [p for _, p in points]}
        )
        market.add(code, frame, asset_type=kinds[code], name=code)
    return market


def _horizon_runner(monkeypatch, market, state_rows: list[dict[str, Any]]):
    from app.sim.runner import SimRunner

    runner = SimRunner(AppSettings())
    monkeypatch.setattr("app.sim.runner.get_engine", lambda *a, **k: None)
    monkeypatch.setattr(
        "app.sim.runner.read_df", lambda *a, **k: pd.DataFrame(state_rows)
    )
    return runner, SimpleNamespace(market=market)


def _days(start: date, end: date) -> list[date]:
    from datetime import timedelta

    out, cur = [], start
    while cur <= end:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def test_settle_horizon_dragged_by_lagging_fund(monkeypatch) -> None:
    """基金净值滞后、其余标的照常前进时，horizon 必须停在基金那一天。

    修复前判据是「任一标的有行情」→ 返回 11-16，模拟仓给 009267 按成本价
    估值推进一个月，last_settle_date 越过缺口后永不重算。
    """
    from datetime import date as d

    lag = [(d(2026, 10, 20), 1.21), (d(2026, 10, 21), 1.2169)]
    fresh = [(d(2026, 10, 21), 4.18), (d(2026, 11, 16), 4.05)]
    market = _horizon_market({"009267": lag, "510300": fresh}, {"009267": "fund", "510300": "etf"})
    runner, engine = _horizon_runner(
        monkeypatch,
        market,
        [
            {"code": "009267", "data_type": "fund_nav", "adjust": "qfq", "last_date": d(2026, 10, 21)},
            {"code": "510300", "data_type": "etf_daily", "adjust": "qfq", "last_date": d(2026, 11, 16)},
        ],
    )
    days = _days(d(2026, 10, 20), d(2026, 11, 16))

    assert runner._settle_horizon(engine, days) == d(2026, 10, 21)


def test_settle_horizon_exempts_proven_suspension(monkeypatch) -> None:
    """水位已越过自身最后行情日 = 源确认停牌/退市，不该把整个模拟仓冻住。"""
    from datetime import date as d

    suspended = [(d(2026, 9, 30), 10.0)]
    fresh = [(d(2026, 11, 16), 4.05), (d(2026, 11, 17), 4.04)]
    market = _horizon_market(
        {"600011": suspended, "510300": fresh}, {"600011": "stock", "510300": "etf"}
    )
    runner, engine = _horizon_runner(
        monkeypatch,
        market,
        [
            {"code": "600011", "data_type": "stock_daily", "adjust": "qfq", "last_date": d(2026, 11, 17)},
            {"code": "510300", "data_type": "etf_daily", "adjust": "qfq", "last_date": d(2026, 11, 17)},
        ],
    )
    days = _days(d(2026, 11, 10), d(2026, 11, 17))

    assert runner._settle_horizon(engine, days) == d(2026, 11, 17)


def test_settle_horizon_blocks_when_watermark_not_advanced(monkeypatch) -> None:
    """同步失败（水位没越过）与源确认停牌必须分开：前者不许结算。"""
    from datetime import date as d

    failed = [(d(2026, 9, 30), 10.0)]
    fresh = [(d(2026, 11, 17), 4.04)]
    market = _horizon_market(
        {"600011": failed, "510300": fresh}, {"600011": "stock", "510300": "etf"}
    )
    runner, engine = _horizon_runner(
        monkeypatch,
        market,
        [
            {"code": "600011", "data_type": "stock_daily", "adjust": "qfq", "last_date": d(2026, 9, 30)},
            {"code": "510300", "data_type": "etf_daily", "adjust": "qfq", "last_date": d(2026, 11, 17)},
        ],
    )
    days = _days(d(2026, 11, 10), d(2026, 11, 17))

    assert runner._settle_horizon(engine, days) is None, "区间内没有一天能给 600011 估值"


def test_sync_watermark_uses_exact_adjust_key(monkeypatch) -> None:
    """ETF 存量 none/qfq 双键水位不同，必须取读库用的那条（qfq）。"""
    from datetime import date as d

    fresh = [(d(2026, 11, 17), 4.04)]
    market = _horizon_market({"510300": fresh}, {"510300": "etf"})
    runner, engine = _horizon_runner(
        monkeypatch,
        market,
        [
            {"code": "510300", "data_type": "etf_daily", "adjust": "none", "last_date": d(2026, 10, 22)},
            {"code": "510300", "data_type": "etf_daily", "adjust": "qfq", "last_date": d(2026, 11, 17)},
        ],
    )

    assert runner._sync_watermarks(engine, ["510300"]) == {"510300": d(2026, 11, 17)}
    assert runner._settle_horizon(engine, _days(d(2026, 11, 16), d(2026, 11, 17))) == d(2026, 11, 17)


def test_settle_horizon_not_dragged_by_late_listing(monkeypatch) -> None:
    """晚成立的基金只看它自己的最后行情日，早年「未上市」不拖 horizon。"""
    from datetime import date as d

    late = [(d(2020, 4, 10), 1.0), (d(2026, 11, 16), 1.2)]
    index = [(d(2020, 1, 2), 4000.0), (d(2026, 11, 17), 3976.0)]
    market = _horizon_market({"009267": late, "000300": index}, {"009267": "fund", "000300": "index"})
    runner, engine = _horizon_runner(
        monkeypatch,
        market,
        [
            {"code": "009267", "data_type": "fund_nav", "adjust": "qfq", "last_date": d(2026, 11, 16)},
            {"code": "000300", "data_type": "index_daily", "adjust": "none", "last_date": d(2026, 11, 17)},
        ],
    )
    days = _days(d(2020, 1, 2), d(2020, 1, 10)) + _days(d(2026, 11, 16), d(2026, 11, 17))

    assert runner._settle_horizon(engine, days) == d(2026, 11, 16)


def test_settle_horizon_waits_for_fund_t1_nav(monkeypatch) -> None:
    """基金净值 T-1（水位已推进到当日、源尚未披露）只落后 1 个交易日：必须等，不豁免。

    豁免它是为了让长期停牌不冻住整个模拟仓；一天内的正常时滞不适用，
    否则当天权益又会按成本价估——正是本条缺陷的轻量版。
    """
    from datetime import date as d

    fund = [(d(2026, 11, 16), 1.2075)]
    stock = [(d(2026, 11, 16), 4.05), (d(2026, 11, 17), 4.04)]
    market = _horizon_market({"009267": fund, "510300": stock}, {"009267": "fund", "510300": "etf"})
    runner, engine = _horizon_runner(
        monkeypatch,
        market,
        [
            {"code": "009267", "data_type": "fund_nav", "adjust": "qfq", "last_date": d(2026, 11, 17)},
            {"code": "510300", "data_type": "etf_daily", "adjust": "qfq", "last_date": d(2026, 11, 17)},
        ],
    )
    days = _days(d(2026, 11, 16), d(2026, 11, 17))

    assert runner._settle_horizon(engine, days) == d(2026, 11, 16)
