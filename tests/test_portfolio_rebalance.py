"""M-19：再平衡计时器只能被**实质性成交**重置。

回归背景：早先"距上次再平衡"用 `max(trade_date) FROM trades` 近似——
任何一笔 100 元小额买入都会重置 20 个交易日计时器，时间触发通道对
零碎成交账户几乎永不生效；且"小额买入"与"再平衡"语义不同。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.analysis.portfolio import (
    MATERIAL_TRADE_AMOUNT,
    _material_trade_floor,
    _trading_days_since_rebalance,
    trade_cash_amount,
)


class _StubSettings:
    """_trading_days_since_rebalance 只用 settings 取 engine 与日历。"""


class TestMaterialTradeFloor:
    """实质性成交门槛：绝对值与占比取最松者。"""

    def test_small_portfolio_uses_absolute_floor(self) -> None:
        # 2 万组合：1% = 200 元 < 1000 元 -> 用 1000 元
        assert _material_trade_floor(20_000) == MATERIAL_TRADE_AMOUNT

    def test_large_portfolio_uses_weight_floor(self) -> None:
        # 48 万组合：1% = 4800 元 > 1000 元 -> 用 4800 元
        assert _material_trade_floor(480_000) == pytest.approx(4800.0)
        assert _material_trade_floor(480_000) > MATERIAL_TRADE_AMOUNT

    def test_unknown_total_falls_back_to_absolute(self) -> None:
        assert _material_trade_floor(None) == MATERIAL_TRADE_AMOUNT
        assert _material_trade_floor(0) == MATERIAL_TRADE_AMOUNT


class TestTradingDaysSinceRebalance:
    """小额成交不得重置计时器。"""

    def _patch(self, monkeypatch, trades: list[tuple[date, float]], calendar_days: int = 5):
        """桩 read_df：模拟 `SELECT max(trade_date) ... WHERE amount >= :floor`。"""
        import app.analysis.portfolio as pf
        import app.data.calendar as cal_mod

        def _fake_read_df(stmt, params=None, *a, **k):
            floor = float((params or {}).get("floor", 0.0))
            material = [d for d, amt in trades if amt >= floor]
            return pd.DataFrame({"last_trade": [max(material)] if material else [None]})

        monkeypatch.setattr(pf, "read_df", _fake_read_df)
        monkeypatch.setattr(pf, "get_engine", lambda *a, **k: None)

        class _Cal:
            def trading_days(self, start, end):
                return [date(2026, 10, 1)] * calendar_days

        monkeypatch.setattr(cal_mod, "get_calendar", lambda engine: _Cal())

    def test_small_trades_do_not_reset_timer(self, monkeypatch) -> None:
        """只有 100 元级小额成交时：计时器不重置（返回 None -> 时间通道可触发）。"""

        self._patch(monkeypatch, [(date(2026, 10, 20), 100.0), (date(2026, 10, 21), 300.0)])
        result = _trading_days_since_rebalance(_StubSettings())  # type: ignore[arg-type]
        # 所有成交都低于门槛 -> max(trade_date) 行为 NULL -> 视作"没有调仓记录"
        assert result is None

    def test_material_trade_resets_timer(self, monkeypatch) -> None:
        """实质性成交正常重置计时器。"""
        self._patch(
            monkeypatch,
            [(date(2026, 10, 20), 100.0), (date(2026, 10, 21), 50_000.0)],
            calendar_days=7,
        )
        result = _trading_days_since_rebalance(_StubSettings())  # type: ignore[arg-type]
        assert result == 7

    def test_floor_query_filters_by_amount(self, monkeypatch) -> None:
        """下推的 SQL 必须带金额过滤（不能查出全部再自己筛）。"""
        import app.analysis.portfolio as pf

        captured: dict = {}

        def _fake_read_df(stmt, params=None, *a, **k):
            captured["sql"] = str(stmt)
            captured["params"] = params
            return pd.DataFrame({"last_trade": [None]})

        monkeypatch.setattr(pf, "read_df", _fake_read_df)
        monkeypatch.setattr(pf, "get_engine", lambda *a, **k: None)
        _trading_days_since_rebalance(_StubSettings(), total=480_000)  # type: ignore[arg-type]
        assert "amount >= :floor" in captured["sql"]
        assert captured["params"]["floor"] == pytest.approx(4800.0)

    def test_floor_query_without_total_uses_absolute(self, monkeypatch) -> None:
        import app.analysis.portfolio as pf

        captured: dict = {}

        def _fake_read_df(stmt, params=None, *a, **k):
            captured["params"] = params
            return pd.DataFrame({"last_trade": [None]})

        monkeypatch.setattr(pf, "read_df", _fake_read_df)
        monkeypatch.setattr(pf, "get_engine", lambda *a, **k: None)
        _trading_days_since_rebalance(_StubSettings())  # type: ignore[arg-type]
        assert captured["params"]["floor"] == MATERIAL_TRADE_AMOUNT


class TestExplicitWeightOverBudgetDisclosure:
    """M-20：显式权重超预算时，未设目标的持仓不能被"静默冻结"。

    回归背景：`default_target_weights` 在显式合计超预算时把预算按比例
    压给显式权重、剩余额度为 0——未设目标权重的持仓拿不到目标，
    下游按现状冻结。报告说"目标权益 60%"，用户照做后实际 80%+，
    而且没有任何提示：**方案与目标不一致，却没人告诉他**。
    """

    @staticmethod
    def _view(code: str, name: str, weight: float, target: float | None):
        from app.schemas import PositionView

        return PositionView(
            code=code, name=name, asset_type="fund",
            shares=1000, cost_price=1.0, price=1.0,
            market_value=weight * 100000.0, weight=weight, target_weight=target,
        )

    def _advice(self, settings, monkeypatch, views):
        from datetime import date as _date

        import app.analysis.market_score as ms
        import app.analysis.portfolio as pf

        monkeypatch.setattr(pf, "position_views", lambda s: (views, 100000.0))
        fake_market = type(
            "M", (), {"total_score": 45.0, "position_advice": "均衡",
                      "trade_date": _date(2026, 10, 22)}
        )()
        monkeypatch.setattr(ms, "compute_market_score", lambda *a, **k: fake_market)
        return pf.build_portfolio_advice(settings, persist=None) if False else pf.build_portfolio_advice(settings)

    def test_frozen_position_is_named_and_aggregate_is_honest(self, settings, monkeypatch) -> None:
        views = [
            # 两只债券基金的显式权重合计 80% > 固收预算（均衡档 25%）
            self._view("009267", "广发双债添利债券E", weight=0.40, target=0.40),
            self._view("016028", "兴华安悦纯债C", weight=0.40, target=0.40),
            # 未设目标权重：预算被占满后拿不到目标
            self._view("018846", "华泰保兴尊睿6个月持有债券A", weight=0.20, target=None),
        ]
        advice = self._advice(settings, monkeypatch, views)

        reason = next(s.reason for s in advice.suggestions if s.code == "018846")
        assert "未设目标权重" in reason, f"冻结持仓必须点名说明，实得：{reason}"
        assert "维持现状" in reason
        # 汇总必须反映**执行后的真实结果**：显式部分压到 F08 后的固收预算 20%，
        # 冻结持仓按现状 20% 保留 -> 合计 40%（而不是只报预算 20%）
        assert advice.target_fund_weight == pytest.approx(0.40, abs=0.01), (
            f"目标固收合计应包含冻结持仓（20%+20%=40%），实得 {advice.target_fund_weight:.1%}"
        )
        assert any("并不相同" in n for n in advice.notes), "必须披露与温度目标的偏离"

    def test_no_explicit_weights_no_frozen_note(self, settings, monkeypatch) -> None:
        views = [
            self._view("009267", "广发双债添利债券E", weight=0.60, target=None),
            self._view("008163", "南方标普红利低波50联接A", weight=0.40, target=None),
        ]
        advice = self._advice(settings, monkeypatch, views)
        assert not any("没有目标权重" in n for n in advice.notes), "没有显式权重时不该有冻结提示"


class TestTradeCashAmount:
    """L-7：trades.amount 是**净现金变动额**，不是含费成交额。"""

    def test_buy_adds_fee(self) -> None:
        assert trade_cash_amount(
            side="buy", shares=100, price=10.0, fee=5.0
        ) == pytest.approx(1005.0)

    def test_sell_subtracts_fee(self) -> None:
        assert trade_cash_amount(
            side="sell", shares=100, price=10.0, fee=5.0
        ) == pytest.approx(995.0)

    def test_invalid_side_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            trade_cash_amount(side="short", shares=1, price=1.0)
