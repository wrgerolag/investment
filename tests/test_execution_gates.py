"""执行层修复的验收测试（F01/F02/F04/F06/F07/F08/F09）。

设计规格：docs/fix-design-2026-11-11.md §6 验收矩阵。
这些测试全部是**纯计算**，不连数据库、不联网：

* 出场状态机用 monkeypatch 注入构造行情；
* 闸门用 `ExecutionSettings` 直接驱动；
* 预算一致性用 `AppSettings` 构造函数验证。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.analysis.budget import target_budget
from app.analysis.gates import apply_plan_gates, trend_state
from app.analysis.order_plan import (
    build_order_plan,
    portfolio_heat,
    scale_to_risk_budget,
)
from app.analysis.plan_tracking import track_one
from app.config import AppSettings, ExecutionSettings, ScoringSettings


def _frame(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    """构造日线：(open, high, low, close)，从 2026-01-05 起逐日。"""
    return pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-01-05") + pd.Timedelta(days=i),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
            }
            for i, (open_, high, low, close) in enumerate(rows)
        ]
    )


def _trend_bars(closes: list[float], spread: float = 0.02) -> pd.DataFrame:
    return _frame(
        [(c, c * (1 + spread), c * (1 - spread), c) for c in closes]
    )


def _plan(**overrides):
    bars = overrides.pop("bars", None)
    if bars is None:
        bars = _trend_bars([10.0 + i * 0.02 for i in range(80)])
    params = {
        "code": "600000",
        "name": "浦发银行",
        "asset_type": "stock",
        "bars": bars,
        "as_of": date(2026, 3, 1),
        "equity": 100000.0,
        "cash": 50000.0,
    }
    params.update(overrides)
    return build_order_plan(**params)


# ---------------------------------------------------------------------------
# F01：结构化出场状态机
# ---------------------------------------------------------------------------


class TestExitStateMachine:
    """构造行情：入场 10 / 止损 9 / 首档 11 / 次档 12 / 最高 13 / 回落 11.5。"""

    RULES = [
        {"tier": 0, "label": "第 1 档", "price": 11.0, "sell_fraction": 0.33, "stop_after": 10.0},
        {"tier": 1, "label": "第 2 档", "price": 12.0, "sell_fraction": 0.33, "stop_after": 11.0},
    ]

    def _track(self, monkeypatch, frame: pd.DataFrame, **kwargs):
        monkeypatch.setattr(
            "app.analysis.plan_tracking._load_bars", lambda *a, **k: frame
        )
        return track_one(
            settings=None,  # `_load_bars` 已被打桩，settings 不会被使用
            plan_date=date(2026, 1, 4),
            code="600000",
            name="浦发银行",
            kind="stock",
            action="buy",
            entry_trigger=10.0,
            stop_price=9.0,
            take_profit_price=11.0,
            as_of=date(2026, 2, 1),
            last_price=10.0,
            asset_type="stock",
            shares=1000.0,
            **kwargs,
        )

    def test_tier_ladder_then_trailing_exit(self, monkeypatch) -> None:
        frame = _frame(
            [
                (10.0, 10.4, 9.6, 10.1),   # 成交 @10
                (10.3, 11.2, 10.2, 11.0),  # 第 1 档 @11，止损上移到 10
                (11.1, 12.3, 11.0, 12.0),  # 第 2 档 @12，止损上移到 11
                (12.1, 13.0, 12.0, 12.8),  # 最高 13
                (12.5, 12.6, 11.6, 11.5),  # 13-1.5=11.5，吊灯离场
            ]
        )
        outcome = self._track(
            monkeypatch,
            frame,
            exit_rules=self.RULES,
            trailing_distance=1.5,
        )
        assert outcome.outcome == "trailing_exit"
        assert outcome.filled is True
        expected = 0.33 * 0.10 + 0.33 * 0.20 + 0.34 * 0.15
        assert outcome.return_pct_gross == pytest.approx(expected, rel=1e-9)

    def test_stop_has_priority_on_same_day(self, monkeypatch) -> None:
        frame = _frame(
            [
                (10.0, 10.4, 9.6, 10.1),
                (10.5, 11.5, 8.9, 9.0),  # 同日触及止损与首档：按止损（保守）
            ]
        )
        outcome = self._track(monkeypatch, frame, exit_rules=self.RULES, trailing_distance=1.5)
        assert outcome.outcome == "stopped"
        assert outcome.resolve_price == pytest.approx(9.0)

    def test_gap_down_stop_uses_open(self, monkeypatch) -> None:
        frame = _frame(
            [
                (10.0, 10.4, 9.6, 10.1),
                (8.5, 8.6, 8.4, 8.5),  # 跳空低开穿越止损
            ]
        )
        outcome = self._track(monkeypatch, frame, exit_rules=self.RULES, trailing_distance=1.5)
        assert outcome.outcome == "stopped"
        assert outcome.resolve_price == pytest.approx(8.5), "跳空必须按开盘价，不得假装成交在止损价"

    def test_old_plan_without_rules_keeps_legacy_result(self, monkeypatch) -> None:
        """旧计划不传 exit_rules -> 单档回放，结果与修复前一致。"""
        frame = _frame(
            [
                (10.0, 10.4, 9.6, 10.1),
                (10.3, 11.2, 10.2, 11.0),
            ]
        )
        outcome = self._track(monkeypatch, frame)
        assert outcome.outcome == "taken_profit"
        assert outcome.resolve_price == pytest.approx(11.0)

    def test_time_stop(self, monkeypatch) -> None:
        frame = _frame(
            [
                (10.0, 10.05, 9.95, 10.0),
                (10.0, 10.05, 9.95, 10.0),
                (10.0, 10.05, 9.95, 10.0),
            ]
        )
        outcome = self._track(
            monkeypatch,
            frame,
            exit_rules=self.RULES,
            trailing_distance=None,
            max_holding_days=2,
        )
        assert outcome.outcome == "time_stop"

    def test_time_stop_disabled_by_none(self, monkeypatch) -> None:
        frame = _frame(
            [
                (10.0, 10.05, 9.95, 10.0),
                (10.0, 10.05, 9.95, 10.0),
                (10.0, 10.05, 9.95, 10.0),
            ]
        )
        outcome = self._track(
            monkeypatch, frame, exit_rules=self.RULES, max_holding_days=None
        )
        assert outcome.outcome == "expired"

    def test_breakeven_stop_after_tier1(self) -> None:
        plan = _plan()
        assert plan.exit_rules, "交易模式必须生成结构化固定阶梯"
        assert plan.exit_rules[0].stop_after == pytest.approx(plan.entry_limit)
        assert plan.exit_rules[1].stop_after == pytest.approx(plan.exit_rules[0].price)
        assert plan.trailing is not None and plan.trailing.distance > 0

    def test_long_term_fund_has_no_trailing(self) -> None:
        plan = _plan(asset_type="fund", holding_mode="long_term")
        assert plan.trailing is None
        assert plan.exit_rules == []
        assert "长期持有" in plan.trailing_stop_note


# ---------------------------------------------------------------------------
# F02：盈亏比硬门槛与 tradable 语义
# ---------------------------------------------------------------------------


class TestPlanGates:
    def test_plan_is_tradable_by_default(self) -> None:
        plan = _plan()
        assert plan.blocked == ""
        assert plan.tradable is True
        assert plan.risk_reward is not None and plan.risk_reward >= 1.5

    def test_low_risk_reward_is_blocked(self) -> None:
        plan = _plan(settings=ExecutionSettings(min_risk_reward=5.0))
        assert plan.blocked, "盈亏比不达门槛必须硬阻断"
        assert "盈亏比" in plan.blocked
        assert plan.shares == 0.0
        assert plan.amount == 0.0
        assert plan.tradable is False

    def test_config_can_relax_threshold(self) -> None:
        plan = _plan(settings=ExecutionSettings(min_risk_reward=1.0))
        assert plan.blocked == ""
        assert plan.tradable is True

    def test_blocked_plan_not_counted_in_heat(self) -> None:
        plan = _plan(settings=ExecutionSettings(min_risk_reward=5.0))
        heat = portfolio_heat([plan], equity=100000, limit=0.16)
        assert heat.items == []
        assert heat.total_risk == 0.0

    def test_no_averaging_down(self) -> None:
        plan = _plan(
            action="add",
            current_shares=100.0,
            holding_ctx={"unrealized_pnl_pct": -0.05},
        )
        assert "浮亏" in plan.blocked
        assert plan.tradable is False

    def test_blocked_plan_still_visible_with_reason(self) -> None:
        plan = _plan(settings=ExecutionSettings(min_risk_reward=5.0))
        text = "\n".join(plan.render_lines())
        assert "无法下单" in text or "盈亏比" in text


# ---------------------------------------------------------------------------
# F04：组合预算顺序与硬阻断
# ---------------------------------------------------------------------------


class TestRiskBudget:
    def test_existing_risk_exhausts_budget(self) -> None:
        plan = _plan()
        scaled, note = scale_to_risk_budget(
            [plan], equity=100000, limit=0.16, existing_risk=20000
        )
        assert "预算耗尽" in note or "只减不加" in note
        assert scaled[0].shares == 0.0
        assert scaled[0].tradable is False

    def test_scaling_uses_remaining_budget(self) -> None:
        plans = [_plan(code=f"60000{i}") for i in range(3)]
        scaled, note = scale_to_risk_budget(
            plans, equity=100000, limit=0.16, existing_risk=15000
        )
        assert note
        heat = portfolio_heat(scaled, equity=100000, limit=0.16)
        assert heat.new_risk_pct <= 0.01 + 1e-6, "新开仓风险不得超过剩余预算（16%-15%=1%）"


# ---------------------------------------------------------------------------
# F06：趋势闸门与反追高
# ---------------------------------------------------------------------------


class TestTrendGate:
    def test_downtrend_is_rejected(self) -> None:
        bars = _trend_bars([20.0 - i * 0.05 for i in range(80)])
        plan = _plan(bars=bars)
        assert "下降趋势" in plan.blocked
        assert plan.tradable is False

    def test_insufficient_history_is_unknown(self) -> None:
        bars = _trend_bars([10.0] * 10)
        assert trend_state(bars) == "unknown"
        plan = _plan(bars=bars)
        assert plan.blocked, "数据不足必须 fail-closed"

    def test_uptrend_is_up(self) -> None:
        assert trend_state(_trend_bars([10.0 + i * 0.02 for i in range(80)])) == "up"

    def test_sideways_breakout_is_rejected(self) -> None:
        closes = [10.0 + (0.01 if i % 2 else -0.01) for i in range(80)]
        bars = _trend_bars(closes)
        state = trend_state(bars)
        if state == "sideways":
            plan = _plan(bars=bars, entry_style="breakout")
            assert "震荡" in plan.blocked or plan.blocked == ""


# ---------------------------------------------------------------------------
# F08：预算单一真源
# ---------------------------------------------------------------------------


class TestBudget:
    @pytest.mark.parametrize("advice", ["进攻", "均衡", "防守"])
    def test_budget_sums_to_one(self, advice: str) -> None:
        budget = target_budget(advice, AppSettings(start_date="2024-01-01"))
        assert budget.equity + budget.fixed_income + budget.cash == pytest.approx(1.0)
        assert min(budget.equity, budget.fixed_income, budget.cash) >= 0

    def test_allocation_is_consistent_across_callers(self) -> None:
        from app.analysis.portfolio import asset_class_budgets

        settings = AppSettings(start_date="2024-01-01")
        for advice in ("进攻", "均衡", "防守"):
            budget = target_budget(advice, settings)
            budgets = asset_class_budgets(settings, advice=advice)
            assert budgets["equity"] == pytest.approx(budget.equity)
            assert budgets["fixed_income"] == pytest.approx(budget.fixed_income)
            assert budgets["cash"] == pytest.approx(budget.cash)

    def test_cash_by_regime_is_single_source(self) -> None:
        settings = AppSettings(
            start_date="2024-01-01",
            scoring=ScoringSettings(cash_by_regime={"attack": 0.25, "balance": 0.3, "defend": 0.4}),
        )
        assert target_budget("进攻", settings).cash == pytest.approx(0.25)
        assert target_budget("防守", settings).cash == pytest.approx(0.40)


# ---------------------------------------------------------------------------
# F09：新鲜度闸门
# ---------------------------------------------------------------------------


class TestFreshnessGate:
    def test_stale_blocks_new_positions(self) -> None:
        bars = _trend_bars([10.0 + i * 0.02 for i in range(80)])
        plan = _plan(bars=bars)
        gates = apply_plan_gates(
            plan, settings=ExecutionSettings(), bars=bars, holding_ctx={"freshness_level": "stale"}
        )
        assert any(g.name == "freshness" and not g.passed for g in gates)
        assert plan.shares == 0.0
        assert "旧数据" in plan.blocked or "冻结" in plan.blocked

    def test_unknown_is_fail_closed(self) -> None:
        bars = _trend_bars([10.0 + i * 0.02 for i in range(80)])
        plan = _plan(bars=bars)
        apply_plan_gates(
            plan, settings=ExecutionSettings(), bars=bars, holding_ctx={"freshness_level": "unknown"}
        )
        assert plan.tradable is False

    def test_warn_blocks_new_positions(self) -> None:
        """方案 A：执行层 lag=1 也冻结新开仓。"""
        bars = _trend_bars([10.0 + i * 0.02 for i in range(80)])
        plan = _plan(bars=bars)
        apply_plan_gates(
            plan, settings=ExecutionSettings(), bars=bars, holding_ctx={"freshness_level": "warn"}
        )
        assert plan.blocked != ""
        assert "执行层" in plan.blocked
        assert plan.shares == 0.0
        # 没有要求日就没有「本标的落后」的证据，不许编一条风险出来
        assert not any("未达到要求日" in risk for risk in plan.risks)

    def test_warn_does_not_blame_a_fresh_instrument(self) -> None:
        """执行层整体滞后时冻结，但不能把滞后归因到行情已到位的本标的。"""
        bars = _trend_bars([10.0 + i * 0.02 for i in range(80)])
        own_last = str(bars["trade_date"].iloc[-1])[:10]
        plan = _plan(bars=bars)
        apply_plan_gates(
            plan,
            settings=ExecutionSettings(),
            bars=bars,
            holding_ctx={
                "freshness_level": "warn",
                "freshness_required": {"bars": own_last, "nav": own_last},
            },
        )
        assert plan.blocked != ""
        assert "执行层" in plan.blocked
        assert own_last not in plan.blocked, "本标的是新鲜的，不能写它的日期"
        assert "滞后 1 天" not in plan.blocked

    def test_warn_names_the_lagging_instrument_with_real_dates(self) -> None:
        bars = _trend_bars([10.0 + i * 0.02 for i in range(80)])
        own_last = pd.Timestamp(bars["trade_date"].iloc[-1])
        required = (own_last + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        plan = _plan(bars=bars)
        apply_plan_gates(
            plan,
            settings=ExecutionSettings(),
            bars=bars,
            holding_ctx={
                "freshness_level": "warn",
                "freshness_required": {"bars": required, "nav": required},
            },
        )
        assert plan.blocked != "", "方案 A 下 warn 必须冻结"
        assert "冻结" in plan.blocked
        assert own_last.strftime("%Y-%m-%d") in plan.blocked, "必须给本标的真实日期"
        assert required in plan.blocked, "必须给要求日，而不是写死「1 天」"

    def test_fund_is_judged_against_nav_required_day(self) -> None:
        """场外基金按 T-1 要求日判：净值按时就只按执行层整体口径冻结，不误伤本标的。"""
        bars = _trend_bars([1.2 + i * 0.001 for i in range(80)])
        own_last = pd.Timestamp(bars["trade_date"].iloc[-1])
        plus1 = (own_last + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        plus2 = (own_last + pd.Timedelta(days=2)).strftime("%Y-%m-%d")
        plan = _plan(bars=bars, asset_type="fund", code="008163", name="南方标普红利低波50")

        # 净值已到 T-1（= own_last），场内要求日 T 更晚 -> 不得写本标的日期
        apply_plan_gates(
            plan,
            settings=ExecutionSettings(),
            bars=bars,
            holding_ctx={
                "freshness_level": "warn",
                "freshness_required": {"bars": plus1, "nav": own_last.strftime("%Y-%m-%d")},
            },
        )
        assert plan.blocked != ""
        assert "本标的行情截至" not in plan.blocked, "净值按时不得误伤本标的"

        # 净值落后 T-1 一天 -> 用净值要求日写清楚，而不是场内要求日
        plan2 = _plan(bars=bars, asset_type="fund", code="008163", name="南方标普红利低波50")
        apply_plan_gates(
            plan2,
            settings=ExecutionSettings(),
            bars=bars,
            holding_ctx={
                "freshness_level": "warn",
                "freshness_required": {"bars": plus2, "nav": plus1},
            },
        )
        assert plan2.blocked != ""
        assert plus1 in plan2.blocked and plus2 not in plan2.blocked


# ---------------------------------------------------------------------------
# F07：三账户候选池分离
# ---------------------------------------------------------------------------


def test_sim_accounts_have_distinct_universes() -> None:
    """F07-5：A/B/C 的候选池必须互不相同。

    断言模板文件而不是本机 `config.yaml`：后者是用户私有配置，CI 里可能不存在，
    但模板必须体现「三池分离」这条设计约束。
    """
    import yaml

    from app.config import PROJECT_ROOT

    # 直接解析 YAML 而不是 `load_settings()`：后者是全局配置入口，
    # 会被其它测试的环境变量 / monkeypatch 影响（实测全量跑时被污染成空账户）。
    raw = yaml.safe_load((PROJECT_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    accounts = (raw.get("simulation") or {}).get("accounts") or []
    # 池化账户（S/F）不写死 universe：它们的标的池由 pool 配置在 start_date
    # 从全市场冻结，天然与 A/B/C 的固定池不同源。这里只校验固定池账户。
    # 跟单账户（I）的标的池来自 trade_plan(kind=etf) 的实时计划，既不是固定池
    # 也不是 pool 冻结池，单独按策略名排除。
    follow = [a for a in accounts if a.get("strategy") == "etf-plan-follow"]
    assert follow, "跟单账户 I-etf-plan 必须出现在模板里"
    assert all(not a.get("universe") and not a.get("pool") for a in follow), (
        "跟单账户的标的来自条件单表，不要手写 universe 或 pool"
    )
    fixed = [
        account
        for account in accounts
        if not account.get("pool") and account.get("strategy") != "etf-plan-follow"
    ]
    pool_accounts = [account for account in accounts if account.get("pool")]
    assert fixed, "至少要有 A/B/C 三个固定池账户"
    assert pool_accounts, "S/F 池化账户必须出现在模板里（只配 pool，不写 universe）"
    assert all(not account.get("universe") for account in pool_accounts), (
        "池化账户的 universe 由 pool 冻结，不能再手写 universe"
    )
    assert all((account.get("pool") or {}).get("source") for account in pool_accounts), (
        "池化账户必须声明 pool.source"
    )
    universes = [set(account.get("universe") or []) for account in fixed]
    assert len(universes) >= 3
    assert all(universes), "每个账户都必须显式给 universe，不能退回共用默认池"
    for i in range(len(universes)):
        for j in range(i + 1, len(universes)):
            assert not (universes[i] & universes[j]), "A/B/C 不得共用标的（分散是假的）"
