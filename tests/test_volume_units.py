"""成交量单位口径回归（延后项落地设计 §1 / §2.3 / §6）。

库内唯一单位由 schema 声明：`app/models.py` `volume` 注释「成交量（股/份）」。
东财系接口返回**手**（1 手 = 100 股/份），新浪/腾讯兜底实测已是股/份。

两条硬约束：
1. **按接口换算，不按数据源一刀切**——给新浪链路也乘 100 就是把正确数据改错；
2. 换算只动 volume，不动 amount（三源实测一致，单位是元）、不动价格。

另覆盖 ETF 补数链路：东财返回中文列名帧，早先直接丢给按 `date` 取值的
`_save_bars` → 静默写 0 行；丢给 `compute_interval_returns` → KeyError('date')。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.data.sources.base import VOLUME_LOT_SIZE, lots_to_shares, normalize_frame

START = date(2026, 11, 16)
END = date(2026, 11, 17)

# 本机实测：600011 在 2026-11-17 的东财 volume=745,191（手）、
# baostock/新浪 volume=74,519,121（股），三源 amount 同为 581,566,394 元。
LOTS = 745191.0
SHARES = LOTS * VOLUME_LOT_SIZE
AMOUNT = 581566394.0
CLOSE = 7.8


def lots_frame() -> pd.DataFrame:
    """东财系接口的原始帧：中文列名 + 成交量单位「手」。"""
    return pd.DataFrame(
        {
            "日期": ["2026-11-16", "2026-11-17"],
            "开盘": [CLOSE - 0.05, CLOSE - 0.02],
            "收盘": [CLOSE - 0.03, CLOSE],
            "最高": [CLOSE + 0.06, CLOSE + 0.04],
            "最低": [CLOSE - 0.08, CLOSE - 0.05],
            "成交量": [LOTS - 1000, LOTS],
            "成交额": [AMOUNT - 1e6, AMOUNT],
        }
    )


def shares_frame() -> pd.DataFrame:
    """新浪/腾讯兜底的原始帧：英文列名 + 成交量已是「股/份」。"""
    return pd.DataFrame(
        {
            "date": ["2026-11-16", "2026-11-17"],
            "open": [CLOSE - 0.05, CLOSE - 0.02],
            "close": [CLOSE - 0.03, CLOSE],
            "high": [CLOSE + 0.06, CLOSE + 0.04],
            "low": [CLOSE - 0.08, CLOSE - 0.05],
            "volume": [SHARES - 100000, SHARES],
            "amount": [AMOUNT - 1e6, AMOUNT],
        }
    )


class TestLotsToShares:
    """纯函数：换算规则显式、可单测，不靠运行时推断。"""

    def test_volume_multiplied_by_lot_size(self) -> None:
        out = lots_to_shares(normalize_frame(lots_frame(), source="akshare"))
        assert out["volume"].tolist() == [(LOTS - 1000) * 100, SHARES]

    def test_amount_and_prices_untouched(self) -> None:
        frame = normalize_frame(lots_frame(), source="akshare")
        before = frame.copy(deep=True)
        out = lots_to_shares(frame)
        for col in ("amount", "open", "high", "low", "close", "trade_date"):
            assert out[col].tolist() == before[col].tolist(), f"{col} 不该被换算改动"

    def test_input_frame_not_mutated(self) -> None:
        frame = normalize_frame(lots_frame(), source="akshare")
        original = frame["volume"].tolist()
        lots_to_shares(frame)
        assert frame["volume"].tolist() == original

    def test_nan_stays_nan(self) -> None:
        """缺失不填 0、不猜：NaN × 100 仍是 NaN。"""
        frame = normalize_frame(lots_frame(), source="akshare")
        frame.loc[0, "volume"] = float("nan")
        out = lots_to_shares(frame)
        assert pd.isna(out["volume"].iloc[0])
        assert out["volume"].iloc[1] == SHARES

    def test_missing_volume_column_is_passthrough(self) -> None:
        frame = normalize_frame(pd.DataFrame({"日期": ["2026-11-17"], "收盘": [CLOSE]}))
        out = lots_to_shares(frame)
        assert "volume" not in out.columns
        assert out["close"].iloc[0] == CLOSE

    def test_empty_and_none_are_passthrough(self) -> None:
        assert lots_to_shares(pd.DataFrame()).empty
        assert lots_to_shares(None) is None

    def test_lot_size_is_100(self) -> None:
        assert VOLUME_LOT_SIZE == 100


# ---------------------------------------------------------------------------
# akshare：东财乘、新浪不乘（同一天同一标的，两条链路结果必须一致）
# ---------------------------------------------------------------------------


def _akshare():
    from app.data.sources.akshare_source import AkshareSource

    return AkshareSource()


def _fake_call(
    monkeypatch, src, *, em: str, sina: str, fail_em: bool, fail_sina: bool = False
) -> dict:
    """按接口名分派假帧；fail_*=True 时模拟该链路传输故障以走下一档。"""
    seen: dict[str, int] = {}

    def fake(func, *args, **kwargs):
        what = kwargs.get("what", "")
        seen[what] = seen.get(what, 0) + 1
        if em in what:
            if fail_em:
                raise RuntimeError("东财不通（模拟）")
            return lots_frame()
        if sina in what:
            if fail_sina:
                raise RuntimeError("新浪不通（模拟）")
            return shares_frame()
        raise AssertionError(f"未预期的调用：{what}")

    monkeypatch.setattr(src, "_call", fake)
    return seen


@pytest.mark.parametrize(
    "asset_type,code,em,sina,adjust",
    [
        ("stock", "600011", "stock_zh_a_hist", "stock_zh_a_daily", "qfq"),
        ("etf", "510300", "fund_etf_hist_em", "fund_etf_hist_sina", "none"),
        ("index", "000300", "index_zh_a_hist", "stock_zh_index_daily", "none"),
    ],
)
class TestAksharePerInterface:
    def test_eastmoney_chain_converts(self, monkeypatch, asset_type, code, em, sina, adjust) -> None:
        src = _akshare()
        # 新链路是「非东财优先」，要验证东财换算必须先让前面的新浪链路失败
        seen = _fake_call(monkeypatch, src, em=em, sina=sina, fail_em=False, fail_sina=True)
        bars = src.fetch_daily_bars(code, START, END, asset_type=asset_type, adjust=adjust)
        assert bars and any(em in key for key in seen)
        assert bars[-1].volume == SHARES, "东财「手」必须换算成股/份"
        assert bars[-1].amount == pytest.approx(AMOUNT)
        assert bars[-1].close == pytest.approx(CLOSE)

    def test_sina_chain_does_not_convert(self, monkeypatch, asset_type, code, em, sina, adjust) -> None:
        src = _akshare()
        seen = _fake_call(monkeypatch, src, em=em, sina=sina, fail_em=True)
        bars = src.fetch_daily_bars(code, START, END, asset_type=asset_type, adjust=adjust)
        assert bars and any(sina in k for k in seen), "东财故障后应走新浪兜底"
        assert bars[-1].volume == SHARES, "新浪已是股/份，再乘 100 就是把正确数据改错"
        assert bars[-1].amount == pytest.approx(AMOUNT)


class TestAkshareFundNavNotConverted:
    def test_fund_bars_have_no_volume(self, monkeypatch) -> None:
        """场外基金用单位净值当日线，没有成交量：必须是 None，不能换算出 0 或假值。"""
        src = _akshare()
        frame = pd.DataFrame(
            {"净值日期": ["2026-11-17"], "单位净值": [3.37], "累计净值": [3.37], "日增长率": [-2.18]}
        )

        def fake(func, *args, **kwargs):
            return frame

        monkeypatch.setattr(src, "_call", fake)
        bars = src.fetch_daily_bars("110022", START, END, asset_type="fund")
        assert bars and bars[0].close == pytest.approx(3.37)
        assert bars[0].volume is None and bars[0].amount is None


# ---------------------------------------------------------------------------
# efinance：股票换算；ETF 拿到净值帧时拒绝产出无价格 bar（§6.1）
# ---------------------------------------------------------------------------


class TestEfinanceUnits:
    @staticmethod
    def _patch_retry(monkeypatch, frame) -> None:
        import app.data.sources.efinance_source as mod

        def fake_retry(func, *args, **kwargs):
            return frame

        monkeypatch.setattr(mod, "retry_call", fake_retry)

    def test_stock_volume_converted(self, monkeypatch) -> None:
        from app.data.sources.efinance_source import EfinanceSource

        self._patch_retry(monkeypatch, lots_frame())
        bars = EfinanceSource().fetch_daily_bars(
            "600011", START, END, asset_type="stock", adjust="qfq"
        )
        assert bars[-1].volume == SHARES
        assert bars[-1].amount == pytest.approx(AMOUNT)

    def test_etf_nav_frame_refused(self, monkeypatch) -> None:
        """实测 ef.fund.get_quote_history('510300') 返回基金净值帧（无 close）。

        早先 normalize_frame 因 unit_nav 非空而保留行，frame_to_bars 产出
        3,533 条 close=None/volume=None 的空 bar。必须明确拒绝并让注册表降级。
        """
        from app.data.sources.base import NoDataError
        from app.data.sources.efinance_source import EfinanceSource

        nav_frame = pd.DataFrame(
            {
                "日期": ["2026-11-16", "2026-11-17"],
                "单位净值": [3.36, 3.37],
                "累计净值": [3.36, 3.37],
                "涨跌幅": [-0.3, 0.3],
            }
        )
        self._patch_retry(monkeypatch, nav_frame)
        with pytest.raises(NoDataError, match="收盘价|净值帧"):
            EfinanceSource().fetch_daily_bars(
                "510300", START, END, asset_type="etf", adjust="none"
            )

    def test_etf_with_close_converts(self, monkeypatch) -> None:
        from app.data.sources.efinance_source import EfinanceSource

        self._patch_retry(monkeypatch, lots_frame())
        bars = EfinanceSource().fetch_daily_bars(
            "510300", START, END, asset_type="etf", adjust="none"
        )
        assert bars[-1].volume == SHARES
        assert bars[-1].close == pytest.approx(CLOSE)


# ---------------------------------------------------------------------------
# ETF 补数：中文列名帧 → 归一化 → 落库行 dict 全链路（§2.3）
# ---------------------------------------------------------------------------


class TestEtfBackfillChain:
    @staticmethod
    def _fake_ak(monkeypatch, *, em_ok: bool):
        import sys
        from types import ModuleType

        fake = ModuleType("akshare")

        def _em(**kwargs):
            if not em_ok:
                raise RuntimeError("东财不通（模拟）")
            return lots_frame()

        def _sina(**kwargs):
            return shares_frame()

        fake.fund_etf_hist_em = _em
        fake.fund_etf_hist_sina = _sina
        monkeypatch.setitem(sys.modules, "akshare", fake)

    def test_eastmoney_frame_normalized_and_converted(self, monkeypatch) -> None:
        from app.data import etf_backfill

        self._fake_ak(monkeypatch, em_ok=True)
        frame, used = etf_backfill.fetch_etf_history("510300")
        assert used == "qfq"
        assert {"trade_date", "close", "volume", "amount"} <= set(frame.columns)
        assert frame["volume"].iloc[-1] == SHARES

    def test_sina_frame_normalized_not_converted(self, monkeypatch) -> None:
        from app.data import etf_backfill

        self._fake_ak(monkeypatch, em_ok=False)
        # 东财之后是雪球（也是复权），这里固定雪球无数据才轮得到新浪
        monkeypatch.setattr(
            etf_backfill, "fetch_etf_history_xueqiu", lambda code: (None, "qfq")
        )
        frame, used = etf_backfill.fetch_etf_history("510300")
        assert used == "none", "退新浪必须如实降级口径"
        assert {"trade_date", "close", "volume"} <= set(frame.columns)
        assert frame["volume"].iloc[-1] == SHARES

    def test_xueqiu_frame_kept_in_shares(self, monkeypatch) -> None:
        """雪球成交量已是股/份，不能被当成「手」再乘 100。"""
        import sys
        from types import ModuleType

        from app.data import etf_backfill

        fake = ModuleType("akshare")

        def _em(**kwargs):
            raise RuntimeError("东财不通（模拟）")

        fake.fund_etf_hist_em = _em
        fake.fund_etf_hist_sina = lambda **kwargs: None
        monkeypatch.setitem(sys.modules, "akshare", fake)

        captured: list[dict] = []

        def _fake_page(code, begin, count=-1000):
            captured.append({"code": code, "begin": begin})
            if begin is not None:
                return []
            # 时间戳是北京时间零点：1794758400000 = 2026-11-16 00:00 +08
            return [
                [1794844800000, 1234567, 4.04, 4.06, 4.02, 4.042, 0.0, 0.0, 0.0, 8.1e9],
                [1794758400000, 1998562938, 4.07, 4.08, 4.03, 4.054, 0.0, 0.0, 0.0, 8.1e9],
            ]

        monkeypatch.setattr(etf_backfill, "_xq_page", _fake_page)
        frame, used = etf_backfill.fetch_etf_history("510300")
        assert used == "qfq"
        assert len(frame) == 2
        assert list(frame["trade_date"].astype(str)) == ["2026-11-16", "2026-11-17"]
        assert frame["volume"].iloc[-1] == 1234567, "雪球量已是股，不能再乘 100"

    def test_save_bars_writes_rows_with_source(self, monkeypatch) -> None:
        """东财中文列名帧早先按 item['date'] 取值 → 实测 0/3517 行写入。"""
        from app.data import etf_backfill

        self._fake_ak(monkeypatch, em_ok=True)
        frame, used = etf_backfill.fetch_etf_history("510300")

        captured: list[dict] = []

        class _Conn:
            pass

        from contextlib import contextmanager

        @contextmanager
        def fake_transaction(engine):
            yield _Conn()

        def fake_upsert(table, rows, keys, update_cols, *, conn=None):
            captured.extend(rows)
            assert "source" in update_cols, "source 必须写入，不能留 NULL"
            return len(rows)

        monkeypatch.setattr(etf_backfill, "transaction", fake_transaction)
        monkeypatch.setattr(etf_backfill, "upsert", fake_upsert)
        monkeypatch.setattr(etf_backfill, "get_engine", lambda settings: None)

        written = etf_backfill._save_bars(None, "510300", frame, adjust=used)
        assert written == len(frame) == 2
        row = captured[-1]
        assert row["trade_date"] == date(2026, 11, 17)
        assert row["close"] == pytest.approx(CLOSE)
        assert row["volume"] == SHARES
        assert row["amount"] == pytest.approx(AMOUNT)
        assert row["adjust"] == "qfq"
        assert row["source"] == "akshare"

    def test_interval_returns_accept_normalized_frame(self, monkeypatch) -> None:
        from app.data import etf_backfill

        self._fake_ak(monkeypatch, em_ok=True)
        frame, _ = etf_backfill.fetch_etf_history("510300")
        # 只有 2 行，窗口不足 5 根 -> 全 None，但**不能抛 KeyError**
        assert etf_backfill.compute_interval_returns(frame) == {
            "ret_1w": None, "ret_1m": None, "ret_3m": None,
            "ret_6m": None, "ret_1y": None, "ret_3y": None, "ret_ytd": None,
        }

    def test_interval_returns_rejects_raw_chinese_frame(self) -> None:
        """缺列时明确报错，而不是一句看不出原因的 KeyError('date')。"""
        from app.data import etf_backfill

        with pytest.raises(ValueError, match="归一化|normalize_frame"):
            etf_backfill.compute_interval_returns(lots_frame())

    def test_interval_returns_computes_on_long_series(self) -> None:
        from app.data import etf_backfill

        days = pd.date_range("2024-01-01", periods=800, freq="B")
        frame = pd.DataFrame(
            {"trade_date": days.date, "close": [100.0 + i * 0.1 for i in range(len(days))]}
        )
        out = etf_backfill.compute_interval_returns(frame)
        assert out["ret_1y"] is not None and out["ret_1y"] > 0
        assert out["ret_3y"] > out["ret_1y"], "价格单调上行时，更长窗口收益应更大"
        assert out["ret_ytd"] is not None

    def test_interval_returns_null_when_history_shorter_than_window(self) -> None:
        """上市不足一年时，ret_1y 必须是空，不能拿「上市以来」冒充。"""
        from app.data import etf_backfill

        days = pd.date_range("2026-08-01", periods=70, freq="B")
        frame = pd.DataFrame(
            {"trade_date": days.date, "close": [1.0 + i * 0.01 for i in range(len(days))]}
        )
        out = etf_backfill.compute_interval_returns(frame)
        assert out["ret_1y"] is None
        assert out["ret_6m"] is None
        assert out["ret_3m"] is not None, "三个月窗口是完整的，应当有值"
