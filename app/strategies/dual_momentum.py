"""策略 C：双动量 + 波动率目标（DualMomentumTop）。

灵感来源与改造说明
------------------
原始思想来自 **Gary Antonacci 的双动量（Dual Momentum / GEM）**：
先比相对动量选出最强的资产，再用绝对动量决定是否持有（否则持债/持现金）。

**原策略的问题**（已交叉验证）：
    * [A Wealth of Common Sense 的评论](https://awealthofcommonsense.com/2015/07/my-thoughts-on-gary-antonaccis-dual-momentum/)
      明确指出其缺陷包括"**high turnover, tax inefficiency, large drawdowns and high costs**"
      （高换手、税负低效、**大回撤**、高成本）。
    * [Optimal Momentum 关于 GEM 脆弱性的分析](https://www.optimalmomentum.com/whither-fragility-dual-momentum-gem/)
      发现 12 个月 vs 复合回看期的**收益不同但夏普与回撤相同**——
      说明调参能改善收益、**改善不了风险**。所以"保守化"必须靠风控，不能靠调参。
    * 我在公开检索中**未找到** A 股版 Dual Momentum 的可复现长周期回测，
      **A 股适用性未经验证**。这一点必须如实标注。

**我做的五项改造**（对应上面每一条缺陷）：
    1. **top-1 -> top-2 等权**：原版只选最强的一个资产，集中度风险高。
       改成持有前 2 名，直接降低单一资产暴露。
    2. **波动率目标**：这是**唯一能真正压低回撤**的手段（调参压不下去）。
       按组合实测波动动态缩放仓位，目标默认 12%。
    3. **月度调仓 + 缓冲带**：只在调仓日动作；新资产动量必须超过现有持仓
       `switch_buffer` 才换仓，避免临界反复横跳（直接针对"高换手"）。
    4. **绝对动量门槛**：不仅要求动量为正，还要求超过无风险收益代理
       `abs_momentum_floor`，弱市里宁可直接空仓。
    5. **市场状态自适应**：危机时清仓，下降趋势时不开新仓。

风险声明
--------
动量策略在**趋势反复的市场（V 型反转、快速轮动）中会被反复打脸**，
这是动量的固有代价。本策略**不保证正收益**，A 股适用性未经历史验证。
"""

from __future__ import annotations

from typing import Any

from app.strategies.base import AccountView, BaseStrategy, MarketContext, StrategyDecision

#: 各市场状态下的行为
REGIME_BEHAVIOR: dict[str, dict[str, Any]] = {
    "uptrend": {"gross_cap": 1.00, "target_vol": 0.14, "allow_entry": True, "note": "上升趋势：动量有效，可满仓"},
    "range": {"gross_cap": 0.55, "target_vol": 0.10, "allow_entry": True, "note": "震荡：动量易失效，仓位砍半"},
    "downtrend": {"gross_cap": 0.25, "target_vol": 0.08, "allow_entry": False, "note": "下降趋势：不开新仓，只保留已持仓"},
    "crisis": {"gross_cap": 0.00, "target_vol": 0.05, "allow_entry": False, "note": "危机：全部清仓"},
}


class DualMomentumTop(BaseStrategy):
    """双动量（相对 + 绝对）+ top-2 分散 + 波动率目标。"""

    name = "dual-momentum"
    label = "C · 双动量+波动率目标"
    description = (
        "相对动量：在候选资产里选过去 N 日涨幅最强的 top-2；"
        "绝对动量：若连无风险门槛都跑不过就空仓；"
        "再按目标波动缩放总仓位。三项改造分别针对原版的高集中度、高回撤、高换手。"
    )
    source_note = (
        "灵感：Gary Antonacci 的 Dual Momentum / GEM（公开方法论描述）。"
        "改造：top-1 改 top-2 等权；加波动率目标；加月度调仓与缓冲带；加绝对动量门槛；加市场状态自适应。"
        "未使用任何受版权保护的第三方代码，全部自行实现。"
    )
    default_params: dict[str, Any] = {
        "lookback_days": 120,
        "top_n": 2,
        "rebalance_days": 20,
        "switch_buffer": 0.02,  # 新资产动量要高出 2 个百分点才换仓
        "abs_momentum_floor": 0.0,  # 绝对动量门槛（0 = 只要正动量）
        "target_vol": 0.12,
        "vol_window": 20,
        "max_single_weight": 0.55,
        "min_weight": 0.05,
        "regime_adaptive": True,
    }

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._days_since_rebalance: int = 10**6
        self._current_holdings: set[str] = set()
        #: 是否已成功算过一次（避免首日被闸门全拦后一直空仓到周期结束）
        self._initialized: bool = False

    def decide(self, ctx: MarketContext, account: AccountView) -> StrategyDecision:
        params = self.params
        regime = ctx.regime_of()
        state = ctx.regime_state()
        behavior = dict(REGIME_BEHAVIOR.get(regime, REGIME_BEHAVIOR["range"]))
        adaptive = bool(params.get("regime_adaptive", True))
        # 下降趋势的总仓位上限可被账户参数覆盖（默认 0.25）。
        # 设 0 = 状态转空立即清仓，不等调仓日——2026-11-27 的诊断显示
        # downtrend 段年化 -6.54%，现有 25% 上限仍留了过多暴露。
        if adaptive and regime == "downtrend":
            behavior["gross_cap"] = float(
                params.get("downtrend_gross_cap", behavior["gross_cap"])
            )

        gross_cap = behavior["gross_cap"] if adaptive else 1.0
        # target_vol：regime 给相对档位，配置值给整体风险偏好系数（默认 0.12 = 1.0x）。
        # 早先 adaptive 时直接丢弃配置值 → 该参数失效、敏感性扫描同值（Tier D）。
        base_target_vol = float(params.get("target_vol", 0.12))
        target_vol = (
            float(behavior["target_vol"]) * (base_target_vol / 0.12)
            if adaptive
            else base_target_vol
        )

        decision = StrategyDecision(trade_date=ctx.trade_date)

        # 用**真实持仓**同步内部状态。
        # 回归背景：`_current_holdings` 与账户真实持仓脱节时，策略会在
        # "下降趋势不开新仓"分支里返回空目标，之后又因为 `_current_holdings`
        # 为空而反复走错分支——实测导致 7 年里有 98% 的时间空仓。
        self._current_holdings = {c for c, p in account.positions.items() if p.shares > 0}

        decision.adaptations = {
            "regime": regime,
            "regime_label": getattr(state, "label", regime),
            "gross_cap": gross_cap,
            "target_vol": target_vol,
            "allow_entry": behavior["allow_entry"],
            "why": behavior["note"],
        }

        # 危机：立即清仓（不等调仓日）
        if regime == "crisis" and adaptive:
            for code in account.positions:
                decision.targets[code] = 0.0
                decision.reasons[code] = "危机状态：动量策略在急跌中失效，强制清仓"
            decision.force_flat = True
            self._current_holdings = set()
            self._initialized = True
            decision.notes = f"识别为「{getattr(state, 'label', regime)}」，清仓并等待趋势重建。"
            return decision

        # 状态转空且 gross_cap=0：立即清仓，不等调仓日。
        if adaptive and gross_cap <= 1e-9 and self._current_holdings:
            for code in self._current_holdings:
                decision.targets[code] = 0.0
                decision.reasons[code] = (
                    f"「{getattr(state, 'label', regime)}」要求总仓位 0：清仓"
                )
            decision.force_flat = True
            self._current_holdings = set()
            self._days_since_rebalance = 0
            decision.notes = (
                f"识别为「{getattr(state, 'label', regime)}」且 downtrend_gross_cap=0："
                "清仓并等待趋势重建。"
            )
            return decision

        self._days_since_rebalance += 1
        rebalance_days = int(params.get("rebalance_days", 20))
        if self._days_since_rebalance < rebalance_days and self._current_holdings:
            decision.targets = self._held_targets(account, decision)
            # M-15：**状态降级属于风控，不能等调仓日**。
            # 早先只有 crisis 有即时通道：uptrend → downtrend 之后最多
            # 20 个交易日仍按原仓位裸跑，downtrend 的 25% 上限形同虚设
            # （与 trend_guard 的非调仓日 gross_cap 行为不一致）。
            if adaptive and gross_cap < 1.0:
                held_total = sum(decision.targets.values())
                if held_total > gross_cap > 0:
                    scale = gross_cap / held_total
                    decision.targets = {c: w * scale for c, w in decision.targets.items()}
                    decision.notes = (
                        f"距上次调仓 {self._days_since_rebalance} 天（周期 {rebalance_days} 天），"
                        f"但「{getattr(state, 'label', regime)}」要求总仓位 ≤ {gross_cap * 100:.0f}%："
                        "风控不等调仓日，先按比例压降（持仓结构不变）。"
                    )
                    return decision
            decision.notes = (
                f"距上次调仓 {self._days_since_rebalance} 天（周期 {rebalance_days} 天），"
                "维持现有持仓以降低换手。"
            )
            return decision
        # ---- 计算动量排名 -------------------------------------------------
        lookback = int(params.get("lookback_days", 120))
        abs_floor = float(params.get("abs_momentum_floor", 0.0))
        min_weight = float(params.get("min_weight", 0.05))
        max_single = float(params.get("max_single_weight", 0.55))

        ranked: list[tuple[str, float, float, str]] = []
        filtered: list[str] = []
        for code, bar in ctx.bars.items():
            if bar.available_days < lookback + 5:
                filtered.append(f"{code}(数据不足)")
                continue
            momentum = bar.momentum(lookback)
            if momentum <= abs_floor:
                filtered.append(f"{code}(绝对动量 {momentum * 100:+.1f}% 未过门槛 {abs_floor * 100:.1f}%)")
                continue
            vol = bar.realized_vol(int(params.get("vol_window", 20)))
            ranked.append((code, momentum, vol, f"近 {lookback} 日动量 {momentum * 100:+.1f}%，波动 {vol * 100:.1f}%"))

        ranked.sort(key=lambda item: item[1], reverse=True)
        top_n = int(params.get("top_n", 2))
        selected = ranked[:top_n]

        # 缓冲带：只有在候选明显强于现有持仓时才换仓
        buffer = float(params.get("switch_buffer", 0.02))
        if selected and self._current_holdings:
            held_momentum = {code: m for code, m, _, _ in ranked if code in self._current_holdings}
            if held_momentum:
                weakest_held = min(held_momentum.values())
                strongest_new = max((m for c, m, _, _ in selected if c not in self._current_holdings), default=None)
                if strongest_new is not None and strongest_new - weakest_held < buffer:
                    # 不换仓：保留现有
                    keep = [item for item in ranked if item[0] in self._current_holdings][:top_n]
                    if keep:
                        selected = keep
                        decision.notes = (
                            f"新资产动量优势不足 {buffer * 100:.0f} 个百分点，"
                            "触发缓冲带，维持现有持仓（降低无谓换手）。"
                        )

        if not behavior["allow_entry"] and adaptive and not account.positions:
            decision.notes = f"「{getattr(state, 'label', regime)}」且当前空仓：不开新仓。{behavior['note']}"
            self._days_since_rebalance = 0
            return decision

        # 下降趋势里还有持仓：只减不加，止损/退出靠动量排名自然完成
        if not behavior["allow_entry"] and adaptive:
            decision.targets = self._held_targets(account, decision)
            # 总仓位压到该状态的上限
            held_total = sum(decision.targets.values())
            if held_total > gross_cap > 0:
                scale = gross_cap / held_total
                decision.targets = {c: w * scale for c, w in decision.targets.items()}
            decision.notes = (
                f"「{getattr(state, 'label', regime)}」：不开新仓，"
                f"把现有仓位压到上限 {gross_cap * 100:.0f}%。{behavior['note']}"
            )
            self._days_since_rebalance = 0
            return decision

        if not selected:
            decision.targets = {code: 0.0 for code in account.positions}
            decision.notes = (
                "没有任何资产通过绝对动量门槛，转为空仓持有现金。"
                f"（被过滤：{'; '.join(filtered[:4])}）"
            )
            self._current_holdings = set()
            self._days_since_rebalance = 0
            return decision

        # ---- 波动率目标缩放 ----------------------------------------------
        port_vol = sum(vol for _, _, vol, _ in selected) / len(selected) if selected else 0.0
        vol_scale = self.vol_target_scale(port_vol, target_vol) if port_vol > 0 else 0.5
        budget = gross_cap * vol_scale

        each = budget / len(selected)
        each = min(each, max_single)
        targets: dict[str, float] = {}
        for code, _momentum, _vol, reason in selected:
            if each >= min_weight:
                targets[code] = each
                decision.reasons[code] = f"动量排名入选：{reason}；仓位系数 {vol_scale:.2f}"

        decision.targets = targets
        for code in account.positions:
            if code not in targets:
                decision.targets[code] = 0.0
                decision.reasons.setdefault(code, "跌出动量排名，换出")

        self._current_holdings = set(targets)
        self._initialized = True
        self._days_since_rebalance = 0

        decision.notes = (
            f"市场状态「{getattr(state, 'label', regime)}」：{behavior['note']}。"
            f"动量排名 top{len(selected)}：{', '.join(c for c, _, _, _ in selected)}；"
            f"组合波动 {port_vol * 100:.1f}% vs 目标 {target_vol * 100:.0f}% -> 系数 {vol_scale:.2f}，"
            f"总仓位 {sum(targets.values()) * 100:.0f}%。"
        )
        return decision

    def _held_targets(self, account: AccountView, decision: StrategyDecision) -> dict[str, float]:
        """非调仓日：维持现有持仓**相对总权益**的权重。

        回归背景：早期版本用"持仓市值 / 持仓总市值"算权重，
        得到的是**组内占比**（合计 1.0），而不是相对账户权益的权重。
        于是只有一半仓位时，策略会要求把仓位加到 100%——
        非调仓日反而变成了"加仓指令"。
        """
        if account.equity <= 0:
            return {}
        return {
            code: pos.market_value(None) / account.equity
            for code, pos in account.positions.items()
            if pos.shares > 0
        }


__all__ = ["DualMomentumTop", "REGIME_BEHAVIOR"]
