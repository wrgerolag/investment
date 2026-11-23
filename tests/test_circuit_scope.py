"""熔断作用域：按「源 + 端点」隔离，单只标的失败不拖累整批。

覆盖：
1. 不同资产类型 / 不同复权口径的冷却互不牵连；
2. 单只标的反复失败不熔断，多个不同标的失败才熔断；
3. NoDataError / InstrumentError 不计入熔断；
4. 空响应与连接重置的归因不同；
5. 退市股「明确无记录 + 单只空载荷」可以判 no_data，但出现真传输失败时仍判失败。
"""

from __future__ import annotations

import json
import sys
from datetime import date
from types import ModuleType

import pandas as pd
import pytest

from app.data.sources.akshare_source import AkshareSource
from app.data.sources.base import BaseSource, DailyBar, SourceRegistry
from app.utils.retry import InstrumentError, NoDataError, SourceError

START = date(2024, 1, 2)
END = date(2024, 1, 10)


class _ScriptedSource(BaseSource):
    supported = ("stock", "etf", "index")

    def __init__(self, name: str, behavior) -> None:
        super().__init__()
        self.name = name
        self.label = name
        self.behavior = behavior
        self.codes: list[tuple[str, str, str | None]] = []

    def is_available(self) -> bool:
        return True

    def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
        self.codes.append((code, asset_type, adjust))
        return self.behavior(code, asset_type, adjust)


def _bar(code: str, adjust: str = "qfq") -> DailyBar:
    return DailyBar(code=code, trade_date=START, close=1.0, adjust=adjust, source="scripted")


def _ok(code, asset_type, adjust):
    return [_bar(code, adjust or "qfq")]


def _fail(exc: Exception):
    def _behavior(code, asset_type, adjust):
        raise exc

    return _behavior


class TestEndpointIsolation:
    def _registry(self, failing) -> tuple[SourceRegistry, _ScriptedSource, _ScriptedSource]:
        bad = _ScriptedSource("bad", failing)
        good = _ScriptedSource("good", _ok)
        return SourceRegistry([bad, good]), bad, good

    def test_stock_qfq_circuit_does_not_skip_etf_index_or_other_adjust(self) -> None:
        registry, bad, _ = self._registry(_fail(ConnectionError("Remote end closed")))
        for code in ("600000", "600001", "600002"):
            registry.fetch_daily_bars(code, START, END, asset_type="stock", adjust="qfq")

        key = registry.circuit_key("bad", "stock", "qfq")
        assert registry._is_circuit_open(key)

        # 其它端点必须仍然可用
        assert "bad" in [s.name for s in registry.available(asset_type="etf", adjust="qfq")]
        assert "bad" in [s.name for s in registry.available(asset_type="index", adjust="none")]
        assert "bad" in [s.name for s in registry.available(asset_type="stock", adjust="none")]

        # 只有 stock+qfq 这一条被跳过，且跳过的尝试会被如实记录
        result = registry.fetch_daily_bars("600003", START, END, asset_type="stock", adjust="qfq")
        assert result.ok and result.source == "good"
        assert any(a.source == "bad" and a.skipped for a in result.attempts)

    def test_etf_circuit_does_not_skip_stock(self) -> None:
        registry, bad, _ = self._registry(_fail(ConnectionError("reset")))
        for code in ("510300", "510500", "159915"):
            registry.fetch_daily_bars(code, START, END, asset_type="etf", adjust="qfq")
        assert registry._is_circuit_open(registry.circuit_key("bad", "etf", "qfq"))
        assert "bad" in [s.name for s in registry.available(asset_type="stock", adjust="qfq")]

    def test_single_code_repeated_never_trips(self) -> None:
        registry, _, _ = self._registry(_fail(ConnectionError("reset")))
        for _ in range(10):
            registry.fetch_daily_bars("600000", START, END, asset_type="stock", adjust="qfq")
        assert not registry._is_circuit_open(registry.circuit_key("bad", "stock", "qfq"))

    def test_three_distinct_codes_trip(self) -> None:
        registry, _, _ = self._registry(_fail(ConnectionError("reset")))
        for code in ("600000", "600001", "600002"):
            registry.fetch_daily_bars(code, START, END, asset_type="stock", adjust="qfq")
        assert registry._is_circuit_open(registry.circuit_key("bad", "stock", "qfq"))

    def test_success_resets_only_its_endpoint(self) -> None:
        registry, bad, _ = self._registry(_ok)
        key = registry.circuit_key("bad", "stock", "qfq")
        registry.record_source_failure("bad", asset_type="stock", adjust="qfq", code="600000")
        registry.record_source_failure("bad", asset_type="stock", adjust="qfq", code="600001")
        registry.record_source_success("bad", asset_type="stock", adjust="qfq")
        assert not registry._is_circuit_open(key)
        # 成功只清自己的端点，不碰别的端点
        registry.record_source_failure("bad", asset_type="etf", adjust="qfq", code="510300")
        assert registry._fail_codes.get(registry.circuit_key("bad", "etf", "qfq"))


class TestFailureClassification:
    def test_nodata_never_trips(self) -> None:
        bad = _ScriptedSource("bad", _fail(NoDataError("源正常应答但无此标的")))
        registry = SourceRegistry([bad])
        for code in ("600000", "600001", "600002", "600003"):
            result = registry.fetch_daily_bars(code, START, END, asset_type="stock", adjust="qfq")
            assert result.no_data is True
        assert not registry._is_circuit_open(registry.circuit_key("bad", "stock", "qfq"))

    def test_instrument_error_never_trips(self) -> None:
        bad = _ScriptedSource("bad", _fail(InstrumentError("200 + 空 body")))
        registry = SourceRegistry([bad])
        for code in ("600000", "600001", "600002", "600003"):
            result = registry.fetch_daily_bars(code, START, END, asset_type="stock", adjust="qfq")
            assert result.no_data is False
        assert not registry._is_circuit_open(registry.circuit_key("bad", "stock", "qfq"))

    def test_nodata_plus_instrument_is_confirmed_no_data(self) -> None:
        nodata = _ScriptedSource("nodata", _fail(NoDataError("明确无记录")))
        empty = _ScriptedSource("empty", _fail(InstrumentError("空载荷")))
        registry = SourceRegistry([nodata, empty])
        result = registry.fetch_daily_bars("000004", START, END, asset_type="stock", adjust="qfq")
        assert result.no_data is True, "明确无记录 + 单只空载荷应判无数据（退市股）"

    def test_nodata_plus_transport_is_still_failure(self) -> None:
        nodata = _ScriptedSource("nodata", _fail(NoDataError("明确无记录")))
        broken = _ScriptedSource("broken", _fail(ConnectionError("reset")))
        registry = SourceRegistry([nodata, broken])
        result = registry.fetch_daily_bars("000004", START, END, asset_type="stock", adjust="qfq")
        assert result.no_data is False, "有真传输失败时不能判无数据（保留水位）"

    def test_nodata_plus_skipped_is_confirmed_no_data(self) -> None:
        nodata = _ScriptedSource("nodata", _fail(NoDataError("明确无记录")))
        broken = _ScriptedSource("broken", _fail(ConnectionError("reset")))
        registry = SourceRegistry([nodata, broken])
        # 让 broken 先熔断，本轮只留一条「被跳过」记录
        key = registry.circuit_key("broken", "stock", "qfq")
        registry._disabled_until[key] = float("inf")
        result = registry.fetch_daily_bars("000004", START, END, asset_type="stock", adjust="qfq")
        assert result.no_data is True


# ---------------------------------------------------------------------------
# akshare：空 body 属于单只标的，连接重置属于端点
# ---------------------------------------------------------------------------


def _install_ak(monkeypatch, handlers: dict[str, object]) -> ModuleType:
    module = ModuleType("akshare")
    for name, handler in handlers.items():
        setattr(module, name, handler)
    monkeypatch.setitem(sys.modules, "akshare", module)
    return module


def _no_retry(monkeypatch) -> None:
    monkeypatch.setattr(
        AkshareSource,
        "_call",
        lambda self, func, *args, **kwargs: func(
            *args, **{k: v for k, v in kwargs.items() if k != "what"}
        ),
    )


class TestAkshareFailureKind:
    def test_empty_body_is_instrument_level(self, monkeypatch) -> None:
        def empty(**kwargs):
            raise json.JSONDecodeError("No value to decode", "", 0)

        _install_ak(
            monkeypatch,
            {"stock_zh_a_daily": empty, "stock_zh_a_hist": empty},
        )
        _no_retry(monkeypatch)

        with pytest.raises(SourceError) as exc:
            AkshareSource().fetch_daily_bars(
                "000004", START, END, asset_type="stock", adjust="qfq"
            )
        assert getattr(exc.value, "instrument_failed", False) is True
        assert getattr(exc.value, "transport_failed", True) is True

    def test_connection_reset_is_transport_level(self, monkeypatch) -> None:
        def reset(**kwargs):
            raise ConnectionError("Remote end closed connection")

        _install_ak(
            monkeypatch,
            {"stock_zh_a_daily": reset, "stock_zh_a_hist": reset},
        )
        _no_retry(monkeypatch)

        with pytest.raises(SourceError) as exc:
            AkshareSource().fetch_daily_bars(
                "600000", START, END, asset_type="stock", adjust="qfq"
            )
        assert getattr(exc.value, "instrument_failed", False) is False

    def test_mixed_empty_and_reset_is_instrument_level(self, monkeypatch) -> None:
        """退市股实测组合：新浪空 body + 东财连接重置 -> 不熔断端点。"""

        def empty(**kwargs):
            raise json.JSONDecodeError("No value to decode", "", 0)

        def reset(**kwargs):
            raise ConnectionError("Remote end closed connection")

        _install_ak(
            monkeypatch,
            {"stock_zh_a_daily": empty, "stock_zh_a_hist": reset},
        )
        _no_retry(monkeypatch)

        with pytest.raises(SourceError) as exc:
            AkshareSource().fetch_daily_bars(
                "000004", START, END, asset_type="stock", adjust="qfq"
            )
        assert getattr(exc.value, "instrument_failed", False) is True

    def test_empty_dataframe_is_instrument_level(self, monkeypatch) -> None:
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
                "000004", START, END, asset_type="stock", adjust="qfq"
            )
        assert getattr(exc.value, "instrument_failed", False) is True
