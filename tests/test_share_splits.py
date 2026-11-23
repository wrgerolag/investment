"""份额折算/拆分三档流程回归测试。

核心约束（都是踩过坑的）：
1. 超过涨跌幅上限**只进候选**，不能直接改数；
2. 只有拿到可核对依据（公告比例 / 单位净值跳变但累计净值连续）才判折算；
3. 真实暴跌、跨境无限制品种的连续下跌、数据断档、占位行都不许误判。
"""

from __future__ import annotations

import pandas as pd
import pytest

from app.data.splits import (
    apply_splits,
    detect_candidates,
    price_limit,
    review_split,
)


def _frame(closes: list[float], *, volume: list[float] | None = None) -> pd.DataFrame:
    """构造一条规整的日线帧（open=high=low=close，避免触发占位行判定）。"""
    dates = pd.bdate_range("2024-01-02", periods=len(closes))
    return pd.DataFrame(
        {
            "trade_date": dates,
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1000.0] * len(closes) if volume is None else volume,
        }
    )


class TestPriceLimit:
    def test_by_product(self) -> None:
        assert price_limit("510050", "上证50ETF华夏") == 0.10
        assert price_limit("159777", "创科技ETF国联安") == 0.20
        assert price_limit("159381", "创业板人工智能ETF") == 0.20
        assert price_limit("588000", "科创50ETF") == 0.20
        assert price_limit("512100", "中证1000ETF南") == 0.10

    def test_chuangye_short_names_are_20pct(self) -> None:
        # 这三只 2024-10-09 的真实跌幅都在 10%~20% 之间，归错档就会误判
        assert price_limit("159804", "创中盘88ETF国寿") == 0.20
        assert price_limit("159808", "创100ETF融通") == 0.20
        assert price_limit("159814", "创业大盘ETF西部利") == 0.20
        assert price_limit("159370", "创50ETF工银") == 0.20

    def test_bond_etf_stays_10pct(self) -> None:
        # 「科创债」里的科创说的是标的指数，债券 ETF 本身仍是 10%
        assert price_limit("551000", "科创债ETF博时") == 0.10

    def test_no_fixed_limit_for_cross_border_and_commodity(self) -> None:
        assert price_limit("513100", "纳指ETF") is None
        assert price_limit("518880", "黄金ETF华夏") is None


class TestDetectCandidates:
    def test_10pct_product_half_price_drop(self) -> None:
        frame = _frame([1.0] * 60 + [0.5] + [0.5] * 5)
        hits = detect_candidates(frame, "510050", "上证50ETF华夏")
        assert len(hits) == 1
        assert hits[0].limit == 0.10
        assert hits[0].price_factor == pytest.approx(2.0)

    def test_real_limit_down_not_candidate(self) -> None:
        # -9.9% 是真实跌停，不能当折算
        frame = _frame([1.0] * 60 + [0.901] + [0.901] * 5)
        assert detect_candidates(frame, "510050", "上证50ETF华夏") == []

    def test_20pct_product_is_not_judged_by_10pct_rule(self) -> None:
        # 159777 事故：创科技 -19.54% 是真实跌停，按 20% 上限根本不是候选
        frame = _frame([0.921] * 60 + [0.741] + [0.741] * 5)
        assert detect_candidates(frame, "159777", "创科技ETF国联安") == []

    def test_20pct_product_can_be_candidate_beyond_limit(self) -> None:
        frame = _frame([1.0] * 60 + [0.75] + [0.75] * 5)
        hits = detect_candidates(frame, "159381", "创业板人工智能ETF")
        assert len(hits) == 1
        assert hits[0].limit == 0.20

    def test_cross_border_isolated_cliff_is_candidate(self) -> None:
        frame = _frame([1.0] * 60 + [0.5] + [0.5] * 5)
        hits = detect_candidates(frame, "513100", "纳指ETF")
        assert len(hits) == 1
        assert hits[0].limit is None

    def test_cross_border_continuous_decline_not_candidate(self) -> None:
        # 连续下跌不是孤立断崖，宁可漏判
        closes = [1.0] * 60 + [0.9, 0.81, 0.729] + [0.729] * 5
        assert detect_candidates(_frame(closes), "513100", "纳指ETF") == []

    def test_data_gap_not_candidate(self) -> None:
        dates = list(pd.bdate_range("2024-01-02", periods=60))
        dates += [dates[-1] + pd.Timedelta(days=40)]
        closes = [1.0] * 60 + [0.5]
        frame = pd.DataFrame(
            {
                "trade_date": dates,
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1000.0] * len(closes),
            }
        )
        assert detect_candidates(frame, "510050", "上证50ETF华夏") == []

    def test_penny_price_ignored(self) -> None:
        frame = _frame([0.02] * 60 + [0.01] + [0.01] * 5)
        assert detect_candidates(frame, "510050", "上证50ETF华夏") == []

    def test_placeholder_row_marked(self) -> None:
        closes = [2.6] * 60 + [0.98] + [2.6] * 5
        volume = [1e6] * 60 + [0.0] + [1e6] * 5
        hits = detect_candidates(_frame(closes, volume=volume), "512100", "中证1000ETF南")
        assert len(hits) == 1
        assert hits[0].placeholder is True


class TestReview:
    @staticmethod
    def _candidate(**kwargs):
        frame = _frame([1.0] * 60 + [0.5] + [0.5] * 5)
        if kwargs.get("cross_border"):
            return detect_candidates(frame, "513100", "纳指ETF")[0]
        return detect_candidates(frame, "510050", "上证50ETF华夏")[0]

    def test_notice_ratio_confirms(self) -> None:
        review = review_split(
            self._candidate(),
            [{"date": "2024-03-25", "unit": "1.0", "acc": "1.0", "notice": "每份基金份额分拆2.0份"}],
        )
        assert review.status == "confirmed"
        assert review.factor == pytest.approx(2.0)

    def test_unit_nav_drop_with_continuous_acc_confirms(self) -> None:
        review = review_split(
            self._candidate(),
            [
                {"date": "2024-03-25", "unit": "2.625", "acc": "2.625", "notice": ""},
                {"date": "2024-03-26", "unit": "1.406", "acc": "2.700", "notice": ""},
            ],
        )
        assert review.status == "confirmed"
        assert review.factor == pytest.approx(2.625 / 1.406, rel=1e-3)

    def test_real_crash_not_confirmed(self) -> None:
        # 单位净值与累计净值同步下跌 -> 真实亏损，不许还原
        review = review_split(
            self._candidate(),
            [
                {"date": "2024-03-25", "unit": "0.921", "acc": "0.921", "notice": ""},
                {"date": "2024-03-26", "unit": "0.741", "acc": "0.741", "notice": ""},
            ],
        )
        assert review.status == "real_move"
        assert review.factor is None

    def test_price_crash_without_nav_drop_is_data_suspect(self) -> None:
        review = review_split(
            self._candidate(),
            [
                {"date": "2024-03-25", "unit": "1.00", "acc": "1.00", "notice": ""},
                {"date": "2024-03-26", "unit": "0.97", "acc": "0.97", "notice": ""},
            ],
        )
        assert review.status == "data_suspect"
        assert review.factor is None

    def test_missing_evidence_stays_unconfirmed(self) -> None:
        review = review_split(self._candidate(), [])
        assert review.status == "insufficient"
        assert review.factor is None


class TestApply:
    def test_history_before_split_is_rescaled(self) -> None:
        frame = _frame([2.0] * 5 + [1.0] * 5)
        adjusted = apply_splits(frame, [(str(frame["trade_date"].iloc[5])[:10], 2.0)])
        assert adjusted["close"].iloc[0] == pytest.approx(1.0)
        assert adjusted["volume"].iloc[0] == pytest.approx(2000.0)
        assert adjusted["close"].iloc[5] == pytest.approx(1.0)
        assert adjusted["volume"].iloc[5] == pytest.approx(1000.0)
