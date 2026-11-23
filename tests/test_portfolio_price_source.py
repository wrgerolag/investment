"""#30 持仓估值的价格源回归（docs/deferred-landing-design-2026-11-18.md §10）。

真库里 `000960` 既是**锡业股份**（stock，日线 25.65）又是**招商医药健康产业股票**
（fund，净值 2.479）；`000411` 同样股/基双身份。修复前 `latest_prices` 把净值查询
铺到**全部**请求代码上、且写在日线之后无条件覆盖，于是股票被按基金净值估值
（市值低估 90.33%，`adjust_position` 折算份额多算 10.35 倍）。

这里的 canned 数据就是真库那两行的值，断言三件事：
**取到的价**、**被查询的代码集合**、**返回键集合**。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import pytest

from app.analysis import portfolio
from app.config import AppSettings

#: 日线（股票 / ETF）：code, trade_date, close, source
BARS: list[dict[str, Any]] = [
    {"code": "000960", "trade_date": date(2026, 10, 16), "close": 25.65, "source": "baostock"},
    {"code": "000411", "trade_date": date(2026, 10, 21), "close": 9.69, "source": "baostock"},
    {"code": "600000", "trade_date": date(2026, 11, 17), "close": 10.20, "source": "akshare"},
    {"code": "510300", "trade_date": date(2026, 11, 17), "close": 4.123, "source": "akshare"},
]

#: 净值（场外基金）：code, nav_date, unit_nav, source
NAVS: list[dict[str, Any]] = [
    {"code": "000960", "nav_date": date(2026, 10, 16), "unit_nav": 2.479, "source": "akshare"},
    {"code": "000411", "nav_date": date(2026, 11, 16), "unit_nav": 2.579, "source": "akshare"},
    {"code": "009267", "nav_date": date(2026, 11, 16), "unit_nav": 1.0234, "source": "akshare"},
    {"code": "510300", "nav_date": date(2026, 11, 16), "unit_nav": 4.100, "source": "akshare"},
]


@pytest.fixture
def wl_settings(settings: AppSettings) -> AppSettings:
    """真库的自选基金池里就有 000411（股/基双身份），测试配置默认只有 110022。"""
    clone = settings.model_copy(deep=True)
    clone.watchlist.funds = ["000411", "110022"]
    return clone


def _fake_db(monkeypatch, *, bars=None, navs=None) -> dict[str, list[str]]:
    """把 read_df 换成按 SQL 目标表分发的 canned 数据，并记录每次查询的代码集合。"""
    queried: dict[str, list[str]] = {"daily_bars": [], "fund_nav": []}
    bar_rows = BARS if bars is None else bars
    nav_rows = NAVS if navs is None else navs

    def fake_read_df(stmt, params=None, **kwargs):
        sql = str(stmt)
        codes = list((params or {}).get("codes") or [])
        if "FROM fund_nav" in sql:
            queried["fund_nav"].extend(codes)
            rows = [r for r in nav_rows if r["code"] in codes]
            return pd.DataFrame(rows, columns=["code", "nav_date", "unit_nav", "source"])
        queried["daily_bars"].extend(codes)
        rows = [r for r in bar_rows if r["code"] in codes]
        return pd.DataFrame(rows, columns=["code", "trade_date", "close", "source"])

    monkeypatch.setattr(portfolio, "read_df", fake_read_df)
    return queried


def test_stock_with_same_code_fund_is_valued_by_daily_bar(monkeypatch, wl_settings) -> None:
    """锡业股份（stock）必须用 25.65 的日线收盘，不能被同代码基金净值 2.479 顶掉。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["000960"], asset_types={"000960": "stock"})

    assert prices["000960"]["price"] == pytest.approx(25.65)
    assert prices["000960"]["price_date"] == date(2026, 10, 16)
    assert prices["000960"]["source"] == "baostock"


def test_stock_not_in_fund_watchlist_is_not_overwritten_by_nav(monkeypatch, wl_settings) -> None:
    """调用方没传 asset_type 时也一样：000960 不在自选基金池，就该走日线。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["000960"])

    assert prices["000960"]["price"] == pytest.approx(25.65)


def test_etf_is_valued_by_daily_bar_even_when_nav_exists(monkeypatch, wl_settings) -> None:
    """场内 ETF 用成交价，不用净值——两者小数位与口径都不同。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["510300"], asset_types={"510300": "etf"})

    assert prices["510300"]["price"] == pytest.approx(4.123)
    assert prices["510300"]["price_date"] == date(2026, 11, 17)


def test_watchlist_fund_still_uses_nav(monkeypatch, wl_settings) -> None:
    """自选基金池里的场外基金口径不变：仍取最新单位净值。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["000411"])

    assert prices["000411"]["price"] == pytest.approx(2.579)
    assert prices["000411"]["price_date"] == date(2026, 11, 16)


def test_fund_holding_outside_watchlist_uses_nav(monkeypatch, wl_settings) -> None:
    """手工录入、不在自选池里的场外基金，按持仓自己的 asset_type 也能取到净值。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["009267"], asset_types={"009267": "fund"})

    assert prices["009267"]["price"] == pytest.approx(1.0234)
    assert prices["009267"]["source"] == "akshare"


def test_fund_without_nav_is_not_priced_by_daily_bar(monkeypatch, wl_settings) -> None:
    """净值缺失时**不得**退回同码股票日线：基金价格只来自 fund_nav。

    000411 的同码股票当天收盘 9.69，基金净值 2.579——用 9.69 顶替会让市值
    虚高 3.75 倍，而且看起来完全正常。缺价要显式暴露，不能静默换源。
    """
    queried = _fake_db(monkeypatch, navs=[])

    prices = portfolio.latest_prices(wl_settings, ["000411"], asset_types={"000411": "fund"})

    assert "000411" not in prices, "取不到净值时必须缺价，不能拿日线兜底"
    assert "000411" not in queried["daily_bars"], "基金代码不应再被送进 daily_bars"


def test_returned_keys_never_exceed_requested(monkeypatch, wl_settings) -> None:
    """兜底查询过去遍历整个自选基金池，请求 600000 会多返回一个 000411 键。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["600000"])

    assert set(prices) == {"600000"}


def test_nav_query_does_not_touch_stock_codes(monkeypatch, wl_settings) -> None:
    """净值查询只该覆盖请求集合里的场外基金，不该把股票也铺进去。"""
    queried = _fake_db(monkeypatch)

    portfolio.latest_prices(wl_settings, ["000960", "600000"], asset_types={"000960": "stock"})

    assert "000960" not in queried["fund_nav"]
    assert "600000" not in queried["fund_nav"]
    assert set(queried["daily_bars"]) == {"000960", "600000"}


def test_position_views_uses_each_row_asset_type(monkeypatch, wl_settings) -> None:
    """持仓视图必须把每行自己的 asset_type 传下去：同代码的股票与基金各按各的口径。"""
    _fake_db(monkeypatch)
    rows = [
        {
            "id": 1,
            "code": "000960",
            "name": "锡业股份",
            "asset_type": "stock",
            "shares": 1000.0,
            "cost_price": 20.0,
            "buy_date": date(2026, 9, 1),
            "target_weight": None,
            "min_holding_days": None,
            "notes": None,
        },
        {
            "id": 2,
            "code": "000411",
            "name": "景顺长城优质成长股票A",
            "asset_type": "fund",
            "shares": 1000.0,
            "cost_price": 2.5,
            "buy_date": date(2026, 9, 1),
            "target_weight": None,
            "min_holding_days": None,
            "notes": None,
        },
    ]
    monkeypatch.setattr(portfolio, "load_positions", lambda s: rows)
    monkeypatch.setattr(portfolio, "instrument_names", lambda s: {})

    views, total = portfolio.position_views(wl_settings)

    by_code = {v.code: v for v in views}
    assert by_code["000960"].price == pytest.approx(25.65)
    assert by_code["000960"].market_value == pytest.approx(25650.0)
    assert by_code["000960"].price_source == "现价"
    assert by_code["000411"].price == pytest.approx(2.579)
    assert by_code["000411"].market_value == pytest.approx(2579.0)
    assert total == pytest.approx(25650.0 + 2579.0)


def test_position_views_same_code_two_identities_get_two_prices(monkeypatch, wl_settings) -> None:
    """portfolio 唯一键是 (code, asset_type)：同代码的股票与基金两条持仓各按各的口径。"""
    _fake_db(monkeypatch)
    base = {
        "shares": 1000.0,
        "buy_date": date(2026, 9, 1),
        "target_weight": None,
        "min_holding_days": None,
        "notes": None,
    }
    rows = [
        {"id": 1, "code": "000960", "name": "锡业股份", "asset_type": "stock", "cost_price": 20.0, **base},
        {
            "id": 2,
            "code": "000960",
            "name": "招商医药健康产业股票",
            "asset_type": "fund",
            "cost_price": 2.5,
            **base,
        },
    ]
    monkeypatch.setattr(portfolio, "load_positions", lambda s: rows)
    monkeypatch.setattr(portfolio, "instrument_names", lambda s: {})

    views, total = portfolio.position_views(wl_settings)

    assert [v.price for v in views] == [pytest.approx(25.65), pytest.approx(2.479)]
    assert total == pytest.approx(25650.0 + 2479.0)


def test_position_view_flags_missing_fund_nav(monkeypatch, wl_settings) -> None:
    """基金缺净值时：按成本价暂估，但视图必须写清「缺哪一天净值」。"""
    queried = _fake_db(monkeypatch, navs=[])
    rows = [
        {
            "id": 2,
            "code": "000411",
            "name": "景顺长城优质成长股票A",
            "asset_type": "fund",
            "shares": 1000.0,
            "cost_price": 2.5,
            "buy_date": date(2026, 9, 1),
            "target_weight": None,
            "min_holding_days": None,
            "notes": None,
        }
    ]
    monkeypatch.setattr(portfolio, "load_positions", lambda s: rows)
    monkeypatch.setattr(portfolio, "instrument_names", lambda s: {})

    views, total = portfolio.position_views(wl_settings)

    view = views[0]
    assert view.price == pytest.approx(2.5), "缺价时按成本价暂估，保证总市值可展示"
    assert total == pytest.approx(2500.0)
    assert view.price_source.startswith("缺 "), "必须显式说明缺哪一天"
    assert "净值" in view.price_source
    assert "000411" not in queried["daily_bars"], "基金缺价不得跨资产取股票日线"
