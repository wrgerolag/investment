"""策略注册表：名字 -> 策略类。

新增策略只需：写一个继承 `BaseStrategy` 的类（实现 `decide`），
在下面的 `STRATEGY_CLASSES` 里登记，并在 `config.example.yaml` 的
`simulation.accounts` 里给一个账户。不需要改动引擎或 CLI。
"""

from __future__ import annotations

from typing import Any

from app.strategies.advice_follow import AdviceFollowStrategy
from app.strategies.base import BaseStrategy
from app.strategies.dual_momentum import DualMomentumTop
from app.strategies.etf_plan_follow import EtfPlanFollowStrategy
from app.strategies.inv_vol import InvVolAllocation
from app.strategies.news_event import NewsEventTilt
from app.strategies.risk_overlay import RiskOverlay
from app.strategies.trend_guard import TrendFollowGuard

#: 策略名 -> 策略类（顺序即看板展示顺序）
STRATEGY_CLASSES: dict[str, type[BaseStrategy]] = {
    TrendFollowGuard.name: TrendFollowGuard,
    InvVolAllocation.name: InvVolAllocation,
    DualMomentumTop.name: DualMomentumTop,
    # F-TB2 验证：叠加在任意策略外层的组合风控（波动目标 + 回撤硬止损）
    RiskOverlay.name: RiskOverlay,
    # D 账户：只有 research_trial 里有 pass 记录时才会被装配（见 SimRunner.accounts）
    NewsEventTilt.name: NewsEventTilt,
    # E 账户：条件单跟单（仓位由冻结的 trade_plan 推荐驱动，不产生目标权重）
    AdviceFollowStrategy.name: AdviceFollowStrategy,
    # I 账户：ETF 条件单跟单（目标权重直接来自 trade_plan kind='etf'）
    EtfPlanFollowStrategy.name: EtfPlanFollowStrategy,
}


def list_strategies() -> list[str]:
    """所有已注册的策略名。"""
    return list(STRATEGY_CLASSES)


def get_strategy_class(name: str) -> type[BaseStrategy]:
    """按名字取策略类，名字非法时给出可读报错。"""
    try:
        return STRATEGY_CLASSES[name]
    except KeyError as exc:
        raise KeyError(f"未知策略 {name!r}，可用：{sorted(STRATEGY_CLASSES)}") from exc


def build_strategy(name: str, params: dict[str, Any] | None = None) -> BaseStrategy:
    """实例化策略（合并默认参数与配置覆盖）。"""
    cls = get_strategy_class(name)
    return cls(params)


def describe_strategies() -> list[dict[str, Any]]:
    """所有策略的自述（看板/CLI/README 用）。"""
    out: list[dict[str, Any]] = []
    for cls in STRATEGY_CLASSES.values():
        instance = cls()
        out.append(instance.describe())
    return out


__all__ = [
    "STRATEGY_CLASSES",
    "list_strategies",
    "get_strategy_class",
    "build_strategy",
    "describe_strategies",
]
