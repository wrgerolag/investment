"""市场温度 → 目标仓位的**单一真源**（F08 / D4）。

2026-11-11 审查发现的「三套预算互相打架」：

===================  ===============  ==========================
调用点                进攻档权益        问题
===================  ===============  ==========================
`market_score.position_advice`   80%   只写文案，不落地
`portfolio.asset_class_budgets` 72%   `*0.9` 魔法系数
`action_plan.category_budget`   80%   权益里又塞商品/货币
===================  ===============  ==========================

同一温度给出三种风险假设，任何一处改配置其它两处不会跟着变。
本模块把三档的 `equity / fixed_income / cash` 收敛成一个不可变对象，
并强制 `equity + fixed_income + cash == 1`；三处调用点只读它。

设计规格：docs/fix-design-2026-11-11.md §4 F08。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.analysis.gates import resolve_execution

#: 中文档位 -> 配置键
REGIME_BY_ADVICE: dict[str, str] = {
    "进攻": "attack",
    "均衡": "balance",
    "防守": "defend",
}

#: 三档默认目标现金（配置 `scoring.cash_by_regime` 缺省时的 fallback）
DEFAULT_CASH: dict[str, float] = {"attack": 0.10, "balance": 0.20, "defend": 0.25}


@dataclass(frozen=True)
class Budget:
    """一档温度下的目标仓位。"""

    equity: float
    fixed_income: float
    cash: float
    by_category: dict[str, float] = field(default_factory=dict)
    regime: str = "balance"
    source: str = "scoring.cash_by_regime"

    def __post_init__(self) -> None:
        total = self.equity + self.fixed_income + self.cash
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"预算必须合计 1，实得 {total:.6f}（{self.regime}）")
        if min(self.equity, self.fixed_income, self.cash) < -1e-9:
            raise ValueError(f"预算不得为负：{self}")

    def as_dict(self) -> dict[str, float]:
        """兼容 `asset_class_budgets()` 的返回形状（多带一个 cash 键）。"""
        return {
            "equity": self.equity,
            "fixed_income": self.fixed_income,
            "cash": self.cash,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.as_dict(),
            "by_category": dict(self.by_category),
            "regime": self.regime,
            "source": self.source,
        }


def target_budget(advice: str, settings: Any) -> Budget:
    """由温度档位与配置推导目标仓位（**唯一真源**）。

    * `cash` 取 `scoring.cash_by_regime[档位]`；
    * `equity` 取该档的权益上限（进攻 `attack_stock_cap`、均衡
      `balance_stock_range` 上界、防守 `defend_stock_cap`），再乘
      `execution.equity_buffer`（替代原先散落的 `*0.9 / *0.8`），
      且不得超过 `1 - cash`；
    * `fixed_income` 吃剩余，保证三者合计恒为 1。

    未知档位按「均衡」处理并写进 `source`，不静默猜一个数。
    """
    regime = REGIME_BY_ADVICE.get(str(advice or "").strip())
    source = "scoring.cash_by_regime"
    if regime is None:
        regime = "balance"
        source = "scoring.cash_by_regime（未知档位，按均衡档处理）"

    scoring = getattr(settings, "scoring", None)
    cash_map = dict(getattr(scoring, "cash_by_regime", None) or DEFAULT_CASH)
    cash = float(cash_map.get(regime, DEFAULT_CASH[regime]))
    cash = min(max(cash, 0.0), 0.95)

    if regime == "attack":
        cap = float(getattr(scoring, "attack_stock_cap", 0.80))
    elif regime == "defend":
        cap = float(getattr(scoring, "defend_stock_cap", 0.30))
    else:
        stock_range = getattr(scoring, "balance_stock_range", (0.40, 0.60))
        cap = float(stock_range[1])

    buffer = float(resolve_execution(settings).equity_buffer)
    equity = min(cap, 1.0 - cash) * buffer
    fixed_income = max(0.0, 1.0 - cash - equity)
    # 浮点兜底：把残差归给固收，保证严格的合计断言
    fixed_income += 1.0 - (equity + fixed_income + cash)

    return Budget(
        equity=round(equity, 10),
        fixed_income=round(fixed_income, 10),
        cash=round(cash, 10),
        by_category={
            "权益": round(equity, 10),
            "固收": round(fixed_income, 10),
            "现金": round(cash, 10),
        },
        regime=regime,
        source=source,
    )
