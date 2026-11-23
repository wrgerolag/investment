"""策略包：基类、注册表、市场状态识别与各具体策略。

导出的名字是**稳定接口**：引擎、CLI、Web 与测试都只依赖这里。
"""

from app.strategies.base import (
    AccountView,
    BarHistory,
    BaseStrategy,
    LookaheadError,
    MarketContext,
    OrderIntent,
    StrategyDecision,
)
from app.strategies.dual_momentum import DualMomentumTop
from app.strategies.inv_vol import InvVolAllocation
from app.strategies.regime import (
    REGIME_LABELS,
    REGIMES,
    RegimeConfig,
    RegimeDetector,
    RegimeState,
    detect_series,
)
from app.strategies.registry import (
    STRATEGY_CLASSES,
    build_strategy,
    describe_strategies,
    get_strategy_class,
    list_strategies,
)
from app.strategies.risk_overlay import RiskOverlay
from app.strategies.trend_guard import TrendFollowGuard

__all__ = [
    # 基类与数据契约
    "BaseStrategy",
    "BarHistory",
    "MarketContext",
    "AccountView",
    "OrderIntent",
    "StrategyDecision",
    "LookaheadError",
    # 市场状态
    "RegimeDetector",
    "RegimeConfig",
    "RegimeState",
    "REGIMES",
    "REGIME_LABELS",
    "detect_series",
    # 具体策略
    "TrendFollowGuard",
    "InvVolAllocation",
    "DualMomentumTop",
    "RiskOverlay",
    # 注册表
    "STRATEGY_CLASSES",
    "list_strategies",
    "get_strategy_class",
    "build_strategy",
    "describe_strategies",
]
