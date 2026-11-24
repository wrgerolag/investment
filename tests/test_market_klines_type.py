"""行情页 K 线的**资产类型判定**回归（#23 真链路验收时发现）。

真实缺陷
--------
`/api/market/klines` 的 `selected_type` 只查 config.yaml 自选池（`_watch_pairs`），
池外代码一律兜底 `"stock"`。但「查看行情」的入口全都带**任意** code 进 Market 页：

    web/src/pages/Pick.tsx:340    navigate(`/market?code=...`)   选股选基
    web/src/pages/Plan.tsx:546    <Link to={`/market?code=...`}> 计划
    web/src/pages/Stocks.tsx:83   <Link to={`/market?code=...`}> 个股

实测（2026-11-18，13 只 ETF 里 11 只不在自选池）：518880 黄金ETF华安 返回
`type=stock`，于是 `web/src/lib/format.ts:52 priceDigits` 给 2 位而不是 ETF 的 3 位
（最新价 7.897 显示成 7.90，区间低/高同样被抹掉一位），`Market.tsx:321` 的徽章
也直接写着 stock。名称靠 `get_instrument_name` 兜底才是对的，类型没有兜底。

修复口径
--------
池内**仍以用户声明为准**（行为一字不变，含「 stocks 里的 000001 不被库内指数行翻掉」）；
池外走既有权威解析 `app.analysis.prices.resolve_asset_type`
（用户声明 → 数据落在哪张表 → instruments → 内置指数名 → 兜底）。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.config import AppSettings

# 库内真实形状：518880 是 ETF、600011 是股票、000852 无数据、005827 是场外基金
# （场外基金已停用（ETF-only）：fund 代码现在只按日线查，查不到就是空图）。
BARS = pd.DataFrame(
    {
        "trade_date": [date(2026, 11, 17), date(2026, 11, 14)],
        "open": [7.88, 7.85],
        "high": [7.91, 7.89],
        "low": [7.87, 7.84],
        "close": [7.897, 7.88],
        "volume": [420538800.0, 390000000.0],
    }
)
@pytest.fixture
def klines_client(monkeypatch, settings: AppSettings):
    """装一个「会回答问题」的离线客户端工厂：不连库、不联网。

    两个模块各有自己的 `read_df`，必须分别打桩：
    * `app.analysis.prices` —— 资产类型探测（has_bars）、instruments 名片与 K 线读层；
    * `app.web.api_pages`  —— 批量名称等剩余查询。
    """
    from app.analysis import prices
    from app.web import api_pages

    def build(*, instruments: dict[str, str], data: dict[str, str]):
        def prices_read_df(stmt, params=None, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            sql = str(stmt)
            code = str((params or {}).get("code") or "")
            if "has_bars" in sql:
                kind = data.get(code)
                # 必须带列：真实库无数据时也返回一行 False
                return pd.DataFrame({"has_bars": [kind == "bars"]})
            if "SELECT name" in sql:
                return pd.DataFrame({"name": []})
            if "FROM instruments" in sql:
                kind = instruments.get(code)
                return pd.DataFrame({"asset_type": [kind] if kind else []})
            # 方案 A：K 线也走 prices.load_bars()，原始口径与存量 qfq 都从这里取。
            if "FROM daily_bars" in sql:
                return BARS if data.get(code) == "bars" else BARS.iloc[0:0]
            return pd.DataFrame()

        def pages_read_df(stmt, params=None, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            sql = str(stmt)
            code = str((params or {}).get("code") or "")
            if "FROM daily_bars" in sql:
                return BARS if data.get(code) == "bars" else BARS.iloc[0:0]
            return pd.DataFrame()

        monkeypatch.setattr(prices, "read_df", prices_read_df)
        monkeypatch.setattr(api_pages, "read_df", pages_read_df)
        prices.clear_asset_type_cache()

        from fastapi.testclient import TestClient

        from app.web.app import create_app

        return TestClient(create_app(settings))

    yield build
    prices.clear_asset_type_cache()


def _get(client, code: str) -> dict:
    response = client.get("/api/market/klines", params={"code": code, "days": 60})
    assert response.status_code == 200, response.text
    body = response.json()
    assert "data" in body, body
    return body["data"]


def test_off_watchlist_etf_is_etf_not_stock(klines_client) -> None:
    """**核心红测**：库内 asset_type=etf 的池外 ETF 必须判成 etf（前端据此给 3 位精度）。"""
    client = klines_client(instruments={"518880": "etf"}, data={"518880": "bars"})
    data = _get(client, "518880")
    assert data["type"] == "etf", f"黄金ETF 被判成 {data['type']}，报价精度会从 3 位掉到 2 位"
    assert data["adjust"] == "qfq"
    assert data["mode"] == "bar"
    assert data["closes"][-1] == 7.897, "三位小数的收盘价必须原样返回，不能被后端提前抹掉"


def test_off_watchlist_fund_has_no_nav_mode_anymore(klines_client) -> None:
    """场外基金已停用（ETF-only）：K 线不再有 nav/净值模式。

    基金代码仍可被打开（类型来自 instruments 名片），但只按 daily_bars 查；
    库里没有该基金类型的日线时返回空图，并在 qfq 取不到数据后按既有兜底
    回落 adjust="none"——mode 始终是 "bar"。
    """
    client = klines_client(instruments={"005827": "fund"}, data={})
    data = _get(client, "005827")
    assert data["type"] == "fund"
    assert data["mode"] == "bar", "净值模式已随场外基金一起删除"
    assert data["adjust"] == "none", "基金类型无日线时按既有兜底从 qfq 回落 none"
    assert data["dates"] == []
    assert data["closes"] == []
    assert data["candles"] == []
    assert data["volume"] == []


def test_off_watchlist_index_is_none_adjust(klines_client) -> None:
    """池外指数（无声明、无数据）靠内置指数名识别，口径必须是 none（M-12）。"""
    client = klines_client(instruments={}, data={})
    data = _get(client, "000852")
    assert data["type"] == "index"
    assert data["adjust"] == "none"


def test_off_watchlist_stock_stays_stock(klines_client) -> None:
    """反向兜底：池外真股票不能被误升成别的类型（否则精度/口径全错）。"""
    client = klines_client(instruments={"600011": "stock"}, data={"600011": "bars"})
    data = _get(client, "600011")
    assert data["type"] == "stock"
    assert data["adjust"] == "qfq"


def test_declared_etf_wins_over_db_stock(klines_client) -> None:
    """池内声明优先：510300 在 etfs 里，即使库内名片写 stock 也仍是 etf。"""
    client = klines_client(instruments={"510300": "stock"}, data={"510300": "bars"})
    assert _get(client, "510300")["type"] == "etf"


def test_declared_stock_wins_over_db_index(klines_client) -> None:
    """池内 stocks 的 000001（平安银行）不被库内指数行翻掉——池内行为一字不变。"""
    client = klines_client(instruments={"000001": "index"}, data={"000001": "bars"})
    data = _get(client, "000001")
    assert data["type"] == "stock"
    assert data["adjust"] == "qfq"


def test_declared_fund_and_index_types_unchanged(klines_client) -> None:
    """身份证类型判定不变；但场外基金不再有 nav 序列，指数口径仍为 none。"""
    client = klines_client(
        instruments={"110022": "fund", "000905": "index"},
        data={"000905": "bars"},
    )
    fund = _get(client, "110022")
    assert (fund["type"], fund["mode"], fund["adjust"]) == ("fund", "bar", "none")
    assert fund["closes"] == [], "场外基金净值已停用，不再产出 nav 曲线"
    index = _get(client, "000905")
    assert (index["type"], index["adjust"]) == ("index", "none")
    assert index["closes"][-1] == 7.897


def test_default_code_still_first_watchlist_item(klines_client) -> None:
    """不传 code 时仍取自选池第一个，类型来自声明（不查库）。"""
    client = klines_client(instruments={}, data={"000001": "bars"})
    data = _get(client, "")
    assert data["code"] == "000001"
    assert data["type"] == "stock"
