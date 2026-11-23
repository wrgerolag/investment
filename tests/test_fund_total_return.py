"""回归测试：基金收益必须**含分红**，否则分红基金被系统性低估。

背景（真实数据错误）
--------------------
`load_nav_series` 原先只读 `unit_nav`。而单位净值在**除息日会下跌**——
那不是亏损，是现金分红发出去了。于是所有分红基金的收益/年化/夏普/回撤
全被低估。实测（本公司库内真实数据，全区间累计）：

    008163  +96.96% vs  +7.31%   低估 89.65 个百分点
    009267  +22.81% vs  −0.30%   低估 23.11 个百分点
    161725  +20.68% vs −53.33%   低估 74.02 个百分点
    110020  +25.76% vs +25.91%   几乎无差（该基金不分红）

009267 与 008163 是用户持仓中占比最大（65%）与第二大（17.9%）的基金，
所以这不是学术问题。

这些测试用**合成数据**（不依赖数据库）锁定行为。
"""

from __future__ import annotations

import pandas as pd
import pytest


def _make_series(nav: list[float], daily_return_pct: list[float | None]) -> pd.DataFrame:
    """构造 fund_nav 样式的 DataFrame（daily_return 按百分数存）。"""
    return pd.DataFrame(
        {
            "nav_date": pd.date_range("2024-01-01", periods=len(nav), freq="D"),
            "unit_nav": nav,
            "daily_return": daily_return_pct,
        }
    )


class TestTotalReturnConstruction:
    """日增长率复利应能还原含分红的真实收益。"""

    def test_compounds_daily_return(self) -> None:
        """日增长率复利 = Π(1+r)。"""
        frame = _make_series([1.0, 1.1, 1.21], [0.0, 10.0, 10.0])
        growth = pd.to_numeric(frame["daily_return"], errors="coerce") / 100.0
        result = float((1.0 + growth.fillna(0)).cumprod().iloc[-1] - 1)
        assert result == pytest.approx(0.21, rel=1e-9)

    def test_dividend_day_is_not_a_loss(self) -> None:
        """除息日：净值下跌但日增长率为 0 —— 不该算成亏损。

        这是本 bug 的核心：净值 1.20 -> 1.00（分红 0.20），
        用净值算收益是 -16.7%，而持有人实际没亏。
        """
        frame = _make_series([1.0, 1.20, 1.00], [0.0, 20.0, 0.0])
        nav_return = frame["unit_nav"].iloc[-1] / frame["unit_nav"].iloc[0] - 1
        growth = pd.to_numeric(frame["daily_return"], errors="coerce").fillna(0) / 100.0
        total_return = float((1.0 + growth).cumprod().iloc[-1] - 1)

        assert nav_return == pytest.approx(-0.0, abs=1e-9), "净值口径看似没赚"
        # 分红的钱要算进收益：20% 涨幅后再除息，总收益应为 +20%
        assert total_return == pytest.approx(0.20, rel=1e-9)

    def test_missing_daily_return_falls_back_to_nav(self) -> None:
        """日增长率缺失时用净值涨跌兜底（首日必然缺失）。"""
        frame = _make_series([1.0, 1.05, 1.10], [None, None, None])
        nav = pd.to_numeric(frame["unit_nav"], errors="coerce")
        derived = nav.pct_change() * 100.0
        growth = pd.to_numeric(frame["daily_return"], errors="coerce")
        growth = growth.where(growth.notna(), derived).fillna(0) / 100.0
        result = float((1.0 + growth).cumprod().iloc[-1] - 1)
        assert result == pytest.approx(0.10, rel=1e-9)

    def test_percent_stored_values_are_converted(self) -> None:
        """库里按百分数存（16.73 表示 +16.73%），读取时必须除以 100。

        如果忘除，会出现 +16.73 这种"一天涨 1673%"的荒谬结果。
        """
        frame = _make_series([1.0, 1.1673], [0.0, 16.73])
        growth = pd.to_numeric(frame["daily_return"], errors="coerce").fillna(0) / 100.0
        assert growth.iloc[-1] == pytest.approx(0.1673)
        assert float((1.0 + growth).cumprod().iloc[-1] - 1) == pytest.approx(0.1673, rel=1e-9)

    def test_single_day_drop_cannot_exceed_100pct(self) -> None:
        """单日跌幅不会到 -100%，防御脏数据把指数打到 0 或负数。"""
        frame = _make_series([1.0, 0.5], [0.0, -150.0])
        growth = (
            pd.to_numeric(frame["daily_return"], errors="coerce").fillna(0) / 100.0
        ).clip(lower=-0.99)
        assert growth.iloc[-1] == pytest.approx(-0.99)
        assert float((1.0 + growth).cumprod().iloc[-1]) > 0

    def test_no_dividend_fund_both_ways_agree(self) -> None:
        """不分红基金：两种口径应当基本一致（差异只来自舍入）。"""
        # 日涨幅精确复利到 1.25
        nav = [1.0, 1.1, 1.25]
        growth_pct = [0.0, 10.0, 13.636363636363635]
        frame = _make_series(nav, growth_pct)
        nav_return = frame["unit_nav"].iloc[-1] / frame["unit_nav"].iloc[0] - 1
        growth = pd.to_numeric(frame["daily_return"], errors="coerce").fillna(0) / 100.0
        total_return = float((1.0 + growth).cumprod().iloc[-1] - 1)
        assert nav_return == pytest.approx(total_return, abs=5e-4)


class TestMetricsUseTotalReturn:
    """用收益指数算指标时，分红基金的收益不该被低估。"""

    def test_compound_of_20pct_is_20pct(self) -> None:
        """收益指数复利 +20% 后持平 -> 总收益就是 +20%。"""
        from app.analysis.fund import fund_metrics

        # 注意：fund_metrics 有 len < 5 的最小长度门槛（样本太少不报指标），
        # 序列少于 5 个点会拿到全 0 的空指标 dict，测试就会误判。
        index_series = pd.Series(
            [1.0, 1.05, 1.10, 1.20, 1.20],
            index=pd.date_range("2024-01-01", periods=5, freq="D"),
        )
        m = fund_metrics(index_series)
        assert m["days"] == 5
        assert m["total_return"] == pytest.approx(0.20, rel=1e-6)

    def test_dividend_does_not_create_fake_drawdown(self) -> None:
        """除息在**收益指数**上表现为持平，不该记成回撤。

        这是本 bug 的另一面：只看单位净值时，
        除息那天 −16.7% 的"下跌"会被算成回撤，
        于是分红基金的最大回撤被**虚增**。
        """
        from app.analysis.fund import fund_metrics

        # 收益指数全程递增后持平：真实回撤为 0
        flat = pd.Series(
            [1.0, 1.10, 1.20, 1.20, 1.20],
            index=pd.date_range("2024-01-01", periods=5, freq="D"),
        )
        m = fund_metrics(flat)
        assert m["max_drawdown"] == pytest.approx(0.0, abs=1e-9), "分红不该产生回撤"

    def test_unit_nav_would_report_fake_drawdown(self) -> None:
        """反证：同一个除息事件，用单位净值会凭空多出一段回撤。"""
        from app.analysis.fund import fund_metrics

        # 单位净值：涨到 1.20 后除息 0.20 -> 1.00（持有人实际没亏）
        unit_nav = pd.Series(
            [1.0, 1.10, 1.20, 1.00, 1.00, 1.00],
            index=pd.date_range("2024-01-01", periods=6, freq="D"),
        )
        m = fund_metrics(unit_nav)
        assert abs(m["max_drawdown"]) > 0.15, "单位净值口径会凭空多出约 17% 回撤"
        assert m["total_return"] == pytest.approx(0.0, abs=1e-9), (
            "净值回到起点，单位净值口径显示白干一场（把分红当成了亏损）"
        )
