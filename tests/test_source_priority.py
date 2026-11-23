"""按资产类型的数据源优先级与东财降级测试。

覆盖：
1. 默认顺序：东财系（akshare 内部东财链路 / efinance）在每类资产都排最后；
2. 注册表按资产类型排序，未知资产回落全局顺序；
3. akshare 内部链路：股票新浪优先、ETF 不复权新浪优先、指数新浪/腾讯优先；
4. 保护不回归：ETF qfq 不拿新浪不复权冒充、空响应不算无数据；
5. 雪球指数统一 none 标签；
6. baostock 黑名单只被熔断临时跳过，冷却后自动回到候选列表；
7. 本地净值回填基金收益（不联网、不造无名称的行）。
"""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from types import ModuleType

import pandas as pd
import pytest

from app.config import DEFAULT_PRIORITY_BY_ASSET, DataSourceSettings
from app.data.sources.akshare_source import AkshareSource
from app.data.sources.base import BaseSource, SourceRegistry
from app.data.sources.xueqiu_source import XueqiuSource
from app.utils.retry import NoDataError, SourceError

START = date(2024, 1, 2)
END = date(2024, 1, 10)


# ---------------------------------------------------------------------------
# 配置默认值
# ---------------------------------------------------------------------------


class TestPriorityConfig:
    def test_default_order_puts_eastmoney_last(self) -> None:
        settings = DataSourceSettings()
        assert settings.priority_by_asset == DEFAULT_PRIORITY_BY_ASSET
        for asset in ("stock", "etf", "index"):
            assert settings.priority_by_asset[asset][-1] == "efinance"
        assert settings.priority_by_asset["stock"][:2] == ["baostock", "xueqiu"]
        # 场外基金只有 akshare（东财）能提供净值
        assert settings.priority_by_asset["fund"] == ["akshare"]

    def test_priority_by_asset_is_normalized_and_filled(self) -> None:
        settings = DataSourceSettings(
            priority_by_asset={"STOCK": [" SINA ", "xueqiu"], "etf": []}
        )
        assert settings.priority_by_asset["stock"] == ["sina", "xueqiu"]
        # 空列表回落默认值，不能变成「没有源」
        assert settings.priority_by_asset["etf"] == DEFAULT_PRIORITY_BY_ASSET["etf"]
        assert settings.priority_by_asset["fund"] == ["akshare"]


# ---------------------------------------------------------------------------
# 注册表按资产排序
# ---------------------------------------------------------------------------


class _FakeSource(BaseSource):
    def __init__(self, name: str, supported: tuple[str, ...]) -> None:
        super().__init__()
        self.name = name
        self.label = name
        self.supported = supported
        self.calls = 0

    def is_available(self) -> bool:
        return True

    def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
        self.calls += 1
        return []


_SUPPORTED = {
    "baostock": ("stock", "etf", "index"),
    "xueqiu": ("stock", "etf", "index"),
    "akshare": ("stock", "etf", "index", "fund"),
    "efinance": ("stock", "etf"),
}


def _registry(priority_by_asset: dict[str, list[str]] | None = None) -> SourceRegistry:
    # 故意用与期望相反的顺序注册，证明排序来自 priority_by_asset 而不是注册顺序
    base_order = ["efinance", "akshare", "xueqiu", "baostock"]
    return SourceRegistry(
        [_FakeSource(name, _SUPPORTED[name]) for name in base_order],
        priority_by_asset=priority_by_asset or DEFAULT_PRIORITY_BY_ASSET,
    )


class TestRegistryPerAssetOrder:
    def test_stock_order(self) -> None:
        names = [s.name for s in _registry().available(asset_type="stock")]
        assert names == ["baostock", "xueqiu", "akshare", "efinance"]

    def test_etf_order(self) -> None:
        names = [s.name for s in _registry().available(asset_type="etf")]
        assert names == ["xueqiu", "baostock", "akshare", "efinance"]

    def test_index_order(self) -> None:
        names = [s.name for s in _registry().available(asset_type="index")]
        # efinance 不支持指数（实测同码会取错标的），注册表会过滤掉它
        assert names == ["baostock", "xueqiu", "akshare"]

    def test_fund_only_akshare(self) -> None:
        names = [s.name for s in _registry().available(asset_type="fund")]
        assert names == ["akshare"]

    def test_unknown_asset_falls_back_to_registration_order(self) -> None:
        # asset_type=None 时不做 supports 过滤，按注册顺序（全局 priority）走
        names = [s.name for s in _registry().available(asset_type=None)]
        assert names == ["efinance", "akshare", "xueqiu", "baostock"]

    def test_unlisted_source_keeps_registration_order_at_end(self) -> None:
        registry = SourceRegistry(
            [
                _FakeSource("efinance", ("stock",)),
                _FakeSource("custom", ("stock",)),
                _FakeSource("baostock", ("stock",)),
            ],
            priority_by_asset={"stock": ["baostock", "efinance"]},
        )
        names = [s.name for s in registry.available(asset_type="stock")]
        assert names == ["baostock", "efinance", "custom"]


# ---------------------------------------------------------------------------
# baostock 保留在链路里：黑名单只由熔断临时跳过
# ---------------------------------------------------------------------------


class _FailingSource(_FakeSource):
    def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
        self.calls += 1
        raise SourceError("baostock 登录失败：10001011 黑名单用户")


class TestBaostockRecovery:
    def test_circuit_open_then_half_open(self) -> None:
        baostock = _FailingSource("baostock", ("stock",))
        working = _FakeSource("akshare", ("stock",))
        registry = SourceRegistry([baostock, working])

        # 熔断按「不同标的」计数：3 个不同代码都失败才判定端点不可用
        for code in ("600000", "600001", "600002"):
            registry.fetch_daily_bars(code, START, END, asset_type="stock")

        key = registry.circuit_key("baostock", "stock", None)
        assert registry._is_circuit_open(key)
        assert "baostock" not in [s.name for s in registry.available(asset_type="stock")]

        # 模拟冷却结束：端点自动回到候选列表，不需要改配置或重启
        registry._disabled_until[key] = 0.0
        assert "baostock" in [s.name for s in registry.available(asset_type="stock")]


# ---------------------------------------------------------------------------
# akshare 内部链路
# ---------------------------------------------------------------------------


def _ok_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "date": "2024-01-02",
                "open": 1.0,
                "high": 1.1,
                "low": 0.9,
                "close": 1.0,
                "volume": 100,
                "amount": 1000,
            }
        ]
    )


def _install_ak(monkeypatch, handlers: dict[str, object]) -> ModuleType:
    module = ModuleType("akshare")
    for name, handler in handlers.items():
        setattr(module, name, handler)
    monkeypatch.setitem(sys.modules, "akshare", module)
    return module


def _no_retry(monkeypatch) -> None:
    """绕过限流/重试，只验证链路顺序。"""
    monkeypatch.setattr(
        AkshareSource,
        "_call",
        lambda self, func, *args, **kwargs: func(
            *args, **{k: v for k, v in kwargs.items() if k != "what"}
        ),
    )


class TestAkshareChainOrder:
    def test_stock_prefers_sina_and_skips_eastmoney(self, monkeypatch) -> None:
        calls: list[str] = []

        def sina(**kwargs):
            calls.append("sina")
            return _ok_frame()

        def eastmoney(**kwargs):
            calls.append("eastmoney")
            return _ok_frame()

        _install_ak(
            monkeypatch,
            {"stock_zh_a_daily": sina, "stock_zh_a_hist": eastmoney},
        )
        _no_retry(monkeypatch)

        bars = AkshareSource().fetch_daily_bars(
            "600000", START, END, asset_type="stock", adjust="qfq"
        )

        assert calls == ["sina"]
        assert bars and bars[0].source == "akshare:sina"

    def test_stock_falls_back_to_eastmoney_when_sina_empty(self, monkeypatch) -> None:
        calls: list[str] = []

        def sina(**kwargs):
            calls.append("sina")
            return pd.DataFrame()

        def eastmoney(**kwargs):
            calls.append("eastmoney")
            return _ok_frame()

        _install_ak(
            monkeypatch,
            {"stock_zh_a_daily": sina, "stock_zh_a_hist": eastmoney},
        )
        _no_retry(monkeypatch)

        bars = AkshareSource().fetch_daily_bars(
            "600000", START, END, asset_type="stock", adjust="qfq"
        )

        assert calls == ["sina", "eastmoney"]
        assert bars and bars[0].source == "akshare:em"

    def test_etf_qfq_never_uses_sina(self, monkeypatch) -> None:
        calls: list[str] = []

        def eastmoney(**kwargs):
            calls.append("eastmoney")
            raise RuntimeError("东财不通（模拟）")

        def sina(**kwargs):
            calls.append("sina")
            return _ok_frame()

        _install_ak(
            monkeypatch,
            {"fund_etf_hist_em": eastmoney, "fund_etf_hist_sina": sina},
        )
        _no_retry(monkeypatch)

        with pytest.raises(SourceError, match="复权|冒充") as exc:
            AkshareSource()._fetch_etf_bars("510300", START, END, adjust="qfq")
        assert not isinstance(exc.value, NoDataError)
        assert calls == ["eastmoney"], "请求 qfq 时不能碰新浪不复权链路"

    def test_etf_none_prefers_sina(self, monkeypatch) -> None:
        calls: list[str] = []

        def sina(**kwargs):
            calls.append("sina")
            return _ok_frame()

        def eastmoney(**kwargs):
            calls.append("eastmoney")
            return _ok_frame()

        _install_ak(
            monkeypatch,
            {"fund_etf_hist_sina": sina, "fund_etf_hist_em": eastmoney},
        )
        _no_retry(monkeypatch)

        bars = AkshareSource().fetch_daily_bars(
            "510300", START, END, asset_type="etf", adjust="none"
        )
        assert calls == ["sina"]
        assert bars and bars[0].adjust == "none"
        assert bars[0].source == "akshare:sina"

    def test_index_prefers_sina_then_tencent(self, monkeypatch) -> None:
        calls: list[str] = []

        def sina(**kwargs):
            calls.append("sina")
            raise RuntimeError("新浪不通（模拟）")

        def tencent(**kwargs):
            calls.append("tencent")
            return _ok_frame()

        def eastmoney(**kwargs):
            calls.append("eastmoney")
            return _ok_frame()

        _install_ak(
            monkeypatch,
            {
                "stock_zh_index_daily": sina,
                "stock_zh_index_daily_tx": tencent,
                "index_zh_a_hist": eastmoney,
            },
        )
        _no_retry(monkeypatch)

        bars = AkshareSource().fetch_daily_bars(
            "000300", START, END, asset_type="index", adjust="none"
        )
        assert calls == ["sina", "tencent"]
        assert bars and bars[0].source == "akshare:tx"
        assert bars[0].adjust == "none"

    def test_stock_all_empty_is_failure_not_no_data(self, monkeypatch) -> None:
        _install_ak(
            monkeypatch,
            {
                "stock_zh_a_daily": lambda **kwargs: pd.DataFrame(),
                "stock_zh_a_hist": lambda **kwargs: pd.DataFrame(),
            },
        )
        _no_retry(monkeypatch)

        with pytest.raises(SourceError) as exc:
            AkshareSource().fetch_daily_bars(
                "600000", START, END, asset_type="stock", adjust="qfq"
            )
        assert not isinstance(exc.value, NoDataError)


# ---------------------------------------------------------------------------
# 雪球：指数标签统一 none
# ---------------------------------------------------------------------------


def _xq_items(day: date) -> list[list]:
    bjt = timezone(timedelta(hours=8))
    ts = int(datetime(day.year, day.month, day.day, tzinfo=bjt).timestamp() * 1000)
    return [[ts, 1000, 10.0, 11.0, 9.0, 10.5, 0, 0, 0, 10500.0]]


class TestXueqiuIndexAdjust:
    def test_index_is_labeled_none(self, monkeypatch) -> None:
        src = XueqiuSource(timeout=1)
        monkeypatch.setattr(src, "_fetch_items", lambda symbol, start: _xq_items(START))
        bars = src.fetch_daily_bars("000300", START, END, asset_type="index", adjust="qfq")
        assert bars and bars[0].adjust == "none"

    def test_stock_still_rejects_non_qfq(self) -> None:
        src = XueqiuSource(timeout=1)
        with pytest.raises(NotImplementedError):
            src.fetch_daily_bars("600000", START, END, asset_type="stock", adjust="none")

    def test_stock_symbol_uses_exchange_prefix(self) -> None:
        from app.data.sources.xueqiu_source import _bar_symbol

        assert _bar_symbol("600000", "stock") == "SH600000"
        assert _bar_symbol("000001", "stock") == "SZ000001"
        # 北交所不在雪球正式覆盖内，必须返回 None 而不是瞎拼 SH/SZ
        assert _bar_symbol("920000", "stock") is None


# ---------------------------------------------------------------------------
# 本地净值回填基金收益
# ---------------------------------------------------------------------------


class TestFundNavBackfill:
    def test_updates_existing_fund_and_keeps_metadata(self, monkeypatch) -> None:
        import app.data.universe as universe_mod

        nav_rows = []
        for offset in range(8):
            nav_rows.append(
                {
                    "code": "000411",
                    "date": date(2024, 1, 2) + timedelta(days=offset),
                    "close": 1.0 + offset * 0.01,
                }
            )
        # 池外代码：不能被凭空插入
        nav_rows.append({"code": "999999", "date": date(2024, 1, 2), "close": 1.0})

        universe_rows = [
            {
                "code": "000411",
                "name": "景顺长城能源基建",
                "category": "权益主动",
                "fund_type": "混合型",
                "is_index_fund": False,
                "high_5y": 3.2,
            }
        ]

        frames = [pd.DataFrame(nav_rows), pd.DataFrame(universe_rows)]
        monkeypatch.setattr(universe_mod, "get_engine", lambda settings: None)
        monkeypatch.setattr(universe_mod, "read_df", lambda *a, **k: frames.pop(0))
        captured: list[dict] = []

        def fake_save(settings, rows):
            captured.extend(rows)
            return len(rows)

        monkeypatch.setattr(universe_mod, "save_universe", fake_save)

        written = universe_mod.sync_fund_universe_from_nav(object())

        assert written == 1
        row = captured[0]
        assert row["code"] == "000411"
        assert row["asset_type"] == "fund"
        assert row["name"] == "景顺长城能源基建"
        assert row["source"] == "fund_nav_local"
        assert row["returns_as_of"] == date(2024, 1, 9)
        assert row["high_5y"] == 3.2, "本次不算周期位置，必须保留旧值而不是写 NULL"
