"""H-6 回归：基金回测必须用累计净值口径（除息日不是暴跌）。

背景（审计报告高风险项）
------------------------
`load_price_frame` 对场外基金取 `unit_nav AS close`，而 `acc_nav` 取出来
未用。单位净值在除息日下跌但持有人的钱没少——于是回测里**每一次分红
都被记成一次暴跌**：TWR、IRR、最大回撤全部被污染，假跌还可能打进
peak_equity 触发假止损。项目自己的实测记录：009267 期间 10 次分红被当成
亏损约 458 元（占本金 2.29%）；货币基金更严重（unit_nav 恒为 1.00，
回测收益恒 ≈ 0）。

这里锁死三件事：
    1. `nav="acc"` 时 close 取累计净值；
    2. 部分行缺 acc_nav 时用 `detect_dividends` 还原并**用有值的行校准**；
    3. 定投回测在含分红的序列上，收益不被除息假跌扭曲。
"""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from app.analysis.backtest import backtest_dca
from app.analysis.prices import _fund_close_series


def _nav_frame(
    months: int = 24,
    *,
    dividend_days: tuple[int, ...] = (100, 200),
    per_share: float = 0.05,
    with_acc: bool = True,
) -> pd.DataFrame:
    """构造一段基金净值序列：单位净值平稳，指定日子除息。

    除息日单位净值下跌 per_share，但日增长率（daily_return，百分数）
    **包含分红**——这正是 `detect_dividends` 赖以还原分红的前提。
    """
    days = [date(2022, 1, 3) + timedelta(days=i) for i in range(months * 21)]
    unit: list[float] = []
    acc: list[float] = []
    growth: list[float] = []
    nav = 1.0
    cum_div = 0.0
    for i, _day in enumerate(days):
        if i in dividend_days:
            # 除息日：先按正常涨幅增长，再除息（每份分出 per_share）。
            # 这样累计净值 acc = nav + 累计分红 **每天正好增长 0.02%**，
            # 与"没有分红"的参照序列完全一致——差异只可能来自口径错误。
            nav = nav * 1.0002 - per_share
            cum_div += per_share
            ret = 0.02
        else:
            nav *= 1.0002
            ret = 0.02
        unit.append(nav)
        acc.append(nav + cum_div)
        growth.append(ret)
    frame = pd.DataFrame(
        {
            "nav_date": pd.to_datetime(days),
            "unit_nav": unit,
            "acc_nav": acc if with_acc else [None] * len(days),
            "daily_return": growth,
        }
    )
    return frame


class TestFundCloseSeries:
    """累计净值口径的价格序列构造。"""

    def test_acc_used_when_fully_available(self) -> None:
        frame = _nav_frame()
        close = _fund_close_series(frame, nav="acc")
        assert close.tolist() == pytest.approx(frame["acc_nav"].tolist())

    def test_unit_basis_is_default(self) -> None:
        frame = _nav_frame()
        close = _fund_close_series(frame, nav="unit")
        assert close.tolist() == pytest.approx(frame["unit_nav"].tolist())

    def test_partial_acc_is_reconstructed_with_calibration(self) -> None:
        """部分行缺 acc_nav：用还原分红 + 有值行校准偏移补齐。"""
        frame = _nav_frame()
        # 把第 150 行之后的 acc_nav 挖空
        frame.loc[150:, "acc_nav"] = None
        close = _fund_close_series(frame, nav="acc")
        # 有值的行必须原样使用
        assert close.iloc[:150].tolist() == pytest.approx(frame["acc_nav"].iloc[:150].tolist())
        # 补齐的行必须接近真实 acc（校准偏移来自窗口前的累计分红）
        reconstructed = close.iloc[150:].to_numpy()
        truth = frame["acc_nav"].iloc[:150].iloc[-1]  # 挖空前的最后一个真实值做锚
        # 序列在除息日后继续增长，重建值应与"挖空前的真实值 + 后续增长"同量级
        assert reconstructed[-1] > truth, "重建值必须随单位净值继续增长"
        assert abs(reconstructed[-1] - truth) / truth < 0.5, "重建值不能偏离真实量级"

    def test_no_acc_falls_back_to_total_return_index(self) -> None:
        """完全没有 acc_nav：用日增长率复利出全收益指数（缩放到单位净值末值）。"""
        frame = _nav_frame(with_acc=False)
        close = _fund_close_series(frame, nav="acc")
        assert close.notna().all()
        # 缩放不改变收益：全收益口径下不应出现除息假跌
        returns = close.pct_change().dropna()
        assert returns.min() > -0.02, f"累计净值口径不应有除息造成的暴跌，最小日涨跌 {returns.min():.4f}"


class TestDcaNotFooledByExDividend:
    """定投回测：分红不能被记成亏损。"""

    @staticmethod
    def _patch(monkeypatch, frame: pd.DataFrame, *, honor_nav: bool = False) -> None:
        import app.analysis.backtest as bt

        monkeypatch.setattr(bt, "resolve_asset_type", lambda *a, **k: "fund")
        monkeypatch.setattr(bt, "get_instrument_name", lambda *a, **k: "测试基金")

        def as_frame(close_col: str) -> pd.DataFrame:
            # 与真实 load_price_frame 的输出形状一致：trade_date + close
            return pd.DataFrame(
                {
                    "trade_date": pd.to_datetime(frame["nav_date"]),
                    "close": frame[close_col],
                    "unit_nav": frame["unit_nav"],
                    "acc_nav": frame["acc_nav"],
                    "daily_return": frame["daily_return"],
                }
            )

        def fake_load(settings, code, *, start=None, end=None, adjust=None, nav="unit"):
            if honor_nav and nav == "acc":
                return as_frame("acc_nav")
            # 模拟旧行为：强制单位净值口径
            return as_frame("unit_nav")

        monkeypatch.setattr(bt, "load_price_frame", fake_load)

    def test_acc_basis_removes_dividend_distortion(self, monkeypatch) -> None:
        """同样一段行情，累计净值口径必须把分红造成的扭曲基本消除。

        对照基准是"同一段行情但没有除息日"的参照序列。
        实测：单位净值口径收益 0.018（两次除息各被记成一次暴跌），
        累计净值口径 0.048，参照 0.053——剩余差距来自累计净值的定义
        （分红简单累加、不含再投资增值），不再是除息假跌。
        """
        with_div = _nav_frame(dividend_days=(100, 200))
        no_div = _nav_frame(dividend_days=())  # 没有除息日

        self._patch(monkeypatch, with_div, honor_nav=True)
        acc_result = backtest_dca(_settings(), "009267", monthly=1000.0)
        assert acc_result is not None

        self._patch(monkeypatch, with_div, honor_nav=False)
        unit_result = backtest_dca(_settings(), "009267", monthly=1000.0)
        assert unit_result is not None

        self._patch(monkeypatch, no_div, honor_nav=True)
        reference = backtest_dca(_settings(), "009267", monthly=1000.0)
        assert reference is not None

        acc_gap = abs(acc_result.total_return - reference.total_return)
        unit_gap = abs(unit_result.total_return - reference.total_return)
        assert acc_gap < unit_gap * 0.5, (
            f"累计净值口径必须把分红扭曲缩小一半以上："
            f"unit 偏离 {unit_gap:.4f}，acc 偏离 {acc_gap:.4f}"
        )
        assert acc_result.total_return > unit_result.total_return + 0.01, (
            "除息只是把净值变成现金，累计净值口径下收益必须明显高于单位净值口径"
        )

    def test_unit_basis_is_fooled_by_dividend(self, monkeypatch) -> None:
        """反面对照：单位净值口径下，分红确实被记成了亏损（旧 bug 复现）。"""
        with_div = _nav_frame(dividend_days=(100, 200))
        self._patch(monkeypatch, with_div, honor_nav=False)  # 强制 unit 口径

        result = backtest_dca(_settings(), "009267", monthly=1000.0)
        assert result is not None
        assert result.total_return < 0.03, (
            f"单位净值口径应因除息假跌而收益偏低，实际 {result.total_return:.4f}"
        )

    def test_dca_max_drawdown_is_negative_magnitude(self, monkeypatch) -> None:
        """回撤口径统一：dca 与 dual-ma/grid、sim/metrics 一样返回**负数**。

        早先 dca 与 dual-ma/grid 返回正数，而模拟仓与 screener 阈值用负数，
        同一字段正负跳变会让「回撤 < -35%」这类判断反转；这里锁死负数口径。
        """
        with_div = _nav_frame(dividend_days=(100, 200))
        self._patch(monkeypatch, with_div, honor_nav=False)  # unit 口径有除息假跌 → 必有回撤
        result = backtest_dca(_settings(), "009267", monthly=1000.0)
        assert result is not None
        assert result.max_drawdown is not None
        assert result.max_drawdown < 0, "除息假跌应产生负数回撤"
        assert -1 <= result.max_drawdown <= 0


def _settings():
    from app.config import load_settings

    return load_settings()
