"""策略信号：双均线、均线+动量确认、以及基于市场温度的仓位联动信号。

信号口径（全部用**前复权**日线，避免除权跳空造成假信号）
------------------------------------------------------
* `dual-ma`：MA(fast) 上穿 MA(slow) -> buy；下穿 -> sell；否则 hold
* 趋势过滤：价格同时站上 MA(slow) 才算有效买入信号，避免空头排列中的假金叉
* 组合层：市场温度进入防守区间时，对权益类标的产出 rebalance（减仓）信号

所有信号都是**建议**，程序不会下单。

执行时点（L-26）
----------------
信号在 **T 日收盘后**用 T 日及之前的数据计算，`trade_date` 记 T 日。
**最早只能 T+1 执行**：按 T 日收盘价成交等于用收盘后才算出的信号
在同一收盘成交，是未来函数。看板/CLI 显示信号时会带上这句提示。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.config import AppSettings, normalize_code
from app.db import get_engine, read_df, transaction, upsert
from app.models import signals
from app.schemas import SignalSchema

#: RSI 超买/超卖阈值（Wilder 原始建议的常用值，M-11：早先是无文档理由的 75/25）
RSI_OVERBOUGHT = 70
RSI_OVERSOLD = 30

#: 基金 / ETF 独立技术择时用的双均线周期（F-TB1）。
#: NAV 比个股价格平滑、噪声低，短周期无意义，故用更长窗口；
#: 个股 / ETF 仍用 strategy.ma_fast / ma_slow（默认 20 / 60）。
FUND_MA_FAST = 60
FUND_MA_SLOW = 120

#: 信号执行时点提示（L-26）：T 日收盘生成，最早 T+1 执行
SIGNAL_EXECUTION_NOTE = "T 日收盘生成，最早 T+1 执行（不要按 T 日收盘价成交）"


def load_close_series(settings: AppSettings, code: str, *, adjust: str | None = None) -> pd.Series:
    """读取某标的的收盘价序列（索引为日期，升序）。

    复权口径默认按 `adjust_for_asset()` 推导，与写库口径一致。

    场外基金走 `fund_nav` 且用**累计净值口径**（分红再投资）：
    `market_score._load_bars` 只查 `daily_bars`，把基金代码传进去永远返回空帧，
    上层看到空序列就静默给「数据不足」——基金择时因此长期不出信号也不报错。
    用单位净值会把除息日当成暴跌（H-6），所以这里必须是 acc。
    """
    from app.analysis.market_score import _load_bars
    from app.analysis.prices import load_price_frame, resolve_asset_type
    from app.config import adjust_for_asset

    code = normalize_code(code)
    # 用 resolve_asset_type（查 instruments）而不是只看 config.yaml——
    # 后者对不在自选池列表里的代码默认返回 "stock"，会选错复权口径并静默返回空。
    asset_type = resolve_asset_type(settings, code)
    end = date.today()
    if asset_type == "fund":
        frame = load_price_frame(
            settings, code, start=end - timedelta(days=800 * 2), end=end, nav="acc"
        )
    else:
        use_adjust = adjust or adjust_for_asset(asset_type, settings.strategy.adjust)
        frame = _load_bars(settings, code, end, days=800, adjust=use_adjust)
    if frame.empty:
        logger.warning(f"[信号] {code}（{asset_type}）读不到价格序列，本次不发信号")
        return pd.Series(dtype=float)
    series = pd.Series(
        pd.to_numeric(frame["close"], errors="coerce").values,
        index=pd.to_datetime(frame["trade_date"]),
    ).dropna()
    return series


def moving_average_signal(
    series: pd.Series,
    *,
    fast: int = 20,
    slow: int = 60,
    require_trend: bool = True,
    confirm_days: int = 1,
) -> dict[str, Any]:
    """计算双均线信号（纯函数，便于单元测试）。

    Args:
        confirm_days: 交叉后需要连续保持在同侧的天数（L-27）。
            1 = 旧行为（只在交叉当天发信号）；2 = 多等一天确认，减少震荡市闪烁。
            默认 1 保持纯函数测试的语义不变，生产配置默认 2。

    Returns:
        {signal: buy/sell/hold, score, reason, fast_ma, slow_ma, price, cross}
    """
    confirm = max(1, int(confirm_days))
    min_bars = slow + max(2, confirm + 1)
    if series is None or len(series) < min_bars:
        return {
            "signal": "hold",
            "score": 0.0,
            "reason": f"数据不足（需要至少 {min_bars} 个交易日，实际 {0 if series is None else len(series)}）",
            "cross": None,
        }

    close = series.astype(float)
    ma_fast = close.rolling(fast).mean()
    ma_slow = close.rolling(slow).mean()

    prev_fast, prev_slow = ma_fast.iloc[-2], ma_slow.iloc[-2]
    curr_fast, curr_slow = ma_fast.iloc[-1], ma_slow.iloc[-1]
    price = float(close.iloc[-1])

    if not np.isfinite(prev_fast) or not np.isfinite(curr_slow):
        return {"signal": "hold", "score": 0.0, "reason": "均线尚未形成", "cross": None}

    confirm_note = ""
    if confirm == 1:
        golden = prev_fast <= prev_slow and curr_fast > curr_slow
        dead = prev_fast >= prev_slow and curr_fast < curr_slow
    else:
        fast_tail = ma_fast.iloc[-confirm:]
        slow_tail = ma_slow.iloc[-confirm:]
        if not np.isfinite(fast_tail).all() or not np.isfinite(slow_tail).all():
            return {"signal": "hold", "score": 0.0, "reason": "均线尚未形成", "cross": None}
        before_fast = ma_fast.iloc[-(confirm + 1)]
        before_slow = ma_slow.iloc[-(confirm + 1)]
        golden = (
            bool((fast_tail > slow_tail).all())
            and np.isfinite(before_fast)
            and before_fast <= before_slow
        )
        dead = (
            bool((fast_tail < slow_tail).all())
            and np.isfinite(before_fast)
            and before_fast >= before_slow
        )
        confirm_note = f"、连续 {confirm} 天确认"
    trend_ok = price > curr_slow
    # L-31：快慢均线的价差（不是价格对均线的标准乖离率 BIAS），命名写实
    ma_spread = (curr_fast / curr_slow - 1.0) if curr_slow else 0.0

    # 强度：快慢均线价差 + 价格相对慢线的位置，映射到 0-100
    strength = float(np.clip(50 + ma_spread * 500, 0, 100))

    if golden and (trend_ok or not require_trend):
        return {
            "signal": "buy",
            "score": round(strength, 2),
            "reason": (
                f"MA{fast}({curr_fast:.2f}) 上穿 MA{slow}({curr_slow:.2f})，"
                f"收盘 {price:.2f} {'站上' if trend_ok else '仍在'}慢线"
                f"（{confirm_note or '当日确认'}），金叉买入信号"
            ),
            "fast_ma": round(float(curr_fast), 4),
            "slow_ma": round(float(curr_slow), 4),
            "price": price,
            "cross": "golden",
        }
    if dead:
        return {
            "signal": "sell",
            "score": round(100 - strength, 2),
            "reason": (
                f"MA{fast}({curr_fast:.2f}) 下穿 MA{slow}({curr_slow:.2f})，"
                f"收盘 {price:.2f}（{confirm_note or '当日确认'}），死叉卖出信号"
            ),
            "fast_ma": round(float(curr_fast), 4),
            "slow_ma": round(float(curr_slow), 4),
            "price": price,
            "cross": "dead",
        }

    state = "多头" if curr_fast > curr_slow else "空头"
    return {
        "signal": "hold",
        "score": round(strength if curr_fast > curr_slow else 100 - strength, 2),
        "reason": (
            f"MA{fast}({curr_fast:.2f}) {'>' if curr_fast > curr_slow else '<'} "
            f"MA{slow}({curr_slow:.2f})，{state}排列，未出现穿越，继续持有/观望"
        ),
        "fast_ma": round(float(curr_fast), 4),
        "slow_ma": round(float(curr_slow), 4),
        "price": price,
        "cross": None,
    }


def rsi_signal(series: pd.Series, period: int = 14) -> dict[str, Any]:
    """RSI 超买超卖（辅助确认）。

    口径（M-11）：RSI 用 **Wilder 平滑**（`app.analysis.indicators.rsi`），
    与同花顺/TradingView/TA-Lib 一致——早先这里用简单移动平均，
    用户拿本地 RSI 与行情软件对不上会直接质疑数据质量。
    阈值用常用的 70/30（Wilder 原始建议），不再用无文档理由的 75/25。
    """
    if series is None or len(series) < period + 2:
        return {"rsi": None, "signal": "hold", "reason": "数据不足"}
    from app.analysis.indicators import rsi as wilder_rsi

    rsi_series = wilder_rsi(series.astype(float), period)
    value = rsi_series.iloc[-1] if len(rsi_series) else None
    if value is None or not np.isfinite(value):
        return {"rsi": None, "signal": "hold", "reason": "RSI 无法计算（价格无波动或数据不足）"}
    rsi = float(value)
    if rsi >= RSI_OVERBOUGHT:
        return {"rsi": round(rsi, 2), "signal": "sell", "reason": f"RSI {rsi:.1f} 进入超买区（≥{RSI_OVERBOUGHT}）"}
    if rsi <= RSI_OVERSOLD:
        return {"rsi": round(rsi, 2), "signal": "buy", "reason": f"RSI {rsi:.1f} 进入超卖区（≤{RSI_OVERSOLD}）"}
    return {"rsi": round(rsi, 2), "signal": "hold", "reason": f"RSI {rsi:.1f} 中性"}


def _confirmed_advice(advice: str, previous: str | None) -> str | None:
    """温度建议的滞后确认（L-27）：连续两天同向才发调仓信号。"""
    if not advice or previous is None:
        return None
    return advice if advice == previous else None


def _previous_market_advice(settings: AppSettings, day: date) -> str | None:
    """取上一交易日已落库的温度建议；没有记录返回 None（不猜）。"""
    try:
        frame = read_df(
            text(
                """
                SELECT position_advice FROM market_score
                WHERE trade_date < :day
                ORDER BY trade_date DESC LIMIT 1
                """
            ),
            {"day": day},
        )
    except Exception as exc:  # noqa: BLE001 - 读不到就不发滞后信号，不影响其它信号
        logger.debug(f"读取上一日温度建议失败（忽略）：{exc}")
        return None
    if frame.empty:
        return None
    value = frame.iloc[0]["position_advice"]
    return str(value) if value else None


def market_temperature_signals(
    settings: AppSettings,
    *,
    trade_date: date | None = None,
    market: Any = None,
) -> list[SignalSchema]:
    """基于市场温度的仓位联动信号（权益类减仓 / 基金加仓提示）。

    与 regime 的 hysteresis 对齐（L-27）：建议必须**连续两天同向**
    才生成调仓信号。第一天进入防守/进攻只记录温度，不催你立刻交易。

    Args:
        market: 已经算好的 MarketScoreSchema；传入可避免在日报流水线里重复评分。
    """
    from app.analysis.market_score import compute_market_score

    market = market or compute_market_score(settings, trade_date=trade_date, persist=False)
    if market is None:
        return []
    score = float(market.total_score)
    advice = market.position_advice
    previous = _previous_market_advice(settings, market.trade_date)
    if _confirmed_advice(advice, previous) is None:
        logger.debug(
            f"[信号] 温度建议 {advice} 未连续两天确认（上一日 {previous or '无记录'}），不生成调仓信号"
        )
        return []

    out: list[SignalSchema] = []
    equity_codes = settings.watchlist.stocks + settings.watchlist.etfs
    if advice == "防守":
        for code in equity_codes:
            out.append(
                SignalSchema(
                    trade_date=market.trade_date,
                    code=code,
                    signal_type="rebalance",
                    score=round(100 - score, 2),
                    reason=(
                        f"市场温度 {score:.1f} 进入防守区间（<40），"
                        f"建议把权益仓位压缩到 {settings.scoring.defend_stock_cap * 100:.0f}% 以内，"
                        f"债券基金不低于 {settings.scoring.defend_bond_floor * 100:.0f}%"
                        "（连续 2 天同向确认）"
                    ),
                    strategy="market-temperature",
                )
            )
    elif advice == "进攻":
        for code in settings.watchlist.funds:
            out.append(
                SignalSchema(
                    trade_date=market.trade_date,
                    code=code,
                    signal_type="rebalance",
                    score=score,
                    reason=(
                        f"市场温度 {score:.1f} 进入进攻区间（>70），权益可提至 "
                        f"{settings.scoring.attack_stock_cap * 100:.0f}% 上限，检视低弹性基金仓位"
                        "（连续 2 天同向确认）"
                    ),
                    strategy="market-temperature",
                )
            )
    return out


def generate_signals(
    settings: AppSettings,
    *,
    trade_date: date | None = None,
    codes: list[str] | None = None,
    persist: bool = True,
    include_market: bool = True,
    market: Any = None,
) -> list[SignalSchema]:
    """为自选池生成信号并（可选）入库。

    幂等：`signals` 表在 (trade_date, code, signal_type, strategy) 上有唯一约束，
    同一天重复运行只会更新理由与分数，不会产生重复行。

    Args:
        market: 已算好的市场评分；传入可避免重复评分（日报流水线会传）。
    """
    from app.analysis.market_score import _latest_trade_date

    target = trade_date
    if target is None:
        with_bars = _latest_trade_date(settings, date.today())
        target = with_bars or date.today()

    generated: list[SignalSchema] = []
    fast = settings.strategy.ma_fast
    slow = settings.strategy.ma_slow

    watch = settings.watchlist
    plan: list[tuple[str, str]] = []
    for code in watch.stocks:
        plan.append((normalize_code(code), "stock"))
    for code in watch.etfs:
        plan.append((normalize_code(code), "etf"))
    # F-TB1：基金（含 ETF/场外）纳入独立技术择时——此前被排除，只靠大盘温度联动。
    for code in watch.funds:
        plan.append((normalize_code(code), "fund"))
    if codes:
        wanted = {normalize_code(c) for c in codes}
        plan = [item for item in plan if item[0] in wanted]

    for code, asset_type in plan:
        try:
            # 不传 adjust：由 load_close_series 按资产类型推导（ETF/指数为 none），
            # 否则会与写库口径不一致，ETF 会查不到数据。
            series = load_close_series(settings, code)
            if series.empty:
                logger.debug(f"{code} 本地无日线，跳过信号")
                continue
            # 基金用更长双均线周期（NAV 平滑）；其余用策略配置周期。
            if asset_type == "fund":
                f_fast, f_slow = FUND_MA_FAST, FUND_MA_SLOW
            else:
                f_fast, f_slow = fast, slow
            result = moving_average_signal(
                series,
                fast=f_fast,
                slow=f_slow,
                confirm_days=int(getattr(settings.strategy, "signal_confirm_days", 2)),
            )
            rsi = rsi_signal(series)
            reason = result["reason"]
            if rsi["rsi"] is not None:
                reason = f"{reason}；{rsi['reason']}"
            # RSI 极值做一次确认：与均线信号冲突时降级为 hold
            signal_type = result["signal"]
            if signal_type == "buy" and rsi["signal"] == "sell":
                signal_type = "hold"
                reason += "；RSI 超买与买入信号冲突，暂缓"
            elif signal_type == "sell" and rsi["signal"] == "buy":
                signal_type = "hold"
                reason += "；RSI 超卖与卖出信号冲突，暂缓"
            reason = f"{reason}（{SIGNAL_EXECUTION_NOTE}）"

            generated.append(
                SignalSchema(
                    trade_date=target,
                    code=code,
                    signal_type=signal_type,
                    score=result["score"],
                    reason=reason,
                    strategy="dual-ma",
                )
            )
        except Exception as exc:  # 单个标的失败不影响整体
            logger.warning(f"{code} 信号生成失败：{type(exc).__name__}: {exc}")

    if include_market:
        try:
            generated.extend(market_temperature_signals(settings, trade_date=target, market=market))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"市场温度信号生成失败：{type(exc).__name__}: {exc}")

    if persist and generated:
        rows = [
            {
                "trade_date": s.trade_date,
                "code": s.code,
                "signal_type": s.signal_type,
                "score": s.score,
                "reason": s.reason,
                "strategy": s.strategy,
            }
            for s in generated
        ]
        with transaction(get_engine(settings)) as conn:
            upsert(
                signals,
                rows,
                ["trade_date", "code", "signal_type", "strategy"],
                ["score", "reason"],
                conn=conn,
            )
        logger.info(f"已生成并保存 {len(generated)} 条信号（{target}）")

    return generated


def load_signals(
    settings: AppSettings,
    *,
    trade_date: date | None = None,
    days: int = 30,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """读取历史信号。"""
    if trade_date:
        frame = read_df(
            text(
                """
                SELECT trade_date, code, signal_type, score, reason, strategy
                FROM signals WHERE trade_date = :day
                ORDER BY signal_type, code LIMIT :limit
                """
            ),
            {"day": trade_date, "limit": limit},
        )
    else:
        frame = read_df(
            text(
                """
                SELECT trade_date, code, signal_type, score, reason, strategy
                FROM signals
                WHERE trade_date >= :start
                ORDER BY trade_date DESC, signal_type, code LIMIT :limit
                """
            ),
            {"start": date.today() - timedelta(days=days), "limit": limit},
        )
    return frame.to_dict("records") if not frame.empty else []


__all__ = [
    "load_close_series",
    "moving_average_signal",
    "rsi_signal",
    "market_temperature_signals",
    "generate_signals",
    "load_signals",
]
