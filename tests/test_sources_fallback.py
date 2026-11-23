"""多数据源自动降级测试（对应需求「必须支持多数据源自动降级」）。

覆盖点：
1. 高优先级源成功 -> 不触碰后面的源
2. 高优先级源失败 -> 自动降级到下一个源（核心诉求）
3. 依赖未安装的源被跳过，不会被调用
4. 所有源都失败 -> 明确区分「失败」与「无数据」，并给出每个源的原因
5. 单个源抛出的各类异常（网络错、解析错）都能被接住
6. 归一化：字段名差异、日期格式差异、空表、停牌无数据
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.config import normalize_code
from app.data.sources.base import (
    BaseSource,
    SourceRegistry,
    build_registry,
    frame_to_bars,
    frame_to_navs,
    normalize_frame,
    to_date,
)

START = date(2024, 1, 2)
END = date(2024, 1, 10)


# ---------------------------------------------------------------------------
# 注册表降级行为
# ---------------------------------------------------------------------------


class TestRegistryFallback:
    def test_primary_success_stops_fallback(self, fake_source_classes) -> None:
        Working = fake_source_classes["WorkingSource"]
        Failing = fake_source_classes["FailingSource"]
        Working.calls = Failing.calls = 0

        registry = SourceRegistry([Working(), Failing()])
        result = registry.fetch_daily_bars("000001", START, END)

        assert result.ok
        assert result.source == "working"
        assert Working.calls == 1
        assert Failing.calls == 0, "高优先级源成功后不得再请求后续源"

    def test_downgrade_on_failure(self, fake_source_classes) -> None:
        """核心场景：首选源失败 -> 自动降级到下一个可用源。"""
        Failing = fake_source_classes["FailingSource"]
        Working = fake_source_classes["WorkingSource"]
        Failing.calls = Working.calls = 0

        registry = SourceRegistry([Failing(), Working()])
        result = registry.fetch_daily_bars("000001", START, END)

        assert result.ok, "降级后应拿到数据"
        assert result.source == "working"
        assert Failing.calls == 1
        assert Working.calls == 1
        # 失败尝试被记录下来，且带具体原因（便于写 last_error）
        assert [a.source for a in result.attempts] == ["failing", "working"]
        assert result.attempts[0].ok is False
        assert "模拟网络中断" in result.attempts[0].error

    def test_three_level_downgrade(self, fake_source_classes) -> None:
        Failing = fake_source_classes["FailingSource"]
        Empty = fake_source_classes["EmptySource"]
        Working = fake_source_classes["WorkingSource"]

        registry = SourceRegistry([Failing(), Empty(), Working()])
        result = registry.fetch_daily_bars("600519", START, END, asset_type="stock")

        assert result.source == "working"
        assert [a.source for a in result.attempts] == ["failing", "empty", "working"]
        assert result.attempts[1].no_data is False, "空响应不能单独构成无数据"

    def test_all_empty_is_failure_not_no_data(self, fake_source_classes) -> None:
        Empty = fake_source_classes["EmptySource"]
        registry = SourceRegistry([Empty()])
        result = registry.fetch_daily_bars("600519", START, END, asset_type="stock")

        assert not result.ok
        assert result.no_data is False, "所有源都只返回空响应时，必须归 failed 而不是 no_data"

    def test_breaker_skip_cannot_fake_all_no_data(self, fake_source_classes) -> None:
        Failing = fake_source_classes["FailingSource"]
        Empty = fake_source_classes["EmptySource"]
        failing, empty = Failing(), Empty()
        registry = SourceRegistry([failing, empty])
        # 手动让 failing 的 stock 端点处于熔断中，本轮不会被请求
        key = registry.circuit_key(failing.name, "stock", None)
        registry._fail_streak[key] = 99
        registry._disabled_until[key] = float("inf")

        result = registry.fetch_daily_bars("600519", START, END, asset_type="stock")

        assert result.no_data is False, "熔断跳过不能被算成 no_data"
        assert any("熔断" in (a.error or "") for a in result.attempts)

    def test_unavailable_source_is_skipped(self, fake_source_classes) -> None:
        """依赖未安装的源会被 is_available() 过滤掉，绝不被调用。"""
        Unavailable = fake_source_classes["UnavailableSource"]
        Working = fake_source_classes["WorkingSource"]

        registry = SourceRegistry([Unavailable(), Working()])
        assert [s.name for s in registry.available(asset_type="stock")] == ["working"]
        result = registry.fetch_daily_bars("000001", START, END)
        assert result.source == "working"

    def test_unavailable_only_yields_no_source_error(self, fake_source_classes) -> None:
        Unavailable = fake_source_classes["UnavailableSource"]
        registry = SourceRegistry([Unavailable()])
        result = registry.fetch_daily_bars("000001", START, END)
        assert not result.ok
        assert "没有可用的数据源" in result.attempts[0].error

    def test_all_failed_reports_every_reason(self, fake_source_classes) -> None:
        Failing = fake_source_classes["FailingSource"]
        registry = SourceRegistry([Failing(), Failing()])
        result = registry.fetch_daily_bars("000001", START, END)

        assert not result.ok
        assert not result.no_data, "全是异常 -> 是失败，不是无数据"
        summary = result.error_summary()
        assert "failing" in summary
        assert "模拟网络中断" in summary

    def test_confirmed_no_record_is_no_data(self, fake_source_classes) -> None:
        """源明确应答"查不到该标的"（NoDataError）时，才允许判 no_data。"""
        from app.data.sources.base import BaseSource
        from app.utils.retry import NoDataError

        class ConfirmedMissing(BaseSource):
            name = "missing"
            label = "确认不存在"
            supported = ("stock",)

            def is_available(self) -> bool:
                return True

            def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
                raise NoDataError("交易所名录确认该代码不存在")

        result = SourceRegistry([ConfirmedMissing()]).fetch_daily_bars("000001", START, END)
        assert not result.ok
        assert result.no_data is True
        assert result.error_summary() == ""

    def test_fund_nav_downgrade(self, fake_source_classes) -> None:
        Failing = fake_source_classes["FailingSource"]
        Working = fake_source_classes["WorkingSource"]
        registry = SourceRegistry([Failing(), Working()])
        result = registry.fetch_fund_nav("110022", START, END)

        assert result.ok
        assert result.source == "working"
        assert result.navs and result.navs[0].unit_nav is not None

    def test_not_implemented_is_transparent(self, fake_source_classes) -> None:
        """源不支持某数据类型（抛 NotImplementedError）时应静默跳过。"""
        from app.data.sources.base import BaseSource as _Base

        class StockOnly(_Base):
            name = "stock_only"
            label = "只支持股票"

            def is_available(self) -> bool:
                return True

            def fetch_daily_bars(self, code, start, end, *, asset_type="stock", adjust=None):
                return []

        Working = fake_source_classes["WorkingSource"]
        registry = SourceRegistry([StockOnly(), Working()])
        result = registry.fetch_fund_nav("110022", START, END)
        assert result.source == "working"

    def test_registry_order_matches_priority(self, fake_source_classes) -> None:
        Working = fake_source_classes["WorkingSource"]
        Failing = fake_source_classes["FailingSource"]
        registry = SourceRegistry([Failing(), Working()])
        assert [s.name for s in registry.sources] == ["failing", "working"]
        assert registry.get("working") is not None
        assert registry.get("不存在") is None

    def test_build_registry_with_unknown_names(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """配置里写了不认识的数据源名：忽略并告警，不崩。"""
        import app.data.sources as sources_pkg

        monkeypatch.setitem(sources_pkg.SOURCE_CLASSES, "dummy", _DummySource)
        registry = build_registry(["dummy", "尚未支持的名字"])
        assert [s.name for s in registry.sources] == ["dummy"]

    def test_build_registry_falls_back_to_all(self) -> None:
        registry = build_registry([])
        assert len(registry.sources) >= 1


class _DummySource(BaseSource):
    name = "dummy"
    label = "测试源"

    def is_available(self) -> bool:
        return True


# ---------------------------------------------------------------------------
# 真实数据源的可用性与能力声明
# ---------------------------------------------------------------------------


class TestRealSources:
    def test_akshare_source(self) -> None:
        from app.data.sources import AkshareSource

        source = AkshareSource()
        assert source.name == "akshare"
        assert source.supports("fund"), "akshare 是场外基金净值的唯一来源"
        # 依赖已安装时应为 True；未安装则 False（不抛异常）
        assert isinstance(source.is_available(), bool)

    def test_efinance_source_does_not_claim_fund_nav_or_index(self) -> None:
        from app.data.sources import EfinanceSource

        source = EfinanceSource()
        assert not source.supports("fund")
        # index 也不支持：efinance 无法区分指数与同代码个股（000905 实测取到厦门港务）
        assert not source.supports("index")
        assert source.supports("stock") and source.supports("etf")

    def test_baostock_source_capabilities(self) -> None:
        from app.data.sources import BaostockSource

        source = BaostockSource()
        assert source.supports("stock") and source.supports("etf") and source.supports("index")
        assert not source.supports("fund")
        assert isinstance(source.is_available(), bool)

    def test_sina_symbol_mapping(self) -> None:
        from app.data.sources.akshare_source import sina_symbol

        assert sina_symbol("600519") == "sh600519"
        assert sina_symbol("000001") == "sz000001"
        assert sina_symbol("300750") == "sz300750"
        assert sina_symbol("688981") == "sh688981"
        assert sina_symbol("510300") == "sh510300"
        assert sina_symbol("159915") == "sz159915"

    def test_sina_symbol_bse_segment(self) -> None:
        """北交所必须走 bj：9 开头之前被映射成 sh，356 只 920xxx 常年零行情。

        实测 `bj920000` 能取到 2026-11-20 的日线，`sh920000` 直接报错。
        """
        from app.data.sources.akshare_source import sina_symbol

        assert sina_symbol("920000") == "bj920000"
        assert sina_symbol("920992") == "bj920992"
        assert sina_symbol("430047") == "bj430047"
        assert sina_symbol("830799") == "bj830799"
        assert sina_symbol("871981") == "bj871981"
        # 沪市 B 股 900xxx 仍在 sh，不能被「9 开头」一刀切带走
        assert sina_symbol("900901") == "sh900901"

    def test_bs_code_handles_index_vs_stock(self) -> None:
        """000300（沪深300，上交所）与 000001（平安银行，深交所）前缀必须不同。"""
        from app.data.sources.baostock_source import bs_code

        assert bs_code("000300", "index") == "sh.000300"
        assert bs_code("000905", "index") == "sh.000905"
        assert bs_code("399006", "index") == "sz.399006"
        assert bs_code("000001", "stock") == "sz.000001"
        assert bs_code("600519", "stock") == "sh.600519"

    def test_ak_adjust_uses_empty_string_for_none(self) -> None:
        """AKShare 用空串表示不复权（传 'none' 会 KeyError，这是实测踩过的坑）。"""
        from app.data.sources.akshare_source import ak_adjust

        assert ak_adjust("qfq") == "qfq"
        assert ak_adjust("hfq") == "hfq"
        assert ak_adjust("none") == ""

    def test_efinance_does_not_claim_index(self) -> None:
        """efinance 无法区分指数与个股，必须不支持 index。

        实测 000905：`ef.stock.get_quote_history` 返回「厦门港务」7.79 元，
        而中证 500 指数同日收 6283.01——静默取错标的比取不到更危险。
        """
        from app.data.sources.efinance_source import EfinanceSource

        src = EfinanceSource()
        assert src.supports("index") is False
        assert "index" not in src.supported
        assert src.supports("stock") is True
        assert src.supports("etf") is True
        assert src.supports("fund") is False, "场外基金净值仍交给 akshare"


# ---------------------------------------------------------------------------
# 字段归一化
# ---------------------------------------------------------------------------


class TestNormalization:
    def test_chinese_columns_from_eastmoney(self) -> None:
        frame = pd.DataFrame(
            {
                "日期": ["2024-01-02", "2024-01-03"],
                "开盘": [10.0, 10.2],
                "收盘": [10.1, 10.3],
                "最高": [10.5, 10.6],
                "最低": [9.9, 10.0],
                "成交量": [1000, 1200],
                "成交额": [10100, 12360],
                "涨跌幅": [1.0, 1.98],
            }
        )
        normalized = normalize_frame(frame, source="akshare")
        assert set(["trade_date", "open", "close", "high", "low", "volume", "amount", "pct_chg"]) <= set(
            normalized.columns
        )
        assert normalized.iloc[0]["trade_date"] == date(2024, 1, 2)
        assert normalized.iloc[0]["close"] == pytest.approx(10.1)
        assert normalized.iloc[0]["source"] == "akshare"

    def test_english_columns_from_sina_and_baostock(self) -> None:
        frame = pd.DataFrame(
            {
                "date": ["2024-01-02"],
                "open": ["7.72"],
                "high": ["7.74"],
                "low": ["7.57"],
                "close": ["7.57"],
                "volume": ["115836645"],
                "amount": ["1075742252.45"],
                "pctChg": ["-1.9169"],
            }
        )
        normalized = normalize_frame(frame, source="baostock")
        assert normalized.iloc[0]["trade_date"] == date(2024, 1, 2)
        assert normalized.iloc[0]["close"] == pytest.approx(7.57)
        assert normalized.iloc[0]["volume"] == pytest.approx(115836645.0)

    def test_fund_nav_columns(self) -> None:
        frame = pd.DataFrame(
            {"净值日期": ["2024-01-02"], "单位净值": [3.37], "累计净值": [3.37], "日增长率": [-2.18]}
        )
        normalized = normalize_frame(frame, source="akshare")
        assert normalized.iloc[0]["nav_date"] == date(2024, 1, 2)
        assert normalized.iloc[0]["unit_nav"] == pytest.approx(3.37)
        navs = frame_to_navs(normalized, "110022", source="akshare")
        assert len(navs) == 1
        assert navs[0].code == "110022"
        assert navs[0].daily_return == pytest.approx(-2.18)

    def test_empty_frame_does_not_raise(self) -> None:
        """数据源失败时常常返回空表：必须返回空 DataFrame 而不是 KeyError。"""
        assert normalize_frame(pd.DataFrame()).empty
        assert normalize_frame(pd.DataFrame(columns=[])).empty
        assert frame_to_bars(normalize_frame(pd.DataFrame()), "000001") == []
        assert frame_to_navs(normalize_frame(pd.DataFrame()), "110022") == []

    def test_rows_with_bad_price_are_dropped(self) -> None:
        frame = pd.DataFrame(
            {"日期": ["2024-01-02", "2024-01-03"], "开盘": [10.0, None], "收盘": [10.1, None], "最高": [10.5, None], "最低": [9.9, None]}
        )
        normalized = normalize_frame(frame)
        assert len(normalized) == 1, "收盘价为空的行（停牌占位）应被剔除"

    def test_numeric_strings_and_percent_signs(self) -> None:
        frame = pd.DataFrame({"日期": ["20240102"], "收盘": ["10.10"], "涨跌幅": ["1.98%"], "成交量": ["1,000"]})
        normalized = normalize_frame(frame)
        assert normalized.iloc[0]["close"] == pytest.approx(10.10)
        assert normalized.iloc[0]["pct_chg"] == pytest.approx(1.98)
        assert normalized.iloc[0]["volume"] == pytest.approx(1000.0)

    def test_code_normalization_in_frame(self) -> None:
        frame = pd.DataFrame({"日期": ["2024-01-02"], "代码": ["sz000001"], "收盘": [10.0]})
        normalized = normalize_frame(frame)
        assert normalized.iloc[0]["code"] == "000001"

    def test_frame_to_bars_maps_fields(self) -> None:
        frame = normalize_frame(
            pd.DataFrame({"日期": ["2024-01-02"], "开盘": [1.0], "最高": [2.0], "最低": [0.5], "收盘": [1.5], "成交量": [100]})
        )
        bars = frame_to_bars(frame, "000001", adjust="qfq", source="test")
        assert len(bars) == 1
        bar = bars[0]
        assert bar.code == "000001" and bar.trade_date == date(2024, 1, 2)
        assert bar.open == 1.0 and bar.high == 2.0 and bar.low == 0.5 and bar.close == 1.5
        row = bar.to_row()
        assert row["adjust"] == "qfq" and row["source"] == "test"

    def test_nan_becomes_none_before_db(self) -> None:
        """停牌日的空成交量必须是 NULL，不能是 NaN。

        实测 baostock 停牌日写出 9,027 行 volume/amount 均为 `'NaN'::numeric`：
        Postgres 里 NaN 比任何数都大，一个 NaN 就让整组 SUM/AVG 变 NaN，
        且 `nan >= 0` 为假会让 gates.trend_state 的量能检查静默跳过。
        根因：`normalize_frame` 的 `.map(to_float)` 产出 None 后，
        pandas 按 float64 推断又把 None 变回 NaN，`frame_to_bars` 直接透传。
        """
        frame = normalize_frame(
            pd.DataFrame(
                {
                    "日期": ["2024-01-02", "2024-01-03"],
                    "开盘": [1.0, 1.1],
                    "最高": [2.0, 2.1],
                    "最低": [0.5, 0.6],
                    "收盘": [1.5, 1.6],
                    "成交量": [100, None],
                    "成交额": [150, None],
                }
            )
        )
        # 归一化后 pandas 仍可能把缺失表示成 NaN，这正是要在入库边界拦住的
        bars = frame_to_bars(frame, "000001", source="test")
        assert len(bars) == 2
        assert bars[0].volume == 100.0 and bars[0].amount == 150.0
        assert bars[1].volume is None, "NaN 必须落成 None（入库为 NULL）"
        assert bars[1].amount is None
        assert bars[1].close == 1.6, "有价格的行不能因为成交量缺失被丢掉"
        row = bars[1].to_row()
        assert row["volume"] is None and row["amount"] is None

    def test_nav_nan_becomes_none_before_db(self) -> None:
        # 同一列里既有浮点又有缺失，pandas 才会推断成 float64 并把 None 变 NaN
        frame = normalize_frame(
            pd.DataFrame(
                {
                    "净值日期": ["2024-01-02", "2024-01-03"],
                    "单位净值": [3.37, 3.38],
                    "累计净值": [3.5, None],
                    "日增长率": [0.3, None],
                }
            )
        )
        navs = frame_to_navs(frame, "110022", source="test")
        assert navs[0].unit_nav == pytest.approx(3.37)
        assert navs[0].acc_nav == pytest.approx(3.5)
        assert navs[1].acc_nav is None, "NaN 必须落成 None（入库为 NULL）"
        assert navs[1].daily_return is None


class TestDateParsing:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("2024-01-02", date(2024, 1, 2)),
            ("20240102", date(2024, 1, 2)),
            ("2024/01/02", date(2024, 1, 2)),
            ("2024-01-02 15:00:00", date(2024, 1, 2)),
            (date(2024, 1, 2), date(2024, 1, 2)),
            (pd.Timestamp("2024-01-02"), date(2024, 1, 2)),
        ],
    )
    def test_to_date_variants(self, raw, expected) -> None:
        assert to_date(raw) == expected

    @pytest.mark.parametrize("raw", [None, "", "nan", "NaT", "None", float("nan")])
    def test_to_date_invalid(self, raw) -> None:
        assert to_date(raw) is None


class TestCodeNormalization:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("000001", "000001"),
            ("1", "000001"),
            ("sz000001", "000001"),
            ("SZ000001", "000001"),
            ("000001.SZ", "000001"),
            ("600519.SH", "600519"),
            ("sh600519", "600519"),
            # baostock 风格（点在中间）：曾经因为没处理这里而写出 .000001 这种脏代码
            ("sz.000001", "000001"),
            ("sh.600519", "600519"),
            ("SH.600519", "600519"),
            (".000001", "000001"),
            ("  600519  ", "600519"),
            ("", ""),
            (None, ""),
        ],
    )
    def test_normalize_code(self, raw, expected) -> None:
        assert normalize_code(raw) == expected

    def test_bs_code_roundtrip(self) -> None:
        """baostock 代码经 bs_code 往返后必须还是干净的 6 位代码。"""
        from app.data.sources.baostock_source import bs_code

        for code, asset_type in (("000001", "stock"), ("600519", "stock"), ("000300", "index"), ("510300", "etf")):
            prefixed = bs_code(code, asset_type)
            assert normalize_code(prefixed) == code, f"{prefixed} 归一化后不等于 {code}"

    def test_frame_code_column_is_normalized(self) -> None:
        """数据源返回带前缀的代码时，入库前必须归一化（防止出现 .000001）。"""
        frame = pd.DataFrame({"日期": ["2024-01-02"], "代码": ["sz.000001"], "收盘": [10.0]})
        normalized = normalize_frame(frame)
        assert normalized.iloc[0]["code"] == "000001"


# ---------------------------------------------------------------------------
# 失败结果 -> 异常包装
# ---------------------------------------------------------------------------


class TestAllSourcesFailedWrapper:
    def test_exception_carries_every_reason(self, fake_source_classes) -> None:
        from app.utils.retry import AllSourcesFailed

        Failing = fake_source_classes["FailingSource"]
        registry = SourceRegistry([Failing(), Failing()])
        result = registry.fetch_daily_bars("000001", START, END)
        error = registry.all_sources_failed("日线 000001", result)

        assert isinstance(error, AllSourcesFailed)
        assert "failing" in str(error)
        assert error.errors and all(v for v in error.errors.values())

    def test_no_data_error_is_not_retried(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """「无数据」是业务状态，不该被重试逻辑反复调用。"""
        from app.utils.retry import NoDataError, retry_call

        calls = {"n": 0}

        def always_empty():
            calls["n"] += 1
            raise NoDataError("没有数据")

        with pytest.raises(NoDataError):
            retry_call(always_empty, max_retries=3, base_delay=0.0, limiter=None)
        assert calls["n"] == 1, "NoDataError 不应触发重试"

    def test_transient_error_is_retried_then_succeeds(self) -> None:
        from app.utils.retry import retry_call

        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 2:
                raise ConnectionError("第一次失败")
            return "成功"

        assert retry_call(flaky, max_retries=3, base_delay=0.0, limiter=None) == "成功"
        assert calls["n"] == 2
