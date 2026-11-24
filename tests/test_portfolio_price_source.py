"""#30 持仓估值的价格源回归（docs/deferred-landing-design-2026-11-18.md §10）。

真库里 `000960` 既是**锡业股份**（stock，日线 25.65）又是**招商医药健康产业股票**
（fund，历史净值 2.479）；`000411` 同样股/基双身份。修复前 `latest_prices` 把净值
查询铺到**全部**请求代码上、且写在日线之后无条件覆盖，于是股票被按基金净值估值。

场外基金已停用（ETF-only）：`latest_prices` 现在**只读 daily_bars**，按每行的
asset_type 分组查询、不跨资产兜底，也不再查 `fund_nav`。基金身份取不到自己类型
的日线就缺价（视图按成本价暂估并标「缺行情」）。

这里断言三件事：**取到的价**、**被查询的代码/资产类型集合**、**返回键集合**。
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pandas as pd
import pytest

from app.analysis import portfolio
from app.config import AppSettings

#: 日线：code, trade_date, asset_type, close, source
#: 000960/000411 是真库里同时存在 stock 与 fund 身份的代码，这里只保留股票日线；
#: 基金身份没有对应 asset_type="fund" 的日线（场外净值已停用，不再进入价格源）。
BARS: list[dict[str, Any]] = [
    {"code": "000960", "trade_date": date(2026, 10, 16), "asset_type": "stock", "close": 25.65, "source": "baostock"},
    {"code": "000411", "trade_date": date(2026, 10, 21), "asset_type": "stock", "close": 9.69, "source": "baostock"},
    {"code": "600000", "trade_date": date(2026, 11, 17), "asset_type": "stock", "close": 10.20, "source": "akshare"},
    {"code": "510300", "trade_date": date(2026, 11, 17), "asset_type": "etf", "close": 4.123, "source": "akshare"},
]

@pytest.fixture
def wl_settings(settings: AppSettings) -> AppSettings:
    """自选基金池保留 000411：用来证明「场外基金已停用」后基金池不再改变价格源。"""
    clone = settings.model_copy(deep=True)
    clone.watchlist.funds = ["000411", "110022"]
    return clone


def _fake_db(monkeypatch, *, bars=None) -> dict[str, list[str]]:
    """把 read_df 换成按 SQL 目标表分发的 canned 数据，并记录每次查询的代码集合。

    daily_bars 必须按 `params["asset_type"]` 过滤：真实查询只取该资产类型的行，
    这样基金身份（asset_type="fund"）不会被同码股票日线顶替。fund_nav 恒返回
    空帧，只用来断言「不再有任何净值查询」。
    """
    queried: dict[str, list[str]] = {"daily_bars": [], "fund_nav": []}
    bar_rows = BARS if bars is None else bars

    def fake_read_df(stmt, params=None, **kwargs):
        sql = str(stmt)
        params = params or {}
        codes = list(params.get("codes") or [])
        if "FROM fund_nav" in sql:
            queried["fund_nav"].extend(codes)
            return pd.DataFrame(columns=["code", "nav_date", "unit_nav", "source"])
        kind = params.get("asset_type")
        queried["daily_bars"].extend(codes)
        rows = [
            r
            for r in bar_rows
            if r["code"] in codes and (kind is None or r["asset_type"] == kind)
        ]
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


def test_stock_without_asset_type_still_reads_daily_bar(monkeypatch, wl_settings) -> None:
    """调用方没传 asset_type 时也一样：只查日线（净值源已删，基金池不参与定价）。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["000960"])

    assert prices["000960"]["price"] == pytest.approx(25.65)


def test_etf_is_valued_by_daily_bar_even_when_nav_exists(monkeypatch, wl_settings) -> None:
    """场内 ETF 用成交价，不用净值——两者小数位与口径都不同。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["510300"], asset_types={"510300": "etf"})

    assert prices["510300"]["price"] == pytest.approx(4.123)
    assert prices["510300"]["price_date"] == date(2026, 11, 17)


def test_watchlist_fund_has_no_nav_price_source(monkeypatch, wl_settings) -> None:
    """场外基金已停用：即使 000411 在自选基金池，也不会再取净值。

    声明类型为 fund -> 按 asset_type="fund" 查 daily_bars；镜像里没有基金
    日线，所以缺价且不跨资产兜底。
    """
    queried = _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["000411"])

    assert "000411" not in prices, "净值源已删，基金身份不能凭空拿到价格"
    assert "000411" in queried["daily_bars"], "基金身份仍按自己的 asset_type 查日线"
    assert queried["fund_nav"] == [], "任何情况下都不该再查 fund_nav"


def test_fund_holding_outside_watchlist_not_priced_by_daily_bar(monkeypatch, wl_settings) -> None:
    """手工录入、不在自选池里的场外基金：只按自己的 asset_type 查日线，缺则缺价。"""
    queried = _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["009267"], asset_types={"009267": "fund"})

    assert "009267" not in prices
    assert "009267" in queried["daily_bars"]
    assert queried["fund_nav"] == []


def test_fund_identity_never_falls_back_across_asset_types(monkeypatch, wl_settings) -> None:
    """基金身份缺自己类型的日线时**不得**退回同码股票日线，也不查历史净值。

    000411 的同码股票收盘 9.69，旧行为用净值 2.579；现在基金身份既无日线
    也无净值源——缺价要显式暴露，不能静默换源。
    """
    queried = _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["000411"], asset_types={"000411": "fund"})

    assert "000411" not in prices
    assert "000411" in queried["daily_bars"], "下推的是 asset_type=fund，不会取到 stock 行"
    assert queried["fund_nav"] == [], "净值源已删"


def test_returned_keys_never_exceed_requested(monkeypatch, wl_settings) -> None:
    """兜底查询过去遍历整个自选基金池，请求 600000 会多返回一个 000411 键。"""
    _fake_db(monkeypatch)

    prices = portfolio.latest_prices(wl_settings, ["600000"])

    assert set(prices) == {"600000"}


def test_no_fund_nav_query_at_all(monkeypatch, wl_settings) -> None:
    """价格源只剩日线：任何代码（含自选基金池）都不再触发 fund_nav 查询。"""
    queried = _fake_db(monkeypatch)

    portfolio.latest_prices(wl_settings, ["000960", "600000"], asset_types={"000960": "stock"})

    assert queried["fund_nav"] == [], "fund_nav 已不再被读取"
    assert set(queried["daily_bars"]) == {"000960", "600000"}


def test_position_views_uses_each_row_asset_type(monkeypatch, wl_settings) -> None:
    """持仓视图必须把每行自己的 asset_type 传下去：基金身份不会拿同码股票日线估值。"""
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
    assert by_code["000411"].price == pytest.approx(2.5), "基金身份没有基金日线 -> 按成本价暂估"
    assert by_code["000411"].market_value == pytest.approx(2500.0)
    assert by_code["000411"].price_source == "缺行情（未取到收盘价）"
    assert total == pytest.approx(25650.0 + 2500.0)


def test_position_views_same_code_two_identities_query_own_types(monkeypatch, wl_settings) -> None:
    """portfolio 唯一键是 (code, asset_type)：两条身份各按各的 asset_type 查日线。

    基金身份查不到 asset_type="fund" 的日线 -> 缺价按成本价暂估，绝不回落到
    同码股票的 25.65。
    """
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

    assert [v.price for v in views] == [pytest.approx(25.65), pytest.approx(2.5)]
    assert views[1].price_source == "缺行情（未取到收盘价）"
    assert total == pytest.approx(25650.0 + 2500.0)


def test_position_view_flags_missing_fund_bar(monkeypatch, wl_settings) -> None:
    """基金身份缺日线时：按成本价暂估，但视图必须写清「缺行情」（净值口径已停用）。"""
    queried = _fake_db(monkeypatch)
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
    assert view.price_source == "缺行情（未取到收盘价）"
    assert "净值" not in view.price_source, "净值定价已停用，提示语不应再提净值"
    assert "000411" in queried["daily_bars"], "基金身份仍按自己的 asset_type 查日线"
    assert queried["fund_nav"] == []
