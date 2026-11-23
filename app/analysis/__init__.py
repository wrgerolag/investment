"""分析层对外接口：市场温度、信号、组合建议、基金、回测、日报。

CLI 与 Web 只从这里导入，保持调用面稳定。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import text

from app.analysis.backtest import (
    backtest_dca,
    backtest_dual_ma,
    backtest_grid,
    compare_fill_modes,
    compare_strategies,
    compute_metrics,
    get_instrument_name,
    load_price_frame,
    run_backtest,
)
from app.analysis.fund import (
    MIN_POOL_SIZE,
    WINDOWS_4433,
    compare_funds,
    fund_dca_backtest,
    fund_grid_backtest,
    fund_metrics,
    fund_performance,
    fund_summary,
    load_nav_series,
    screen_funds,
)
from app.analysis.market_score import (
    NEUTRAL,
    compute_market_score,
    market_score_history,
    piecewise,
    position_advice,
)
from app.analysis.portfolio import (
    FUND_EQUITY,
    FUND_FIXED_INCOME,
    adjust_position,
    asset_class_budgets,
    asset_group,
    build_portfolio_advice,
    default_target_weights,
    delete_trade,
    equity_weight,
    fixed_income_weight,
    fund_subclass,
    group_weights,
    is_equity,
    latest_prices,
    load_positions,
    load_trades,
    position_views,
    rebalance_summary,
    record_trade,
    reverse_trade_effect,
    set_target_weights,
)
from app.analysis.signals import (
    generate_signals,
    load_close_series,
    load_signals,
    market_temperature_signals,
    moving_average_signal,
    rsi_signal,
)
from app.config import AppSettings
from app.db import get_engine, transaction, upsert
from app.models import daily_reports
from app.schemas import DailyReport

__all__ = [
    # 市场温度
    "NEUTRAL",
    "compute_market_score",
    "market_score_history",
    "position_advice",
    "piecewise",
    # 信号
    "generate_signals",
    "load_signals",
    "load_close_series",
    "moving_average_signal",
    "rsi_signal",
    "market_temperature_signals",
    # 组合
    "FUND_EQUITY",
    "FUND_FIXED_INCOME",
    "asset_class_budgets",
    "asset_group",
    "build_portfolio_advice",
    "default_target_weights",
    "equity_weight",
    "fixed_income_weight",
    "fund_subclass",
    "group_weights",
    "is_equity",
    "latest_prices",
    "load_positions",
    "load_trades",
    "position_views",
    "rebalance_summary",
    "record_trade",
    "adjust_position",
    "delete_trade",
    "reverse_trade_effect",
    "set_target_weights",
    # 基金
    "MIN_POOL_SIZE",
    "WINDOWS_4433",
    "compare_funds",
    "fund_dca_backtest",
    "fund_grid_backtest",
    "fund_metrics",
    "fund_performance",
    "fund_summary",
    "load_nav_series",
    "screen_funds",
    # 回测
    "backtest_dca",
    "backtest_dual_ma",
    "backtest_grid",
    "compare_fill_modes",
    "compare_strategies",
    "compute_metrics",
    "get_instrument_name",
    "load_price_frame",
    "run_backtest",
    # 日报与流水线
    "build_daily_report",
    "run_daily_pipeline",
    "load_report",
    "list_reports",
]


# ---------------------------------------------------------------------------
# 日报
# ---------------------------------------------------------------------------


def _fmt(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):,.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return str(value)


def _fmt_pct(value: Any) -> str:
    """百分比（小数入、带符号百分号出）。缺失写「—」，不写 0%。"""
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:+.2f}%"
    except (TypeError, ValueError):
        return str(value)


def _fmt_num(value: Any, digits: int = 3) -> str:
    """无量纲小数。缺失写「—」，不写 0。"""
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def _action_checklist(plan: dict[str, Any]) -> list[str]:
    """日报开头的「今日操作清单」：把需要人动手的事按长线/短线分开列。

    用户的设计是「长线每天分析、需要操作时写在日报里，我第二天执行；
    短线给到价买/卖的条件单参数，我自己去券商 App 挂」。报告的明细章节
    保留完整依据，这里只做**决策入口**，避免每天在长表里找动作。
    """
    long_rows: list[str] = []
    short_rows: list[str] = []

    # 长线：现有持仓的调仓（每天重算）；基金候选（每周更新，仍归长线）
    for h in plan.get("holdings") or []:
        if str(h.get("action") or "").lower() not in ("add", "reduce", "exit"):
            continue
        sub = h.get("plan") or {}
        long_rows.append(
            f"- {h.get('code')} {h.get('name') or ''}：`{str(h.get('action')).upper()}`　"
            f"触发价 {_fmt(sub.get('entry_trigger'), 3)}　数量 {_fmt(sub.get('shares'))} 份/股　"
            f"约 {_fmt(sub.get('amount'))} 元　理由：{h.get('reason') or '—'}"
        )
    for p in plan.get("funds") or []:
        if str(p.get("action") or "").lower() not in ("buy", "add"):
            continue
        long_rows.append(
            f"- {p.get('code')} {p.get('name') or ''}：`{str(p.get('action')).upper()}`　"
            f"触发价 {_fmt(p.get('entry_trigger'), 3)}　约 {_fmt(p.get('amount'))} 元"
            f"（基金按周更新，场外 T+1~T+2 确认；有效至 {p.get('expires_on') or '—'}）"
        )

    # 短线：股票买入条件单；持仓减仓/清仓同样是「到价卖出」，一并给参数
    for p in plan.get("stocks") or []:
        if str(p.get("action") or "").lower() not in ("buy", "add"):
            continue
        take_profits = "、".join(
            f"{t.get('label')} {_fmt(t.get('price'), 3)}" for t in (p.get("take_profit") or [])
        ) or "—"
        short_rows.append(
            f"- {p.get('code')} {p.get('name') or ''}：到 **{_fmt(p.get('entry_trigger'), 3)}** "
            f"买 {_fmt(p.get('shares'))} 股（约 {_fmt(p.get('amount'))} 元）　"
            f"止损 {_fmt(p.get('stop_price'), 3)}　止盈 {take_profits}"
            f"　有效至 {p.get('expires_on') or '—'}"
        )
        # F01/F09：出场是「固定单 + 需每日改单」两层，别暗示程序会自动跟踪
        rules = p.get("exit_rules") or []
        if rules:
            first = rules[0]
            short_rows.append(
                f"  - 首档成交后：把剩余仓位止损改到 **{_fmt(first.get('stop_after'), 3)}**"
                f"（固定价，可提前挂）；吊灯线需每天按最高价改单，见明细"
            )
    for h in plan.get("holdings") or []:
        if str(h.get("action") or "").lower() not in ("reduce", "exit"):
            continue
        sub = h.get("plan") or {}
        short_rows.append(
            f"- {h.get('code')} {h.get('name') or ''}：到 **{_fmt(sub.get('entry_trigger'), 3)}** "
            f"卖 {_fmt(sub.get('shares'))} 股/份（约 {_fmt(sub.get('amount'))} 元）　"
            f"理由：{h.get('reason') or '—'}"
        )

    lines = ["### 0. 今日操作清单（先看这里）", ""]
    if not long_rows and not short_rows:
        lines += ["**今日无需操作**：没有触发长线调整或短线条件单。空仓也是决策。", ""]
        return lines
    if long_rows:
        lines += ["**长线 · 持仓/基金（每日分析，次日执行）**", *long_rows, ""]
    if short_rows:
        lines += ["**短线 · 条件单（到价买卖，自行在券商 App 挂单）**", *short_rows, ""]
    lines += [
        "> 以上是条件单参数，不是成交记录；程序不会自动下单，实际成交以券商 App 为准。",
        "> **隔夜跳空不受条件单保护**：跳空低开会按开盘价成交（止损可能比计划价更差），"
        "跳空高开会按开盘价买入/止盈；这是记账口径，不是保证。",
        "> 本报告基于 T 日收盘数据生成，**T+1 执行**；短线条件单请自行在券商 App 挂出。",
        "",
    ]
    return lines


def render_report_markdown(report: DailyReport, narrative_md: str = "") -> str:
    """把结构化日报渲染成 Markdown。

    Args:
        narrative_md: 当日说明段落（L3 叙述层）。非空时**插在最前面**——
            它的作用就是让人不必逐节往下读原始台账；放在后面等于没有。
    """
    lines: list[str] = [
        f"# 每日投资报告 · {report.trade_date}",
        "",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}（Asia/Shanghai）",
        "> 本报告由本地程序自动生成，仅供研究参考，**不构成投资建议，程序不会自动下单**。",
        "",
    ]
    # F09：数据新鲜度横幅。**每份日报必带**——所有信号与计划都建立在
    # 本地行情上，行情落后多久直接决定这些建议还能不能用。
    fresh = report.freshness or {}
    level = str(fresh.get("level") or "unknown")
    lag = fresh.get("lag_trading_days")
    latest = fresh.get("latest_trade_date") or "未知"
    if level == "ok":
        lines += [f"> ✅ 数据截至 {latest}（lag 0）。", ""]
    elif level == "warn":
        lines += [
            f"> ⚠️ 数据截至 {latest}，落后 {lag} 个交易日；先同步再执行更稳妥。",
            "",
        ]
    elif level == "stale":
        lines += [
            f"> 🚨 **数据截至 {latest}，落后 {lag} 个交易日。**",
            "> **所有信号与交易计划都建立在这批旧数据上**；今日冻结新开仓。",
            "",
        ]
    else:
        lines += [
            f"> 🚨 数据截至 {latest}，**无法判断数据新鲜度**（fail-closed）。",
            "> 今日冻结新开仓；请先执行 `afc sync` 再生成计划。",
            "",
        ]

    # F10：逾期未标记的待执行计划
    if report.pending_overdue:
        lines += [
            f"> ⏰ 待办提醒：有 **{report.pending_overdue}** 条待执行计划已过期或尚未标记，"
            "请先核对是否已执行（未执行的将按有效期作废）。",
            "",
        ]

    # 今日要点必须是第一个小节；B1 基准盘排在它之后、正文之前。
    if narrative_md and narrative_md.strip():
        lines += [narrative_md.rstrip(), ""]

    # B1：公开战法基准盘。**必须显式披露**——若本项目连「路人战法」的中位数
    # 都没跑赢，这里要写出来，不许只在准入报告里出现。
    base = report.baseline or {}
    lines += ["## 公开战法基准（B1）", ""]
    if not base:
        lines += [
            "> 基准盘不可用（未生成或读取失败）：无法判断本项目是否跑赢了「路人战法」。",
            "> 生成命令：`python scripts/baseline_panel.py`。",
            "",
        ]
    elif not base.get("available"):
        lines += [f"> {base.get('reason') or '基准盘不可用。'}", ""]
    else:
        window = base.get("window") or ["?", "?"]
        lines += [
            f"> 区间 {window[0]} ~ {window[1]}（**不含 HOLDOUT**），"
            f"{base.get('mode')} 成交口径，池内 {base.get('pool_size') or '?'} 个标的。",
            "",
            "| 战法 | 年化 | 最大回撤 | 夏普 |",
            "|---|---|---|---|",
        ]
        for row in base.get("per_strategy") or []:
            lines.append(
                f"| {row.get('label')} | {_fmt_pct(row.get('annual_return'))} | "
                f"{_fmt_pct(row.get('max_drawdown'))} | {_fmt_num(row.get('sharpe'))} |"
            )
        typical = base.get("typical") or {}
        if typical:
            lines.append(
                f"| **池内战法中位数** | {_fmt_pct(typical.get('annual_return'))} | "
                f"{_fmt_pct(typical.get('max_drawdown'))} | "
                f"{_fmt_num(typical.get('sharpe'))}（{base.get('n_rows')} 条明细） |"
            )
        lines += ["", f"> {base.get('verdict') or ''}", ""]

    market = report.market_score
    if market:
        lines += [
            "## 一、市场温度",
            "",
            f"**综合评分 {_fmt(market.total_score, 1)} / 100 ｜ 仓位建议：{market.position_advice}**",
            "",
            "| 因子 | 得分 | 权重 | 依据 |",
            "| --- | --- | --- | --- |",
        ]
        for factor in market.factors:
            lines.append(
                f"| {factor.name} | {_fmt(factor.score, 1)} | {factor.weight * 100:.0f}% | {factor.note} |"
            )
        advice_detail = (market.detail or {}).get("仓位建议", {})
        if advice_detail:
            lines += ["", f"**仓位含义**：{advice_detail.get('说明', '')}", ""]
        warnings = (market.detail or {}).get("警告") or []
        if warnings:
            lines += ["> ⚠️ 数据提示：", *[f"> - {w}" for w in warnings], ""]

    advice = report.advice
    if advice:
        lines += [
            "## 二、组合调整建议",
            "",
            f"- 当前仓位：权益类 {advice.current_stock_weight * 100:.1f}% ｜ 固收类 {advice.current_fund_weight * 100:.1f}%",
            f"- 目标仓位：权益类 {advice.target_stock_weight * 100:.1f}% ｜ 固收类 {advice.target_fund_weight * 100:.1f}%",
            f"- 组合总市值：{_fmt(advice.total_value)} 元",
        ]
        if advice.rebalance_triggered:
            lines.append(f"- **触发再平衡**：{advice.trigger_reason}")
        else:
            lines.append("- 未触发再平衡条件")
        lines += [
            "",
            "| 操作 | 代码 | 名称 | 当前% | 目标% | 差额% | 参考金额 | 理由 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for item in advice.suggestions:
            action_cn = {"buy": "买入", "sell": "卖出", "hold": "持有", "add": "加仓", "reduce": "减仓"}.get(
                item.action, item.action
            )
            lines.append(
                f"| {action_cn} | {item.code} | {item.name} | {item.current_weight * 100:.1f} "
                f"| {item.target_weight * 100:.1f} | {item.weight_gap * 100:+.1f} "
                f"| {_fmt(item.amount, 0)} | {item.reason} |"
            )
        if advice.risks:
            lines += ["", "**风险提示**", ""]
            lines += [f"- {risk}" for risk in advice.risks]
        if advice.notes:
            lines += [""] + [f"> {note}" for note in advice.notes]
        lines.append("")

    if report.position_views:
        lines += [
            "## 三、持仓明细",
            "",
            "| 代码 | 名称 | 类型 | 份额 | 成本 | 现价 | 市值 | 盈亏 | 盈亏% | 权重% |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for view in report.position_views:
            lines.append(
                f"| {view.code} | {view.name} | {view.asset_type} | {view.shares:g} | {view.cost_price:.4f} "
                f"| {view.price:.4f} | {_fmt(view.market_value)} | {_fmt(view.profit)} "
                f"| {view.profit_pct:.2f} | {view.weight * 100:.2f} |"
            )
        lines.append("")

    if report.signals:
        lines += [
            "## 四、策略信号",
            "",
            "| 代码 | 类型 | 评分 | 策略 | 理由 |",
            "| --- | --- | --- | --- | --- |",
        ]
        type_cn = {"buy": "买入", "sell": "卖出", "hold": "持有", "rebalance": "调仓"}
        for signal in report.signals:
            lines.append(
                f"| {signal.code} | {type_cn.get(signal.signal_type, signal.signal_type)} "
                f"| {_fmt(signal.score, 1)} | {signal.strategy} | {signal.reason} |"
            )
        lines.append("")

    if report.fund_highlights:
        lines += [
            "## 五、自选基金",
            "",
            "| 代码 | 名称 | 最新净值 | 净值日期 | 年化% | 回撤% | 夏普 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for fund in report.fund_highlights:
            lines.append(
                f"| {fund.get('code')} | {fund.get('name')} | {_fmt(fund.get('nav'), 4)} | {fund.get('nav_date') or '-'} "
                f"| {_fmt((fund.get('annual_return') or 0) * 100)} | {_fmt((fund.get('max_drawdown') or 0) * 100)} "
                f"| {_fmt(fund.get('sharpe'))} |"
            )
        lines.append("")

    # **可执行交易计划**：用户要的"什么价格买入、什么价格卖出"都在这里。
    # 放在组合建议之后、同步简报之前——它是报告里最需要被照着做的一段。
    plan = report.trade_plan
    if plan:
        lines += [
            "## 三、可执行交易计划（可直接设条件单）",
            "",
            (
                f"> 市场温度 {_fmt(plan.get('market_score'), 1)}"
                f"（{plan.get('market_advice') or '-'}）→ "
                f"目标：权益 {_fmt((plan.get('equity_target') or 0) * 100, 0)}% / "
                f"固收 {_fmt((plan.get('fixed_income_target') or 0) * 100, 0)}%"
            ),
            "",
        ]

        # 决策入口：先告诉用户今天到底要不要动手，再给完整依据
        lines += _action_checklist(plan)

        holdings = plan.get("holdings") or []
        if holdings:
            lines += ["### 3.1 现有持仓调仓建议", ""]
            for h in holdings:
                head = (
                    f"**{h['code']} {h.get('name') or ''}**（{h.get('asset_type')}）"
                    f" → `{str(h.get('action', '')).upper()}`"
                )
                if h.get("current_price"):
                    head += f"　现价 {_fmt(h['current_price'], 3)}"
                lines.append(head)
                lines.append("")
                lines.append(
                    f"- 当前仓位 {_fmt((h.get('current_weight') or 0) * 100, 2)}% → "
                    f"目标 {_fmt((h.get('target_weight') or 0) * 100, 2)}%"
                    f"　持有 {_fmt(h.get('current_shares'))}"
                )
                lines.append(f"- 理由：{h.get('reason') or '—'}")
                sub = h.get("plan")
                if sub and str(h.get("action")) in ("add", "reduce", "exit"):
                    tp = "、".join(
                        f"{t['label']} {_fmt(t['price'], 3)}" for t in (sub.get("take_profit") or [])
                    )
                    lines.append(
                        f"- **价格**：触发 {_fmt(sub.get('entry_trigger'), 3)}"
                        f"　委托 {_fmt(sub.get('entry_limit'), 3)}"
                        f"　止损 {_fmt(sub.get('stop_price'), 3)}" + (f"　止盈 {tp}" if tp else "")
                    )
                    lines.append(
                        f"- **数量**：{_fmt(sub.get('shares'))} 股/份（约 {_fmt(sub.get('amount'))} 元）"
                    )
                    if sub.get("blocked"):
                        lines.append(f"- ⚠️ 无法下单：{sub['blocked']}")
                lines.append("")

        for title, key, freq in (
            ("3.2 每日股票推荐", "stocks", "每日更新"),
            ("3.3 每周基金推荐", "funds", "每周更新"),
        ):
            items = plan.get(key) or []
            lines += [f"### {title}（{freq}）", ""]
            if not items:
                lines += [
                    "本次没有符合条件的标的。**空仓也是决策**——宁可不做，也不要在没有优势时下注。",
                    "",
                ]
            for p in items:
                lines.append(
                    f"**{p['code']} {p.get('name') or ''}**（{p.get('asset_type')}）"
                    f"　现价 {_fmt(p.get('last_price'), 3)}　评分 {_fmt(p.get('score'), 0)}"
                )
                lines.append("")
                lines.append(
                    f"- ① 入场：{p.get('entry_style')} → 触发价 "
                    f"**{_fmt(p.get('entry_trigger'), 3)}**"
                    f"（相对现价 {_fmt((p.get('entry_trigger', 0) / (p.get('last_price') or 1) - 1) * 100, 2)}%），"
                    f"建议委托价 **{_fmt(p.get('entry_limit'), 3)}**"
                )
                lines.append(f"- ② 止损：**{_fmt(p.get('stop_price'), 3)}**（{p.get('stop_basis')}）")
                for t in p.get("take_profit") or []:
                    lines.append(
                        f"- ③ 止盈 {t.get('label')}：**{_fmt(t.get('price'), 3)}**"
                        f"（{_fmt((t.get('pct') or 0) * 100, 2)}%）{t.get('note') or ''}"
                    )
                if p.get("trailing_stop_note"):
                    lines.append(f"- ④ {p['trailing_stop_note']}")
                lines.append(
                    f"- ⑤ 数量：**{_fmt(p.get('shares'))}** 股/份"
                    f"（约 {_fmt(p.get('amount'))} 元，占权益 "
                    f"{_fmt((p.get('weight') or 0) * 100, 2)}%）；"
                    f"触发止损亏约 {_fmt(p.get('risk_amount'))} 元"
                    f"（{_fmt((p.get('risk_pct') or 0) * 100, 2)}%）"
                )
                if p.get("risk_reward"):
                    lines.append(f"- 盈亏比 ≈ {_fmt(p.get('risk_reward'), 2)} : 1")
                if p.get("blocked"):
                    lines.append(f"- ⚠️ 无法下单：{p['blocked']}")
                for r in p.get("reasons") or []:
                    lines.append(f"- 依据：{r}")
                for r in p.get("risks") or []:
                    lines.append(f"- ⚠️ {r}")
                lines.append("")

        risk = plan.get("risk_budget") or {}
        if risk:
            lines += [
                "### 3.4 组合风险预算",
                "",
                f"- 若上述新开仓全部触发止损，合计亏损 "
                f"{_fmt(risk.get('total_risk'))} 元 = 权益的 "
                f"{_fmt((risk.get('total_risk_pct') or 0) * 100, 2)}%",
                f"- 你的容忍上限 {_fmt((risk.get('limit') or 0) * 100, 0)}%"
                + ("　**已超限，建议缩减**" if risk.get("over_limit") else ""),
                "",
            ]
        for note in plan.get("notes") or []:
            lines.append(f"> {note}")
        if plan.get("risks"):
            lines += ["", "> **风险与失效条件**：", *[f"> - {r}" for r in plan["risks"]]]
        lines.append("")

    sync = report.sync
    if sync:
        lines += [
            "## 六、数据同步简报",
            "",
            f"- 目标交易日：{sync.target_date or '-'}",
            f"- 标的数：{sync.total}｜缺失交易日：{sync.missing_days}｜写入行数：{sync.rows_written}",
            f"- 成功 {sync.succeeded}｜已最新 {sync.up_to_date}｜无数据 {sync.no_data}｜失败 {sync.failed}",
        ]
        if sync.failures:
            lines += ["", "| 代码 | 类型 | 错误 |", "| --- | --- | --- |"]
            for item in sync.failures[:20]:
                lines.append(
                    f"| {item.get('code')} | {item.get('data_type')} | {str(item.get('error'))[:120]} |"
                )
        lines.append("")

    if report.notes:
        lines += ["## 七、备注", ""] + [f"- {note}" for note in report.notes]

    lines += ["", "---", "", "*ashare-fund-copilot · 本地运行 · 数据不出本机*"]
    return "\n".join(lines)


def build_daily_report(
    settings: AppSettings,
    *,
    trade_date: date | None = None,
    sync_report: Any = None,
    market: Any = None,
    persist: bool = True,
    with_narrative: bool | None = None,
    narrative_force: bool = False,
) -> DailyReport:
    """生成每日报告（市场温度 + 组合建议 + 信号 + 持仓 + 基金 + 同步简报）。

    Args:
        market: 已经算好的 MarketScoreSchema。传入可避免重复评分
            （评分要读 5 类数据、算 4 个因子，重复跑一次纯属浪费）。
        with_narrative: 是否写「今日要点」（L3 叙述层）。None = 跟随
            `llm.narrative_in_report`；叙述失败**不影响日报本身**。
        narrative_force: 已有一条通过守卫的叙述时，是否强制重算。
    """
    market = market or compute_market_score(settings, trade_date=trade_date, persist=True)
    target = market.trade_date if market else (trade_date or date.today())

    advice = build_portfolio_advice(settings, trade_date=target, market=market)
    try:
        signal_list = generate_signals(settings, trade_date=target, persist=True, market=market)
    except Exception as exc:  # noqa: BLE001 - 信号失败不应该让日报失败
        logger.warning(f"信号生成失败，日报继续：{exc}")
        signal_list = []

    views, _total = position_views(settings)

    try:
        funds = fund_summary(settings)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"基金摘要失败，日报继续：{exc}")
        funds = []

    sync_summary = None
    if sync_report is not None:
        from app.schemas import SyncSummary

        summary = sync_report.summary()
        sync_summary = SyncSummary(
            target_date=sync_report.target_date,
            total=summary["标的数"],
            missing_days=summary["缺失交易日合计"],
            rows_written=summary["写入行数"],
            succeeded=summary["成功"],
            up_to_date=summary["已是最新"],
            no_data=summary["无数据"],
            failed=summary["失败"],
            elapsed_seconds=summary["耗时秒"],
            failures=[
                {"code": r.code, "data_type": r.data_type, "error": r.error} for r in sync_report.failed
            ],
        )

    # **可执行交易计划**：用户明确要求「报告里要有对我现有持仓的调仓建议」，
    # 以及每日股票/每周基金的价格化推荐。计划生成失败不能拖垮日报，
    # 但要留痕（用户会看到"计划缺失"而不是以为今天没有建议）。
    # F09：新鲜度是**所有**信号与计划的前提，必须先查、并把快照传给计划层。
    # 查不出来时 check_freshness 自己返回 unknown（fail-closed），日报不会 500。
    freshness_payload: dict[str, Any] | None = None
    execution_payload: dict[str, Any] | None = None
    try:
        from app.data.freshness import check_execution_freshness, check_freshness

        freshness_payload = check_freshness(settings).to_dict()
        execution_payload = check_execution_freshness(settings).to_dict()
    except Exception as exc:  # noqa: BLE001 - 新鲜度查不出来不能让日报失败
        logger.warning(f"数据新鲜度检查失败，按 unknown 处理：{exc}")
        freshness_payload = {"level": "unknown", "message": f"检查失败：{exc}", "lag_trading_days": None}
        execution_payload = freshness_payload

    # F10：逾期未标记的待执行计划（日报顶部提醒，避免"忘记执行"）
    pending_overdue = 0
    try:
        from app.analysis.plan_tracking import pending_overdue_count

        pending_overdue = pending_overdue_count(settings, as_of=target)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"统计逾期计划失败：{exc}")

    plan_payload: dict[str, Any] | None = None
    plan_failure = ""
    try:
        from app.analysis.trade_plan import (
            FUND_PLAN_TTL_DAYS,
            STOCK_PLAN_TTL_DAYS,
            build_trade_plan,
        )

        plan = build_trade_plan(
            settings,
            as_of=target,
            freshness=freshness_payload,
            execution_freshness=execution_payload,
            overdue_pending=pending_overdue,
        )
        plan_payload = {
            "market_score": plan.market_score,
            "market_advice": plan.market_advice,
            "equity_target": plan.equity_target,
            "fixed_income_target": plan.fixed_income_target,
            "holdings": [
                {
                    "code": h.code,
                    "name": h.name,
                    "asset_type": h.asset_type,
                    "action": h.action,
                    "reason": h.reason,
                    "current_shares": h.current_shares,
                    "current_price": h.current_price,
                    "current_weight": h.current_weight,
                    "target_weight": h.target_weight,
                    "plan": h.plan.to_dict() if h.plan is not None else None,
                }
                for h in plan.holdings
            ],
            # F11：每条推荐带有效期——过期作废（股票 3 天 / 基金 10 天）。
            # 用户要能一眼看出「这条建议还能不能挂」。
            "stocks": [
                {
                    **p.to_dict(),
                    "expires_on": (
                        target + timedelta(days=STOCK_PLAN_TTL_DAYS)
                    ).isoformat(),
                }
                for p in plan.stocks
            ],
            "funds": [
                {
                    **p.to_dict(),
                    "expires_on": (
                        target + timedelta(days=FUND_PLAN_TTL_DAYS)
                    ).isoformat(),
                }
                for p in plan.funds
            ],
            "risk_budget": {
                "total_risk": plan.heat.total_risk if plan.heat else 0.0,
                "total_risk_pct": plan.heat.total_risk_pct if plan.heat else 0.0,
                "limit": plan.heat.limit if plan.heat else 0.0,
                "over_limit": plan.heat.over_limit if plan.heat else False,
                "mode": plan.heat.mode if plan.heat else "normal",
                "estimated_risk_pct": plan.heat.estimated_risk_pct if plan.heat else 0.0,
            },
            "notes": plan.notes,
            "risks": plan.risks,
        }
    except Exception as exc:  # noqa: BLE001 - 计划失败不该让日报失败
        logger.warning(f"交易计划生成失败，日报继续：{exc}")
        plan_failure = str(exc)

    notes: list[str] = []
    if plan_payload is None:
        notes.append(
            f"⚠️ 本次**没有生成可执行交易计划**（{plan_failure or '未知原因'}）："
            "今天没有价格化的买卖建议，不要凭感觉下单。"
        )
    if not views:
        notes.append("当前没有持仓记录：先用 `afc buy <代码> --shares N --price P` 录入，建议才会带金额。")
    if market is None:
        notes.append("市场温度缺失：本地行情不足，请先执行 `afc sync`。")
    notes.append("行情与净值来自免费公开接口，可能存在延迟或缺失，请以券商/基金公司披露为准。")

    # B1：公开战法基准盘对照。基准盘是增益信息——读不到就写明缺失，
    # **不允许**因为基准盘坏了而让日报失败（try/except 已在 daily_block 内）。
    baseline_payload = None
    try:
        from app.analysis.benchmark import daily_block

        baseline_payload = daily_block()
    except Exception as exc:  # noqa: BLE001 - 基准盘绝不能拖垮日报
        logger.warning(f"公开战法基准盘读取失败，日报继续：{exc}")
        baseline_payload = None
    if baseline_payload is not None and baseline_payload.get("underperforms"):
        notes.append(
            "本项目被验证参数未跑赢公开战法基准中位数（见「公开战法基准（B1）」一节）："
            "先解释它凭什么值得上线，再谈参数优化。"
        )

    report = DailyReport(
        trade_date=target,
        market_score=market,
        advice=advice,
        signals=signal_list,
        position_views=views,
        sync=sync_summary,
        fund_highlights=funds,
        trade_plan=plan_payload,
        freshness=freshness_payload,
        pending_overdue=pending_overdue,
        baseline=baseline_payload,
        notes=notes,
    )

    # 结构化事实（叙述的**输入**）。叙述本身绝不写回这里——
    # 否则下次叙述就会引用自己上次的输出，数字守卫形同虚设。
    content = json.loads(report.model_dump_json(exclude={"content_md"}))
    narrative_md = _maybe_narrate(
        settings,
        target,
        content,
        enabled=with_narrative,
        force=narrative_force,
    )
    report.content_md = render_report_markdown(report, narrative_md=narrative_md)

    if persist:
        row = {
            "trade_date": target,
            "content_json": json.dumps(content, ensure_ascii=False),
            "content_md": report.content_md,
        }
        with transaction(get_engine(settings)) as conn:
            upsert(daily_reports, [row], ["trade_date"], ["content_json", "content_md"], conn=conn)
        logger.success(f"日报已生成并入库：{target}")
    return report


def _maybe_narrate(
    settings: AppSettings,
    day: date,
    facts: dict[str, Any],
    *,
    enabled: bool | None,
    force: bool,
) -> str:
    """按配置生成「今日要点」，返回要插进正文的 Markdown（失败返回空串）。

    叙述是**增益**，不是日报的一部分：任何异常都在这里被吞掉，
    最坏结果是"今天没有那一段话"，而不是日报生成失败。
    """
    from app.llm.narrative import facts_payload, facts_signature

    llm_cfg = getattr(settings, "llm", None)
    want = bool(getattr(llm_cfg, "narrative_in_report", False)) if enabled is None else enabled
    if not want:
        # 没开自动叙述，但**已经写过**且事实没变的那一段要留着：
        # 重新生成日报不该让昨天生成的"今日要点"凭空消失。
        try:
            from app.llm.narrative import load_narrative

            existing = load_narrative(settings, day)
        except Exception:  # noqa: BLE001 - 读不到就当没有，不影响日报
            return ""
        if not existing or not existing.get("ok"):
            return ""
        if existing.get("facts_sha") != facts_signature(facts_payload(facts)):
            logger.info(
                f"{day} 的日报数据已变化，已有叙述不再适用（本次不重新生成：llm.narrative_in_report=false）"
            )
            return ""
        return str(existing.get("narrative_md") or "")
    try:
        from app.llm.narrative import narrate_and_save

        outcome = narrate_and_save(settings, day, force=force, facts=facts)
    except Exception as exc:  # noqa: BLE001 - 叙述失败绝不能拖垮日报
        logger.warning(f"当日说明未生成（日报不受影响）：{exc}")
        return ""

    status = str(outcome.get("status") or "")
    if status == "saved":
        logger.success(f"当日说明已写入日报：{day}")
    elif status in {"unchanged", "kept_previous"}:
        logger.info(f"当日说明沿用已有内容（{status}）：{day}")
    else:
        logger.warning(
            f"当日说明未写入（{status}）：{outcome.get('reason') or (outcome.get('record') or {}).get('reason', '')}"
        )
    return str(outcome.get("narrative_md") or "")


def load_report(settings: AppSettings, trade_date: date) -> dict[str, Any] | None:
    """读取指定日期的日报（含「今日要点」叙述记录，没有就是 None）。"""
    from app.db import fetch_one

    row = fetch_one(
        text(
            """
            SELECT trade_date, content_json, content_md, created_at,
                   narrative_md, narrative_json, narrative_at
            FROM daily_reports WHERE trade_date = :day
            """
        ),
        {"day": trade_date},
    )
    if row is None:
        return None
    parsed: Any = None
    if row.get("content_json"):
        try:
            parsed = json.loads(row["content_json"])
        except json.JSONDecodeError:
            parsed = None
    narrative: Any = None
    if row.get("narrative_json"):
        try:
            narrative = json.loads(row["narrative_json"])
        except json.JSONDecodeError:
            narrative = None
    return {
        "trade_date": row["trade_date"],
        "content_md": row.get("content_md") or "",
        "content": parsed,
        "created_at": row.get("created_at"),
        "narrative_md": row.get("narrative_md") or "",
        "narrative": narrative,
        "narrative_at": row.get("narrative_at"),
    }


def list_reports(settings: AppSettings, limit: int = 60) -> list[dict[str, Any]]:
    """日报历史列表（不含正文，节省内存）。"""
    from app.db import read_df

    frame = read_df(
        text(
            """
            SELECT trade_date, created_at, length(content_md) AS size,
                   (narrative_md IS NOT NULL AND length(narrative_md) > 0) AS has_narrative
            FROM daily_reports ORDER BY trade_date DESC LIMIT :limit
            """
        ),
        {"limit": limit},
    )
    return frame.to_dict("records") if not frame.empty else []


# ---------------------------------------------------------------------------
# 每日流水线
# ---------------------------------------------------------------------------


def run_daily_pipeline(
    settings: AppSettings,
    *,
    with_sync: bool = True,
    trade_date: date | None = None,
    only: str | None = None,
) -> dict[str, Any]:
    """收盘后完整流水线：增量同步 -> 市场温度 -> 信号 -> 日报。

    任何一步失败都不会阻断后续步骤（同步失败仍可基于已有数据出日报），
    保证「定时任务不会因为单个环节出错而整天空转」。
    """
    result: dict[str, Any] = {"sync": None, "score": None, "signals": [], "report_date": None, "errors": []}

    if with_sync:
        try:
            from app.data.sync import sync_watchlist

            result["sync"] = sync_watchlist(settings, only=only, register=True)
        except Exception as exc:  # noqa: BLE001
            logger.exception("增量同步失败，继续生成评分与日报")
            result["errors"].append(f"同步失败：{type(exc).__name__}: {exc}")

        # 刷新 universe 的股票统计（ret_*/周期位置）：选股粗筛层的数据源。
        # 不加这一步，统计就停在最后一次 rebuild 的日子——滞后一天的 ret_1y
        # 平均差 2.75 个百分点（窗口滚动效应），且**不刷新就无限累积**。
        # 只在真有新日线时才跑（bars 没变重算是白跑 3 分钟）；失败不阻断管道。
        sync_report = result.get("sync")
        written = (
            sum(int(getattr(r, "written", 0) or 0) for r in getattr(sync_report, "results", []) or [])
            if sync_report is not None
            else 0
        )
        if written > 0:
            try:
                from app.data.universe import sync_stock_universe_from_bars

                sync_stock_universe_from_bars(settings)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"universe 股票统计刷新失败，继续后续步骤：{exc}")
                result["errors"].append(f"universe 刷新失败：{type(exc).__name__}: {exc}")

    try:
        market = compute_market_score(settings, trade_date=trade_date, persist=True)
        result["score"] = market
    except Exception as exc:  # noqa: BLE001
        logger.exception("市场评分失败")
        result["errors"].append(f"评分失败：{type(exc).__name__}: {exc}")
        market = None

    try:
        result["signals"] = generate_signals(
            settings,
            trade_date=market.trade_date if market else trade_date,
            persist=True,
            market=market,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("信号生成失败")
        result["errors"].append(f"信号失败：{type(exc).__name__}: {exc}")

    try:
        report = build_daily_report(
            settings,
            trade_date=market.trade_date if market else trade_date,
            sync_report=result["sync"],
            market=market,
        )
        result["report_date"] = report.trade_date
        result["report"] = report
    except Exception as exc:  # noqa: BLE001
        logger.exception("日报生成失败")
        result["errors"].append(f"日报失败：{type(exc).__name__}: {exc}")

    return result
