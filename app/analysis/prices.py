"""价格数据加载与通用指标（被 backtest、screener、sim 等模块共享，避免循环依赖）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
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

#: 日线读取的默认列。
#:
#: 不含 pre_close：涨跌幅与涨跌停都按交易所的**不复权**口径，价格列折算后
#: pre_close 只有在因子阶梯不变时才与前一交易日的 qfq 收盘相等，混用会制造假跳空。
#: 需要 pre_close 的调用方请显式传 columns。
BARS_COLUMNS: tuple[str, ...] = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "pct_chg",
)

#: 重建台账里表示「因子即最终口径」的状态（done = 有阶梯，no_events = 恒为 1）。
_FACTOR_READY_STATUSES: frozenset[str] = frozenset({"done", "no_events"})


def _read_bars(
    code: str,
    asset_type: str,
    adjust: str,
    columns: tuple[str, ...],
    *,
    start: date | None,
    end: date | None,
    engine: Any | None,
) -> pd.DataFrame:
    """按口径读一段日线（不做任何折算）。"""
    selected = ", ".join(("trade_date", *columns))
    sql = (
        f"SELECT {selected} FROM daily_bars "  # noqa: S608 - 列名来自本模块常量
        "WHERE code = :code AND asset_type = :asset_type AND adjust = :adjust"
    )
    if start is not None:
        sql += " AND trade_date >= :start"
    if end is not None:
        sql += " AND trade_date <= :end"
    sql += " ORDER BY trade_date"
    params: dict[str, Any] = {"code": code, "asset_type": asset_type, "adjust": adjust}
    if start is not None:
        params["start"] = start
    if end is not None:
        params["end"] = end
    return read_df(text(sql), params, engine=engine)


def _load_factor_info(
    code: str, asset_type: str, *, engine: Any | None = None
) -> tuple[pd.Series, str | None]:
    """读阶梯因子与重建台账状态。

    Returns:
        (按除权日升序的因子 Series, 台账 status)。台账没有行返回 None ——
        和 no_events 区分开：前者表示「还没重建」，后者表示「确实没有公司行动」。
    """
    params = {"code": code, "asset_type": asset_type}
    frame = read_df(
        text(
            "SELECT trade_date, hfq_factor FROM adj_factor_step "
            "WHERE code = :code AND asset_type = :asset_type ORDER BY trade_date"
        ),
        params,
        engine=engine,
    )
    steps = pd.Series(dtype="float64", name="hfq_factor")
    if not frame.empty and "hfq_factor" in frame.columns:
        dates = pd.to_datetime(frame["trade_date"])
        values = pd.to_numeric(frame["hfq_factor"], errors="coerce")
        steps = pd.Series(values.to_numpy(dtype="float64"), index=dates, name="hfq_factor")
        steps = steps.dropna()
    ledger = read_df(
        text(
            "SELECT status FROM adj_factor_build "
            "WHERE code = :code AND asset_type = :asset_type"
        ),
        params,
        engine=engine,
    )
    status: str | None = None
    if not ledger.empty and "status" in ledger.columns:
        value = ledger.iloc[0]["status"]
        status = str(value) if value else None
    return steps, status


def _normalise_bars(frame: pd.DataFrame) -> pd.DataFrame:
    """统一类型：日期转 datetime、数值列转浮点、丢掉没有收盘价的行。"""
    if frame.empty:
        return frame
    out = frame.copy()
    out["trade_date"] = pd.to_datetime(out["trade_date"])
    for column in out.columns:
        if column in {"trade_date", "adjust", "source", "asset_type"}:
            continue
        out[column] = pd.to_numeric(out[column], errors="coerce")
    if "close" in out.columns:
        out = out.dropna(subset=["close"])
    return out.sort_values("trade_date").reset_index(drop=True)


def load_bars(
    code: str,
    asset_type: str,
    *,
    start: date | None = None,
    end: date | None = None,
    adjust: str = "qfq",
    columns: Sequence[str] | None = None,
    engine: Any | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """读日线并返回**实际使用的口径**（方案 A：前复权在读取时现算）。

    为什么要有这一层：037 切读要求库里只存不复权价，前复权由
    raw × 阶梯因子 / 最后因子 现算（见 app/data/factor.py）。但历史读层
    各自拼 SQL、各自挑 adjust，切读时会同时踩到三类缺口：

    1. **2000 年前的存量 qfq**（raw 起点 2000-04-03）——raw 覆盖不到；
    2. **214 只只有 qfq 没有 raw 的股票**——算不出，只能读存量；
    3. **因子尚未重建完**（台账没有 done/no_events）——不能拿未复权价冒充 qfq。

    所以这里统一按「有了就现算、算不了就回退存量 qfq、再不行退不复权」三级
    处理，并把实际来源写进 meta（source / reason / fallback_rows），调用方不必再猜。

    Args:
        adjust: qfq / hfq / none。指数强制 none（没有因子）。
        columns: 需要的行情列（默认 BARS_COLUMNS）。
        engine: 复用调用方连接池；不传则用 app.db.read_df 的默认引擎。

    Returns:
        (frame, meta)。frame 列 = trade_date + columns（缺失列自动省略）；
        meta 至少含 adjust / source / factor_last / factor_steps / fallback_rows / reason。
    """
    from app.data.factor import PRICE_COLUMNS, apply_qfq, factor_for  # 延迟导入

    code = normalize_code(code)
    selected = tuple(columns) if columns else BARS_COLUMNS
    meta: dict[str, Any] = {
        "adjust": adjust,
        "source": "raw",
        "factor_last": None,
        "factor_steps": 0,
        "fallback_rows": 0,
        "reason": "",
    }
    if asset_type == "index" and adjust != "none":
        adjust = "none"
        meta["adjust"] = "none"
        meta["reason"] = "index_has_no_factor"

    if adjust == "none":
        frame = _normalise_bars(
            _read_bars(code, asset_type, "none", selected, start=start, end=end, engine=engine)
        )
        frame.attrs.update(meta)
        return frame, meta

    if adjust == "hfq":
        # 方案 A 只落阶梯因子、不再写 hfq 行；先读存量 hfq 兜底。
        frame = _normalise_bars(
            _read_bars(code, asset_type, "hfq", selected, start=start, end=end, engine=engine)
        )
        if frame.empty:
            frame = _normalise_bars(
                _read_bars(code, asset_type, "none", selected, start=start, end=end, engine=engine)
            )
            meta.update(adjust="none", reason="no_hfq")
        else:
            meta["source"] = "stored"
        frame.attrs.update(meta)
        return frame, meta

    raw = _normalise_bars(
        _read_bars(code, asset_type, "none", selected, start=start, end=end, engine=engine)
    )
    steps, status = _load_factor_info(code, asset_type, engine=engine)

    if raw.empty:
        stored = _normalise_bars(
            _read_bars(code, asset_type, "qfq", selected, start=start, end=end, engine=engine)
        )
        if not stored.empty:
            meta.update(adjust="qfq", source="stored", reason="no_raw")
        else:
            meta.update(adjust="none", source="empty", reason="no_raw_no_factor")
        stored.attrs.update(meta)
        return stored, meta

    factor_ready = bool(len(steps)) or status in _FACTOR_READY_STATUSES
    if factor_ready:
        frame = apply_qfq(raw, steps if len(steps) else None)
        if len(steps):
            # apply_qfq 以「frame 内最后一天」的因子为锚；不同窗口会得到不同的
            # qfq 水平（收益率不受影响，但跨窗口拼接会跳）。统一锚到阶梯最后一行。
            anchor = float(steps.iloc[-1])
            frame_anchor = float(factor_for([raw["trade_date"].max()], steps)[0])
            ratio = frame_anchor / anchor if anchor > 0 and frame_anchor > 0 else 1.0
            if abs(ratio - 1.0) > 1e-12:
                for column in PRICE_COLUMNS:
                    if column in frame.columns:
                        frame[column] = frame[column] * ratio
            meta["factor_last"] = anchor
            meta["factor_steps"] = len(steps)
        else:
            meta["factor_last"] = 1.0
        # raw 覆盖不到的早期日期（2000 年前）继续用存量 qfq 串起来。
        older_end = raw["trade_date"].min().date() - timedelta(days=1)
        stored = _normalise_bars(
            _read_bars(
                code,
                asset_type,
                "qfq",
                selected,
                start=start,
                end=older_end,
                engine=engine,
            )
        )
        if not stored.empty:
            frame = pd.concat([stored, frame], ignore_index=True)
            meta["fallback_rows"] = len(stored)
            meta["source"] = "raw+factor+legacy"
        else:
            meta["source"] = "raw+factor"
        meta["adjust"] = "qfq"
        frame.attrs.update(meta)
        return frame, meta

    # 因子还没重建：有存量 qfq 就先按存量（它有 qfq 语义），
    # 否则退到不复权并如实标注——绝不拿未复权价冒充前复权。
    stored = _normalise_bars(
        _read_bars(code, asset_type, "qfq", selected, start=start, end=end, engine=engine)
    )
    if not stored.empty:
        meta.update(adjust="qfq", source="stored", reason="factor_missing")
    else:
        stored = raw
        meta.update(adjust="none", source="raw", reason="factor_missing")
    stored.attrs.update(meta)
    return stored, meta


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
    # **先记下调用方请求的口径**：下面 load_bars 可能回退，之后就分不清
    # "用户指定"与"我们推导"了——早先因此把显式传入的 hfq 覆盖成库里的 none。
    adjust = adjust or adjust_for_asset(asset_type, settings.strategy.adjust)
    requested_adjust = adjust

    # 方案 A（2026-11-24）：前复权不再依赖库里预存的 qfq 行，而是
    # raw(adjust='none') × 阶梯因子 / 最后因子 现算；算不了的区间
    # （2000 年前、因子未重建）回退存量 qfq，读不到再退不复权。
    frame, meta = load_bars(code, asset_type, start=start, end=end, adjust=adjust)
    adjust = str(meta.get("adjust") or adjust)
    if frame.empty and adjust != "none":
        # 显式要 qfq、但库里既没有因子也没有存量 qfq 时退到不复权：
        # 静默返回空序列会让调用方只看到"没有信号"。
        fallback_frame, fallback_meta = load_bars(
            code, asset_type, start=start, end=end, adjust="none"
        )
        if not fallback_frame.empty:
            frame, meta, adjust = fallback_frame, fallback_meta, "none"
    # 复权口径不再静默：把「请求的口径 / 实际使用的口径 / 是否回退」挂在
    # frame.attrs 上，回测与报告可以直接读出来，不用只看日志。
    frame.attrs["adjust_requested"] = requested_adjust
    frame.attrs["adjust"] = adjust
    frame.attrs["adjust_fallback"] = bool(adjust != requested_adjust)
    frame.attrs["asset_type"] = asset_type
    # 读取来源（raw+factor / stored / raw）与因子信息——回测 notes 与排障都靠它
    frame.attrs.update(meta)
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
