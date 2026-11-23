"""市场温度评分：把行情数据折算成一个 0-100 的「市场温度」。

五个因子（权重来自配置 scoring 段）
-----------------------------------
====================  ======  ==================================================
因子                  默认权重  依据
====================  ======  ==================================================
趋势 trend            0.30   沪深300 / 中证500 收盘价与 MA20 / MA60 的关系
量能 volume           0.20   全市场成交额与 20 日均值的比较
估值 valuation        0.20   主要指数点位在实际可用窗口（目标 750 根≈3 年）中的分位
资金 capital          0.15   融资余额变化；无数据时用「指数量价背离」代理，缺失记中性
情绪 sentiment        0.15   样本股涨跌家数比 + 涨停/跌停数量
====================  ======  ==================================================

评分到仓位的映射
----------------
* > 70     进攻：股票仓位上限 80%
* 40 ~ 70  均衡：股票 40%-60%，基金 20%-30%
* < 40     防守：股票不超过 30%，债券基金不低于 40%

数据不足时的处理原则（H-3 修订）
------------------------------
**记中性分（50）并退出加权**——`FactorDetail.excluded=True` 的因子
权重按 0 计，剩余因子按有效权重重归一，页面显示「未计入总分」徽章。
绝不让缺失数据把评分推向极端，也不让中性分按原权重稀释总分
（早先的 bug：excluded 因子的 50 分仍占 20% 权重，低温市场的温度
被结构性抬向 50，而页面/CLI 却显示"已退出加权"）。
全部因子都样本不足时，温度按中性 50 处理并明确警告。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.analysis.indicators import price_limit_pct
from app.analysis.prices import resolve_asset_type
from app.config import INDEX_NAMES, AppSettings, adjust_for_asset, normalize_code
from app.db import read_df, upsert
from app.models import market_score
from app.schemas import FactorDetail, MarketScoreSchema
from app.utils.numbers import TRADING_DAYS_PER_YEAR

#: 中性分：数据缺失时使用
NEUTRAL = 50.0

#: 评分使用的宽基指数（趋势因子）
TREND_INDICES = ("000300", "000905")

#: 估值分位的目标窗口：750 个交易日 ≈ 3 年（按 244 交易日/年折算）
VALUATION_WINDOW = 750
#: 窗口下限：低于目标窗口仍参与评分，但必须披露「不足 3 年、代表性有限」
VALUATION_MIN_WINDOW = 200
#: 指数参与估值因子所需的最少日线根数
VALUATION_MIN_BARS = 250

#: 趋势因子中「站上均线」的加分权重
_TREND_WEIGHTS = {"above_ma20": 0.5, "above_ma60": 0.5}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    """把分数裁剪到 [low, high]。"""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return NEUTRAL
    return float(min(high, max(low, value)))


def piecewise(value: float, points: list[tuple[float, float]]) -> float:
    """分段线性映射：points 是 (输入, 输出) 的升序列表。

    用于把原始的比率/分位映射成 0-100 的分值，比单一阈值更平滑、不会跳变。
    """
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return NEUTRAL
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    if value <= xs[0]:
        return float(ys[0])
    if value >= xs[-1]:
        return float(ys[-1])
    return float(np.interp(value, xs, ys))


def pct_rank(series: pd.Series, value: float) -> float:
    """value 在 series 中的分位（0-1）。"""
    clean = pd.Series(series).dropna()
    if len(clean) < 5:
        return 0.5
    return float((clean <= value).mean())


# ---------------------------------------------------------------------------
# 因子容器
# ---------------------------------------------------------------------------


@dataclass
class ScoreContext:
    """评分过程中的中间数据，便于写日志和 detail_json。"""

    trade_date: date
    settings: AppSettings
    detail: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)
            logger.warning(f"[市场评分] {message}")


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------


def _load_bars(
    settings: AppSettings,
    code: str,
    end: date,
    days: int = 500,
    *,
    adjust: str | None = None,
) -> pd.DataFrame:
    """读某标的最近若干条日线（按日期升序）。

    Args:
        adjust: 复权口径；默认按 `adjust_for_asset()` 推导
            （**指数为 none，ETF 按配置**，M-12），与写库口径保持一致。
    """

    code = normalize_code(code)
    asset_type = resolve_asset_type(settings, code)
    use_adjust = adjust or adjust_for_asset(asset_type, settings.strategy.adjust)
    start = end - timedelta(days=int(days * 1.8) + 30)  # 留出非交易日余量
    stmt = text(
        """
        SELECT trade_date, open, high, low, close, volume, amount, pct_chg
        FROM daily_bars
        WHERE code = :code AND trade_date BETWEEN :start AND :end
          AND adjust = :adjust AND asset_type = :asset_type
        ORDER BY trade_date
        """
    )
    frame = read_df(
        stmt,
        {
            "code": code,
            "start": start,
            "end": end,
            "adjust": use_adjust,
            "asset_type": asset_type,
        },
    )
    if not frame.empty:
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        for column in ("open", "high", "low", "close", "volume", "amount", "pct_chg"):
            if column in frame.columns:
                frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def _latest_trade_date(settings: AppSettings, end: date) -> date | None:
    """本地库里最新的交易日（不晚于 end）。"""
    stmt = text("SELECT max(trade_date) FROM daily_bars WHERE trade_date <= :end")
    value = read_df(stmt, {"end": end})
    if value.empty:
        return None
    candidate = value.iloc[0, 0]
    if candidate is None or pd.isna(candidate):
        return None
    return pd.Timestamp(candidate).date()


# ---------------------------------------------------------------------------
# 各因子
# ---------------------------------------------------------------------------


def score_trend(ctx: ScoreContext, end: date, *, days: int = 200) -> tuple[float, FactorDetail]:
    """趋势因子：指数与 MA20 / MA60 的关系。"""
    scores: list[float] = []
    raw: dict[str, Any] = {}
    usable: list[str] = []

    for code in TREND_INDICES:
        frame = _load_bars(ctx.settings, code, end, days=max(days, 70))
        if len(frame) < 70:
            continue
        close = frame["close"].astype(float)
        ma20 = close.rolling(20).mean().iloc[-1]
        ma60 = close.rolling(60).mean().iloc[-1]
        last = float(close.iloc[-1])
        if not np.isfinite(ma20) or not np.isfinite(ma60) or ma60 == 0:
            continue

        above20 = last > ma20
        above60 = last > ma60
        # 基础分：站上 MA20 / MA60 各占一半
        factor = sum(w for key, w in _TREND_WEIGHTS.items() if (above20 if key == "above_ma20" else above60))
        # 均线多头排列（MA20 > MA60）与偏离幅度做微调
        alignment = 1.0 if ma20 > ma60 else 0.0
        bias20 = (last / ma20 - 1.0) if ma20 else 0.0
        bias60 = (last / ma60 - 1.0) if ma60 else 0.0
        score = 100.0 * (0.55 * factor + 0.30 * alignment + 0.15 * piecewise(bias60, [(-0.15, 0), (0, 0.4), (0.15, 1)]) - 0.0)
        # 偏离过大（超买）扣分，避免追高
        if bias20 > 0.10:
            score -= min(10.0, (bias20 - 0.10) * 100)
        if bias20 < -0.10:
            score += 5.0  # 超跌给一点反弹分

        scores.append(clamp(score))
        usable.append(code)
        raw[f"{code}_last"] = round(last, 2)
        raw[f"{code}_ma20"] = round(float(ma20), 2)
        raw[f"{code}_ma60"] = round(float(ma60), 2)
        raw[f"{code}_above_ma20"] = bool(above20)
        raw[f"{code}_above_ma60"] = bool(above60)
        raw[f"{code}_bias20_pct"] = round(bias20 * 100, 2)

    if not scores:
        ctx.warn("趋势因子缺少指数日线（先 sync 指数），记中性分 50 并不计入总分")
        return NEUTRAL, FactorDetail(
            name="趋势", score=NEUTRAL, weight=0.0, raw=raw, note="指数数据不足", excluded=True
        )

    value = float(np.mean(scores))
    note = f"样本指数：{'、'.join(INDEX_NAMES.get(c, c) for c in usable)}"
    return value, FactorDetail(name="趋势", score=value, weight=0.0, raw=raw, note=note)


def score_volume(ctx: ScoreContext, end: date) -> tuple[float, FactorDetail]:
    """量能因子：全市场成交额相对 20 日均值。

    「全市场成交额」用本地样本（成交额最大的前 N 只个股）近似：
    样本内成交额之和的 20 日均值比较，比值 > 1 说明放量。
    """
    sample_size = 300
    # 只统计**股票类**标的的成交额，且不写死 adjust。
    #
    # 修过两个会误导决策的问题：
    #   1. 原来写死 `adjust = 'qfq'`，而本库大部分标的是 none
    #      （`adjust_for_asset` 对 index 返回 'none'）。
    #      于是"从 300 只里取成交额最大的"实际只拿到 2 只，
    #      量能因子的含义（全市场量能）已经不成立。
    #   2. `样本股票数` 直接输出常量 300 —— 实际参与计算的 code 数
    #      可能只有 2。这是**在报告里写不实数字**，用户无法察觉因子已退化。
    #      现在输出真实参与数。
    stmt = text(
        """
        WITH stock_codes AS (
            SELECT code FROM instruments
            WHERE asset_type = 'stock' AND COALESCE(tradable, TRUE)
        ),
        top_codes AS (
            SELECT b.code, sum(b.amount) AS total_amount,
                   max(b.adjust) AS adjust
            FROM daily_bars b
            WHERE b.trade_date BETWEEN :start AND :end
              AND b.amount IS NOT NULL
              AND b.asset_type = 'stock'
              AND b.code IN (SELECT code FROM stock_codes)
            GROUP BY b.code
            ORDER BY total_amount DESC
            LIMIT :limit
        )
        SELECT b.trade_date, sum(b.amount) AS amount,
               count(DISTINCT b.code) AS codes
        FROM daily_bars b
        JOIN top_codes t ON t.code = b.code AND t.adjust = b.adjust
        WHERE b.trade_date BETWEEN :start AND :end
          AND b.asset_type = 'stock'
        GROUP BY b.trade_date
        ORDER BY b.trade_date
        """    )
    start = end - timedelta(days=120)
    frame = read_df(stmt, {"start": start, "end": end, "limit": sample_size})
    if len(frame) < 25:
        ctx.warn(f"量能因子样本不足（{len(frame)} 天），记中性分 50 且不计入总分：建议扩大自选股或同步更多个股")
        return NEUTRAL, FactorDetail(
            name="量能", score=NEUTRAL, weight=0.0, note="样本不足", excluded=True
        )

    amounts = pd.to_numeric(frame["amount"], errors="coerce").dropna()
    if len(amounts) < 25:
        return NEUTRAL, FactorDetail(
            name="量能", score=NEUTRAL, weight=0.0, note="成交额数据不足", excluded=True
        )

    latest = float(amounts.iloc[-1])
    ma20 = float(amounts.tail(20).mean())
    ratio = latest / ma20 if ma20 else 1.0
    # 比值 0.7 -> 20 分（极度缩量），1.0 -> 50 分（正常），1.3 -> 85 分，1.6 -> 95 分
    score = piecewise(ratio, [(0.6, 10), (0.8, 30), (1.0, 50), (1.2, 75), (1.4, 90), (1.8, 100)])
    # 取**最新交易日**的样本数，不是 120 天窗口里的最大值（L-21）——
    # max 会把历史上某一天的偶然高值当成"当前样本量"，多报覆盖面。
    actual_codes = int(frame["codes"].iloc[-1]) if "codes" in frame.columns and len(frame) else 0
    raw = {
        "latest_amount": round(latest / 1e8, 2),
        "ma20_amount": round(ma20 / 1e8, 2),
        "ratio": round(ratio, 3),
        "样本股票数": actual_codes,
        "目标样本数": int(sample_size),
    }
    if actual_codes < VOLUME_MIN_STOCKS:
        ctx.warn(
            f"量能因子只覆盖 {actual_codes} 只股票（目标 {sample_size} 只，"
            f"下限 {VOLUME_MIN_STOCKS} 只），"
            "样本太少不能代表全市场量能——**本次不计入总分**（权重置 0），"
            "请先同步更多个股（如 python -m app.cli pick refresh）"
        )
        # 用 2 只股票的成交额比值算出 100 分、再占 20% 权重，
        # 会把一个没有代表性的数字顶成"极度放量"，直接扭曲市场温度与仓位建议。
        # 样本不足的做法应当是**退出加权**（和情绪因子的中性分不同：
        # 中性分仍是"参与"，这里是"不参与"），而不是给一个极端分。
        raw["说明"] = "样本不足，未计入总分"
        return NEUTRAL, FactorDetail(
            name="量能", score=NEUTRAL, weight=0.0, raw=raw,
            note=f"样本不足（{actual_codes} 只股票，目标 {sample_size}），不计入总分",
            excluded=True,
        )
    return clamp(score), FactorDetail(
        name="量能", score=clamp(score), weight=0.0, raw=raw,
        note=(
            f"最近成交额 {raw['latest_amount']} 亿，20 日均值 {raw['ma20_amount']} 亿，"
            f"比值 {ratio:.2f}（样本 {actual_codes} 只股票）"
        ),
    )


def valuation_window_text(lengths: list[int]) -> str:
    """把**实际**窗口长度写成「N 个交易日（约 Y 年）」；多指数长度不同时给区间。

    为什么不能写死「近 3 年」：目标窗口是 750 根，但门槛只有 200 根
    （≈10 个月）就能参与评分。写死 3 年会让用户以为分位是基于 3 年样本算的，
    而实际可能只有 10 个月——这是不报错、只是悄悄夸大代表性的披露缺陷。
    """
    lo, hi = min(lengths), max(lengths)
    years_lo = lo / TRADING_DAYS_PER_YEAR
    if lo == hi:
        return f"{lo} 个交易日（约 {years_lo:.1f} 年）"
    return f"{lo}~{hi} 个交易日（约 {years_lo:.1f}~{hi / TRADING_DAYS_PER_YEAR:.1f} 年）"


def score_valuation(ctx: ScoreContext, end: date, *, days: int = 800) -> tuple[float, FactorDetail]:
    """估值因子：指数点位在**实际可用窗口**中的分位（点位分位代理 PE/PB 分位）。

    为什么用点位分位：PE/PB 需要额外的估值数据源（部分接口不稳定）。
    点位分位与估值分位在长周期上高度相关，且完全依赖本地已有数据，
    离线可用、可复现。后续接入 PE/PB 后可替换 `_valuation_percentile`。

    窗口口径：目标 `VALUATION_WINDOW`=750 根（≈3 年），实际不足时按真实根数
    披露并提示代表性有限；**评分算法与分位计算不因披露而改变**。
    """
    percentiles: list[float] = []
    lengths: list[int] = []
    raw: dict[str, Any] = {}
    for code in TREND_INDICES:
        frame = _load_bars(ctx.settings, code, end, days=max(days, 300))
        if len(frame) < VALUATION_MIN_BARS:
            continue
        window = frame.tail(VALUATION_WINDOW)["close"].astype(float).dropna()
        if len(window) < VALUATION_MIN_WINDOW:
            continue
        percentile = pct_rank(window, float(window.iloc[-1]))
        percentiles.append(percentile)
        lengths.append(len(window))
        raw[f"{code}_分位"] = round(percentile, 3)
        raw[f"{code}_窗口天数"] = len(window)
        raw[f"{code}_窗口最低"] = round(float(window.min()), 2)
        raw[f"{code}_窗口最高"] = round(float(window.max()), 2)

    if not percentiles:
        ctx.warn("估值因子缺少足够指数历史，记中性分 50 并不计入总分")
        return NEUTRAL, FactorDetail(
            name="估值", score=NEUTRAL, weight=0.0, raw=raw,
            note=(
                f"指数历史不足（需 ≥{VALUATION_MIN_BARS} 根日线，"
                f"且可用窗口 ≥{VALUATION_MIN_WINDOW} 根）"
            ),
            excluded=True,
        )

    percentile = float(np.mean(percentiles))
    # 分位越低越便宜 -> 分数越高（低估=高分，因为「便宜」对买入有利）
    score = piecewise(percentile, [(0.0, 95), (0.2, 80), (0.4, 60), (0.5, 50), (0.7, 35), (0.9, 15), (1.0, 5)])
    raw["平均分位"] = round(percentile, 3)
    note = (
        f"主要指数点位近 {valuation_window_text(lengths)}平均分位 "
        f"{percentile * 100:.0f}%（低分位=相对便宜=高分）"
    )
    if min(lengths) < VALUATION_WINDOW:
        note += f"；窗口不足 {VALUATION_WINDOW} 个交易日（约 3 年），分位代表性有限"
    return clamp(score), FactorDetail(
        name="估值", score=clamp(score), weight=0.0, raw=raw, note=note,
    )


def score_capital(ctx: ScoreContext, end: date, *, days: int = 120) -> tuple[float, FactorDetail]:
    """资金因子：融资余额/北向资金。

    本地数据难以稳定获取两融与北向（接口变动频繁、易失效），
    因此用「量价配合」做代理：指数上涨且放量 -> 增量资金入场；
    指数上涨但缩量 -> 存量博弈，扣分。缺失时记中性。
    """
    raw: dict[str, Any] = {}
    scores: list[float] = []
    for code in TREND_INDICES:
        frame = _load_bars(ctx.settings, code, end, days=max(days, 40))
        if len(frame) < 25:
            continue
        close = frame["close"].astype(float)
        volume = pd.to_numeric(frame.get("volume"), errors="coerce")
        if volume is None or volume.dropna().empty:
            continue
        ret5 = float(close.iloc[-1] / close.iloc[-6] - 1) if len(close) > 6 else 0.0
        vol_ratio = float(volume.tail(5).mean() / volume.tail(20).mean()) if volume.tail(20).mean() else 1.0
        # 价涨量增 -> 高分；价涨量缩 -> 中性偏低；价跌量增 -> 低分
        if ret5 > 0:
            score = piecewise(vol_ratio, [(0.7, 35), (0.9, 50), (1.0, 60), (1.2, 80), (1.5, 92)])
        else:
            score = piecewise(vol_ratio, [(0.7, 50), (0.9, 45), (1.0, 40), (1.2, 25), (1.5, 15)])
        scores.append(score)
        raw[f"{code}_5日涨跌%"] = round(ret5 * 100, 2)
        raw[f"{code}_量比"] = round(vol_ratio, 3)

    if not scores:
        ctx.warn("资金因子缺少指数量价数据，记中性分 50 并不计入总分（两融/北向接口未接入）")
        return NEUTRAL, FactorDetail(
            name="资金", score=NEUTRAL, weight=0.0, raw=raw,
            note="两融/北向数据未接入，用量价配合代理", excluded=True,
        )
    value = float(np.mean(scores))
    return clamp(value), FactorDetail(
        name="资金", score=clamp(value), weight=0.0, raw=raw,
        note="用指数「量价配合」代理增量资金（未接入两融/北向）",
    )


#: 因子样本下限：低于此值视为"没有代表性"，**退出加权**而不是给分数。
#: 量能因子要覆盖全市场量能，样本太少时 2 只股票就能算出"极度放量"。
VOLUME_MIN_STOCKS: int = 50
#: 情绪因子统计涨跌家数，样本太少时"家数比"没有意义。
SENTIMENT_MIN_STOCKS: int = 20


def score_sentiment(ctx: ScoreContext, end: date) -> tuple[float, FactorDetail]:
    """情绪因子：样本股涨跌家数比 + 涨停/跌停数量。

    ⚠️ 这里曾经写死 `adjust = 'qfq'`。**`pct_chg` 是涨跌幅百分比，
    与复权口径无关**——同一天的涨跌幅在 qfq/none/hfq 三种口径下是同一个数。
    加这个过滤的后果和量能因子一样：本库只有 2 只标的是 qfq，
    于是"涨跌家数"只在 2 只股票上统计，整个因子**结构性失效**，
    每次都退回中性分 50（权重 0.15 白给）。

    正确做法：只限定**股票**（用 instruments 表），不限定复权口径；
    并且每个 code 只取一行（同一 code 可能有多口径，会重复计数）。
    """
    stmt = text(
        """
        WITH one_per_code AS (
            SELECT DISTINCT ON (b.code) b.code, i.name, b.pct_chg
            FROM daily_bars b
            JOIN instruments i ON i.code = b.code AND i.asset_type = 'stock'
            WHERE b.trade_date = :day AND b.pct_chg IS NOT NULL
              -- **必须限定 b.asset_type**：000905 同时有 none（指数）与
              -- qfq（厦门港务股票）两套行，只按 code + 排序会取到指数那行，
              -- 把指数的涨跌幅当成个股算进情绪因子（实测 -0.4816 vs -0.7702）。
              AND b.asset_type = 'stock'
            ORDER BY b.code, b.adjust
        )
        SELECT code, name, pct_chg FROM one_per_code
        """
    )
    frame = read_df(stmt, {"day": end})
    if len(frame) < SENTIMENT_MIN_STOCKS:
        # 回退一个交易日再试（当日数据未更新完的情况）
        fallback = _latest_trade_date(ctx.settings, end)
        if fallback and fallback != end:
            frame = read_df(stmt, {"day": fallback})
            # **无论回退成功与否都记录**（L-36）：静默回退会让用户
            # 以为情绪就是当日的；失败时也必须留下"试过、不够"的痕迹。
            ctx.detail["情绪样本日期"] = str(fallback)
            ctx.detail["情绪样本回退"] = len(frame) >= SENTIMENT_MIN_STOCKS

    if len(frame) < SENTIMENT_MIN_STOCKS:
        ctx.warn(
            f"情绪因子样本不足（{len(frame)} 只 < {SENTIMENT_MIN_STOCKS}），"
            "记中性分 50 并不计入总分"
        )
        return NEUTRAL, FactorDetail(
            name="情绪", score=NEUTRAL, weight=0.0,
            note=f"个股涨跌数据不足（{len(frame)} 只）", excluded=True,
        )

    pct = pd.to_numeric(frame["pct_chg"], errors="coerce")
    valid = pct.notna()
    # L-20：涨停阈值按**板块**取，不能全市场写死 9.8%。
    # 创业板/科创板 20%、北交所 30%、主板 ST 5%——写死会把 10% 的
    # 创业板涨幅误记成涨停，也会漏掉 5% 的主板 ST 涨停。
    limits = pd.Series(
        [
            price_limit_pct(str(code), str(name or "")) * 100
            for code, name in zip(frame["code"], frame["name"], strict=False)
        ],
        index=frame.index,
    )
    changes = pct[valid].dropna()
    thresholds = (limits[valid] - 0.2)  # 涨跌幅报价取整容差
    up = int((changes > 0).sum())
    down = int((changes < 0).sum())
    limit_up = int((changes >= thresholds).sum())
    limit_down = int((changes <= -thresholds).sum())
    advance_ratio = up / max(1, up + down)

    base = piecewise(advance_ratio, [(0.2, 10), (0.35, 30), (0.5, 50), (0.65, 70), (0.8, 90)])
    # 涨停/跌停净额做修正（每 5% 的净涨停占比加减分）
    limit_net = (limit_up - limit_down) / max(1, len(changes))
    adjust = piecewise(limit_net, [(-0.05, -10), (0.0, 0), (0.05, 10)])
    score = clamp(base + adjust)
    raw = {
        "样本数": int(len(changes)),
        "上涨": up,
        "下跌": down,
        "涨停": limit_up,
        "跌停": limit_down,
        "涨跌家数比": round(advance_ratio, 3),
    }
    return score, FactorDetail(
        name="情绪", score=score, weight=0.0, raw=raw,
        note=f"样本 {len(changes)} 只：涨 {up} / 跌 {down}，涨停 {limit_up} / 跌停 {limit_down}",
    )


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------


def position_advice(total: float, settings: AppSettings) -> tuple[str, dict[str, Any]]:
    """评分 -> 仓位建议（进攻/均衡/防守）。

    F08：具体数字由 `budget.target_budget()` 单一真源提供，这里只保留
    兼容旧调用方的「上限/区间」展示键，并额外附带结构化预算对象。
    早先本函数自己写 80%、`asset_class_budgets` 写 72%、
    `category_budget` 又写 80%，三套风险假设互相失效。
    """
    from app.analysis.budget import target_budget

    scoring = settings.scoring
    if total > scoring.attack_threshold:
        budget = target_budget("进攻", settings)
        return "进攻", {
            "股票上限": scoring.attack_stock_cap,
            "说明": (
                f"温度 {total:.0f} > {scoring.attack_threshold:.0f}；"
                f"目标权益 {budget.equity:.0%} / 固收 {budget.fixed_income:.0%} / 现金 {budget.cash:.0%}"
                f"（来源 {budget.source}）"
            ),
            "预算": budget.to_dict(),
        }
    if total >= scoring.defend_threshold:
        low, high = scoring.balance_stock_range
        fund_low, fund_high = scoring.balance_fund_range
        budget = target_budget("均衡", settings)
        return "均衡", {
            "股票区间": [low, high],
            "基金区间": [fund_low, fund_high],
            "说明": (
                f"温度 {total:.0f} 处于 {scoring.defend_threshold:.0f}~{scoring.attack_threshold:.0f}；"
                f"目标权益 {budget.equity:.0%} / 固收 {budget.fixed_income:.0%} / 现金 {budget.cash:.0%}"
            ),
            "预算": budget.to_dict(),
        }
    budget = target_budget("防守", settings)
    return "防守", {
        "股票上限": scoring.defend_stock_cap,
        "债券基金下限": scoring.defend_bond_floor,
        "说明": (
            f"温度 {total:.0f} < {scoring.defend_threshold:.0f}；"
            f"目标权益 {budget.equity:.0%} / 固收 {budget.fixed_income:.0%} / 现金 {budget.cash:.0%}"
        ),
        "预算": budget.to_dict(),
    }


def compute_market_score(
    settings: AppSettings,
    *,
    trade_date: date | None = None,
    persist: bool = True,
    days: int | None = None,
) -> MarketScoreSchema | None:
    """计算并（可选）保存市场温度评分。

    Args:
        trade_date: 目标交易日；默认取本地库中不晚于今天的最新交易日。
        persist: 是否写入 `market_score` 表（幂等 upsert）。
        days: 趋势因子回看的日线根数（默认 200；回填历史评分时可调小以提速）。

    Returns:
        评分对象；本地没有任何行情数据时返回 None。
    """
    target = trade_date
    if target is None:
        with_bars = _latest_trade_date(settings, date.today())
        if with_bars is None:
            logger.warning("本地没有任何日线数据，无法评分。请先运行： python -m app.cli sync")
            return None
        target = with_bars

    lookback = days or settings.scoring.trend_lookback_days

    # 市场温度一天只变一次（收盘后 15:30/16:00 才有新行情），
    # 而看板一次请求就会问它好几遍（/pick 实测算 3 次）。
    # 所以在**计算层**加一道按交易日失效的进程内缓存，而不是在每个调用点各写一次。
    # 只缓存纯计算，不缓存 persist —— 落库是副作用，每次都要真的执行。
    from app.utils.cache import memo

    def _compute() -> MarketScoreSchema:
        ctx = ScoreContext(trade_date=target, settings=settings)
        logger.info(f"计算市场温度：{target}")

        trend, trend_detail = score_trend(ctx, target, days=lookback)
        volume, volume_detail = score_volume(ctx, target)
        valuation, valuation_detail = score_valuation(
            ctx, target, days=settings.scoring.valuation_lookback_days
        )
        capital, capital_detail = score_capital(ctx, target)
        sentiment, sentiment_detail = score_sentiment(ctx, target)

        scoring = settings.scoring
        #: 资金因子的量价分是否已并入趋势（M-24）
        capital_merged = False
        # ---- M-24：趋势与资金同源共线，合并为**一个**动量因子 ----
        #
        # 两个因子都用 000300/000905 的**价格与成交量**：趋势看均线位置、
        # 资金看量价配合。各占 0.30 + 0.15 = 0.45 的权重意味着
        # **动量暴露被隐性放大到 45%**，而用户看到的却是"两个独立因子"；
        # 行情走弱时两个同时变差，温度比真实更悲观（仓位建议系统性偏防守）。
        #
        # 现在合成一个动量分（均线位置 0.7 + 量价配合 0.3，权重相加），
        # 资金因子在明细里如实标为"已并入、不单独计分"——信息保留、
        # 双计消除、暴露显性化。任一子项无数据时不合并（不丢另一项的信息）。
        if not trend_detail.excluded and not capital_detail.excluded:
            merged = clamp(0.7 * trend + 0.3 * capital)
            trend_detail.score = round(merged, 4)
            trend_detail.note = (
                f"{trend_detail.note}；含量价配合 {capital:.0f}"
                f"（M-24：同源合并，均线位置 70% + 量价配合 30%）"
            )
            trend = merged
            capital_merged = True
            capital_detail.excluded = True
            capital_detail.weight = 0.0
            capital_detail.note = (
                "已并入趋势因子（M-24：两者同源于宽基指数的价与量，"
                "分列会造成动量双计），不单独计分"
            )

        weights = {
            "趋势": scoring.trend_weight
            + (scoring.capital_weight if capital_merged else 0.0),
            "量能": scoring.volume_weight,
            "估值": scoring.valuation_weight,
            "资金": 0.0 if capital_merged else scoring.capital_weight,
            "情绪": scoring.sentiment_weight,
        }
        weight_sum = sum(weights.values()) or 1.0
        factors = [
            trend_detail,
            volume_detail,
            valuation_detail,
            capital_detail,
            sentiment_detail,
        ]
        for factor in factors:
            # H-3：样本不足的因子权重按 0 计（它的分数只是占位，没有信息）。
            # 早先这里无条件覆盖成配置权重，于是 excluded 因子的中性 50 分
            # 照样按 0.20 计入总分——页面显示"未计入总分"、CLI 打印
            # "已退出加权"，数字却在偷偷参与。
            if factor.excluded:
                factor.weight = 0.0
            else:
                factor.weight = round(weights.get(factor.name, 0.0) / weight_sum, 4)

        # 总分只聚合**有效**因子，并按有效权重重归一：
        # 否则少一个因子，总分就被结构性稀释（低温市场被拉向 50）。
        active = [f for f in factors if not f.excluded]
        active_weight = sum(f.weight for f in active)
        if active_weight > 1e-9:
            total = clamp(sum(f.score * f.weight for f in active) / active_weight)
        else:
            total = NEUTRAL
            ctx.warn("所有因子均样本不足，温度按中性 50 处理（本次没有任何有效因子）")
        advice, advice_detail = position_advice(total, settings)

        # F09-4：温度本身建立在本地行情上，先自查新鲜度。
        # stale / unknown 不改变温度数值（那会污染历史序列），但必须
        # 在警告里说清「这个温度可能已过时」，下游据此冻结新开仓。
        try:
            from app.data.freshness import check_freshness

            fresh = check_freshness(settings, now=datetime.now())
            if fresh.level in ("stale", "unknown"):
                ctx.warn(
                    f"数据新鲜度 {fresh.level}（{fresh.message}）："
                    "温度与仓位建议基于旧数据，今日不应据此开新仓"
                )
            elif fresh.level == "warn":
                ctx.warn(f"数据滞后：{fresh.message}")
        except Exception as exc:  # noqa: BLE001 - 自查失败不应让评分失败
            ctx.warn(f"数据新鲜度检查失败（按未知处理）：{exc}")

        result = MarketScoreSchema(
            trade_date=target,
            total_score=round(total, 4),
            trend_score=round(trend, 4),
            volume_score=round(volume, 4),
            valuation_score=round(valuation, 4),
            capital_score=round(capital, 4),
            sentiment_score=round(sentiment, 4),
            position_advice=advice,
            factors=factors,
            detail={
                "仓位建议": advice_detail,
                "权重": weights,
                # 页面据此把"加权贡献"按有效权重重算，保证各因子贡献
                # 之和**正好等于**总分（H-3：退出加权的因子不占权重）
                "有效权重合计": round(active_weight, 4),
                "退出加权因子": [f.name for f in factors if f.excluded],
                "警告": ctx.warnings,
                **ctx.detail,
            },
        )
        logger.success(
            f"市场温度 {total:.1f} -> {advice}"
            f"（动量 {trend:.0f}／含量价 {capital:.0f} / 量能 {volume:.0f} / 估值 {valuation:.0f} / "
            f"情绪 {sentiment:.0f}）"
            + ("　※资金已并入动量" if capital_merged else "")
        )
        return result

    # 缓存键要带上看板可能变化的入参，否则不同参数会拿到同一个结果
    cache_key = (
        f"market_score:{target}:{lookback}:"
        f"{settings.scoring.trend_weight}:{settings.scoring.capital_weight}"
    )
    schema = memo(cache_key, _compute, day=target)

    logger.debug(f"市场温度 {schema.total_score} -> {schema.position_advice}（缓存命中时不重复打印 SUCCESS 行）")

    if persist:
        import json

        row = {
            "trade_date": target,
            "total_score": schema.total_score,
            "trend_score": schema.trend_score,
            "volume_score": schema.volume_score,
            "valuation_score": schema.valuation_score,
            "capital_score": schema.capital_score,
            "sentiment_score": schema.sentiment_score,
            "position_advice": schema.position_advice,
            "detail_json": json.dumps(schema.detail, ensure_ascii=False, default=str),
        }
        from app.db import get_engine, transaction

        with transaction(get_engine(settings)) as conn:
            upsert(market_score, [row], ["trade_date"], conn=conn)
    return schema


def market_score_history(settings: AppSettings, days: int = 60) -> list[dict[str, Any]]:
    """读取最近若干天的评分历史（Web 图表用）。"""
    stmt = text(
        """
        SELECT trade_date, total_score, trend_score, volume_score,
               valuation_score, capital_score, sentiment_score, position_advice
        FROM market_score ORDER BY trade_date DESC LIMIT :limit
        """
    )
    rows = read_df(stmt, {"limit": days})
    if rows.empty:
        return []
    rows = rows.sort_values("trade_date")
    for column in rows.columns:
        if column != "trade_date" and column != "position_advice":
            rows[column] = pd.to_numeric(rows[column], errors="coerce")
    return [
        {**record, "trade_date": pd.Timestamp(record["trade_date"]).date().isoformat()}
        for record in rows.to_dict("records")
    ]


__all__ = [
    "NEUTRAL",
    "TREND_INDICES",
    "ScoreContext",
    "clamp",
    "piecewise",
    "pct_rank",
    "score_trend",
    "score_volume",
    "score_valuation",
    "score_capital",
    "score_sentiment",
    "position_advice",
    "compute_market_score",
    "market_score_history",
]
