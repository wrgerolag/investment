"""D 账户（事件因子受限 tilt）与启用闸门的测试（离线）。

两条最关键的断言：
1. **没有因子数据时不许调仓**（返回当前持仓，而不是空仓）；
2. **没有 pass 试验时 D 账户不许被装配**（配置说"想开"不算数）。
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from app.config import AdviceFollowSettings, AppSettings, SimAccountConfig, SimulationSettings
from app.sim.broker import SimPositionState
from app.sim.runner import SimRunner
from app.strategies.base import AccountView, BarHistory, MarketContext
from app.strategies.news_event import NewsEventTilt

DAY = date(2026, 10, 20)


def _bar(code: str, close: float = 3.0) -> BarHistory:
    frame = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp(DAY),
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 1_000_000,
            }
        ]
    )
    return BarHistory(frame, DAY, code=code)


def _context(
    *,
    factor: float | None = None,
    regime: str = "range",
    codes: tuple[str, ...] = ("510300", "510500", "009267"),
) -> MarketContext:
    return MarketContext(
        trade_date=DAY,
        bars={code: _bar(code) for code in codes},
        regimes={"__market__": SimpleNamespace(regime=regime)},
        factors={} if factor is None else {"market_dir": factor},
    )


def _account(*, equity: float = 20000.0, positions: dict | None = None) -> AccountView:
    return AccountView(
        account_id="D-news-event",
        cash=equity,
        equity=equity,
        peak_equity=equity,
        initial_cash=equity,
        positions=dict(positions or {}),
    )


def _decide(factor: float | None, *, regime: str = "range", account=None, params=None):
    strategy = NewsEventTilt(params)
    return strategy.decide(_context(factor=factor, regime=regime), account or _account())


# ---------------------------------------------------------------------------
# 没有因子：不调仓
# ---------------------------------------------------------------------------


def test_without_factor_it_holds_current_positions() -> None:
    position = SimPositionState(code="510300", shares=1000, cost_price=2.5, sellable=1000)
    decision = _decide(None, account=_account(positions={"510300": position}))

    assert decision.targets == {"510300": pytest.approx(0.15)}
    assert "不调仓" in decision.notes
    assert decision.reasons["510300"] == "无事件因子数据，维持现状"


def test_without_factor_and_without_positions_does_nothing() -> None:
    decision = _decide(None)

    assert decision.targets == {}
    assert "不调仓" in decision.notes


# ---------------------------------------------------------------------------
# 有因子：受限 tilt
# ---------------------------------------------------------------------------


def test_zero_factor_matches_regime_base() -> None:
    decision = _decide(0.0, regime="range")

    # 基准 50%，两个权益标的分半，其余放防御
    assert decision.targets["510300"] == pytest.approx(0.25)
    assert decision.targets["510500"] == pytest.approx(0.25)
    assert decision.targets["009267"] == pytest.approx(0.50)
    assert sum(decision.targets.values()) == pytest.approx(1.0)


def test_positive_factor_tilts_up_but_is_capped() -> None:
    decision = _decide(1.0, regime="range")

    # 0.5 + min(1.0*0.2, 0.05) = 0.55，而不是 0.7
    assert decision.adaptations["tilt"] == pytest.approx(0.05)
    assert decision.targets["510300"] == pytest.approx(0.275)
    assert decision.targets["009267"] == pytest.approx(0.45)


def test_negative_factor_tilts_down() -> None:
    decision = _decide(-1.0, regime="range")

    assert decision.adaptations["tilt"] == pytest.approx(-0.05)
    assert decision.targets["510300"] == pytest.approx(0.225)
    assert decision.targets["009267"] == pytest.approx(0.55)


def test_crisis_regime_goes_to_defense_despite_good_news() -> None:
    decision = _decide(1.0, regime="crisis")

    # 基准 0 + 5% = 5%（两个权益标的各 2.5%），其余 95% 防御
    assert decision.targets["510300"] == pytest.approx(0.025)
    assert decision.targets["510500"] == pytest.approx(0.025)
    assert decision.targets["009267"] == pytest.approx(0.95)


def test_single_asset_is_capped() -> None:
    decision = _decide(
        1.0,
        params={"equity_codes": ["510300"], "defense_code": "009267", "max_single_weight": 0.50},
    )

    assert decision.targets["510300"] == pytest.approx(0.50)
    assert decision.targets["009267"] == pytest.approx(0.50)


def test_missing_code_is_skipped_and_rest_goes_to_defense() -> None:
    strategy = NewsEventTilt()
    ctx = _context(factor=0.0, codes=("510300", "009267"))  # 510500 没行情

    decision = strategy.decide(ctx, _account())

    assert "510500" not in decision.targets
    assert decision.targets["510300"] == pytest.approx(0.25)
    assert decision.targets["009267"] == pytest.approx(0.75)


def test_notes_mention_factor_and_target() -> None:
    decision = _decide(0.5, regime="uptrend")

    assert "+0.500" in decision.notes
    assert "权益目标" in decision.notes
    assert decision.adaptations["factor"] == pytest.approx(0.5)


def test_strategy_declares_its_gate() -> None:
    assert NewsEventTilt.requires_trial == "news_event"


# ---------------------------------------------------------------------------
# 闸门：没有 pass 试验就不装配 D
# ---------------------------------------------------------------------------


def _settings_with_d(*, enabled: bool = True) -> AppSettings:
    accounts = [
        SimAccountConfig(id="A-trend-guard", name="A", strategy="trend-guard"),
        SimAccountConfig(id="B-inv-vol", name="B", strategy="inv-vol"),
        SimAccountConfig(id="C-dual-momentum", name="C", strategy="dual-momentum"),
    ]
    simulation = SimulationSettings(
        accounts=accounts,
        # 本文件只验 D 账户闸门。E（条件单跟单）默认装配，且装配时要查推荐标的池，
        # 关掉它才能让这几个用例保持"纯配置、不连库"。E 的装配见 test_sim_advice.py。
        advice_follow=AdviceFollowSettings(enabled=False),
        news_event_account=SimAccountConfig(
            id="D-news-event",
            name="D",
            strategy="news-event",
            enabled=enabled,
            universe=["510300", "009267"],
        ),
    )
    return AppSettings(simulation=simulation)


def test_event_account_is_not_loaded_without_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.analysis.news_factor.factor_approved", lambda *args, **kwargs: False)
    runner = SimRunner(_settings_with_d())

    accounts = runner.accounts()

    assert [account.id for account in accounts] == ["A-trend-guard", "B-inv-vol", "C-dual-momentum"]
    assert runner.event_account_blocked is True


def test_event_account_is_loaded_after_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.analysis.news_factor.factor_approved", lambda *args, **kwargs: True)
    runner = SimRunner(_settings_with_d())

    accounts = runner.accounts()

    assert [account.id for account in accounts] == [
        "A-trend-guard",
        "B-inv-vol",
        "C-dual-momentum",
        "D-news-event",
    ]
    assert runner.event_account_blocked is False


def test_disabled_event_account_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.analysis.news_factor.factor_approved", lambda *args, **kwargs: True)
    runner = SimRunner(_settings_with_d(enabled=False))

    assert len(runner.accounts()) == 3
    assert runner.event_account_blocked is False


# ---------------------------------------------------------------------------
# 因子注入：只在"当天有值"时出现
# ---------------------------------------------------------------------------


def test_engine_factor_is_bounded_asof() -> None:
    from app.sim.engine import MarketData, SimEngine

    engine = SimEngine(_settings_with_d(enabled=False))
    market = MarketData()
    market.factors["market_dir"] = {DAY: 0.42}
    engine.market = market

    assert engine._factors_for(DAY) == {"market_dir": 0.42}
    # M-27：默认窗口 1 天——只覆盖"谷时抽取晚于当日收盘"的流水线延迟，
    # 不再允许多日陈旧（旧默认 3 天会让过时消息持续影响仓位）。
    assert engine._factors_for(date(2026, 10, 21)) == {"market_dir": 0.42}  # 晚 1 天：抽取延迟
    # 超出窗口就是没有数据，绝不无限往前填
    assert engine._factors_for(date(2026, 10, 22)) == {}


class TestFactorFreshnessWindow:
    """M-27：因子新鲜度窗口默认 1 天（流水线延迟），不是 3 天（多日陈旧）。

    回归背景：config 默认 3 天，与 README/base.py「没数据就不调仓」的
    承诺矛盾——一条过时消息能持续多日影响仓位，而文档告诉用户不会。
    """

    def test_default_window_is_one_day(self) -> None:
        from app.config import SimulationSettings

        assert SimulationSettings().factor_max_age_days == 1

    def test_market_data_factor_as_of_lookup(self) -> None:
        """as-of 查找：窗口内取最近，窗口外返回 None（不是 0）。"""
        from datetime import date

        from app.sim.engine import MarketData

        market = MarketData()
        market.factors["market_dir"] = {date(2026, 10, 19): 0.5}  # 周一

        # 当天有值 -> 用当天
        assert market.factor("market_dir", date(2026, 10, 19), max_age_days=1) == 0.5
        # 晚 1 天（抽取延迟）-> 仍可用
        assert market.factor("market_dir", date(2026, 10, 20), max_age_days=1) == 0.5
        # 晚 2 天（周末场景，周一决策用上周五因子）-> 超出 1 天窗口，没有数据
        assert market.factor("market_dir", date(2026, 10, 21), max_age_days=1) is None
        # 未来日期的因子绝不能被取到（前视）
        assert market.factor("market_dir", date(2026, 10, 18), max_age_days=1) is None
        # 窗口内取**最近**的一个
        market.factors["market_dir"][date(2026, 10, 20)] = -0.3
        assert market.factor("market_dir", date(2026, 10, 20), max_age_days=1) == -0.3


class TestEventGateFreshness:
    """L-29：历史 pass 不能永久打开 D 账户。

    只认 **当前 prompt 版本** 且未超过 `PASS_MAX_AGE_DAYS` 的 pass；
    版本不一致、缺时间、过期都按未过线处理。
    """

    @staticmethod
    def _row(*, version: str = "v4", days_ago: int = 10) -> dict:
        import json
        from datetime import datetime, timedelta

        return {
            "config_json": json.dumps({"prompt_version": version}),
            "created_at": datetime.now() - timedelta(days=days_ago),
        }

    def _patch(self, monkeypatch: pytest.MonkeyPatch, row: dict | None) -> None:
        import app.db

        monkeypatch.setattr(app.db, "fetch_one", lambda *a, **k: row)

    def test_current_version_and_fresh_pass_is_approved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.analysis.news_factor import factor_approved

        self._patch(monkeypatch, self._row(version="v4", days_ago=10))
        assert factor_approved(object(), current_version="v4") is True

    def test_old_prompt_version_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.analysis.news_factor import factor_approved

        self._patch(monkeypatch, self._row(version="v3", days_ago=10))
        assert factor_approved(object(), current_version="v4") is False

    def test_expired_pass_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.analysis.news_factor import PASS_MAX_AGE_DAYS, factor_approved

        self._patch(
            monkeypatch,
            self._row(version="v4", days_ago=PASS_MAX_AGE_DAYS + 1),
        )
        assert factor_approved(object(), current_version="v4") is False

    def test_no_pass_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.analysis.news_factor import factor_approved

        self._patch(monkeypatch, None)
        assert factor_approved(object(), current_version="v4") is False

    def test_gate_status_explains_version_mismatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        import app.db
        from app.analysis.news_factor import gate_status

        row = self._row(version="v3", days_ago=10)
        monkeypatch.setattr(app.db, "fetch_one", lambda *a, **k: row)
        monkeypatch.setattr(
            app.db,
            "fetch_all",
            lambda *a, **k: [{"verdict": "pass", "n": 1}],
        )
        status = gate_status(object())
        assert status["approved"] is False
        assert "v3" in str(status["reason"]) or "版本" in str(status["reason"])
        assert "config_json" in json.dumps(status, default=str)
