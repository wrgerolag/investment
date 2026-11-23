"""股票池：自选股票一览（价格口径指标）。

与基金池（`app/analysis.fund.fund_summary`）对称：基金用含分红的净值收益指数
算年化 / 夏普 / 回撤；股票直接用日线收盘价（已按资产类型复权）算同样的指标。
两者共用 `fund_metrics` / `window_return`（它们只关心一个价格序列，与资产类别无关）。

设计取舍（避免重复造轮子，也避免沉默失败）
-----------------------------------------
* 不另写一套股票评分：评分的唯一真源是 `app.analysis.screener.InstrumentScreener`，
  股票池页的「评分概览」直接复用它（`asset_types=["stock"]`、不联网精算），
  只把结果按自选池代码过滤出来展示。
* 本模块只负责「池子本身」——每只自选股票的最新价与风险收益指标，
  让用户在菜单里就能看到自己的股票池长什么样，而不必先去筛选器。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pandas as pd
from sqlalchemy import text

from app.analysis.prices import get_instrument_name, load_price_frame
from app.analysis.series import price_metrics as fund_metrics
from app.analysis.series import window_return
from app.config import AppSettings, normalize_code
from app.db import get_engine, read_df

#: 股票指标取最近 5 年日线（足够算年化 / 夏普 / 回撤；更早的数据只会拖慢查询）。
_PRICE_WINDOW_DAYS = 365 * 5


def _category_of(settings: AppSettings, code: str) -> str:
    """读股票在 `universe` 表里的类别；读不到（没同步过）就回退「其他」。"""
    try:
        frame = read_df(
            text("SELECT category FROM universe WHERE code = :code AND asset_type = 'stock'"),
            {"code": code},
            engine=get_engine(settings),
        )
        if not frame.empty:
            return str(frame.iloc[0]["category"] or "其他")
    except Exception:  # noqa: BLE001 - 类别只是展示用，拿不到不影响主流程
        pass
    return "其他"


def stock_summary(settings: AppSettings) -> list[dict[str, Any]]:
    """自选股票一览（看板股票池页用）。

    对 `settings.watchlist.stocks` 里的每一只，用日线收盘价算：
    最新价、近 1 年收益、年化、最大回撤、夏普。样本不足时这些字段为 None
    （界面显示「数据不足」），而不是给一个会吓到人或骗到人的荒谬值。
    """
    rows: list[dict[str, Any]] = []
    for raw in settings.watchlist.stocks:
        code = normalize_code(raw)
        name = get_instrument_name(settings, code)
        category = _category_of(settings, code)
        base: dict[str, Any] = {
            "code": code,
            "name": name,
            "category": category,
            "last_price": None,
            "price_date": None,
            "days": 0,
            "ret_1y": None,
            "annual_return": None,
            "max_drawdown": None,
            "sharpe": None,
            "volatility": None,
        }
        try:
            frame = load_price_frame(
                settings, code, start=date.today() - timedelta(days=_PRICE_WINDOW_DAYS)
            )
        except Exception as exc:  # 单只失败不影响整体（与 fund_summary 一致）
            # 单只股票读不到价格（未同步 / 代码错）时静默降级为该行 None，
            # 而不是让整页 500——这与基金页的处理方式一致。
            from loguru import logger

            logger.warning(f"股票 {code} 价格读取失败：{type(exc).__name__}: {exc}")
            rows.append(base)
            continue

        if frame.empty or "close" not in frame.columns:
            rows.append(base)
            continue

        close = pd.to_numeric(frame["close"], errors="coerce").dropna()
        if close.empty:
            rows.append(base)
            continue
        series = pd.Series(close.values, index=pd.to_datetime(frame["trade_date"]))
        series = series[series > 0]
        if series.empty:
            rows.append(base)
            continue

        metrics = fund_metrics(series)
        r1y = window_return(series, 12)
        base.update(
            {
                "last_price": round(float(series.iloc[-1]), 2),
                "price_date": series.index[-1].date(),
                "days": metrics["days"],
                "ret_1y": round(r1y, 6) if r1y is not None else None,
                "annual_return": metrics["annual_return"],
                "max_drawdown": metrics["max_drawdown"],
                "sharpe": metrics["sharpe"],
                "volatility": metrics["volatility"],
            }
        )
        rows.append(base)
    return rows


__all__ = ["stock_summary"]
