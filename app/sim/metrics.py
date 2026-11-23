"""模拟仓绩效统计与多策略对比。

指标口径（写清楚，避免自己骗自己）
----------------------------------
* **年化收益**：几何年化，按 244 个交易日/年折算。
  样本不足 60 个交易日时**不给年化**（返回 None），
  因为把 2 个月的表现年化会得到毫无意义的巨大数字。
* **最大回撤**：基于每日权益曲线 `equity/peak - 1`，取最小值。
* **夏普**：`(算术年化收益 - 无风险利率) / 年化波动`，无风险利率默认 2%。
  分子是**日收益均值的年化**（算术口径），与分母（日收益标准差的年化）
  同口径；样本不足同样返回 None。
  ⚠️ 早先这里用几何 CAGR 当分子，与算术标准差不匹配，会系统性低估夏普
  甚至**反号**（实测四只基金反号，且筛选器有「夏普<0 扣 8 分」的硬阈值，
  反号会把候选排序弄反）。正确口径的全库唯一实现见
  `app/analysis/prices.py::compute_metrics`（M-1）。
* **卡玛比率**：年化收益 / |最大回撤|，衡量"每承受 1% 回撤换来多少收益"。
* **胜率**：**按平仓交易**统计（卖出且有已实现盈亏），不是按天。
  也单独给出"盈利天数占比"，两者含义不同，不要混。
* **换手率**：年化双边换手 = 总成交额 / 平均权益 / 年数。
* **费用占比**：总费用 / 初始资金，直接说明成本吃掉了多少。
* **按信号归因**（F10-3）：`signal_tag_breakdown()` 按 signal_tag 分组输出
  样本数 / 胜率 / 平均盈亏 / 盈亏因子；样本 < 10 标注「样本不足，未计入结论」，
  未识别标签单列 `unknown`，不静默丢弃（诚实标注 + 未知 fail-closed）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from app.utils.numbers import TRADING_DAYS_PER_YEAR

#: 无风险利率（夏普用）
RISK_FREE_RATE = 0.02
#: 样本不足这么多交易日时不给年化与夏普（避免把短期表现年化成假象）
MIN_DAYS_FOR_ANNUALIZED = 60

#: 双口径说明（ADR-5）。前端把这两句原样显示在 Segmented 下方，不做二次解释。
BASIS_NOTE = (
    "含分红口径 = 权益法：现金 + 持仓市值，场外基金的现金分红已入账；"
    "单位净值口径 = 把现金分红从权益中剔除后重算，等价于所持标的的单位净值涨幅（看策略本身）。"
    "ETF / 股票走前复权价，分红已内含在价格里，两口径数值相同。"
)
BASIS_UNAVAILABLE_NOTE = (
    "该账户没有逐日分红入账记录（迁移 020 之前的历史行需跑 "
    "`python scripts/backfill_sim_dividends.py` 回填），暂不提供单位净值口径——"
    "只有分红总额是算不准回撤与夏普的，所以不伪造。"
)


@dataclass
class SeriesStats:
    """一条权益（或单位净值）序列上的收益类指标。

    抽成独立结构是为了**两个口径共用同一套公式**：ADR-5 的双口径只允许
    起点序列不同（权益 vs 权益−累计分红），MDD / 波动 / 夏普 / 卡玛的算法
    必须逐位一致，否则两个数字没法对比。
    """

    total_return: float = 0.0
    annual_return: float | None = None
    max_drawdown: float = 0.0
    volatility: float | None = None
    sharpe: float | None = None
    calmar: float | None = None
    win_days_rate: float | None = None
    nav_end: float | None = None

    def to_dict(self) -> dict[str, float | None]:
        def r(value: float | None, digits: int = 4) -> float | None:
            return None if value is None else round(float(value), digits)

        return {
            "total_return": r(self.total_return),
            "annual_return": r(self.annual_return),
            "max_drawdown": r(self.max_drawdown),
            "volatility": r(self.volatility),
            "sharpe": r(self.sharpe, 3),
            "calmar": r(self.calmar, 3),
            "win_days_rate": r(self.win_days_rate),
            "nav_end": r(self.nav_end, 6),
        }


def _series_stats(series: pd.Series, *, base: float, days: int) -> SeriesStats:
    """对一条已排序的权益序列算收益类指标（双口径唯一实现）。"""
    stats = SeriesStats()
    if series is None or series.empty:
        return stats
    last = float(series.iloc[-1])
    if base > 0:
        stats.total_return = last / base - 1.0
        stats.nav_end = last / base

    peak = series.cummax()
    drawdown = series / peak - 1.0
    stats.max_drawdown = float(drawdown.min()) if len(drawdown) else 0.0

    returns = series.pct_change().dropna()
    if len(returns) >= 2:
        daily_std = float(returns.std(ddof=1))
        stats.volatility = daily_std * np.sqrt(TRADING_DAYS_PER_YEAR)
        stats.win_days_rate = float((returns > 0).mean())

    if days >= MIN_DAYS_FOR_ANNUALIZED and base > 0 and last > 0:
        years = days / TRADING_DAYS_PER_YEAR
        stats.annual_return = (last / base) ** (1.0 / years) - 1.0
        if stats.volatility and stats.volatility > 1e-9:
            # M-1：夏普分子用**算术**日收益均值年化（与分母同口径）。
            excess_daily = float(returns.mean()) - RISK_FREE_RATE / TRADING_DAYS_PER_YEAR
            stats.sharpe = excess_daily * TRADING_DAYS_PER_YEAR / stats.volatility
        if stats.max_drawdown < -1e-9:
            stats.calmar = stats.annual_return / abs(stats.max_drawdown)
    return stats


@dataclass
class PerformanceMetrics:
    """一段模拟仓表现的完整指标。

    收益类指标默认是**含分红口径**（权益法）；`unit_nav` 给出同一账户的
    单位净值口径（权益 − 累计现金分红），供 ADR-5 双口径切换使用。
    成本 / 换手 / 胜率来自成交记录，**不随口径变化**，只有一套。
    """

    account_id: str = ""
    strategy: str = ""
    label: str = ""
    start: date | None = None
    end: date | None = None
    days: int = 0
    initial_cash: float = 0.0
    final_equity: float = 0.0
    total_return: float = 0.0
    annual_return: float | None = None
    max_drawdown: float = 0.0
    volatility: float | None = None
    sharpe: float | None = None
    calmar: float | None = None
    win_rate: float | None = None
    win_days_rate: float | None = None
    profit_factor: float | None = None
    trade_count: int = 0
    closed_trades: int = 0
    turnover: float | None = None
    total_fee: float = 0.0
    fee_ratio: float = 0.0
    final_cash: float = 0.0
    position_count: int = 0
    #: 累计现金分红入账（仅场外基金）。None = 没有分红记录（区别于 0）。
    dividend_total: float | None = None
    #: 单位净值口径（ADR-5）。None = 没有逐日分红记录，不提供该口径。
    unit_nav: dict[str, float | None] | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        def r(value: float | None, digits: int = 4) -> float | None:
            return None if value is None else round(float(value), digits)

        return {
            "account_id": self.account_id,
            "strategy": self.strategy,
            "label": self.label,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "days": self.days,
            "initial_cash": round(self.initial_cash, 2),
            "final_equity": round(self.final_equity, 2),
            "final_cash": round(self.final_cash, 2),
            "position_count": self.position_count,
            "total_return": r(self.total_return),
            "annual_return": r(self.annual_return),
            "max_drawdown": r(self.max_drawdown),
            "volatility": r(self.volatility),
            "sharpe": r(self.sharpe, 3),
            "calmar": r(self.calmar, 3),
            "win_rate": r(self.win_rate),
            "win_days_rate": r(self.win_days_rate),
            "profit_factor": r(self.profit_factor, 3),
            "trade_count": self.trade_count,
            "closed_trades": self.closed_trades,
            "turnover": r(self.turnover, 3),
            "total_fee": round(self.total_fee, 2),
            "fee_ratio": r(self.fee_ratio, 5),
            # ---- ADR-5 双口径 ----
            "dividend_total": r(self.dividend_total, 2),
            "unit_nav": self.unit_nav,
            "basis_note": BASIS_NOTE if self.unit_nav is not None else BASIS_UNAVAILABLE_NOTE,
            "notes": self.notes,
        }


def compute_metrics(
    *,
    account_id: str,
    strategy: str,
    label: str = "",
    equity_curve: pd.DataFrame,
    trades: pd.DataFrame | None = None,
    initial_cash: float = 0.0,
    final_cash: float = 0.0,
    position_count: int = 0,
    dividends: Sequence[float] | pd.Series | None = None,
) -> PerformanceMetrics:
    """从权益曲线与成交流水计算绩效指标。

    Args:
        equity_curve: 需含 trade_date / equity 两列，按日期升序。
        trades: 需含 trade_date / side / amount / pnl / total_fee 列，可为空。
        dividends: **逐日现金分红入账**，长度与 `equity_curve` 一致。
            None = 没有这份记录（迁移 020 之前的历史行），此时**不提供**
            单位净值口径，并在 notes / basis_note 里说清原因——只有分红总额
            是算不准回撤/夏普的，不能拿一个总数去近似逐日曲线。
    """
    metrics = PerformanceMetrics(
        account_id=account_id,
        strategy=strategy,
        label=label,
        initial_cash=float(initial_cash),
        final_cash=float(final_cash),
        position_count=position_count,
    )
    if equity_curve is None or equity_curve.empty:
        metrics.notes.append("没有净值曲线，无法计算指标")
        return metrics

    curve = equity_curve.copy()
    curve["trade_date"] = pd.to_datetime(curve["trade_date"])
    curve = curve.sort_values("trade_date").reset_index(drop=True)
    equity = pd.to_numeric(curve["equity"], errors="coerce").astype(float)

    metrics.start = curve["trade_date"].iloc[0].date()
    metrics.end = curve["trade_date"].iloc[-1].date()
    metrics.days = len(curve)
    metrics.final_equity = float(equity.iloc[-1])
    base = float(initial_cash) if initial_cash else float(equity.iloc[0])

    # 含分红口径（权益法）：现金 + 持仓市值，场外基金分红已现金入账
    stats = _series_stats(equity, base=base, days=metrics.days)
    metrics.total_return = stats.total_return
    metrics.max_drawdown = stats.max_drawdown
    metrics.volatility = stats.volatility
    metrics.win_days_rate = stats.win_days_rate
    metrics.annual_return = stats.annual_return
    metrics.sharpe = stats.sharpe
    metrics.calmar = stats.calmar
    if metrics.days < MIN_DAYS_FOR_ANNUALIZED:
        metrics.notes.append(
            f"样本仅 {metrics.days} 个交易日（< {MIN_DAYS_FOR_ANNUALIZED}），"
            "不计算年化与夏普——短期表现年化会严重夸大"
        )

    # ---- ADR-5：单位净值口径（权益 − 累计现金分红） ----
    if dividends is not None:
        div = pd.to_numeric(pd.Series(list(dividends)), errors="coerce").fillna(0.0)
        if len(div) != metrics.days:
            # 序列长度不符说明调用方拼错了；宁可不给，也不截断/补零
            metrics.notes.append(
                f"分红序列长度 {len(div)} 与净值曲线 {metrics.days} 不一致，无法计算单位净值口径"
            )
        else:
            metrics.dividend_total = float(div.sum())
            price_only = equity - div.cumsum()
            metrics.unit_nav = _series_stats(price_only, base=base, days=metrics.days).to_dict()

    # 交易统计
    if trades is not None and not trades.empty:
        frame = trades.copy()
        metrics.trade_count = len(frame)
        if "total_fee" in frame.columns:
            metrics.total_fee = float(pd.to_numeric(frame["total_fee"], errors="coerce").fillna(0).sum())
        metrics.fee_ratio = metrics.total_fee / base if base > 0 else 0.0

        if "amount" in frame.columns and base > 0 and metrics.days > 0:
            gross = float(pd.to_numeric(frame["amount"], errors="coerce").fillna(0).sum())
            avg_equity = float(equity.mean()) or base
            years = metrics.days / TRADING_DAYS_PER_YEAR
            metrics.turnover = gross / avg_equity / years if years > 0 else None

        closed = frame[frame["side"] == "sell"] if "side" in frame.columns else frame.iloc[0:0]
        if "pnl" in closed.columns:
            pnl = pd.to_numeric(closed["pnl"], errors="coerce").dropna()
            metrics.closed_trades = len(pnl)
            if len(pnl):
                metrics.win_rate = float((pnl > 0).mean())
                wins = float(pnl[pnl > 0].sum())
                losses = float(-pnl[pnl < 0].sum())
                if losses > 1e-9:
                    metrics.profit_factor = wins / losses
                elif wins > 0:
                    metrics.profit_factor = float("inf")
    return metrics


def summarize_account(settings: Any, account_id: str) -> PerformanceMetrics | None:
    """从库里读取某个模拟仓的净值与成交，算出指标。"""
    from sqlalchemy import text

    from app.db import read_df

    equity = _load_equity(account_id)
    if equity.empty:
        return None
    trades = read_df(
        text(
            """
            SELECT trade_date, code, side, price, shares, amount, total_fee, pnl, reason
            FROM sim_trade WHERE account_id = :aid ORDER BY trade_date, id
            """
        ),
        {"aid": account_id},
    )
    account = read_df(
        text("SELECT name, strategy, initial_cash, cash FROM sim_account WHERE id = :aid"),
        {"aid": account_id},
    )
    initial = float(account.iloc[0]["initial_cash"]) if not account.empty else 0.0
    final_cash = float(account.iloc[0]["cash"]) if not account.empty else 0.0
    label = str(account.iloc[0]["name"]) if not account.empty else account_id
    strategy = str(account.iloc[0]["strategy"]) if not account.empty else ""

    # 020 之前的库没有 dividend_credited 列 → None（不提供单位净值口径），
    # 不能拿 0 冒充"没有分红"：那会让单位净值口径等于含分红口径，看起来像
    # "两个口径一样"，而实际上是把分红当成了不存在。
    dividends = equity["dividend_credited"] if "dividend_credited" in equity.columns else None

    return compute_metrics(
        account_id=account_id,
        strategy=strategy,
        label=label,
        equity_curve=equity,
        trades=trades,
        initial_cash=initial,
        final_cash=final_cash,
        position_count=0,
        dividends=dividends,
    )


def _load_equity(account_id: str) -> pd.DataFrame:
    """读某账户的净值曲线；优先带 `dividend_credited`，缺列时降级（不算口径）。"""
    from sqlalchemy import text

    from app.db import read_df

    try:
        return read_df(
            text(
                """
                SELECT trade_date, equity, cash, dividend_credited FROM sim_equity
                WHERE account_id = :aid ORDER BY trade_date
                """
            ),
            {"aid": account_id},
        )
    except Exception as exc:  # noqa: BLE001 - 迁移未应用时降级，不拖垮整个模拟仓页
        logger.debug(f"[模拟仓] 读取 dividend_credited 失败，退回权益法单口径：{exc}")
        return read_df(
            text(
                """
                SELECT trade_date, equity, cash FROM sim_equity
                WHERE account_id = :aid ORDER BY trade_date
                """
            ),
            {"aid": account_id},
        )


def compare_accounts(settings: Any) -> list[PerformanceMetrics]:
    """所有模拟仓的对比（按总收益降序）。"""
    from sqlalchemy import text

    from app.db import read_df

    # 生产看板只列 production：实验臂（038 的 kind='experiment'）不参与生产对比，
    # 否则一个实验跑 20 个臂就会把「我的持仓表现」挤出前三名。
    accounts = read_df(
        text(
            """
            SELECT id FROM sim_account
            WHERE status <> 'closed'
              AND COALESCE(kind, 'production') = 'production'
            ORDER BY id
            """
        )
    )
    out: list[PerformanceMetrics] = []
    for row in accounts.to_dict("records"):
        metrics = summarize_account(settings, str(row["id"]))
        if metrics is not None:
            out.append(metrics)
    out.sort(key=lambda m: m.total_return, reverse=True)
    return out


def format_comparison(metrics: Sequence[PerformanceMetrics]) -> str:
    """把对比结果排版成等宽表格（CLI 用）。"""
    if not metrics:
        return "没有可对比的模拟仓。先运行 python -m app.cli sim init && python -m app.cli sim run"

    header = (
        f"{'账户':16s} {'策略':14s} {'总收益':>9s} {'年化':>9s} {'回撤':>9s} "
        f"{'夏普':>7s} {'卡玛':>7s} {'胜率':>7s} {'换手':>8s} {'费用占比':>9s} {'交易':>5s}"
    )
    lines = [header, "-" * len(header)]

    def pct(value: float | None, digits: int = 1) -> str:
        return "  —  " if value is None else f"{value * 100:.{digits}f}%"

    def num(value: float | None, digits: int = 2) -> str:
        if value is None:
            return "  —  "
        if value == float("inf"):
            return "  ∞  "
        return f"{value:.{digits}f}"

    for m in metrics:
        lines.append(
            f"{m.account_id[:16]:16s} {m.strategy[:14]:14s} {pct(m.total_return):>9s} "
            f"{pct(m.annual_return):>9s} {pct(m.max_drawdown):>9s} "
            f"{num(m.sharpe):>7s} {num(m.calmar):>7s} {pct(m.win_rate, 0):>7s} "
            f"{num(m.turnover, 2):>8s} {pct(m.fee_ratio, 2):>9s} {m.trade_count:>5d}"
        )

    # 双口径（ADR-5）：主表已经 11 列，再加列会挤成一团；单位净值口径单独一行。
    # 只有逐日分红记录齐全的账户才有这一行——没有就说明为什么，不补 0。
    with_unit = [m for m in metrics if m.unit_nav is not None]
    if with_unit:
        parts = " | ".join(
            f"{m.account_id[:16]} {pct(m.unit_nav.get('total_return'))}" for m in with_unit
        )
        missing = [m.account_id for m in metrics if m.unit_nav is None]
        lines.append("")
        lines.append(f"单位净值口径（剔除现金分红）：{parts}")
        if missing:
            lines.append(
                f"未提供该口径：{', '.join(missing)}（没有逐日分红记录；"
                "跑 scripts/backfill_sim_dividends.py 回填）"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 按信号标签归因（F10-3）
# ---------------------------------------------------------------------------

#: 已知的信号标签（从 `sim_trade.reason` 解析，或读显式 `signal_tag` 字段）。
#: "等"：后续可按需扩充；`parse_signal_tag` 未识别的一律归到 ``unknown``。
SIGNAL_TAGS: tuple[str, ...] = (
    "pullback",
    "breakout",
    "momentum",
    "mean_reversion",
)

#: reason 文本里的中英文别名（小写子串匹配）。命中多个时按 `SIGNAL_TAGS` 顺序取首个。
_TAG_ALIASES: dict[str, tuple[str, ...]] = {
    "pullback": ("pullback", "回调", "回踩", "逢低"),
    "breakout": ("breakout", "突破", "上破"),
    "momentum": ("momentum", "动量", "趋势跟随", "追涨"),
    "mean_reversion": ("mean_reversion", "mean reversion", "均值回归", "均值回复", "反转"),
}

#: 未识别标签的桶名（未知 fail-closed：单列，不静默并入其它组）。
UNKNOWN_SIGNAL_TAG = "unknown"

#: 样本少于此数标注「样本不足，未计入结论」。
MIN_SIGNAL_SAMPLES = 10


def parse_signal_tag(reason: str | None) -> str:
    """从 `sim_trade.reason` 文本解析 signal_tag（纯函数）。

    只做**子串匹配**：命中任一别名即返回对应标准标签；都没命中返回
    ``"unknown"``（未知 fail-closed，绝不猜一个看似合理的标签）。
    """
    if not reason:
        return UNKNOWN_SIGNAL_TAG
    text = str(reason).lower()
    for tag in SIGNAL_TAGS:
        if any(alias in text for alias in _TAG_ALIASES[tag]):
            return tag
    return UNKNOWN_SIGNAL_TAG


def _signal_tag_of(row: dict[str, Any]) -> str:
    """优先读显式 `signal_tag` 字段，缺省再从 `reason` 文本解析。"""
    explicit = row.get("signal_tag")
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip().lower()
    return parse_signal_tag(row.get("reason"))


def signal_tag_breakdown(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 signal_tag 分组的盈亏 / 胜率报表（F10-3，**纯函数**）。

    Args:
        rows: `sim_trade` 成交流水 dict 列表。每行可含 `reason` 文本，
            也可直接带显式 `signal_tag` 字段（显式优先）；`pnl` 非空的行
            视为一笔**已实现盈亏样本**（买入行 `pnl=None`，自动排除）。

    Returns:
        每个分组一个 dict，按 signal_tag 字典序排列：
          * ``signal_tag``：标签；
          * ``count``（样本数）：该组**已实现盈亏样本**数（pnl 非空且有限）；
          * ``total_trades``：该组全部流水条数（含买入等无 pnl 的行）；
          * ``win_rate``：盈利样本 / 样本数；无样本为 None；
          * ``avg_return``：平均每笔已实现盈亏（**金额/元**，sim_trade
            没有独立收益率列，故用 pnl 金额）；无样本为 None；
          * ``profit_factor``：总盈利 / 总亏损；无亏损但有盈利为 inf，
            无样本为 None；
          * ``sufficient``：样本数是否 >= ``MIN_SIGNAL_SAMPLES``；
          * ``note``：样本不足时写「样本不足，未计入结论」，
            ``unknown`` 桶额外注明「标签未知，单列不并入结论」。

    诚实标注：样本 < 10 的分组**仍输出全部分组数字**但标注「样本不足，
    未计入结论」，避免把小样本噪声当成策略结论；未知标签单列，不丢弃。
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows or []:
        tag = _signal_tag_of(row)
        groups.setdefault(tag, []).append(row)

    out: list[dict[str, Any]] = []
    for tag in sorted(groups):
        group = groups[tag]
        pnls: list[float] = []
        for row in group:
            raw = row.get("pnl")
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue  # 无效样本：fail-closed，不静默当成 0 计入
            if np.isfinite(value):
                pnls.append(value)

        count = len(pnls)
        wins = sum(1 for p in pnls if p > 0)
        gross_win = sum(p for p in pnls if p > 0)
        gross_loss = -sum(p for p in pnls if p < 0)

        win_rate = wins / count if count else None
        avg_return = sum(pnls) / count if count else None
        if not count:
            profit_factor = None
        elif gross_loss > 1e-9:
            profit_factor = gross_win / gross_loss
        elif gross_win > 1e-9:
            profit_factor = float("inf")
        else:
            profit_factor = None

        notes: list[str] = []
        if count < MIN_SIGNAL_SAMPLES:
            notes.append("样本不足，未计入结论")
        if tag == UNKNOWN_SIGNAL_TAG:
            notes.append("标签未知，单列不并入结论")
        out.append(
            {
                "signal_tag": tag,
                "count": count,
                "total_trades": len(group),
                "win_rate": win_rate,
                "avg_return": avg_return,
                "profit_factor": profit_factor,
                "sufficient": count >= MIN_SIGNAL_SAMPLES,
                "note": "；".join(notes),
            }
        )
    return out


__all__ = [
    "TRADING_DAYS_PER_YEAR",
    "RISK_FREE_RATE",
    "MIN_DAYS_FOR_ANNUALIZED",
    "PerformanceMetrics",
    "compute_metrics",
    "summarize_account",
    "compare_accounts",
    "format_comparison",
    "SIGNAL_TAGS",
    "UNKNOWN_SIGNAL_TAG",
    "MIN_SIGNAL_SAMPLES",
    "parse_signal_tag",
    "signal_tag_breakdown",
]
