"""回归测试：市场温度因子的样本真实性。

背景（本轮审计发现的两个真实错误）
----------------------------------
1. **量能因子硬编码 `adjust='qfq'`**：本库只有 2 只标的是 qfq
   （`adjust_for_asset` 对 index/ETF 一律返回 'none'），于是
   "从 300 只里取成交额最大的"实际只拿到 2 只。
2. **`样本股票数` 输出常量 300**：实际参与计算的 code 数可能只有 2。
   这是**在报告里写不实数字**，用户无法察觉因子已退化。
3. 更严重的是：2 只股票的成交额比值算出了 **100 分（满分）**，
   再占 **20% 权重**，把市场温度从真实的 31.5 顶到 41.5，
   **刚好越过 40 分的「防守→均衡」分界线**，仓位建议因此从
   权益 20% 变成 35%。一个没有代表性的数字直接改变了股债比例。

这些测试用合成数据 + 内存校验锁定行为，不依赖数据库。
"""

from __future__ import annotations

from datetime import date

import pytest

from app.analysis.market_score import ScoreContext, score_sentiment, score_volume
from app.schemas import FactorDetail


class TestVolumeFactorHonesty:
    """量能因子必须如实报告样本，且样本不足时退出加权。"""

    def test_factor_detail_has_excluded_flag(self) -> None:
        """FactorDetail 要有 excluded 字段，用于区分"中性"与"未参与"。"""
        detail = FactorDetail(name="量能", score=50.0, weight=0.0, excluded=True)
        assert detail.excluded is True
        plain = FactorDetail(name="量能", score=50.0, weight=0.0)
        assert plain.excluded is False, "默认应参与加权"

    def test_excluded_factor_must_not_carry_weight_meaning(self) -> None:
        """约定：excluded=True 时分数只是占位，不含信息。

        这条测试锁定"约定"本身，防止后来者把 excluded 因子的分数
        又拿去加权。
        """
        detail = FactorDetail(name="量能", score=100.0, weight=0.0, excluded=True)
        # 分数可以写任何值（这里是占位），但 excluded 必须为真，
        # 调用方（compute_market_score）需要据此跳过它。
        assert detail.excluded is True


class TestScoreVolumeWiring:
    """score_volume 的真实行为（用一个假的 read_df 注入已知数据）。"""

    @staticmethod
    def _ctx() -> ScoreContext:
        ctx = ScoreContext.__new__(ScoreContext)
        ctx.settings = None
        ctx.warnings = []
        ctx.detail = {}
        ctx.trade_date = None
        return ctx

    def _patch(self, monkeypatch, frame):  # noqa: ANN001, ANN201
        import app.analysis.market_score as ms

        monkeypatch.setattr(ms, "read_df", lambda *a, **kw: frame)

    def test_insufficient_cross_section_exits_weighting(self, monkeypatch) -> None:
        """横截面只有 2 只股票 -> 退出加权，而不是给一个极端分。

        这正是实测场景：库里只有 2 只 qfq 标的。
        """
        pd = pytest.importorskip("pandas")
        dates = pd.date_range("2026-07-01", periods=30, freq="B")
        frame = pd.DataFrame(
            {"trade_date": dates, "amount": [1e9] * 29 + [1e10], "codes": [2] * 30}
        )
        self._patch(monkeypatch, frame)
        ctx = self._ctx()

        score, detail = score_volume(ctx, dates[-1].date())

        assert detail.excluded is True, "样本不足必须退出加权"
        assert detail.raw.get("样本股票数") == 2, "必须如实报告真实样本数"
        assert "不计入总分" in detail.note
        # 关键：不能因为"比值 10 倍"就给满分并让它进总分
        assert ctx.warnings, "应当留下警告"

    def test_sufficient_cross_section_participates(self, monkeypatch) -> None:
        """横截面足够（>=50 只）时正常参与，且报真实样本数。"""
        pd = pytest.importorskip("pandas")
        dates = pd.date_range("2026-07-01", periods=30, freq="B")
        frame = pd.DataFrame(
            {"trade_date": dates, "amount": [1e9] * 29 + [1.2e9], "codes": [120] * 30}
        )
        self._patch(monkeypatch, frame)
        ctx = self._ctx()

        score, detail = score_volume(ctx, dates[-1].date())

        assert detail.excluded is False, "样本足够就该参与加权"
        assert detail.raw.get("样本股票数") == 120
        assert detail.raw.get("目标样本数") == 300
        assert 0 <= score <= 100

    def test_too_few_days_still_neutral(self, monkeypatch) -> None:
        """天数不足（<25）仍走"中性分"路径，与横截面不足区分开。"""
        pd = pytest.importorskip("pandas")
        dates = pd.date_range("2026-07-01", periods=5, freq="B")
        frame = pd.DataFrame(
            {"trade_date": dates, "amount": [1e9] * 5, "codes": [120] * 5}
        )
        self._patch(monkeypatch, frame)
        ctx = self._ctx()

        score, detail = score_volume(ctx, dates[-1].date())
        assert score == 50.0
        assert detail.note == "样本不足", "天数不足走中性路径"
        assert ctx.warnings


class TestExcludedFactorsDoNotSkewTotal:
    """H-3：样本不足的因子必须**真正**退出加权（汇总层回归）。

    早先的 bug：`compute_market_score` 把每个因子的 weight 无条件覆盖成
    配置权重，excluded 因子的中性 50 分照样按 20% 计入总分——页面显示
    「未计入总分」徽章、CLI 打印"已退出加权"，数字却在偷偷参与。
    低温市场里温度被结构性抬向 50，直接影响仓位建议。
    """

    @staticmethod
    def _patch_factors(monkeypatch, *, excluded: set[str]):
        import app.analysis.market_score as ms

        def make(name: str, score: float):
            return ms.FactorDetail(
                name=name, score=score, weight=0.0,
                excluded=name in excluded, note=f"{name} 测试",
            )

        specs = {
            "score_trend": ("趋势", 80.0),
            "score_volume": ("量能", 50.0),
            "score_valuation": ("估值", 60.0),
            "score_capital": ("资金", 70.0),
            "score_sentiment": ("情绪", 50.0),
        }
        for func, (name, value) in specs.items():
            monkeypatch.setattr(
                ms, func, lambda ctx, end, _n=name, _v=value, **kw: (_v, make(_n, _v))
            )

    def test_excluded_factor_not_counted_and_weights_renormalized(self, settings, monkeypatch) -> None:
        """量能与情绪退出加权后，总分必须只按剩余因子重归一。

        M-24 起「资金」并入「趋势」（同源共线），所以有效因子是
        动量（= 0.7×趋势 + 0.3×资金，权重 0.30+0.15）与估值。
        """
        import app.analysis.market_score as ms

        self._patch_factors(monkeypatch, excluded={"量能", "情绪"})
        result = ms.compute_market_score(
            settings, trade_date=date(2026, 10, 22), persist=False
        )
        assert result is not None

        scoring = settings.scoring
        # M-24：动量分 = 0.7×趋势 + 0.3×资金；权重相加
        momentum = 0.7 * 80.0 + 0.3 * 70.0
        active = {"动量": scoring.trend_weight + scoring.capital_weight, "估值": scoring.valuation_weight}
        scores = {"动量": momentum, "估值": 60.0}
        expected = sum(scores[k] * w for k, w in active.items()) / sum(active.values())

        assert result.total_score == pytest.approx(expected), (
            f"excluded 因子不得计入总分；期望 {expected:.2f}，实际 {result.total_score}"
        )
        # 早先的错误行为会把两个 50 分按 0.20/0.15 权重计入，结果明显不同
        naive = 0.30 * 80 + 0.20 * 50 + 0.20 * 60 + 0.15 * 70 + 0.15 * 50
        assert abs(result.total_score - naive) > 1.0, "两条路径必须能区分开"
        for factor in result.factors:
            if factor.name in ("量能", "情绪", "资金"):
                assert factor.excluded is True
                assert factor.weight == 0.0, "excluded 因子权重必须为 0"
            else:
                assert factor.weight > 0
        # 趋势因子在明细里必须是**合并后**的动量分（与权重口径一致）
        trend_factor = next(f for f in result.factors if f.name == "趋势")
        assert trend_factor.score == pytest.approx(momentum, abs=1e-6)
        assert "并入" in trend_factor.note or "M-24" in trend_factor.note

    def test_all_factors_excluded_falls_back_to_neutral(self, settings, monkeypatch) -> None:
        """全部因子样本不足：温度给中性 50，并留下明确警告（不能假装算过）。"""
        import app.analysis.market_score as ms

        self._patch_factors(monkeypatch, excluded={"趋势", "量能", "估值", "资金", "情绪"})
        # 用不同日期：compute_market_score 有按交易日失效的进程内缓存
        result = ms.compute_market_score(
            settings, trade_date=date(2026, 10, 23), persist=False
        )
        assert result is not None
        assert result.total_score == pytest.approx(50.0)
        assert any("所有因子均样本不足" in w for w in result.detail["警告"])


class TestMomentumMerge:
    """M-24：趋势与资金同源共线，必须合并为一个动量因子（不做双计）。

    回归背景：趋势（0.30）看均线位置、资金（0.15）看量价配合，**两者都用
    000300/000905 的价格与成交量**。分列导致动量暴露隐性放大到 45%，
    行情走弱时两个同时变差，温度比真实更悲观、仓位建议系统性偏防守。
    """

    @staticmethod
    def _patch(monkeypatch, *, trend: float | None, capital: float | None):
        import app.analysis.market_score as ms

        def detail(name: str, score: float, excluded: bool):
            return ms.FactorDetail(
                name=name, score=score, weight=0.0, excluded=excluded, note=f"{name} 测试"
            )

        monkeypatch.setattr(
            ms, "score_trend",
            lambda ctx, end, **kw: (trend or ms.NEUTRAL, detail("趋势", trend or ms.NEUTRAL, trend is None)),
        )
        monkeypatch.setattr(
            ms, "score_capital",
            lambda ctx, end, **kw: (capital or ms.NEUTRAL, detail("资金", capital or ms.NEUTRAL, capital is None)),
        )
        monkeypatch.setattr(ms, "score_volume", lambda ctx, end, **kw: (50.0, detail("量能", 50.0, False)))
        monkeypatch.setattr(ms, "score_valuation", lambda ctx, end, **kw: (50.0, detail("估值", 50.0, False)))
        monkeypatch.setattr(ms, "score_sentiment", lambda ctx, end, **kw: (50.0, detail("情绪", 50.0, False)))

    def test_both_available_merges_into_one_factor(self, settings, monkeypatch) -> None:
        import app.analysis.market_score as ms

        self._patch(monkeypatch, trend=80.0, capital=50.0)
        result = ms.compute_market_score(settings, trade_date=date(2026, 9, 1), persist=False)
        assert result is not None

        scoring = settings.scoring
        by_name = {f.name: f for f in result.factors}
        assert by_name["资金"].excluded is True, "资金必须并入趋势，不单独计分"
        assert by_name["资金"].weight == 0.0
        # 动量权重 = 趋势 + 资金 的配置权重之和
        assert by_name["趋势"].weight == pytest.approx(
            (scoring.trend_weight + scoring.capital_weight)
            / sum([scoring.trend_weight + scoring.capital_weight, scoring.volume_weight,
                   scoring.valuation_weight, scoring.sentiment_weight]),
            abs=1e-4,
        )
        # 动量分 = 0.7*80 + 0.3*50
        assert by_name["趋势"].score == pytest.approx(0.7 * 80 + 0.3 * 50, abs=1e-6)
        # 总分：动量与其它三个 50 分按权重重归一
        w_m = scoring.trend_weight + scoring.capital_weight
        denom = w_m + scoring.volume_weight + scoring.valuation_weight + scoring.sentiment_weight
        expected = (71.0 * w_m + 50.0 * (denom - w_m)) / denom
        assert result.total_score == pytest.approx(expected, abs=1e-2)

    def test_capital_missing_keeps_trend_alone(self, settings, monkeypatch) -> None:
        """资金无数据时不合并：趋势保持自己的权重，总分不被稀释。"""
        import app.analysis.market_score as ms

        self._patch(monkeypatch, trend=80.0, capital=None)
        result = ms.compute_market_score(settings, trade_date=date(2026, 9, 2), persist=False)
        assert result is not None

        by_name = {f.name: f for f in result.factors}
        assert by_name["资金"].excluded is True
        assert by_name["趋势"].score == pytest.approx(80.0, abs=1e-6), "没有资金数据时不得被 0.3 权重拉向中性"
        assert "并入" not in by_name["趋势"].note

    def test_trend_missing_keeps_capital_independent(self, settings, monkeypatch) -> None:
        """趋势无数据但资金有：资金保留为独立因子（不丢信息）。"""
        import app.analysis.market_score as ms

        self._patch(monkeypatch, trend=None, capital=70.0)
        result = ms.compute_market_score(settings, trade_date=date(2026, 9, 3), persist=False)
        assert result is not None

        by_name = {f.name: f for f in result.factors}
        assert by_name["趋势"].excluded is True
        assert by_name["资金"].excluded is False, "趋势缺失时资金应独立计分"
        assert by_name["资金"].weight > 0


class TestSentimentLimitThresholds:
    """L-20：涨跌停统计必须按板块阈值，不能全市场写死 9.8%。

    回归背景：情绪因子把所有 `pct_chg >= 9.8` 都当涨停。
    创业板/科创板（20%）、北交所（30%）、主板 ST（5%）全被算错，
    而情绪因子占 15% 权重——阈值口径直接改变市场温度。
    """

    @staticmethod
    def _ctx() -> ScoreContext:
        ctx = ScoreContext.__new__(ScoreContext)
        ctx.settings = None
        ctx.warnings = []
        ctx.detail = {}
        ctx.trade_date = date(2026, 10, 15)
        return ctx

    def test_limit_counts_follow_board(self, monkeypatch) -> None:
        import pandas as pd

        import app.analysis.market_score as ms

        rows: list[dict[str, object]] = [
            {"code": "600000", "name": "浦发银行", "pct_chg": 0.0} for _ in range(18)
        ]
        # 创业板 +10%：不是涨停（阈值 20%）
        rows += [{"code": "300750", "name": "宁德时代", "pct_chg": 10.0} for _ in range(2)]
        # 主板 ST +5%：是涨停（阈值 5%）
        rows.append({"code": "600000", "name": "ST某某", "pct_chg": 5.0})
        # 北交所 920 段 +30%：是涨停（阈值 30%）
        rows.append({"code": "920001", "name": "北交所新股", "pct_chg": 30.0})
        # 主板 +9.9%：是涨停
        rows.append({"code": "600000", "name": "浦发银行", "pct_chg": 9.9})
        # 科创板 +12%：不是涨停
        rows.append({"code": "688111", "name": "金山办公", "pct_chg": 12.0})
        # 主板 -9.9%：是跌停
        rows.append({"code": "600000", "name": "浦发银行", "pct_chg": -9.9})

        monkeypatch.setattr(ms, "read_df", lambda *a, **kw: pd.DataFrame(rows))
        _score, detail = score_sentiment(self._ctx(), date(2026, 10, 15))

        assert detail.excluded is False
        assert detail.raw["样本数"] == 25
        assert detail.raw["涨停"] == 3, "ST 5% / 920 30% / 主板 9.9% 共 3 只"
        assert detail.raw["跌停"] == 1


class TestValuationWindowHonesty:
    """估值因子必须披露**实际**窗口，不能把 10 个月的样本说成「近 3 年」。

    回归背景：目标窗口 750 根（≈3 年），但门槛只有 200 根（≈10 个月）
    就能参与评分，而 note 与 raw 键写死「近 3 年 / 3年最低 / 3年最高」。
    本轮只改披露，**评分算法与分位计算一字不动**（下面用独立复算锁定）。
    """

    @staticmethod
    def _ctx() -> ScoreContext:
        ctx = ScoreContext.__new__(ScoreContext)
        ctx.settings = None
        ctx.warnings = []
        ctx.detail = {}
        ctx.trade_date = None
        return ctx

    @staticmethod
    def _bars(n: int):
        pd = pytest.importorskip("pandas")
        dates = pd.date_range("2020-01-01", periods=n, freq="B")
        # 单调上行 + 末端回落，保证分位既不是 0 也不是 1
        close = [1000.0 + i * 1.5 for i in range(n)]
        close[-1] = close[-1] * 0.97
        return pd.DataFrame({"trade_date": dates, "close": close})

    def _run(self, monkeypatch, n: int):
        import app.analysis.market_score as ms

        frame = self._bars(n)
        monkeypatch.setattr(ms, "_load_bars", lambda *a, **kw: frame)
        return ms.score_valuation(self._ctx(), date(2026, 10, 15)), frame, ms

    def test_window_text_reports_real_days_and_years(self) -> None:
        from app.analysis.market_score import valuation_window_text

        assert valuation_window_text([750]) == "750 个交易日（约 3.1 年）"
        assert valuation_window_text([244]) == "244 个交易日（约 1.0 年）"
        assert valuation_window_text([200, 750]) == "200~750 个交易日（约 0.8~3.1 年）"

    def test_short_window_discloses_length_and_limit(self, monkeypatch) -> None:
        (score, detail), frame, ms = self._run(monkeypatch, 300)
        assert detail.excluded is False
        assert "300 个交易日" in detail.note
        assert "约 1.2 年" in detail.note
        assert "代表性有限" in detail.note
        assert "近 3 年" not in detail.note
        for code in ms.TREND_INDICES:
            assert detail.raw[f"{code}_窗口天数"] == 300
            assert f"{code}_窗口最低" in detail.raw
            assert f"{code}_窗口最高" in detail.raw
            assert f"{code}_3年最低" not in detail.raw, "不得再写死 3 年键名"
            assert f"{code}_3年最高" not in detail.raw

    def test_full_window_has_no_representativeness_caveat(self, monkeypatch) -> None:
        (_score, detail), _frame, ms = self._run(monkeypatch, 900)
        assert "750 个交易日" in detail.note
        assert "代表性有限" not in detail.note
        for code in ms.TREND_INDICES:
            assert detail.raw[f"{code}_窗口天数"] == 750

    def test_score_is_exactly_the_documented_percentile_mapping(self, monkeypatch) -> None:
        """独立复算：披露改动不得影响分数（用未改动的 pct_rank + piecewise）。"""
        (score, detail), frame, ms = self._run(monkeypatch, 300)
        window = frame.tail(ms.VALUATION_WINDOW)["close"].astype(float).dropna()
        expected_percentile = ms.pct_rank(window, float(window.iloc[-1]))
        expected = ms.piecewise(
            expected_percentile,
            [(0.0, 95), (0.2, 80), (0.4, 60), (0.5, 50), (0.7, 35), (0.9, 15), (1.0, 5)],
        )
        assert score == pytest.approx(expected, abs=1e-9)
        assert detail.raw["平均分位"] == round(expected_percentile, 3)

    def test_insufficient_history_states_real_thresholds(self, monkeypatch) -> None:
        (_score, detail), _frame, ms = self._run(monkeypatch, 120)
        assert detail.excluded is True
        assert str(ms.VALUATION_MIN_BARS) in detail.note
        assert str(ms.VALUATION_MIN_WINDOW) in detail.note
        assert "不足 3 年" not in detail.note

    def test_window_below_minimum_is_excluded(self, monkeypatch) -> None:
        # 260 根日线但 close 只有 150 个有效值 -> 窗口 <200，退出加权
        import app.analysis.market_score as ms

        frame = self._bars(260)
        frame.loc[frame.index[:110], "close"] = None
        monkeypatch.setattr(ms, "_load_bars", lambda *a, **kw: frame)
        score, detail = ms.score_valuation(self._ctx(), date(2026, 10, 15))
        assert score == ms.NEUTRAL
        assert detail.excluded is True
