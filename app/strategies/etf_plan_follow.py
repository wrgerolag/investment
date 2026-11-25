"""ETF 条件单跟单策略：把落库的 trade_plan(kind='etf') 当目标权重执行。

为什么要有这个策略
------------------
	exttt{afc etf plan} 生成的条件单是给人看的，模拟仓要验证「照着做」的效果。
如果让模拟仓自己再算一遍策略，就会和报告里写的股数/权重漂移——那验证的就不是
同一件事了。所以这里只读计划表：

* 取决策日（含）之前最新的一个 `plan_date`，同一天的行属于同一份计划；
* 每行 `weight` 就是目标权重。卖出行的 weight=0，会被引擎翻译成清仓；
* 最新计划里没提到的持仓 → 引擎按目标 0 处理（plan 是全量目标组合）；
* 还没有任何计划 → 目标为空，绝不自造权重。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from app.strategies.base import AccountView, BaseStrategy, MarketContext, StrategyDecision

PLAN_KIND = "etf"


def load_plan_codes(settings: Any) -> list[str]:
    """计划表里出现过的 ETF 代码（供模拟仓装载行情）。"""
    from app.db import get_engine

    engine = get_engine(settings)
    sql = text("SELECT DISTINCT code FROM trade_plan WHERE kind = :kind")
    try:
        with engine.connect() as conn:
            rows = conn.execute(sql, {"kind": PLAN_KIND}).fetchall()
    except Exception:  # noqa: BLE001 - 表还没建时视为没有计划
        return []
    return sorted({str(row[0]) for row in rows if row[0]})


class EtfPlanFollowStrategy(BaseStrategy):
    """跟着条件单走，不自己选品。"""

    name = "etf-plan-follow"
    label = "ETF 条件单跟单"
    description = (
        "读取每天/每周落库的 ETF 条件单，按其中的目标权重调仓；"
        "自己没有选品逻辑，用来验证「照着报告挂单」的真实效果。"
    )
    source_note = (
        "自行实现：目标权重直接来自本仓库的条件单报告（app/analysis/etf_plan.py 写入 trade_plan），"
        "只做跟单与执行，不引入外部策略代码"
    )

    default_params: dict[str, Any] = {}

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._engine: Any = None

    # -- 数据 ---------------------------------------------------------------

    def _db(self, settings: Any) -> Any:
        if self._engine is None:
            from app.db import get_engine

            self._engine = get_engine(settings)
        return self._engine

    def latest_plan(self, settings: Any, day: Any) -> tuple[Any, list[dict[str, Any]]]:
        """取 day（含）之前最新一份计划的明细行。"""
        if settings is None:
            return None, []
        sql = text(
            "SELECT plan_date, code, action, weight, status "
            "FROM trade_plan WHERE kind = :kind AND plan_date <= :day "
            "ORDER BY plan_date DESC"
        )
        try:
            with self._db(settings).connect() as conn:
                rows = conn.execute(sql, {"kind": PLAN_KIND, "day": day}).fetchall()
        except Exception:  # noqa: BLE001 - 数据库不可用时当作没有计划
            return None, []
        if not rows:
            return None, []
        latest = rows[0][0]
        picked = [
            {
                "plan_date": row[0],
                "code": str(row[1]),
                "action": str(row[2] or ""),
                "weight": float(row[3] or 0.0),
                "status": str(row[4] or ""),
            }
            for row in rows
            if row[0] == latest and str(row[4] or "") != "rejected"
        ]
        return latest, picked

    # -- 决策 ---------------------------------------------------------------

    def decide(self, ctx: MarketContext, account: AccountView) -> StrategyDecision:
        plan_date, rows = self.latest_plan(ctx.settings, ctx.trade_date)
        if not rows:
            return StrategyDecision(
                trade_date=ctx.trade_date,
                targets={},
                notes="还没有任何 ETF 条件单，保持空仓",
            )
        targets: dict[str, float] = {}
        reasons: dict[str, str] = {}
        for row in rows:
            weight = max(0.0, min(1.0, float(row["weight"])))
            if weight <= 1e-9:
                continue
            targets[row["code"]] = weight
            reasons[row["code"]] = (
                f"条件单 {plan_date} {row['action'] or 'hold'} 目标权重 {weight:.1%}"
            )
        total = sum(targets.values())
        if total > 1.0:
            targets = {code: weight / total for code, weight in targets.items()}
        return StrategyDecision(
            trade_date=ctx.trade_date,
            targets=targets,
            reasons=reasons,
            notes=f"按 {plan_date} 的条件单跟单（{len(targets)} 只，目标仓位 {sum(targets.values()):.0%}）",
        )


__all__ = ["EtfPlanFollowStrategy", "PLAN_KIND", "load_plan_codes"]
