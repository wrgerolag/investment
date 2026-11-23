"""模拟撮合与多策略并行测试。

模块组成
--------
* `broker`：交易成本模型、A 股交易约束、订单裁剪（`OrderGuard`）。**无外部依赖**。
* `engine`：多资金池模拟撮合引擎，把策略的"目标权重"翻译成订单、
  按约束成交、结算净值、并把状态**落库**。依赖 `app.strategies`。

导入约定（避免循环导入）
    `app.strategies.base` 需要 `broker` 里的数据结构，而 `engine` 需要
    `app.strategies.base`。若在本 `__init__` 里同时导入 engine，就会形成环。
    因此 **engine 请从 `app.sim.engine` 直接导入**，本包只导出无依赖的 broker 部分。

设计原则：**程序不常开也能续跑**
    模拟仓的全部状态都在数据库里（`sim_account` / `sim_position` /
    `sim_trade` / `sim_decision` / `sim_equity`），
    重开程序时按交易日历回补中断期间缺失的每一天。
"""

from app.sim.broker import (
    LOT_SIZE,
    MIN_TRADE_AMOUNT,
    FeeBreakdown,
    MarketSnapshot,
    OrderGuard,
    OrderRequest,
    PlannedOrder,
    SimPositionState,
    TradingCostSettings,
    compute_fees,
    total_equity,
)

__all__ = [
    # 撮合与成本（无外部依赖，可安全从这里导入）
    "TradingCostSettings",
    "FeeBreakdown",
    "compute_fees",
    "MarketSnapshot",
    "OrderGuard",
    "OrderRequest",
    "PlannedOrder",
    "SimPositionState",
    "total_equity",
    "LOT_SIZE",
    "MIN_TRADE_AMOUNT",
]
