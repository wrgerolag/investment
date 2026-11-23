"""条件单跟单策略（E 账户）：**不产生目标权重**的占位策略。

为什么需要它
------------
引擎的账户装配/恢复都走 `build_strategy(name, params)`，账户必须有一个注册过的
策略名。但 E 账户的仓位不是"目标权重"驱动的，而是由**冻结的条件单**
（`app/sim/advice.py`）驱动：触发价到了才买、止损/止盈/吊灯/时间止损到了才卖。

因此 `decide()` 返回空目标，引擎在 `step()` 里对本策略走条件单分支
（见 `SimEngine._execute_advice`），不会把空目标当成"清仓信号"。
把它注册进表里也让看板/CLI 的策略自述能诚实说明这个账户在做什么。
"""

from __future__ import annotations

from typing import Any

from app.strategies.base import AccountView, BaseStrategy, MarketContext, StrategyDecision


class AdviceFollowStrategy(BaseStrategy):
    """把系统给出的条件单推荐拿去纸面执行（仓位由条件单驱动）。"""

    name = "advice-follow"
    label = "条件单跟单"
    description = (
        "自动采纳前一日生成的条件单推荐（trade_plan），冻结触发价/限价/止损/止盈阶梯，"
        "次日更新数据后按真实约束（T+1、整手、涨跌停、停牌、现金、费用）纸面撮合。"
        "回答「照系统建议做到底行不行、卡在哪」：触发率、拒单分类、已平仓胜率与费用拖累。"
    )
    source_note = (
        "条件单（触发价/限价/止损/止盈阶梯）为通用委托类型，非专利、非版权代码；"
        "本实现自行实现（自行编写），口径见 docs/sim-advice-follow-design-2026-11-17.md，"
        "仅用于本地模拟验证，不向券商下单。"
    )
    default_params: dict[str, Any] = {
        "max_positions": 8,
        "per_position_cap": 0.20,
        "max_invested": 0.95,
    }

    def decide(self, ctx: MarketContext, account: AccountView) -> StrategyDecision:
        """空目标：本账户的买卖由条件单触发，不由权重差驱动。"""
        return StrategyDecision(
            trade_date=ctx.trade_date,
            targets={},
            notes="条件单跟单账户：仓位由冻结的条件单驱动，不产生目标权重",
        )


__all__ = ["AdviceFollowStrategy"]
