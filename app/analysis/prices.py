"""价格/净值数据加载与通用指标（被 backtest、fund、fund 模块共享，避免循环依赖）。"""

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
#: 与 `app/sim/metrics.py` / `app/analysis/fund.py` 的同名常量保持一致（同为 60）。
MIN_DAYS_FOR_ANNUALIZED = 60

#: 资产类型解析缓存：code -> asset_type。
#: 一个进程里标的类型不会变（要么在 instruments 表里，要么在 config 里），
#: 所以缓存到进程结束即可。
_ASSET_TYPE_CACHE: dict[str, str] = {}

#: 判定"每份分红"的最小金额。低于此值视为日增长率的舍入噪声。
#:
#: 为什么不设 0：`daily_return` 是**百分数存两位小数**（0.01% 分辨率），
#: 反推"应有净值"时会有 ±0.00005/净值 级别的误差。累加几百天就能攒出
#: 几个百分点的假分红——实测**不分红的 110020 被累加出 0.0290 元/份**。
#: 真实分红通常在 0.005~0.14 元/份（实测 009267 多为 0.010~0.016、
#: 008163 有过 0.14），所以 0.005 能干净地分开两者。
DIVIDEND_MIN_PER_SHARE: float = 0.005


def detect_dividends(frame: pd.DataFrame) -> pd.Series:
    """从基金净值帧里还原**每份分红金额**（按日期索引）。

    原理
    ----
    场外基金除息日 `unit_nav` 会下跌，但持有人拿到的钱没少。
    官方 `daily_return`（日增长率）**已包含分红**，所以：

        应有净值 = 昨净值 × (1 + 日增长率)
        每份分红 = max(0, 应有净值 − 实际净值)

    非除息日两者只差舍入噪声，被 `DIVIDEND_MIN_PER_SHARE` 滤掉。

    Args:
        frame: 含 `nav_date` / `unit_nav` / `daily_return` 的帧（`daily_return` 为百分数）。

    Returns:
        以 `nav_date` 为索引的每份分红 Series（非除息日为 0）。

    为什么必须处理分红（这是一个真实的功能性缺陷）
    ----------------------------------------------
    模拟仓原来只用 `unit_nav` 估值，**把分红当成了亏损**：
    持仓份额不变、净值下降、现金也不增加。实测 A 账户持有 009267 期间
    有 10 次分红共 0.0897 元/份、被当成亏损约 458 元（占本金 2.29%）；
    更严重的是这些假跌会打进 `peak_equity`/`drawdown`，**可能触发假止损**。

    Note:
        本函数住在 `prices.py`（而不是 `sim/engine.py`）：回测与模拟仓
        都要用同一套分红还原逻辑，**同一口径全库只保留一个实现**。
        早期它在 engine 里，回测因此没复用上（H-6：基金回测把除息日
        当成暴跌的根源之一）。
    """
    if frame is None or frame.empty:
        return pd.Series(dtype=float)
    data = frame.copy()
    # **必须校验列存在**：这个函数只对场外基金净值帧有意义
    # （需要有 unit_nav 与 daily_return）。不加守卫时，把 ETF 的日线帧
    # 传进来会 KeyError: 'unit_nav'——而且是在回测跑到一半才炸。
    required = {"nav_date", "unit_nav"}
    if not required.issubset(data.columns):
        return pd.Series(dtype=float)
    if "daily_return" not in data.columns or not data["daily_return"].notna().any():
        # 没有日增长率就无法区分"下跌"与"除息"——此时**不能**猜：
        # 把每个下跌日都当成分权会凭空造出现金流（早期行为）。
        return pd.Series(dtype=float)
    nav = pd.to_numeric(data["unit_nav"], errors="coerce")
    # 存档单位是百分数（见 models.py 列注释），除 100 转小数
    growth = pd.to_numeric(data["daily_return"], errors="coerce").fillna(0.0) / 100.0
    expected = nav.shift(1) * (1.0 + growth)
    dividend = (expected - nav).clip(lower=0.0).fillna(0.0)
    dividend = dividend.where(dividend >= DIVIDEND_MIN_PER_SHARE, 0.0)
    return pd.Series(dividend.to_numpy(), index=pd.to_datetime(data["nav_date"]))


def _fund_close_series(frame: pd.DataFrame, *, nav: str = "unit") -> pd.Series:
    """场外基金的价格序列口径。

    Args:
        nav: "unit" = 单位净值（**显示与真实申赎口径**，默认）；
             "acc"  = 累计净值口径（分红再投资，**回测口径**）。

    为什么回测必须用累计净值（H-6，一个真实的数据错误）
    ----------------------------------------------
    单位净值在除息日会下跌，但持有人的钱没少。用单位净值回测定投/网格/
    双均线时，**每一次分红都被记成一次暴跌**：TWR、IRR、最大回撤全部被污染，
    假跌还可能打进 peak_equity 触发假止损。项目自己的实测记录：
    "009267 期间 10 次分红被当成亏损约 458 元（占本金 2.29%）"。
    货币基金更严重——unit_nav 恒为 1.00，回测收益恒 ≈ 0。

    累计净值（acc_nav）= 单位净值 + 历史累计分红，正是"分红再投资"的
    全收益口径。部分行缺 acc_nav 时，用 `detect_dividends` 还原的
    累计分红补齐；有 acc_nav 的行还用来**校准偏移量**（还原值只覆盖
    装载窗口内的分红，缺窗口前的累计部分）。
    """
    unit = pd.to_numeric(frame["unit_nav"], errors="coerce")
    if nav != "acc":
        return unit

    acc = (
        pd.to_numeric(frame["acc_nav"], errors="coerce")
        if "acc_nav" in frame.columns
        else pd.Series(np.nan, index=frame.index)
    )
    if acc.notna().all():
        return acc

    # 缺 acc_nav：用日增长率复利出"窗口内全收益"，再加累计分红与校准偏移
    growth = pd.to_numeric(frame.get("daily_return"), errors="coerce")
    if growth is None or not growth.notna().any():
        growth = unit.pct_change() * 100.0  # 没有日增长率就用净值涨跌反推
    growth = growth.fillna(0.0) / 100.0
    tr_index = (1.0 + growth).cumprod()

    dividends = detect_dividends(frame)
    if not dividends.empty:
        cum_div = dividends.cumsum()
        by_nav_date = pd.Series(
            cum_div.to_numpy(),
            index=pd.to_datetime(frame["nav_date"]),
        )
        # 同一天可能有多行（极少见）：按日期聚合后再对齐
        by_nav_date = by_nav_date.groupby(level=0).last()
        aligned = by_nav_date.reindex(pd.to_datetime(frame["nav_date"])).to_numpy()
        base = unit.to_numpy() + np.nan_to_num(aligned, nan=0.0)
    else:
        base = tr_index.to_numpy()

    have = acc.notna().to_numpy()
    close = acc.to_numpy(dtype=float).copy()
    if have.any():
        # 用有 acc_nav 的行校准"窗口前累计分红"的偏移量
        offset = float(np.nanmedian(acc.to_numpy()[have] - base[have]))
        base = base + offset
        close[~have] = base[~have]
    else:
        # 完全没有 acc_nav：用窗口内全收益指数，缩放到单位净值末值
        # （收益只依赖价格比值，缩放不影响任何收益率指标）
        last_unit = float(unit.iloc[-1]) if len(unit) else 0.0
        last_tr = float(tr_index.iloc[-1]) if len(tr_index) else 0.0
        if last_unit > 0 and last_tr > 0:
            close = tr_index.to_numpy() * (last_unit / last_tr)
        else:
            close = unit.to_numpy()
    return pd.Series(close, index=frame.index)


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
        # 2) **数据落在哪张表**：有日线的是场内，有净值的是场外。
        #    这比"名片上写的是什么"更可靠——数据在哪里就按哪边的口径读。
        #
        #    注意：探测到有日线**只说明是场内**，不能区分股票/ETF/指数，
        #    所以后面还要问 `instruments`。
        try:
            frame = read_df(
                text(
                    """
                    SELECT
                        EXISTS (SELECT 1 FROM daily_bars b WHERE b.code = :code) AS has_bars,
                        EXISTS (SELECT 1 FROM fund_nav  n WHERE n.code = :code) AS has_nav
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
                has_nav = bool(frame.iloc[0].get("has_nav", False))
                if has_bars:
                    resolved = _asset_type_from_instruments(settings, code) or "stock"
                elif has_nav:
                    resolved = "fund"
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
_ASSET_TYPE_PRIORITY = ("stock", "etf", "index", "fund")


def _asset_type_from_instruments(settings: AppSettings, code: str) -> str | None:
    """从 `instruments` 取资产类型；多行时**按固定优先级**挑，不依赖行顺序。"""
    try:
        frame = read_df(
            text(
                """
                SELECT asset_type FROM instruments
                WHERE code = :code
                ORDER BY array_position(ARRAY['stock','etf','index','fund']::text[], asset_type)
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
    nav: str = "unit",
    asset_type: str | None = None,
) -> pd.DataFrame:
    """读价格序列：股票/ETF/指数用 daily_bars，场外基金用 fund_nav。

    复权口径默认按 `adjust_for_asset()` 推导（**指数为 none，ETF 与股票按配置**，
    M-12），与写库时的口径保持一致 —— 两边不一致会造成「已同步却查不到」的静默失败。

    **并且会按库里实际存在的口径兜底**（见 `_resolve_adjust`）：
    早先只用 `settings.watchlist.asset_type_of(code)` 推导，而它**默认返回
    "stock"**——不在 config.yaml 四张列表里的 code 会被当成股票去查
    `adjust='qfq'`，而库里存的可能是 `'none'`，于是**返回 0 行**。
    实测 17 个有数据的标的里 11 个读不到，包括黄金腿 518880/159934。
    更糟的是调用方看到空序列会静默返回"没有信号"，而不是报错。

    Args:
        nav: **仅场外基金有效**。"unit"（默认）= 单位净值，真实申赎与
            持仓展示口径；"acc" = 累计净值口径（分红再投资），回测专用——
            见 `_fund_close_series` 的说明（H-6：单位净值会把除息日记成暴跌）。
        asset_type: 调用方已知的资产类型（如持仓行自带）。不传则按
            `resolve_asset_type()` 解析。**必须用类型过滤 `daily_bars`**：
            000905 的 none 是指数、qfq 是厦门港务股票，只按 code 取会把
            两套序列混在一起（指数收盘六千量级 vs 股票个位数）。
    """
    code = normalize_code(code)
    asset_type = asset_type or resolve_asset_type(settings, code)
    is_fund = asset_type == "fund"
    # **先记下调用方有没有显式指定口径**。下面会把 adjust 重新赋值，
    # 之后就分不清"用户指定"与"我们推导"了——早先因此把显式传入的
    # hfq 覆盖成库里的 none（测试 test_explicit_adjust_still_wins 抓到的）。
    explicit = adjust is not None
    adjust = adjust or adjust_for_asset(asset_type, settings.strategy.adjust)
    requested_adjust = adjust
    if is_fund:
        # 注意：**不把 nav_date 别名成 trade_date**——`detect_dividends`
        # 需要原始列名；别名在下面算完 close 之后再改。
        stmt = text(
            """
            SELECT nav_date, unit_nav, acc_nav, daily_return
            FROM fund_nav WHERE code = :code
            """
            + (" AND nav_date >= :start" if start else "")
            + (" AND nav_date <= :end" if end else "")
            + " ORDER BY nav_date"
        )
        params: dict[str, Any] = {"code": code}
    else:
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
    if frame.empty and not is_fund and adjust != "none":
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
    frame.attrs["adjust"] = ("nav_acc" if nav == "acc" else "nav_unit") if is_fund else adjust
    frame.attrs["adjust_fallback"] = bool(not is_fund and adjust != requested_adjust)
    frame.attrs["asset_type"] = asset_type
    if frame.empty:
        return frame
    if is_fund:
        frame = frame.sort_values("nav_date").reset_index(drop=True)
        frame["unit_nav"] = pd.to_numeric(frame["unit_nav"], errors="coerce")
        if "acc_nav" in frame.columns:
            frame["acc_nav"] = pd.to_numeric(frame["acc_nav"], errors="coerce")
        if "daily_return" in frame.columns:
            frame["daily_return"] = pd.to_numeric(frame["daily_return"], errors="coerce")
        frame["close"] = _fund_close_series(frame, nav=nav)
        frame = frame.rename(columns={"nav_date": "trade_date"})
        # 必须和下面的股票分支一样归一成 datetime。
        # 早先这里直接返回，trade_date 保持库里读出的 `date` 对象（object dtype），
        # 于是下游 `data["trade_date"].dt.to_period("M")` 抛
        # `AttributeError: Can only use .dt accessor with datetimelike values`
        # ——基金页的「定投回测」区块因此长期空白，而页面只是少一块、不报错。
        frame["trade_date"] = pd.to_datetime(frame["trade_date"])
        return frame.dropna(subset=["close"]).reset_index(drop=True)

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
                        ARRAY['stock','etf','index','fund']::text[], asset_type)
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
    # 会系统性低估夏普甚至**反号**（fund.py 已修过同一问题，实测四只基金反号）。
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
