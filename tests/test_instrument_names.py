"""标的名称解析的回归测试。

真实缺陷（2026-11-17 页面巡检）
------------------------------
行情页下拉框显示「510300 510300」、指数「中证500」被显示成「厦门港务」、
回测/信号页出现「未登记」。根因是三类同名代码（A 股 / 基金 / 指数共用
6 位数字）被**按 code 扁平取名**，后写入的类型覆盖了先写入的：

    000905 指数「中证500」  ← 被股票「厦门港务」污染
    510300 ETF            ← instruments 里 name 为 NULL（universe 有全名）

修复：名称查询必须带 `asset_type`；指数优先用内置静态表。
"""

from __future__ import annotations

import pandas as pd

from app.config import AppSettings


def test_index_name_prefers_static_table(monkeypatch, settings: AppSettings) -> None:
    """库里指数行的 name 被污染时，仍必须返回「中证500」。"""
    from app.analysis import prices

    monkeypatch.setattr(prices, "resolve_asset_type", lambda _s, _c: "index")
    monkeypatch.setattr(
        prices,
        "read_df",
        lambda *_a, **_k: pd.DataFrame({"name": ["厦门港务"]}),
    )

    assert prices.get_instrument_name(settings, "000905") == "中证500"


def test_index_name_falls_back_to_code_when_unknown(monkeypatch, settings: AppSettings) -> None:
    from app.analysis import prices

    monkeypatch.setattr(prices, "resolve_asset_type", lambda _s, _c: "index")
    monkeypatch.setattr(prices, "read_df", lambda *_a, **_k: pd.DataFrame({"name": []}))

    assert prices.get_instrument_name(settings, "999999") == "999999"


def test_known_names_keyed_by_asset_type(monkeypatch, settings: AppSettings) -> None:
    """`_known_names` 必须按 (asset_type, code) 返回，不能覆盖同码不同类型。"""
    from app.data import sync as sync_mod

    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class _Conn:
        def execute(self, statement, *args, **kwargs):  # noqa: ANN002, ANN003
            sql = str(statement)
            if "FROM universe" in sql:
                return _Rows([("510300", "etf", "沪深300ETF华泰")])
            return _Rows([("000905", "stock", "厦门港务")])

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Engine:
        def connect(self):
            return _Conn()

    synchronizer = sync_mod.DataSynchronizer(settings, engine=_Engine(), calendar=object())
    known = synchronizer._known_names()

    assert known[("stock", "000905")] == "厦门港务"
    # 指数没有从 instruments 拿到名字（库里那行是错的/缺失），但不能拿到股票名
    assert ("index", "000905") not in known
    assert known[("etf", "510300")] == "沪深300ETF华泰"
