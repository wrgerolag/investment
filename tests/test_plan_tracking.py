"""回归测试：推荐兑现追踪。

这一块决定"推荐到底能不能执行"，判错会直接误导用户：

* 把**没成交**记成亏损 → 用户以为策略一直亏钱，实际是根本没进场
* 把**跳空穿越**记成按止损价成交 → **低估亏损**（实测差 0.27 个百分点）
* 未成交混进胜率分母 → 稀释真实胜率

所以每条判定规则都单独测。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.analysis import plan_tracking as pt
from app.sim.broker import TradingCostSettings

PLAN_DAY = date(2026, 9, 1)
AS_OF = date(2026, 10, 15)


def _frame(rows: list[dict]) -> pd.DataFrame:
    """构造行情：rows 是 {day, open, high, low, close}。"""
    frame = pd.DataFrame(rows)
    frame["trade_date"] = pd.to_datetime(frame["day"])
    return frame.drop(columns=["day"])


class _StubSettings:
    """追踪只把 settings 透传给取数函数，测试里用桩替换掉取数。"""


@pytest.fixture()
def patch_bars(monkeypatch: pytest.MonkeyPatch):
    """替换 `_load_bars`，让测试完全离线、可控。"""

    def _apply(frame: pd.DataFrame | None):
        monkeypatch.setattr(pt, "_load_bars", lambda *a, **k: frame)

    return _apply


def _track(**over) -> pt.PlanOutcome:
    kwargs = {
        "settings": _StubSettings(),
        "plan_date": PLAN_DAY,
        "code": "600011",
        "name": "华能国际",
        "kind": "stock",
        "action": "buy",
        "entry_trigger": 7.30,
        "stop_price": 6.80,
        "take_profit_price": 7.80,
        "as_of": AS_OF,
    }
    kwargs.update(over)
    return pt.track_one(**kwargs)  # type: ignore[arg-type]


class TestFillDetection:
    """成交判定：回调买入 = 最低价跌到触发价。"""

    def test_never_reaches_trigger_is_not_filled(self, patch_bars) -> None:
        """**没成交不是亏损** —— 这是最容易记错的一种。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.5, "high": 7.6, "low": 7.4, "close": 7.5},
            {"day": "2026-09-03", "open": 7.5, "high": 7.7, "low": 7.35, "close": 7.6},
        ]))
        out = _track()
        assert out.filled is False
        assert out.outcome == "not_filled"
        assert out.return_pct is None, "未成交不该有收益率"
        assert "没成交就没有仓位" in out.note
        # 报告里要能看到观察期最低价，便于用户判断"差多少没买到"
        assert "7.35" in out.note

    def test_low_touching_trigger_fills(self, patch_bars) -> None:
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.4, "high": 7.5, "low": 7.29, "close": 7.45},
        ]))
        out = _track(stop_price=6.0, take_profit_price=99.0)
        assert out.filled is True
        assert out.fill_price == pytest.approx(7.30), "限价单成交在触发价"
        assert out.fill_date == date(2026, 9, 2)

    def test_fund_fills_at_nav_not_trigger(self, patch_bars) -> None:
        """场外基金只有净值一个价 -> 成交价就是当日净值。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 1.20, "high": 1.20, "low": 1.20, "close": 1.2152},
        ]))
        out = _track(kind="fund", entry_trigger=1.23, stop_price=1.0, take_profit_price=9.0)
        assert out.filled is True
        assert out.fill_price == pytest.approx(1.2152)


class TestOutcomes:
    """结局判定：止损 / 止盈 / 到期结算。"""

    def test_stop_hit(self, patch_bars) -> None:
        """开在止损价之上、盘中跌破 -> 按止损价成交。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.35, "high": 7.40, "low": 6.75, "close": 6.90},
        ]))
        out = _track()
        assert out.outcome == "stopped"
        assert out.resolve_price == pytest.approx(6.80)
        assert out.return_pct == pytest.approx(6.80 / 7.30 - 1)

    def test_fill_but_low_never_reaches_stop(self, patch_bars) -> None:
        """成交了但**没跌到**止损价 -> 不该判止损。

        早先的测试用了 low=7.0（成交价 7.30、止损 6.80），
        它触及成交却根本没碰到止损——写成 stopped 是**测试自己的错**。
        """
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.35, "high": 7.40, "low": 7.00, "close": 7.35},
            {"day": "2026-10-15", "open": 7.5, "high": 7.6, "low": 7.40, "close": 7.55},
        ]))
        out = _track()
        assert out.outcome == "expired", "没碰止损也没到止盈，应按最新价结算"
        assert out.return_pct == pytest.approx(7.55 / 7.30 - 1)

    def test_take_profit_hit(self, patch_bars) -> None:
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.3, "high": 7.9, "low": 7.25, "close": 7.85},
        ]))
        out = _track()
        assert out.outcome == "taken_profit"
        assert out.resolve_price == pytest.approx(7.80)
        assert out.return_pct == pytest.approx(7.80 / 7.30 - 1)

    def test_take_profit_gap_up_fills_at_open(self, patch_bars) -> None:
        """L-1：跳空高开穿越止盈 -> 按开盘价成交（比止盈价更好）。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.5, "high": 7.6, "low": 7.2, "close": 7.4},
            {"day": "2026-09-03", "open": 8.0, "high": 8.1, "low": 7.9, "close": 8.0},
        ]))
        out = _track()
        assert out.outcome == "taken_profit"
        assert out.resolve_price == pytest.approx(8.0), "应按开盘价而不是止盈价 7.80"
        assert out.return_pct == pytest.approx(8.0 / 7.30 - 1)
        assert "跳空高开止盈" in out.note

    def test_both_touched_counts_as_stop(self, patch_bars) -> None:
        """**保守优先**：日线无法判断当天先后时记为止损。

        高估胜率比低估更危险——宁可让用户以为打输了。
        """
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.3, "high": 7.9, "low": 6.5, "close": 7.0},
        ]))
        out = _track()
        assert out.outcome == "stopped"

    def test_expires_at_last_price(self, patch_bars) -> None:
        """既没打止损也没到止盈 -> 按最新价结算（观察期结束）。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.4, "high": 7.5, "low": 7.29, "close": 7.40},
            {"day": "2026-09-30", "open": 7.5, "high": 7.6, "low": 7.40, "close": 7.55},
        ]))
        out = _track()
        assert out.outcome == "expired"
        assert out.resolve_price == pytest.approx(7.55)
        assert out.holding_days == 28


class TestGapThroughStop:
    """**跳空穿越止损**：按止损价记会低估亏损。"""

    def test_gap_down_uses_open_price(self, patch_bars) -> None:
        """开盘就低于止损价 -> 实盘不可能成交在止损价上。

        实测案例：600011 在 2026-09-02 开于 6.78、止损 6.80，
        按止损价记 -6.85%，按开盘价记 -7.12%，差 0.27 个百分点。
        """
        patch_bars(_frame([
            # 第 1 天：盘中回调到 7.30 成交（正常触发）
            {"day": "2026-09-02", "open": 7.45, "high": 7.50, "low": 7.28, "close": 7.35},
            # 第 2 天：跳空低开 6.78，直接穿过止损 6.80
            {"day": "2026-09-03", "open": 6.78, "high": 6.90, "low": 6.70, "close": 6.85},
        ]))
        out = _track()
        assert out.outcome == "stopped"
        assert out.fill_price == pytest.approx(7.30)
        assert out.resolve_price == pytest.approx(6.78), "应按开盘价成交"
        assert out.return_pct < (6.80 / 7.30 - 1), "跳空后的亏损必须比按止损价记**更大**"
        assert "跳空穿越" in out.note

    def test_normal_stop_still_uses_stop_price(self, patch_bars) -> None:
        """不是跳空（开盘在止损价之上）时，仍按止损价成交。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.30, "high": 7.4, "low": 6.70, "close": 7.0},
        ]))
        out = _track()
        assert out.resolve_price == pytest.approx(6.80)

    def test_fund_has_no_gap_logic(self, patch_bars) -> None:
        """场外基金没有开盘价概念，仍按止损净值记。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 1.10, "high": 1.10, "low": 1.10, "close": 1.10},
        ]))
        out = _track(kind="fund", entry_trigger=1.20, stop_price=1.15, take_profit_price=9.0)
        assert out.resolve_price == pytest.approx(1.15)


class TestEarlyExits:
    """参数/数据不完整时要早退，不能编结果。"""

    def test_missing_trigger_is_pending(self, patch_bars) -> None:
        patch_bars(_frame([{"day": "2026-09-02", "open": 7.3, "high": 7.4, "low": 7.2, "close": 7.3}]))
        out = _track(entry_trigger=None)
        assert out.outcome == "pending"
        assert out.filled is False
        assert "未给出有效" in out.note

    def test_no_bars_after_plan_is_pending(self, patch_bars) -> None:
        patch_bars(None)
        out = _track()
        assert out.outcome == "pending"
        assert "没有行情" in out.note

    def test_empty_frame_is_pending(self, patch_bars) -> None:
        patch_bars(pd.DataFrame())
        out = _track()
        assert out.outcome == "pending"


class TestAggregate:
    """汇总口径：未成交**不能**混进胜率分母。"""

    @staticmethod
    def _o(outcome: str, ret: float | None, filled: bool) -> pt.PlanOutcome:
        return pt.PlanOutcome(
            plan_date=PLAN_DAY, kind="stock", code="x", name="x", action="buy",
            filled=filled, outcome=outcome, return_pct=ret,  # type: ignore[arg-type]
        )

    def test_win_rate_excludes_unfilled(self) -> None:
        report = pt.PlanOutcomeReport(as_of=AS_OF)
        report.outcomes = [
            self._o("taken_profit", 0.07, True),
            self._o("stopped", -0.07, True),
            self._o("taken_profit", 0.05, True),
            # 三条没成交：既没赚也没亏，混进分母会把 2/3 稀释成 2/6
            self._o("not_filled", None, False),
            self._o("not_filled", None, False),
            self._o("not_filled", None, False),
        ]
        assert report.win_rate == pytest.approx(2 / 3)
        assert report.fill_rate == pytest.approx(0.5)

    def test_avg_return_excludes_unfilled(self) -> None:
        report = pt.PlanOutcomeReport(as_of=AS_OF)
        report.outcomes = [
            self._o("taken_profit", 0.10, True),
            self._o("stopped", -0.04, True),
            self._o("not_filled", None, False),
        ]
        assert report.avg_return == pytest.approx(0.03)

    def test_empty_report_is_safe(self) -> None:
        report = pt.PlanOutcomeReport(as_of=AS_OF)
        assert report.win_rate is None
        assert report.avg_return is None
        assert report.fill_rate == 0.0

    def test_render_mentions_not_filled_is_not_loss(self) -> None:
        report = pt.PlanOutcomeReport(as_of=AS_OF)
        report.outcomes = [self._o("not_filled", None, False)]
        text = "\n".join(report.render_lines())
        assert "未成交不是失败" in text


class TestNumHelper:
    """`nan` 陷阱：SQL NULL 经 pandas 变成 float('nan')。

    `nan is not None` 为真且 `bool(nan)` 也为真——本项目因此踩过多次坑，
    必须显式过滤。
    """

    def test_nan_becomes_none(self) -> None:
        assert pt._num(float("nan")) is None

    def test_none_stays_none(self) -> None:
        assert pt._num(None) is None

    def test_valid_number_passes(self) -> None:
        assert pt._num(7.3) == pytest.approx(7.3)
        assert pt._num("7.3") == pytest.approx(7.3)

    def test_garbage_returns_none(self) -> None:
        assert pt._num("abc") is None


class TestPlanTTLVoiding:
    """M-6：超过 expires_on 的计划必须作废，不能继续回放"是否成交"。

    回归背景：track_plans 回溯 90 天不管 expires_on，而股票推荐 TTL 只有
    3 天——过期计划仍可能被记"成交"，成交率/胜率混入本应作废的样本。
    """

    def test_expired_plan_is_voided_not_replayed(self, monkeypatch) -> None:
        """过期计划：outcome=expired_plan，不回放行情，不进成交率分母。"""
        import json as _json

        from app.analysis.plan_tracking import track_plans

        rows = [
            {
                "plan_date": date(2026, 9, 1),
                "kind": "stock",
                "code": "600011",
                "name": "华能国际",
                "action": "buy",
                "last_price": 7.5,
                "entry_trigger": 7.30,
                "stop_price": 6.80,
                "take_profit_json": _json.dumps([{"label": "x", "price": 7.80}]),
                "status": "pending",
                "expires_on": date(2026, 9, 4),  # TTL 3 天，早已过期
            }
        ]
        frame = pd.DataFrame(rows)
        monkeypatch.setattr(pt, "read_df", lambda *a, **k: frame)
        monkeypatch.setattr(pt, "get_engine", lambda *a, **k: None)
        # 如果还被回放，会用到行情——桩返回 None 时应保持 pending，
        # 而我们期望的是"根本不回放、直接作废"
        monkeypatch.setattr(pt, "_load_bars", lambda *a, **k: None)

        report = track_plans(_StubSettings(), as_of=date(2026, 10, 20), write=False)
        assert len(report.outcomes) == 1
        out = report.outcomes[0]
        assert out.outcome == "expired_plan", "过期计划应作废"
        assert out.filled is False
        assert "作废" in out.note
        # 作废计划不进分母
        assert report.total == 0, "作废计划不应计入成交率分母"
        assert report.fill_rate == 0.0

    def test_within_ttl_still_tracked(self, monkeypatch) -> None:
        """TTL 内的计划照常回放（不被误伤）。"""
        import json as _json

        from app.analysis.plan_tracking import track_plans

        rows = [
            {
                "plan_date": date(2026, 10, 18),
                "kind": "stock",
                "code": "600011",
                "name": "华能国际",
                "action": "buy",
                "last_price": 7.5,
                "entry_trigger": 7.30,
                "stop_price": 6.80,
                "take_profit_json": _json.dumps([{"label": "x", "price": 7.80}]),
                "status": "pending",
                "expires_on": date(2026, 10, 21),  # 仍有效
            }
        ]
        frame = pd.DataFrame(rows)
        monkeypatch.setattr(pt, "read_df", lambda *a, **k: frame)
        monkeypatch.setattr(pt, "get_engine", lambda *a, **k: None)
        # 行情：触发价从未达到 -> not_filled（走的是正常回放路径）
        monkeypatch.setattr(
            pt, "_load_bars",
            lambda *a, **k: _frame([
                {"day": "2026-10-19", "open": 7.5, "high": 7.6, "low": 7.4, "close": 7.5},
            ]),
        )

        report = track_plans(_StubSettings(), as_of=date(2026, 10, 20), write=False)
        assert report.outcomes[0].outcome == "not_filled"
        assert report.total == 1, "TTL 内计划应正常计入"

    def test_already_filled_plan_keeps_outcome(self, monkeypatch) -> None:
        """已成交的计划即使过了 TTL 也不作废——那是真实发生的事。"""
        import json as _json

        from app.analysis.plan_tracking import track_plans

        rows = [
            {
                "plan_date": date(2026, 9, 1),
                "kind": "stock",
                "code": "600011",
                "name": "华能国际",
                "action": "buy",
                "last_price": 7.5,
                "entry_trigger": 7.30,
                "stop_price": 6.80,
                "take_profit_json": _json.dumps([{"label": "x", "price": 7.80}]),
                "status": "done",  # 用户已标记执行
                "expires_on": date(2026, 9, 4),
            }
        ]
        frame = pd.DataFrame(rows)
        monkeypatch.setattr(pt, "read_df", lambda *a, **k: frame)
        monkeypatch.setattr(pt, "get_engine", lambda *a, **k: None)
        monkeypatch.setattr(pt, "_load_bars", lambda *a, **k: None)

        report = track_plans(_StubSettings(), as_of=date(2026, 10, 20), write=False)
        assert report.outcomes[0].outcome != "expired_plan", "已成交计划不得作废"
        assert report.total == 1

    def test_total_excludes_voided_from_fill_rate(self) -> None:
        """汇总口径：作废计划不进成交率分母。"""
        from app.analysis.plan_tracking import PlanOutcome, PlanOutcomeReport

        report = PlanOutcomeReport(as_of=date(2026, 10, 20))
        report.outcomes.append(
            PlanOutcome(
                plan_date=date(2026, 9, 1), kind="stock", code="600011",
                name="x", action="buy", outcome="expired_plan",
            )
        )
        report.outcomes.append(
            PlanOutcome(
                plan_date=date(2026, 10, 1), kind="stock", code="600012",
                name="y", action="buy", filled=True, return_pct=0.05,
            )
        )
        assert report.total == 1
        assert report.fill_rate == 1.0, "唯一有效样本成交 -> 成交率 100%"


class TestGapFillPrice:
    """M-7：跳空低开的买入按开盘价成交，不能一律记触发价。

    回归背景：`track_one` 成交价一律取 entry_trigger；跳空低开时实盘会
    在开盘成交（更便宜），把成本记贵了会低估该推荐的收益——
    与"止损跳空按开盘价"的诚实口径不对称。
    """

    def test_gap_down_fills_at_open(self, patch_bars) -> None:
        # 触发价 7.30，次日直接开在 7.10（跳空低开）
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.10, "high": 7.20, "low": 7.00, "close": 7.15},
            {"day": "2026-09-03", "open": 7.15, "high": 7.50, "low": 7.10, "close": 7.45},
        ]))
        out = _track()
        assert out.filled is True
        assert out.fill_price == pytest.approx(7.10), "跳空低开应按开盘价成交（更便宜）"
        assert "跳空" in out.note

    def test_normal_touch_fills_at_trigger(self, patch_bars) -> None:
        # 开盘 7.50，盘中最低 7.28 触及 7.30 -> 限价单按触发价成交
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 7.50, "high": 7.55, "low": 7.28, "close": 7.40},
        ]))
        out = _track()
        assert out.fill_price == pytest.approx(7.30)

    def test_fund_fills_at_nav_not_trigger(self, patch_bars) -> None:
        """场外基金按当日净值成交（未知价法），不存在"跳空价"。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 1.20, "high": 1.21, "low": 1.18, "close": 1.19},
        ]))
        out = _track(kind="fund", entry_trigger=1.25, code="009267")
        assert out.fill_price == pytest.approx(1.19)


class TestFeeAdjustedReturn:
    """L-2：兑现收益必须扣交易费用，毛口径会推翻结论。

    回归背景：追踪收益率原先只是 `resolve / fill - 1`。股票小账户的
    5 元最低佣金会吃掉可观比例（场外申赎费已随 ETF-only 删除，fund 现
    在只按通用佣金 + 印花税计费）。
    """

    def test_fund_round_trip_uses_generic_fees(self, patch_bars) -> None:
        """场外申赎费已删除（ETF-only）：fund 走通用佣金 + 印花税口径。"""
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 1.00, "high": 1.01, "low": 0.99, "close": 1.00},
            {"day": "2026-09-12", "open": 1.05, "high": 1.06, "low": 1.04, "close": 1.05},
        ]))
        out = _track(
            kind="fund",
            code="008163",
            asset_type="fund",
            entry_trigger=1.00,
            stop_price=None,
            take_profit_price=None,
            shares=10000.0,
            costs=TradingCostSettings(),
        )
        assert out.outcome == "expired"
        assert out.return_pct_gross == pytest.approx(0.05)
        # 旧断言按申购 0.15% + 赎回 0.5% 算；现在 compute_fees 无 fund 分支：
        # 买入佣金 10000*0.00008554=0.8554，卖出佣金 10500*0.00008554=0.89817
        # 另收 0.05% 印花税 10500*0.0005=5.25
        invested = 10000.0 * (1 + 0.00008554)
        proceeds = 10500.0 * (1 - 0.00008554 - 0.0005)
        expected = (proceeds - invested) / invested
        assert out.return_pct == pytest.approx(expected)
        assert out.return_pct < out.return_pct_gross
        assert "收益率已扣交易费用" in out.note

    def test_stock_min_commission_is_deducted(self, patch_bars) -> None:
        patch_bars(_frame([
            {"day": "2026-09-02", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0},
            {"day": "2026-09-12", "open": 11.0, "high": 11.1, "low": 10.9, "close": 11.0},
        ]))
        out = _track(
            kind="stock",
            code="600011",
            asset_type="stock",
            entry_trigger=10.0,
            stop_price=None,
            take_profit_price=None,
            shares=100.0,
            costs=TradingCostSettings(),
        )
        assert out.return_pct_gross == pytest.approx(0.10)
        # 双边最低佣金各 5 元；过户费双边（买 0.01 / 卖 0.011）；卖出印花税 0.55
        expected = (1100.0 - (5.0 + 0.55 + 0.011) - (1000.0 + 5.0 + 0.01)) / 1005.01
        assert out.return_pct == pytest.approx(expected)
        assert out.return_pct < 0.09


class TestTrackPlansFeeWiring:
    """L-2 的接线：track_plans 必须把计划份数/资产类型传给 track_one。"""

    def test_track_plans_applies_fees(self, monkeypatch) -> None:
        from app.config import TradingCostSettings as ConfigCosts

        class _CostStub:
            trading = ConfigCosts()

        rows = [
            {
                "plan_date": PLAN_DAY,
                "kind": "fund",
                "code": "008163",
                "name": "红利低波",
                "action": "buy",
                "asset_type": "fund",
                "last_price": 1.00,
                "entry_trigger": 1.00,
                "stop_price": None,
                "take_profit_json": "[]",
                "shares": 10000.0,
                "status": "pending",
                "expires_on": date(2026, 12, 31),
            }
        ]
        monkeypatch.setattr(pt, "read_df", lambda *a, **k: pd.DataFrame(rows))
        monkeypatch.setattr(pt, "get_engine", lambda *a, **k: None)
        monkeypatch.setattr(
            pt,
            "_load_bars",
            lambda *a, **k: _frame([
                {"day": "2026-09-02", "open": 1.00, "high": 1.01, "low": 0.99, "close": 1.00},
                {"day": "2026-09-12", "open": 1.05, "high": 1.06, "low": 1.04, "close": 1.05},
            ]),
        )

        report = pt.track_plans(_CostStub(), as_of=AS_OF, write=False)  # type: ignore[arg-type]
        out = report.outcomes[0]
        assert out.return_pct is not None and out.return_pct_gross is not None
        assert out.return_pct < out.return_pct_gross, (
            "track_plans 没把 shares/asset_type/costs 传下去，收益率仍是毛口径"
        )


# ---------------------------------------------------------------------------
# 真实成交配对：已平仓 != 已止盈
# ---------------------------------------------------------------------------


def _trade_row(**over) -> dict:
    row = {
        "trade_id": 1, "tcode": "600011", "trade_date": date(2026, 10, 1),
        "side": "buy", "price": 10.0, "shares": 100.0, "fee": 0.0, "plan_id": 7,
        "suggested_price": None, "slippage_pct": None, "exec_source": "manual",
        "plan_date": PLAN_DAY, "kind": "entry", "pcode": "600011",
        "name": "华能国际", "asset_type": "stock", "action": "buy",
        "entry_trigger": 10.0, "stop_price": 9.0, "last_price": 10.0,
        "entry_limit": 10.0, "entry_style": "limit", "reasons_json": None,
        "outcome_source": "actual",
    }
    row.update(over)
    return row


def _closed_pair(buy: float, sell: float, *, plan_id: int = 7, fee: float = 0.0) -> list[dict]:
    """一买一卖、份额相等 -> 真实成交已平仓。"""
    return [
        _trade_row(trade_id=plan_id * 10 + 1, plan_id=plan_id, price=buy, fee=fee),
        _trade_row(
            trade_id=plan_id * 10 + 2, plan_id=plan_id, side="sell", price=sell,
            fee=fee, trade_date=date(2026, 10, 10),
        ),
    ]


def _actual_report(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> pt.PlanOutcomeReport:
    monkeypatch.setattr(pt, "read_df", lambda *a, **k: pd.DataFrame(rows))
    return pt.actual_outcomes(_StubSettings(), as_of=AS_OF, engine=object())  # type: ignore[arg-type]


class TestActualClosedOutcome:
    """真实成交配对只能声称「已平仓」，不能声称「已止盈」。

    回归背景：原实现只要 `sell_shares >= buy_shares` 就无条件标 taken_profit，
    亏钱平仓也显示「已止盈」。了结机制（止损/止盈/手动）在真实成交里无法验证，
    因此新增 closed_actual，盈亏一律看收益率。
    """

    def test_profitable_close_is_closed_actual_not_taken_profit(self, monkeypatch) -> None:
        report = _actual_report(monkeypatch, _closed_pair(10.0, 12.0))
        out = report.outcomes[0]
        assert out.outcome == "closed_actual"
        assert out.return_pct == pytest.approx(0.20, abs=1e-9)
        assert out.is_floating is False
        assert "未判定了结机制" in (out.note or "")

    def test_losing_close_is_not_labelled_taken_profit(self, monkeypatch) -> None:
        report = _actual_report(monkeypatch, _closed_pair(10.0, 8.0))
        out = report.outcomes[0]
        assert out.outcome == "closed_actual"
        assert out.return_pct == pytest.approx(-0.20, abs=1e-9)
        assert out.outcome != "taken_profit", "亏钱平仓不得标已止盈"

    def test_partial_sell_stays_pending_and_floating(self, monkeypatch) -> None:
        rows = [
            _trade_row(trade_id=1, price=10.0, shares=100.0),
            _trade_row(trade_id=2, side="sell", price=12.0, shares=40.0, trade_date=date(2026, 10, 10)),
        ]
        out = _actual_report(monkeypatch, rows).outcomes[0]
        assert out.outcome == "pending"
        assert out.is_floating is True

    def test_win_rate_and_profit_factor_use_return_sign(self, monkeypatch) -> None:
        rows = _closed_pair(10.0, 12.0, plan_id=7) + _closed_pair(10.0, 8.0, plan_id=8)
        report = _actual_report(monkeypatch, rows)
        assert report.by_outcome() == {"closed_actual": 2}
        assert report.win_rate == pytest.approx(0.5)
        assert report.profit_factor == pytest.approx(1.0)
        assert report.avg_return == pytest.approx(0.0, abs=1e-9)

    def test_render_lines_says_closed_not_profit_taken(self, monkeypatch) -> None:
        report = _actual_report(monkeypatch, _closed_pair(10.0, 8.0))
        text = "\n".join(report.render_lines())
        assert "已平仓（真实成交，未判定了结机制）：1 条" in text
        assert "已止盈" not in text

    def test_fees_still_counted_in_pairing(self, monkeypatch) -> None:
        # 买 1000 元 + 费 5，卖 1200 元 - 费 5 -> 净收益 (1195/1005 - 1)
        report = _actual_report(monkeypatch, _closed_pair(10.0, 12.0, fee=5.0))
        out = report.outcomes[0]
        assert out.return_pct == pytest.approx(1195.0 / 1005.0 - 1.0, abs=1e-9)
        assert out.outcome == "closed_actual"
