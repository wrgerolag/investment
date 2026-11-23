"""回归：场外基金的价格帧必须把 `trade_date` 归一成 datetime。

背景（2026-11-04 实测）
----------------------
`load_price_frame` 的**股票分支**做了 `pd.to_datetime`，**基金分支**漏了。
库里 `fund_nav.nav_date` 是 DATE 类型，pandas 读出来是 `date` 对象（object dtype），
于是下游 `backtest.py` 的

    data["trade_date"].dt.to_period("M")

抛 `AttributeError: Can only use .dt accessor with datetimelike values`。

为什么这个 bug 能活很久：它被 `routes.py::safe()` 兜住了——基金页只是
**少显示一块「定投回测」**，HTTP 还是 200，控制台只有一行 warning。
"不报错但结果缺失"比直接 500 更难发现。所以这里锁死 dtype。
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from app.analysis import prices
from app.config import AppSettings


def _frame() -> pd.DataFrame:
    """模拟 `read_df` 从 PostgreSQL 读出的形状：DATE 列是 `date` 对象。"""
    return pd.DataFrame(
        {
            "nav_date": [date(2026, 1, 2), date(2026, 1, 5), date(2026, 1, 6)],
            "unit_nav": [1.0000, 1.0100, 1.0200],
            "acc_nav": [1.0000, 1.0100, 1.0200],
            "daily_return": [0.0, 1.0, 0.99],
        }
    )


def test_fund_trade_date_is_datetime(monkeypatch):
    monkeypatch.setattr(prices, "read_df", lambda *a, **k: _frame())
    monkeypatch.setattr(prices, "resolve_asset_type", lambda settings, code: "fund")

    settings = AppSettings(start_date="2024-01-01", watchlist={"funds": ["110022"]})
    out = prices.load_price_frame(settings, "110022")

    assert not out.empty
    assert pd.api.types.is_datetime64_any_dtype(out["trade_date"]), (
        "基金分支必须把 trade_date 转成 datetime，否则下游 .dt 访问器会抛异常"
    )
    # .dt 能跑通就是最直接的证据
    assert out["trade_date"].dt.to_period("M").iloc[0] == pd.Period("2026-01", freq="M")
