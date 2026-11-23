"""策略 D：事件因子**受限 tilt**（L4，默认关闭）。

定位
----
全项目唯一一个读大模型产出的策略。它**只在因子通过否决线之后**才允许运行：
闸门在 `SimRunner.accounts()`（读 `research_trial.subject='news_event' and verdict='pass'`），
不在这条策略里——策略只负责交易，不负责给自己发许可证。

设计约束（docs/LLM_PRD.md §10）
-------------------------------
1. **只做 tilt，不做择时**：总权益仓位由市场状态决定（与 A/B/C 同一套 regime），
   因子最多让总仓位偏移 ±`max_tilt`（默认 5 个百分点）。
2. **没有因子就不动**：`news_factor` 当天没有数据时，返回**当前持仓**而不是空仓。
   "没有数据"≠"中性 0"，更≠"清仓"——这是最容易写错、也最伤钱的一处。
3. **单标的上限**：任何标的权重不超过 `max_single_weight`。
4. 无未来函数：只用 `ctx.factors`（引擎按决策日注入）与已裁好的 `ctx.bars`。

它**不能**证明因子有效。D 的收益率只是给"有没有用"提供一份并行证据，
判定仍然看 `afc llm eval` 的否决线。
"""

from __future__ import annotations

from typing import Any

from app.strategies.base import AccountView, BaseStrategy, MarketContext, StrategyDecision

#: 市场状态 -> 基准权益仓位（与 A/B/C 共用同一套 regime 识别）
REGIME_EQUITY: dict[str, float] = {
    "uptrend": 0.80,
    "range": 0.50,
    "downtrend": 0.25,
    "crisis": 0.00,
}


class NewsEventTilt(BaseStrategy):
    """在基准仓位上叠加「事件因子 × 敏感度」的受限偏移。"""

    name = "news-event"
    label = "D · 事件因子受限 tilt"
    description = (
        "总权益仓位 = 市场状态基准仓位 + 事件因子 × 敏感度，偏移上限 ±5 个百分点；"
        "剩余仓位放防御资产。没有因子数据的交易日不调仓。"
    )
    source_note = (
        "灵感：新闻事件因子（本项目 L1 自行抽取，非第三方代码）。"
        "改造：只用市场级方向、只做受限 tilt、缺数据不交易；"
        "是否启用由 research_trial 的 pass 记录决定，不由配置决定。"
        "全部自行实现，未复制任何受版权保护的代码。"
    )
    #: 闸门标识：没有 subject=news_event 的 pass 试验，这个策略不会被装配
    requires_trial = "news_event"

    default_params: dict[str, Any] = {
        "equity_codes": ["510300", "510500"],
        "defense_code": "009267",
        "factor_key": "market_dir",
        #: 因子到仓位偏移的敏感度（factor 1.0 → 20% 的偏移，再被 max_tilt 截断）
        "factor_sensitivity": 0.20,
        #: 总权益相对基准的最大偏移（±5 个百分点）
        "max_tilt": 0.05,
        "max_equity": 0.90,
        #: 单个**权益**标的的权重上限（防御资产吃剩余，不受此限）
        "max_single_weight": 0.50,
        "regime_adaptive": True,
    }

    # -- 决策 ---------------------------------------------------------------

    def decide(self, ctx: MarketContext, account: AccountView) -> StrategyDecision:
        equity_codes = [str(code) for code in self.params.get("equity_codes") or []]
        defense = str(self.params.get("defense_code") or "")
        if not equity_codes and not defense:
            return StrategyDecision(trade_date=ctx.trade_date, notes="参数里没有可交易的标的")

        key = str(self.params.get("factor_key") or "market_dir")
        factor = ctx.factors.get(key)

        # 没有因子：保持现状。绝不把"没数据"当成"中性"去调仓。
        # 注意"当天"的真实口径：谷时抽取在收盘后进行，所以决策看到的因子
        # 最多回溯 1 天（simulation.factor_max_age_days）；窗口外就是没数据。
        if factor is None:
            held = self._current_targets(ctx, account)
            return StrategyDecision(
                trade_date=ctx.trade_date,
                targets=held,
                reasons={code: "无事件因子数据，维持现状" for code in held},
                notes=f"没有新鲜的 {key} 因子数据（新鲜度窗口内为空），本日不调仓",
            )

        base = float(REGIME_EQUITY.get(ctx.regime_of(), 0.50)) if self.params.get("regime_adaptive", True) else 0.50
        max_tilt = abs(float(self.params.get("max_tilt", 0.05)))
        sensitivity = float(self.params.get("factor_sensitivity", 0.20))
        max_equity = float(self.params.get("max_equity", 0.90))

        tilt = max(-max_tilt, min(max_tilt, float(factor) * sensitivity))
        equity = max(0.0, min(max_equity, base + tilt))

        weights: dict[str, float] = {}
        tradable_equity = [code for code in equity_codes if code in ctx.bars]
        # 分母用**配置的**标的数，而不是"有行情的"标的数：
        # 某个标的数据缺失时，宁可让它的份额留在防御资产里，
        # 也不要把它摊到其它权益标的上（那会因为一个数据问题而被动加集中度）。
        per_asset = (equity / len(equity_codes)) if equity_codes else 0.0
        cap = float(self.params.get("max_single_weight", 0.50))
        for code in tradable_equity:
            weights[code] = round(min(per_asset, cap), 6)

        remaining = max(0.0, 1.0 - sum(weights.values()))
        if defense and defense in ctx.bars and remaining > 1e-6:
            # 防御资产吃剩余仓位，不套 max_single_weight——
            # 那个上限是给**权益**标的定的，套到防御腿上会凭空留下一笔闲置现金。
            weights[defense] = round(remaining, 6)

        reasons = {code: f"事件因子 {factor:+.3f} → 权益 {equity:.1%}" for code in weights}
        return StrategyDecision(
            trade_date=ctx.trade_date,
            targets=weights,
            reasons=reasons,
            adaptations={"factor": round(float(factor), 6), "tilt": round(tilt, 6), "base_equity": base},
            notes=(
                f"事件因子 {factor:+.3f}（{key}）→ 偏移 {tilt:+.1%}，"
                f"权益目标 {equity:.1%}（状态基准 {base:.0%}）"
            ),
        )

    # -- 工具 ---------------------------------------------------------------

    def _current_targets(self, ctx: MarketContext, account: AccountView) -> dict[str, float]:
        """把当前持仓换算成权重（用于"不调仓"）。

        没有行情的持仓直接跳过——算不出权重就不动它，引擎会把它当成目标 0 卖出，
        那是我们不想要的结果。
        """
        if account.equity <= 0:
            return {}
        out: dict[str, float] = {}
        for code, position in account.positions.items():
            snapshot = ctx.snapshot(code)
            price = snapshot.close if snapshot and snapshot.close else position.cost_price
            if not price or position.shares <= 0:
                continue
            out[code] = (position.shares * price) / account.equity
        return {code: round(weight, 6) for code, weight in out.items() if weight > 1e-6}


__all__ = ["NewsEventTilt", "REGIME_EQUITY"]
