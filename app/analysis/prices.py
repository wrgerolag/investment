"""价格数据加载与通用指标（被 backtest、screener、sim 等模块共享，避免循环依赖）。"""

from __future__ import annotations

from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sqlalchemy import text

from app.config import INDEX_NAMES, AppSettings, adjust_for_asset, normalize_code
from app.db import read_df
from app.utils.numbers import TRADING_DAYS_PER_YEAR

#: 无风险利率（年化），用于夏普比率
RISK_FREE_RATE = 0.02

#: 样本不足这么多交易日时不给年化（避免把短期表现年化成假象）。
#: 与 `app/sim/metrics.py` / `app/analysis/series.py` 的同名常量保持一致（同为 60）。
MIN_DAYS_FOR_ANNUALIZED = 60

#: 资产类型解析缓存：code -> asset_type。
#: 一个进程里标的类型不会变（要么在 instruments 表里，要么在 config 里），
#: 所以缓存到进程结束即可。
_ASSET_TYPE_CACHE: dict[str, str] = {}

#: 场外基金"每份分红"阈值的遗留常量。
#:
#: ETF-only 迁移后场外净值序列不再入库，分红还原已与主链路无关；
#: 保留常量只为历史测试仍能 import。
DIVIDEND_MIN_PER_SHARE: float = 0.005


def detect_dividends(frame: pd.DataFrame) -> pd.Series:
    """场外基金分红还原（**已停用**，ETF-only 后不再参与任何计算）。

    历史实现按 `nav_date` / `unit_nav` / `daily_return` 三列，用官方日增长率
    反推每份分红（H-6：单位净值把除息日当暴跌）。场外基金撤出主链路后
    `fund_nav` 不再写入，这里只保留签名供 `app/sim/engine.py` 等旧调用方
    import；调用一律返回空 Series，不抛错——避免遗留数据把整条链路打挂。
    """
    return pd.Series(dtype=float)


def _fund_close_series(frame: pd.DataFrame, *, nav: str = "unit") -> pd.Series:
    """场外基金净值口径（**已停用**，ETF-only 后无任何调用方）。

    历史实现把单位净值换算成"分红再投资"全收益序列（H-6）。场外基金撤出
    主链路后 fund_nav 不再写入；保留签名只为历史测试
    `tests/test_backtest_fund_nav.py` 仍能 import，调用即报错。
    """
    raise RuntimeError("场外基金已停用（ETF-only）")


def resolve_asset_type(settings: AppSettings, code: str) -> str:
    """解析标的的**真实**资产类型，优先查 `instruments` 表。

    为什么不能只看 config.yaml
    --------------------------
    `settings.watchlist.asset_type_of(code)` **默认返回 "stock"**：
    只要 code 不在 config.yaml 的四张列表里就当股票。于是：
      * 库里已同步的 518880（黄金 ETF）被判成股票，
      * 读路径去查 `adjust='qfq'`，而实际存的是 `'none'`，
      * **返回 0 行**——调用方看到空序列会静默"没有信号"而不是报错。
    实测 17 个有数据的标的里 **11 个**读不到。

    解析顺序：`instruments` 表 -> 指数内置名 -> config.yaml 自选池。
    查库失败时退回 config（不让看板因为一次查库失败而整页打挂）。
    """
    code = normalize_code(code)
    cached = _ASSET_TYPE_CACHE.get(code)
    if cached:
        return cached

    resolved: str | None = None

    # ---- 证据强度从高到低 ----
    # A 股代码与基金代码都是 6 位数字，同一代码**确实可能同时是股票和基金**
    # （`000001` = 平安银行 + 华夏成长混合），甚至**同时是指数**
    # （`000001` 还是上证指数）。所以"查库拿第一行"会随机给出一种，
    # 不排序的 `LIMIT 1` 结果更是不稳定。按下面顺序判定：

    # 1) **用户显式声明**（config.yaml 的四张列表）——最权威的意图表达。
    #    用户把 510300 放在 `etfs:` 里，就不该被库里的其它类型行、
    #    也不该被内置指数名翻掉。
    declared = settings.watchlist.asset_type_of(code)
    # `asset_type_of` 找不到时兜底返回 "stock"，所以只有非 stock 才是"真的声明过"
    if declared and declared != "stock":
        resolved = declared

    if resolved is None:
        # 2) **数据落在哪张表**：有日线的是场内（ETF-only 后场外基金已停用）。
        #    这比"名片上写的是什么"更可靠——数据在哪里就按哪边的口径读。
        #
        #    注意：探测到有日线**只说明是场内**，不能区分股票/ETF/指数，
        #    所以后面还要问 `instruments`。
        try:
            frame = read_df(
                text(
                    """
                    SELECT
                        EXISTS (SELECT 1 FROM daily_bars b WHERE b.code = :code) AS has_bars
                    """
                ),
                {"code": code},
            )
            # **显式判空 + 容忍缺列**，不要靠异常兜底。
            # 实测踩到：测试桩返回 `pd.DataFrame()`（无列）时，
            # `row["has_bars"]` 抛 KeyError -> 被下面的 `except` 吞掉 ->
            # 静默退化成"探测不到" -> 走到内置指数名分支 -> 类型判错。
            # 一个 KeyError 能把整条判定链带偏，而且**不报错**。
            if frame is not None and not frame.empty:
                has_bars = bool(frame.iloc[0].get("has_bars", False))
                if has_bars:
                    resolved = _asset_type_from_instruments(settings, code) or "stock"
        except Exception as exc:  # noqa: BLE001 - 查库失败退回 config
            logger.debug(f"[行情] 判定 {code} 的资产类型失败，退回自选池配置：{exc}")

    if resolved is None:
        # 3) 内置指数名表。
        #
        #    ⚠️ 必须排在**用户声明与数据探测之后**：内置表用裸代码当键，
        #    而指数代码与股票代码会撞车（`000001` 既是上证指数也是平安银行）。
        #    实测踩到：自选池里的 000001（平安银行，qe 复权）被判成指数
        #    （指数口径是 none），于是按错口径读 -> 静默返回空序列。
        if code in INDEX_NAMES:
            resolved = "index"

    if resolved is None:
        # 4) 最后退回 instruments 名片，再退回 config 兜底
        resolved = _asset_type_from_instruments(settings, code) or declared or "stock"

    _ASSET_TYPE_CACHE[code] = resolved
    return resolved


#: `instruments` 里同类候选的优先顺序。
#: 一只标的只可能属于一类，但**同一代码可以跨类型存在**；
#: 有日线时按这个顺序挑"最像场内标的"的那类，且顺序固定（不随插入顺序变化）。
_ASSET_TYPE_PRIORITY = ("stock", "etf", "index")


def _asset_type_from_instruments(settings: AppSettings, code: str) -> str | None:
    """从 `instruments` 取资产类型；多行时**按固定优先级**挑，不依赖行顺序。"""
    try:
        frame = read_df(
            text(
                """
                SELECT asset_type FROM instruments
                WHERE code = :code
                ORDER BY array_position(ARRAY['stock','etf','index']::text[], asset_type)
                LIMIT 1
                """
            ),
            {"code": code},
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[行情] 查询 {code} 的资产类型失败：{exc}")
        return None
    if frame.empty:
        return None
    value = frame.iloc[0]["asset_type"]
    return str(value) if value else None


def clear_asset_type_cache() -> int:
    """清空资产类型缓存（标的增删后应调用）。"""
    count = len(_ASSET_TYPE_CACHE)
    _ASSET_TYPE_CACHE.clear()
    return count


def load_price_frame(
    settings: AppSettings,
    code: str,
    *,
    start: date | None = None,
    end: date | None = None,
    adjust: str | None = None,
    asset_type: str | None = None,
) -> pd.DataFrame:
    """读价格序列：股票/ETF/指数统一用 daily_bars。

    复权口径默认按 `adjust_for_asset()` 推导（**指数为 none，ETF 与股票按配置**，
    M-12），与写库时的口径保持一致 —— 两边不一致会造成「已同步却查不到」的静默失败。

    **并且会按库里实际存在的口径兜底**（见 `_resolve_adjust`）：
    早先只用 `settings.watchlist.asset_type_of(code)` 推导，而它**默认返回
    "stock"**——不在 config.yaml 四张列表里的 code 会被当成股票去查
    `adjust='qfq'`，而库里存的可能是 `'none'`，于是**返回 0 行**。
    实测 17 个有数据的标的里 11 个读不到，包括黄金腿 518880/159934。
    更糟的是调用方看到空序列会静默返回"没有信号"，而不是报错。

    Args:
        asset_type: 调用方已知的资产类型（如持仓行自带）。不传则按
            `resolve_asset_type()` 解析。**必须用类型过滤 `daily_bars`**：
            000905 的 none 是指数、qfq 是厦门港务股票，只按 code 取会把
            两套序列混在一起（指数收盘六千量级 vs 股票个位数）。
    """
    code = normalize_code(code)
    asset_type = asset_type or resolve_asset_type(settings, code)
    # **先记下调用方有没有显式指定口径**。下面会把 adjust 重新赋值，
    # 之后就分不清"用户指定"与"我们推导"了——早先因此把显式传入的
    # hfq 覆盖成库里的 none（测试 test_explicit_adjust_still_wins 抓到的）。
    explicit = adjust is not None
    adjust = adjust or adjust_for_asset(asset_type, settings.strategy.adjust)
    requested_adjust = adjust
    # 库里实际存了哪个口径就用哪个（仅在**未显式指定**时才校正）
    adjust = _resolve_adjust(code, adjust, own=not explicit, asset_type=asset_type)
    stmt = text(
        """
        SELECT trade_date, open, high, low, close, volume, amount
        FROM daily_bars
        WHERE code = :code AND adjust = :adjust AND asset_type = :asset_type
        """
        + (" AND trade_date >= :start" if start else "")
        + (" AND trade_date <= :end" if end else "")
        + " ORDER BY trade_date"
    )
    params = {"code": code, "adjust": adjust, "asset_type": asset_type}

    if start:
        params["start"] = start
    if end:
        params["end"] = end

    frame = read_df(stmt, params)
    if frame.empty and adjust != "none":
        # 显式要 qfq、但库里只有 none 时，早先会返回空序列（静默"没有信号"）。
        # 这里退到库里实际存在的口径，并把回退写进 attrs / 回测 notes。
        fallback = _resolve_adjust(code, adjust, own=True, asset_type=asset_type)
        if fallback != adjust:
            params["adjust"] = fallback
            frame = read_df(stmt, params)
            adjust = fallback
    # 复权口径不再静默：把「请求的口径 / 实际使用的口径 / 是否回退」挂在
    # frame.attrs 上，回测与报告可以直接读出来，不用只看日志。
    frame.attrs["adjust_requested"] = requested_adjust
    frame.attrs["adjust"] = adjust
    frame.attrs["adjust_fallback"] = bool(adjust != requested_adjust)
    frame.attrs["asset_type"] = asset_type
    if frame.empty:
        return frame
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    for column in ("open", "high", "low", "close", "volume", "amount"):
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.dropna(subset=["close"]).reset_index(drop=True)


def _resolve_adjust(
    code: str, wanted: str, *, own: bool = True, asset_type: str | None = None
) -> str:
    """按库里**实际存在**的复权口径校正。

    Args:
        code: 标的代码。
        wanted: 期望的口径。
        own: wanted 是否由本模块**推导**得到。
            True（默认）：推导值可能与库不符，以库为准并记警告。
            **False：调用方显式指定了口径，一律服从调用方**——
            早先这里只跳过了警告却仍然 `return actual`，
            把显式传入的 hfq 覆盖成了库里的 none。
        asset_type: 限定在同一种行情归属内探测。不限定的话，000905 的
            none（指数）与 qfq（股票）会被当成同一只标的的口径集合，
            进而把指数的 none 套到股票上。

    Returns:
        应当查询的口径。库里只有唯一口径且 `own=True` 时以库为准。
    """
    if not own:
        return wanted
    try:
        sql = "SELECT DISTINCT adjust FROM daily_bars WHERE code = :code"
        params: dict[str, Any] = {"code": normalize_code(code)}
        if asset_type:
            sql += " AND asset_type = :asset_type"
            params["asset_type"] = asset_type
        frame = read_df(text(sql), params)
    except Exception as exc:  # noqa: BLE001 - 读失败就沿用推导值
        logger.debug(f"[行情] 探测 {code} 的复权口径失败，沿用 {wanted}：{exc}")
        return wanted
    if frame.empty:
        return wanted
    available = {str(a) for a in frame["adjust"].tolist() if a}
    if not available or wanted in available:
        return wanted
    if len(available) == 1:
        actual = next(iter(available))
        logger.warning(
            f"[行情] {code} 推导的复权口径为 {wanted}，但库里只有 {actual}，"
            f"已按库里的 {actual} 读取（否则会静默返回空序列）"
        )
        return actual
    return wanted


def get_instrument_name(settings: AppSettings, code: str) -> str:
    """取标的名称（instruments 表 -> 指数内置名 -> 代码本身）。

    注意：`instruments` 现在按 (code, asset_type) 存，同一代码可能有多行
    （`000001` = 平安银行 + 华夏成长混合）。所以**先按解析出的资产类型取**，
    取不到再按固定优先级兜底——否则会随机给出另一类的名字，
    用户看到的就是"名字与代码对不上"。

    指数名**优先用内置表**：`000905` 既是中证 500（指数）也是厦门港务（股票），
    历史上 `instruments` 的指数行被股票名污染过（实测下拉框显示"厦门港务"）。
    指数只有 6 个常用代码、名称固定，静态表比任何"从库里读一行"都可靠。
    """
    code = normalize_code(code)
    try:
        asset_type = resolve_asset_type(settings, code)
        if asset_type == "index":
            static_name = INDEX_NAMES.get(code)
            if static_name:
                return static_name
        frame = read_df(
            text("SELECT name FROM instruments WHERE code = :code AND asset_type = :kind"),
            {"code": code, "kind": asset_type},
        )
        if frame.empty or not frame.iloc[0]["name"]:
            # 该类型下没有名字 -> 按固定优先级找任意一行的名字（总比显示代码好）
            frame = read_df(
                text(
                    """
                    SELECT name FROM instruments
                    WHERE code = :code AND name IS NOT NULL AND name <> ''
                    ORDER BY array_position(
                        ARRAY['stock','etf','index']::text[], asset_type)
                    LIMIT 1
                    """
                ),
                {"code": code},
            )
        if not frame.empty and frame.iloc[0]["name"]:
            return str(frame.iloc[0]["name"])
    except Exception:  # noqa: BLE001 - 表可能还没建
        pass
    return INDEX_NAMES.get(code, code)


def compute_metrics(
    equity: pd.Series,
    *,
    initial_cash: float,
    trade_count: int = 0,
    win_rate: float = 0.0,
) -> dict[str, float | None]:
    """由净值/权益曲线算全套指标。"""
    if equity is None or len(equity) < 2:
        return {
            "final_value": float(initial_cash),
            "total_return": 0.0,
            "annual_return": None,
            "max_drawdown": 0.0,
            "volatility": 0.0,
            "sharpe": 0.0,
        }

    equity = equity.astype(float)
    final_value = float(equity.iloc[-1])
    total_return = final_value / initial_cash - 1.0 if initial_cash else 0.0

    days = len(equity)
    years = days / TRADING_DAYS_PER_YEAR
    if days >= MIN_DAYS_FOR_ANNUALIZED and years > 0 and final_value > 0 and initial_cash > 0:
        annual_return = (final_value / initial_cash) ** (1 / years) - 1.0
    else:
        # 样本不足：年化的复利外推会把短期波动放大成假象，宁可给 None。
        annual_return = None

    daily_returns = equity.pct_change().dropna()
    volatility = (
        float(daily_returns.std(ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR)) if len(daily_returns) > 1 else 0.0
    )
    # 夏普用**算术**日收益均值年化后减无风险利率，再除以年化波动——
    # 与分母（算术标准差）同口径。早先用几何 CAGR 当分子，两个口径不匹配，
    # 会系统性低估夏普甚至**反号**（同类实现早先修过同一问题，实测四只基金反号）。
    if len(daily_returns) > 1 and volatility > 0:
        excess_daily = float(daily_returns.mean()) - RISK_FREE_RATE / TRADING_DAYS_PER_YEAR
        sharpe = float(excess_daily * TRADING_DAYS_PER_YEAR / volatility)
    else:
        sharpe = 0.0

    running_max = equity.cummax()
    drawdown = equity / running_max - 1.0
    # 统一符号：max_drawdown 是**负数**（0 ~ -1），与 sim/metrics、screener、
    # risk_overlay 的阈值口径一致；早先这里取 abs() 返回正数，和别处相反。
    max_drawdown = float(drawdown.min()) if len(drawdown) else 0.0

    return {
        "final_value": round(final_value, 4),
        "total_return": round(total_return, 6),
        "annual_return": round(float(annual_return), 6) if annual_return is not None else None,
        "max_drawdown": round(max_drawdown, 6),
        "volatility": round(volatility, 6),
        "sharpe": round(sharpe, 4),
    }


__all__ = [
    "RISK_FREE_RATE",
    "TRADING_DAYS_PER_YEAR",
    "DIVIDEND_MIN_PER_SHARE",
    "resolve_asset_type",
    "clear_asset_type_cache",
    "detect_dividends",
    "load_price_frame",
    "get_instrument_name",
    "compute_metrics",
]
