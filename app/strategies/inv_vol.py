"""策略 B：趋势过滤的逆波动率配置（InvVolAllocation）。

灵感来源与改造说明
------------------
原始思想来自**风险平价（Risk Parity）**——按风险贡献而非资金平均分配权重，
让每类资产对组合波动的贡献相等。

**原策略的问题**（已核实）：
    * 项目调研中检索到的两篇中文研究（[沪深港大类资产配置比较](https://www.researchgate.net/publication/355903971)、
      [中铁信托：基于风险平价策略的高净值客户资产配置研究](http://crtrust.com/upload/user/1/2018-11-29/1543477648429_121_10.pdf)）
      **都只用了 2018 年单年数据**，样本期极短，不构成有效证据。
    * 中铁信托那篇**自己承认**："最大回撤的历史数据和未来的关联性不强，预测精度较低"。
    * 风险平价需要估计**协方差矩阵**。在资产数量少、样本有限时，矩阵求逆会放大估计误差，
      权重可能剧烈跳动甚至出现负权重。

**我做的四项改造**（每一项目标都是"减少参数、减少估计误差"）：
    1. **不做协方差矩阵求逆**，改用**逆波动率加权**（inverse volatility）。
       只需要每类资产的波动率，不需要相关矩阵——参数更少、更稳健。
       代价：放弃了"精确等风险贡献"，这是**主动接受的近似**。
    2. **加动量闸门**：只配置动量为正的资产。原版风险平价会"越跌越买"，
       在单边下跌里持续加仓；动量闸门直接切断这个行为。
    3. **权重平滑**：新旧目标权重做指数平滑，避免月度调仓时权重跳变导致的高换手。
    4. **市场状态自适应**：危机时整体降仓到防守水平，而不是死守目标权重。

风险声明
--------
逆波动率加权**不是**真正的风险平价，它忽略了资产间相关性。
当 A 股股债同跌（如 2013 年"钱荒"、2022 年）时，本策略的分散效果会**显著失效**。
这是已知缺陷，我没有找到能可靠解决它的低成本方法。
"""

from __future__ import annotations

from typing import Any

from app.strategies.base import AccountView, BaseStrategy, MarketContext, StrategyDecision

#: 各市场状态下的总仓位上限与目标波动
REGIME_BEHAVIOR: dict[str, dict[str, Any]] = {
    "uptrend": {"gross_cap": 1.00, "target_vol": 0.13, "note": "上升趋势：可满仓，让权益腿充分暴露"},
    "range": {"gross_cap": 0.70, "target_vol": 0.10, "note": "震荡：总仓位压到 70%，多留现金"},
    "downtrend": {"gross_cap": 0.45, "target_vol": 0.08, "note": "下降趋势：总仓位压到 45%，防守为主"},
    "crisis": {"gross_cap": 0.20, "target_vol": 0.06, "note": "危机：总仓位压到 20%，只留最稳的腿"},
}


def _apply_weight_cap(
    weights: dict[str, float], cap: float, *, total: float | None = None, max_iter: int = 20
) -> dict[str, float]:
    """在单资产上限约束下分配权重（削减 + 再分配，迭代收敛）。

    为什么不能简单裁剪：把超过上限的权重直接砍到 cap，再把总和归一化，
    被砍掉的部分会按比例**加回**到其他资产——如果其他资产也已经在上限，
    结果仍然超限（实测得到 0.35 > cap 0.30）。

    正确做法：超限的钉在上限，剩余额度按比例分给未达上限的资产，迭代到稳定。

    Args:
        weights: 待处理的权重（相对值或绝对值均可）。
        cap: 单资产上限。
        total: 目标总额。None 表示保持原总和不变（归一化分配）。
    """
    positive = {k: v for k, v in weights.items() if v > 0}
    if not positive:
        return {}

    target_total = total if total is not None else sum(positive.values())
    if cap <= 0 or target_total <= 0:
        return {k: 0.0 for k in positive}

    # 即使平均分配也超限 -> 无法满足，全部钉在上限（宁可少配也不越限）
    if cap * len(positive) < target_total:
        return {k: cap for k in positive}

    result = dict(positive)
    fixed: set[str] = set()
    for _ in range(max_iter):
        remaining_total = target_total - sum(result[k] for k in fixed)
        free = [k for k in result if k not in fixed]
        if not free:
            break
        free_sum = sum(result[k] for k in free)
        if free_sum <= 0:
            break
        # 按当前比例把剩余额度分给自由资产，超限的钉住后重来
        scaled = {k: result[k] * remaining_total / free_sum for k in free}
        newly_fixed = [k for k in free if scaled[k] > cap + 1e-12]
        if not newly_fixed:
            result.update(scaled)
            break
        for k in newly_fixed:
            result[k] = cap
            fixed.add(k)
    return result


class InvVolAllocation(BaseStrategy):
    """逆波动率加权 + 动量闸门 + 权重平滑。"""

    name = "inv-vol"
    label = "B · 逆波动率配置+动量闸门"
    description = (
        "在股票/债券/黄金等低相关资产间按 1/波动率 分配权重，让波动大的资产少配；"
        "只配置动量为正的资产（避免越跌越买）；权重做指数平滑降低换手。"
        "本质是「不预测方向、只管理风险」的配置型策略。"
    )
    source_note = (
        "灵感：风险平价 / 全天候（Bridgewater 思路的公开描述）。"
        "改造：协方差矩阵求逆 -> 逆波动率加权；加动量闸门；加权重平滑；加市场状态自适应。"
        "未使用任何受版权保护的第三方代码，全部自行实现。"
    )
    default_params: dict[str, Any] = {
        "vol_window": 60,
        "momentum_window": 120,
        "rebalance_days": 20,  # 约每月一次
        "smoothing": 0.35,  # 新权重的采纳比例（0=完全不调，1=立刻切换）
        "max_single_weight": 0.45,
        "min_weight": 0.05,
        "target_vol": 0.11,
        "regime_adaptive": True,
        "defensive_symbols": [],  # 可选：债券/黄金代码，危机时优先保留
    }

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._last_targets: dict[str, float] = {}
        self._days_since_rebalance: int = 10**6  # 首次立即调仓
        #: 是否已经成功算过一次。若首日因数据不足/闸门全拦而算不出权重，
        #: 必须允许下一个交易日**再次尝试**，不能因为"有目标了"就冻住。
        self._initialized: bool = False

    def decide(self, ctx: MarketContext, account: AccountView) -> StrategyDecision:
        params = self.params
        regime = ctx.regime_of()
        state = ctx.regime_state()
        behavior = REGIME_BEHAVIOR.get(regime, REGIME_BEHAVIOR["range"])
        adaptive = bool(params.get("regime_adaptive", True))

        gross_cap = behavior["gross_cap"] if adaptive else 1.0
        # target_vol：regime 给相对档位，配置值给整体风险偏好系数（默认 0.11 = 1.0x）。
        # 早先 adaptive 时直接丢弃配置值 → 该参数失效、敏感性扫描同值（Tier D）。
        base_target_vol = float(params.get("target_vol", 0.11))
        target_vol = (
            float(behavior["target_vol"]) * (base_target_vol / 0.11)
            if adaptive
            else base_target_vol
        )

        decision = StrategyDecision(trade_date=ctx.trade_date)
        decision.adaptations = {
            "regime": regime,
            "regime_label": getattr(state, "label", regime),
            "gross_cap": gross_cap,
            "target_vol": target_vol,
            "why": behavior["note"],
        }

        self._days_since_rebalance += 1
        rebalance_days = int(params.get("rebalance_days", 20))
        must_rebalance = self._days_since_rebalance >= rebalance_days

        # 危机时不受调仓周期限制，立刻降仓（风控优先）
        if regime == "crisis" and adaptive:
            must_rebalance = True

        if not must_rebalance and self._initialized:
            # 非调仓日：维持上次目标，不做任何交易（这是降低换手的关键）
            decision.targets = dict(self._last_targets)
            # M-15：**状态降级属于风控，不能等调仓日**。
            # 早先只有 crisis 会把 must_rebalance 置真；uptrend → range/downtrend
            # 之后最多 20 个交易日仍按原仓位裸跑，状态上限形同虚设。
            # 只压降、不放大：上限放宽时等下一个调仓日再恢复，
            # 避免为了"跟上限"在非调仓日又买回来（多付一次成本）。
            if adaptive and gross_cap < 1.0:
                held_total = sum(decision.targets.values())
                if held_total > gross_cap > 0:
                    scale = gross_cap / held_total
                    decision.targets = {c: w * scale for c, w in decision.targets.items()}
                    # 压降后的权重成为新的基线：恢复靠下一次调仓，而不是下一个交易日
                    self._last_targets = dict(decision.targets)
                    decision.notes = (
                        f"距上次调仓 {self._days_since_rebalance} 天（周期 {rebalance_days} 天），"
                        f"但「{getattr(state, 'label', regime)}」要求总仓位 ≤ {gross_cap * 100:.0f}%："
                        "风控不等调仓日，先按比例压降。"
                    )
                    return decision
            decision.notes = (
                f"距上次调仓 {self._days_since_rebalance} 天（周期 {rebalance_days} 天），"
                "本次不调仓，维持既有权重以节省交易成本。"
            )
            return decision

        # ---- 1) 计算逆波动率权重 ------------------------------------------
        vol_window = int(params.get("vol_window", 60))
        momentum_window = int(params.get("momentum_window", 120))
        min_weight = float(params.get("min_weight", 0.05))
        max_single = float(params.get("max_single_weight", 0.45))

        scored: list[tuple[str, float, float, str]] = []  # (code, inv_vol, vol, reason)
        excluded: list[str] = []
        for code, bar in ctx.bars.items():
            if bar.available_days < max(vol_window, momentum_window) + 5:
                excluded.append(f"{code}(数据不足 {bar.available_days} 天)")
                continue
            vol = bar.realized_vol(vol_window)
            momentum = bar.momentum(momentum_window)
            if vol <= 1e-6:
                excluded.append(f"{code}(波动率异常)")
                continue
            if momentum <= 0:
                excluded.append(f"{code}(动量 {momentum * 100:+.1f}% 为负，闸门拦截)")
                continue
            scored.append((code, 1.0 / vol, vol, f"动量 {momentum * 100:+.1f}%，年化波动 {vol * 100:.1f}%"))

        if not scored:
            decision.targets = {code: 0.0 for code in account.positions}
            decision.notes = (
                "所有标的都被动量闸门拦截或数据不足，转为空仓/持有现金。"
                f"被排除：{'; '.join(excluded[:5])}"
            )
            self._last_targets = {}
            # 不置 _initialized：允许下一个交易日重新尝试（否则会一直空仓到周期结束）
            self._days_since_rebalance = 0
            return decision

        inv_sum = sum(item[1] for item in scored)
        raw = {code: inv_v / inv_sum for code, inv_v, _, _ in scored}

        # 单资产上限：用"削减+再分配"迭代收敛，而不是简单裁剪。
        # 简单裁剪（min(w, cap) 后归一化）会把超限部分又按比例加回去，
        # 结果仍然超过上限——实测得到 0.35 > cap 0.30。
        raw = _apply_weight_cap(raw, max_single)

        # ---- 2) 波动率目标缩放总仓位 --------------------------------------
        # 用加权平均波动作为组合波动代理（忽略相关性，是保守的近似）
        port_vol = sum(raw[code] * vol for code, _, vol, _ in scored if code in raw)
        vol_scale = self.vol_target_scale(port_vol, target_vol) if port_vol > 0 else 0.5
        budget = gross_cap * vol_scale

        target = {code: w * budget for code, w in raw.items()}
        target = {code: w for code, w in target.items() if w >= min_weight}
        # 去掉小权重后按同一套上限规则重新分配，保证既用满预算又不超单资产上限
        target = _apply_weight_cap(target, max_single, total=budget)

        # ---- 3) 权重平滑（降换手）-----------------------------------------
        smoothing = float(params.get("smoothing", 0.35))
        smoothed: dict[str, float] = {}
        for code in set(target) | set(self._last_targets):
            old = self._last_targets.get(code, 0.0)
            new = target.get(code, 0.0)
            smoothed[code] = old + (new - old) * smoothing

        decision.targets = {code: w for code, w in smoothed.items() if w > 1e-6}
        for code, weight in decision.targets.items():
            detail = next((r for c, _, _, r in scored if c == code), "维持上次权重（平滑中）")
            decision.reasons[code] = (
                f"逆波动率权重 {weight * 100:.1f}%：{detail}；"
                f"组合波动 {port_vol * 100:.1f}% vs 目标 {target_vol * 100:.0f}% -> 系数 {vol_scale:.2f}，"
                f"平滑系数 {smoothing}"
            )

        self._last_targets = dict(decision.targets)
        self._initialized = True
        self._days_since_rebalance = 0

        decision.notes = (
            f"市场状态「{getattr(state, 'label', regime)}」：{behavior['note']}。"
            f"配置 {len(decision.targets)} 个资产，总仓位 {sum(decision.targets.values()) * 100:.0f}%"
            f"（上限 {gross_cap * 100:.0f}% × 波动系数 {vol_scale:.2f}）。"
            + (f" 被闸门排除：{'; '.join(excluded[:4])}" if excluded else "")
        )
        return decision


__all__ = ["InvVolAllocation", "REGIME_BEHAVIOR"]
