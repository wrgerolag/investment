"""回归测试：模拟仓**每日操作台账**与**标的详情**的数据层。

用户的原话是：「模拟仓每天的操作我要能看到，模拟仓内的基金或股票详情我也要能看到」。

为什么这需要专门测试
--------------------
`sim_trade` 只记**成交**。用户真正要回答的是"今天这个仓干了什么、
为什么没买/没卖"。只看成交表会漏掉最关键的一半——**被拒绝的订单**。
实测 7 年里 668 笔成交之外还有大量跳过（"不足 1 手"、"T+1 不可卖"、
"现金不足"…）。不把原因显式呈现，用户会以为"策略今天没动作"，
而实际上是**策略想买但买不起**——两者含义完全不同。

另一个必须锁住的坑：`price_series` 会被直接喂给模板的 `tojson`，
`datetime.date` 不是 JSON 可序列化类型，留成 date 会让页面 **500**，
而且堆栈发生在模板渲染阶段，很难定位。
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from app.sim.journal import (
    DayJournal,
    PositionDetail,
    SkippedRow,
    TradeRow,
    journal_stats,
    parse_skipped_rows,
)


def _trade(side: str, amount: float, fee: float = 0.0, pnl: float | None = None) -> TradeRow:
    return TradeRow(
        trade_date=date(2026, 8, 24),
        code="009267",
        name="广发双债添利债券E",
        side=side,
        price=1.2146,
        shares=amount / 1.2146,
        amount=amount,
        total_fee=fee,
        commission=fee,
        stamp_tax=0.0,
        transfer_fee=0.0,
        pnl=pnl,
    )


class TestTradeRow:
    def test_buy_cash_is_negative(self) -> None:
        """买入是付钱，现金变动必须为负，且**包含费用**。"""
        t = _trade("buy", 1000.0, fee=5.0)
        assert t.net_cash == pytest.approx(-1005.0)

    def test_sell_cash_is_positive(self) -> None:
        """卖出是收钱，要**扣掉费用**。"""
        t = _trade("sell", 1000.0, fee=0.5)
        assert t.net_cash == pytest.approx(999.5)

    def test_cost_ratio_is_per_ten_thousand(self) -> None:
        """费用占比按万分之几展示（`cost_ratio * 10000`）。"""
        t = _trade("buy", 10000.0, fee=1.0)
        assert t.cost_ratio * 10000 == pytest.approx(1.0)


class TestSkippedSummary:
    def test_groups_by_reason(self) -> None:
        """跳过原因要**归类计数**，不能把几百行原样铺开。"""
        day = DayJournal(trade_date=date(2026, 8, 24), account_id="A")
        day.skipped = [
            SkippedRow(code="510300", side="buy", reason="不足 1 手（100 份）"),
            SkippedRow(code="510500", side="buy", reason="不足 1 手（100 份）"),
            SkippedRow(code="009267", side="sell", reason="可卖份数为 0"),
        ]
        summary = day.skipped_summary()
        assert summary[0] == ("不足 1 手（100 份）", 2)
        assert ("可卖份数为 0", 1) in summary

    def test_sorted_by_count_desc(self) -> None:
        day = DayJournal(trade_date=date(2026, 8, 24), account_id="A")
        day.skipped = [
            SkippedRow(code="a", side="buy", reason="少"),
            SkippedRow(code="b", side="buy", reason="多"),
            SkippedRow(code="c", side="buy", reason="多"),
        ]
        assert day.skipped_summary()[0] == ("多", 2)

    def test_empty_reason_gets_placeholder(self) -> None:
        day = DayJournal(trade_date=date(2026, 8, 24), account_id="A")
        day.skipped = [SkippedRow(code="a", side="buy", reason="")]
        assert day.skipped_summary()[0][0] == "未说明"


class TestSkippedJsonShapes:
    """L-12：台账与审计必须接受同一组 `skipped_json` 形状。

    回归背景：journal 只假设"字典列表"，遇到 `["600011", ...]`
    会在 `entry.get(...)` 上抛 AttributeError（未捕获）——整页 500；
    而 `decision_audit.parse_skipped` 两种形状都支持。
    """

    def test_dict_rows(self) -> None:
        rows = parse_skipped_rows(
            json.dumps(
                [{"code": "510300", "side": "buy", "reason": "不足 1 手", "shares": 100}]
            )
        )
        assert len(rows) == 1
        assert rows[0].code == "510300"
        assert rows[0].side == "buy"
        assert rows[0].reason == "不足 1 手"
        assert rows[0].shares == pytest.approx(100.0)

    def test_bare_string_rows(self) -> None:
        rows = parse_skipped_rows(json.dumps(["600011", "510500"]))
        assert [r.code for r in rows] == ["600011", "510500"]
        assert all(r.reason == "未说明" for r in rows)

    def test_wrapped_payload(self) -> None:
        rows = parse_skipped_rows(
            json.dumps({"skipped": [{"code": "600011", "reason": "T+1"}]})
        )
        assert len(rows) == 1
        assert rows[0].reason == "T+1"

    def test_bad_json_is_empty_not_crash(self) -> None:
        assert parse_skipped_rows("{not json") == []
        assert parse_skipped_rows(None) == []
        assert parse_skipped_rows({"unknown": 1}) == []

    def test_unknown_entries_are_skipped(self) -> None:
        rows = parse_skipped_rows(json.dumps([1, None, {"code": "600011"}]))
        assert [r.code for r in rows] == ["600011"]


class TestJournalStats:
    def test_counts_traded_days_and_fees(self) -> None:
        d1 = DayJournal(trade_date=date(2026, 8, 24), account_id="A")
        d1.trades = [_trade("buy", 1000.0, fee=5.0)]
        d2 = DayJournal(trade_date=date(2026, 8, 25), account_id="A")
        d3 = DayJournal(trade_date=date(2026, 8, 26), account_id="A")
        d3.trades = [_trade("sell", 2000.0, fee=0.2, pnl=100.0)]
        d3.skipped = [SkippedRow(code="x", side="buy", reason="不足 1 手（100 份）")]

        stats = journal_stats([d1, d2, d3])
        assert stats["天数"] == 3
        assert stats["有操作天数"] == 2
        assert stats["成交笔数"] == 2
        assert stats["买入笔数"] == 1
        assert stats["卖出笔数"] == 1
        assert stats["费用合计"] == pytest.approx(5.2)
        assert stats["跳过笔数"] == 1

    def test_empty_input(self) -> None:
        stats = journal_stats([])
        assert stats["天数"] == 0
        assert stats["跳过原因"] == []


class TestPositionDetail:
    def _detail(self) -> PositionDetail:
        d = PositionDetail(
            account_id="A-trend-guard",
            code="009267",
            name="广发双债添利债券E",
            shares=5079.59,
            cost_price=1.2162,
            last_price=1.2238,
        )
        d.trades = [
            _trade("buy", 4009.52, fee=6.01),
            _trade("sell", 4018.42, fee=0.0, pnl=-120.79),
        ]
        return d

    def test_market_value_and_unrealized(self) -> None:
        d = self._detail()
        assert d.cost_amount == pytest.approx(5079.59 * 1.2162, rel=1e-6)
        assert d.market_value == pytest.approx(5079.59 * 1.2238, rel=1e-6)
        assert d.unrealized == pytest.approx(d.market_value - d.cost_amount, rel=1e-6)

    def test_bought_sold_fee_totals(self) -> None:
        d = self._detail()
        assert d.bought_amount == pytest.approx(4009.52)
        assert d.sold_amount == pytest.approx(4018.42)
        assert d.total_fee == pytest.approx(6.01)

    def test_realized_only_counts_sells(self) -> None:
        """已实现盈亏只来自卖出——买入的 pnl 是 None，不能算进去。"""
        d = self._detail()
        assert d.realized == pytest.approx(-120.79)

    def test_total_pnl_is_realized_plus_unrealized(self) -> None:
        d = self._detail()
        assert d.total_pnl == pytest.approx(d.realized + d.unrealized)

    def test_missing_price_falls_back_to_cost(self) -> None:
        """取不到最新价时用成本价估值（总市值不为 0），页面不该显示空白。"""
        d = PositionDetail(
            account_id="A", code="x", shares=100.0, cost_price=2.0, last_price=None
        )
        assert d.market_value == pytest.approx(200.0)
        assert d.unrealized == pytest.approx(0.0)

    def test_price_series_must_be_json_serializable(self) -> None:
        """**锁住那个让页面 500 的坑**：price_series 的日期必须是字符串。

        模板里写的是 `{{ detail.price_series | tojson }}`，
        而 `datetime.date` 不是 JSON 可序列化类型。
        """
        d = PositionDetail(account_id="A", code="x")
        d.price_series = [("2026-08-24", 1.2146), ("2026-08-25", 1.2201)]
        payload = json.dumps(d.price_series, ensure_ascii=False)
        assert "2026-08-24" in payload

    def test_date_objects_would_break_tojson(self) -> None:
        """反证：如果存成 date 就会炸——这条测试说明为什么必须转字符串。"""
        with pytest.raises(TypeError):
            json.dumps([(date(2026, 8, 24), 1.2146)])

    def test_no_trades_is_ok(self) -> None:
        """从未交易过的标的也要能构造（页面据此显示"无记录"而不是崩）。"""
        d = PositionDetail(account_id="A", code="x")
        assert d.trades == []
        assert d.bought_amount == 0.0
        assert d.total_pnl == 0.0

    def test_zero_cost_does_not_divide_by_zero(self) -> None:
        d = PositionDetail(account_id="A", code="x", shares=0.0, cost_price=0.0)
        assert d.unrealized_pct == 0.0


class TestDateHelperContract:
    def test_trade_dates_are_date_objects(self) -> None:
        """台账里的日期保持 `date` 类型（模板里只做展示，不喂 tojson）。"""
        t = _trade("buy", 100.0)
        assert isinstance(t.trade_date, date)
        assert t.trade_date + timedelta(days=1) == date(2026, 8, 25)


class TestWebJournalSerialization:
    """锁住 Web 出口：嵌套的 TradeRow / SkippedRow 必须是 dict，不能是 repr 字符串。

    回归背景：`_as_dict` 只转最外层，嵌套 dataclass 留给 `_clean` 兜底 `str()`，
    于是 `/api/sim/journal` 的 skipped 变成 `"SkippedRow(code='…')"` 整行字符串，
    前端 ObjectTable 按对象取键就渲染出 0…9 列 + 逐字母的乱码表。
    """

    def _request(self):
        from types import SimpleNamespace

        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=object())))

    def _stub_runner(self, monkeypatch) -> None:
        class _StubRunner:
            def __init__(self, settings):
                pass

            def status(self):
                return {"accounts": [{"id": "A"}]}

        monkeypatch.setattr("app.sim.runner.SimRunner", _StubRunner)

    def test_journal_nested_rows_are_dicts(self, monkeypatch) -> None:
        from app.web import api_evidence

        day = DayJournal(trade_date=date(2026, 8, 24), account_id="A")
        day.trades = [_trade("buy", 1000.0, fee=5.0)]
        day.skipped = [SkippedRow(code="009267", side="buy", reason="当日无行情（停牌/未上市）")]
        monkeypatch.setattr("app.sim.journal.load_journal", lambda *a, **k: [day])
        self._stub_runner(monkeypatch)

        resp = api_evidence.sim_journal(self._request(), account="A", days=30)
        d0 = json.loads(resp.body)["data"]["days"][0]
        assert isinstance(d0["skipped"][0], dict)
        assert d0["skipped"][0]["reason"] == "当日无行情（停牌/未上市）"
        assert isinstance(d0["trades"][0], dict)
        assert d0["trades"][0]["code"] == "009267"

    def test_position_nested_trades_are_dicts(self, monkeypatch) -> None:
        from app.web import api_evidence

        detail = PositionDetail(account_id="A", code="009267", shares=100.0, cost_price=1.2)
        detail.trades = [_trade("buy", 1000.0, fee=5.0)]
        monkeypatch.setattr("app.sim.journal.load_position_detail", lambda *a, **k: detail)
        self._stub_runner(monkeypatch)

        resp = api_evidence.sim_position(self._request(), account="A", code="009267")
        trades = json.loads(resp.body)["data"]["detail"]["trades"]
        assert isinstance(trades[0], dict)
        assert trades[0]["side"] == "buy"
