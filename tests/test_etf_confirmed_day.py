"""ETF 补数「只落已确认日」闸门回归（docs/deferred-landing-design-2026-11-18.md §2.3）。

实测缺陷：2026-11-18 10:31（盘中）跑 `backfill_etf_history`，东财
`fund_etf_hist_em` 把**当天的实时快照**当成一根日线返回，13 只 ETF 各多出
一行 11-18 数据，成交量只有全日的 9%（510300：1.78e8 vs 前一日 2.01e9）。
这些行落进 `daily_bars` 后，「最新行情日」跳到未收盘的今天，启动补算据此
生成当天的市场温度/信号/日报，universe 的区间收益与 nav 也按半天价格算。

两条硬约束：
1. 截止日必须来自全库同一口径 `freshness.expected_trade_date`，
   **不是** `date.today()`，也不是补数自己另写一套时间规则；
2. 丢弃要留痕（report.notes），只剩当日快照时要如实计 failed，
   不能静默当成"取到历史"。
"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from types import ModuleType

import pandas as pd
import pytest

from app.config import AppSettings
from app.data import etf_backfill

#: 已确认日（收盘且到同步时间）与其后的盘中当天
CONFIRMED = date(2026, 11, 17)
INTRADAY = date(2026, 11, 18)


def raw_em_frame(days: list[date], *, intraday_close: float | None = None) -> pd.DataFrame:
    """东财原始帧（中文列名、成交量单位「手」），最后一天可选给一个不同的收盘价。

    用原始帧而不是归一化帧：闸门必须挡在 `normalize_frame` **之后**、
    落库之前，否则测不到真实链路上被写进库的那一份数据。
    """
    closes = [4.0 + i * 0.01 for i in range(len(days))]
    if intraday_close is not None:
        closes[-1] = intraday_close
    return pd.DataFrame(
        {
            "日期": [d.isoformat() for d in days],
            "开盘": [c - 0.02 for c in closes],
            "收盘": closes,
            "最高": [c + 0.03 for c in closes],
            "最低": [c - 0.04 for c in closes],
            # 最后一根是盘中快照：成交量只有全日的零头
            "成交量": [20000000.0] * (len(days) - 1) + [1780000.0],
            "成交额": [8.0e9] * (len(days) - 1) + [7.1e8],
        }
    )


def normalized(days: list[date]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "trade_date": days,
            "close": [4.0 + i * 0.01 for i in range(len(days))],
        }
    )


class TestDropUnconfirmedBars:
    """纯函数：过滤规则显式、可单测，不靠运行时推断。"""

    def test_drops_rows_after_cutoff(self) -> None:
        frame = normalized([CONFIRMED - timedelta(days=1), CONFIRMED, INTRADAY])
        kept, dropped = etf_backfill.drop_unconfirmed_bars(frame, CONFIRMED)
        assert kept["trade_date"].tolist() == [CONFIRMED - timedelta(days=1), CONFIRMED]
        assert dropped == [INTRADAY]

    def test_cutoff_day_itself_is_kept(self) -> None:
        """边界：已确认日当天必须保留，否则收盘后补数会把当天正常日线也丢掉。"""
        frame = normalized([CONFIRMED])
        kept, dropped = etf_backfill.drop_unconfirmed_bars(frame, CONFIRMED)
        assert len(kept) == 1
        assert dropped == []

    def test_dropped_dates_sorted_and_unique(self) -> None:
        days = [INTRADAY + timedelta(days=1), INTRADAY, INTRADAY, CONFIRMED]
        _, dropped = etf_backfill.drop_unconfirmed_bars(normalized(days), CONFIRMED)
        assert dropped == [INTRADAY, INTRADAY + timedelta(days=1)]

    def test_index_is_reset(self) -> None:
        """落库走 to_dict('records')，索引不重置会留下空洞行号。"""
        frame = normalized([CONFIRMED, INTRADAY, INTRADAY + timedelta(days=1)])
        kept, _ = etf_backfill.drop_unconfirmed_bars(frame, CONFIRMED)
        assert list(kept.index) == [0]

    def test_input_frame_not_mutated(self) -> None:
        frame = normalized([CONFIRMED, INTRADAY])
        etf_backfill.drop_unconfirmed_bars(frame, CONFIRMED)
        assert frame["trade_date"].tolist() == [CONFIRMED, INTRADAY]

    def test_empty_and_none_are_passthrough(self) -> None:
        empty = pd.DataFrame()
        kept, dropped = etf_backfill.drop_unconfirmed_bars(empty, CONFIRMED)
        assert kept is empty and dropped == []
        kept, dropped = etf_backfill.drop_unconfirmed_bars(None, CONFIRMED)
        assert kept is None and dropped == []

    def test_nothing_dropped_when_all_confirmed(self) -> None:
        frame = normalized([CONFIRMED - timedelta(days=2), CONFIRMED])
        kept, dropped = etf_backfill.drop_unconfirmed_bars(frame, CONFIRMED)
        assert len(kept) == 2 and dropped == []


class TestBackfillConfirmedDayGate:
    """联网补数链路：写库与算收益都只能看到已确认日的数据。"""

    @staticmethod
    def _patch(
        monkeypatch,
        frame: pd.DataFrame,
        *,
        confirmed: date | None,
    ) -> dict:
        """假 akshare + 假已确认日 + 拦下三个写库函数（不碰真库）。"""
        fake_ak = ModuleType("akshare")
        fake_ak.fund_etf_hist_em = lambda **kwargs: frame
        fake_ak.fund_etf_hist_sina = lambda **kwargs: pytest.fail("东财成功时不该退新浪")
        monkeypatch.setitem(sys.modules, "akshare", fake_ak)

        import app.data.freshness as freshness

        monkeypatch.setattr(freshness, "expected_trade_date", lambda settings: confirmed)

        seen: dict = {"bars": [], "universe": [], "registered": []}

        def fake_save(settings, code, saved_frame, *, adjust="qfq"):
            seen["bars"].append((code, saved_frame, adjust))
            return len(saved_frame)

        def fake_universe(settings, code, saved_frame, returns, report):
            seen["universe"].append((code, saved_frame, returns))
            return 1

        def fake_register(settings, code):
            seen["registered"].append(code)
            return 1

        monkeypatch.setattr(etf_backfill, "_save_bars", fake_save)
        monkeypatch.setattr(etf_backfill, "_update_universe", fake_universe)
        monkeypatch.setattr(etf_backfill, "_register_etf", fake_register)
        return seen

    def test_intraday_snapshot_never_reaches_storage(self, monkeypatch, settings: AppSettings) -> None:
        days = [CONFIRMED - timedelta(days=i) for i in range(4, -1, -1)] + [INTRADAY]
        seen = self._patch(monkeypatch, raw_em_frame(days), confirmed=CONFIRMED)
        report = etf_backfill.backfill_etf_history(settings, ["510300"])

        assert report.fetched == 1
        assert report.written_bars == 5, "盘中那根不能计入写入行数"
        _, saved, _ = seen["bars"][0]
        assert max(saved["trade_date"]) == CONFIRMED
        assert INTRADAY not in set(saved["trade_date"])

    def test_disclosure_names_the_dropped_day(self, monkeypatch, settings: AppSettings) -> None:
        days = [CONFIRMED, INTRADAY]
        self._patch(monkeypatch, raw_em_frame(days), confirmed=CONFIRMED)
        report = etf_backfill.backfill_etf_history(settings, ["510300"])
        assert any(
            INTRADAY.isoformat() in note and "未确认" in note for note in report.notes
        ), f"丢弃必须留痕，实际 notes={report.notes}"

    def test_returns_and_nav_use_confirmed_close(self, monkeypatch, settings: AppSettings) -> None:
        """收益与 nav 必须按已确认日收盘价算，不能按盘中价（4.99 vs 4.04）。"""
        days = [CONFIRMED - timedelta(days=i) for i in range(4, -1, -1)] + [INTRADAY]
        seen = self._patch(
            monkeypatch, raw_em_frame(days, intraday_close=4.99), confirmed=CONFIRMED
        )
        etf_backfill.backfill_etf_history(settings, ["510300"])

        _, saved, returns = seen["universe"][0]
        assert max(saved["trade_date"]) == CONFIRMED
        assert float(saved.sort_values("trade_date")["close"].iloc[-1]) == pytest.approx(4.04)
        assert returns == etf_backfill.compute_interval_returns(saved)

    def test_cutoff_is_expected_trade_date_not_today(self, monkeypatch, settings: AppSettings) -> None:
        """把已确认日钉在一个与真实时钟无关的日期上，证明闸门用的是同一口径真源。"""
        pinned = date(2024, 1, 5)
        days = [date(2024, 1, d) for d in (2, 3, 4, 5, 8, 9)]
        seen = self._patch(monkeypatch, raw_em_frame(days), confirmed=pinned)
        report = etf_backfill.backfill_etf_history(settings, ["510300"])

        _, saved, _ = seen["bars"][0]
        assert saved["trade_date"].tolist() == [date(2024, 1, d) for d in (2, 3, 4, 5)]
        assert report.written_bars == 4
        assert any("2024-01-08" in note for note in report.notes)

    def test_only_intraday_frame_is_reported_failed(self, monkeypatch, settings: AppSettings) -> None:
        """只剩当日快照 = 没有可用日线：如实计 failed，不写库、不算收益。"""
        seen = self._patch(monkeypatch, raw_em_frame([INTRADAY]), confirmed=CONFIRMED)
        report = etf_backfill.backfill_etf_history(settings, ["510300"])

        assert report.fetched == 0
        assert report.written_bars == 0
        assert report.updated_returns == 0
        assert seen["bars"] == [] and seen["universe"] == []
        assert "510300" in report.failed
        assert "未确认" in report.failed["510300"]

    def test_calendar_missing_falls_back_to_yesterday(self, monkeypatch, settings: AppSettings) -> None:
        """日历覆盖不到（expected_trade_date 返回 None）时保守退到昨天，绝不放行当天。"""
        today = date.today()
        days = [today - timedelta(days=2), today - timedelta(days=1), today]
        seen = self._patch(monkeypatch, raw_em_frame(days), confirmed=None)
        report = etf_backfill.backfill_etf_history(settings, ["510300"])

        _, saved, _ = seen["bars"][0]
        assert max(saved["trade_date"]) == today - timedelta(days=1)
        assert report.written_bars == 2

    def test_no_false_disclosure_when_nothing_dropped(self, monkeypatch, settings: AppSettings) -> None:
        days = [CONFIRMED - timedelta(days=1), CONFIRMED]
        self._patch(monkeypatch, raw_em_frame(days), confirmed=CONFIRMED)
        report = etf_backfill.backfill_etf_history(settings, ["510300"])
        assert not any("未确认" in note for note in report.notes)
        assert report.failed == {}


class TestUpdateUniverseAsOf:
    """收益重算后口径日必须跟着数据走，不能留着排行快照的旧日期。

    实测缺陷：13 只 ETF 的 ret_*/nav 已按本地日线重算，`returns_as_of`
    却仍停在排行快照日 2026-10-15——新鲜度闸门据此把新收益误判成陈旧。
    约定见 `app/data/universe.py::save_universe`：谁重算 ret_*，谁带口径日。
    """

    @staticmethod
    def _capture(monkeypatch, frame: pd.DataFrame, *, columns: list[str]) -> dict:
        from contextlib import contextmanager

        seen: dict = {}

        class _Result:
            rowcount = 1

        class _Conn:
            def execute(self, stmt):
                seen["params"] = dict(stmt.compile().params)
                return _Result()

        @contextmanager
        def fake_transaction(engine):
            yield _Conn()

        class _Inspector:
            def get_columns(self, table_name):
                return [{"name": c} for c in columns]

        monkeypatch.setattr(etf_backfill, "transaction", fake_transaction)
        monkeypatch.setattr(etf_backfill, "get_engine", lambda settings: None)
        monkeypatch.setattr(etf_backfill, "inspect", lambda conn: _Inspector())
        etf_backfill._update_universe(
            None, "510300", frame, etf_backfill.compute_interval_returns(frame), etf_backfill.EtfBackfillReport()
        )
        return seen

    def test_as_of_is_last_confirmed_day(self, monkeypatch) -> None:
        days = [CONFIRMED - timedelta(days=i) for i in range(4, -1, -1)]
        frame = normalized(days)
        seen = self._capture(monkeypatch, frame, columns=["code", "asset_type", "nav", "returns_as_of"])
        assert seen["params"]["returns_as_of"] == CONFIRMED
        assert seen["params"]["nav"] == pytest.approx(float(frame["close"].iloc[-1]))

    def test_as_of_never_the_intraday_day(self, monkeypatch) -> None:
        """闸门过滤后的帧传进来，口径日只能是已确认日，不能是盘中当天。"""
        days = [CONFIRMED - timedelta(days=i) for i in range(4, -1, -1)] + [INTRADAY]
        kept, _ = etf_backfill.drop_unconfirmed_bars(normalized(days), CONFIRMED)
        seen = self._capture(monkeypatch, kept, columns=["code", "asset_type", "nav", "returns_as_of"])
        assert seen["params"]["returns_as_of"] == CONFIRMED
        assert seen["params"]["returns_as_of"] != INTRADAY

    def test_missing_column_is_stripped(self, monkeypatch) -> None:
        """旧库 / SQLite 镜像缺列时剥掉该键，不引用不存在的列。"""
        frame = normalized([CONFIRMED])
        seen = self._capture(monkeypatch, frame, columns=["code", "asset_type", "nav"])
        assert "returns_as_of" not in seen["params"]
        assert seen["params"]["nav"] == pytest.approx(4.0)
