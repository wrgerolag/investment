"""策略 A：慢趋势跟踪 + 回撤止损（TrendFollowGuard）。

灵感来源与改造说明
------------------
原始思想来自**双均线趋势跟踪**（经典教材与多个开源框架的入门策略）。

**原策略的问题**（已交叉验证）：
    * 三个独立中文来源一致指出：双均线在**震荡市必然亏损**，假信号频繁
      （[Wayland Zhang 量化教材](https://waylandz.com/quant-book/)、
      [BigQuant](https://bigquant.com/wiki/topic/37c786f596)、
      [策引](https://www.myinvestpilot.com/docs/strategies/dual-moving-average)）。
    * **本地可复现的失败案例**：本项目实测 `000001 平安银行 dual-ma(20/60)`
      2024-01-02 ~ 2026-10-15 总收益 **-13.64%**、胜率 **12.5%**、17 笔交易，
      同期买入持有 **+50.80%**。

**我做的四项改造**（每一项都对应一个已识别的缺陷）：
    1. 参数变慢：(20,60) -> (60,120)。直接减少穿越次数与换手。
    2. 连续确认：金叉后需连续 `confirm_days` 天站上慢线才建仓，过滤单日穿刺。
    3. 新增跟踪止损：从持仓最高价回撤超过阈值无条件清仓（原策略没有止损）。
    4. 波动率目标：按目标年化波动缩放仓位，高波动自动降仓。

**市场自适应（"与时俱进"）**：
    uptrend   正常持有，止损放松到 stop_loss_uptrend
    range     仓位减半、只做确认更强的信号（震荡市是双均线的坟墓）
    downtrend 不开新仓，止损收紧
    crisis    强制清仓空仓，任何反弹都不参与

风险声明
--------
本策略在**震荡市与假突破市会持续小亏**，这是趋势跟踪的固有成本，不是 bug。
它用"多数时间小亏 + 少数时间大赚"换取长期正期望，**不保证正收益**。
"""

from __future__ import annotations

from typing import Any

from app.strategies.base import AccountView, BaseStrategy, MarketContext, StrategyDecision

#: 各市场状态下的行为参数（这就是"自适应"的具体体现，可被配置覆盖）
REGIME_BEHAVIOR: dict[str, dict[str, Any]] = {
    "uptrend": {
        "position_cap": 1.00,
        "stop_loss": -0.15,  # 趋势里给足波动空间，避免被正常回调打掉
        "target_vol": 0.14,
        "allow_entry": True,
        "note": "上升趋势：可满仓，止损放宽到 -15%，允许开新仓",
    },
    "range": {
        "position_cap": 0.50,
        "stop_loss": -0.08,
        "target_vol": 0.10,
        "allow_entry": True,
        "note": "震荡：仓位上限砍半，止损收紧到 -8%，只做确认充分的信号",
    },
    "downtrend": {
        "position_cap": 0.30,
        "stop_loss": -0.06,
        "target_vol": 0.08,
        "allow_entry": False,
        "note": "下降趋势：不开新仓、只减不加，止损收紧到 -6%",
    },
    "crisis": {
        "position_cap": 0.00,
        "stop_loss": -0.04,
        "target_vol": 0.05,
        "allow_entry": False,
        "note": "危机：强制清仓，不参与任何反弹",
    },
}


class TrendFollowGuard(BaseStrategy):
    """慢趋势跟踪 + 跟踪止损 + 波动率目标。"""

    name = "trend-guard"
    label = "A · 慢趋势跟踪+回撤止损"
    description = (
        "用 MA60/MA120 判断趋势方向，连续确认后建仓；"
        "从持仓最高价回撤超过阈值无条件止损；按目标波动缩放仓位。"
        "空仓也是一种仓位——趋势向下时它大部分时间持有现金。"
    )
    source_note = (
        "灵感：双均线趋势跟踪（经典教材/多框架入门策略）。"
        "改造：参数放慢至 60/120、加连续确认、加跟踪止损、加波动率目标、加市场状态自适应。"
        "未使用任何受版权保护的第三方代码，全部自行实现。"
    )
    default_params: dict[str, Any] = {
        "fast_window": 60,
        "slow_window": 120,
        #: 调仓周期（交易日）。**只在调仓日换标的**，期间只做风控。
        #: 实测：每天重排候选会导致标的反复进出（1-3 个候选每天变），
        #: 117 个交易日产生 29 笔交易，几乎全是噪声换手。
        "rebalance_days": 20,
        "confirm_days": 3,
        #: 退出缓冲：已持仓的标的，价格跌破慢线这么多才判定"趋势破坏"
        "exit_buffer": 0.02,
        "target_vol": 0.12,
        "vol_window": 20,
        "regime_adaptive": True,
        "max_positions": 3,
        "min_weight": 0.05,
    }

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        super().__init__(params)
        self._days_since_rebalance: int = 10**6  # 首次立即调仓
        self._held: set[str] = set()

    def decide(self, ctx: MarketContext, account: AccountView) -> StrategyDecision:
        params = self.params
        regime = ctx.regime_of()
        state = ctx.regime_state()
        behavior = dict(REGIME_BEHAVIOR.get(regime, REGIME_BEHAVIOR["range"]))
        adaptive = bool(params.get("regime_adaptive", True))

        pos_cap = behavior["position_cap"] if adaptive else 1.0
        # 震荡市是否允许开新仓，可被账户参数覆盖（默认允许、仓位砍半）。
        # 2026-11-27 诊断：A 在 range 段年化 -5.65%（592 天里 419 天空仓），
        # 主要亏损来自 range 里的假突破；禁开仓是待验证的改进假设。
        if adaptive and regime == "range":
            behavior["allow_entry"] = bool(
                params.get("range_allow_entry", behavior["allow_entry"])
            )
        # target_vol：regime 给**相对**风险档位，配置值给整体风险偏好系数
        # （默认 0.12 = 1.0x）。早先 adaptive 时直接覆盖成 behavior 值，
        # 参数完全失效——敏感性扫描三档同值、无法验证波动目标是否有效（Tier D）。
        base_target_vol = float(params.get("target_vol", 0.12))
        target_vol = (
            float(behavior["target_vol"]) * (base_target_vol / 0.12)
            if adaptive
            else base_target_vol
        )

        decision = StrategyDecision(trade_date=ctx.trade_date)

        # 用**真实持仓**同步内部状态，避免内部状态与账户脱节
        # （同 dual-momentum 的回归：状态脱节会导致策略走错分支而长期空仓）
        self._held = {c for c, p in account.positions.items() if p.shares > 0}

        decision.adaptations = {
            "regime": regime,
            "regime_label": getattr(state, "label", regime),
            "position_cap": pos_cap,
            "target_vol": target_vol,
            "stop_loss": behavior["stop_loss"],
            "allow_entry": behavior["allow_entry"],
            "why": behavior["note"],
        }

        # ---- 1) 风控优先：跟踪止损（每天检查，不等调仓日）-----------------
        stopped: list[str] = []
        for code, pos in account.positions.items():
            snap = ctx.snapshot(code)
            price = snap.price if snap else None
            if price is None:
                continue
            drawdown = pos.drawdown_from_peak(price)
            threshold = behavior["stop_loss"] if adaptive else -0.10
            if drawdown <= threshold:
                decision.targets[code] = 0.0
                decision.reasons[code] = (
                    f"跟踪止损触发：从持仓最高价 {pos.highest_price:.4f} 回撤 {drawdown * 100:.1f}%"
                    f"（阈值 {threshold * 100:.0f}%，市场状态「{getattr(state, 'label', regime)}」）"
                )
                stopped.append(code)

        if regime == "crisis" and adaptive:
            for code in account.positions:
                decision.targets[code] = 0.0
                decision.reasons.setdefault(code, "危机状态：强制清仓，不参与下跌")
            decision.force_flat = True
            self._held = set()
            decision.notes = "识别为危机状态（急跌+高波动），策略强制空仓等待。"
            return decision

        # ---- 2) 退出检查（带缓冲，独立于调仓日）---------------------------
        # 已持仓的标的只要没跌破"慢线下方 exit_buffer"就继续持有，
        # 不必每天重新论证一次趋势——这正是原版双均线换手高的根源。
        exits = self._check_exits(ctx, account)

        # ---- 3) 调仓闸门：非调仓日只做风控，不做标的轮换 ------------------
        self._days_since_rebalance += 1
        rebalance_days = int(params.get("rebalance_days", 20))
        is_rebalance_day = self._days_since_rebalance >= rebalance_days

        if not is_rebalance_day:
            for code, pos in account.positions.items():
                if code in decision.targets:  # 已被止损
                    continue
                if code in exits:
                    decision.targets[code] = 0.0
                    decision.reasons[code] = exits[code]
                else:
                    # 继续持有，目标=当前权重（引擎的死区会过滤掉微小漂移）
                    snap = ctx.snapshot(code)
                    price = snap.price if snap else None
                    current = pos.market_value(price) / account.equity if account.equity > 0 else 0.0
                    decision.targets[code] = current
                    decision.reasons[code] = "持有中（未到调仓日，不重新论证趋势）"
            self._apply_target_cap(decision, pos_cap)
            decision.notes = (
                f"距上次调仓 {self._days_since_rebalance} 天（周期 {rebalance_days} 天）："
                f"本次只做风控检查，不轮换标的。"
                + (f" 退出：{', '.join(exits)}。" if exits else "")
                + (f" 止损：{', '.join(stopped)}。" if stopped else "")
            )
            return decision

        if not behavior["allow_entry"] and adaptive:
            decision.notes = (
                f"当前「{getattr(state, 'label', regime)}」：只减不加。{behavior['note']}"
            )
            self._apply_exits_and_hold(decision, account, exits, ctx, pos_cap)
            self._days_since_rebalance = 0
            return decision

        # ---- 4) 调仓日：选候选并计算目标权重 ------------------------------
        candidates = self._rank_candidates(ctx, regime)
        if not candidates:
            decision.notes = "没有通过趋势确认的标的，保持空仓（空仓也是决策）。"
            self._apply_exits_and_hold(decision, account, exits, ctx, pos_cap)
            self._days_since_rebalance = 0
            return decision

        picked = candidates[: int(params.get("max_positions", 3))]

        vols = [
            ctx.history(code).realized_vol(int(params.get("vol_window", 20)))
            for code, _, _ in picked
            if ctx.history(code)
        ]
        avg_vol = sum(vols) / len(vols) if vols else 0.0
        vol_scale = self.vol_target_scale(avg_vol, target_vol) if avg_vol > 0 else 0.5
        budget = pos_cap * vol_scale

        equal = budget / len(picked) if picked else 0.0
        min_weight = float(params.get("min_weight", 0.05))
        for code, _score, reason in picked:
            weight = equal if equal >= min_weight else 0.0
            decision.targets[code] = weight
            decision.reasons[code] = (
                f"{reason}；波动率目标 {target_vol * 100:.0f}% / 实测 {avg_vol * 100:.0f}% "
                f"-> 仓位系数 {vol_scale:.2f}"
            )

        # 不在候选里的持仓：若已触发退出条件则清零，否则保留（不因为排名靠后就砍掉）
        for code, pos in account.positions.items():
            if code in decision.targets:
                continue
            if code in exits:
                decision.targets[code] = 0.0
                decision.reasons[code] = exits[code]
            else:
                snap = ctx.snapshot(code)
                price = snap.price if snap else None
                current = pos.market_value(price) / account.equity if account.equity > 0 else 0.0
                decision.targets[code] = current
                decision.reasons[code] = "趋势仍完好，继续持有（未进入本次加仓名单）"

        self._apply_target_cap(decision, pos_cap)
        self._held = {c for c, w in decision.targets.items() if w > 1e-9}
        self._days_since_rebalance = 0

        decision.notes = (
            f"市场状态「{getattr(state, 'label', regime)}」：{behavior['note']}。"
            f"调仓日：入选 {len(picked)} 个标的，总仓位预算 {budget * 100:.0f}%"
            f"（上限 {pos_cap * 100:.0f}% × 波动系数 {vol_scale:.2f}）。"
            + (f" 已止损：{', '.join(stopped)}。" if stopped else "")
            + (f" 已退出：{', '.join(exits)}。" if exits else "")
        )
        return decision

    # -- 内部 ---------------------------------------------------------------

    def _check_exits(self, ctx: MarketContext, account: AccountView) -> dict[str, str]:
        """退出检查（带缓冲）：只有明确跌破慢线下方 exit_buffer 才算趋势破坏。

        与"入选条件"（要求价格站上慢线）之间留有缓冲带，避免在慢线附近
        反复进出——这是双均线策略换手高的直接原因。
        """
        slow = int(self.params.get("slow_window", 120))
        buffer = float(self.params.get("exit_buffer", 0.02))
        exits: dict[str, str] = {}
        for code in account.positions:
            bar = ctx.history(code)
            if bar is None:
                continue
            ma_slow = bar.moving_average(slow)
            snap = bar.latest()
            price = snap.price if snap else None
            if ma_slow is None or price is None:
                continue
            if price < ma_slow * (1.0 - buffer):
                exits[code] = (
                    f"趋势破坏退出：价格 {price:.4f} 跌破 MA{slow} {ma_slow:.4f} "
                    f"超过 {buffer * 100:.0f}% 缓冲带"
                )
        return exits

    def _apply_exits_and_hold(
        self,
        decision: StrategyDecision,
        account: AccountView,
        exits: dict[str, str],
        ctx: MarketContext,
        cap: float,
    ) -> None:
        """不开新仓时：退出的清零，其余保留。"""
        for code, pos in account.positions.items():
            if code in decision.targets:
                continue
            if code in exits:
                decision.targets[code] = 0.0
                decision.reasons[code] = exits[code]
            else:
                snap = ctx.snapshot(code)
                price = snap.price if snap else None
                current = pos.market_value(price) / account.equity if account.equity > 0 else 0.0
                decision.targets[code] = current
                decision.reasons[code] = "持有中（不开新仓，但未触发退出）"
        self._apply_target_cap(decision, cap)

    def _rank_candidates(self, ctx: MarketContext, regime: str) -> list[tuple[str, float, str]]:
        """筛出满足趋势条件的标的，按动量排序。"""
        fast = int(self.params.get("fast_window", 60))
        slow = int(self.params.get("slow_window", 120))
        confirm = int(self.params.get("confirm_days", 3))
        out: list[tuple[str, float, str]] = []

        for code, bar in ctx.bars.items():
            if bar.available_days < slow + confirm + 2:
                continue
            closes = bar.close()
            price = float(closes.iloc[-1])
            ma_fast = bar.moving_average(fast)
            ma_slow = bar.moving_average(slow)
            if ma_fast is None or ma_slow is None:
                continue

            # 条件 1：快线在慢线上方（多头排列）
            if ma_fast <= ma_slow:
                continue
            # 条件 2：价格在慢线上方
            if price <= ma_slow:
                continue
            # 条件 3：连续 confirm 天站上慢线（过滤单日穿刺）
            above_count = 0
            for i in range(1, confirm + 1):
                tail = closes.iloc[:-i] if i > 0 else closes
                if len(tail) < slow:
                    break
                if float(tail.iloc[-1]) > float(tail.tail(slow).mean()):
                    above_count += 1
            if above_count < confirm:
                continue
            # 条件 4（震荡市加严）：慢线本身必须走平或向上
            ma_slow_prev = float(closes.iloc[:-20].tail(slow).mean()) if len(closes) > slow + 20 else None
            if regime == "range" and ma_slow_prev is not None and ma_slow <= ma_slow_prev:
                continue

            momentum = bar.momentum(slow)
            reason = (
                f"MA{fast}({ma_fast:.4f}) > MA{slow}({ma_slow:.4f})，"
                f"价格 {price:.4f} 站上慢线，连续 {above_count + 1} 天确认"
                "（含今日；above_count 只数了前 confirm 天）"
            )
            out.append((code, momentum, reason))

        out.sort(key=lambda item: item[1], reverse=True)
        return out

    def _apply_target_cap(self, decision: StrategyDecision, cap: float) -> None:
        """把**全部正目标权重**压到 cap 以内（按比例缩减），**并改写理由**。

        为什么必须同时改写理由
        ----------------------
        这个函数会**实质降低**目标权重，引擎据此卖出。但它的调用方在
        非调仓日给的理由是「持有中（未到调仓日，不重新论证趋势）」——
        那句话在缩放之后就成了假话。实测台账里因此出现：

            卖出 009267  3308 份（占持仓 65%）
            理由：持有中（未到调仓日，不重新论证趋势）

        用户看到会以为程序自相矛盾。真实原因是**风控**：
        下降趋势里把权益总仓位上限压到 `cap`，超出部分必须减掉。
        所以这里把缩放写进理由，让台账说人话。

        为什么统计全部目标、而不是只统计已持仓
        --------------------------------------
        调仓日**新入选**的标的还不在持仓里。只压持仓会让当日总敞口达到
        `cap + 新标的预算`（最坏 2×cap），次日才被压回，白白多一次换手。
        cap 的语义是「权益总仓位上限」，对新入选与继续持有必须一视同仁。
        """
        positive = {c: w for c, w in decision.targets.items() if w > 0}
        total = sum(positive.values())
        if total > cap and total > 0:
            scale = cap / total
            for code in positive:
                decision.targets[code] = positive[code] * scale
                original = decision.reasons.get(code, "")
                decision.reasons[code] = (
                    f"风控压仓：目标总权重 {total:.1%} 超过当前上限 {cap:.1%}，"
                    f"按比例缩至 {scale:.1%}（该标的 {positive[code]:.1%} -> "
                    f"{positive[code] * scale:.1%}）"
                    + (f"；原策略判断：{original}" if original else "")
                )


__all__ = ["TrendFollowGuard", "REGIME_BEHAVIOR"]
