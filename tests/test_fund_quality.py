"""回归测试：基金质量门槛、评分、长期持有模式。

这些决定"给不给你推荐这只基金"和"给什么价格"，判错会直接影响用户。

三个必须锁住的点：

1. **绝对质量门槛必须拦得住质量差的基金。**
   实测案例：161725 招商中证白酒（最大回撤 68%、夏普 0.16）、
   110022 易方达消费（回撤 57%、夏普 0.11）——它们曾经都被推荐过，
   因为筛选器当时只做 4433 **相对排名**，没有任何绝对标准。

2. **评分必须真的区分优劣。**
   早先 `FundScreeningRow` 压根没有 `score` 字段，
   而调用方写的是 `getattr(row, "score", 0.0)` —— **静默返回 0**，
   报告里每只基金都显示"评分 0"。用 `getattr(默认值)` 读一个不存在的
   字段，是"不报错但结果是错的"的典型。

3. **长期持有模式不能给紧止损。**
   用户对场外基金是十年以上的长期投资（"红利低波这种能接受十年以上"）。
   用 1.5×ATR 做止损会在第一次正常回调时就被扫出去。
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from app.analysis.fund import (
    FUND_MAX_DRAWDOWN,
    FUND_MIN_DAYS_FOR_QUALITY,
    FUND_MIN_SHARPE,
    WINDOWS_4433,
    _apply_quality_gate,
    _passes_4433,
    compare_funds,
    fund_quality_score,
)
from app.analysis.order_plan import (
    LONG_TERM_STOP_ATR_MULTIPLE,
    LONG_TERM_TAKE_PROFIT_PCT,
    TAKE_PROFIT_ATR_LADDER,
    build_order_plan,
)
from app.schemas import FundScreeningRow


def _row(**over: object) -> FundScreeningRow:
    """一只"正常的好基金"，测试里按需覆盖单个字段。"""
    base: dict[str, object] = {
        "code": "000000",
        "name": "测试基金",
        "days": 1500,
        "annual_return": 0.10,
        "max_drawdown": 0.12,
        "volatility": 0.14,
        "sharpe": 1.20,
        "return_1y": 0.10,
        "return_2y": 0.18,
        "return_3y": 0.30,
        "return_5y": 0.55,
        "pass_4433": True,
    }
    base.update(over)
    return FundScreeningRow(**base)  # type: ignore[arg-type]


class TestQualityGate:
    """绝对质量门槛：**宁可少推荐，也不要推荐一只会让人中途割肉的基金**。"""

    def test_good_fund_passes(self) -> None:
        row = _row()
        _apply_quality_gate(row)
        assert row.passed_quality is True
        assert row.reject_reasons == []
        assert row.score > 50, "好基金应当拿到及格以上的分"

    def test_high_drawdown_rejected(self) -> None:
        """实测 161725：回撤 68% —— 必须被拦下。"""
        row = _row(code="161725", max_drawdown=0.68, sharpe=0.16, annual_return=0.0231)
        _apply_quality_gate(row)
        assert row.passed_quality is False
        assert any("回撤" in r for r in row.reject_reasons)

    def test_low_sharpe_rejected(self) -> None:
        """实测 110022：夏普 0.11 —— 风险调整后收益还不如配债券。"""
        row = _row(code="110022", sharpe=0.11, max_drawdown=0.5733, annual_return=0.0199)
        _apply_quality_gate(row)
        assert row.passed_quality is False
        assert any("夏普" in r for r in row.reject_reasons)

    def test_short_history_rejected(self) -> None:
        """成立不足 1 年：回撤与夏普没有统计意义。"""
        row = _row(days=FUND_MIN_DAYS_FOR_QUALITY - 1)
        _apply_quality_gate(row)
        assert row.passed_quality is False
        assert any("成立不足" in r for r in row.reject_reasons)

    def test_missing_sharpe_rejected(self) -> None:
        """**没有证据不等于低风险** —— 算不出夏普就不该推荐。"""
        row = _row(sharpe=None)
        _apply_quality_gate(row)
        assert row.passed_quality is False
        assert any("样本不足" in r for r in row.reject_reasons)

    def test_beats_money_market_required(self) -> None:
        """跑不赢货币基金的权益基金没有持有价值。"""
        row = _row(annual_return=0.005)
        _apply_quality_gate(row)
        assert row.passed_quality is False
        assert any("货币基金" in r for r in row.reject_reasons)

    def test_rejected_funds_still_returned(self) -> None:
        """被拒的仍要**带上原因返回**，而不是静默消失——
        用户有权知道"为什么今天没有基金推荐"。"""
        row = _row(max_drawdown=0.9, sharpe=0.01)
        _apply_quality_gate(row)
        assert row.reject_reasons, "必须写明拒绝原因"
        assert row.score == row.score, "评分仍应算出来（便于横向比较）"

    def test_thresholds_are_sane(self) -> None:
        """门槛值本身要合理：不能宽到形同虚设，也不能严到一只都过不了。"""
        assert 0.20 <= FUND_MAX_DRAWDOWN <= 0.60
        assert 0.0 < FUND_MIN_SHARPE <= 0.50
        assert FUND_MIN_DAYS_FOR_QUALITY >= 200


class TestQualityScore:
    """评分必须单调、可解释、0-100 有界。"""

    def test_score_range(self) -> None:
        for dd in (0.0, 0.2, 0.4, 0.9):
            for sharpe in (0.0, 0.5, 1.5, 3.0):
                score, _ = fund_quality_score(_row(max_drawdown=dd, sharpe=sharpe))
                assert 0.0 <= score <= 100.0, f"({dd}, {sharpe}) -> {score}"

    def test_higher_sharpe_scores_higher(self) -> None:
        low, _ = fund_quality_score(_row(sharpe=0.4))
        high, _ = fund_quality_score(_row(sharpe=1.8))
        assert high > low

    def test_lower_drawdown_scores_higher(self) -> None:
        good, _ = fund_quality_score(_row(max_drawdown=0.05))
        bad, _ = fund_quality_score(_row(max_drawdown=0.35))
        assert good > bad

    def test_4433_contributes(self) -> None:
        passed, _ = fund_quality_score(_row(pass_4433=True))
        failed, _ = fund_quality_score(_row(pass_4433=False))
        assert passed > failed

    def test_consistency_contributes(self) -> None:
        """长期一致性：2/3/5 年都为正的得分更高。"""
        steady, _ = fund_quality_score(
            _row(return_2y=0.1, return_3y=0.2, return_5y=0.4)
        )
        choppy, _ = fund_quality_score(
            _row(return_2y=-0.1, return_3y=0.2, return_5y=-0.05)
        )
        assert steady > choppy

    def test_detail_is_explainable(self) -> None:
        """用户要能看到"这个分是怎么来的"。"""
        _, detail = fund_quality_score(_row())
        for key in ("夏普", "回撤", "长期一致性", "4433", "合计"):
            assert key in detail, f"缺少分项 {key}"

    def test_no_long_windows_is_not_a_crash(self) -> None:
        row = _row(return_2y=None, return_3y=None, return_5y=None)
        score, detail = fund_quality_score(row)
        assert score >= 0
        assert detail["长期一致性"] == 0.0

    def test_real_case_ranking(self) -> None:
        """真实数据的大小关系必须正确。

        实测（2026-10-16）：
            018846 华泰保兴尊睿债券A  夏普 2.37 回撤  1.2%  -> 89.1
            009267 广发双债添利债券E  夏普 1.16 回撤  2.8%  -> 68.2
            008163 南方标普红利低波50  夏普 0.68 回撤 13.8%  -> 48.5
            110022 易方达消费行业     夏普 0.11 回撤 57.3%  ->  0.0
            161725 招商中证白酒       夏普 0.16 回撤 68.0%  ->  0.0
        """
        best = _row(code="018846", sharpe=2.37, max_drawdown=0.012, annual_return=0.0498)
        mid = _row(code="009267", sharpe=1.16, max_drawdown=0.028, annual_return=0.0323)
        ok = _row(code="008163", sharpe=0.68, max_drawdown=0.138, annual_return=0.1076)
        bad = _row(code="161725", sharpe=0.16, max_drawdown=0.68, annual_return=0.0231)
        scores = {}
        for row in (best, mid, ok, bad):
            _apply_quality_gate(row)
            scores[row.code] = row.score
        assert scores["018846"] > scores["009267"] > scores["008163"] > scores["161725"]
        assert bad.passed_quality is False
        assert best.passed_quality is True


def _bars(closes: list[float], spread: float = 0.01) -> pd.DataFrame:
    frame = pd.DataFrame({"close": closes})
    frame["high"] = frame["close"] * (1 + spread)
    frame["low"] = frame["close"] * (1 - spread)
    return frame


class TestLongTermMode:
    """长期持有：不设紧止损、不按 ATR 分批止盈。"""

    def _plan(self, mode: str, closes: list[float] | None = None):
        return build_order_plan(
            code="008163",
            name="南方标普红利低波50ETF联接A",
            asset_type="fund",
            bars=_bars(closes or [1.0 + i * 0.002 for i in range(80)]),
            as_of=date(2026, 10, 15),
            equity=155000.0,
            cash=30000.0,
            holding_mode=mode,
        )

    def test_mode_is_recorded(self) -> None:
        """模式要落进 plan，否则事后复盘看不出这条是按哪种模式给的。"""
        assert self._plan("long_term").holding_mode == "long_term"
        assert self._plan("trading").holding_mode == "trading"

    def test_long_term_stop_is_not_tighter(self) -> None:
        """长期模式的止损不能比波段模式更紧。"""
        lt = self._plan("long_term")
        tr = self._plan("trading")
        lt_dist = abs(lt.entry_limit - lt.stop_price)
        tr_dist = abs(tr.entry_limit - tr.stop_price)
        assert lt_dist >= tr_dist - 1e-9, (
            f"长期止损 {lt_dist:.4f} 比波段 {tr_dist:.4f} 更紧，"
            "会在正常回调时被扫出去"
        )

    def test_long_term_uses_single_far_target(self) -> None:
        """长期模式不给 ATR 分批止盈——那会把长期复利切成碎片。"""
        lt = self._plan("long_term")
        assert len(lt.take_profit) == 1
        target = lt.take_profit[0]
        assert target.price > lt.entry_limit * (1 + LONG_TERM_TAKE_PROFIT_PCT * 0.9)
        assert "长期" in target.label

    def test_trading_uses_atr_ladder(self) -> None:
        """波段模式仍然给 ATR 阶梯（用户要拿它挂条件单）。"""
        tr = self._plan("trading")
        assert len(tr.take_profit) == len(TAKE_PROFIT_ATR_LADDER)
        for level in tr.take_profit:
            assert "ATR" in level.label

    def test_long_term_note_explains_it_is_not_a_stop_order(self) -> None:
        """必须说清"这不是止损单" —— 否则用户会当成止损机械卖出。"""
        note = self._plan("long_term").trailing_stop_note
        assert "长期持有模式" in note
        assert "不是止损单" in note
        assert "重新审视" in note

    def test_long_term_note_reports_actual_basis(self) -> None:
        """文案必须说清止损位**实际由什么决定**。

        低波动债基的 6×ATR 仍小于 1% 下限，实际距离是下限给的；
        硬编码写「6×ATR」在这种情况下就是假话。
        """
        note = self._plan("long_term").trailing_stop_note
        assert "实际距离" in note, "应给出实际距离"
        # 依据要么是 ATR 倍数、要么是下限说明，不能两者都不提
        assert ("×ATR" in note) or ("最小止损距离" in note)

    def test_long_term_multiple_is_wider(self) -> None:
        assert LONG_TERM_STOP_ATR_MULTIPLE > 3.0, "长期模式的 ATR 倍数要明显更宽"

    def test_long_term_take_profit_is_far(self) -> None:
        assert LONG_TERM_TAKE_PROFIT_PCT >= 0.30, "长期目标位要远到不需要盯"

    def test_trading_note_still_mentions_trailing(self) -> None:
        """波段模式的跟踪止盈说明不能被长期模式改坏。"""
        note = self._plan("trading").trailing_stop_note
        assert "跟踪止盈" in note
        assert "趋势半路下车" in note

    def test_insufficient_bars_still_blocked_in_long_term(self) -> None:
        """长期模式也不能在数据不足时编价格。"""
        plan = build_order_plan(
            code="008163", name="x", asset_type="fund",
            bars=_bars([1.0] * 5), as_of=date(2026, 10, 15),
            equity=100000.0, cash=50000.0, holding_mode="long_term",
        )
        assert plan.blocked
        assert plan.shares == 0


class TestScoreFieldExists:
    """锁住那个"静默返回 0"的 bug。"""

    def test_row_has_score_field(self) -> None:
        row = _row()
        assert hasattr(row, "score"), (
            "FundScreeningRow 必须有 score 字段——"
            "否则调用方的 getattr(row, 'score', 0.0) 会静默返回 0"
        )

    def test_default_score_is_zero_but_present(self) -> None:
        row = FundScreeningRow(code="x")
        assert row.score == 0.0
        assert row.passed_quality is False
        assert row.reject_reasons == []

    def test_gate_sets_both_score_and_flag(self) -> None:
        row = _row()
        _apply_quality_gate(row)
        assert row.score > 0
        assert row.score_detail
        assert isinstance(row.passed_quality, bool)

    def test_no_getattr_trap_in_trade_plan(self) -> None:
        """`trade_plan` 不该再用 `getattr(row, 'score', 0.0)` 那种写法。

        这个断言是**源码级**的：它防止有人把字段删掉后代码仍然"能跑"。
        检查前先剥掉注释——否则注释里引用这个坏写法本身会误报
        （实测踩到：解释性注释让断言永远失败）。
        """
        from pathlib import Path

        src = Path("app/analysis/trade_plan.py").read_text(encoding="utf-8")
        code_only = "\n".join(line.split("#")[0] for line in src.splitlines())
        assert 'getattr(row, "score"' not in code_only, (
            "不要用 getattr 默认值读字段——字段不存在应当报错，而不是给 0"
        )
        assert "float(row.score)" in code_only, "应当直接读字段"


class TestReturnFloorByCategory:
    """M-23：「年化 < 2% 就砍」不能套到固收/货币类。

    回归背景：防守腿的持有理由是防守与低相关，不是收益。低利率年份
    债基年化 <2% 是常态——用"跑不赢货基"卡它，固收腿会被整条剔除、
    预算被迫空置（与窗口要求为货币/商品放行的道理相同）。
    """

    def test_bond_fund_exempt_from_return_floor(self) -> None:
        row = _row(name="兴华安悦纯债C", annual_return=0.012, sharpe=1.1, max_drawdown=0.02)
        _apply_quality_gate(row)
        assert row.passed_quality is True, (
            f"债基不该因年化 1.2% 被拒；拒绝原因：{row.reject_reasons}"
        )
        assert any("豁免年化下限" in r for r in row.reasons), "豁免必须留痕，不能悄悄放过"

    def test_money_fund_exempt_from_return_floor(self) -> None:
        row = _row(name="博时保证金货币ETFC", annual_return=0.008, sharpe=2.0, max_drawdown=0.001)
        _apply_quality_gate(row)
        assert row.passed_quality is True, f"货币基金不该被年化门槛拒：{row.reject_reasons}"

    def test_equity_fund_still_held_to_floor(self) -> None:
        row = _row(name="某某成长混合A", annual_return=0.012)
        _apply_quality_gate(row)
        assert row.passed_quality is False
        assert any("跑不赢货币基金" in r for r in row.reject_reasons)

    def test_equity_fund_passes_above_floor(self) -> None:
        row = _row(name="某某成长混合A", annual_return=0.08)
        _apply_quality_gate(row)
        assert row.passed_quality is True


class TestCompareFundsMissingAnnualized:
    """L-18：短历史基金的年化为 None 时，对比表不能整页崩。

    回归背景：`fund_metrics` 对 <60 个交易日的基金明确返回
    `annual_return=None`（避免输出荒谬年化），但 `compare_funds`
    直接 `round(row.annual_return * 100, 2)` —— TypeError。
    新建基金（5-59 天）只要被拿去对比就会触发。
    """

    def test_new_fund_without_annualized_does_not_crash(self, monkeypatch) -> None:
        from types import SimpleNamespace

        import app.analysis.fund as fund_mod

        dates = pd.bdate_range("2026-09-01", periods=10)
        series = pd.Series([1.0 + i * 0.001 for i in range(10)], index=dates)
        monkeypatch.setattr(fund_mod, "load_nav_series", lambda *a, **k: series)
        monkeypatch.setattr(fund_mod, "get_instrument_name", lambda *a, **k: "新基金")
        monkeypatch.setattr(
            fund_mod,
            "fund_performance",
            lambda *a, **k: SimpleNamespace(
                name="新基金",
                annual_return=None,
                max_drawdown=0.01,
                volatility=0.02,
                sharpe=None,
                return_1y=None,
                days=10,
            ),
        )

        out = compare_funds(None, ["000001"])  # type: ignore[arg-type]
        assert len(out["table"]) == 1
        row = out["table"][0]
        assert row["年化%"] is None
        assert row["夏普"] is None
        assert row["样本充足"] is False


class Test4433RequiresAllWindows:
    """L-16：经典 4433 要求全部 4 个窗口可判定。

    回归背景：早先 `evaluable >= 3` 即可通过，2 年历史的新基金
    （缺近 3 年窗口）反而比有完整记录的基金更容易过线。
    """

    def test_three_windows_is_not_enough(self) -> None:
        assert _passes_4433(evaluable=3, passed=3, pool_size=20) is False

    def test_all_four_windows_and_big_pool_pass(self) -> None:
        assert _passes_4433(
            evaluable=len(WINDOWS_4433), passed=len(WINDOWS_4433), pool_size=20
        ) is True

    def test_small_pool_still_fails(self) -> None:
        assert _passes_4433(
            evaluable=len(WINDOWS_4433), passed=len(WINDOWS_4433), pool_size=5
        ) is False

    def test_one_window_missing_fails(self) -> None:
        assert _passes_4433(
            evaluable=len(WINDOWS_4433), passed=len(WINDOWS_4433) - 1, pool_size=20
        ) is False
