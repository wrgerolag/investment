"""M-12：ETF 复权口径回归测试。

背景：ETF 有年度分红，此前与指数一起被当成"一律不复权（none）"，
除息日在 MA/RSI/ATR/网格基准上制造假跌（与场外基金分红 bug 同类）。
现在口径按资产类型分流：指数 none，ETF 按配置（默认 qfq）。

两条硬约束：
1. 写库只存不复权价，前复权在读取层用阶梯因子现算（方案 A，2026-11-24）；
2. **不支持复权的兜底链路不许冒充**——拿不复权数据贴 qfq 标签
   会让全部指标建立在假价格上且无人知晓。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.config import adjust_for_asset


class TestAdjustForAsset:
    """口径权威函数的资产类型分流。"""

    def test_index_stays_none(self) -> None:
        # 指数没有分红，none 是唯一正确口径
        assert adjust_for_asset("index", "qfq") == "none"
        assert adjust_for_asset("index", "hfq") == "none"

    def test_etf_follows_config(self) -> None:
        # M-12：ETF 有年度分红，按配置走复权
        assert adjust_for_asset("etf", "qfq") == "qfq"
        assert adjust_for_asset("etf", "hfq") == "hfq"
        assert adjust_for_asset("etf", "none") == "none"

    def test_stock_follows_config(self) -> None:
        assert adjust_for_asset("stock", "qfq") == "qfq"

    def test_default_is_qfq(self) -> None:
        assert adjust_for_asset("etf") == "qfq"


class TestSyncAdjustDelegates:
    """sync 的写库口径：方案 A 之后一律存不复权价，复权在读取层现算。"""

    def test_sync_always_writes_raw_after_plan_a(self) -> None:
        from app.data.sync import DataSynchronizer

        sync = DataSynchronizer.__new__(DataSynchronizer)
        # 配置仍是 qfq（读取层偏好），但写库口径不受它影响
        sync.settings = type("S", (), {"strategy": type("T", (), {"adjust": "qfq"})()})()
        assert sync._adjust_for("etf") == "none"
        assert sync._adjust_for("index") == "none"
        assert sync._adjust_for("stock") == "none"


class TestEtfSourceNoImpersonation:
    """数据源层面：不复权链路不许在复权请求下冒充。"""

    @staticmethod
    def _akshare() -> object:
        from app.data.sources.akshare_source import AkshareSource

        return AkshareSource()

    def test_sina_fallback_refuses_qfq_request(self, monkeypatch) -> None:
        """东财**传输故障** + 请求 qfq -> 明确报错，不拿新浪不复权数据冒充。

        故障必须是 SourceError 而不是 NoDataError：后者会让同步层把这段
        判成「源没有这只标的」并推进水位，数据从此永久缺失（P0-B）。
        """
        src = self._akshare()

        def fake_call(func, *args, **kwargs):
            what = kwargs.get("what", "")
            if "fund_etf_hist_em" in what:
                raise RuntimeError("东财不通（模拟）")
            if "fund_etf_hist_sina" in what:
                return pd.DataFrame(
                    {
                        "trade_date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
                        "open": [4.0, 4.0], "high": [4.1, 4.1],
                        "low": [3.9, 3.9], "close": [4.0, 4.0],
                        "volume": [1, 1],
                    }
                )
            raise AssertionError(f"未预期的调用：{what}")

        monkeypatch.setattr(src, "_call", fake_call)
        from app.data.sources.base import NoDataError, SourceError

        with pytest.raises(SourceError, match="复权|冒充") as excinfo:
            src._fetch_etf_bars("510300", date(2024, 1, 2), date(2024, 1, 10), adjust="qfq")
        assert not isinstance(excinfo.value, NoDataError)

    def test_sina_fallback_refuses_qfq_when_em_empty(self, monkeypatch) -> None:
        """东财**成功返回但为空** + 请求 qfq -> SourceError（空响应不构成无数据）。"""
        src = self._akshare()

        def fake_call(func, *args, **kwargs):
            what = kwargs.get("what", "")
            if "fund_etf_hist_em" in what:
                return pd.DataFrame()
            raise AssertionError(f"请求复权时不该调用新浪链路：{what}")

        monkeypatch.setattr(src, "_call", fake_call)
        from app.utils.retry import SourceError

        with pytest.raises(SourceError, match="复权|冒充"):
            src._fetch_etf_bars("510300", date(2024, 1, 2), date(2024, 1, 10), adjust="qfq")

    def test_sina_fallback_used_when_none_requested(self, monkeypatch) -> None:
        """请求 none 时新浪兜底正常放行（它的数据就是 none 口径）。"""
        src = self._akshare()

        def fake_call(func, *args, **kwargs):
            what = kwargs.get("what", "")
            if "fund_etf_hist_em" in what:
                raise RuntimeError("东财不通（模拟）")
            if "fund_etf_hist_sina" in what:
                return pd.DataFrame(
                    {
                        "trade_date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
                        "open": [4.0, 4.0], "high": [4.1, 4.1],
                        "low": [3.9, 3.9], "close": [4.0, 4.0],
                        "volume": [1, 1],
                    }
                )
            raise AssertionError(f"未预期的调用：{what}")

        monkeypatch.setattr(src, "_call", fake_call)
        bars = src._fetch_etf_bars("510300", date(2024, 1, 2), date(2024, 1, 10), adjust="none")
        assert bars, "none 请求应放行新浪兜底"
        assert all(b.adjust == "none" for b in bars)

    def test_em_chain_uses_requested_adjust(self, monkeypatch) -> None:
        """东财链路必须按请求口径打标（qfq 数据贴 qfq 标签）。"""
        src = self._akshare()
        captured: dict = {}

        def fake_call(func, *args, **kwargs):
            what = kwargs.get("what", "")
            if "fund_etf_hist_em" in what:
                captured["adjust"] = kwargs.get("adjust")
                return pd.DataFrame(
                    {
                        "trade_date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
                        "open": [4.0, 4.0], "high": [4.1, 4.1],
                        "low": [3.9, 3.9], "close": [4.0, 4.0],
                        "volume": [1, 1],
                    }
                )
            raise AssertionError(f"未预期的调用：{what}")

        monkeypatch.setattr(src, "_call", fake_call)
        bars = src._fetch_etf_bars("510300", date(2024, 1, 2), date(2024, 1, 10), adjust="qfq")
        assert captured["adjust"] == "qfq", "东财链路必须请求 qfq"
        assert all(b.adjust == "qfq" for b in bars)

    def test_efinance_refuses_qfq_for_etf(self) -> None:
        """efinance 的基金行情接口无复权参数，请求 qfq 时直接报错。"""
        from app.data.sources.base import NoDataError
        from app.data.sources.efinance_source import EfinanceSource

        src = EfinanceSource()
        with pytest.raises(NoDataError, match="复权|冒充"):
            src.fetch_daily_bars(
                "510300", date(2024, 1, 2), date(2024, 1, 10), asset_type="etf", adjust="qfq"
            )


class TestEtfBackfillAdjust:
    """ETF 补数路径：东财复权优先，退新浪时如实降级为 none。"""

    def test_falls_back_to_none_with_disclosure(self, monkeypatch) -> None:
        import sys
        from types import ModuleType

        from app.data import etf_backfill

        fake_ak = ModuleType("akshare")

        def _em(**kwargs):
            raise RuntimeError("东财不通（模拟）")

        def _sina(**kwargs):
            return pd.DataFrame(
                {
                    "date": pd.to_datetime(["2024-01-02", "2024-01-03"]),
                    "open": [4.0, 4.0], "high": [4.1, 4.1],
                    "low": [3.9, 3.9], "close": [4.0, 4.0],
                    "volume": [1, 1],
                }
            )

        fake_ak.fund_etf_hist_em = _em
        fake_ak.fund_etf_hist_sina = _sina
        monkeypatch.setitem(sys.modules, "akshare", fake_ak)
        # 链路是 东财 -> 雪球 -> 新浪：这里要验证的是「东财失败后退新浪」，
        # 所以把雪球也固定为无数据，避免测试里真的走网络。
        monkeypatch.setattr(
            etf_backfill, "fetch_etf_history_xueqiu", lambda code: (None, "qfq")
        )

        frame, used = etf_backfill.fetch_etf_history("510300")
        assert used == "none", "退新浪必须如实把口径降级为 none 并返回"
        assert frame is not None and not frame.empty
