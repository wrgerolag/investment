"""真实账本纯函数测试（不需要数据库）。

覆盖 P1-P4 的口径边界：
* 交割单解析：合法行、缺列、重复 event_id、卖超
* 回放：买入成本含费、卖出按平均成本结转、送转校准、现金为负
* 估值：缺价 fail-closed、空仓合法
* 对账：现金差 <0.01 与份额逐只一致两个条件必须同时满足
* 绩效：TWR 剔除入金影响、XIRR 口径、四桶可加性
"""

from __future__ import annotations

import math
from datetime import date

import pytest

from app.ledger.csvio import LedgerEvent, parse_csv
from app.ledger.engine import (
    Book,
    LedgerError,
    Position,
    apply_event,
    book_on,
    reconcile,
    replay,
    value_day,
)
from app.ledger.metrics import (
    attribute,
    benchmark_cumulative,
    daily_returns,
    external_flows,
    performance,
    twr,
)

D1 = date(2026, 11, 23)
D2 = date(2026, 11, 24)
D3 = date(2026, 11, 25)


def ev(**kwargs) -> LedgerEvent:
    base = dict(event_id="e", event_date=D1, kind="deposit", amount=0.0)
    base.update(kwargs)
    return LedgerEvent(**base)


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


class TestParseCsv:
    def _write(self, tmp_path, text: str):
        path = tmp_path / "s.csv"
        path.write_text(text, encoding="utf-8-sig")
        return path

    def test_parses_trade_and_cash_rows(self, tmp_path) -> None:
        path = self._write(
            tmp_path,
            "event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id\n"
            "a1,2026-11-23,buy,510300,etf,100,4.02,5,,\n"
            "a2,2026-11-23,deposit,,,,,,20000,\n",
        )
        result = parse_csv(path)
        assert result.ok
        assert len(result.events) == 2
        buy = result.events[0]
        assert buy.code == "510300" and buy.shares == 100 and buy.price == pytest.approx(4.02)
        assert buy.fee == pytest.approx(5)
        assert result.events[1].amount == pytest.approx(20000)

    def test_missing_required_column_is_reported(self, tmp_path) -> None:
        path = self._write(tmp_path, "event_id,kind\nx,buy\n")
        result = parse_csv(path)
        assert not result.ok
        assert "缺少必需列" in result.issues[0].message

    def test_duplicate_event_id_in_file_rejected(self, tmp_path) -> None:
        path = self._write(
            tmp_path,
            "event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id\n"
            "dup,2026-11-23,buy,510300,etf,100,4.02,0,,\n"
            "dup,2026-11-24,buy,510300,etf,100,4.02,0,,\n",
        )
        result = parse_csv(path)
        assert not result.ok
        assert result.duplicates_in_file == ["dup"]
        assert len(result.events) == 1, "只保留第一条，第二条记 issue"

    def test_trade_without_price_rejected(self, tmp_path) -> None:
        path = self._write(
            tmp_path,
            "event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id\n"
            "x,2026-11-23,buy,510300,etf,100,0,0,,\n",
        )
        result = parse_csv(path)
        assert not result.ok
        assert any("成交价" in i.message for i in result.issues)

    def test_cash_event_needs_positive_amount(self, tmp_path) -> None:
        path = self._write(
            tmp_path,
            "event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id\n"
            "x,2026-11-23,deposit,,,,,,0,\n",
        )
        result = parse_csv(path)
        assert not result.ok
        assert any("金额必须为正" in i.message for i in result.issues)

    def test_gbk_encoding_supported(self, tmp_path) -> None:
        path = tmp_path / "gbk.csv"
        path.write_bytes(
            "event_id,date,kind,code,asset_type,shares,price,fee,amount,plan_id\n"
            "x,2026-11-23,deposit,,,,,,20000,\n".encode("gbk")
        )
        assert len(parse_csv(path).events) == 1


# ---------------------------------------------------------------------------
# 回放
# ---------------------------------------------------------------------------


class TestReplay:
    def test_buy_cost_includes_fee(self) -> None:
        book = Book(cash=10000)
        apply_event(book, ev(kind="buy", code="510300", asset_type="etf", shares=100, price=4.0, fee=5))
        pos = book.positions[("510300", "etf")]
        assert pos.shares == 100
        assert pos.cost == pytest.approx(405)
        assert book.cash == pytest.approx(9595)

    def test_sell_uses_average_cost(self) -> None:
        book = Book(cash=5000)  # 买入也要过现金检查（曾经在买入分支提前 return 漏掉）
        apply_event(book, ev(kind="buy", code="A", asset_type="stock", shares=100, price=10, fee=0))
        apply_event(book, ev(kind="buy", code="A", asset_type="stock", shares=100, price=20, fee=0))
        assert book.positions[("A", "stock")].cost_price == pytest.approx(15)
        apply_event(book, ev(kind="sell", code="A", asset_type="stock", shares=100, price=30, fee=0))
        pos = book.positions[("A", "stock")]
        assert pos.shares == 100
        assert pos.cost == pytest.approx(1500), "剩下一半成本，不随卖价变"

    def test_full_sell_removes_position(self) -> None:
        book = Book(cash=1000)
        apply_event(book, ev(kind="buy", code="A", asset_type="etf", shares=100, price=1, fee=0))
        apply_event(book, ev(kind="sell", code="A", asset_type="etf", shares=100, price=1, fee=0))
        assert book.held() == {}, "清仓后不留 0 股残影"

    def test_oversell_raises(self) -> None:
        book = Book(cash=1000)
        with pytest.raises(LedgerError, match="只持有"):
            apply_event(book, ev(kind="sell", code="A", asset_type="etf", shares=100, price=1))

    def test_adjust_increases_shares_without_cash(self) -> None:
        book = Book(cash=100)
        apply_event(book, ev(kind="adjust", code="A", asset_type="stock", shares=100, fee=0))
        assert book.positions[("A", "stock")].shares == 100
        assert book.cash == pytest.approx(100), "送转不动现金"

    def test_negative_cash_raises(self) -> None:
        book = Book(cash=10)
        with pytest.raises(LedgerError, match="现金为负"):
            apply_event(book, ev(kind="buy", code="A", asset_type="etf", shares=100, price=1, fee=0))

    def test_replay_orders_inflow_before_outflow_same_day(self) -> None:
        """同一天既有入金又有买入时，先入金——否则会误判现金为负。"""
        events = [
            ev(event_id="b", kind="buy", code="A", asset_type="etf", shares=100, price=1, fee=0),
            ev(event_id="a", kind="deposit", amount=1000),
        ]
        series = replay(events, 0)
        assert series[-1][1].cash == pytest.approx(900)

    def test_book_on_carries_forward(self) -> None:
        series = replay([ev(kind="deposit", amount=1000)], 0)
        assert book_on(series, D2).cash == pytest.approx(1000)


# ---------------------------------------------------------------------------
# 估值
# ---------------------------------------------------------------------------


class TestValuation:
    def test_missing_price_marks_incomplete(self) -> None:
        book = Book(cash=100, positions={("A", "etf"): Position(10, 50)})
        result = value_day(book, {("A", "etf"): None}, D1)
        assert result.status == "incomplete"
        assert result.total_equity is None
        assert result.missing == [("A", "etf")]

    def test_empty_portfolio_is_complete(self) -> None:
        result = value_day(Book(cash=1000), {}, D1)
        assert result.status == "complete"
        assert result.total_equity == pytest.approx(1000)
        assert result.market_value == pytest.approx(0)

    def test_valued_portfolio_sums_cash_and_market_value(self) -> None:
        book = Book(cash=100, positions={("A", "etf"): Position(10, 50)})
        result = value_day(book, {("A", "etf"): 6.0}, D1)
        assert result.market_value == pytest.approx(60)
        assert result.total_equity == pytest.approx(160)
        assert result.positions[0]["cost_price"] == pytest.approx(5.0)


# ---------------------------------------------------------------------------
# 对账
# ---------------------------------------------------------------------------


class TestReconcile:
    def _book(self) -> Book:
        return Book(cash=1000.0, positions={("510300", "etf"): Position(100, 400)})

    def test_pass_when_cash_and_shares_match(self) -> None:
        result = reconcile(self._book(), broker_cash=1000.0, broker_positions={("510300", "etf"): 100})
        assert result.passed
        assert result.cash_diff == pytest.approx(0)

    def test_fail_on_cash_diff_above_one_cent(self) -> None:
        result = reconcile(self._book(), broker_cash=1000.02, broker_positions={("510300", "etf"): 100})
        assert not result.passed
        assert result.cash_diff == pytest.approx(-0.02)

    def test_one_cent_is_tolerated(self) -> None:
        result = reconcile(self._book(), broker_cash=1000.009, broker_positions={("510300", "etf"): 100})
        assert result.passed, "差 0.009 元应放行（< 0.01）"

    def test_same_total_but_different_split_fails(self) -> None:
        """两只各差 100 股、总股数相等，仍必须判不通过。"""
        book = Book(cash=0, positions={
            ("A", "etf"): Position(200, 100),
            ("B", "etf"): Position(0.0001, 0),
        })
        result = reconcile(
            book, broker_cash=0, broker_positions={("A", "etf"): 100, ("C", "etf"): 100}
        )
        assert not result.passed
        assert result.shares_diff >= 2


# ---------------------------------------------------------------------------
# 绩效
# ---------------------------------------------------------------------------


def _snap(day: date, equity: float, mv: float | None = None, status: str = "complete") -> dict:
    return {
        "trade_date": day,
        "cash": equity - (mv or 0),
        "market_value": mv if mv is not None else 0.0,
        "total_equity": equity if status == "complete" else None,
        "status": status,
    }


class TestPerformance:
    def test_deposit_does_not_inflate_twr(self) -> None:
        """净值不变、中途入金，TWR 必须是 0（入金不是收益）。"""
        events = [ev(kind="deposit", amount=1000, event_date=D2)]
        snaps = [_snap(D1, 1000), _snap(D2, 2000), _snap(D3, 2000)]
        series, _ = daily_returns(snaps, external_flows(events))
        assert twr(series) == pytest.approx(0.0, abs=1e-9)
        assert series[1][1] == pytest.approx(0.0)

    def test_dividend_is_not_external_flow(self) -> None:
        events = [ev(kind="dividend", amount=10, event_date=D2)]
        assert external_flows(events) == {}

    def test_incomplete_days_are_skipped_and_reported(self) -> None:
        snaps = [_snap(D1, 1000), _snap(D2, 0, status="incomplete"), _snap(D3, 1100)]
        series, skipped = daily_returns(snaps, {})
        assert skipped == [D2]
        assert twr(series) == pytest.approx(0.1)

    def test_xirr_matches_twr_when_no_external_flow(self) -> None:
        """无外部现金流时 XIRR 与 TWR 年化应接近（窗口需 >= 30 天）。"""
        start = date(2026, 1, 5)
        end = date(2027, 1, 5)
        snaps = [_snap(start, 1000), _snap(end, 1100)]
        prices = {(start, "510300", "etf"): 4.0, (end, "510300", "etf"): 4.1}
        perf = performance(snapshots=snaps, events=[], prices=prices)
        assert perf.twr == pytest.approx(0.1)
        assert perf.xirr is not None
        assert perf.xirr == pytest.approx(0.1, abs=0.01)

    def test_xirr_withheld_for_short_window(self) -> None:
        """窗口不足 30 天不给年化——几天赚 10% 年化出来是 3000 万%，属于误导。"""
        snaps = [_snap(D1, 1000), _snap(D3, 1100)]
        prices = {(D1, "510300", "etf"): 4.0, (D3, "510300", "etf"): 4.4}
        perf = performance(snapshots=snaps, events=[], prices=prices)
        assert perf.xirr is None
        assert perf.twr == pytest.approx(0.1), "累计收益仍然要给"

    def test_benchmark_cumulative_uses_price_return(self) -> None:
        prices = {(D1, "510300", "etf"): 4.0, (D2, "510300", "etf"): 4.2, (D3, "510300", "etf"): 4.4}
        assert benchmark_cumulative(prices, "510300", D1, D3) == pytest.approx(0.1)


class TestAttribution:
    def test_buckets_are_additive(self) -> None:
        """四桶之和必须约等于实际收益（残差 < 0.1pp）。

        数据要自洽：现金不产生收益，所以市值涨、权益跟着涨，现金保持 5000。
        早期版本让现金凭空从 5000 涨到 5100，残差 1.5pp，测出来的「不通过」
        其实是数据错，不是代码错。
        """
        snaps = [
            _snap(D1, 10000, mv=5000),
            _snap(D2, 10050, mv=5050),
            _snap(D3, 10100, mv=5100),
        ]
        prices = {
            (D1, "510300", "etf"): 4.0,
            (D2, "510300", "etf"): 4.04,
            (D3, "510300", "etf"): 4.08,
        }
        result = attribute(snapshots=snaps, events=[], prices=prices)
        assert result.total == pytest.approx(0.01)
        assert abs(result.residual) < 0.001, f"残差过大：{result.residual}"

    def test_cash_drag_excluded_from_buckets(self) -> None:
        """99% 空仓时现金拖累应单独给出，不能把行为桶打成 −19%。"""
        snaps = [
            _snap(D1, 10000, mv=100),
            _snap(D2, 10001, mv=110),
            _snap(D3, 10002, mv=121),
        ]
        prices = {(D1, "510300", "etf"): 4.0, (D2, "510300", "etf"): 4.4, (D3, "510300", "etf"): 4.84}
        result = attribute(snapshots=snaps, events=[], prices=prices)
        assert abs(result.behavior) < 0.005, "行为桶只放当日残差，不该含现金拖累"
        assert result.cash_drag < -0.05, "现金拖累应单独为负"

    def test_empty_snapshots_returns_zeroed_result(self) -> None:
        result = attribute(snapshots=[], events=[], prices={})
        assert result.days == 0
        assert math.isclose(result.total, 0.0)
