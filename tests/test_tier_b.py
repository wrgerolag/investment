"""Tier B（提高期望收益）落地测试：F-TB1 基金择时 / F-TB2 组合波动+回撤 / F-TB3 主题回填。

全部离线（不连库、不联网）：纯函数直接测，依赖价格序列的函数用 monkeypatch 注入合成数据。
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from app.analysis import holding_advisor, portfolio, signals
from app.analysis import prices as prices_mod
from app.data.universe import infer_theme
from app.strategies.base import AccountView
from app.utils.numbers import TRADING_DAYS_PER_YEAR

# ---------------------------------------------------------------------------
# 合成数据工具
# ---------------------------------------------------------------------------


def _series(values: list[float]) -> pd.Series:
    idx = pd.date_range("2024-01-01", periods=len(values), freq="D")
    return pd.Series(values, index=idx)


def _nav_frame(n: int = 200, *, trend: float = 0.001, seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    base = 1.0 + np.arange(n) * trend
    noise = rng.normal(0, 0.002, n)
    closes = base + noise
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    return pd.DataFrame({"trade_date": idx, "close": closes})


# ---------------------------------------------------------------------------
# F-TB1：基金独立技术择时
# ---------------------------------------------------------------------------


def test_moving_average_signal_fund_window():
    """基金用更长双均线周期（fast=60/slow=120）也能正常产出信号。"""
    rising = _series(list(np.linspace(1.0, 2.0, 200) + np.random.default_rng(2).normal(0, 0.001, 200)))
    out = signals.moving_average_signal(rising, fast=60, slow=120, confirm_days=2)
    assert out["signal"] in {"buy", "sell", "hold"}
    # 长周期窗口需要 >= slow+ 个数据点，200 足够，不应回退到 hold(数据不足)
    assert "数据不足" not in out["reason"]


def test_generate_signals_includes_fund(monkeypatch, settings):
    """generate_signals 现在把 watchlist.funds 纳入双均线/RSI 计划。"""
    codes_seen: set[str] = set()

    def fake_load_close_series(s, code, **kw):
        # 任意代码都给一段上涨序列，确保能产生信号
        return _series(list(np.linspace(1.0, 1.5, 200)))

    monkeypatch.setattr(signals, "load_close_series", fake_load_close_series)
    monkeypatch.setattr(
        signals, "market_temperature_signals", lambda *a, **k: []
    )
    out = signals.generate_signals(settings, include_market=False, persist=False)
    for sig in out:
        codes_seen.add(sig.code)
    assert "110022" in codes_seen, f"基金应被纳入信号计划，实际：{sorted(codes_seen)}"


def test_position_levels_fund_uses_nav(monkeypatch, settings):
    """_position_levels 对基金 NAV 给出真实止损/止盈/建仓区（W1：锚定成本与峰值）。

    止损是「自峰值回撤」的移动止损（在现价下方）；止盈锚定**成本价** +8%/+15%，
    而不是当日价——早先用当日价×系数推导再拿当日价去比，止损止盈是数学死分支。
    """
    captured: dict[str, Any] = {}

    def fake_load_price_frame(s, code, **kw):
        captured["code"] = code
        return _nav_frame(160, trend=0.001, seed=3)

    monkeypatch.setattr(prices_mod, "load_price_frame", fake_load_price_frame)
    lvl = holding_advisor._position_levels(
        "110022", settings, name="易方达消费行业股票", asset_type="fund", ref_price=1.0
    )
    assert lvl is not None
    assert captured["code"] == "110022"
    assert lvl["ref_price"] == 1.0
    assert lvl["stop_price"] < lvl["price"], "移动止损应在现价下方"
    assert lvl["peak_price"] >= round(lvl["price"], 4), "峰值不低于现价（同精度比较）"
    assert len(lvl["take_profit_prices"]) == 2
    # 止盈锚定成本价 1.0（+8%/+15%），与已上涨的现价无关
    assert lvl["take_profit_prices"][0] == pytest.approx(1.08)
    assert lvl["take_profit_prices"][1] == pytest.approx(1.15)
    assert lvl["entry_trigger"] > 0


def test_position_levels_flat_nav_none(monkeypatch, settings):
    """货币/短债类 NAV 近乎直线（零波动）时返回 None，保留兜底行为。"""
    monkeypatch.setattr(
        prices_mod,
        "load_price_frame",
        lambda s, code, **kw: pd.DataFrame(
            {"trade_date": pd.date_range("2024-01-01", periods=160, freq="D"), "close": [1.0] * 160}
        ),
    )
    assert holding_advisor._position_levels("511990", settings) is None


def test_holding_advisor_fund_gets_levels(monkeypatch, settings):
    """持仓顾问对基金持仓补上真实价位（不再只有兜底温度方向）。"""
    monkeypatch.setattr(prices_mod, "load_price_frame", lambda s, code, **kw: _nav_frame(160, trend=0.001, seed=5))
    view = SimpleNamespace(
        code="110022", name="某基金", asset_type="fund", weight=0.2, target_weight=0.2,
        price=1.2, market_value=1000.0, profit_pct=5.0, is_locked=lambda: False,
    )
    item = holding_advisor._item_from_holding(view, settings, market_score=50.0)
    assert item["stop_price"] is not None, "基金持仓应有止损价"
    assert item["take_profit"] and len(item["take_profit"]) == 2
    assert "NAV" in item["reason"], "基金信号应诚实标注基于 NAV（T-1）"


# ---------------------------------------------------------------------------
# W1：移动止损 / 成本锚定止盈 —— 修复「止损止盈是数学死分支」
# ---------------------------------------------------------------------------


def test_trailing_stop_fires_after_drawdown_from_peak(monkeypatch, settings):
    """先涨到峰值再回撤：移动止损应被真实跌破并触发卖出（旧口径永假）。"""
    closes = list(np.linspace(1.0, 2.0, 100)) + list(np.linspace(2.0, 1.5, 60))
    idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
    frame = pd.DataFrame({"trade_date": idx, "close": closes})
    monkeypatch.setattr(prices_mod, "load_price_frame", lambda s, code, **kw: frame)
    lvl = holding_advisor._position_levels(
        "110022", settings, name="某股票基金", asset_type="fund",
        ref_price=1.0, buy_date=idx[0].date(),
    )
    assert lvl is not None
    assert lvl["peak_price"] == pytest.approx(2.0, abs=0.02)
    assert lvl["stop_price"] > lvl["price"], "回撤后止损线应已高于现价（即被跌破）"
    action, urgency, reason = holding_advisor._advise(
        price=lvl["price"], ma20=lvl["ma20"], market_score=50.0,
        entry_trigger=lvl["entry_trigger"], entry_limit=None,
        stop_price=lvl["stop_price"], take_profit_prices=lvl["take_profit_prices"],
        current_weight=0.2, target_weight=0.2,
    )
    assert action == "sell" and urgency == "high"
    assert "移动止损" in reason


def test_trailing_stop_not_triggered_at_new_high(monkeypatch, settings):
    """一路上涨创新高：止损随峰值上移但始终在现价下方，不会误杀长牛持仓。"""
    monkeypatch.setattr(
        prices_mod, "load_price_frame",
        lambda s, code, **kw: _nav_frame(200, trend=0.002, seed=13),
    )
    lvl = holding_advisor._position_levels(
        "110022", settings, name="某股票基金", asset_type="fund", ref_price=1.0
    )
    assert lvl is not None
    assert lvl["stop_price"] < lvl["price"], "创新高时止损应在现价下方，不触发卖出"


def test_position_levels_no_cost_anchor_returns_none_prices(monkeypatch, settings):
    """无成本锚点：不冒充随当日价漂移的假止损/止盈，只保留建仓区（诚实降级）。"""
    monkeypatch.setattr(
        prices_mod, "load_price_frame",
        lambda s, code, **kw: _nav_frame(160, trend=0.001, seed=11),
    )
    lvl = holding_advisor._position_levels(
        "110022", settings, name="某股票基金", asset_type="fund"
    )
    assert lvl is not None
    assert lvl["ref_price"] is None
    assert lvl["stop_price"] is None
    assert lvl["take_profit_prices"] == []
    assert lvl["entry_trigger"] > 0


def test_take_profit_suppressed_within_target_weight():
    """长期持仓仍在目标权重内：即便已过止盈线也不反复 nag（落袋靠再平衡）。"""
    action, _urgency, reason = holding_advisor._advise(
        price=1.2, ma20=1.1, market_score=50.0,
        entry_trigger=1.0, entry_limit=None,
        stop_price=1.05, take_profit_prices=[1.08, 1.15],
        current_weight=0.20, target_weight=0.20,
    )
    assert action == "hold"
    assert "止盈目标" not in reason


def test_take_profit_fires_when_overweight():
    """超配 + 到达止盈线：据此建议分批减仓落袋（与再平衡口径一致）。"""
    action, _urgency, reason = holding_advisor._advise(
        price=1.2, ma20=1.1, market_score=50.0,
        entry_trigger=1.0, entry_limit=None,
        stop_price=1.05, take_profit_prices=[1.08, 1.15],
        current_weight=0.30, target_weight=0.20,
    )
    assert action == "reduce"
    assert "止盈目标" in reason


# ---------------------------------------------------------------------------
# F-TB2：组合波动率目标 + 回撤硬止损
# ---------------------------------------------------------------------------


def test_estimate_portfolio_vol(monkeypatch, settings):
    """协方差不可用时的退化路径：加权日波动 × 分散化因子 × √244。

    协方差路径由 tests/test_tail_risk.py 单独覆盖；这里强制矩阵不可用，
    确保「数据不足时退回保守近似」这条兜底路径始终可算且口径不变。
    """

    def fake_asset_vol(s, code, **kw):
        return 0.02  # 固定日波动 2%

    monkeypatch.setattr(portfolio, "_asset_daily_vol", fake_asset_vol)
    monkeypatch.setattr(portfolio, "_portfolio_return_matrix", lambda *a, **k: None)
    views = [
        SimpleNamespace(code="000001", market_value=6000.0),
        SimpleNamespace(code="600519", market_value=4000.0),
    ]
    detail = portfolio.estimate_portfolio_vol_detail(settings, views, total=10000.0)
    est, estimated = detail.annualized, detail.estimated
    assert estimated is True
    assert detail.method == "sum_weighted_vol"
    # 加权日波动 = 0.02；分散化 n=2 → 1-0.4*(1-0.5)=0.8；年化 ×√244（全库统一口径）
    expected = 0.02 * 0.8 * (TRADING_DAYS_PER_YEAR ** 0.5)
    assert abs(est - expected) < 1e-6


def test_compress_targets_vol(monkeypatch, settings):
    """波动超目标 → 按比例压缩目标权重（只向下、不杠杆）。"""
    views = [SimpleNamespace(code="000001", asset_type="stock", name="平安银行", market_value=6000.0)]
    targets = {"000001": 0.80}
    new_targets, vol_trig, dd_trig, notes = portfolio._compress_targets_for_risk(
        settings, views, targets,
        est_vol=0.24, vol_estimated=True, port_dd=None, dd_estimated=False,
    )
    assert vol_trig is True
    assert dd_trig is False
    scale = settings.strategy.target_vol / 0.24
    assert abs(new_targets["000001"] - 0.80 * scale) < 1e-9


def test_compress_targets_drawdown(monkeypatch, settings):
    """代理回撤跌破硬止损线 → 权益压到防守上限。"""
    views = [
        SimpleNamespace(code="000001", asset_type="stock", name="平安银行", market_value=6000.0),
        SimpleNamespace(code="110022", asset_type="fund", name="某股票基金", market_value=4000.0),
    ]
    targets = {"000001": 0.50, "110022": 0.30}  # 权益合计 0.80
    new_targets, vol_trig, dd_trig, notes = portfolio._compress_targets_for_risk(
        settings, views, targets,
        est_vol=None, vol_estimated=False, port_dd=-0.20, dd_estimated=True,
    )
    assert dd_trig is True
    equity = sum(v for c, v in new_targets.items() if portfolio._is_equity_code(settings, views, c))
    assert abs(equity - settings.scoring.defend_stock_cap) < 1e-9


# ---------------------------------------------------------------------------
# F-TB3：主题回填
# ---------------------------------------------------------------------------


def test_infer_theme_keyword():
    """infer_theme 名称启发式命中返回 (theme, 'keyword')。"""
    assert infer_theme("510300", "沪深300ETF")[0] == "宽基"
    assert infer_theme("512660", "国泰中证军工ETF")[0] == "军工"
    assert infer_theme("511990", "华宝现金添益货币")[0] == "货币"
    assert infer_theme("159919", "嘉实沪深300ETF联接")[0] == "宽基"


def test_infer_theme_unknown_none():
    """无法命中返回 (None, None)，绝不假装已分类。"""
    theme, src = infer_theme("123456", "某不知名基金")
    assert theme is None and src is None


def test_infer_theme_manual_priority():
    """人工标注优先，且 source='manual'。"""
    theme, src = infer_theme("510300", "沪深300ETF", existing="半导体")
    assert theme == "半导体" and src == "manual"


def test_portfolio_drawdown_proxy_coverage(monkeypatch, settings):
    """覆盖不足 80% 不估计；覆盖足够时按已加载权重归一（缺失标的按同回撤外推）。"""

    def fake_load(s, code, **kw):
        if code == "600519":
            return None
        # 前 30 天 100、后 30 天 80 → 相对高点回撤 -20%
        closes = [100.0] * 30 + [80.0] * 30
        idx = pd.date_range("2024-01-01", periods=len(closes), freq="D")
        return pd.DataFrame({"trade_date": idx, "close": closes})

    monkeypatch.setattr(portfolio, "load_price_frame", fake_load)

    covered = [
        SimpleNamespace(code="000001", market_value=900.0),
        SimpleNamespace(code="600519", market_value=100.0),
    ]
    dd, est = portfolio.portfolio_drawdown_proxy(settings, covered, total=1000.0)
    assert est is True
    assert abs(dd - (-0.20)) < 1e-9

    thin = [
        SimpleNamespace(code="000001", market_value=600.0),
        SimpleNamespace(code="600519", market_value=400.0),
    ]
    dd2, est2 = portfolio.portfolio_drawdown_proxy(settings, thin, total=1000.0)
    assert est2 is False, "覆盖率 60% 时宁可不估计，也不返回失真回撤"
    assert dd2 == 0.0


def test_compress_targets_vol_keeps_fixed_income(settings):
    """波动压缩只砍权益袖口，固收（分散器）保持不变。"""
    views = [
        SimpleNamespace(code="000001", asset_type="stock", name="平安银行", market_value=6000.0),
        SimpleNamespace(code="110022", asset_type="fund", name="某债券基金", market_value=4000.0),
    ]
    targets = {"000001": 0.60, "110022": 0.40}
    new_targets, vol_trig, _, _ = portfolio._compress_targets_for_risk(
        settings, views, targets,
        est_vol=0.24, vol_estimated=True, port_dd=None, dd_estimated=False,
    )
    assert vol_trig is True
    assert abs(new_targets["000001"] - 0.30) < 1e-9, "权益应按 scale=0.5 压缩"
    assert new_targets["110022"] == 0.40, "固收袖口不应跟着压缩"


# ---------------------------------------------------------------------------
# Tier D：target_vol 在 regime_adaptive 下必须真正生效
# ---------------------------------------------------------------------------


def test_target_vol_effective_under_regime_adaptive(settings):
    """三套策略都应把配置 target_vol 作为 regime 档位的系数。"""
    from app.strategies import build_strategy
    from app.strategies.base import AccountView, MarketContext

    ctx = MarketContext(trade_date=date(2024, 6, 3))
    account = AccountView(account_id="T", equity=10000, peak_equity=10000)
    for name, default in (("trend-guard", 0.12), ("dual-momentum", 0.12), ("inv-vol", 0.11)):
        low = build_strategy(name, {"target_vol": default / 2}).decide(ctx, account)
        high = build_strategy(name, {"target_vol": default}).decide(ctx, account)
        assert low.adaptations["target_vol"] < high.adaptations["target_vol"], name


# ---------------------------------------------------------------------------
# F-TB2：组合风控 wrapper
# ---------------------------------------------------------------------------


def _overlay_ctx(vols: dict[str, float], regime: str = "range"):
    """构造带 BarHistory 的上下文；vols 是年化波动（用交替涨跌近似）。"""
    from types import SimpleNamespace

    from app.strategies.base import BarHistory, MarketContext

    n = 80
    bars = {}
    for code, annual_vol in vols.items():
        daily = annual_vol / (252 ** 0.5)
        closes = [1.0]
        for i in range(1, n):
            closes.append(closes[-1] * (1 + (daily if i % 2 else -daily)))
        frame = pd.DataFrame(
            {"trade_date": pd.date_range("2024-01-01", periods=n, freq="D"), "close": closes}
        )
        bars[code] = BarHistory(frame, decision_day=date(2024, 3, 20), code=code)
    return MarketContext(trade_date=date(2024, 3, 20), bars=bars, regimes={"__market__": SimpleNamespace(regime=regime)})


def _overlay(targets: dict[str, float], account, ctx, **params):
    from app.strategies.base import StrategyDecision
    from app.strategies.risk_overlay import RiskOverlay

    overlay = RiskOverlay({"inner": "trend-guard", **params})
    overlay.inner.decide = lambda c, a: StrategyDecision(trade_date=c.trade_date, targets=dict(targets))
    return overlay.decide(ctx, account)


def test_risk_overlay_vol_only_scales_equity():
    ctx = _overlay_ctx({"000001": 0.30, "511010": 0.03})
    account = AccountView(account_id="T", equity=10000, peak_equity=10000)
    decision = _overlay(
        {"000001": 0.80, "511010": 0.20},
        account,
        ctx,
        target_vol=0.12,
        vol_window=60,
        fixed_income_codes=["511010"],
    )
    equity = decision.targets["000001"]
    assert equity < 0.80, "权益袖口应被波动目标压缩"
    assert decision.targets["511010"] == 0.20, "固收袖口不应被压缩"
    assert "组合波动" in decision.notes


def test_risk_overlay_drawdown_protect_and_release():
    ctx = _overlay_ctx({"000001": 0.02, "511010": 0.02})
    crashed = AccountView(account_id="T", equity=9500, peak_equity=12000)  # -20.8%
    decision = _overlay(
        {"000001": 0.60, "511010": 0.40},
        crashed,
        ctx,
        enable_vol_control=False,
        portfolio_max_drawdown=-0.15,
        release_drawdown=-0.075,
        defend_equity_cap=0.30,
        fixed_income_codes=["511010"],
    )
    assert abs(decision.targets["000001"] - 0.30) < 1e-9, "权益应压到防御上限"
    assert decision.targets["511010"] == 0.40
    assert "回撤保护" in decision.notes

    recovered = AccountView(account_id="T", equity=11400, peak_equity=12000)  # -5%
    released = _overlay(
        {"000001": 0.60, "511010": 0.40},
        recovered,
        ctx,
        enable_vol_control=False,
        portfolio_max_drawdown=-0.15,
        release_drawdown=-0.075,
        defend_equity_cap=0.30,
        release_regimes=["range", "uptrend"],
        fixed_income_codes=["511010"],
    )
    assert released.targets["000001"] == 0.60, "回撤收敛 + 状态允许后应解除保护"
    assert "回撤保护" not in released.notes


def test_risk_overlay_insufficient_data_no_scale():
    from app.strategies.base import MarketContext

    ctx = MarketContext(trade_date=date(2024, 3, 20), bars={}, regimes={})
    account = AccountView(account_id="T", equity=10000, peak_equity=10000)
    decision = _overlay({"000001": 0.50}, account, ctx, target_vol=0.12)
    assert decision.targets["000001"] == 0.50, "取不到波动就不缩放，绝不假装安全"


def test_position_levels_fixed_income_exempt(monkeypatch, settings):
    """F-TB1 边界：债券基金/债券 ETF 不做股票式择时，直接返回 None。"""
    monkeypatch.setattr(
        prices_mod, "load_price_frame", lambda s, code, **kw: _nav_frame(160, trend=0.0005, seed=7)
    )
    assert (
        holding_advisor._position_levels(
            "009267", settings, name="广发双债添利债券E", asset_type="fund"
        )
        is None
    ), "债券基金应豁免"
    assert (
        holding_advisor._position_levels("511010", settings, name="国债ETF", asset_type="etf")
        is None
    ), "债券 ETF 应豁免"
    # 权益基金仍应给出价位
    assert (
        holding_advisor._position_levels(
            "110022", settings, name="易方达消费行业股票", asset_type="fund"
        )
        is not None
    )


def test_dedupe_theme_branch_limits_concentration(settings):
    """F-TB3 验收：theme 非 NULL 后，去重走「主题」分支而非相关性聚类。"""
    from app.analysis.concentration import dedupe_candidates

    candidates = [
        {"code": "512660", "name": "军工ETF", "score": 80.0, "theme": "军工", "weight": 0.20},
        {"code": "512710", "name": "军工龙头ETF", "score": 70.0, "theme": "军工", "weight": 0.20},
        {"code": "510300", "name": "沪深300ETF", "score": 60.0, "theme": "宽基", "weight": 0.20},
    ]
    kept, dropped = dedupe_candidates(candidates, settings, correlation_getter=lambda a, b: None)
    codes = [item["code"] for item in kept]
    assert "512660" in codes, "同主题只留评分最高者"
    assert "512710" not in codes
    assert "510300" in codes, "不同主题不应被牵连"
    assert any("主题集中度超限" in item["reason"] for item in dropped)


def test_dual_momentum_top_n_is_wired():
    """代码层证明 top_n 生效：4 只标的、top_n=1 vs 2 的持仓数不同。

    这条测试用于区分「参数没接进代码」与「当前 universe 只有 1 只能过闸门」
    ——C 账户的 top_n 三档同值是后者，不是代码 bug。
    """
    from app.strategies import build_strategy
    from app.strategies.base import AccountView, BarHistory, MarketContext

    n = 220
    bars = {}
    for idx, code in enumerate(("A1", "A2", "A3", "A4")):
        closes = [1.0 * (1.002 - idx * 0.0002) ** i for i in range(n)]
        frame = pd.DataFrame(
            {"trade_date": pd.date_range("2023-01-01", periods=n, freq="D"), "close": closes}
        )
        bars[code] = BarHistory(frame, decision_day=date(2023, 9, 1), code=code)
    ctx = MarketContext(trade_date=date(2023, 9, 1), bars=bars, regimes={})
    account = AccountView(account_id="T", equity=10000, peak_equity=10000)

    one = build_strategy("dual-momentum", {"top_n": 1, "regime_adaptive": False}).decide(ctx, account)
    two = build_strategy("dual-momentum", {"top_n": 2, "regime_adaptive": False}).decide(ctx, account)
    assert sum(1 for w in one.targets.values() if w > 1e-9) == 1
    assert sum(1 for w in two.targets.values() if w > 1e-9) == 2
