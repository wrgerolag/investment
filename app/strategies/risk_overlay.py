"""账户层组合风控 wrapper（F-TB2 验证用）。

定位
----
把「组合波动率目标 + 组合回撤硬止损」做成一个**可叠加在任何策略外层的
wrapper**：内层策略照常给目标权重，wrapper 只做两件防御性的事——

1. **波动率目标**：用内层目标权重 × 各标的已实现波动，估计组合波动；
   超过 `target_vol` 时**只压权益袖口**（固收是分散器，不跟着砍），
   释放出的权重变成现金。
2. **回撤硬止损（带迟滞）**：账户自峰值回撤 ≤ `portfolio_max_drawdown`
   时进入保护，把权益袖口压到 `defend_equity_cap`；直到回撤收敛回
   `release_drawdown` **且**市场状态回到允许释放的档位才解除。
   迟滞是刻意的：避免在阈值附近反复开关（那会把风控变成高换手）。

为什么只用已实现波动近似，不算协方差矩阵
----------------------------------------
逐日协方差矩阵要求所有标的序列严格对齐，缺一天就整块失效；而且危机期
相关性跳升会让历史协方差系统性低估风险。这里用
``est_vol = Σ w_i·σ_i``（年化）作为**保守上界**，并在决策台账里如实写
"近似"。这与 `app.analysis.portfolio.estimate_portfolio_vol` 的口径一致。

诚实标注
--------
本 wrapper 只改**目标权重**，不保证收益、不预测方向；回撤保护触发时
会在 notes 里明确写"已进入回撤保护"，不会静默降仓。
"""

from __future__ import annotations

from typing import Any

from app.strategies.base import AccountView, BaseStrategy, MarketContext, StrategyDecision


class RiskOverlay(BaseStrategy):
    """组合层风控 wrapper：内层策略 + 波动率目标 + 回撤硬止损。"""

    name = "risk-overlay"
    label = "组合风控 Wrapper"
    description = (
        "叠加在任意策略外层的组合层风控：波动率目标（只压权益袖口）"
        "+ 回撤硬止损（带迟滞）。验证 F-TB2 用，不改变内层选股/择时逻辑。"
    )
    source_note = (
        "波动率目标与回撤硬止损为通用风险管理方法（非专利、非版权代码）；"
        "本实现自行实现（自行编写），仅用于本地验证。"
    )
    default_params: dict[str, Any] = {
        #: 内层策略名与参数（嵌套，避免与 wrapper 自己的参数同名冲突）
        "inner": "trend-guard",
        "inner_params": {},
        #: 组合层阈值
        "portfolio_max_drawdown": -0.15,
        "release_drawdown": -0.075,
        #: 解除保护还要求市场状态回到这些档位（设计：温度回均衡/进攻）
        "release_regimes": ["uptrend", "range"],
        "defend_equity_cap": 0.30,
        "target_vol": 0.12,
        "vol_window": 60,
        "vol_scale_cap": 1.0,
        #: 固收/货币代码：只压权益时不动它们。留空 = 全部视为权益。
        "fixed_income_codes": [],
        "enable_vol_control": True,
        "enable_drawdown_stop": True,
    }

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        # 延迟导入避免 registry ↔ risk_overlay 的循环导入
        from app.strategies.registry import build_strategy

        inner = str(self.params.get("inner") or "trend-guard")
        inner_params = dict(self.params.get("inner_params") or {})
        self.inner: BaseStrategy = build_strategy(inner, inner_params)
        #: 回撤保护的迟滞状态（实例级；进程重启会按当日回撤重新判定）
        self._protected: bool = False

    # -- 主入口 -------------------------------------------------------------

    def decide(self, ctx: MarketContext, account: AccountView) -> StrategyDecision:
        decision = self.inner.decide(ctx, account)
        notes: list[str] = [decision.notes] if decision.notes else []

        fixed_income = {str(c) for c in (self.params.get("fixed_income_codes") or [])}

        if bool(self.params.get("enable_vol_control", True)):
            scale, est_vol = self._vol_scale(ctx, decision.targets)
            if scale < 1.0 - 1e-9:
                for code in list(decision.targets):
                    if code not in fixed_income:
                        decision.targets[code] = decision.targets[code] * scale
                notes.append(
                    f"组合波动估计 {est_vol * 100:.1f}% > 目标 "
                    f"{float(self.params.get('target_vol', 0.12)) * 100:.0f}%，"
                    f"权益袖口按 {scale:.2f} 压缩、释放为现金（固收不动）。"
                )

        if bool(self.params.get("enable_drawdown_stop", True)):
            dd_note = self._apply_drawdown_stop(ctx, account, decision, fixed_income)
            if dd_note:
                notes.append(dd_note)

        decision.adaptations["risk_overlay"] = {
            "protected": self._protected,
            "account_drawdown": round(account.drawdown, 4),
            "portfolio_max_drawdown": float(self.params.get("portfolio_max_drawdown", -0.15)),
        }
        decision.notes = " ".join(n for n in notes if n)
        return decision

    # -- 波动率目标 ---------------------------------------------------------

    def _vol_scale(
        self, ctx: MarketContext, targets: dict[str, float]
    ) -> tuple[float, float]:
        """返回 (缩放系数, 估计组合波动)。数据不足或目标为空时不缩放。"""
        window = int(self.params.get("vol_window", 60))
        target_vol = float(self.params.get("target_vol", 0.12))
        cap = float(self.params.get("vol_scale_cap", 1.0))

        live = {code: float(w) for code, w in targets.items() if float(w) > 1e-9}
        if not live:
            return 1.0, 0.0
        est_vol = 0.0
        for code, weight in live.items():
            bar = ctx.history(code)
            if bar is None:
                return 1.0, 0.0
            vol = bar.realized_vol(window)
            if vol <= 0:
                # 数据不足/波动异常：不估计，也不假装安全
                return 1.0, 0.0
            est_vol += weight * vol
        if est_vol <= 1e-9 or target_vol <= 0:
            return 1.0, est_vol
        scale = min(cap, max(0.0, target_vol / est_vol))
        return float(scale), float(est_vol)

    # -- 回撤硬止损 ---------------------------------------------------------

    def _apply_drawdown_stop(
        self,
        ctx: MarketContext,
        account: AccountView,
        decision: StrategyDecision,
        fixed_income: set[str],
    ) -> str:
        max_dd = float(self.params.get("portfolio_max_drawdown", -0.15))
        release_dd = float(self.params.get("release_drawdown", -0.075))
        release_regimes = {
            str(r) for r in (self.params.get("release_regimes") or ["uptrend", "range"])
        }
        dd = float(account.drawdown)

        if not self._protected and dd <= max_dd:
            self._protected = True
        elif self._protected and dd >= release_dd and ctx.regime_of() in release_regimes:
            self._protected = False

        if not self._protected:
            return ""

        cap = float(self.params.get("defend_equity_cap", 0.30))
        equity_codes = [c for c in decision.targets if c not in fixed_income]
        equity_total = sum(decision.targets[c] for c in equity_codes)
        if equity_total > cap > 0:
            factor = cap / equity_total
            for code in equity_codes:
                decision.targets[code] = decision.targets[code] * factor
        return (
            f"🛡️ 回撤保护触发（当前回撤 {dd * 100:.1f}% ≤ 硬止损线 "
            f"{max_dd * 100:.0f}%）：权益袖口压到上限 {cap * 100:.0f}%，"
            "解除需回撤收敛回 "
            f"{release_dd * 100:.1f}% 且市场回到 {'/'.join(sorted(release_regimes))} 档。"
        )


__all__ = ["RiskOverlay"]
