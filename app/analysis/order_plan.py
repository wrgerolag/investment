"""可执行订单计划：把"买什么"翻译成**能直接挂条件单的具体价格**。

用户的原话
----------
「写明什么价格买入，什么价格卖出，也就是说给我足够设置条件单的信息」

这个模块就是干这个的。它回答的不是"这只股票好"，而是：

    入场触发价 = ?      止损价 = ?      止盈价 = ?      买多少股 = ?

专业依据
--------
1. **止损用 ATR（海龟 2N）**，而不是拍脑袋的百分比。
   `止损 = 入场 − 2×ATR`。波动大的标的止损自动放宽，避免被正常噪音打掉。
2. **头寸由风险预算反推**（`单位 = 权益 × 风险% ÷ 每股风险`），
   使每一笔的**最大亏损金额恒定**。用户能接受 16% 组合回撤，
   8 个持仓 → 每笔 2% —— 这就是风险预算的来源。
3. **止损价必须落在跌停价之上**。A 股有涨跌停，如果止损价低于跌停价，
   那根 K 线**根本到不了那个价格**，条件单永远不触发——用户以为挂了保护，
   实际没有。这个检查必须做。
4. **限价单不保证成交**（[止损限价单的权衡](https://xiaoyinsi.com/wiki/stocks/stop-limit-order)）：
   触发器与"能接受的最差价"是两件事。所以每单都同时给
   **触发价**与**建议委托价**，并说明突破买入可能滑点。

为什么不给"目标价"式的预测
--------------------------
止盈用**阶梯 + 跟踪止盈**，而不是"涨到 X 元就卖"：
前者在趋势里能吃到大部分涨幅，后者会在半路下车。
所有价格都是**风险管理的产物**，不是对未来的预测。

本模块**不下单、不接券商**，只产出人可读、可抄进条件单的参数。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from app.analysis.gates import apply_plan_gates, resolve_execution
from app.analysis.indicators import (
    DEFAULT_ATR_PERIOD,
    a_share_price_limits,
    atr_latest,
    atr_percent,
    atr_stop_price,
    position_size,
)

#: 入场方式。**默认用回调买入**，理由见 `EntryStyle` 的说明。
EntryStyle = Literal["pullback", "breakout", "market"]

#: 单笔风险占权益比例 —— 由"可接受回撤 ÷ 持仓数"反推（见模块文档）
DEFAULT_RISK_PER_TRADE = 0.02

#: 单一标的最大权重（避免单一持仓决定组合命运）
DEFAULT_MAX_WEIGHT = 0.20

#: 组合层面的风险上限。用户说可接受 15-17 个点，取中值 16%。
#: 所有持仓的止损风险之和超过它 → 说明**同时被打掉**时会超出容忍度。
DEFAULT_PORTFOLIO_RISK_LIMIT = 0.16

#: 止盈阶梯（以 ATR 为单位）。**F01/F02 之后这些只是 fallback 默认值**：
#: 真正的单一真源是 `ExecutionSettings.take_profit_ladder`。
#: 档位从 2/4 ATR 改成 3/6 ATR、止损从 2 ATR 收紧到 1.5 ATR 后，
#: 首档盈亏比 ≈ 2:1，才可能通过 1.5 的硬门槛（旧结构 ≈1:1，
#: 是「小赚就跑、大亏死扛」的根源）。
TAKE_PROFIT_ATR_LADDER: tuple[tuple[float, float], ...] = (
    (3.0, 0.33),  # 涨 3 个 ATR：卖出 1/3，锁定利润
    (6.0, 0.33),  # 涨 6 个 ATR：再卖 1/3
)
#: 剩余仓位用跟踪止盈：从最高点回撤 N 倍 ATR 离场（吊灯止损）
TRAILING_ATR_MULTIPLE = 3.0

#: 限价单上浮比例：买入委托价略高于触发价以提高成交概率。
#: 0.2% 是"愿意多付一点确保成交"的常规幅度；太小容易挂不上，太大就成了追高。
ENTRY_LIMIT_SLIPPAGE = 0.002

#: 下限判定的取整容差。价格取整到若干位小数，低价格标的（如 1.2 元的基金）
#: 相对误差可达 0.04%，足以把 1.0000% 的下限压到 0.9976%。
#: 所以比较下限时留 0.1% 的容差——**这不是放水下限**，
#: 而是承认"报价精度"本身的限制。
_FLOOR_TOLERANCE = 0.001

#: 止盈下限的取整余量。入场价与止盈价各自向下取整一次，
#: 两次误差叠加会击穿下限；多要 1% 余量让取整后仍在下限之上。
TP_FLOOR_BUFFER = 1.01

#: 长期持有模式的止损倍数。
#:
#: 为什么要单独给一个更大的倍数：用户对场外基金是**长期投资**
#: （"红利低波这种能接受十年以上持续投资"）。
#: 对十年持有的标的用 1.5×ATR（可能只有净值日常波动量级）做止损，
#: 会在第一次正常回调时就被扫出去，然后眼睁睁看着它涨回去——
#: 这正是我在追踪模块里写的"止损被打掉后迅速涨回 = ATR 倍数偏紧"。
#:
#: 所以长期模式的止损**不是止损，而是"该重新审视这只基金"的提醒位**：
#: 放得很宽（6×ATR），价格真到这里说明风格或基本面已经变了。
LONG_TERM_STOP_ATR_MULTIPLE = 6.0

#: 长期持有模式的止盈改用**更长周期的目标**：不按 ATR 分批，而是给
#: 一个"远到不需要盯"的参考位，落袋靠再平衡而不是靠止盈单。
LONG_TERM_TAKE_PROFIT_PCT = 0.50


#: 报价精度（小数位）按**资产类型**分流到各市场的真实报价单位（M-2）。
#:
#: 为什么不能按价格量级自适应（早先的实现）：
#: 量级规则给 12.3 元的股票 4 位小数 -> 12.345 元，而 A 股 tick 是 0.01，
#: "抄进条件单"可能被拒或静默取整；4 元 ETF 给 4 位，tick 应是 0.001。
#: `_round_stop` 的保守语义（向下取整让风险偏大）也会被非 tick 精度抹掉。
#:
#: 交易所规则与场外基金规则必须用显式的资产类型分支隔离——
#: H-8/M-2/L-4/L-5 都是"交易所规则漏套场外基金"或其反例的同一个模式。
#:
#: 真实报价单位：
#:     股票（沪深北交易所，含创业板/科创板）：0.01 元 -> 2 位
#:     ETF/LOF（场内）：0.001 元 -> 3 位
#:     场外基金净值：0.0001 元 -> 4 位（净值本身就是 4 位精度）
#:     指数：0.01 元 -> 2 位（仅展示，不可直接挂条件单）
def _quote_decimals(price: float, asset_type: str = "fund") -> int:
    if asset_type in ("stock", "index"):
        return 2
    if asset_type == "etf":
        return 3
    return 4  # fund 及其它：按净值 4 位


def _round_stop(value: float, anchor: float | None = None, asset_type: str = "fund") -> float:
    """止损价取整（**向下取整**）。

    为什么要向下而不是四舍五入：四舍五入会让止损价**靠近入场价**，
    实际风险比设计值偏小；止损的取整方向应当是让风险**略微偏大**（保守）。

    Args:
        anchor: 决定小数位的参考价（通常是入场价）。
        asset_type: 决定报价精度的资产类型（M-2，见 `_quote_decimals`）。
    """
    scale = 10 ** _quote_decimals(anchor if anchor is not None else value, asset_type)
    return math.floor(value * scale) / scale


def _round_take_profit(value: float, entry: float, asset_type: str = "fund") -> float:
    """止盈价取整（**向远离入场价的方向**取整）。

    止损保守、止盈也保守：宁可多等一点才止盈，也不要因为取整
    把盈亏比压到 1 以下。
    """
    scale = 10 ** _quote_decimals(entry, asset_type)
    q = math.floor(value * scale) / scale
    return q if q >= entry else math.ceil(value * scale) / scale

#: **止损的最小距离（占价格比例）**。
#:
#: 为什么必须有下限——一个真实例子：
#:     009267（广发双债添利债券E）ATR 只有 0.0003 元（0.04%），
#:     1.5×ATR 止损离入场价 **0.10%**。任何正常的净值波动都会瞬间打掉它，
#:     这不是风控，是**制造无意义的交易**。
#:
#: 低波动标的（债券基金、货币基金）的 ATR 会趋近于 0，
#: 按比例下限兜底才能让止损落在"日常噪音之外"。
#:
#: 取值依据：A 股宽基日波动约 1-1.5%，债券基金约 0.1-0.3%。
#: 取 2% / 1% 意味着"至少要跌掉一两天的典型波动"才认输。
MIN_STOP_PCT_EQUITY = 0.02  # 股票 / ETF
MIN_STOP_PCT_FUND = 0.01  # 场外基金（含债券基金）


@dataclass(frozen=True)
class ExitRule:
    """一档**生成日即可确定**的出场规则（F01）。

    D6 认知修正：旧注释把整条跟踪止盈判为「触发价取决于未来最高价、
    无法提前挂固定价」，只对最终吊灯线成立。首档止盈价、以及每档成交后
    剩余仓位的新止损价（保本 / 上移到上一档价）都是**固定价**，
    完全可以随条件单一起提前挂。
    """

    tier: int                 # 档序，0 起
    label: str
    price: float              # 止盈触发价（固定）
    sell_fraction: float      # 卖出占**初始**仓位比例
    stop_after: float         # 本档成交后剩余仓位的新止损价（固定）

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "label": self.label,
            "price": round(self.price, 6),
            "sell_fraction": self.sell_fraction,
            "stop_after": round(self.stop_after, 6),
        }


@dataclass(frozen=True)
class TrailingRule:
    """吊灯止损：需每日改单的**浮动**部分（F01）。"""

    distance: float           # = trailing_atr_multiple × ATR（金额）
    atr_multiple: float
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "distance": round(self.distance, 6),
            "atr_multiple": self.atr_multiple,
            "enabled": self.enabled,
        }


def render_exit_note(
    rules: list[ExitRule],
    trailing: TrailingRule | None,
    *,
    last_price: float,
) -> str:
    """把结构化出场规则渲染成两段文案（**唯一渲染入口**，禁止平行手写）。

    ① 可提前挂的固定单：每档止盈价 + 成交后要改到的新止损价；
    ② 需每日改单：吊灯线 = 持仓期最高价 − distance，取决于未来最高价。
    """
    if not rules and trailing is None:
        return ""
    lines: list[str] = []
    if rules:
        parts = [
            f"第 {r.tier + 1} 档 {r.price:.3f}（卖 {r.sell_fraction:.0%}）"
            f"→ 剩余仓位止损改到 {r.stop_after:.3f}"
            for r in rules
        ]
        lines.append("**可提前挂的固定单**：" + "；".join(parts) + "。这些都是生成日就能算出的固定价。")
    if trailing is not None:
        pct = trailing.distance / last_price if last_price else 0.0
        lines.append(
            f"**跟踪止盈（需每日改单）**：剩余仓位吊灯线 = 持仓期最高价 − "
            f"{trailing.distance:.4f} 元（{trailing.atr_multiple:g}×ATR ≈ {pct:.2%}）。"
            "它取决于未来最高价，无法提前挂出固定价；券商 App 若有「移动止盈/跟踪止损」"
            "条件单可直接用，否则每天复盘手动改单。不要提前固定一个目标价——那会在趋势半路下车。"
        )
    return " ".join(lines)


@dataclass
class PriceLevel:
    """一个价格档位（可直接抄进条件单）。"""

    label: str
    price: float
    #: 相对现价的百分比（正=高于现价）
    pct_from_last: float
    #: 触发后建议的委托方式
    order_type: str = "限价"
    note: str = ""


@dataclass
class OrderPlan:
    """**一条可直接执行的推荐**。"""

    code: str
    name: str
    asset_type: str
    action: Literal["buy", "add", "hold", "reduce", "exit", "watch"]
    #: 现价（决策日收盘）
    last_price: float
    #: 决策日
    as_of: date

    # ---- 入场 ----
    entry_style: EntryStyle = "pullback"
    entry_trigger: float = 0.0
    entry_limit: float = 0.0  #: 建议的委托价（限价单）
    # ---- 止损 ----
    stop_price: float = 0.0
    stop_basis: str = ""  #: 止损依据（ATR 倍数 / 跌停约束）
    #: 持有模式：`trading`（止损即止损单）/ `long_term`（止损是重新审视的提醒位）
    holding_mode: str = "trading"
    # ---- 止盈 ----
    take_profit: list[PriceLevel] = field(default_factory=list)
    #: F01：结构化出场规则（固定阶梯 + 吊灯）。`trailing_stop_note` 由它渲染，
    #: 二者不许分叉；旧计划无此字段时由 track_plans 从 take_profit_json 回退单档。
    exit_rules: list[ExitRule] = field(default_factory=list)
    trailing: TrailingRule | None = None
    trailing_stop_note: str = ""
    # ---- 头寸 ----
    shares: float = 0.0
    amount: float = 0.0
    weight: float = 0.0
    risk_amount: float = 0.0
    risk_pct: float = 0.0

    # ---- 依据 ----
    atr: float | None = None
    atr_pct: float | None = None
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    #: 不能下单时的说明（如"不足 1 手"）
    blocked: str = ""
    #: F02：本条计划的闸门判定留痕（供报告按类统计「今日 N 条因 X 被拒」）
    gates: list[Any] = field(default_factory=list)

    @property
    def tradable(self) -> bool:
        """能否真的计入风险预算 / 候选数（F02）。

        旧定义只看 action + shares，导致 `blocked` 计划仍被 `portfolio_heat()`
        计入风险、被 `scale_to_risk_budget()` 缩放、被候选计数当成有效推荐。
        现在被闸门拒绝的计划一律不可交易。
        """
        return not self.blocked and self.action in ("buy", "add") and self.shares > 0

    @property
    def risk_reward(self) -> float | None:
        """盈亏比（第一止盈目标 vs 止损距离）。低于 1 的交易不值得做。"""
        if not self.take_profit or self.stop_price <= 0 or self.entry_limit <= 0:
            return None
        risk = abs(self.entry_limit - self.stop_price)
        if risk <= 0:
            return None
        reward = abs(self.take_profit[0].price - self.entry_limit)
        return reward / risk

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "asset_type": self.asset_type,
            "action": self.action,
            "as_of": self.as_of.isoformat(),
            "last_price": round(self.last_price, 4),
            "entry_style": self.entry_style,
            "entry_trigger": round(self.entry_trigger, 4),
            "entry_limit": round(self.entry_limit, 4),
            "stop_price": round(self.stop_price, 4),
            "stop_basis": self.stop_basis,
            "take_profit": [
                {"label": p.label, "price": round(p.price, 4), "pct": round(p.pct_from_last, 4),
                 "note": p.note}
                for p in self.take_profit
            ],
            "trailing_stop_note": self.trailing_stop_note,
            "exit_rules": [r.to_dict() for r in self.exit_rules],
            "trailing": self.trailing.to_dict() if self.trailing else None,
            "shares": self.shares,
            "amount": round(self.amount, 2),
            "weight": round(self.weight, 4),
            "risk_amount": round(self.risk_amount, 2),
            "risk_pct": round(self.risk_pct, 4),
            "atr": round(self.atr, 4) if self.atr else None,
            "atr_pct": round(self.atr_pct, 4) if self.atr_pct else None,
            "risk_reward": round(self.risk_reward, 2) if self.risk_reward else None,
            "score": round(self.score, 2),
            "reasons": self.reasons,
            "risks": self.risks,
            "blocked": self.blocked,
            "gates": [g.to_dict() for g in self.gates],
        }

    def render_lines(self) -> list[str]:
        """渲染成"抄进条件单"的若干行文本。"""
        lines = [
            f"{self.code} {self.name}（{self.asset_type}）  现价 {self.last_price:.3f}",
            f"  动作：{self.action}   评分 {self.score:.0f}",
        ]
        if self.action in ("buy", "add"):
            style_text = {
                "pullback": "回调买入（挂低于现价的限价单，等回踩）",
                "breakout": "突破买入（价格上穿触发价后买入）",
                "market": "当前价买入",
            }[self.entry_style]
            lines.append(f"  ① 买入方式：{style_text}")
            lines.append(
                f"     触发价 {self.entry_trigger:.3f}"
                f"（{self.entry_trigger / self.last_price - 1:+.2%}）"
                f"   建议委托价 {self.entry_limit:.3f}"
            )
            lines.append(
                f"  ② 止损价 {self.stop_price:.3f}"
                f"（{self.stop_price / self.entry_limit - 1:+.2%}，{self.stop_basis}）"
            )
            for p in self.take_profit:
                lines.append(
                    f"  ③ 止盈 {p.label} {p.price:.3f}"
                    f"（{p.pct_from_last:+.2%}）  {p.note}"
                )
            if self.exit_rules:
                lines.append("  ④ 出场固定单（生成日即可挂）：")
                for rule in self.exit_rules:
                    lines.append(
                        f"     第 {rule.tier + 1} 档 {rule.price:.3f} 卖 "
                        f"{rule.sell_fraction:.0%}；成交后剩余仓位止损改到 {rule.stop_after:.3f}"
                    )
            if self.trailing_stop_note:
                lines.append(f"  ⑤ {self.trailing_stop_note}")
            lines.append(
                f"  ⑥ 数量 {self.shares:,.0f} 股，约 {self.amount:,.0f} 元"
                f"（占权益 {self.weight:.1%}）；触发止损时亏约 {self.risk_amount:,.0f} 元"
                f"（{self.risk_pct:.2%}）"
            )
            if self.risk_reward:
                lines.append(f"  盈亏比 ≈ {self.risk_reward:.2f} : 1")
        if self.blocked:
            lines.append(f"  ⚠️ 无法下单：{self.blocked}")
        for r in self.reasons:
            lines.append(f"  · {r}")
        for r in self.risks:
            lines.append(f"  ⚠️ {r}")
        return lines


@dataclass
class PortfolioHeat:
    """组合**风险预算**占用情况。

    这是"我能接受 15-17% 回撤"这句话的落地检查：
    把所有持仓的止损风险相加，看**同时被打掉**时总共亏多少。
    超过容忍度就必须减仓或提高选股质量——而不是等亏了才发现。

    M-5：早先只统计**新推荐**的止损风险，现有持仓（以及加仓单之外的
    既有仓位）完全不计入——"同时被打掉亏多少"系统性偏小。
    现在 `items` 是新开仓、`holdings` 是现有持仓，`total_risk` 是两者之和。
    """

    equity: float
    limit: float
    items: list[tuple[str, float, float]] = field(default_factory=list)  # (code, 金额, 占权益)
    #: 现有持仓的止损风险（M-5）：(code, 金额, 占权益, 是否估算)。
    #: F04-3：无止损计划的持仓**不再跳过**，按「市值 × max(近5年最大回撤, 代理值)」
    #: 估算计入，并在这里标记 estimated，报告区分「精确」与「估算」。
    holdings: list[tuple[str, float, float, bool]] = field(default_factory=list)
    #: F04-5：normal 正常 / reduce_only 今日只减不加
    mode: Literal["normal", "reduce_only"] = "normal"

    @property
    def total_risk(self) -> float:
        return sum(a for _, a, _ in self.items) + sum(a for _, a, _, _ in self.holdings)

    @property
    def total_risk_pct(self) -> float:
        return (self.total_risk / self.equity) if self.equity else 0.0

    @property
    def new_risk_pct(self) -> float:
        """新开仓部分的风险占比（用于展示拆分）。"""
        return (sum(a for _, a, _ in self.items) / self.equity) if self.equity else 0.0

    @property
    def holdings_risk_pct(self) -> float:
        """现有持仓部分的风险占比。"""
        return (sum(a for _, a, _, _ in self.holdings) / self.equity) if self.equity else 0.0

    @property
    def estimated_risk_pct(self) -> float:
        """其中「无止损、按代理估算」的风险占比（诚实标注，不混进精确值）。"""
        return (
            sum(a for _, a, _, est in self.holdings if est) / self.equity
            if self.equity
            else 0.0
        )

    @property
    def over_limit(self) -> bool:
        return self.total_risk_pct > self.limit

    @property
    def headroom(self) -> float:
        """还剩多少风险预算（占权益）。负数表示已超。"""
        return self.limit - self.total_risk_pct


def build_order_plan(
    *,
    code: str,
    name: str,
    asset_type: str,
    bars: Any,
    as_of: date,
    equity: float,
    cash: float,
    score: float = 0.0,
    action: Literal["buy", "add", "hold", "reduce", "exit", "watch"] = "buy",
    entry_style: EntryStyle = "pullback",
    risk_per_trade: float = DEFAULT_RISK_PER_TRADE,
    max_weight: float = DEFAULT_MAX_WEIGHT,
    atr_period: int = DEFAULT_ATR_PERIOD,
    stop_multiple: float | None = None,
    reasons: list[str] | None = None,
    risks: list[str] | None = None,
    current_shares: float = 0.0,
    amount_budget: float | None = None,
    holding_mode: str = "trading",
    settings: Any = None,
    holding_ctx: dict[str, Any] | None = None,
) -> OrderPlan:
    """生成一条可执行订单计划。

    Args:
        bars: 含 high/low/close 的行情 DataFrame（**必须按日期升序、且只含决策日及之前**）。
        entry_style: 入场方式。默认 `pullback`——
            **追突破的成交概率低且容易买在当日高点**，而回调限价单
            天然给出了"买不到就算了"的纪律。
        stop_multiple: ATR 倍数。None 表示按资产类型取默认
            （股票 2.0、ETF/基金 1.5 —— 后者波动更低）。
        current_shares: 已持有份额（用于 add/reduce 的增量计算）。
        settings: `AppSettings` 或 `ExecutionSettings`。不传时用内置默认值，
            保证单测直调的行为可复现；**出场参数的唯一真源是配置**。
        holding_ctx: 组合层上下文（浮亏比例、新鲜度、预算冻结原因等），
            交给 `apply_plan_gates` 做硬阻断。

    Returns:
        `OrderPlan`。**数据不足或被闸门拒绝时会给出 `blocked` 说明而不是瞎编价格。**
    """
    cfg = resolve_execution(settings)
    plan = OrderPlan(
        code=code,
        name=name,
        asset_type=asset_type,
        action=action,
        last_price=0.0,
        as_of=as_of,
        entry_style=entry_style,
        score=score,
        reasons=list(reasons or []),
        risks=list(risks or []),
    )

    if bars is None or len(bars) == 0:
        plan.blocked = "行情不足 20 根（实得 0），无法计算 ATR 止损"
        return plan

    close = bars["close"]
    last = float(close.iloc[-1])
    plan.last_price = last
    if last <= 0:
        plan.blocked = "最新价无效"
        return plan

    # L-3：reduce/exit 是**卖出**计划，不生成任何买入侧价格。
    # 早先复用了买入计划的 ATR 止损/止盈字段，只是渲染层按 action 分支
    # 把它们藏了起来——一旦落库或走 JSON API，"减仓建议"就会带着
    # 一个从没打算执行的买入触发价和止损价，任何下游都可能误用。
    if action in ("reduce", "exit"):
        plan.stop_basis = "卖出计划不适用买入止损/止盈"
        plan.risks.append(
            "这是卖出计划：不挂买入触发价、不设买入止损/止盈；"
            "卖出数量按目标权重差额计算，直接按市价或限价卖出即可。"
        )
        return plan

    if len(bars) < 20:
        plan.blocked = f"行情不足 20 根（实得 {len(bars)}），无法计算 ATR 止损"
        return plan

    # ---- ATR ----
    # 场外基金没有日内高低点，传 None 让 true_range 退化为
    # 「收盘对收盘的绝对变动」（唯一可得的口径，见 indicators 说明）
    has_hl = "high" in bars.columns and "low" in bars.columns
    atr_value = atr_latest(
        bars["high"] if has_hl else None,
        bars["low"] if has_hl else None,
        close,
        atr_period,
    )
    plan.atr = atr_value
    plan.atr_pct = atr_percent(last, atr_value)
    if not has_hl:
        plan.risks.append(
            "该标的只有收盘价序列（场外基金无日内高低点），"
            "ATR 用「日间绝对变动」近似，会**略小于**日内真实波幅因此止损略窄；"
            "已按基金口径用 1.5× 而非 2× 补偿"
        )

    long_term = holding_mode == "long_term"
    plan.holding_mode = holding_mode
    # F02/D3：止损倍数从 `ExecutionSettings.stop_atr_multiple` 注入。
    # 显式传 `stop_multiple` 仍优先（兼容既有单测与手工复核）；
    # 上面的模块常量保留为 fallback 文档值，不再承载业务语义。
    multiple = stop_multiple
    if multiple is None:
        multiple = cfg.stop_multiple_for(asset_type, holding_mode)

    if atr_value is None:
        plan.blocked = (
            f"ATR 计算失败（需要 ≥{20} 根有效 K 线）；"
            "没有 ATR 就无法给出有依据的止损位，**不要凭感觉下单**"
        )
        return plan

    # ---- 入场价 ----
    if entry_style == "market":
        trigger = last
    elif entry_style == "breakout":
        # 突破前 20 日高点（含当日），再留 0.3 个 ATR 的缓冲避免假突破
        # 基金没有 intraday high，用收盘价序列的最高值
        high_col = bars["high"] if "high" in bars.columns else close
        recent_high = float(high_col.tail(20).max())
        trigger = max(recent_high, last) + 0.3 * atr_value
    else:  # pullback
        # 回踩：取近 10 日低点与"现价 −1 个 ATR"中较高者
        # （太低会永远不成交，太高就失去"等回调"的意义）
        low_col = bars["low"] if "low" in bars.columns else close
        recent_low = float(low_col.tail(10).min())
        trigger = max(recent_low, last - atr_value)
        # M-7：跳空成交口径。触发价是"限价单"的价格，但若某日**开盘**
        # 就跳空到触发价下方，挂钩单会在开盘成交（价格比限价更便宜）；
        # 反之若跳空向上则当天不会成交。份额按触发价估算属于**保守**
        # 口径（同样的钱买到的份数不会更少），这里如实说明，
        # 与 plan_tracking 对止损跳空按开盘价的口径对称。
        plan.risks.append(
            f"跳空成交口径：若开盘直接跳空到 {trigger:.3f} 下方，实盘会按**开盘价**"
            "成交（比本计划的触发价更便宜）；份数按触发价估算，属保守口径。"
            "跳空向上则当天不成交，继续等回调。"
        )

    plan.entry_trigger = _round_stop(trigger, asset_type=asset_type)
    # 限价单上浮：买入委托价略高于触发价以提高成交概率。
    # 0.2% 是"愿意多付一点确保成交"的常规幅度；太小容易挂不上，
    # 太大就变成了追高。它会被计入风险（止损距离从入场价算起）。
    #
    # 注意这个上浮会把入场价拉近止损/止盈——实测把 1.0000% 的最小
    # 止损距离压到 0.9991%。所以下面的下限判定留了取整容差。
    if entry_style == "market":
        plan.entry_limit = last
    else:
        plan.entry_limit = _round_stop(trigger * (1 + cfg.entry_limit_slippage), asset_type=asset_type)
    entry = plan.entry_limit

    # ---- 止损 ----
    raw_stop = atr_stop_price(entry, atr_value, multiple=multiple)
    plan.stop_basis = f"{multiple:g}×ATR（{atr_value:.4f}）"

    # **止损下限**：低波动标的（债券/货币基金）的 ATR 趋近 0，
    # 1.5×ATR 会算出"离入场 0.1%"这种噪音级止损，任何波动都打掉。
    # 实测 009267 就是这种情况（ATR 0.04%）。
    min_pct = cfg.min_stop_for(asset_type)
    min_distance = entry * min_pct
    if abs(entry - raw_stop) < min_distance:
        floored = entry - min_distance
        plan.stop_basis = (
            f"{multiple:g}×ATR 只有 {abs(entry - raw_stop) / entry:.2%}，"
            f"低于最小止损距离 {min_pct:.1%}（低波动标的的 ATR 趋近 0，"
            "止损会落进日常噪音里被反复打掉）；已放宽到 "
            f"{abs(entry - floored) / entry:.2%}"
        )
        raw_stop = floored

    # **跌停约束**：A 股单日跌幅有限，止损价低于跌停价等于永远触发不了。
    # 锚点必须是**最新收盘价**：次日（T+1）的涨跌停按 T 日收盘价计算。
    # 早先取 close.iloc[-2]（T-1 日），涨跌停价整体错开一天，
    # 除权日或大涨大跌日会把止损截到错的价位上。
    prev_close = last
    low_limit, _ = a_share_price_limits(prev_close, code, name)
    if raw_stop < low_limit:
        plan.stop_basis = (
            f"{multiple:g}×ATR 算出 {raw_stop:.3f}，但低于次日跌停价 {low_limit:.3f}；"
            "已上移到跌停价——否则条件单永远不会触发（A 股有涨跌停）"
        )
        raw_stop = low_limit
        plan.risks.append(
            f"该标的波动率相对价格偏高（ATR {plan.atr_pct:.1%}），"
            "止损被跌停价截断，意味着**单日可能无法全部卖出**；建议降低仓位"
        )
    plan.stop_price = _round_stop(raw_stop, entry, asset_type=asset_type)

    # ---- 止盈阶梯 ----
    # 与止损同理：低波动标的的 2×ATR 也只有零点几个百分点，
    # 那种"止盈"扣掉申赎费后什么都不剩（实测 009267 的 2×ATR = +0.07%）。
    #
    # 下限的**锚点是 `min_distance`**：第一档（2 ATR）的距离至少等于最小止损距离，
    # 这样盈亏比不会低于 1。
    #
    # `TP_FLOOR_BUFFER` 是给"报价取整"留的余量：入场价与止盈价各自向下取整
    # 一次，两次误差叠加后能把 1.0000% 压到 0.9976%（实测）。
    # 多要 1% 的余量，取整后就稳稳落在下限之上——**这不是放水下限，
    # 而是让"报价精度"不成为击穿下限的原因**。
    #
    # **长期持有模式**：不给 ATR 分批止盈，而给一个"远到不需要盯"的参考位。
    # 理由：用户对场外基金是十年以上的长期投资，按 ATR 分批卖出会把
    # 长期复利切成碎片，还会被申赎费反复摩擦。落袋应该靠**再平衡**
    # （涨多了就调回目标权重），不是靠止盈单。
    if long_term:
        far = _round_take_profit(entry * (1 + LONG_TERM_TAKE_PROFIT_PCT), entry, asset_type=asset_type)
        plan.take_profit.append(
            PriceLevel(
                label=f"长期参考 +{LONG_TERM_TAKE_PROFIT_PCT:.0%}",
                price=far,
                pct_from_last=far / last - 1,
                order_type="参考位（不建议挂单）",
                note=(
                    "长期持有不建议按 ATR 分批止盈——那会把长期复利切成碎片，"
                    "还会被申赎费反复摩擦。落袋靠**再平衡**（涨多了调回目标权重）"
                ),
            )
        )
        # 说清止损位**实际是由什么决定的**：ATR 倍数，还是最小距离下限。
        # 硬编码写「6×ATR」会在下限生效时变成假话
        # （低波动债基的 6×ATR 仍小于 1% 下限，实际距离是下限给的）。
        actual_pct = abs(entry - plan.stop_price) / entry if entry else 0.0
        if plan.stop_basis:
            basis_text = f"实际距离 {actual_pct:.2%}（{plan.stop_basis}）"
        else:
            basis_text = (
                f"实际距离 {actual_pct:.2%}（{multiple:g}×ATR = {atr_value:.4f}）"
            )
        plan.trailing_stop_note = (
            f"**长期持有模式**：不设跟踪止盈。止损位 {plan.stop_price:.4f}——"
            f"{basis_text}。它**不是止损单**，而是「该重新审视这只基金」的提醒位："
            "价格真到这里，说明风格或基本面已经变了，要去看持仓逻辑还成不成立，"
            "而不是机械卖出。"
        )
    if not long_term:
        # F01：每档止盈 + 成交后剩余仓位的新止损价，都是**生成日即可确定的固定价**。
        # anchor 仍按 2ATR 时代的分母归一化：首档 3ATR 时下限 = 1.5×最小止损距离，
        # 正好让低波动标的的首档盈亏比达到 1.5 的硬门槛；正常波动标的为 3/1.5 = 2:1。
        for tier, (atr_mult, portion) in enumerate(cfg.take_profit_ladder):
            anchor = min_distance * (atr_mult / 2.0) * TP_FLOOR_BUFFER
            distance = max(atr_mult * atr_value, anchor)
            price = _round_take_profit(entry + distance, entry, asset_type=asset_type)
            plan.take_profit.append(
                PriceLevel(
                    label=f"+{atr_mult:g}ATR",
                    price=price,
                    pct_from_last=price / last - 1,
                    order_type="限价卖出",
                    note=f"卖出约 {portion:.0%} 仓位，锁定利润（距入场 {distance / entry:.2%}）",
                )
            )
            if tier == 0:
                stop_after = entry if cfg.breakeven_after_tier1 else plan.stop_price
            else:
                stop_after = plan.exit_rules[tier - 1].price
            plan.exit_rules.append(
                ExitRule(
                    tier=tier,
                    label=f"第 {tier + 1} 档",
                    price=price,
                    sell_fraction=portion,
                    stop_after=stop_after,
                )
            )
        trailing_distance = max(cfg.trailing_atr_multiple * atr_value, min_distance * 2.0)
        plan.trailing = TrailingRule(
            distance=trailing_distance,
            atr_multiple=cfg.trailing_atr_multiple,
        )
        plan.trailing_stop_note = render_exit_note(
            plan.exit_rules, plan.trailing, last_price=last
        )

    # ---- 头寸 ----
    sizing = position_size(
        equity=equity,
        risk_pct=risk_per_trade,
        entry=entry,
        stop=plan.stop_price,
        lot_size=100 if asset_type in ("stock", "etf") else 1,
        cash=cash,
        max_weight=max_weight,
        amount_budget=amount_budget,
    )
    if not sizing.ok:
        plan.blocked = sizing.note
        return plan

    shares = sizing.shares
    if action in ("add",) and current_shares > 0:
        # M-4：加仓只补到**目标仓位**的差额，不要把完整风险头寸再叠上去。
        # 早先 `min(shares, sizing.shares)` 是恒等的 no-op（shares 本就等于
        # sizing.shares），current_shares 从未参与计算——对已有持仓的 add
        # 建议 = 完整 2% 风险头寸叠加，会突破单一标的上限（max_weight）。
        # `sizing.shares` 已含风险预算与 max_weight 上限，是**总目标仓位**。
        add_shares = sizing.shares - current_shares
        if add_shares <= 0:
            plan.blocked = (
                f"已持有 {current_shares:,.0f} 份，达到或超过目标仓位"
                f"（{sizing.shares:,.0f} 份）——无需加仓"
            )
            return plan
        shares = add_shares
    plan.shares = shares
    plan.amount = shares * entry
    plan.weight = plan.amount / equity if equity else 0.0
    plan.risk_amount = shares * abs(entry - plan.stop_price)
    plan.risk_pct = plan.risk_amount / equity if equity else 0.0

    # M-3（续）：止盈阶梯补上**每档具体份数**——只给"卖出约 33% 仓位"时，
    # 用户真要挂单还得自己算，而"挂多少份"是条件单必填项。
    # 基金按 0.01 份取整；交易所标的按整手向下取整（与 broker 同口径）。
    if plan.shares > 0 and plan.take_profit and not long_term:
        lot = 100 if asset_type in ("stock", "etf") else 1
        for (_, portion), level in zip(cfg.take_profit_ladder, plan.take_profit, strict=False):
            if lot > 1:
                tier_shares = math.floor(plan.shares * portion / lot) * lot
                level.note += f"；本档约 {tier_shares:,.0f} 股"
            else:
                tier_shares = math.floor(plan.shares * portion * 100.0) / 100.0
                level.note += f"；本档约 {tier_shares:,.2f} 份"

    # F02：所有硬闸门在末尾单点执行。旧实现只 append 一条 risks 文案，
    # 计划照样 tradable、照样进风险预算——那不是风控，是免责声明。
    # 被拒计划仍带着完整价格信息返回，报告里显式展示原因（诚实标注）。
    plan.gates = apply_plan_gates(
        plan, settings=cfg, bars=bars, holding_ctx=holding_ctx
    )
    return plan


def portfolio_heat(
    plans: list[OrderPlan],
    *,
    equity: float,
    limit: float = DEFAULT_PORTFOLIO_RISK_LIMIT,
    holdings: list[tuple[str, float, float, bool]] | None = None,
    mode: Literal["normal", "reduce_only"] = "normal",
) -> PortfolioHeat:
    """汇总组合风险预算占用（回答"会不会亏超我能接受的"）。

    F04：现有持仓的风险通过 `holdings` **先于**缩放计入，不再像旧实现那样
    先缩放新计划、后加持仓——那样等于把持仓风险当作不占预算。
    """
    heat = PortfolioHeat(equity=equity, limit=limit, mode=mode)
    for p in plans:
        if p.tradable and p.risk_amount > 0:
            heat.items.append((p.code, p.risk_amount, p.risk_pct))
    heat.items.sort(key=lambda x: x[1], reverse=True)
    if holdings:
        heat.holdings = list(holdings)
        heat.holdings.sort(key=lambda x: x[1], reverse=True)
    return heat


def scale_to_risk_budget(
    plans: list[OrderPlan],
    *,
    equity: float,
    limit: float = DEFAULT_PORTFOLIO_RISK_LIMIT,
    existing_risk: float = 0.0,
) -> tuple[list[OrderPlan], str]:
    """若组合风险超预算，**按比例缩减新开仓头寸**直到合规。

    F04-1：`existing_risk` 是**现有持仓已占用的风险金额**。
    可用预算 = `limit × equity − existing_risk`；
    <= 0 时**所有 buy/add 直接 blocked**（不再只是写一句「建议缩减」）。

    为什么整体缩放而不是砍掉某几只：
        超预算通常是因为持仓数量多或波动率普涨，此时"砍掉排名最后的"
        会引入额外的择时判断。整体缩放保持相对权重不变，只降杠杆。

    Returns:
        (缩放后的计划列表, 说明文本)
    """
    from app.analysis.gates import enforce_reduce_only  # 局部导入，避免模块级循环依赖

    available = limit * equity - max(0.0, existing_risk)
    if available <= 0:
        reason = "现有持仓已占满风险预算，今日只减不加"
        frozen = enforce_reduce_only(plans, reason)
        return plans, (
            f"⚠️ **组合风险预算耗尽**：现有持仓占用 {existing_risk:,.0f} 元，"
            f"已达上限 {limit * equity:,.0f} 元。{frozen} 条新开仓全部冻结——"
            "今日只减不加。"
        )

    heat = portfolio_heat(plans, equity=equity, limit=limit)
    new_risk = sum(a for _, a, _ in heat.items)
    if new_risk <= 0 or new_risk <= available:
        return plans, ""

    scale = available / new_risk
    scaled: list[OrderPlan] = []
    for p in plans:
        if p.tradable:
            # 按手取整（缩到 0 手就意味着这条建议被放弃）
            new_shares = float(int(p.shares * scale // 100) * 100) if p.asset_type in (
                "stock",
                "etf",
            ) else round(p.shares * scale, 2)
            if new_shares <= 0:
                p.blocked = (
                    f"组合风险预算不足：按 {scale:.0%} 缩放后不足 1 手。"
                    "减少标的数量或降低单笔风险预算"
                )
                p.shares = 0.0
            else:
                p.shares = new_shares
                p.amount = new_shares * p.entry_limit
                p.weight = p.amount / equity if equity else 0.0
                p.risk_amount = new_shares * abs(p.entry_limit - p.stop_price)
                p.risk_pct = p.risk_amount / equity if equity else 0.0
                p.risks.append(
                    f"因组合风险超预算（新开仓 + 现有持仓合计 "
                    f"{(new_risk + max(0.0, existing_risk)) / equity:.1%} > {limit:.0%}），"
                    f"头寸已按 {scale:.0%} 缩减"
                )
        scaled.append(p)
    note = (
        f"⚠️ **组合风险超预算**：全部持仓同时被止损会亏 "
        f"{(new_risk + max(0.0, existing_risk)) / equity:.1%}（上限 {limit:.0%}）。"
        f"已按 {scale:.0%} 等比缩减所有头寸。"
        "这直接关系到你「可接受 15-17% 回撤」的约束——"
        "不缩放的话，一次普跌就可能击穿它。"
    )
    return scaled, note
