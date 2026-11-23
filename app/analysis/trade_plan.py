"""可执行交易计划：持仓调仓建议 + 每日股票推荐 + 每周基金推荐。

用户的需求
----------
「报告里要有对我现有持仓的调仓建议，同时你每周都需更新基金推荐，
每天都需要更新股票推荐……写明什么价格买入，什么价格卖出，
也就是说给我足够设置条件单的信息」

这个模块把前面几层拼成一份**可以直接执行**的计划：

    市场温度（仓位预算）
        └─ 现有持仓 → 调仓建议（买/加/减/清，带价格）
        └─ 股票候选 → 每日推荐（带条件单参数）
        └─ 基金候选 → 每周推荐（带条件单参数）
        └─ 组合风险预算检查（会不会亏超 15-17%）

专业规范（每一条都有出处，见 docs/TRADING_STANDARDS.md）
--------------------------------------------------------
1. **总仓位由市场温度决定**，不靠主观判断（本项目既有的三层漏斗）。
2. **单笔风险 2%**，由"可接受回撤 ÷ 持仓数"反推（海龟 2% 规则）。
3. **止损用 ATR**，并检查跌停约束与噪音下限。
4. **组合风险预算**：所有持仓同时被止损的合计亏损不得超过容忍度。
5. **盈亏比 < 1 的交易会明确警示**（低于 1 长期做不划算；是否执行由你决定）。
6. **样本外与参数敏感性**必须随推荐一起披露 —— 推荐不是预言。

频率
----
* 股票：**每日**（A 股短线信号衰减快，隔日就可能失效）
* 基金：**每周**（场外基金申赎按 T+1~T+2 确认，日内频率无意义，
  且频繁申赎会被赎回费吃掉——本项目已按持有期建模赎回费）

**本模块不预测价格。** 所有价格都是风险管理的产物：
止损回答"我错在哪"，止盈回答"怎么把利润落袋"。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal

from loguru import logger
from sqlalchemy import text

from app.analysis.gates import (
    enforce_reduce_only,
    reject_plan,
    resolve_execution,
    summarize_rejections,
    trend_state,
)
from app.analysis.order_plan import (
    DEFAULT_PORTFOLIO_RISK_LIMIT,
    DEFAULT_RISK_PER_TRADE,
    EntryStyle,
    OrderPlan,
    PortfolioHeat,
    build_order_plan,
    portfolio_heat,
    scale_to_risk_budget,
)
from app.config import AppSettings, normalize_code
from app.db import get_engine, read_df, transaction, upsert
from app.models import trade_plan

#: 股票推荐的有效期（自然日）。**过期就作废**——
#: 技术信号的时效性很强，三天前的"买入价"今天可能已经毫无意义。
STOCK_PLAN_TTL_DAYS = 3

#: 基金推荐的有效期（自然日）。基金按周更新，给 10 天窗口。
FUND_PLAN_TTL_DAYS = 10

#: 场外基金的持有模式。
#:
#: 用户原话：「场外基金我准备长期投资，例如红利低波这种能接受十年以上持续投资」。
#: 所以基金按 `long_term` 给价格——不设紧止损、不按 ATR 分批止盈。
#: 这是一个**可以按标的调整**的判断：如果你把某只基金当成三年内的
#: 波段工具，应该给它 `trading` 模式。
FUND_HOLDING_MODE = "long_term"

#: 一次给出多少条推荐。太多会让用户无所适从，也摊薄了单笔风险预算。
DEFAULT_STOCK_PICKS = 5
DEFAULT_FUND_PICKS = 3


def _load_themes(settings: AppSettings, codes: list[str]) -> dict[str, str]:
    """读取标的主题标签（F07-4）。取不到返回空字典，不猜测主题。"""
    if not codes:
        return {}
    try:
        frame = read_df(
            text("SELECT code, theme FROM instruments WHERE code = ANY(:codes)"),
            {"codes": codes},
            engine=get_engine(settings),
        )
        if frame.empty:
            return {}
        return {
            str(row["code"]): str(row["theme"])
            for row in frame.to_dict("records")
            if row.get("theme")
        }
    except Exception as exc:  # noqa: BLE001 - 主题缺失不该让计划失败
        logger.debug(f"读取主题标签失败（按未标注处理）：{exc}")
        return {}


def _unrealized_pnl_pct(view: Any) -> float | None:
    """现有持仓的浮动盈亏比例（F02 的 no_averaging_down 闸门用）。

    成本价缺失时返回 None —— 不猜 0（那就等于把"未知"当成"没亏"放行）。
    """
    cost = float(getattr(view, "cost_price", 0) or 0)
    price = float(getattr(view, "price", 0) or 0)
    return (price / cost - 1.0) if cost > 0 and price > 0 else None


def _holdings_risk_items(
    holdings: list[HoldingAction],
    *,
    equity: float,
    proxy: float = 0.15,
    drawdowns: dict[str, float] | None = None,
) -> tuple[list[tuple[str, float, float, bool]], int]:
    """把**全部**现有持仓的风险计入组合预算（F04-3），返回 (条目, 估算条数)。

    旧实现 `_add_holdings_risk` 对「没有止损计划的持仓」直接 `continue`，
    于是「同时被打掉亏多少」被系统性低估——**没有止损恰恰是风险更大的持仓**，
    却被当成不存在。现在按
    `市值 × max(近 5 年最大回撤, execution.missing_stop_risk_proxy)` 估算，
    并在元组里标记 `estimated=True`，报告区分「精确」与「估算」。

    `drawdowns` 可由调用方注入真实近 5 年回撤；取不到时只用代理值，
    并在 note 里写明「回撤不可得，按代理值估算」，不冒充精确值。
    """
    items: list[tuple[str, float, float, bool]] = []
    estimated = 0
    for holding in holdings:
        price = float(holding.current_price or 0.0)
        shares = float(holding.current_shares or 0.0)
        if price <= 0 or shares <= 0:
            continue
        plan = holding.plan
        if plan is not None and plan.stop_price and plan.stop_price > 0:
            risk = max(0.0, (price - plan.stop_price) * shares)
            is_estimated = False
        else:
            drawdown = max(proxy, float((drawdowns or {}).get(holding.code) or 0.0))
            risk = price * shares * drawdown
            is_estimated = True
            estimated += 1
        if risk <= 0:
            continue
        items.append((holding.code, risk, (risk / equity) if equity else 0.0, is_estimated))
    items.sort(key=lambda item: item[1], reverse=True)
    return items, estimated


def _add_holdings_risk(
    heat: PortfolioHeat,
    holdings: list[HoldingAction],
    *,
    equity: float,
    proxy: float = 0.15,
) -> int:
    """兼容入口：把 `_holdings_risk_items` 的结果写进 `heat.holdings`。

    返回「按代理估算」的持仓条数（旧语义的 `missing`：没有止损计划的持仓数）。
    """
    items, estimated = _holdings_risk_items(holdings, equity=equity, proxy=proxy)
    heat.holdings = items
    return estimated


@dataclass
class HoldingAction:
    """对**现有持仓**的一条调仓建议。"""

    code: str
    name: str
    asset_type: str
    action: Literal["add", "hold", "reduce", "exit", "watch"]
    reason: str
    current_shares: float = 0.0
    current_price: float | None = None
    current_weight: float = 0.0
    target_weight: float = 0.0
    #: 具体操作（带价格）
    plan: OrderPlan | None = None

    @property
    def needs_trade(self) -> bool:
        return self.action in ("add", "reduce", "exit")


@dataclass
class TradePlanReport:
    """一份完整的可执行计划。"""

    as_of: date
    market_score: float = 0.0
    market_advice: str = ""
    equity_target: float = 0.0
    fixed_income_target: float = 0.0

    #: 对现有持仓的调仓建议
    holdings: list[HoldingAction] = field(default_factory=list)
    #: 每日股票推荐
    stocks: list[OrderPlan] = field(default_factory=list)
    #: 每周基金推荐
    funds: list[OrderPlan] = field(default_factory=list)

    #: 组合风险预算
    heat: PortfolioHeat | None = None
    #: F09：数据新鲜度快照（生产路径必填，直调时为 None 并写说明）
    freshness: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)

    def all_plans(self) -> list[OrderPlan]:
        out = [p for p in self.stocks if p.tradable]
        out += [p for p in self.funds if p.tradable]
        return out

    def render_text(self) -> str:
        """渲染成人可读的报告（也可直接贴进聊天/笔记）。"""
        lines: list[str] = []
        lines.append(f"{'=' * 72}")
        lines.append(f"可执行交易计划   {self.as_of}")
        lines.append(f"{'=' * 72}")
        lines.append(
            f"市场温度 {self.market_score:.1f}（{self.market_advice}）→ "
            f"目标：权益 {self.equity_target:.0%} / 固收 {self.fixed_income_target:.0%}"
        )
        # F09：新鲜度横幅置于顶部——所有价格与建议都建立在这批数据上
        fresh = self.freshness or {}
        level = str(fresh.get("level") or "unknown")
        latest = fresh.get("latest_trade_date") or "未知"
        lag = fresh.get("lag_trading_days")
        if level == "ok":
            lines.append(f"数据截至 {latest}（lag 0）")
        elif level == "warn":
            lines.append(f"⚠️ 数据截至 {latest}，落后 {lag} 个交易日")
        elif level == "stale":
            lines.append(
                f"🚨 数据截至 {latest}，落后 {lag} 个交易日——"
                "**所有信号与交易计划都建立在这批旧数据上**，今日冻结新开仓"
            )
        else:
            lines.append("🚨 数据新鲜度未知（fail-closed）：今日冻结新开仓")
        lines.append("")

        if self.holdings:
            lines.append("【一】现有持仓调仓建议")
            lines.append("-" * 72)
            for h in self.holdings:
                head = f"  {h.code} {h.name}（{h.asset_type}）  {h.action.upper()}"
                if h.current_price:
                    head += f"   现价 {h.current_price:.3f}"
                lines.append(head)
                lines.append(
                    f"      当前仓位 {h.current_weight:.2%} → 目标 {h.target_weight:.2%}"
                    f"   持有 {h.current_shares:,.2f}"
                )
                lines.append(f"      理由：{h.reason}")
                if h.plan is not None and h.needs_trade:
                    for sub in h.plan.render_lines()[1:]:
                        lines.append("    " + sub)
                elif h.plan is not None and h.plan.blocked:
                    lines.append(f"      ⚠️ {h.plan.blocked}")
            lines.append("")

        for title, plans, note in (
            ("【二】每日股票推荐", self.stocks, "每日更新"),
            ("【三】每周基金推荐", self.funds, "每周更新"),
        ):
            lines.append(f"{title}（{note}）")
            lines.append("-" * 72)
            if not plans:
                lines.append("  本次没有符合条件的标的。**空仓也是决策**——")
                lines.append("  宁可不做，也不要在没有优势时下注。")
            for p in plans:
                for sub in p.render_lines():
                    lines.append("  " + sub)
                lines.append("")
            lines.append("")

        if self.heat is not None:
            lines.append("【四】组合风险预算")
            lines.append("-" * 72)
            lines.append(
                f"  若新开仓与现有持仓**同时**触发止损，合计亏损 "
                f"{self.heat.total_risk:,.0f} 元 = 权益的 {self.heat.total_risk_pct:.2%}"
                f"（新开仓 {self.heat.new_risk_pct:.2%} + 持仓 {self.heat.holdings_risk_pct:.2%}）"
            )
            lines.append(
                f"  你的容忍上限 {self.heat.limit:.0%}；"
                + (
                    "**已超限，新开仓已冻结（今日只减不加）**"
                    if self.heat.over_limit
                    else f"剩余预算 {self.heat.headroom:.2%}"
                )
            )
            if self.heat.mode == "reduce_only":
                lines.append("  ⚠️ 组合处于「只减不加」模式：所有 buy/add 已置 shares=0。")
            if self.heat.estimated_risk_pct > 0:
                lines.append(
                    f"  其中 {self.heat.estimated_risk_pct:.2%} 为**估算**"
                    "（无止损持仓按市值 × max(近5年回撤, 代理值) 计入），不是精确止损风险。"
                )
            for code, amount, pct in self.heat.items[:8]:
                lines.append(f"    {code:10s} {amount:>10,.0f} 元  {pct:>7.2%}")
            for code, amount, pct, estimated in self.heat.holdings[:8]:
                tag = "← 现有持仓（估算）" if estimated else "← 现有持仓（精确）"
                lines.append(f"    {code:10s} {amount:>10,.0f} 元  {pct:>7.2%}  {tag}")
            lines.append("")

        for note in self.notes:
            lines.append(f"· {note}")
        if self.risks:
            lines.append("")
            lines.append("风险与失效条件：")
            for r in self.risks:
                lines.append(f"  ⚠️ {r}")
        lines.append("")
        lines.append("本计划由本地程序生成，仅供研究参考，不构成投资建议。")
        lines.append("程序不会下单：请自行在券商/基金平台设置条件单。")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 候选来源
# ---------------------------------------------------------------------------


def _recent_bars(settings: AppSettings, code: str, *, days: int = 260) -> Any:
    """取最近 N 个交易日的行情（用于 ATR）。取不到返回 None。"""
    from app.analysis.prices import load_price_frame

    try:
        frame = load_price_frame(settings, code)
    except Exception as exc:  # noqa: BLE001 - 单只标的失败不该中断整份计划
        logger.debug(f"[交易计划] 取 {code} 行情失败：{exc}")
        return None
    if frame is None or frame.empty:
        return None
    return frame.tail(days)


def _refresh_candidates(
    settings: AppSettings,
    candidates: list[dict[str, Any]],
    *,
    asset_type: str,
    as_of: date,
) -> tuple[set[str], list[str]]:
    """候选精算同步（P0-E）：对入围候选逐只增量同步，返回「行情够新」的代码集合。

    股票线早先只有粗筛（`with_nav=False` 纯 universe 快照），之后直接拿
    `daily_bars` 里的旧价算 ATR / 止损 / 触发价。全市场快照落后 20 个交易日时，
    算出来的止损价是 20 天前的价格——比「没有计划」更危险。

    基金线本来就有「粗筛 + 精算」两层（`TRADING_STANDARDS.md §8.4`），
    这里把同一套补到股票线：候选 ≤15 只，逐只增量约 20 秒，塞得进流水线。

    新鲜度要求按资产类型分：
    * stock/etf/index：最新日线必须到 `expected_trade_date`；
    * fund：净值披露比股票晚一天是常态（见 `freshness.py` 模块文档），
      要求到**上一个交易日**，用同一份日历推，不另立口径。

    拿不到最新行情的候选**剔除并记 risk**，绝不降级用旧价。
    """
    if not candidates:
        return set(), []
    from app.data.calendar import get_calendar
    from app.data.freshness import expected_trade_date
    from app.data.sync import sync_watchlist

    codes = [normalize_code(str(c["code"])) for c in candidates]
    codes = [c for c in codes if c]
    notes: list[str] = []
    try:
        sync_watchlist(
            settings, as_of=as_of, only=asset_type, codes=codes, reset_backoff=True
        )
    except Exception as exc:  # noqa: BLE001 - 同步失败不能静默放行旧价
        notes.append(
            f"⚠️ 候选精算同步失败（{type(exc).__name__}: {exc}）："
            f"本次剔除全部 {len(codes)} 只{asset_type}候选，不用旧价算止损。"
        )
        return set(), notes

    try:
        calendar = get_calendar()
        expected = expected_trade_date(settings, calendar=calendar)
    except Exception as exc:  # noqa: BLE001
        notes.append(f"⚠️ 无法判定候选行情新鲜度（{exc}）：本次剔除全部候选。")
        return set(), notes
    if expected is None:
        notes.append("⚠️ 交易日历覆盖不到今天，无法判定候选新鲜度：本次剔除全部候选。")
        return set(), notes
    required = calendar.prev_trading_day(expected) if asset_type == "fund" else expected
    if required is None:
        required = expected

    fresh: set[str] = set()
    stale: list[str] = []
    for code in codes:
        bars = _recent_bars(settings, code, days=2)
        last = None
        if bars is not None and not bars.empty and "trade_date" in bars.columns:
            # load_price_frame 返回 RangeIndex，日期在 trade_date 列（不是索引）
            value = bars["trade_date"].iloc[-1]
            last = value.date() if hasattr(value, "date") else value
        if isinstance(last, date) and last >= required:
            fresh.add(code)
        else:
            stale.append(f"{code}（截至 {last or '无数据'}）")
    if stale:
        notes.append(
            f"候选精算：{len(stale)} 只{asset_type}候选行情未到 {required}，已剔除"
            f"（{'、'.join(stale[:8])}）——不用旧价算触发价/止损。"
        )
    return fresh, notes


def _screen_stock_candidates(settings: AppSettings, *, limit: int) -> list[dict[str, Any]]:
    """股票候选：复用项目既有的多因子筛选（`app.analysis.screener`）。

    这里**不重新发明一套打分**，而是复用已经过审计与测试的那套，
    保证"选出来的理由"和模拟仓、`/pick` 页面完全一致——
    同一份数据在两处给出不同结论，是最容易让人失去信任的事。

    只取 `权益主动` 类别里的**个股**：指数与指数基金属于基金侧，
    而且它们的 ATR 口径不同（没有日内高低点）。
    """
    from app.analysis.screener import InstrumentScreener, ScreenSettings

    try:
        # 股票推荐每日更新，要快；个股没有场外净值，因此不做 NAV 精算
        screener = InstrumentScreener(
            settings, ScreenSettings(final_per_category=max(5, limit * 2))
        )
        report = screener.run(
            categories=["权益主动"], asset_types=["stock"], with_nav=False
        )
    except Exception as exc:  # noqa: BLE001 - 筛选失败不该让整份计划崩掉
        logger.warning(f"[交易计划] 股票筛选失败：{exc}")
        return []

    out: list[dict[str, Any]] = []
    for _category, candidates in (report.candidates or {}).items():
        for item in candidates:
            if getattr(item, "asset_type", "") != "stock":
                continue
            code = normalize_code(item.code)
            if not code:
                continue
            out.append(
                {
                    "code": code,
                    "name": item.name,
                    "score": float(item.score or 0.0),
                    "reasons": list(item.reasons or []),
                    "risks": list(item.risks or []),
                }
            )
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:limit]


def _full_fund_pool_codes(
    settings: AppSettings, *, prefilter_limit: int
) -> tuple[list[str], dict[str, int]]:
    """从 `universe` 全量基金池取候选代码，按近 1 年收益预筛。

    关键：这里**不是** `settings.watchlist.funds` 那种固定子集。预筛在全量池上
    按 `ret_1y` 排序后截断，缺收益数据的基金会计入 `missing_ret`，不会被悄悄
    当成「池子里没有」。
    """
    engine = get_engine(settings)
    from app.data.tradable import tradable_sql

    tradable = tradable_sql(engine)
    totals = read_df(
        text(
            "SELECT count(*) AS pool_total, count(ret_1y) AS with_ret_1y"
            " FROM universe WHERE asset_type = 'fund'" + tradable
        ),
        engine=engine,
    )
    pool_total = int(totals["pool_total"].iloc[0] or 0) if not totals.empty else 0
    with_ret = int(totals["with_ret_1y"].iloc[0] or 0) if not totals.empty else 0
    if with_ret <= 0:
        return [], {
            "pool_total": pool_total,
            "with_ret_1y": with_ret,
            "missing_ret_1y": pool_total,
            "prefiltered": 0,
        }
    frame = read_df(
        text(
            "SELECT code FROM universe"
            " WHERE asset_type = 'fund' AND ret_1y IS NOT NULL" + tradable +
            " ORDER BY ret_1y DESC, code"
            " LIMIT :limit"
        ),
        {"limit": int(prefilter_limit)},
        engine=engine,
    )
    codes = [normalize_code(str(code)) for code in frame["code"].tolist()] if not frame.empty else []
    return codes, {
        "pool_total": pool_total,
        "with_ret_1y": with_ret,
        "missing_ret_1y": max(0, pool_total - with_ret),
        "prefiltered": len(codes),
    }


def _screen_fund_candidates(
    settings: AppSettings, *, limit: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """基金候选：复用 `app.analysis.fund.screen_funds`，**并通过绝对质量门槛**。

    **按周更新**：场外基金 T+1~T+2 确认份额，日内频率没有意义；
    而且频繁申赎会被赎回费吃掉——本项目已按持有期对赎回费建模。

    为什么必须过质量门槛
    --------------------
    4433 只回答"在同类里排得靠前吗"，**不回答"这只基金本身好不好"**。
    一只在熊市里"跌得比别人少"的基金照样能过 4433，但绝对回撤可能仍是
    灾难性的。实测踩到过：

        161725 招商中证白酒  最大回撤 67.96%、夏普 0.16
        110022 易方达消费    最大回撤 57.33%、夏普 0.11

    两者都被推荐了——因为筛选器当时**根本没有绝对质量门槛**（现已补上，
    见 `app.analysis.fund._apply_quality_gate`）。用户的原话是
    「质量不好的推荐基金要过滤掉」——这是**筛选器的缺陷，不是推荐的偶然**。
    """
    # 2026-11-23 ETF-only：场外基金撤出主链路，交易计划不再推荐场外基金。
    # ETF 的推荐由股票/ETF 筛选路径（同一套 qfq 价格序列）负责，不在这里复制一份。
    return [], ["场外基金已停用（ETF-only）：本次计划不含场外基金"]

    from app.analysis.fund import screen_funds

    notes: list[str] = []
    prefilter_limit = max(limit * 40, 400)
    try:
        codes, meta = _full_fund_pool_codes(settings, prefilter_limit=prefilter_limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[交易计划] 读取全量基金池失败：{exc}")
        return [], [f"全量基金池读取失败（{type(exc).__name__}: {exc}），本次不推荐基金；未使用自选池兜底"]
    if not codes:
        return [], [
            "全量基金池为空或没有近 1 年收益数据，本次不推荐基金；未使用自选池兜底"
        ]
    notes.append(
        f"基金候选来自全量基金池 {meta['pool_total']:,} 只，"
        f"按近1年收益预筛 {meta['prefiltered']:,} 只后做质量门槛"
        + (
            f"（{meta['missing_ret_1y']:,} 只缺近1年收益，未参与预筛）"
            if meta["missing_ret_1y"]
            else ""
        )
    )
    try:
        rows = screen_funds(settings, codes=codes, persist=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[交易计划] 基金筛选失败：{exc}")
        return [], notes + [f"基金筛选失败（{type(exc).__name__}: {exc}），本次不推荐基金"]

    out: list[dict[str, Any]] = []
    for row in rows or []:
        code = normalize_code(getattr(row, "code", ""))
        if not code:
            continue
        # **只推荐通过绝对质量门槛的**。
        # 被拒的写进日志（而不是静默丢弃），便于用户知道"为什么今天没有基金推荐"。
        if not getattr(row, "passed_quality", False):
            logger.info(
                f"[交易计划] 基金 {code} {getattr(row, 'name', '')} 未过质量门槛："
                f"{'；'.join(getattr(row, 'reject_reasons', []) or ['未知'])}"
            )
            continue
        if getattr(row, "sharpe", None) is None:
            continue

        reasons = [
            f"质量分 {row.score:.1f}/100",
            f"夏普 {row.sharpe:.2f}",
            f"最大回撤 {getattr(row, 'max_drawdown', 0) or 0:.2%}",
            f"年化波动 {getattr(row, 'volatility', 0) or 0:.2%}",
        ]
        annual = getattr(row, "annual_return", None)
        if annual is not None:
            reasons.append(f"年化收益 {annual:.2%}（含分红口径）")
        # 长期一致性（用户明确说要长期持有）
        windows = [
            ("近2年", getattr(row, "return_2y", None)),
            ("近3年", getattr(row, "return_3y", None)),
            ("近5年", getattr(row, "return_5y", None)),
        ]
        shown = [f"{label} {value:+.1%}" for label, value in windows if value is not None]
        if shown:
            reasons.append("长期一致性：" + "、".join(shown))
        if getattr(row, "pass_4433", False):
            reasons.append("通过 4433 法则（同类排名前 1/3~2/5）")

        out.append(
            {
                "code": code,
                "name": getattr(row, "name", ""),
                # **直接读字段，不用 getattr 默认值**。
                # 字段不存在时应当报错，而不是静默给 0——
                # 早先就是 `getattr(row, "score", 0.0)` 让所有基金评分显示成 0。
                "score": float(row.score),
                "reasons": reasons,
                "risks": [],
            }
        )
    # 按质量分排序 —— 分高的先推荐
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:limit], notes


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _planned_positions(budget: Any) -> int:
    """取计划持仓数（仅用于文案；配置缺失时退回 8）。"""
    return int(getattr(budget, "planned_positions", 8) or 8)


def build_trade_plan(
    settings: AppSettings,
    *,
    as_of: date | None = None,
    stock_picks: int = DEFAULT_STOCK_PICKS,
    fund_picks: int = DEFAULT_FUND_PICKS,
    risk_per_trade: float | None = None,
    risk_limit: float | None = None,
    include_holdings: bool = True,
    freshness: Any = None,
    execution_freshness: Any = None,
    overdue_pending: int = 0,
) -> TradePlanReport:
    """生成完整的可执行交易计划。

    Args:
        risk_per_trade: 单笔风险占权益比例。**None = 从配置推导**：
            `risk_budget.max_drawdown_tolerance ÷ planned_positions`。
            默认配置是 16% ÷ 8 = 2%，与海龟法则的 2% 规则一致，
            但那个 2% 是**从用户「可接受 15-17% 回撤」反推出来的**，
            不是抄来的常数。用户改容忍度时这里会自动跟着变。
        risk_limit: 组合风险上限。None = 用同一个容忍度。
        freshness: `DataFreshness` 快照或其 dict，描述**排名层**（全市场 universe
            快照 + 各评分输入源）。P0-E 起它是**软闸**：落后只显式披露，不冻结。
            未传 `execution_freshness` 时退回旧口径（本参数即硬闸），
            以免既有调用方静默失去闸门。
        execution_freshness: `check_execution_freshness(settings)` 快照或其 dict，
            描述**执行层**（持仓 / 在途条件单 / 模拟仓持仓）。这是**硬闸**：
            触发价、止损、止盈、ATR、数量全部由这批标的的最新行情算出，
            stale / unknown 一律冻结新开仓（fail-closed）。
        overdue_pending: 逾期未标记的待执行计划条数（F10，注入日报顶部）。
    """
    from app.analysis.portfolio import build_portfolio_advice, position_views

    # 风险预算优先取配置（用户改容忍度就该生效），显式传参可覆盖
    budget = getattr(settings, "risk_budget", None)
    if risk_per_trade is None:
        risk_per_trade = (
            budget.risk_per_trade if budget is not None else DEFAULT_RISK_PER_TRADE
        )
    if risk_limit is None:
        risk_limit = (
            budget.portfolio_risk_limit if budget is not None else DEFAULT_PORTFOLIO_RISK_LIMIT
        )

    day = as_of or date.today()
    report = TradePlanReport(as_of=day)
    exec_cfg = resolve_execution(settings)

    # ---- F09 / P0-E：数据新鲜度**分层**闸门 ----
    # 执行层（持仓/在途条件单/模拟仓）= 硬闸；排名层（全市场快照）= 软闸。
    # 不分层的话，全市场快照落后就把整条价值链冻死：计划整月不生成 ->
    # 模拟仓拿不到新推荐 -> 用户无法验证策略（实测 2026-10-16 起冻结）。
    def _level_of(snapshot: Any) -> tuple[str, str]:
        if isinstance(snapshot, dict):
            return str(snapshot.get("level") or "unknown"), str(snapshot.get("message") or "")
        return str(getattr(snapshot, "level", None) or "unknown"), str(getattr(snapshot, "message", "") or "")

    freshness_level = "ok"
    freshness_msg = ""
    ranking_level = "ok"
    ranking_msg = ""
    if execution_freshness is not None:
        freshness_level, freshness_msg = _level_of(execution_freshness)
        report.freshness = (
            execution_freshness.to_dict()
            if hasattr(execution_freshness, "to_dict")
            else dict(execution_freshness)
        )
        if freshness_level in ("stale", "unknown"):
            report.risks.append(
                f"执行层行情不可用（{freshness_msg or freshness_level}）：今日冻结全部新开仓。"
            )
        elif freshness_level != "ok":
            report.risks.append(
                f"执行层行情未达到要求日（{freshness_msg or freshness_level}）："
                "今日冻结全部新开仓，请先同步执行层（持仓/在途/候选）后重试。"
            )
        if freshness is not None:
            ranking_level, ranking_msg = _level_of(freshness)
            if ranking_level in ("stale", "warn", "unknown"):
                report.risks.append(
                    f"排名层数据落后（{ranking_msg or ranking_level}）："
                    "多因子打分与区间收益排名基于旧快照，**不冻结**，"
                    "但入选顺序可能与最新全市场数据不同。"
                )
    elif freshness is None:
        report.notes.append(
            "⚠️ 本次调用未提供数据新鲜度快照，**未执行 stale 硬闸门**；"
            "定时调度与 CLI 路径必须传入 check_execution_freshness(settings)。"
        )
    else:
        freshness_level, freshness_msg = _level_of(freshness)
        ranking_level, ranking_msg = freshness_level, freshness_msg
        report.freshness = (
            freshness.to_dict() if hasattr(freshness, "to_dict") else dict(freshness)
        )
        if freshness_level in ("stale", "unknown"):
            report.risks.append(
                f"行情数据不可用（{freshness_msg or freshness_level}）："
                "今日冻结全部新开仓。"
            )
        elif freshness_level != "ok":
            report.risks.append(
                f"行情数据未达到要求日（{freshness_msg or freshness_level}）："
                "今日冻结全部新开仓，请先同步执行层后重试。"
            )
    holding_ctx: dict[str, Any] = {
        "freshness_level": freshness_level,
        "ranking_freshness_level": ranking_level,
    }
    # P1-P：把执行层各源的要求日带进闸门，让每条计划只描述**自己**的落后情况。
    # 口径唯一来源是 check_execution_freshness 的 sources[*].expected（场内 T / 场外 T-1），
    # 不在这里另算一份，否则又会重演「两处口径不一致」。
    exec_sources = (report.freshness or {}).get("sources") or {}
    holding_ctx["freshness_required"] = {
        "bars": (exec_sources.get("执行层行情") or {}).get("expected"),
        "nav": (exec_sources.get("执行层净值") or {}).get("expected"),
    }

    # ---- F10：逾期未标记的待执行计划提醒 ----
    if overdue_pending:
        report.notes.append(
            f"⏰ 待办提醒：有 {overdue_pending} 条待执行计划已过期或尚未标记，"
            "请先核对是否已执行（未执行的将按 TTL 作废）。"
        )

    # ---- 1) 市场温度 → 仓位预算 ----
    advice = None
    try:
        advice = build_portfolio_advice(settings, trade_date=day)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[交易计划] 组合建议生成失败：{exc}")
        report.risks.append(f"市场评分/组合建议不可用：{exc}")

    views, total_value = ([], 0.0)
    try:
        views, total_value = position_views(settings)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[交易计划] 持仓读取失败：{exc}")

    if advice is not None:
        report.market_score = float(advice.total_score)
        report.market_advice = str(advice.advice)
        report.equity_target = float(advice.target_stock_weight)
        report.fixed_income_target = float(advice.target_fund_weight)

    equity = total_value if total_value > 0 else settings.simulation.accounts[0].initial_cash
    # 可用于**新开仓**的金额 = 权益目标 × 总市值 − 现有权益类市值。
    #
    # 为什么要算这个：单笔头寸同时受"单笔风险 2%""单一标的 20%""可用现金"
    # 三重约束，但这三重都**管不住合计**。实测三只股票各按 20% 上限买，
    # 合计占掉 60% 权益，而当时的权益目标只有 24%。
    # 所以还要把「权益预算 ÷ 推荐数量」作为每条建议的金额上限传下去。
    equity_now = sum(
        v.market_value for v in views if getattr(v, "asset_type", "") in ("stock", "etf")
    )
    equity_budget = max(0.0, report.equity_target * equity - equity_now)
    cash = equity_budget
    # 每条建议分到的金额（推荐数量可能不足，按实际数量分即可）
    per_pick_budget = equity_budget / max(1, stock_picks + fund_picks)

    # ---- 2) 现有持仓的调仓建议 ----
    if include_holdings and advice is not None:
        by_code = {s.code: s for s in advice.suggestions}
        for view in views:
            sug = by_code.get(view.code)
            action: Literal["add", "hold", "reduce", "exit", "watch"] = "hold"
            reason = "维持当前仓位"
            target_w = view.weight
            if sug is not None:
                target_w = float(sug.target_weight)
                if sug.action == "buy" and sug.weight_gap > 0.02:
                    action, reason = "add", sug.reason
                elif sug.action == "sell" and sug.weight_gap < -0.02:
                    # 全部卖出 vs 部分减仓
                    action = "exit" if target_w <= 0.01 else "reduce"
                    reason = sug.reason
            # 锁定期内不能卖（场外持有期基金）
            if action in ("reduce", "exit") and view.is_locked():
                action = "hold"
                reason = f"{reason} ⚠️ 已改为止持：{view.lock_note}"

            entry = HoldingAction(
                code=view.code,
                name=view.name,
                asset_type=view.asset_type,
                action=action,
                reason=reason,
                current_shares=view.shares,
                current_price=view.price,
                current_weight=view.weight,
                target_weight=target_w,
            )
            # 对需要动作的持仓也算出条件单参数
            if action in ("add", "reduce", "exit"):
                bars = _recent_bars(settings, view.code)
                if bars is not None:
                    entry.plan = build_order_plan(
                        code=view.code,
                        name=view.name,
                        asset_type=view.asset_type,
                        bars=bars,
                        as_of=day,
                        equity=equity,
                        # 加仓受可用现金约束；**减仓/清仓不需要现金**
                        cash=cash if action == "add" else None,
                        score=float(report.market_score),
                        action=action,
                        entry_style="pullback",
                        risk_per_trade=risk_per_trade,
                        max_weight=float(getattr(budget, "max_weight_per_position", 0.20)),
                        reasons=[reason],
                        current_shares=view.shares,
                        settings=settings,
                        holding_ctx={
                            **holding_ctx,
                            "unrealized_pnl_pct": _unrealized_pnl_pct(view),
                        },
                    )
                    # **减仓的"数量"是卖出份额，不是按风险预算算出来的买入量。**
                    # 按风险预算去算减仓会得出 0（减仓不消耗现金、也不承担新风险），
                    # 于是报告里出现"建议减仓 6.5 个百分点、0.00 股"这种自相矛盾。
                    if action in ("reduce", "exit") and view.shares > 0:
                        if action == "exit" or target_w <= 0.01:
                            sell_shares = view.shares
                        else:
                            ratio = (
                                (view.weight - target_w) / view.weight
                                if view.weight > 0
                                else 0.0
                            )
                            sell_shares = view.shares * max(0.0, min(1.0, ratio))
                        # 场外基金按份额（可不整百）；交易所标的按整手，清仓例外
                        if view.asset_type in ("stock", "etf"):
                            sell_shares = (
                                float(int(sell_shares))
                                if action == "exit"
                                else float(int(sell_shares // 100) * 100)
                            )
                        if sell_shares > 0:
                            entry.plan.shares = sell_shares
                            entry.plan.amount = sell_shares * (view.price or 0.0)
                            entry.plan.blocked = ""
                            entry.plan.reasons.append(
                                f"目标权重从 {view.weight:.2%} 降到 {target_w:.2%}，"
                                f"需卖出约 {sell_shares:,.2f}"
                                f"（占持仓 {sell_shares / view.shares:.1%}）"
                            )
            report.holdings.append(entry)

    # ---- 3) 每日股票推荐 ----
    # F07：候选选定后、生成 OrderPlan 前做主题/相关性去重。
    # 3 只半导体 ETF 不是"分散"，是同一笔下注；落选候选按 M-28 留痕。
    stock_candidates = _screen_stock_candidates(settings, limit=max(stock_picks * 3, stock_picks))
    try:
        from app.analysis.concentration import dedupe_candidates, summarize_dropped

        stock_candidates, dropped = dedupe_candidates(stock_candidates, settings)
        if dropped:
            report.notes.append("候选去重：" + summarize_dropped(dropped))
    except Exception as exc:  # noqa: BLE001 - 去重不可用不该让计划失败
        report.notes.append(
            f"⚠️ 候选去重不可用（{exc}），本次按原候选继续——可能重复暴露同一主题"
        )

    # P0-E：候选精算同步——粗筛用 universe 快照（零网络成本），
    # 精算对入围候选逐只拉最新日线，拿不到的剔除，绝不用旧价算止损。
    stock_fresh, stock_sync_notes = _refresh_candidates(
        settings, stock_candidates, asset_type="stock", as_of=day
    )
    report.notes.extend(stock_sync_notes)

    for cand in stock_candidates:
        if cand["code"] not in stock_fresh:
            continue
        bars = _recent_bars(settings, cand["code"])
        if bars is None:
            continue
        # F06-3：不再一律「回调买入」。上升趋势且已上破近 20 日高点时用突破，
        # 其余（含震荡）用回调；下降趋势/数据不足由 PlanGate 直接拒绝。
        state = trend_state(
            bars, ma_days=exec_cfg.trend_ma_days, volume_ratio=exec_cfg.volume_confirm_ratio
        )
        high_col = bars["high"] if "high" in bars.columns else bars["close"]
        last_close = float(bars["close"].iloc[-1])
        recent_high = float(high_col.tail(20).max())
        broke_out = last_close >= recent_high * 0.999
        entry_style: EntryStyle = "breakout" if state == "up" and broke_out else "pullback"
        plan = build_order_plan(
            code=cand["code"],
            name=cand["name"],
            asset_type="stock",
            bars=bars,
            as_of=day,
            equity=equity,
            cash=cash,
            score=cand["score"],
            action="buy",
            entry_style=entry_style,
            risk_per_trade=risk_per_trade,
            max_weight=float(getattr(budget, "max_weight_per_position", 0.20)),
            reasons=cand["reasons"],
            risks=cand["risks"],
            amount_budget=per_pick_budget,
            settings=settings,
            holding_ctx=holding_ctx,
        )
        report.stocks.append(plan)
        if len([p for p in report.stocks if p.tradable]) >= stock_picks:
            break

    # ---- 4) 每周基金推荐 ----
    # **场外基金按「长期持有」模式给价格**：用户的原话是
    # 「场外基金我准备长期投资，例如红利低波这种能接受十年以上持续投资」。
    # 对十年持有的标的用 1.5×ATR 止损（可能只有净值日常波动量级），
    # 会在第一次正常回调时就被扫出去——止损反而成了亏损来源。
    # 长期模式的止损放宽到 6×ATR，定位是"该重新审视"的提醒位而不是止损单。
    if fund_picks > 0:
        fund_candidates, fund_pool_notes = _screen_fund_candidates(
            settings, limit=max(fund_picks * 3, fund_picks)
        )
    else:
        # 基金不更新时不要白跑一遍全量池预筛 + NAV 精算。
        fund_candidates, fund_pool_notes = [], []
    report.notes.extend(fund_pool_notes)
    try:
        from app.analysis.concentration import dedupe_candidates as _dedupe_funds
        from app.analysis.concentration import summarize_dropped as _summarize_dropped

        fund_candidates, fund_dropped = _dedupe_funds(fund_candidates, settings)
        if fund_dropped:
            report.notes.append("基金候选去重：" + _summarize_dropped(fund_dropped))
    except Exception as exc:  # noqa: BLE001
        report.notes.append(f"⚠️ 基金候选去重不可用（{exc}），按原候选继续")

    # 019 / H-5：基金可执行性判定原先只在 CLI 与展示层跑，方案/条件单
    # 完全不检查暂停申购、日限额、锁定期，可能给出「今天买不进」的金额。
    _exec_blocks: dict[str, list[str]] = {}
    _exec_notes: dict[str, list[str]] = {}
    try:
        from app.data.fund_profile import assess_execution_risk, load_profiles

        _profiles = load_profiles(settings, [str(c["code"]) for c in fund_candidates])
        for _c in fund_candidates:
            _code = str(_c["code"])
            _prof = _profiles.get(_code)
            if _prof is None:
                # 无资料行不等于可买：明确标注未核查，但不静默拦掉所有候选
                _exec_notes[_code] = ["申购状态未核查（无资料行），下单前自行确认"]
                continue
            _risks = assess_execution_risk(_prof, planned_amount=per_pick_budget)
            _blocked = [r.reason for r in _risks if r.blocked]
            if _blocked:
                _exec_blocks[_code] = _blocked
            _warn = [r.reason for r in _risks if not r.blocked]
            if _warn:
                _exec_notes[_code] = _warn
    except Exception as exc:  # noqa: BLE001 - 资料不可用要留痕，不能静默放行当成已检查
        report.notes.append(
            f"基金可执行性资料不可用（{type(exc).__name__}: {exc}）：本次无法据此拦截"
        )

    fund_fresh, fund_sync_notes = _refresh_candidates(
        settings, fund_candidates, asset_type="fund", as_of=day
    )
    report.notes.extend(fund_sync_notes)

    for cand in fund_candidates:
        _code = str(cand["code"])
        if normalize_code(_code) not in fund_fresh:
            continue
        cand["risks"] = list(cand.get("risks") or []) + _exec_notes.get(_code, [])
        bars = _recent_bars(settings, cand["code"])
        if bars is None:
            continue
        plan = build_order_plan(
            code=cand["code"],
            name=cand["name"],
            asset_type="fund",
            bars=bars,
            as_of=day,
            equity=equity,
            cash=cash,
            score=cand["score"],
            action="buy",
            entry_style="pullback",
            risk_per_trade=risk_per_trade,
            max_weight=float(getattr(budget, "max_weight_per_position", 0.20)),
            reasons=cand["reasons"],
            risks=cand["risks"],
            amount_budget=per_pick_budget,
            holding_mode=FUND_HOLDING_MODE,
            settings=settings,
            holding_ctx=holding_ctx,
        )
        if _code in _exec_blocks:
            reject_plan(
                plan, "基金可执行性闸门：" + "；".join(_exec_blocks[_code])
            )
        report.funds.append(plan)
        if len([p for p in report.funds if p.tradable]) >= fund_picks:
            break

    # ---- 5) 组合风险预算（F04：顺序修正）----
    # 旧顺序：先按"只有新计划"缩放，之后才把持仓风险加进 heat。
    # 结果持仓风险等于不占预算，缩放比例系统性偏大、超限也只是写一句
    # "建议缩减"。现在：**先算持仓 → 用剩余预算缩放 → 后置硬校验**。
    holdings_items, estimated_count = _holdings_risk_items(
        report.holdings,
        equity=equity,
        proxy=exec_cfg.missing_stop_risk_proxy,
    )
    # F07-4：同主题风险取「组内最大」而不是线性求和——相关性在极端行情里
    # 会趋近 1，线性求和会低估尾部。未标注 theme 的标的各自独立全额计入
    # （不假装已分散），因此没有 theme 时等价于普通求和。
    themes = _load_themes(settings, [code for code, _, _, _ in holdings_items])
    try:
        from app.analysis.concentration import theme_risk_upper_bound

        existing_risk = theme_risk_upper_bound(
            [
                {"code": code, "risk_amount": amount, "theme": themes.get(code)}
                for code, amount, _, _ in holdings_items
            ]
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"主题风险上界计算失败，退回线性求和：{exc}")
        existing_risk = sum(amount for _, amount, _, _ in holdings_items)
    combined = report.all_plans()
    combined, scale_note = scale_to_risk_budget(
        combined, equity=equity, limit=risk_limit, existing_risk=existing_risk
    )
    if scale_note:
        report.notes.append(scale_note)
    report.heat = portfolio_heat(
        combined, equity=equity, limit=risk_limit, holdings=holdings_items
    )
    if report.heat.holdings:
        report.notes.append(
            f"风险预算含**现有持仓**：新开仓 {report.heat.new_risk_pct:.2%} + "
            f"持仓风险 {report.heat.holdings_risk_pct:.2%} = "
            f"{report.heat.total_risk_pct:.2%}（上限 {risk_limit:.0%}）"
        )
    if estimated_count:
        report.notes.append(
            f"其中 {estimated_count} 个持仓**没有止损计划**，已按 "
            f"「市值 × max(近5年回撤, {exec_cfg.missing_stop_risk_proxy:.0%})」"
            f"估算计入 {report.heat.estimated_risk_pct:.2%} 风险（标注为估算，不是精确止损）"
        )

    # 后置校验：缩放后仍超限 -> 硬冻结，而不是继续输出「建议缩减」文案
    if report.heat.over_limit:
        frozen = enforce_reduce_only(combined, "组合风险超限：今日只减不加")
        report.heat.mode = "reduce_only"
        report.notes.append(f"⚠️ 组合风险超限，已冻结 {frozen} 条新开仓（**今日只减不加**）。")

    # F08-3：温度硬约束。默认关闭——有效性验证给出 pass 之前，
    # 温度只作展示信息，不参与仓位硬约束（配置项 temperature_gate_enabled）。
    if exec_cfg.temperature_gate_enabled:
        from app.analysis.budget import target_budget

        equity_weight_now = (equity_now / equity) if equity else 0.0
        defend_cap = target_budget("防守", settings).equity
        if report.market_advice == "防守" and equity_weight_now > defend_cap:
            frozen = enforce_reduce_only(combined, "防守档权益超限（温度硬约束）")
            report.heat.mode = "reduce_only"
            report.notes.append(
                f"⚠️ 防守档权益 {equity_weight_now:.1%} > 上限 {defend_cap:.1%}，"
                f"已冻结 {frozen} 条新开仓。"
            )

    # F04-7：持仓数量硬闸门。超限按评分保留前 N 条，落选的留痕不静默丢弃。
    max_positions = int(getattr(budget, "max_positions", 12) or 12)
    existing_codes = {
        v.code for v in views if float(getattr(v, "shares", 0) or 0) > 0
    }
    new_plans = [
        p for p in combined
        if p.tradable and p.code not in existing_codes
    ]
    keep = max(0, max_positions - len(existing_codes))
    if len(new_plans) > keep:
        # 019 / M-8：股票分（screener，约 0~41）与基金质量分（0~100）
        # 不是同一量纲。原实现按 p.score 直接混排截断，基金几乎必然全数
        # 压过股票，每日股票推荐被系统性淘汰，理由却写「按评分截断」。
        groups: dict[str, list] = {}
        for p in new_plans:
            groups.setdefault(str(getattr(p, "asset_type", "fund") or "fund"), []).append(p)
        quota: dict[str, int] = {}
        remaining = keep
        keys = list(groups)
        for idx, key in enumerate(keys):
            share = (
                remaining
                if idx == len(keys) - 1
                else min(
                    remaining,
                    max(1, round(keep * len(groups[key]) / max(1, len(new_plans)))),
                )
            )
            quota[key] = share
            remaining -= share
        for key, plans in groups.items():
            ranked = sorted(plans, key=lambda p: (p.score, p.code), reverse=True)
            for p in ranked[quota.get(key, 0) :]:
                reject_plan(
                    p,
                    f"组合持仓数量已达上限 {max_positions}，按【{key}】组内评分截断"
                    "（跨资产评分不可比，已分组配额）",
                )
        report.notes.append(
            f"组合持仓上限 {max_positions}：现有 {len(existing_codes)} 只，"
            f"新开仓 {len(new_plans)} 条按资产类型分组保留 {keep} 条"
            f"（配额 {quota}）；跨资产评分不可直接比较。"
        )

    # 闸门拒绝统计（诚实标注：被拒计划仍在报告里带原因，不静默丢弃）
    all_visible = report.stocks + report.funds + [
        h.plan for h in report.holdings if h.plan is not None
    ]
    rejections = summarize_rejections(all_visible)
    if rejections:
        report.notes.append(
            "今日被闸门拒绝的计划：" + "、".join(
                f"{name} {count} 条" for name, count in sorted(rejections.items())
            )
        )

    report.notes.extend(
        [
            f"单笔风险预算 {risk_per_trade:.1%} —— **不是你拍的数字，是从你的约束反推的**："
            f"可接受回撤 {risk_limit:.0%} ÷ {_planned_positions(budget)} 个持仓 "
            f"= {risk_per_trade:.1%}（海龟法则的 2% 规则与此一致）",
            f"**可用新开仓金额 {equity_budget:,.0f} 元**"
            f"（= 权益目标 {report.equity_target:.0%} × 总市值 {equity:,.0f} "
            f"− 现有权益类 {equity_now:,.0f}），"
            f"按 {stock_picks + fund_picks} 条建议均分，每条上限 "
            f"{per_pick_budget:,.0f} 元",
            "止损用 ATR（Wilder 真实波幅），并检查了 A 股跌停价约束——"
            "止损价低于跌停价会永远不触发",
            "入场默认用**回调限价**而不是追突破：追突破的成交概率低且容易买在当日高点",
            f"股票推荐有效期 {STOCK_PLAN_TTL_DAYS} 天、基金 {FUND_PLAN_TTL_DAYS} 天，过期作废",
            "**所有价格都是风险管理的产物，不是价格预测。**",
            "用 `python -m app.cli track` 回放已落库推荐，看它到底能不能执行、"
            "止损是不是被反复扫掉（判断 ATR 倍数是否偏紧）",
        ]
    )
    report.risks.extend(
        [
            "策略的历史表现统计上不显著（p=0.12~0.40，见 README 第 8 节），"
            "**不能把回测收益当预期**",
            "参数敏感性是主要风险：策略 C 的回看期从 120 天改到 60 天，"
            "回撤从 13.8% 恶化到 23.3%，超出你 15-17% 的容忍度",
            "条件单不保证成交：涨跌停、停牌、流动性不足都会导致挂单失败",
            "场外基金按 T+1~T+2 确认，止损指令当天无法生效——"
            "基金的风控只能靠**降低仓位**，不能靠止损单",
        ]
    )
    return report


# ---------------------------------------------------------------------------
# 落库与频率控制
# ---------------------------------------------------------------------------


def _existing_latest(settings: AppSettings, kind: str) -> date | None:
    engine = get_engine(settings)
    frame = read_df(
        text("SELECT max(plan_date) AS d FROM trade_plan WHERE kind = :kind"),
        {"kind": kind},
        engine=engine,
    )
    if frame.empty or frame.iloc[0]["d"] is None:
        return None
    value = frame.iloc[0]["d"]
    return value.date() if hasattr(value, "date") else value


def should_update(settings: AppSettings, kind: str, *, as_of: date | None = None) -> tuple[bool, str]:
    """判断某类推荐**今天该不该更新**（频率控制）。

    Returns:
        (是否更新, 原因说明)
    """
    day = as_of or date.today()
    latest = _existing_latest(settings, kind)
    if latest is None:
        return True, "还没有任何记录，首次生成"
    if kind == "stock":
        if latest >= day:
            return False, f"今日（{day}）已生成过股票推荐"
        return True, f"上次生成于 {latest}，股票推荐每日更新"
    # 基金：按周
    if (day - latest).days < 7:
        return False, (
            f"基金推荐上次生成于 {latest}，距今 {(day - latest).days} 天；"
            "按周更新即可——场外基金 T+1~T+2 确认，日内频率无意义，"
            "而且频繁申赎会被赎回费吃掉"
        )
    return True, f"上次生成于 {latest}，已满一周"


def save_trade_plan(settings: AppSettings, report: TradePlanReport) -> int:
    """把计划落库（`trade_plan` 表），便于历史跟踪与复盘。"""
    rows: list[dict[str, Any]] = []
    for kind, plans in (("stock", report.stocks), ("fund", report.funds)):
        for p in plans:
            rows.append(
                {
                    "plan_date": report.as_of,
                    "kind": kind,
                    "code": p.code,
                    "name": p.name,
                    "asset_type": p.asset_type,
                    "action": p.action,
                    "last_price": p.last_price,
                    "entry_trigger": p.entry_trigger,
                    "entry_limit": p.entry_limit,
                    "stop_price": p.stop_price,
                    # 这三段说明必须落库：CLI 文本里有、网页上没有会让用户
                    # 搞不清"这个止损为什么这么近""剩下的仓位怎么办"
                    "stop_basis": p.stop_basis or None,
                    "holding_mode": p.holding_mode,
                    "trailing_note": p.trailing_stop_note or None,
                    "entry_style": p.entry_style,
                    "take_profit_json": json.dumps(
                        [{"label": x.label, "price": x.price, "note": x.note} for x in p.take_profit],
                        ensure_ascii=False,
                    ),
                    "shares": p.shares,
                    "amount": p.amount,
                    "weight": p.weight,
                    "risk_amount": p.risk_amount,
                    "atr": p.atr,
                    "atr_pct": p.atr_pct,
                    "risk_reward": p.risk_reward,
                    "score": p.score,
                    "market_score": report.market_score,
                    "market_advice": report.market_advice,
                    "reasons_json": json.dumps(p.reasons, ensure_ascii=False),
                    "risks_json": json.dumps(p.risks, ensure_ascii=False),
                    "blocked": p.blocked or None,
                    "expires_on": report.as_of
                    + timedelta(days=STOCK_PLAN_TTL_DAYS if kind == "stock" else FUND_PLAN_TTL_DAYS),
                    "status": "pending" if p.tradable else "rejected",
                }
            )
    if not rows:
        return 0
    with transaction(get_engine(settings)) as conn:
        upsert(
            trade_plan,
            rows,
            ["plan_date", "kind", "code"],
            conn=conn,
        )
    logger.info(f"[交易计划] 落库 {len(rows)} 条（股票 {len(report.stocks)} / 基金 {len(report.funds)}）")
    return len(rows)


__all__ = [
    "DEFAULT_FUND_PICKS",
    "DEFAULT_STOCK_PICKS",
    "FUND_PLAN_TTL_DAYS",
    "STOCK_PLAN_TTL_DAYS",
    "HoldingAction",
    "TradePlanReport",
    "build_trade_plan",
    "save_trade_plan",
    "should_update",
]
