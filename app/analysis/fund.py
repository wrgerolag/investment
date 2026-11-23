"""基金模块：净值、指标、4433 筛选、定投/网格回测、与股票组合的仓位联动。

4433 法则
---------
1. 近 1 年收益率排名在同类前 40%
2. 近 2 年收益率排名在同类前 33%
3. 近 3 年收益率排名在同类前 33%
4. 近 6 个月收益率排名在同类前 33%

个人自用的现实约束：候选池往往只有十几只基金，排名样本太小、统计意义有限。
因此本实现**同时输出两项**：
* `pass_4433`：四个条件在**当前候选池内**是否满足（池子小于 10 只时直接判 False）；
* `reasons`：逐条写明每个窗口的池内排名/分位，以及样本是否过小、成立时间是否够长。
既给出可执行的筛选结果，又不用虚假的精确排名误导决策。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.analysis.prices import RISK_FREE_RATE, TRADING_DAYS_PER_YEAR, get_instrument_name
from app.config import AppSettings, normalize_code
from app.data import fund_rank
from app.db import get_engine, read_df, transaction, upsert
from app.models import instruments
from app.schemas import BacktestResult, FundScreeningRow

#: 4433 各窗口：字段名 -> (月数, 排名分位上限, 说明)
WINDOWS_4433: dict[str, tuple[int, float, str]] = {
    "return_1y": (12, 0.40, "近 1 年前 40%"),
    "return_2y": (24, 0.33, "近 2 年前 33%"),
    "return_3y": (36, 0.33, "近 3 年前 33%"),
    "return_6m": (6, 0.33, "近 6 个月前 33%"),
}

#: 判定排名是否有意义的最小候选池规模
MIN_POOL_SIZE = 10


# ---------------------------------------------------------------------------
# 净值数据
# ---------------------------------------------------------------------------


def load_nav_series(
    settings: AppSettings,
    code: str,
    *,
    days: int | None = None,
    total_return: bool = True,
) -> pd.Series:
    """读取基金净值序列（索引为日期，升序）。

    Args:
        settings: 应用配置。
        code: 基金代码。
        days: 只取最近 N 个自然日。
        total_return: **默认 True**，返回"含分红再投资"的**累计收益指数**；
            传 False 则返回**单位净值**本身（申赎计价用）。

    为什么要区分（这是一个真实的数据错误，不是洁癖）
    --------------------------------------------------
    单位净值在**除息日会下跌**，但那不是亏损——钱以现金分红发出去了。
    直接用单位净值算收益，会把分红当成亏损，**系统性低估**分红基金的收益。

    实测（本公司真实数据，全区间累计）：

        ============  ==============  ==========  ==========
        基金           复利日增长率    单位净值     累计净值
        ============  ==============  ==========  ==========
        008163         +96.96%         +7.31%      +78.41%
        009267         +22.81%         −0.30%      +19.82%
        161725         +20.90%        −53.33%      +33.98%
        110020         +27.42%        +25.91%      +25.91%
        ============  ==============  ==========  ==========

    110020（不分红）三个口径一致；008163/009267/161725（分红）用单位净值
    分别低估了 **90 / 23 / 74 个百分点**。而 009267 与 008163 正是用户
    持仓里占比最大（65%）与第二大（17.9%）的基金——**结论会直接被带偏**。

    为什么不用累计净值（acc_nav）：
        份额拆分/基金转换会重置累计净值，它并不是一个可靠的收益序列。
        （实测 000411 的累计净值增幅低于单位净值，就是被重置过。）
        含分红再投资的收益指数只能由**日增长率复利**构造。

    存档单位说明：
        库里 `daily_return` 按**百分数**存（`16.73` 表示 +16.73%），
        见 `models.py` 的列注释。这里读取时除以 100 统一成小数。
        少数日期 daily_return 缺失时，退回用单位净值算该日涨跌
        （除息日会因此少算那一次分红，但只影响个别日，不会放大）。
    """
    code = normalize_code(code)
    sql = "SELECT nav_date, unit_nav, daily_return FROM fund_nav WHERE code = :code"
    params: dict[str, Any] = {"code": code}
    if days:
        params["start"] = date.today() - timedelta(days=days)
        sql += " AND nav_date >= :start"
    sql += " ORDER BY nav_date"
    frame = read_df(text(sql), params)
    if frame.empty:
        return pd.Series(dtype=float)

    nav = pd.to_numeric(frame["unit_nav"], errors="coerce")
    index = pd.to_datetime(frame["nav_date"])

    if not total_return:
        series = pd.Series(nav.values, index=index).dropna()
        return series[series > 0]

    # --- 构造含分红再投资的收益指数 ---
    growth = pd.to_numeric(frame["daily_return"], errors="coerce")
    # 缺失的日子用净值自算（首日必然缺失）
    derived = nav.pct_change() * 100.0
    growth = growth.where(growth.notna(), derived)

    # 存的是百分数 -> 转小数。用 1.0 作为阈值：基金单日涨跌不可能超过 100%，
    # 所以 |值| > 1 一定是百分数口径（防御历史上可能混入的小数口径数据）。
    growth = growth / 100.0
    growth = growth.fillna(0.0).clip(lower=-0.99)  # 单日跌幅不会到 -100%

    # 由日增长率复利成指数（起点 1.0）
    index_values = (1.0 + growth).cumprod()
    series = pd.Series(index_values.values, index=index)
    return series[series > 0]


#: 年化收益/夏普的**最少样本天数**。
#:
#: 为什么必须有这个门槛（这是一个真实的数据错误）：
#:   把真实净值序列截成 5 条去算年化，`(末/首)^(244/5)-1` 会输出
#:   **+74,754,175%** 这种数字；截成 70 条也会输出 +531%。
#:   刚成立不久的新基金正好就是这种情况（库里大量 2024 年后成立的基金），
#:   看板与 CLI 会直接把这种数字展示给用户。
#:   样本不足时应当明确说"数据不足"，而不是给一个看起来精确的荒谬值。
#: 与 `app/sim/metrics.py::MIN_DAYS_FOR_ANNUALIZED` 保持一致（同为 60）。
MIN_DAYS_FOR_ANNUALIZED: int = 60


def fund_metrics(series: pd.Series) -> dict[str, Any]:
    """由净值序列算风险收益指标（纯函数，可单测）。

    Note:
        样本不足 `MIN_DAYS_FOR_ANNUALIZED` 时，`annual_return` 与 `sharpe`
        返回 **None**（而不是 0，也不是照常年化）——调用方必须处理 None。
        `total_return`、`max_drawdown`、`volatility` 仍然给出（它们不需要年化）。
    """
    if series is None or len(series) < 5:
        return {
            "days": 0, "total_return": 0.0, "annual_return": None,
            "max_drawdown": 0.0, "volatility": 0.0, "sharpe": None,
            "start_date": None, "end_date": None,
        }

    series = series.astype(float)
    values = series.values
    n = len(values)
    total_return = float(values[-1] / values[0] - 1.0)
    years = n / TRADING_DAYS_PER_YEAR

    enough = n >= MIN_DAYS_FOR_ANNUALIZED
    # 样本不足就不年化——宁可给 None（界面显示"数据不足"），
    # 也不要给一个会把用户吓到或骗到的荒谬年化值。
    annual_return = (
        float((values[-1] / values[0]) ** (1 / years) - 1)
        if enough and years > 0 and values[0] > 0
        else None
    )

    returns = series.pct_change().dropna()
    volatility = (
        float(returns.std(ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR))
        if len(returns) > 1
        else 0.0
    )
    # 夏普用**算术日收益均值**年化后减无风险利率，再除以年化波动。
    # 早先用几何 CAGR 当分子，会与算术标准差口径不匹配，
    # 系统性低估夏普、甚至**反号**（实测 000001/000300/110022/011609 四只反号），
    # 而筛选器里有 `<0 扣 8 分` 的硬阈值，反号会直接把候选排序弄反。
    if enough and volatility > 0:
        excess_daily = float(returns.mean()) - RISK_FREE_RATE / TRADING_DAYS_PER_YEAR
        sharpe = float(excess_daily * TRADING_DAYS_PER_YEAR / volatility)
    else:
        sharpe = None

    running_max = series.cummax()
    drawdown = series / running_max - 1.0
    # 统一符号：负数（0 ~ -1），与 sim/metrics、screener 阈值一致。
    max_drawdown = float(drawdown.min())

    return {
        "days": int(n),
        "total_return": round(total_return, 6),
        "annual_return": round(annual_return, 6) if annual_return is not None else None,
        "max_drawdown": round(max_drawdown, 6),
        "volatility": round(volatility, 6),
        "sharpe": round(sharpe, 4) if sharpe is not None else None,
        "start_date": series.index[0].date(),
        "end_date": series.index[-1].date(),
    }


def window_return(series: pd.Series, months: int) -> float | None:
    """近 N 个月的收益率；成立时间不足时返回 None。

    L-17：早先允许"成立日比目标日晚 15 天"也算满窗口，短历史基金的
    窗口口径会漂移（例如 11.5 个月的收益被当成 12 个月）。现在严格
    要求序列起点不晚于目标日；差一天就是不足，返回 None。
    """
    if series is None or len(series) < 2:
        return None
    end_date = series.index[-1]
    target = end_date - pd.DateOffset(months=months)
    if series.index[0] > target:
        return None  # 基金成立时间不足
    past = series[series.index <= target]
    if past.empty:
        return None
    start_value = float(past.iloc[-1])
    if start_value <= 0:
        return None
    return float(series.iloc[-1] / start_value - 1.0)


def fund_performance(settings: AppSettings, code: str) -> FundScreeningRow:
    """单只基金的完整指标（含各窗口收益）。"""
    code = normalize_code(code)
    series = load_nav_series(settings, code)
    metrics = fund_metrics(series)
    row = FundScreeningRow(
        code=code,
        name=get_instrument_name(settings, code),
        start_date=metrics["start_date"],
        end_date=metrics["end_date"],
        days=metrics["days"],
        total_return=metrics["total_return"],
        annual_return=metrics["annual_return"],
        max_drawdown=metrics["max_drawdown"],
        volatility=metrics["volatility"],
        sharpe=metrics["sharpe"],
    )
    for attr, (months, _threshold, _label) in WINDOWS_4433.items():
        if attr == "return_6m":
            continue  # 6 个月收益不设独立字段，筛选用时现算
        value = window_return(series, months)
        setattr(row, attr, round(value, 6) if value is not None else None)
    # 近 5 年（仅展示，不参与 4433）
    five_year = window_return(series, 60)
    row.return_5y = round(five_year, 6) if five_year is not None else None
    return row


# ---------------------------------------------------------------------------
# 筛选
# ---------------------------------------------------------------------------


def _passes_4433(*, evaluable: int, passed: int, pool_size: int) -> bool:
    """经典 4433 的通过条件（L-16）。

    要求**全部 4 个窗口**都可判定（近 6 月/1 年/2 年/3 年）且全部达标，
    同时候选池足够大。早先只要求 >=3 个窗口，2 年历史的新基金也能通过，
    等于把"没有 3 年记录"当成了优点。
    """
    return (
        evaluable >= len(WINDOWS_4433)
        and passed == evaluable
        and pool_size >= MIN_POOL_SIZE
    )


def _passes_4433_peer(*, evaluable: int, passed: int) -> bool:
    """全市场同类口径下的 4433。

    **刻意不检查 `MIN_POOL_SIZE`**：那个门槛存在的理由是"池内分位分母太小，
    8 只里的前 40% 没有意义"。同类口径的分母是全市场同类（通常数百只），
    自选池大小与分位无关 —— 再拿它当否决条件就是张冠李戴。
    样本是否够，改由每个窗口的 `total >= min_peer_total` 单独把关。
    """
    return evaluable >= len(WINDOWS_4433) and passed == evaluable


#: 4433 窗口 -> `FundScreeningRow` 上的排名字段。6m 没有独立字段（只参与判定）。
#:
#: key 必须与 `WINDOWS_4433` 的 key 一致，否则 `_RANK_FIELDS.get(attr)`
#: 静默返回 None —— 排名不会显示，但程序不报错。
_RANK_FIELDS: dict[str, str] = {"return_1y": "rank_1y", "return_2y": "rank_2y", "return_3y": "rank_3y"}


def _load_peer_ranks_safe(
    settings: AppSettings, codes: list[str], *, max_age_days: int | None = None
) -> dict[str, fund_rank.FundPeerRank]:
    """读同类排名缓存，**任何异常都降级为空字典**。

    这是外部数据源的边界：一次网络抖动、一张表缺失、一条脏 JSON，
    都不该让整个日报/页面崩掉。拿不到就当"没有"，由调用方逐行标注 unknown，
    绝不静默退化成池内结论。`max_age_days` 可透传（用于探测过期行）。
    """
    try:
        return fund_rank.load_peer_ranks(settings, codes, max_age_days=max_age_days)
    except Exception as exc:  # pragma: no cover - load 内部已吞异常，这里是最后一道
        logger.warning(f"读取同类排名失败，返回空字典：{type(exc).__name__}: {exc}")
        return {}


def _peer_fallback_reason(settings: AppSettings) -> str:
    """降到池内口径时，必须写清楚**为什么**。"""
    reason = fund_rank.unavailable_reason(settings)
    if reason:
        return reason
    return (
        "同类排名缓存缺失或已过期"
        "（配置了密钥但没取过数，执行 afc fund rank 更新）"
    )


def _apply_peer_4433(
    settings: AppSettings,
    rows: list[FundScreeningRow],
    peer_ranks: dict[str, fund_rank.FundPeerRank],
    pool_size: int,
) -> None:
    """用**全市场同类排名**判定 4433（同花顺口径）。

    **逐行**判定：只有该 code 确实取到 `FundPeerRank` 的行才标 `peer_market`；
    没取到（或净值记录太短）的行标 `unknown`，首条理由写明"未做 4433 判定"。
    绝不把缺排名的行伪装成池内近似——池内分位与同类分位不可互换，
    缓存过期时静默退化成 pool 正是 H-4 的病根。
    """
    min_total = settings.data_sources.hithink.min_peer_total
    fallback = _peer_fallback_reason(settings)

    for row in rows:
        rank = peer_ranks.get(row.code)
        if rank is None:
            row.rank_scope = "unknown"
            row.rank_as_of = None
            row.pass_4433 = False
            row.reasons = [
                "无可用同类排名，未做 4433 判定",
                f"候选池 {pool_size} 只；全市场同类口径未覆盖该基金",
                fallback,
            ]
            continue

        if row.days < 20:
            # 有排名但净值太短，同样没做判定：不能标 peer_market（误导），
            # 也不标 pool（没有可比池内分位）。
            row.rank_scope = "unknown"
            row.rank_as_of = None
            row.pass_4433 = False
            row.reasons = [
                "净值记录不足，未做 4433 判定",
                f"候选池 {pool_size} 只；净值记录仅 {row.days} 条，数据不足",
            ]
            continue

        row.rank_scope = "peer_market"
        # M-12：优先展示排名数据截止日，上游没给时回退抓取日
        row.rank_as_of = rank.data_as_of or rank.as_of
        reasons: list[str] = [
            f"候选池 {pool_size} 只",
            f"排名口径：全市场同类（数据日期 {row.rank_as_of:%Y-%m-%d}）",
        ]
        passed = 0
        evaluable = 0
        windows_detail: list[dict[str, Any]] = []
        for attr, (_months, threshold, label) in WINDOWS_4433.items():
            window = rank.window(attr)
            if window is None or window.rank is None or window.total is None:
                reasons.append(f"{label}：同类排名缺失，无法判定")
                windows_detail.append({
                    "label": label, "months": _months, "threshold": threshold,
                    "rank": None, "total": None, "percentile": None,
                    "ok": None, "status": "missing",
                })
                continue
            if window.total < min_total:
                # 分母太小（细分品类只有十几只）时，一个漂亮的分位说明不了什么
                reasons.append(
                    f"{label}：同类样本仅 {window.total} 只（少于 {min_total}），不据此判定"
                )
                windows_detail.append({
                    "label": label, "months": _months, "threshold": threshold,
                    "rank": window.rank, "total": window.total,
                    "percentile": window.percentile, "ok": None, "status": "small_sample",
                })
                continue
            evaluable += 1
            percentile = window.percentile or 1.0
            ok = percentile <= threshold
            passed += 1 if ok else 0
            field_name = _RANK_FIELDS.get(attr)
            if field_name:
                setattr(row, field_name, window.rank)
                setattr(row, field_name.replace("rank_", "rank_total_"), window.total)
            reasons.append(f"{label}：{window.describe()}" + ("达标" if ok else "未达标"))
            windows_detail.append({
                "label": label, "months": _months, "threshold": threshold,
                "rank": window.rank, "total": window.total,
                "percentile": round(float(percentile), 4), "ok": bool(ok),
                "status": "pass" if ok else "fail",
            })

        row.pass_4433 = _passes_4433_peer(evaluable=evaluable, passed=passed)
        row.rank_windows = windows_detail
        if evaluable < len(WINDOWS_4433):
            reasons.append(
                f"→ 可判定窗口 {evaluable}/{len(WINDOWS_4433)} 个，"
                "经典 4433 要求全部窗口可判定，不予通过"
            )
        row.reasons = reasons


def _apply_pool_4433(
    rows: list[FundScreeningRow],
    window_returns: dict[str, dict[str, float | None]],
    pool_size: int,
    *,
    fallback: str,
) -> None:
    """降级口径：只在自选池内排名。

    这是**近似**，不是 4433 的原意。所有行的 `rank_scope` 都是 `pool`，
    且首条 reason 必须说明为什么没用上全市场同类排名。
    """
    for row in rows:
        reasons: list[str] = [
            f"候选池 {pool_size} 只"
            + ("" if pool_size >= MIN_POOL_SIZE else f"（少于 {MIN_POOL_SIZE} 只，排名统计意义有限）"),
            f"降级为池内排名：{fallback}",
        ]
        passed = 0
        evaluable = 0
        if row.days < 20:
            row.pass_4433 = False
            row.reasons = reasons + [f"净值记录仅 {row.days} 条，数据不足，无法筛选"]
            continue

        for attr, (_months, threshold, label) in WINDOWS_4433.items():
            value = window_returns.get(row.code, {}).get(attr)
            if value is None:
                reasons.append(f"{label}：成立时间不足，无法判定")
                continue
            peers = [
                other_value
                for other_code, values in window_returns.items()
                if other_code != row.code and (other_value := values.get(attr)) is not None
            ]
            if len(peers) + 1 < 3:
                reasons.append(f"{label}：池内可比基金不足 3 只，未排名")
                continue
            evaluable += 1
            rank = 1 + sum(1 for v in peers if v > value)
            total = len(peers) + 1
            percentile = rank / total
            ok = percentile <= threshold
            passed += 1 if ok else 0
            field_name = _RANK_FIELDS.get(attr)
            if field_name:
                setattr(row, field_name, rank)
                setattr(row, field_name.replace("rank_", "rank_total_"), total)
            reasons.append(
                f"{label}：第 {rank}/{total} 名（分位 {percentile * 100:.0f}%）" + ("达标" if ok else "未达标")
            )

        row.pass_4433 = _passes_4433(evaluable=evaluable, passed=passed, pool_size=pool_size)
        if pool_size < MIN_POOL_SIZE:
            reasons.append("→ 池子太小的 4433 结论不可当真，建议把候选基金扩到 20 只以上")
        elif evaluable < len(WINDOWS_4433):
            reasons.append(
                f"→ 可判定窗口 {evaluable}/{len(WINDOWS_4433)} 个，"
                "经典 4433 要求全部窗口可判定，不予通过"
            )
        row.reasons = reasons


def screen_funds(
    settings: AppSettings,
    *,
    codes: Iterable[str] | None = None,
    persist: bool = True,
) -> list[FundScreeningRow]:
    """基金筛选：指标 + 4433 法则。

    4433 的排名口径**优先用全市场同类真值**（同花顺，需配密钥）：

    * 没配密钥 → 保持「接入前」的池内近似（reasons 写明口径与原因）；
    * 配了密钥但缓存缺失/过期/只覆盖部分基金 → **逐行**判定：拿到排名的行
      标 `peer_market`，拿不到的标 `unknown` 并写明"未做 4433 判定 /
      执行 afc fund rank 更新"，**绝不静默退化成 pool 结论**（H-4）。

    两种口径的分位不可互换，详见 `app/data/fund_rank.py` 的模块文档。
    """
    candidates = [normalize_code(c) for c in (codes or settings.watchlist.funds)]
    if not candidates:
        return []

    rows: list[FundScreeningRow] = []
    for code in candidates:
        try:
            rows.append(fund_performance(settings, code))
        except Exception as exc:  # 单只基金失败不影响整体
            logger.warning(f"基金 {code} 指标计算失败：{type(exc).__name__}: {exc}")
    if not rows:
        return []

    usable = [r for r in rows if r.days >= 20]
    pool_size = len(usable)

    peer_ranks = _load_peer_ranks_safe(settings, candidates)

    if not fund_rank.is_available(settings):
        # 没配密钥：保持「接入前」的池内近似行为（可选增强源的兼容契约），
        # 一次性把每只基金的各窗口收益算好，避免重复查库。
        window_returns: dict[str, dict[str, float | None]] = {}
        for row in usable:
            series = load_nav_series(settings, row.code)
            window_returns[row.code] = {
                attr: window_return(series, months) for attr, (months, _, _) in WINDOWS_4433.items()
            }
        _apply_pool_4433(
            rows,
            window_returns,
            pool_size,
            fallback=_peer_fallback_reason(settings),
        )
    else:
        # 有密钥：**逐行**判定，不再"peer_ranks 非空就整批一刀切"。
        # _apply_peer_4433 内部对拿到排名的行判 peer_market、拿不到的标 unknown；
        # 缓存整体过期时也只得到 unknown + "执行 afc fund rank 更新"的指引，
        # 绝不静默退化成 pool 结论（H-4）。
        _apply_peer_4433(settings, rows, peer_ranks, pool_size)

    # ---- 质量门槛 + 评分 ----
    # 4433 只回答"在同类里排得靠前吗"，**不回答"这只基金本身好不好"**。
    # 一只在熊市里"跌得比别人少"的基金照样能过 4433，
    # 但它的绝对回撤可能仍然是灾难性的。实测踩到：
    #     161725 招商中证白酒  最大回撤 67.96%、夏普 0.16
    #     110022 易方达消费    最大回撤 57.33%、夏普 0.11
    # 两者都被推荐了——因为筛选器**根本没有绝对质量门槛**。
    for row in rows:
        _apply_quality_gate(row)

    if persist:
        _persist_fund_metrics(settings, rows)
    return rows


#: 判断「缓存是过期还是从没有」时用的超长保鲜期探针（自然日）。
#: load_peer_ranks 会把过期行直接过滤掉，只有放宽保鲜期才能把过期行读回来。
_STALE_PROBE_DAYS = 3650
#: peer 口径的 4433 不依赖净值样本天数；构造轻量行时用它绕过池内口径的历史门槛。
_SYNTHETIC_PEER_DAYS = 10**6


def annotate_peer_4433(settings: AppSettings, codes: list[str]) -> dict[str, dict]:
    """给选基链路接线用的轻量 4433 标注（不查净值、不联网、不改库）。

    Returns:
        ``{code: {"rank_scope": str, "rank_as_of": str|None,
        "pass_4433": bool|None, "note": str,
        "rank_1y": int|None, "rank_total_1y": int|None}}``

        ``rank_1y / rank_total_1y`` 是「第几名 / 共几只」的分子分母，
        只在 ``peer_market``（保鲜期内）给出；过期或缺失一律 None，
        不能拿过期名次冒充当前结论。

        * ``peer_market`` —— 有保鲜期内的同类排名，复用既有 4433 判定逻辑给出结论；
        * ``expired`` —— 缓存里有该基金但已过保鲜期，note 明确写出更新命令，
          **不静默返回 pool 结论**；
        * ``unknown`` —— 从没有可用排名，未做判定。

    无密钥 / 无表 / 读缓存异常时安全返回空字典 ``{}``，调用方可自行决定兼容路径。
    """
    keys: list[str] = []
    for raw in codes or []:
        code = normalize_code(raw)
        if code and code not in keys:
            keys.append(code)
    if not keys or not fund_rank.is_available(settings):
        return {}

    try:
        fresh = _load_peer_ranks_safe(settings, keys)
        # 用超长保鲜期再读一次：区分"有数据但过期"与"从没有数据"。
        stale = _load_peer_ranks_safe(settings, keys, max_age_days=_STALE_PROBE_DAYS)
    except Exception as exc:  # pragma: no cover - _load_peer_ranks_safe 已吞异常
        logger.warning(f"同类排名标注读缓存失败：{type(exc).__name__}: {exc}")
        return {}

    if not fresh and not stale:
        # 无表 / 完全没有排名数据：不给任何结论，避免下游把"没有"读成"不通过"
        return {}

    # 复用既有 4433 判定逻辑：构造轻量行交给 _apply_peer_4433。
    peer_codes = [c for c in keys if c in fresh]
    judged: dict[str, FundScreeningRow] = {}
    if peer_codes:
        synthetic = [FundScreeningRow(code=c, days=_SYNTHETIC_PEER_DAYS) for c in peer_codes]
        _apply_peer_4433(settings, synthetic, fresh, pool_size=len(keys))
        judged = {r.code: r for r in synthetic}

    out: dict[str, dict] = {}
    for code in keys:
        row = judged.get(code)
        if row is not None and row.rank_scope == "peer_market":
            as_of = row.rank_as_of.isoformat() if row.rank_as_of else None
            peer = fresh.get(code)
            window = peer.windows.get("return_1y") if peer else None
            out[code] = {
                "rank_scope": "peer_market",
                "rank_as_of": as_of,
                "pass_4433": bool(row.pass_4433),
                "note": "全市场同类 4433：" + ("通过" if row.pass_4433 else "未通过"),
                "rank_1y": window.rank if window else None,
                "rank_total_1y": window.total if window else None,
                "windows": row.rank_windows,
            }
        elif code in stale:
            old = stale[code]
            data_day = old.data_as_of or old.as_of
            out[code] = {
                "rank_scope": "expired",
                "rank_as_of": data_day.isoformat() if isinstance(data_day, date) else str(data_day),
                "pass_4433": None,
                "note": "同类排名缓存已过期，执行 afc fund rank 更新",
                "rank_1y": None,
                "rank_total_1y": None,
                "windows": [],
            }
        else:
            out[code] = {
                "rank_scope": "unknown",
                "rank_as_of": None,
                "pass_4433": None,
                "note": "无可用同类排名，未做 4433 判定",
                "rank_1y": None,
                "rank_total_1y": None,
                "windows": [],
            }
    return out


#: 基金质量门槛。**这些是绝对标准，不是相对排名。**
#:
#: 取值依据：
#:   * 回撤上限 40%：用户明确说"可接受 15-17 个点回撤"，那是**组合层面**；
#:     单只基金允许略大，但超过 40% 意味着它在极端行情里会主导整个组合的波动。
#:   * 夏普下限 0.30：低于这个数的风险调整后收益还不如直接买债券基金。
#:   * 最短 1 年：不足一年的夏普/回撤没有统计意义。
FUND_MIN_DAYS_FOR_QUALITY: int = TRADING_DAYS_PER_YEAR  # 一个完整自然年的交易日
FUND_MAX_DRAWDOWN: float = 0.40
FUND_MIN_SHARPE: float = 0.30
#: 年化收益下限：跑不赢货币基金（约 2%）的**权益**基金没有持有价值。
#:
#: M-23：这条线**不能套到固收/货币类**。防守腿的持有理由是防守与低相关，
#: 不是收益——低利率年份债基年化 <2% 是常态，用"跑不赢货基"去卡它，
#: 等于要求防守资产必须在任何利率环境下都跑出 2%，结果就是固收腿永远
#: 筛不出候选、预算被迫空置（与 CATEGORY_WINDOW_REQUIREMENTS 里
#: 为货币/商品放行窗口要求是同一个道理）。
FUND_MIN_ANNUAL_RETURN: float = 0.02

#: 豁免年化下限的类别（防守腿）
RETURN_FLOOR_EXEMPT_CATEGORIES: frozenset[str] = frozenset({"固收", "货币"})


def _fund_category(name: str) -> str:
    """按名称判定基金类别（复用 `universe.classify` 的唯一实现）。"""
    from app.data.universe import classify

    return classify("", name or "", "fund")


def fund_quality_score(row: FundScreeningRow) -> tuple[float, dict[str, float]]:
    """给基金打 0-100 的质量分，并返回分项明细。

    评分权重（依据 4433 的现代用法：**风险调整后收益优先于绝对收益**）::

        夏普（风险调整后收益）  40 分
        最大回撤（持有体验）    30 分
        长期一致性（多窗口）    20 分
        4433 通过              10 分

    为什么夏普权重最高：用户要**长期持有**（"能接受十年以上"），
    长期复利最怕的不是某一年少赚，而是中途遇到无法承受的回撤而被迫离场。
    夏普同时惩罚低收益与高波动，比单看收益率更贴合这个目标。
    """
    detail: dict[str, float] = {}

    # 夏普：0.3 起步，2.0 满分
    sharpe = float(row.sharpe or 0.0)
    sharpe_score = 40.0 * _clamp01((sharpe - FUND_MIN_SHARPE) / (2.0 - FUND_MIN_SHARPE))
    # 回撤：越小越好。0% 满分，40% 零分（字段为负数，取绝对值算幅度）
    dd = abs(float(row.max_drawdown or 0.0))
    drawdown_score = 30.0 * _clamp01(1.0 - dd / FUND_MAX_DRAWDOWN)
    # 长期一致性：2/3/5 年都为正的窗口数。
    # 按「可用窗口数 / 总窗口数」加权（样本惩罚）：只有 1/3 个窗口可用时，
    # 即便那个窗口为正，最多也只能拿该项满分的 1/3。早先用
    #   sum(positive)/len(known)
    # 会让 1/1=20 分 > 3 窗口 2 正 1 负=13.3 分 —— 样本越少反而越占便宜，
    # 与「样本不足要诚实标注」的硬约束相反。
    windows = [row.return_2y, row.return_3y, row.return_5y]
    known = [w for w in windows if w is not None]
    available = len(known)
    total_windows = len(windows)
    detail["可用长期窗口数"] = float(available)
    detail["长期窗口总数"] = float(total_windows)
    if known:
        positive_ratio = sum(1 for w in known if w > 0) / available
        consistency_score = 20.0 * positive_ratio * (available / total_windows)
        if available < total_windows:
            detail["样本不足惩罚"] = round(1.0 - available / total_windows, 2)
            row.reasons.append(
                f"长期一致性样本不足：仅 {available}/{total_windows} 个长期窗口可用，"
                f"该项得分已按 {available}/{total_windows} 折算（避免小样本虚高）"
            )
    else:
        consistency_score = 0.0
    detail["4433"] = 10.0 if row.pass_4433 else 0.0
    detail["夏普"] = round(sharpe_score, 2)
    detail["回撤"] = round(drawdown_score, 2)
    detail["长期一致性"] = round(consistency_score, 2)

    total = sharpe_score + drawdown_score + consistency_score + detail["4433"]
    detail["合计"] = round(total, 2)
    return round(total, 2), detail


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _apply_quality_gate(row: FundScreeningRow) -> None:
    """判断是否通过**绝对质量门槛**，并写好拒绝原因。

    一条原则：**宁可少推荐，也不要推荐一只会让人中途割肉的基金。**
    被拒绝的仍然会返回（带 `reject_reasons`），便于用户自己判断；
    只是不会进入"A 级推荐"。
    """
    reasons: list[str] = []
    if row.days < FUND_MIN_DAYS_FOR_QUALITY:
        reasons.append(
            f"成立不足 1 年（{row.days} 个交易日 < {FUND_MIN_DAYS_FOR_QUALITY}），"
            "回撤与夏普没有统计意义"
        )
    if row.sharpe is None:
        reasons.append("样本不足，算不出夏普——**没有证据不等于低风险**")
    elif row.sharpe < FUND_MIN_SHARPE:
        reasons.append(
            f"夏普 {row.sharpe:.2f} < {FUND_MIN_SHARPE:.2f}："
            "风险调整后收益还不如直接配债券基金"
        )
    if abs(row.max_drawdown) > FUND_MAX_DRAWDOWN:
        reasons.append(
            f"最大回撤 {abs(row.max_drawdown):.1%} > {FUND_MAX_DRAWDOWN:.0%}："
            "极端行情里它会主导整个组合的波动，与你 15-17% 的容忍度不匹配"
        )
    # M-23：年化下限只对**权益/商品/QDII**生效。固收与货币的存在理由是
    # 防守与低相关，低利率年份债基年化 <2% 是常态——用"跑不赢货基"卡它，
    # 会把防守腿整条剔除，预算被迫空置。
    #
    # 注意：豁免说明写进 `row.reasons`（筛选理由），**绝不能写进
    # `reasons`（拒绝原因）**——后者非空即判不通过，一句说明反而把基金拒了。
    category = _fund_category(row.name)
    if category in RETURN_FLOOR_EXEMPT_CATEGORIES:
        if row.annual_return is not None:
            row.reasons.append(
                f"{category}类豁免年化下限（当前年化 {row.annual_return:.2%}）："
                "持有理由是防守与低相关，不是收益（M-23）"
            )
    elif row.annual_return is not None and row.annual_return < FUND_MIN_ANNUAL_RETURN:
        reasons.append(
            f"年化 {row.annual_return:.2%} < {FUND_MIN_ANNUAL_RETURN:.0%}："
            "跑不赢货币基金（固收/货币类不受此限）"
        )

    row.reject_reasons = reasons
    row.passed_quality = not reasons
    row.score, row.score_detail = fund_quality_score(row)


def _persist_fund_metrics(settings: AppSettings, rows: list[FundScreeningRow]) -> None:
    """把基金指标摘要写入 instruments.extra（看板展示用，不新建表）。"""
    payload = [
        {
            "code": r.code,
            "name": r.name,
            "asset_type": "fund",
            "market": "OF",
            "status": "active",
            "extra": json.dumps(
                {
                    "days": r.days,
                    "annual_return": r.annual_return,
                    "max_drawdown": r.max_drawdown,
                    "volatility": r.volatility,
                    "sharpe": r.sharpe,
                    "pass_4433": r.pass_4433,
                    # 口径必须一起落库：看板如果只显示"通过/未通过"而不知道
                    # 排名是"池内 8 只"还是"全市场 800 只"，就会把两者当成同一件事。
                    "rank_scope": r.rank_scope,
                    "rank_as_of": r.rank_as_of.isoformat() if r.rank_as_of else None,
                    "updated": date.today().isoformat(),
                },
                ensure_ascii=False,
            ),
        }
        for r in rows
    ]
    if not payload:
        return
    try:
        with transaction(get_engine(settings)) as conn:
            upsert(instruments, payload, ["code", "asset_type"], ["name", "extra"], conn=conn)
    except Exception as exc:  # noqa: BLE001 - 落库失败不影响筛选结果
        logger.warning(f"基金指标落库失败（不影响筛选）：{exc}")


def compare_funds(
    settings: AppSettings,
    codes: Iterable[str],
    *,
    months: int = 12,
) -> dict[str, Any]:
    """多基金对比：归一化净值曲线 + 指标表（Web 图表用）。"""
    start = date.today() - timedelta(days=int(months * 31))
    series_map: dict[str, pd.Series] = {}
    for code in codes:
        code = normalize_code(code)
        series = load_nav_series(settings, code, days=int(months * 31) + 30)
        if series.empty:
            continue
        series = series[[d.date() >= start for d in series.index]]
        if len(series) < 5:
            continue
        series_map[code] = series / series.iloc[0] * 100.0  # 归一化到 100

    if not series_map:
        return {"dates": [], "series": [], "table": []}

    all_dates = sorted({d for s in series_map.values() for d in s.index})
    dates = [d.date().isoformat() for d in all_dates]
    series_rows = []
    for code, series in series_map.items():
        lookup = {d.date().isoformat(): round(float(v), 4) for d, v in series.items()}
        series_rows.append(
            {
                "code": code,
                "name": get_instrument_name(settings, code),
                "values": [lookup.get(d) for d in dates],
            }
        )

    table = []
    for code in series_map:
        row = fund_performance(settings, code)
        table.append(
            {
                "code": code,
                "name": row.name,
                # L-18：短历史基金的年化是 None（`fund_metrics` 明确约定），
                # 直接乘 100 会 TypeError 把整页对比打崩。
                "年化%": round(row.annual_return * 100, 2)
                if row.annual_return is not None
                else None,
                "回撤%": round(row.max_drawdown * 100, 2),
                "波动%": round(row.volatility * 100, 2),
                "夏普": row.sharpe,
                "近1年%": round((row.return_1y or 0) * 100, 2) if row.return_1y is not None else None,
                # fund_metrics 在样本不足时把年化/夏普置 None（避免输出
                # "+74,754,175%" 这种荒谬年化）。这里显式给出数据是否够，
                # 让页面能显示"数据不足"而不是空白或 0。
                "样本充足": row.days >= MIN_DAYS_FOR_ANNUALIZED,
            }
        )
    return {"dates": dates, "series": series_rows, "table": table}


# ---------------------------------------------------------------------------
# 回测封装与仓位联动
# ---------------------------------------------------------------------------


def fund_dca_backtest(
    settings: AppSettings,
    code: str,
    *,
    monthly: float = 1000.0,
    start: date | None = None,
) -> BacktestResult | None:
    """基金定投回测。"""
    from app.analysis.backtest import backtest_dca

    return backtest_dca(settings, normalize_code(code), monthly=monthly, start=start)


def fund_grid_backtest(
    settings: AppSettings,
    code: str,
    *,
    step: float = 0.05,
    start: date | None = None,
) -> BacktestResult | None:
    """基金/ETF 网格回测。"""
    from app.analysis.backtest import backtest_grid

    return backtest_grid(settings, normalize_code(code), step=step, start=start)


def fund_summary(settings: AppSettings) -> list[dict[str, Any]]:
    """自选基金一览（看板首页用）。"""
    rows: list[dict[str, Any]] = []
    for code in settings.watchlist.funds:
        code = normalize_code(code)
        # 指标用**含分红的收益指数**（否则分红基金收益被低估）；
        # 但"最新净值"这一列必须用**真实单位净值**——用户是拿它算申购份额的。
        # 早先这里共用同一个 series，导致把复权指数当净值显示：
        # 实测 008163 显示 1.9696 而真实净值 1.0731（虚高 83.5%），
        # 用户拿它算份额会少买约 45%。这是"看着数字下单"的场景，必须分开取。
        series = load_nav_series(settings, code)
        nav_series = load_nav_series(settings, code, total_return=False)
        if series.empty or nav_series.empty:
            rows.append({"code": code, "name": get_instrument_name(settings, code), "nav": None, "nav_date": None})
            continue
        metrics = fund_metrics(series)
        rows.append(
            {
                "code": code,
                "name": get_instrument_name(settings, code),
                "nav": round(float(nav_series.iloc[-1]), 4),
                "nav_date": nav_series.index[-1].date(),
                "days": metrics["days"],
                "annual_return": metrics["annual_return"],
                "max_drawdown": metrics["max_drawdown"],
                "sharpe": metrics["sharpe"],
            }
        )
    return rows


__all__ = [
    "WINDOWS_4433",
    "MIN_POOL_SIZE",
    "load_nav_series",
    "fund_metrics",
    "window_return",
    "fund_performance",
    "screen_funds",
    "annotate_peer_4433",
    "compare_funds",
    "fund_dca_backtest",
    "fund_grid_backtest",
    "fund_summary",
]
